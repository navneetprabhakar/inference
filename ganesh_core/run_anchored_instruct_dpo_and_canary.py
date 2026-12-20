"""Post-SFT Local M4 (`$0.00`) SFT-Anchored RSO-DPO + 3-Suite Non-Regression Gate for `ganesh-instruct-360m-unified-v3`.

Executes:
  1. Baseline evaluation of `ganesh-instruct-360m-unified-v3-sft` across `Confirm-240`, `Orchestrator-600`, and `Public 6-Bench`.
  2. Balanced `1:1` on-policy preference collection (`collect_onpolicy_dpo(..., balanced_v2=True)`).
  3. SFT-Anchored DPO (`anchor_weight=0.30`, `beta=0.10`, `lr=3.0e-6`, `max_steps=18`, `gradient_checkpointing=True`).
  4. Post-DPO evaluation across all 3 suites and non-regressing promotion to `checkpoints/ganesh-instruct-360m-unified-v3`.
"""
from __future__ import annotations

import argparse
import gc
import json
from pathlib import Path
import shutil
import time
from typing import Any

import torch

from ganesh_core.build_onpolicy_dpo_v1 import collect_onpolicy_dpo
from ganesh_core.dpo import DPOConfig, run_dpo_training
from ganesh_core.eval_orchestrator_large_codex import (
    _evaluate as eval_orch600,
    build_cases as build_orch600_cases,
)
from ganesh_core.eval_public_base_suite import evaluate_public_suite as eval_public6
from ganesh_core.eval_symmetry_confirm import (
    FROZEN_EXAM_PATH,
    evaluate_checkpoint as eval_confirm240,
)
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]


