"""Offline local packer converting SFT `train.jsonl` / `val.jsonl` into TPU `.sft.u16` shards.

Runs locally on macOS/CPU ($0.00) using `GaneshTokenizer` and `PackedSFTDataset` so TPU VMs
require zero PyTorch or SentencePiece dependencies while preserving exact `-100` prompt masking,
`<|bos|>` (`32759`) document isolation, and `0`-based intra-conversation RoPE resets.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil

import numpy as np

from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX
from ganesh_core.trainer import PackedSFTDataset, SFTConversationDataset
from .data import SFT_IGNORE_U16


def pack_split(jsonl_path: Path, out_shard: Path, tok: GaneshTokenizer, seq_len: int, seed: int) -> dict:
    base = SFTConversationDataset(jsonl_path, tok, seq_len)
    packed = PackedSFTDataset(base, seq_len, seed=seed)
    n_win = len(packed)
    arr = np.empty((n_win, 2, seq_len), dtype="<u2")
    sup_tokens = 0
    nonpad_tokens = 0
    for i in range(n_win):
        row = packed[i]
        ids = np.asarray(row["input_ids"], dtype=np.int64)
        lbl = np.asarray(row["labels"], dtype=np.int64)
        if ids.shape != (seq_len,) or lbl.shape != (seq_len,):
            raise ValueError("Packed SFT row shape mismatch")
        if int(ids.max()) >= 32768 or int(ids.min()) < 0:
            raise ValueError("Out-of-vocabulary input_id in SFT pack")
        valid_mask = lbl != IGNORE_INDEX
        if np.any(valid_mask) and (int(lbl[valid_mask].max()) >= 32768 or int(lbl[valid_mask].min()) < 0):
            raise ValueError("Out-of-vocabulary supervised label in SFT pack")
        arr[i, 0, :] = ids.astype("<u2")
        arr[i, 1, :] = np.where(valid_mask, lbl, SFT_IGNORE_U16).astype("<u2")
        sup_tokens += int(np.count_nonzero(valid_mask))
        nonpad_tokens += int(np.count_nonzero(ids != 32767))

    out_shard.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(out_shard.parent).free < arr.nbytes + (20 << 30):
        raise OSError("Packing SFT shard would violate 20 GiB free disk floor")
    arr.tofile(out_shard)
    with out_shard.open("rb") as fh:
        sha = hashlib.file_digest(fh, "sha256").hexdigest()
    return {
        "conversations": len(base),
        "skipped_conversations": base.skipped_rows,
        "windows": n_win,
        "nonpad_tokens": nonpad_tokens,
        "supervised_tokens": sup_tokens,
        "bytes": out_shard.stat().st_size,
        "sha256": sha,
    }


def pack_sft_directory(data_dir: Path, out_dir: Path, *, seq_len: int = 4096, seed: int = 42) -> dict:
    if seq_len % 128 != 0 or seq_len < 128:
        raise ValueError("TPU seq_len must be a multiple of 128 >= 128")
    tok = GaneshTokenizer()
    out_dir.mkdir(parents=True, exist_ok=True)
    train_stats = pack_split(data_dir / "train.jsonl", out_dir / "train/shard-00000.sft.u16", tok, seq_len, seed)
    val_stats = pack_split(data_dir / "val.jsonl", out_dir / "val/shard-00000.sft.u16", tok, seq_len, seed)
    manifest = {
        "mode": "sft",
        "seq_len": seq_len,
        "seed": seed,
        "source_dir": str(data_dir),
        "splits": {"train": train_stats, "val": val_stats},
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("--data-dir", type=Path, required=True, help="Directory with train.jsonl and val.jsonl")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output directory for .sft.u16 shards")
    ap.add_argument("--seq-len", type=int, default=4096)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)
    manifest = pack_sft_directory(args.data_dir, args.out_dir, seq_len=args.seq_len, seed=args.seed)
    print(json.dumps(manifest, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
