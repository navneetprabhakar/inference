"""Single-device and distributed Ganesh training with resumable, deterministic data traversal.

Resume requires unchanged data/config and the same device/software for bitwise
reproducibility. Checkpoints are trusted local files (optimizer uses torch pickle).
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from contextlib import nullcontext
from dataclasses import asdict, dataclass
import json
import logging
import math
import os
from pathlib import Path
import random
import shutil
import tempfile
import time

import numpy as np
import torch
import torch.distributed as dist
from torch.utils.data import Dataset

from ganesh_core.model import GaneshConfig, GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX

LOG = logging.getLogger(__name__)


def compute_intra_doc_positions(
    input_ids: torch.Tensor,
    labels: torch.Tensor,
    *,
    bos_id: int = 32759,
    pad_id: int = 32767,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Isolate `<|bos|>` documents inside packed pretrain windows, reset RoPE `pos_ids` to 0,
    and mask cross-document `<|bos|>` boundary targets so attention and loss never bleed across documents.
    """
    is_bos = input_ids == bos_id
    is_pad = input_ids == pad_id
    doc_ids = torch.cumsum(is_bos.to(torch.long), dim=0)
    idx = torch.arange(input_ids.numel(), dtype=torch.long, device=input_ids.device)
    starts = torch.where(is_bos, idx, torch.zeros_like(idx))
    pos_ids = idx - torch.cummax(starts, dim=0).values
    doc_ids = torch.where(is_pad, torch.full_like(doc_ids, -1), doc_ids)
    pos_ids = torch.where(is_pad, torch.zeros_like(pos_ids), pos_ids)
    masked_labels = torch.where(
        (labels == bos_id) | (labels == pad_id) | is_pad,
        torch.full_like(labels, IGNORE_INDEX),
        labels,
    )
    return masked_labels, pos_ids, doc_ids