def eval_instruct_3suite(ckpt_dir: Path, orch_cases: list[Any], tok: GaneshTokenizer, *, device: str = "mps") -> dict[str, Any]:
    t0 = time.perf_counter()
    c240 = eval_confirm240(str(ckpt_dir), FROZEN_EXAM_PATH, device=device)
    m = GaneshLM.from_pretrained(ckpt_dir, device=device, dtype=torch.bfloat16).eval()
    o600 = eval_orch600(m, tok, orch_cases, 16)
    del m
    gc.collect()
    if device == "mps":
        torch.mps.empty_cache()
    p6 = eval_public6(ckpt_dir, device=device, n_per_task=250)
    return {
        "checkpoint": str(ckpt_dir),
        "confirm240_passed": c240["passed"],
        "confirm240_rate_pct": round(100.0 * c240["rate"], 2),
        "confirm240_categories": c240["categories"],
        "orch600_cases_passed": o600["cases_passed"],
        "orch600_case_rate_pct": round(100.0 * o600["cases_passed"] / max(1, o600["cases_total"]), 2),
        "orch600_turns_passed": o600["turns_passed"],
        "orch600_turn_rate_pct": round(100.0 * o600["turns_passed"] / max(1, o600["turns_total"]), 2),
        "orch600_failure_reasons": o600.get("failure_taxonomy", {}),
        "public_6bench_pct": p6["macro_acc_norm_pct"],
        "public_6bench_tasks": p6.get("tasks", {}),
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sft-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-instruct-360m-unified-v3-sft")
    ap.add_argument("--dpo-data-dir", type=Path, default=ROOT / "datasets/dpo_unified_instruct_v3_onpolicy")
    ap.add_argument("--dpo-work-dir", type=Path, default=ROOT / "runs/dpo_unified_instruct_v3_work")
    ap.add_argument("--final-out", type=Path, default=ROOT / "checkpoints/ganesh-instruct-360m-unified-v3")
    ap.add_argument("--summary-json", type=Path, default=ROOT / "runs/unified_instruct_v3_eval_and_dpo.json")
    ap.add_argument("--dpo-steps", type=int, default=18)
    ap.add_argument("--device", default="mps")
    args = ap.parse_args()

    tok = GaneshTokenizer()
    orch_cases = build_orch600_cases()

    print("[1/4] Evaluating SFT checkpoint across Confirm-240, Orchestrator-600, and Public 6-Bench...", flush=True)
    sft_metrics = eval_instruct_3suite(args.sft_checkpoint, orch_cases, tok, device=args.device)
    print("SFT_3SUITE:", json.dumps(sft_metrics, indent=2), flush=True)

    print("[2/4] Collecting balanced 1:1 on-policy RSO-DPO pairs...", flush=True)
    if args.dpo_data_dir.exists():
        shutil.rmtree(args.dpo_data_dir)
    dpo_stats = collect_onpolicy_dpo(
        args.sft_checkpoint,
        args.dpo_data_dir,
        device=args.device,
        train_specs_n=320,
        val_specs_n=64,
        balanced_v2=True,
    )
    print("DPO_PAIRS:", json.dumps(dpo_stats, indent=2), flush=True)
    gc.collect()
    if args.device == "mps":
        torch.mps.empty_cache()

    print("[3/4] Running SFT-Anchored RSO-DPO (anchor_weight=0.30, lr=3e-6, grad_ckpt=True)...", flush=True)
    if args.dpo_work_dir.exists():
        shutil.rmtree(args.dpo_work_dir)
    dpo_res = run_dpo_training(
        DPOConfig(
            data_dir=str(args.dpo_data_dir),
            output_dir=str(args.dpo_work_dir),
            init_from=str(args.sft_checkpoint),
            device=args.device,
            dtype="bf16",
            seq_len=1536,
            batch_size=1,
            grad_accum_steps=16,
            gradient_checkpointing=True,
            max_steps=args.dpo_steps,
            learning_rate=3.0e-6,
            warmup_steps=4,
            beta=0.10,
            anchor_weight=0.30,
            eval_every=6,
            eval_batches=10,
            save_every=args.dpo_steps,
            rolling_keep=1,
            telemetry_file=str(ROOT / "runs/dpo_unified_instruct_v3_telemetry.json"),
            telemetry_every=1,
        )
    )
    dpo_ckpt = Path(dpo_res["checkpoint"])
    print("DPO_DONE:", dpo_res, flush=True)

    print("[4/4] Evaluating post-DPO checkpoint & enforcing 3-suite non-regression gate...", flush=True)
    dpo_metrics = eval_instruct_3suite(dpo_ckpt, orch_cases, tok, device=args.device)
    print("DPO_3SUITE:", json.dumps(dpo_metrics, indent=2), flush=True)

    sft_comp = sft_metrics["confirm240_rate_pct"] + sft_metrics["orch600_case_rate_pct"] + sft_metrics["public_6bench_pct"]
    dpo_comp = dpo_metrics["confirm240_rate_pct"] + dpo_metrics["orch600_case_rate_pct"] + dpo_metrics["public_6bench_pct"]
    dpo_nonreg = (
        dpo_metrics["confirm240_passed"] >= sft_metrics["confirm240_passed"] - 3
        and dpo_metrics["orch600_cases_passed"] >= sft_metrics["orch600_cases_passed"] - 4
        and dpo_comp >= sft_comp
    )
    winner_ckpt = dpo_ckpt if dpo_nonreg else args.sft_checkpoint
    winner_tag = "anchored_dpo" if dpo_nonreg else "sft_direct"

    args.final_out.mkdir(parents=True, exist_ok=True)
    win_m = GaneshLM.from_pretrained(winner_ckpt, device="cpu", dtype=torch.bfloat16)
    win_meta = json.loads((winner_ckpt / "metadata.json").read_text(encoding="utf-8")) if (winner_ckpt / "metadata.json").is_file() else {}
    win_meta["selected_stage"] = winner_tag
    win_m.save_pretrained(args.final_out, metadata=win_meta)
    del win_m
    shutil.rmtree(args.dpo_work_dir, ignore_errors=True)

    summary = {
        "selected_source": winner_tag,
        "final_checkpoint": str(args.final_out),
        "sft_metrics": sft_metrics,
        "dpo_metrics": dpo_metrics,
    }
    args.summary_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("UNIFIED_INSTRUCT_V3_GATE_COMPLETE:", json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
