"""Single-device reference-cached anchored DPO with exact checkpoint resume.

Reference sums are FP32 CPU tensors, computed once before optimizer creation and
saved with optimizer/cursor/RNG state. Resume never redefines the reference using
the updated policy. Exact replay requires the same device and software. Load
only trusted local checkpoints (dpo_state.pt contains pickled optimizer state).
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import math
from pathlib import Path
import random
import shutil
import tempfile
import time

import torch
import torch.nn.functional as F
from torch.utils.data import Dataset

from ganesh_core.data_audit import encode_dpo_row
from ganesh_core.model import GaneshConfig, GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.trainer import collate_batch, resolve_device, _rng_state, _restore_rng

LOG = logging.getLogger(__name__)


@dataclass
class DPOConfig:
    data_dir: str
    output_dir: str
    init_from: str | None
    resume_from: str | None = None
    device: str = 'auto'
    dtype: str = 'bf16'
    seq_len: int = 2048
    batch_size: int = 2
    grad_accum_steps: int = 8
    max_steps: int = 0
    learning_rate: float = 5e-6
    min_lr_ratio: float = 0.1
    warmup_steps: int = 30
    beta: float = 0.1
    anchor_weight: float = 0.15
    eval_every: int = 100
    eval_batches: int = 20
    save_every: int = 200
    rolling_keep: int = 2
    min_free_gb: float = 20.0
    max_wall_minutes: float | None = None
    seed: int = 42
    tiny_config: bool = False
    gradient_checkpointing: bool = False
    stage_name: str = 'dpo'
    telemetry_file: str | None = None
    telemetry_every: int = 10


class DPODataset(Dataset):
    """Store byte offsets, not all tokenized pairs; malformed rows fail loudly.

    Content quality auditing is explicit: rejected responses can deliberately
    contain undesirable behavior, so training does not silently filter them.
    """
    def __init__(self, path, tokenizer, seq_len):
        self.path, self.tokenizer, self.seq_len = Path(path), tokenizer, seq_len
        self.offsets = []
        digest = hashlib.sha256()
        with self.path.open('rb') as stream:
            line_number = 0
            while True:
                offset, line = stream.tell(), stream.readline()
                if not line:
                    break
                line_number += 1
                digest.update(line)
                try:
                    self._encode(line)
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    raise ValueError(f'{path}:{line_number}: {exc}') from exc
                self.offsets.append(offset)
        if not self.offsets:
            raise ValueError(f'Empty preference dataset: {path}')
        self.digest = digest.hexdigest()

    def _encode(self, line):
        return encode_dpo_row(json.loads(line), self.tokenizer, self.seq_len)

    def __len__(self):
        return len(self.offsets)

    def __getitem__(self, index):
        with self.path.open('rb') as stream:
            stream.seek(self.offsets[index])
            return self._encode(stream.readline())


def _objective(chosen, rejected, counts, ref_chosen, ref_rejected, cfg):
    logratios = (chosen - rejected) - (ref_chosen - ref_rejected)
    dpo_loss = -F.logsigmoid(cfg.beta * logratios).mean()
    anchor = (-chosen / counts).mean()
    loss = dpo_loss + cfg.anchor_weight * anchor
    return loss, {'loss': loss.item(), 'dpo_loss': dpo_loss.item(),
                  'nll_anchor': anchor.item(),
                  'reward_accuracy': float((logratios > 0).float().mean().item())}


def run_dpo_training(cfg: DPOConfig) -> dict:
    started = time.monotonic()
    for key in ('seq_len', 'batch_size', 'grad_accum_steps', 'eval_every', 'eval_batches', 'save_every', 'telemetry_every'):
        if getattr(cfg, key) < 1:
            raise ValueError(f'{key} must be positive')
    if cfg.dtype not in ('fp32', 'bf16'):
        raise ValueError('dtype must be fp32 or bf16')
    if not math.isfinite(cfg.min_free_gb) or cfg.min_free_gb < 20:
        raise ValueError('min_free_gb must be >=20 GiB')
    if cfg.rolling_keep < 1 or cfg.warmup_steps < 0:
        raise ValueError('rolling_keep must be positive; warmup_steps must be nonnegative')
    if not all(math.isfinite(x) for x in (cfg.learning_rate, cfg.beta, cfg.anchor_weight, cfg.min_lr_ratio)) or cfg.learning_rate <= 0 or cfg.beta <= 0 or cfg.anchor_weight < 0 or not 0 <= cfg.min_lr_ratio <= 1:
        raise ValueError('Invalid learning rate, beta, anchor weight or min_lr_ratio')
    if cfg.max_wall_minutes is not None and (not math.isfinite(cfg.max_wall_minutes) or cfg.max_wall_minutes <= 0):
        raise ValueError('max_wall_minutes must be positive')
    if not cfg.init_from and not cfg.resume_from and not cfg.tiny_config:
        raise ValueError('init_from is required except for tiny smoke tests')
    device = resolve_device(cfg.device)
    if cfg.dtype == 'bf16' and device.type == 'cuda' and not torch.cuda.is_bf16_supported():
        raise ValueError('CUDA BF16 unavailable; use fp32')
    output = Path(cfg.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    floor = cfg.min_free_gb * 1024**3

    def disk_guard(extra=0):
        paths = [Path.cwd(), output]
        if cfg.telemetry_file:
            parent = Path(cfg.telemetry_file).absolute().parent
            while not parent.exists():
                parent = parent.parent
            paths.append(parent)
        for path in paths:
            if shutil.disk_usage(path).free < floor + extra:
                raise RuntimeError(f'Disk floor: need {cfg.min_free_gb:g} GiB plus write space at {path}')

    def expired():
        return cfg.max_wall_minutes is not None and time.monotonic() - started >= cfg.max_wall_minutes * 60

    def precision():
        return torch.autocast(device.type, dtype=torch.bfloat16) if cfg.dtype == 'bf16' else nullcontext()

    disk_guard()
    random.seed(cfg.seed)
    torch.manual_seed(cfg.seed)
    tokenizer = GaneshTokenizer()
    root = Path(cfg.data_dir)
    datasets = {s: DPODataset(root / f'{s}.jsonl', tokenizer, cfg.seq_len) for s in ('train', 'val')}
    train, val = datasets['train'], datasets['val']
    max_steps = cfg.max_steps if cfg.max_steps > 0 else math.ceil(len(train) / (cfg.batch_size * cfg.grad_accum_steps))
    # Hash only inputs that determine cached sums; no separate manifest files.
    fingerprint = {s: d.digest for s, d in datasets.items()}
    fingerprint['tokenizer'] = hashlib.sha256(repr(sorted(tokenizer.enc._mergeable_ranks.items())).encode() + repr(sorted(tokenizer.special_tokens.items())).encode()).hexdigest()
    state = None
    if cfg.resume_from:
        state = torch.load(Path(cfg.resume_from) / 'dpo_state.pt', map_location='cpu', weights_only=False)
        mutable = {'data_dir', 'output_dir', 'init_from', 'resume_from', 'device', 'max_wall_minutes',
                   'eval_every', 'eval_batches', 'save_every', 'rolling_keep', 'min_free_gb',
                   'stage_name', 'telemetry_file', 'telemetry_every'}
        for key, value in asdict(cfg).items():
            if key not in mutable and state['config'][key] != value:
                raise ValueError(f'Exact resume config mismatch: {key}')
        if state['fingerprint'] != fingerprint or state['device'] != str(device) or state['max_steps'] != max_steps:
            raise ValueError('Exact resume requires unchanged data, tokenizer, device and schedule')
    source = cfg.resume_from or cfg.init_from
    if source:
        raw_model = GaneshLM.from_pretrained(source, device=device, dtype=torch.float32)
    else:
        raw_model = GaneshLM(GaneshConfig(d_model=32, n_layer=1, n_heads=2, n_kv_heads=1,
                                         ffn_dim=64, max_seq_len=cfg.seq_len)).to(device)
    if cfg.seq_len > raw_model.config.max_seq_len:
        raise ValueError('seq_len exceeds checkpoint context length')
    raw_model.gradient_checkpointing = cfg.gradient_checkpointing

    def pair_logps(dataset, indices):
        rows = [dataset[i] for i in indices]
        sums, counts = [], []
        for branch in (0, 1):
            batch = {k: v.to(device) for k, v in collate_batch([r[branch] for r in rows], tokenizer.pad_id).items()}
            with precision():
                logp, count = raw_model.sequence_logprobs(**batch)
            sums.append(logp)
            counts.append(count)
        return sums[0], sums[1], counts[0]

    # No optimizer (and no second model) exists during the reference pass.
    raw_model.eval()
    references = {}
    if state is None:
        ref_bs = cfg.batch_size if cfg.tiny_config else (max(cfg.batch_size, 4) if device.type == 'mps' else max(cfg.batch_size, 16))
        with torch.no_grad():
            for split, dataset in datasets.items():
                refs = torch.empty((len(dataset), 2), dtype=torch.float32, device='cpu')
                for start in range(0, len(dataset), ref_bs):
                    if expired():
                        raise TimeoutError('Wall limit during reference caching; no policy updates performed')
                    end = min(start + ref_bs, len(dataset))
                    chosen, rejected, _ = pair_logps(dataset, range(start, end))
                    refs[start:end] = torch.stack((chosen, rejected), dim=1).detach().float().cpu()
                    if device.type == 'mps' and (end % (ref_bs * 4) == 0 or end == len(dataset)):
                        torch.mps.empty_cache()
                    if start == 0 or (end % (ref_bs * 50) == 0) or end == len(dataset):
                        LOG.info('Reference cache [%s]: %d/%d pairs (%.1fs)', split, end, len(dataset), time.monotonic() - started)
                if not torch.isfinite(refs).all():
                    raise FloatingPointError('Nonfinite reference sums')
                references[split] = refs
                LOG.info('Cached %s reference sums: %d pairs, %d bytes', split, len(dataset), refs.numel() * refs.element_size())
    else:
        references = state['references']
        for split, dataset in datasets.items():
            refs = references[split]
            if refs.shape != (len(dataset), 2) or refs.dtype != torch.float32 or refs.device.type != 'cpu' or not torch.isfinite(refs).all():
                raise ValueError('Invalid reference cache')
    optimizer = torch.optim.AdamW(raw_model.parameters(), lr=cfg.learning_rate,
                                  betas=(0.9, 0.95), eps=1e-8, fused=device.type == 'cuda')
    step, cursor, best_val_loss = 0, 0, float('inf')
    if state is not None:
        optimizer.load_state_dict(state['optimizer'])
        step, cursor, best_val_loss = state['step'], state['cursor'], state['best_val_loss']
        _restore_rng(state['rng'], device)
    metrics = state.get('metrics', {}) if state else {}
    val_metrics = state.get('val_metrics', {}) if state else {}
    last_checkpoint = cfg.resume_from

    def save(reason):
        nonlocal last_checkpoint
        estimate = sum(p.numel() * p.element_size() for p in raw_model.parameters()) * 4
        estimate += sum(r.numel() * r.element_size() for r in references.values()) + 16 * 1024**2
        disk_guard(estimate)
        dest = output / f'step-{step:08d}-{reason}-{time.time_ns()}'
        staging = Path(tempfile.mkdtemp(prefix='.dpo-', dir=output))
        try:
            raw_model.save_pretrained(staging, metadata={'step': step, 'reason': reason, 'mode': 'dpo'})
            torch.save({'config': asdict(cfg), 'max_steps': max_steps, 'step': step, 'cursor': cursor,
                        'best_val_loss': best_val_loss, 'optimizer': optimizer.state_dict(),
                        'references': references, 'fingerprint': fingerprint, 'device': str(device),
                        'rng': _rng_state(device), 'metrics': metrics, 'val_metrics': val_metrics}, staging / 'dpo_state.pt')
            staging.rename(dest)
        except BaseException:
            shutil.rmtree(staging)
            raise
        last_checkpoint = str(dest)
        if reason in ('periodic', 'best'):
            candidates = []
            for p in output.glob(f'step-*-{reason}-*'):
                meta = p / 'metadata.json'
                if meta.is_file() and json.loads(meta.read_text()).get('mode') == 'dpo':
                    candidates.append(p)
            for p in sorted(candidates)[:-cfg.rolling_keep]:
                shutil.rmtree(p)
        return last_checkpoint

    def telemetry():
        if not cfg.telemetry_file:
            return
        disk_guard(1024**2)
        path = Path(cfg.telemetry_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {'stage': cfg.stage_name, 'mode': 'dpo', 'step': step, 'max_steps': max_steps,
                   **metrics, 'validation': val_metrics, 'last_checkpoint': last_checkpoint,
                   'elapsed_sec': time.monotonic() - started, 'updated_at': time.time()}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, allow_nan=False)
                stream.write('\n')
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def objective(dataset, split, indices):
        chosen, rejected, counts = pair_logps(dataset, indices)
        refs = references[split][list(indices)].to(device)
        loss, values = _objective(chosen, rejected, counts, refs[:, 0], refs[:, 1], cfg)
        if not torch.isfinite(loss):
            raise FloatingPointError('Nonfinite DPO loss; previous checkpoint remains valid')
        return loss, values

    def row_index(position):
        epoch, offset = divmod(position, len(train))
        rng = random.Random(cfg.seed + epoch)
        stride = rng.randrange(1, len(train) + 1)
        while math.gcd(stride, len(train)) != 1:
            stride = stride % len(train) + 1
        return (offset * stride + rng.randrange(len(train))) % len(train)

    telemetry()
    raw_model.train()
    reason = 'complete'
    while step < max_steps:
        disk_guard()
        if expired():
            reason = 'wall-time'
            break
        start_cursor, rng = cursor, _rng_state(device)
        # Finish each epoch without duplicating examples to fill the final update.
        pair_count = min(cfg.batch_size * cfg.grad_accum_steps, len(train) - cursor % len(train))
        optimizer.zero_grad(set_to_none=True)
        totals = {}
        consumed = 0
        while consumed < pair_count and not expired():
            n = min(cfg.batch_size, pair_count - consumed)
            indices = [row_index(cursor + i) for i in range(n)]
            loss, values = objective(train, 'train', indices)
            (loss * (n / pair_count)).backward()
            for key, value in values.items():
                totals[key] = totals.get(key, 0.0) + value * n / pair_count
            cursor += n
            consumed += n
        if expired():
            cursor = start_cursor
            _restore_rng(rng, device)
            optimizer.zero_grad(set_to_none=True)
            reason = 'wall-time'
            break
        torch.nn.utils.clip_grad_norm_(raw_model.parameters(), 1.0, error_if_nonfinite=True)
        if step < cfg.warmup_steps:
            factor = (step + 1) / cfg.warmup_steps
        else:
            progress = min(1.0, (step - cfg.warmup_steps) / max(1, max_steps - cfg.warmup_steps - 1))
            factor = cfg.min_lr_ratio + (1 - cfg.min_lr_ratio) * (1 + math.cos(math.pi * progress)) / 2
        lr = cfg.learning_rate * factor
        for group in optimizer.param_groups:
            group['lr'] = lr
        optimizer.step()
        if device.type == 'mps':
            torch.mps.empty_cache()
        step += 1
        metrics = {**totals, 'lr': lr}
        LOG.info('step=%d loss=%.6f dpo_loss=%.6f nll_anchor=%.6f reward_accuracy=%.4f lr=%.6g',
                 step, metrics['loss'], metrics['dpo_loss'], metrics['nll_anchor'], metrics['reward_accuracy'], lr)
        if (step % cfg.eval_every == 0 or step == max_steps) and not expired():
            raw_model.eval()
            totals, count = {}, 0
            with torch.no_grad():
                for start in range(0, min(len(val), cfg.eval_batches * cfg.batch_size), cfg.batch_size):
                    if expired():
                        break
                    indices = list(range(start, min(start + cfg.batch_size, len(val))))
                    _, values = objective(val, 'val', indices)
                    for key, value in values.items():
                        totals[key] = totals.get(key, 0.0) + value * len(indices)
                    count += len(indices)
            raw_model.train()
            if count and not expired():
                val_metrics = {k: v / count for k, v in totals.items()}
                LOG.info('validation step=%d loss=%.6f reward_accuracy=%.4f', step, val_metrics['loss'], val_metrics['reward_accuracy'])
                if val_metrics['loss'] < best_val_loss:
                    best_val_loss = val_metrics['loss']
                    save('best')
        if step % cfg.save_every == 0 and not expired():
            save('periodic')
        if step % cfg.telemetry_every == 0:
            telemetry()
    if expired():
        reason = 'wall-time'
    checkpoint = save(reason)
    telemetry()
    return {'step': step, 'max_steps': max_steps, 'pairs_seen': cursor, **metrics,
            'validation': val_metrics, 'best_val_loss': best_val_loss if math.isfinite(best_val_loss) else None,
            'checkpoint': checkpoint, 'reason': reason}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    defaults = asdict(DPOConfig('data', 'checkpoints/dpo', None))
    for name, value in defaults.items():
        flag = '--' + name.replace('_', '-')
        if isinstance(value, bool):
            parser.add_argument(flag, action='store_true', default=value)
        else:
            kind = float if name == 'max_wall_minutes' else str if value is None else type(value)
            parser.add_argument(flag, type=kind, default=value)
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    print(json.dumps(run_dpo_training(DPOConfig(**vars(parser.parse_args()))), indent=2))


if __name__ == '__main__':
    main()
