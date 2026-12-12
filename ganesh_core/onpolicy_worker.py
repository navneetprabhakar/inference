"""Multi-GPU On-Policy Rollout Collector & RSO-DPO Dataset Assembler (`ganesh_core/onpolicy_worker.py`).

Shards `onpolicy_v3_specs.jsonl` across all available GPUs (`CUDA_VISIBLE_DEVICES` / `mp.Process`),
samples `G` completions per prompt directly from the newly trained Stage-2 SFT checkpoint,
grades every completion deterministically via `ganesh_core.verifiers`, and builds `dpo_v3_active/{train,val}.jsonl`
combining on-policy verified pairs (`2x` weighted) with `dpo_v3_seed` anchor pairs.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import multiprocessing as mp
from pathlib import Path
import random
import time
from typing import Any

import torch

from ganesh_core.data_audit import audit_dpo_row
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import RolloutVerifySpec, collect_onpolicy_dpo_pairs


def _gpu_shard_worker(
    rank: int,
    world_size: int,
    ckpt_dir: str,
    specs_raw: list[dict[str, Any]],
    out_file: str,
    num_rollouts: int,
    temperature: float,
    max_new_tokens: int,
) -> None:
    device = f"cuda:{rank}" if torch.cuda.is_available() and torch.cuda.device_count() > rank else (
        "mps" if torch.backends.mps.is_available() else "cpu"
    )
    tok = GaneshTokenizer()
    dtype = torch.bfloat16 if device.startswith("cuda") else None
    model = GaneshLM.from_pretrained(ckpt_dir, device=device, dtype=dtype).eval()

    my_raw = specs_raw[rank::world_size]
    my_specs = [
        RolloutVerifySpec(
            category=r["category"],
            prompt_messages=r["prompt_messages"],
            tools=r.get("tools"),
            verifier_kind=r["verifier_kind"],
            verifier_kwargs=r["verifier_kwargs"],
        )
        for r in my_raw
    ]
    res = collect_onpolicy_dpo_pairs(
        model,
        tok,
        my_specs,
        num_rollouts=num_rollouts,
        temperature=temperature,
        top_p=0.92,
        max_new_tokens=max_new_tokens,
        max_seq_len=2048,
    )
    Path(out_file).write_text(json.dumps(res, ensure_ascii=False) + "\n", encoding="utf-8")


def run_parallel_onpolicy_collection(
    *,
    sft_checkpoint: Path,
    specs_path: Path,
    seed_dpo_dir: Path,
    active_dpo_dir: Path,
    summary_out: Path,
    gpu_count: int = 4,
    num_rollouts: int = 6,
    temperature: float = 0.75,
    max_new_tokens: int = 180,
    max_prompts: int = 2000,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    with specs_path.open("r", encoding="utf-8") as fh:
        raw_lines = [json.loads(ln) for ln in fh if ln.strip()]
    rng = random.Random(20261211)
    rng.shuffle(raw_lines)
    if max_prompts > 0 and len(raw_lines) > max_prompts:
        raw_lines = raw_lines[:max_prompts]

    n_workers = min(max(1, gpu_count), torch.cuda.device_count() if torch.cuda.is_available() else 1)
    active_dpo_dir.mkdir(parents=True, exist_ok=True)
    shard_files = [active_dpo_dir / f".onpol_rank_{r}.json" for r in range(n_workers)]

    if n_workers == 1:
        _gpu_shard_worker(
            0, 1, str(sft_checkpoint), raw_lines, str(shard_files[0]), num_rollouts, temperature, max_new_tokens
        )
    else:
        ctx = mp.get_context("spawn")
        procs = []
        for r in range(n_workers):
            p = ctx.Process(
                target=_gpu_shard_worker,
                args=(
                    r,
                    n_workers,
                    str(sft_checkpoint),
                    raw_lines,
                    str(shard_files[r]),
                    num_rollouts,
                    temperature,
                    max_new_tokens,
                ),
            )
            p.start()
            procs.append(p)
        for p in procs:
            p.join()
            if p.exitcode != 0:
                raise RuntimeError(f"On-policy rollout worker exited with code {p.exitcode}")

    tok = GaneshTokenizer()
    onpol_pairs: list[dict[str, Any]] = []
    agg_stats: Counter = Counter()
    for sf in shard_files:
        payload = json.loads(sf.read_text(encoding="utf-8"))
        for k, v in payload["stats"].items():
            agg_stats[k] += int(v)
        for pair in payload["pairs"]:
            if audit_dpo_row(pair, tok, max_seq_len=2048)[0]:
                onpol_pairs.append(pair)
        sf.unlink(missing_ok=True)

    rng.shuffle(onpol_pairs)
    n_val_onpol = min(120, max(20, len(onpol_pairs) // 12)) if len(onpol_pairs) >= 40 else 0
    onpol_val = onpol_pairs[:n_val_onpol]
    onpol_train = onpol_pairs[n_val_onpol:]

    with (seed_dpo_dir / "train.jsonl").open("r", encoding="utf-8") as fh:
        seed_train = [json.loads(ln) for ln in fh if ln.strip()]
    with (seed_dpo_dir / "val.jsonl").open("r", encoding="utf-8") as fh:
        seed_val = [json.loads(ln) for ln in fh if ln.strip()]
    # Keep a balanced anchor of 3,200 seed pairs + 2x upweighted pure on-policy verified pairs
    rng.shuffle(seed_train)
    kept_seed = seed_train[:3200]
    merged_train = kept_seed + (onpol_train * 2)
    rng.shuffle(merged_train)
    merged_val = seed_val + onpol_val

    (active_dpo_dir / "train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in merged_train),
        encoding="utf-8",
    )
    (active_dpo_dir / "val.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in merged_val),
        encoding="utf-8",
    )

    summary = {
        "workers": n_workers,
        "num_rollouts": num_rollouts,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "rollout_stats": dict(agg_stats),
        "onpolicy_pairs_unique": len(onpol_pairs),
        "onpolicy_by_cat": dict(Counter(p.get("category", "unknown") for p in onpol_pairs)),
        "active_dpo_train": len(merged_train),
        "active_dpo_val": len(merged_val),
    }
    summary_out.parent.mkdir(parents=True, exist_ok=True)
    summary_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("ONPOLICY_DPO_READY:", json.dumps(summary, indent=2), flush=True)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sft-checkpoint", type=Path, required=True)
    ap.add_argument("--specs-path", type=Path, required=True)
    ap.add_argument("--seed-dpo-dir", type=Path, required=True)
    ap.add_argument("--active-dpo-dir", type=Path, required=True)
    ap.add_argument("--summary-out", type=Path, required=True)
    ap.add_argument("--gpu-count", type=int, default=4)
    ap.add_argument("--num-rollouts", type=int, default=6)
    ap.add_argument("--temperature", type=float, default=0.75)
    ap.add_argument("--max-new-tokens", type=int, default=180)
    ap.add_argument("--max-prompts", type=int, default=2000)
    args = ap.parse_args()
    run_parallel_onpolicy_collection(
        sft_checkpoint=args.sft_checkpoint,
        specs_path=args.specs_path,
        seed_dpo_dir=args.seed_dpo_dir,
        active_dpo_dir=args.active_dpo_dir,
        summary_out=args.summary_out,
        gpu_count=args.gpu_count,
        num_rollouts=args.num_rollouts,
        temperature=args.temperature,
        max_new_tokens=args.max_new_tokens,
        max_prompts=args.max_prompts,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