class PretrainShardDataset(Dataset):
    """Lazy mmap windows; adjacent windows overlap by one target token.

    Incomplete tails are discarded independently per shard. No shard-sized copy
    or corpus-sized permutation is allocated. When `isolate_docs=True` (default),
    each `<|bos|>` boundary starts an isolated `doc_id` with 0-based `pos_ids`
    and masks cross-document `<|bos|>` targets with `IGNORE_INDEX`.
    """
    def __init__(
        self,
        directory: str | Path,
        seq_len: int,
        *,
        isolate_docs: bool = True,
        bos_id: int = 32759,
        pad_id: int = 32767,
    ):
        if seq_len < 1:
            raise ValueError('seq_len must be positive')
        self.seq_len = seq_len
        self.isolate_docs = isolate_docs
        self.bos_id = bos_id
        self.pad_id = pad_id
        self.paths = sorted(Path(directory).rglob('*.u16'))
        self.ends = []
        self.strides = []
        self.maps = {}
        total = 0
        for path in self.paths:
            size = path.stat().st_size
            if size % 2:
                raise ValueError(f'Odd byte count in uint16 shard: {path}')
            n_tok = size // 2
            # Packed fixed-(T+1) ClimbMix shards align exact rows at stride (seq_len + 1).
            stride = (seq_len + 1) if (n_tok >= seq_len + 1 and n_tok % (seq_len + 1) == 0) else seq_len
            windows = (n_tok // (seq_len + 1)) if stride == (seq_len + 1) else max(0, (n_tok - 1) // seq_len)
            total += windows
            self.ends.append(total)
            self.strides.append(stride)
        if not total:
            raise ValueError(f'No complete token windows in {directory}')

    def __len__(self):
        return self.ends[-1]

    def __getitem__(self, index):
        if not 0 <= index < len(self):
            raise IndexError(index)
        shard = bisect_right(self.ends, index)
        if shard not in self.maps:
            self.maps[shard] = np.memmap(self.paths[shard], dtype='<u2', mode='r')
        offset = (index - (self.ends[shard - 1] if shard else 0)) * self.strides[shard]
        chunk = torch.from_numpy(np.array(self.maps[shard][offset:offset + self.seq_len + 1], dtype=np.int64))
        if int(chunk.max()) >= 32768:
            raise ValueError(f'Out-of-vocabulary token in {self.paths[shard]}')
        input_ids = chunk[:-1]
        raw_labels = chunk[1:]
        if not self.isolate_docs:
            return {'input_ids': input_ids, 'labels': raw_labels}
        labels, pos_ids, doc_ids = compute_intra_doc_positions(
            input_ids, raw_labels, bos_id=self.bos_id, pad_id=self.pad_id
        )
        return {'input_ids': input_ids, 'labels': labels, 'pos_ids': pos_ids, 'doc_ids': doc_ids}


class SFTConversationDataset(Dataset):
    """Index valid JSONL byte offsets; encode lazily without retaining tokens."""
    def __init__(self, path: str | Path, tokenizer: GaneshTokenizer, seq_len: int):
        self.path, self.tokenizer, self.seq_len = Path(path), tokenizer, seq_len
        self.offsets = []
        self.lengths = []
        self.skipped_rows = 0
        with self.path.open('rb') as stream:
            while True:
                offset = stream.tell()
                line = stream.readline()
                if not line:
                    break
                try:
                    enc = self._encode(line)
                except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
                    self.skipped_rows += 1
                    continue
                self.offsets.append(offset)
                self.lengths.append(len(enc['input_ids']))
        if not self.offsets:
            raise ValueError(f'No supervised conversations in {path}')
        if self.skipped_rows and int(os.environ.get('RANK', '0')) == 0:
            LOG.warning('Skipped %d malformed/unsupervised rows in %s', self.skipped_rows, path)

    def _encode(self, line):
        row = json.loads(line)
        messages = row['messages']
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError('messages must be a list of objects')
        if row.get('tools') is not None and not isinstance(row['tools'], list):
            raise ValueError('tools must be a list')
        encoded = self.tokenizer.encode_chat(messages, tools=row.get('tools'), max_seq_len=self.seq_len)
        if not any(x != IGNORE_INDEX for x in encoded['labels']):
            raise ValueError('No supervised tokens')
        return encoded

    def __len__(self):
        return len(self.offsets)

    def __getitem__(self, index):
        with self.path.open('rb') as stream:
            stream.seek(self.offsets[index])
            return self._encode(stream.readline())


class PackedSFTDataset(Dataset):
    """Pack multiple SFT conversations into fixed seq_len windows with isolated doc_ids and reset pos_ids."""
    def __init__(self, base: SFTConversationDataset, seq_len: int, seed: int = 42, pad_id: int = 32767):
        self.base, self.seq_len, self.pad_id = base, seq_len, pad_id
        order = list(range(len(base)))
        random.Random(seed).shuffle(order)
        self.packs: list[list[int]] = []
        cur: list[int] = []
        cur_len = 0
        for idx in order:
            n = base.lengths[idx]
            if cur and cur_len + n > seq_len:
                self.packs.append(cur)
                cur, cur_len = [idx], n
            else:
                cur.append(idx)
                cur_len += n
        if cur:
            self.packs.append(cur)

    def __len__(self):
        return len(self.packs)

    def __getitem__(self, index):
        ids, lbls, pos, docs = [], [], [], []
        for doc_num, row_idx in enumerate(self.packs[index]):
            row = self.base[row_idx]
            n = len(row['input_ids'])
            ids.extend(row['input_ids'])
            lbls.extend(row['labels'])
            pos.extend(range(n))
            docs.extend([doc_num] * n)
        pad_n = self.seq_len - len(ids)
        if pad_n > 0:
            ids.extend([self.pad_id] * pad_n)
            lbls.extend([IGNORE_INDEX] * pad_n)
            pos.extend([0] * pad_n)
            docs.extend([-1] * pad_n)
        return {'input_ids': ids[:self.seq_len], 'labels': lbls[:self.seq_len],
                'pos_ids': pos[:self.seq_len], 'doc_ids': docs[:self.seq_len]}


class BinaryPackedSFTDataset(Dataset):
    """Zero-copy mmap loader for shared GPU/TPU `*.sft.u16` packed SFT shards `(N, 2, seq_len)`."""
    def __init__(self, directory: str | Path, seq_len: int):
        if seq_len < 1:
            raise ValueError('seq_len must be positive')
        self.seq_len = seq_len
        self.paths = sorted(Path(directory).rglob('*.sft.u16'))
        self.ends: list[int] = []
        self.maps: dict[int, np.memmap] = {}
        row_bytes = 2 * seq_len * 2
        total = 0
        for path in self.paths:
            size = path.stat().st_size
            if size == 0 or size % row_bytes:
                raise ValueError(f'Invalid packed SFT shard byte size in {path}')
            total += size // row_bytes
            self.ends.append(total)
        if not total:
            raise ValueError(f'No packed SFT windows in {directory}')

    def __len__(self):
        return self.ends[-1]

    def __getitem__(self, index):
        if not 0 <= index < len(self):
            raise IndexError(index)
        shard = bisect_right(self.ends, index)
        if shard not in self.maps:
            self.maps[shard] = np.memmap(self.paths[shard], dtype='<u2', mode='r').reshape(-1, 2, self.seq_len)
        local = index - (self.ends[shard - 1] if shard else 0)
        pair = np.array(self.maps[shard][local], dtype=np.int64)
        x = torch.from_numpy(pair[0])
        raw_y = torch.from_numpy(pair[1])
        if int(x.max()) >= 32768:
            raise ValueError(f'Out-of-vocabulary input token in {self.paths[shard]}')
        if bool(((raw_y >= 32768) & (raw_y != 65535)).any()):
            raise ValueError(f'Invalid SFT label encoding in {self.paths[shard]}')
        bos = x == 32759
        pad = x == 32767
        labels = torch.where(pad | (raw_y == 65535), torch.full_like(raw_y, IGNORE_INDEX), raw_y)
        idx = torch.arange(self.seq_len, dtype=torch.long)
        starts = torch.cummax(torch.where(bos, idx, torch.zeros_like(idx)), dim=0).values
        pos_ids = torch.where(pad, torch.zeros_like(idx), idx - starts)
        doc_ids = torch.where(pad, torch.full_like(idx, -1), torch.cumsum(bos.to(torch.long), dim=0) - 1)
        return {'input_ids': x, 'labels': labels, 'pos_ids': pos_ids, 'doc_ids': doc_ids}


def collate_batch(rows, pad_id=32767):
    raw_len = max(len(row['input_ids']) for row in rows)
    length = ((raw_len + 63) // 64) * 64 if raw_len > 64 else raw_len
    inputs = torch.full((len(rows), length), pad_id, dtype=torch.long)
    labels = torch.full_like(inputs, IGNORE_INDEX)
    has_packed = 'doc_ids' in rows[0] and 'pos_ids' in rows[0]
    pos_ids = torch.zeros((len(rows), length), dtype=torch.long) if has_packed else None
    doc_ids = torch.full((len(rows), length), -1, dtype=torch.long) if has_packed else None
    for i, row in enumerate(rows):
        n = len(row['input_ids'])
        inputs[i, :n] = torch.as_tensor(row['input_ids'])
        labels[i, :n] = torch.as_tensor(row['labels'])
        if has_packed:
            pos_ids[i, :n] = torch.as_tensor(row['pos_ids'])
            doc_ids[i, :n] = torch.as_tensor(row['doc_ids'])
    out = {'input_ids': inputs, 'labels': labels}
    if has_packed:
        out['pos_ids'] = pos_ids
        out['doc_ids'] = doc_ids
    return out


@dataclass
class TrainConfig:
    mode: str = 'pretrain'
    data_dir: str = 'data'
    output_dir: str = 'checkpoints'
    device: str = 'auto'
    dtype: str = 'bf16'  # bf16 autocast + FP32 parameters; fp32; bf16-native
    seq_len: int = 4096
    batch_size: int = 1
    grad_accum_steps: int = 8
    max_steps: int = 1000
    learning_rate: float = 3e-4
    weight_decay: float = 0.1
    min_lr_ratio: float = 0.1
    warmup_steps: int = 100
    schedule: str = 'wsd'
    decay_steps: int = 200
    eval_every: int = 100
    eval_batches: int = 20
    save_every: int = 100
    min_free_gb: float = 20.0
    max_wall_minutes: float | None = None
    seed: int = 42
    tiny_config: bool = False
    resume_from: str | None = None
    init_from: str | None = None  # base -> SFT, without optimizer continuation
    compile_model: bool = False
    stage_name: str = 'pretrain'
    target_tokens: int = 0
    telemetry_file: str | None = None
    telemetry_every: int = 10
    milestone_steps: tuple[int, ...] = ()
    rolling_keep: int = 2
    pack_sft: bool = False
    isolate_pretrain_docs: bool = True
    gradient_checkpointing: bool = False


def resolve_device(value):
    if value not in ('auto', 'cpu', 'mps', 'cuda'):
        raise ValueError(f'Unknown device {value}')
    if value == 'auto':
        value = 'cuda' if torch.cuda.is_available() else 'mps' if torch.backends.mps.is_available() else 'cpu'
    if value == 'cuda' and not torch.cuda.is_available():
        raise ValueError('CUDA unavailable')
    if value == 'mps' and not torch.backends.mps.is_available():
        raise ValueError('MPS unavailable')
    return torch.device(value)


def lr_multiplier(cfg, step):
    if step < cfg.warmup_steps:
        return (step + 1) / cfg.warmup_steps
    if cfg.schedule == 'cosine':
        progress = (step - cfg.warmup_steps) / max(1, cfg.max_steps - cfg.warmup_steps - 1)
        factor = (1 + math.cos(math.pi * min(1, progress))) / 2
    else:
        progress = (step - (cfg.max_steps - cfg.decay_steps)) / max(1, cfg.decay_steps - 1)
        factor = 1 - max(0, min(1, progress))
    return cfg.min_lr_ratio + (1 - cfg.min_lr_ratio) * factor


def _rng_state(device):
    result = {'python': random.getstate(), 'numpy': np.random.get_state(), 'torch': torch.get_rng_state()}
    if device.type == 'cuda':
        result['accelerator'] = torch.cuda.get_rng_state_all()
    elif device.type == 'mps':
        result['accelerator'] = torch.mps.get_rng_state()
    return result


def _restore_rng(state, device):
    random.setstate(state['python'])
    np.random.set_state(state['numpy'])
    torch.set_rng_state(state['torch'])
    if device.type == 'cuda':
        torch.cuda.set_rng_state_all(state['accelerator'])
    elif device.type == 'mps':
        torch.mps.set_rng_state(state['accelerator'])


def run_training(cfg: TrainConfig) -> dict:
    """Own the process group only when this call initializes it."""
    world_size = int(os.environ.get('WORLD_SIZE', '1'))
    rank = int(os.environ.get('RANK', '0'))
    local_rank = int(os.environ.get('LOCAL_RANK', '0'))
    device = resolve_device(cfg.device)
    owned_group = False
    try:
        if world_size > 1:
            if device.type == 'mps':
                raise ValueError('DDP requires CPU or CUDA; use --device cpu on macOS')
            if device.type == 'cuda':
                torch.cuda.set_device(local_rank)
                device = torch.device('cuda', local_rank)
            if not dist.is_initialized():
                dist.init_process_group('nccl' if device.type == 'cuda' else 'gloo')
                owned_group = True
            if dist.get_world_size() != world_size or dist.get_rank() != rank:
                raise ValueError('Process group does not match WORLD_SIZE/RANK')
        return _run_training(cfg, device, world_size, rank, local_rank)
    finally:
        if owned_group:
            dist.destroy_process_group()


def _run_training(cfg, device, world_size, rank, local_rank) -> dict:
    """Train to max_steps (optimizer updates); return metrics and checkpoint path.

    Wall time is checked between microbatches and validation batches. An in-flight
    kernel and checkpoint I/O cannot be preempted; partial updates are discarded.
    """
    started = time.monotonic()
    if cfg.mode not in ('pretrain', 'sft') or cfg.dtype not in ('fp32', 'bf16', 'bf16-native'):
        raise ValueError('Invalid mode or dtype')
    if cfg.schedule not in ('wsd', 'cosine'):
        raise ValueError('schedule must be wsd or cosine')
    for name in ('seq_len', 'batch_size', 'grad_accum_steps', 'max_steps', 'eval_every', 'eval_batches', 'save_every', 'telemetry_every'):
        if getattr(cfg, name) < 1:
            raise ValueError(f'{name} must be positive')
    if cfg.warmup_steps < 0 or cfg.decay_steps < 0 or cfg.min_free_gb < 20:
        raise ValueError('Warmup/decay must be nonnegative; disk floor must be >=20 GiB')
    if not 0 <= cfg.min_lr_ratio <= 1 or cfg.learning_rate <= 0 or not 0 <= cfg.weight_decay <= 1:
        raise ValueError('Invalid learning rate or weight decay')
    if cfg.max_wall_minutes is not None and cfg.max_wall_minutes <= 0:
        raise ValueError('max_wall_minutes must be positive')
    if cfg.resume_from and cfg.init_from:
        raise ValueError('Choose resume_from or init_from')
    if any(step < 1 for step in cfg.milestone_steps) or cfg.target_tokens < 0:
        raise ValueError('Milestones must be positive and target_tokens nonnegative')
    if cfg.dtype != 'fp32' and device.type == 'cuda' and not torch.cuda.is_bf16_supported():
        raise ValueError('CUDA device does not support BF16; use --dtype fp32')
    output = Path(cfg.output_dir)
    if rank == 0:
        output.mkdir(parents=True, exist_ok=True)
    if world_size > 1:
        dist.barrier()
    floor = cfg.min_free_gb * 1024**3

    def disk_guard(extra=0):
        for path in (Path('.'), output):
            if shutil.disk_usage(path).free < floor + extra:
                raise RuntimeError(f'Disk floor: need {cfg.min_free_gb:g} GiB free plus checkpoint space at {path}; stopped without unsafe write')

    def expired():
        hit = cfg.max_wall_minutes is not None and time.monotonic() - started >= cfg.max_wall_minutes * 60
        if world_size > 1 and cfg.max_wall_minutes is not None:
            flag = torch.tensor(int(hit), device=device)
            dist.all_reduce(flag, op=dist.ReduceOp.MAX)
            hit = bool(flag.item())
        return hit

    disk_guard()
    random.seed(cfg.seed)
    np.random.seed(cfg.seed)
    torch.manual_seed(cfg.seed)
    root = Path(cfg.data_dir)
    has_binary_sft = cfg.mode == 'sft' and (root / 'train').is_dir() and any((root / 'train').rglob('*.sft.u16'))
    tokenizer = GaneshTokenizer() if (cfg.mode == 'sft' and not has_binary_sft) else None
    if cfg.mode == 'pretrain':
        train = PretrainShardDataset(root / 'train', cfg.seq_len, isolate_docs=cfg.isolate_pretrain_docs)
        val_dir = root / 'val' if (root / 'val').is_dir() else root / 'validation'
        val = PretrainShardDataset(val_dir, cfg.seq_len, isolate_docs=cfg.isolate_pretrain_docs)
        paths = sorted(root.rglob('*.u16'))
    elif has_binary_sft:
        train = BinaryPackedSFTDataset(root / 'train', cfg.seq_len)
        val_dir = root / 'val' if (root / 'val').is_dir() else root / 'validation'
        val = BinaryPackedSFTDataset(val_dir, cfg.seq_len)
        paths = sorted(root.rglob('*.sft.u16'))
    else:
        raw_train = SFTConversationDataset(root / 'train.jsonl', tokenizer, cfg.seq_len)
        raw_val = SFTConversationDataset(root / 'val.jsonl', tokenizer, cfg.seq_len)
        train = PackedSFTDataset(raw_train, cfg.seq_len, seed=cfg.seed) if cfg.pack_sft else raw_train
        val = PackedSFTDataset(raw_val, cfg.seq_len, seed=cfg.seed) if cfg.pack_sft else raw_val
        paths = [root / 'train.jsonl', root / 'val.jsonl']
    # Cross-VM invariant manifest (relative path + byte size; excludes mtime_ns so Spot preemption resume works on a fresh VM).
    manifest = [(str(p.relative_to(root)), p.stat().st_size) for p in paths]
    ctx_cap = max(4096, cfg.seq_len)
    model_cfg = GaneshConfig(max_seq_len=ctx_cap)
    if cfg.tiny_config:
        model_cfg = GaneshConfig(d_model=128, n_layer=2, n_heads=4, n_kv_heads=2, ffn_dim=256, max_seq_len=ctx_cap)
    dtype = torch.bfloat16 if cfg.dtype == 'bf16-native' else torch.float32
    source = cfg.resume_from or cfg.init_from
    raw_model = GaneshLM.from_pretrained(source, device=device, dtype=dtype) if source else GaneshLM(model_cfg).to(device=device, dtype=dtype)
    raw_model.gradient_checkpointing = bool(cfg.gradient_checkpointing)
    if cfg.init_from and cfg.seq_len > raw_model.config.max_seq_len:
        raw_model.config.max_seq_len = cfg.seq_len
    if cfg.seq_len > raw_model.config.max_seq_len:
        raise ValueError('seq_len exceeds checkpoint context length')
    groups = [{'params': [p for p in raw_model.parameters() if p.ndim >= 2], 'weight_decay': cfg.weight_decay},
              {'params': [p for p in raw_model.parameters() if p.ndim < 2], 'weight_decay': 0.0}]
    use_fused = (device.type == 'cuda')
    optimizer = torch.optim.AdamW(groups, lr=cfg.learning_rate, betas=(0.9, 0.95), eps=1e-8, fused=use_fused)
    step, cursor, tokens_seen, best_val_loss = 0, 0, 0, float('inf')
    if cfg.resume_from:
        state = torch.load(Path(cfg.resume_from) / 'trainer_state.pt', map_location='cpu', weights_only=False)
        mutable = {'resume_from', 'init_from', 'max_steps', 'decay_steps', 'eval_batches',
                   'output_dir', 'max_wall_minutes', 'save_every', 'eval_every', 'min_free_gb',
                   'stage_name', 'target_tokens', 'telemetry_file', 'telemetry_every',
                   'milestone_steps', 'rolling_keep', 'compile_model', 'gradient_checkpointing'}
        for key, value in asdict(cfg).items():
            if key not in mutable and state['config'].get(key, asdict(TrainConfig())[key]) != value:
                raise ValueError(f'Exact resume config mismatch: {key}')
        if state.get('world_size', 1) != world_size:
            raise ValueError('Exact resume requires unchanged world size')
        saved_device = state.get('devices', [state['device']])[rank]
        if state['manifest'] != manifest or saved_device != str(device):
            raise ValueError('Exact resume requires unchanged data and device')
        optimizer.load_state_dict(state['optimizer'])
        step, cursor, tokens_seen, best_val_loss = (state[k] for k in ('step', 'cursor', 'tokens_seen', 'best_val_loss'))
        _restore_rng(state.get('rng_by_rank', [state['rng']])[rank], device)

    if device.type == 'cuda':
        os.environ.setdefault('TORCHINDUCTOR_CACHE_DIR', f'/var/tmp/torchinductor_rank_{local_rank}')
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    engine_model = raw_model
    if cfg.compile_model and device.type == 'cuda' and world_size == 1:
        try:
            candidate = torch.compile(raw_model)
            dummy_x = torch.zeros((1, min(64, cfg.seq_len)), dtype=torch.long, device=device)
            dummy_y = torch.zeros_like(dummy_x)
            with torch.autocast('cuda', dtype=torch.bfloat16) if cfg.dtype == 'bf16' else nullcontext():
                _, d_loss = candidate(dummy_x, labels=dummy_y)
            d_loss.backward()
            raw_model.zero_grad(set_to_none=True)
            engine_model = candidate
            LOG.info('Single-GPU torch.compile warmup succeeded')
        except Exception as exc:
            raw_model.zero_grad(set_to_none=True)
            LOG.warning('torch.compile warmup failed (%s); falling back to eager FlashAttention-2', exc)
            engine_model = raw_model
    model = torch.nn.parallel.DistributedDataParallel(
        engine_model, device_ids=[local_rank] if device.type == 'cuda' else None,
    ) if world_size > 1 else engine_model
    initial_step, initial_tokens = step, tokens_seen
    current_loss, val_loss = None, None
    current_lr = optimizer.param_groups[0]['lr']
    last_ckpt = cfg.resume_from
    history = []

    def telemetry():
        if rank != 0 or not cfg.telemetry_file:
            return
        elapsed = time.monotonic() - started
        payload = {
            'stage': cfg.stage_name, 'mode': cfg.mode, 'step': step, 'max_steps': cfg.max_steps,
            'tokens_seen': tokens_seen, 'target_tokens': cfg.target_tokens,
            'tokens_per_sec': round((tokens_seen - initial_tokens) / max(elapsed, 1e-3), 1),
            'loss': current_loss, 'val_loss': val_loss,
            'best_val_loss': None if best_val_loss == float('inf') else best_val_loss,
            'lr': current_lr, 'world_size': world_size, 'device': str(device),
            'device_name': torch.cuda.get_device_name(local_rank) if device.type == 'cuda' else device.type,
            'elapsed_sec': round(elapsed, 1),
            'eta_sec': round((cfg.max_steps - step) * (elapsed / max(step - initial_step, 1)), 1)
                       if step > initial_step else None,
            'last_checkpoint': last_ckpt, 'updated_at': time.time(), 'history': history[-120:],
        }
        path = Path(cfg.telemetry_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream)
                stream.write('\n')
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def precision():
        return torch.autocast(device.type, dtype=torch.bfloat16) if cfg.dtype == 'bf16' else nullcontext()

    def save_local(reason, rank_states):
        # FP32 weights + two Adam moments, serialization margin; atomic directory publish.
        estimate = sum(p.numel() * p.element_size() for p in raw_model.parameters()) * 4 + 16 * 1024**2
        disk_guard(estimate)
        destination = output / f'step-{step:08d}-{reason}'
        if destination.exists():
            destination = output / f'{destination.name}-{time.time_ns()}'
        staging = Path(tempfile.mkdtemp(prefix='.checkpoint-', dir=output))
        try:
            raw_model.save_pretrained(staging, metadata={'step': step, 'tokens_seen': tokens_seen, 'reason': reason, 'mode': cfg.mode})
            torch.save({'optimizer': optimizer.state_dict(), 'step': step, 'cursor': cursor,
                        'tokens_seen': tokens_seen, 'best_val_loss': best_val_loss,
                        'config': asdict(cfg), 'manifest': manifest, 'device': str(device),
                        'rng': rank_states[0]['rng'], 'rng_by_rank': [s['rng'] for s in rank_states],
                        'world_size': world_size, 'devices': [s['device'] for s in rank_states]}, staging / 'trainer_state.pt')
            staging.rename(destination)
        except BaseException:
            shutil.rmtree(staging)
            raise
        if reason == 'periodic' and cfg.rolling_keep > 0:
            periodic = []
            for candidate in output.glob('step-*-periodic*'):
                metadata = candidate / 'metadata.json'
                if metadata.is_file() and json.loads(metadata.read_text()).get('reason') == 'periodic':
                    periodic.append(candidate)
            for candidate in sorted(periodic)[:-cfg.rolling_keep]:
                shutil.rmtree(candidate)
        elif reason == 'best':
            bests = []
            keep_best = max(1, cfg.rolling_keep) if cfg.rolling_keep > 0 else 1
            for candidate in output.glob('step-*-best*'):
                metadata = candidate / 'metadata.json'
                if metadata.is_file() and json.loads(metadata.read_text()).get('reason') == 'best':
                    bests.append(candidate)
            for candidate in sorted(bests)[:-keep_best]:
                shutil.rmtree(candidate)
        return str(destination)

    def save(reason):
        nonlocal last_ckpt
        local_state = {'rng': _rng_state(device), 'device': str(device)}
        rank_states = [local_state]
        if world_size > 1:
            dist.barrier()
            rank_states = [None] * world_size
            dist.all_gather_object(rank_states, local_state)
        result = [None, None]
        if rank == 0:
            try:
                result[0] = save_local(reason, rank_states)
            except Exception as exc:
                result[1] = f'{type(exc).__name__}: {exc}'
        if world_size > 1:
            dist.broadcast_object_list(result, src=0)
            dist.barrier()
        if result[1] is not None:
            raise RuntimeError(f'Checkpoint failed: {result[1]}')
        last_ckpt = result[0]
        return last_ckpt

    def row_index(position):
        # A bijective affine permutation per epoch, constant-memory even at billions of tokens.
        epoch, offset = divmod(position, len(train))
        rng = random.Random(cfg.seed + epoch)
        stride = rng.randrange(1, len(train) + 1)
        while math.gcd(stride, len(train)) != 1:
            stride = stride % len(train) + 1
        return (offset * stride + rng.randrange(len(train))) % len(train)

    telemetry()
    reason = 'complete'
    model.train()
    while step < cfg.max_steps:
        if step % 20 == 0:
            disk_guard()
        if expired():
            reason = 'wall-time'
            break
        optimizer.zero_grad(set_to_none=True)
        start_cursor, start_rng = cursor, _rng_state(device)
        supervised, update_tokens, loss_sum = 0, 0, 0.0
        interrupted = False
        step_micro_indices = None
        if hasattr(train, 'lengths'):
            span = world_size * cfg.grad_accum_steps * cfg.batch_size
            drawn = [row_index(cursor + k) for k in range(span)]
            drawn.sort(key=lambda idx: train.lengths[idx])
            per_step = world_size * cfg.batch_size
            step_micro_indices = [
                drawn[m * per_step + rank * cfg.batch_size : m * per_step + (rank + 1) * cfg.batch_size]
                for m in range(cfg.grad_accum_steps)
            ]
        for microstep in range(cfg.grad_accum_steps):
            if expired():
                interrupted = True
                break
            if step_micro_indices is not None:
                idxs = step_micro_indices[microstep]
            else:
                idxs = [row_index(cursor + rank * cfg.batch_size + j) for j in range(cfg.batch_size)]
            batch = collate_batch([train[idx] for idx in idxs])
            cursor += world_size * cfg.batch_size
            count = int((batch['labels'] != IGNORE_INDEX).sum())
            update_tokens += int((batch['input_ids'] != 32767).sum())
            batch = {k: v.to(device) for k, v in batch.items()}
            sync = model.no_sync() if world_size > 1 and microstep < cfg.grad_accum_steps - 1 else nullcontext()
            with sync:
                with precision():
                    _, loss = model(**batch)
                finite = torch.isfinite(loss).to(dtype=torch.int32)
                if world_size > 1:
                    dist.all_reduce(finite, op=dist.ReduceOp.MIN)
                if not finite.item():
                    raise FloatingPointError(f'Nonfinite loss at step {step}; last checkpoint remains valid')
                (loss * count).backward()
            loss_sum += loss.item() * count
            supervised += count
        if interrupted or expired():
            cursor = start_cursor
            _restore_rng(start_rng, device)
            optimizer.zero_grad(set_to_none=True)
            reason = 'wall-time'
            break
        if world_size > 1:
            totals = torch.tensor([supervised, update_tokens, loss_sum], dtype=torch.float64, device=device)
            dist.all_reduce(totals, op=dist.ReduceOp.SUM)
            supervised, update_tokens, loss_sum = totals.tolist()
            update_tokens = int(update_tokens)
        for p in raw_model.parameters():
            if p.grad is not None:
                if world_size > 1:
                    # Undo DDP's rank average, then normalize by global target tokens.
                    p.grad.mul_(world_size / supervised)
                else:
                    p.grad.div_(supervised)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
        lr = cfg.learning_rate * lr_multiplier(cfg, step)
        for group in optimizer.param_groups:
            group['lr'] = lr
        optimizer.step()
        if device.type == 'mps':
            torch.mps.empty_cache()
        step += 1
        tokens_seen += update_tokens
        current_loss, current_lr = loss_sum / supervised, lr
        if rank == 0:
            tps = round((tokens_seen - initial_tokens) / max(time.monotonic() - started, 1e-3), 1)
            LOG.info('step=%d loss=%.5f lr=%.6g tokens=%d tok/s=%.1f', step, current_loss, lr, tokens_seen, tps)
            history.append({'step': step, 'loss': current_loss, 'val_loss': val_loss,
                            'lr': lr, 'tokens_seen': tokens_seen, 'tokens_per_sec': tps})
            history = history[-120:]
        if step % cfg.eval_every == 0 and not expired():
            model.eval()
            total_loss, total_count = 0.0, 0
            val_stride = (7919 % len(val)) or 1 if len(val) > 1 else 1
            while len(val) > 1 and math.gcd(val_stride, len(val)) != 1:
                val_stride = val_stride % len(val) + 1
            with torch.no_grad():
                for start in range(0, min(len(val), cfg.eval_batches * cfg.batch_size), cfg.batch_size):
                    if expired():
                        break
                    batch = collate_batch([
                        val[(i * val_stride) % len(val)]
                        for i in range(start, min(start + cfg.batch_size, len(val)))
                    ])
                    count = int((batch['labels'] != IGNORE_INDEX).sum())
                    with precision():
                        _, loss = model(**{k: v.to(device) for k, v in batch.items()})
                    finite = torch.isfinite(loss).to(dtype=torch.int32)
                    if world_size > 1:
                        dist.all_reduce(finite, op=dist.ReduceOp.MIN)
                    if not finite.item():
                        raise FloatingPointError('Nonfinite validation loss')
                    total_loss += loss.item() * count
                    total_count += count
            model.train()
            if world_size > 1:
                totals = torch.tensor([total_loss, total_count], dtype=torch.float64, device=device)
                dist.all_reduce(totals, op=dist.ReduceOp.SUM)
                total_loss, total_count = totals.tolist()
            if total_count and not expired():
                val_loss = total_loss / total_count
                if val_loss < best_val_loss:
                    best_val_loss = val_loss
                    save('best')
            if history:
                history[-1]['val_loss'] = val_loss
            telemetry()
        if step in cfg.milestone_steps:
            save('milestone')
        if step % cfg.save_every == 0 and not expired():
            save('periodic')
        if step % cfg.telemetry_every == 0:
            telemetry()
    if expired():
        reason = 'wall-time'
    checkpoint = save(reason)
    telemetry()
    return {'step': step, 'tokens_seen': tokens_seen, 'best_val_loss': best_val_loss,
            'val_loss': val_loss, 'checkpoint': checkpoint, 'reason': reason}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    defaults = TrainConfig()
    for name, value in asdict(defaults).items():
        flag = '--' + name.replace('_', '-')
        if isinstance(value, bool):
            parser.add_argument(
                flag,
                action=argparse.BooleanOptionalAction if value else 'store_true',
                default=value,
            )
        elif name == 'milestone_steps':
            parser.add_argument(flag, type=lambda text: tuple(int(x.strip()) for x in text.split(',') if x.strip()), default=value)
        else:
            kind = float if name == 'max_wall_minutes' else str if value is None else type(value)
            parser.add_argument(flag, type=kind, default=value)
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    result = run_training(TrainConfig(**vars(parser.parse_args())))
    if int(os.environ.get('RANK', '0')) == 0:
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
