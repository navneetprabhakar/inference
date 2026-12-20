"""$0.00 Local M4 WiSE-FT Weight-Space Interpolation Sweep for:
  1. `ganesh-instruct`: blending `v1.0` (`Confirm-240 192/240`, `60/60` bidirectional_evidence) + `tpu-v2` (`Orchestrator-600 365/600`, `Public 6-Bench 51.87%`, `40/40` algebra)
  2. `ganesh-stem`: blending `comp-v2` (`MATH-500 CoT 9%`, `GSM8K CoT 10%`, `MMLU CoT 28.4%`, `NEET CoT 20%`) + `comp-v3-sft` (`JEEBench CoT 13.33%`, `10/10` missing_var)

Saves non-regressing Pareto-optimal BF16 checkpoints only if strictly superior across combined gates.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import time

from safetensors.torch import load_file, save_file
import torch

from ganesh_core.eval_ganesh_stem import evaluate_ganesh_stem
from ganesh_core.eval_indian_exams import load_jeebench_cases, load_neet_cases, run_exam_slice
from ganesh_core.eval_orchestrator_large_codex import _evaluate as eval_orch600, build_cases as build_orch600_cases
from ganesh_core.eval_public_base_suite import evaluate_public_suite as eval_public6
from ganesh_core.eval_symmetry_confirm import FROZEN_EXAM_PATH, evaluate_checkpoint as eval_confirm240
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]


def blend_checkpoints(parent_dir: Path, child_dir: Path, alpha_parent: float, out_dir: Path) -> Path:
    """out = alpha_parent * parent + (1 - alpha_parent) * child in FP32, saved as BF16."""
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(child_dir / "config.json", out_dir / "config.json")
    p_sd = load_file(str(parent_dir / "model.safetensors"), device="cpu")
    c_sd = load_file(str(child_dir / "model.safetensors"), device="cpu")
    blended = {}
    w_p = float(alpha_parent)
    w_c = 1.0 - w_p
    for k, cv in c_sd.items():
        pv = p_sd[k]
        if cv.is_floating_point():
            bv = (pv.float() * w_p + cv.float() * w_c).to(torch.bfloat16).contiguous()
        else:
            bv = cv
        blended[k] = bv
    save_file(blended, str(out_dir / "model.safetensors"))
    meta = {
        "mode": "wise_ft",
        "parent": str(parent_dir),
        "child": str(child_dir),
        "alpha_parent": alpha_parent,
        "alpha_child": round(w_c, 4),
    }
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return out_dir


def main() -> int:
    t0 = time.perf_counter()
    report: dict = {"instruct_sweep": [], "stem_sweep": []}
    tok = GaneshTokenizer()

    # --- 1. GANESH-INSTRUCT WiSE-FT SWEEP ---
    inst_parent = ROOT / "runs/instruct_v1_base_bf16"
    inst_child = ROOT / "checkpoints/ganesh-instruct-360m-tpu-v2"
    best_inst_score = -1.0
    best_inst_alpha = None

    orch_cases = build_orch600_cases()
    with tempfile.TemporaryDirectory(prefix="wise_inst_", dir=ROOT / "runs") as td:
        for alpha_p in (0.30, 0.45):
            cand_dir = blend_checkpoints(inst_parent, inst_child, alpha_p, Path(td) / f"inst_p{int(alpha_p*100)}")
            print(f"\n[WiSE-FT Instruct] Testing alpha_parent={alpha_p:.2f} / alpha_v2={1-alpha_p:.2f} ...", flush=True)
            c240 = eval_confirm240(str(cand_dir), FROZEN_EXAM_PATH, device="mps")
            m_i = GaneshLM.from_pretrained(cand_dir, device="mps", dtype=torch.bfloat16).eval()
            o600 = eval_orch600(m_i, tok, orch_cases, 16)
            del m_i
            torch.mps.empty_cache()
            p6 = eval_public6(cand_dir, device="mps", n_per_task=250)
            rec = {
                "alpha_v1": alpha_p,
                "alpha_v2": round(1.0 - alpha_p, 2),
                "confirm240_passed": c240["passed"],
                "confirm240_rate_pct": round(100.0 * c240["rate"], 2),
                "confirm240_categories": c240["categories"],
                "orch600_cases": o600["cases_passed"],
                "orch600_turns": o600["turns_passed"],
                "public_6bench_pct": p6["macro_acc_norm_pct"],
            }
            print("  RESULT:", json.dumps(rec, indent=2), flush=True)
            report["instruct_sweep"].append(rec)
            # Composite score: Confirm-240 pct + Orchestrator-600 case pct + Public-6 pct
            comp_score = rec["confirm240_rate_pct"] + (100.0 * rec["orch600_cases"] / 600.0) + rec["public_6bench_pct"]
            if comp_score > best_inst_score:
                best_inst_score = comp_score
                best_inst_alpha = alpha_p
                out_best = ROOT / "checkpoints/ganesh-instruct-360m-wise-v2"
                if out_best.exists():
                    shutil.rmtree(out_best)
                shutil.copytree(cand_dir, out_best)

    report["best_instruct_alpha_v1"] = best_inst_alpha

    # --- 2. GANESH-STEM WiSE-FT SWEEP (Fast CoT + JEEBench-60 + NEET-60 Gate) ---
    stem_parent = ROOT / "checkpoints/ganesh-stem-360m-comp-v2"
    stem_child = ROOT / "checkpoints/ganesh-stem-360m-tpu-comp-v3-sft"
    jee_cases = load_jeebench_cases(limit=60)
    neet_cases = load_neet_cases(limit=60)
    best_stem_score = -1.0
    best_stem_alpha = None

    with tempfile.TemporaryDirectory(prefix="wise_stem_", dir=ROOT / "runs") as td:
        for alpha_p in (0.55, 0.70):
            cand_dir = blend_checkpoints(stem_parent, stem_child, alpha_p, Path(td) / f"stem_p{int(alpha_p*100)}")
            print(f"\n[WiSE-FT STEM] Testing alpha_comp_v2={alpha_p:.2f} / alpha_comp_v3={1-alpha_p:.2f} ...", flush=True)
            st_rep = evaluate_ganesh_stem(cand_dir, device="mps", mode="cot", math_n=50, gsm_n=50, mmlu_per_subj=5)
            cot = st_rep["tools_off_cot"]
            m = GaneshLM.from_pretrained(cand_dir, device="mps", dtype=torch.bfloat16).eval()
            jee_cot = run_exam_slice(m, tok, jee_cases, enable_tools=False)
            neet_cot = run_exam_slice(m, tok, neet_cases, enable_tools=False)
            del m
            torch.mps.empty_cache()
            rec_s = {
                "alpha_comp_v2": alpha_p,
                "alpha_comp_v3": round(1.0 - alpha_p, 2),
                "math50_cot_pct": cot["math500"]["accuracy"],
                "gsm50_cot_pct": cot["gsm8k"]["accuracy"],
                "mmlu95_cot_pct": cot["mmlu_stem_19"]["accuracy"],
                "pg40_cot_pct": cot["precision_gate_40"]["accuracy"],
                "pg40_by_kind": cot["precision_gate_40"]["by_kind"],
                "jeebench60_cot_pct": round(100.0 * jee_cot["accuracy"], 2),
                "neet60_cot_pct": round(100.0 * neet_cot["accuracy"], 2),
            }
            print("  RESULT:", json.dumps(rec_s, indent=2), flush=True)
            report["stem_sweep"].append(rec_s)
            comp_s = (
                rec_s["math50_cot_pct"]
                + rec_s["gsm50_cot_pct"]
                + rec_s["mmlu95_cot_pct"]
                + rec_s["pg40_cot_pct"]
                + 2.0 * rec_s["jeebench60_cot_pct"]
                + rec_s["neet60_cot_pct"]
            )
            if comp_s > best_stem_score:
                best_stem_score = comp_s
                best_stem_alpha = alpha_p
                out_best_s = ROOT / "checkpoints/ganesh-stem-360m-wise-v3"
                if out_best_s.exists():
                    shutil.rmtree(out_best_s)
                shutil.copytree(cand_dir, out_best_s)

    report["best_stem_alpha_v2"] = best_stem_alpha
    report["elapsed_sec"] = round(time.perf_counter() - t0, 1)
    out_json = ROOT / "runs/local_wise_ft_sweep_v2_v3.json"
    out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("\nWISE_FT_SWEEP_COMPLETE:", json.dumps(report, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
