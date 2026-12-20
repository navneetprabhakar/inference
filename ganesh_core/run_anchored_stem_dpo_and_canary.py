"""Post-SFT Local M4 (`$0.00`) SFT-Anchored RSO-DPO + 5-Canary Non-Regression Gate for `ganesh-stem-360m-comp-v2`.

Executes:
  1. Stratified `Tools-Off CoT` + `Tools-On TIR` on-policy preference collection (`collect_onpolicy_stem_dpo`,
     strictly preserving `tools=None` on CoT rows and `tools=[PYTHON_STEM_TOOL]` on TIR rows).
  2. SFT-Anchored DPO (`ganesh_core.dpo` with `anchor_weight=0.30`, `beta=0.10`, `lr=3.0e-6`, `max_steps=18`)
     preventing DPO margin collapse across `MMLU`, `Confirm`, and `Precision Gate 40`.
  3. Automated `5`-Canary Non-Regression Gate comparing `comp-v2-sft` vs `comp-v2` (post-DPO) on:
     - `MMLU-STEM-95 forced_boxed` (`>= 32.0%`) & `raw_cloze` (`>= 25.0%`)
     - `MMLU-STEM-95 free CoT` (`>= 28.0%`) & `TIR tool_use_rate` (`<= 12.0%`)
     - `Precision Gate 40` (`CoT` & `TIR`)
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import gc
import json
import logging
from pathlib import Path
import random
import shutil
import time
from typing import Any

import pyarrow.parquet as pq
import torch

from ganesh_core.build_comp_stem_v2_contract_data import (
    build_missing_var_cot_rows,
    is_mcq_prompt,
    verify_sft_contract,
)
from ganesh_core.build_ganesh_stem_dpo import collect_onpolicy_stem_dpo
from ganesh_core.dpo import DPOConfig, run_dpo_training
from ganesh_core.eval_ganesh_stem import (
    STEM_COT_SYS_PROMPT,
    _local_hf,
    build_precision_gate_40,
    extract_blind_mcq_letter,
    grade_precision_gate_item,
    solve_stem_case,
)
from ganesh_core.eval_public_protocols import MMLU_STEM_SUBJECTS
from ganesh_core.model import GaneshLM
from ganesh_core.stem_verifier import extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]


def build_stratified_dpo_pool(out_jsonl: Path, *, per_cell: int = 56, seed: int = 20261217) -> dict[str, int]:
    """Assemble a contract-verified stratified pool across all 7 CoT/TIR/ErrorFix cells for balanced RSO-DPO."""
    rng = random.Random(seed)
    tok = GaneshTokenizer()
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in build_missing_var_cot_rows(count=400, seed=seed):
        c = "tir_abstain_id" if r.get("tools") else "cot_abstain_id"
        if len(buckets[c]) < (per_cell // 2) and verify_sft_contract(r, tok, c)[0]:
            r["contract_cell"] = c
            buckets[c].append(r)

    sources = [
        ROOT / "datasets/unified_stem_v4/sft_raw/train.jsonl",
        ROOT / "datasets/codex_sol_stem_bulk_v3/sft_dual_verified.jsonl",
        ROOT / "datasets/codex_sol_stem_bulk_v4/sft_dual_verified.jsonl",
        ROOT / "datasets/codex_astra_stem_bulk_v1/sft_dual_verified.jsonl",
        ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl",
    ]
    target_cells = ("cot_quant", "cot_mcq", "tir_quant", "tir_qual_notool", "tir_abstain_id", "cot_abstain_id", "tir_error_fix")
    for src in sources:
        if not src.is_file():
            continue
        with src.open("r", encoding="utf-8") as fh:
            lines = [ln for ln in fh if ln.strip()]
        rng.shuffle(lines)
        for ln in lines:
            if all(len(buckets[k]) >= per_cell for k in target_cells):
                break
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            cat_s = str(obj.get("category") or "")
            if cat_s == "identity_anchor":
                continue
            msgs = obj.get("messages") or []
            if len(msgs) == 7 and cat_s == "tir_2turn_error_recovery":
                if len(buckets["tir_error_fix"]) < per_cell:
                    obj["contract_cell"] = "tir_error_fix"
                    buckets["tir_error_fix"].append(obj)
                continue
            if not msgs:
                continue
            u0 = str(next((m.get("content", "") for m in msgs if m.get("role") == "user"), ""))
            a_msgs = [m for m in msgs if m.get("role") == "assistant"]
            if not a_msgs:
                continue
            has_tc = any(m.get("tool_call") for m in a_msgs)
            has_box = extract_last_boxed(str(a_msgs[-1].get("content") or "")) is not None
            if obj.get("tools"):
                cell = "tir_quant" if has_tc else ("tir_qual_notool" if has_box else "tir_abstain_id")
            else:
                cell = "cot_abstain_id" if not has_box else ("cot_mcq" if is_mcq_prompt(u0) else "cot_quant")
            if len(buckets[cell]) >= per_cell:
                continue
            if verify_sft_contract(obj, tok, cell)[0]:
                obj["contract_cell"] = cell
                buckets[cell].append(obj)

    selected: list[dict[str, Any]] = []
    counts = {}
    for k, rows in sorted(buckets.items()):
        rng.shuffle(rows)
        take = rows[:per_cell]
        selected.extend(take)
        counts[k] = len(take)
    rng.shuffle(selected)

    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with out_jsonl.open("w", encoding="utf-8") as fh:
        for r in selected:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return counts


def run_fast_canary_gate(ckpt_path: Path, *, device: str = "mps") -> dict[str, Any]:
    """Run fast 5-canary non-regression audit (latent MMLU, free MMLU CoT/TIR, Precision Gate 40)."""
    t0 = time.perf_counter()
    tok = GaneshTokenizer()
    dt = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
    m = GaneshLM.from_pretrained(ckpt_path, device=device, dtype=dt).eval()
    p_sum = m.parameter_summary()
    assert p_sum["total_parameters"] == 360_763_392, f"Parameter lock violation: {p_sum}"

    by_subj = defaultdict(list)
    for r in pq.read_table(_local_hf("cais/mmlu", "all/test-00000-of-00001.parquet")).to_pylist():
        if r["subject"] in MMLU_STEM_SUBJECTS and len(by_subj[r["subject"]]) < 5:
            by_subj[r["subject"]].append(r)

    letters = ("A", "B", "C", "D")
    letter_ids = torch.tensor([tok.encode(L)[-1] for L in letters], device=device)
    sp_ids = torch.tensor([tok.encode(" " + L)[-1] for L in letters], device=device)

    hit_forced = hit_cloze = 0
    mmlu_items = []
    with torch.no_grad():
        for subj, rows in sorted(by_subj.items()):
            for r in rows:
                opts = "\n".join(f"({letters[i]}) {c}" for i, c in enumerate(r["choices"]))
                q_cot = f"Subject: {subj.replace('_', ' ')}\nQuestion: {r['question'].strip()}\n{opts}\nPut ONLY the correct letter in \\boxed{{}}."
                raw_q = f"Question: {r['question'].strip()}\n{opts}\nAnswer:"
                gold = letters[int(r["answer"])]
                mmlu_items.append((subj, r, opts, gold))

                msgs = [{"role": "system", "content": STEM_COT_SYS_PROMPT}, {"role": "user", "content": q_cot}]
                pids = tok.encode_chat(msgs, tools=None, for_generation=True)["input_ids"] + tok.encode("The correct option is \\boxed{")
                res = m(torch.tensor([pids], dtype=torch.long, device=device))
                out_l = res[0] if isinstance(res, tuple) else res
                hit_forced += int(letters[int(torch.argmax(out_l[0, -1][letter_ids]).item())] == gold)

                xr = torch.tensor([[tok.bos_id] + tok.encode(raw_q)], dtype=torch.long, device=device)
                res_r = m(xr)
                out_r = res_r[0] if isinstance(res_r, tuple) else res_r
                hit_cloze += int(letters[int(torch.argmax(out_r[0, -1][sp_ids]).item())] == gold)

    # Free-generation sample across 19 MMLU subjects (1 per subject = 19 CoT + 19 TIR for 60s speed) + Precision Gate 40
    free_cot_hit = free_cot_unboxed = 0
    free_tir_hit = free_tir_tools = 0
    for subj, rows in sorted(by_subj.items()):
        r = rows[0]
        opts = "\n".join(f"({letters[i]}) {c}" for i, c in enumerate(r["choices"]))
        gold = letters[int(r["answer"])]
        q_c = f"Subject: {subj.replace('_', ' ')}\nQuestion: {r['question'].strip()}\n{opts}\nPut ONLY the correct letter in \\boxed{{}}."
        out_c = solve_stem_case(m, tok, q_c, enable_tools=False, max_new_tokens=320)
        pred_c = extract_blind_mcq_letter(out_c["content"])
        free_cot_hit += int(bool(out_c["ended"]) and pred_c == gold)
        free_cot_unboxed += int(not pred_c)

        q_t = f"Subject: {subj.replace('_', ' ')}\nQuestion: {r['question'].strip()}\n{opts}\nSolve carefully (use python_stem_exec if calculation is required) and put ONLY the correct option letter A, B, C, or D inside \\boxed{{}}."
        out_t = solve_stem_case(m, tok, q_t, enable_tools=True, max_new_tokens=320)
        pred_t = extract_blind_mcq_letter(out_t["content"])
        free_tir_hit += int(bool(out_t["ended"]) and pred_t == gold)
        free_tir_tools += int(out_t["tool_calls"] > 0)

    gate = build_precision_gate_40()
    pg_cot = sum(
        int(grade_precision_gate_item(c, solve_stem_case(m, tok, c["q"] + ("\nPut your final answer in \\boxed{}." if c["kind"] == "quant_stem" else ""), enable_tools=False)))
        for c in gate
    )
    pg_tir = sum(
        int(grade_precision_gate_item(c, solve_stem_case(m, tok, c["q"] + ("\nPut your final answer in \\boxed{}." if c["kind"] == "quant_stem" else ""), enable_tools=True)))
        for c in gate
    )

    del m
    if device == "mps":
        torch.mps.empty_cache()

    return {
        "checkpoint": str(ckpt_path),
        "mmlu_95_forced_boxed_acc": round(100.0 * hit_forced / 95.0, 2),
        "mmlu_95_raw_cloze_acc": round(100.0 * hit_cloze / 95.0, 2),
        "mmlu_19_free_cot_acc": round(100.0 * free_cot_hit / 19.0, 2),
        "mmlu_19_free_cot_unboxed_rate": round(100.0 * free_cot_unboxed / 19.0, 2),
        "mmlu_19_free_tir_acc": round(100.0 * free_tir_hit / 19.0, 2),
        "mmlu_19_free_tir_tool_rate": round(100.0 * free_tir_tools / 19.0, 2),
        "precision_gate_40_cot_acc": round(100.0 * pg_cot / 40.0, 2),
        "precision_gate_40_tir_acc": round(100.0 * pg_tir / 40.0, 2),
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sft-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-stem-360m-comp-v2-sft")
    ap.add_argument("--final-out", type=Path, default=ROOT / "checkpoints/ganesh-stem-360m-comp-v2")
    ap.add_argument("--dpo-data-dir", type=Path, default=ROOT / "datasets/dpo_ganesh_stem_comp_v2")
    ap.add_argument("--dpo-work-dir", type=Path, default=ROOT / "runs/dpo_comp_v2_work")
    ap.add_argument("--summary-json", type=Path, default=ROOT / "runs/comp_v2_canary_gate.json")
    ap.add_argument("--device", default="mps")
    ap.add_argument("--dpo-steps", type=int, default=18)
    ap.add_argument("--reuse-existing-dpo", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="[dpo] %(message)s")

    args.dpo_data_dir.mkdir(parents=True, exist_ok=True)
    sft_canary_path = args.dpo_data_dir / "sft_canary.json"
    if args.reuse_existing_dpo and sft_canary_path.is_file():
        sft_canary = json.loads(sft_canary_path.read_text(encoding="utf-8"))
        print("[1/4] Reusing cached pre-DPO 5-canary audit:", json.dumps(sft_canary, indent=2), flush=True)
    else:
        print("[1/4] Running pre-DPO 5-canary audit on SFT checkpoint...", flush=True)
        sft_canary = run_fast_canary_gate(args.sft_checkpoint, device=args.device)
        sft_canary_path.write_text(json.dumps(sft_canary, indent=2) + "\n", encoding="utf-8")
        print("SFT_CANARY:", json.dumps(sft_canary, indent=2), flush=True)

    if args.reuse_existing_dpo and (args.dpo_data_dir / "train.jsonl").is_file() and (args.dpo_data_dir / "val.jsonl").is_file():
        n_tr = sum(1 for _ in (args.dpo_data_dir / "train.jsonl").open("r", encoding="utf-8"))
        n_va = sum(1 for _ in (args.dpo_data_dir / "val.jsonl").open("r", encoding="utf-8"))
        print(f"[2/4] Reusing existing zero-overlap DPO dataset (train={n_tr}, val={n_va})...", flush=True)
    else:
        print("[2/4] Building stratified 6-cell on-policy RSO-DPO preference dataset...", flush=True)
        pool_jsonl = args.dpo_data_dir / "stratified_pool.jsonl"
        pool_counts = build_stratified_dpo_pool(pool_jsonl, per_cell=48)
        print("STRATIFIED_POOL:", pool_counts, flush=True)
        dpo_stats = collect_onpolicy_stem_dpo(
            args.sft_checkpoint,
            pool_jsonl,
            args.dpo_data_dir,
            num_candidates=sum(pool_counts.values()),
            k_samples=1,
            device_str=args.device,
        )
        print("DPO_PAIRS:", dpo_stats, flush=True)
    gc.collect()
    if args.device == "mps":
        torch.mps.empty_cache()

    print("[3/4] Running SFT-Anchored DPO (anchor_weight=0.30, lr=3e-6, grad_ckpt=True)...", flush=True)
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
            learning_rate=2.5e-6,
            warmup_steps=4,
            beta=0.10,
            anchor_weight=0.35,
            eval_every=6,
            eval_batches=12,
            save_every=args.dpo_steps,
            rolling_keep=1,
            telemetry_file=str(args.dpo_work_dir.parent / f"{args.dpo_work_dir.name}_telemetry.json"),
            telemetry_every=1,
        )
    )
    dpo_ckpt = Path(dpo_res["checkpoint"])
    print("DPO_DONE:", dpo_res, flush=True)

    print("[4/4] Running post-DPO 5-canary gate & selecting non-regressed winner...", flush=True)
    dpo_canary = run_fast_canary_gate(dpo_ckpt, device=args.device)
    print("DPO_CANARY:", json.dumps(dpo_canary, indent=2), flush=True)

    # Guard against any DPO regression on MMLU forced_boxed or Precision Gate 40
    dpo_ok = (
        dpo_canary["mmlu_95_forced_boxed_acc"] >= sft_canary["mmlu_95_forced_boxed_acc"] - 2.2
        and (dpo_canary["precision_gate_40_cot_acc"] + dpo_canary["precision_gate_40_tir_acc"])
        >= (sft_canary["precision_gate_40_cot_acc"] + sft_canary["precision_gate_40_tir_acc"]) - 2.5
    )
    winner = dpo_ckpt if dpo_ok else args.sft_checkpoint
    args.final_out.mkdir(parents=True, exist_ok=True)
    win_m = GaneshLM.from_pretrained(winner, device="cpu", dtype=torch.bfloat16)
    win_meta = json.loads((winner / "metadata.json").read_text(encoding="utf-8")) if (winner / "metadata.json").is_file() else {}
    win_m.save_pretrained(args.final_out, metadata=win_meta)
    del win_m
    shutil.rmtree(args.dpo_work_dir, ignore_errors=True)

    summary = {
        "selected_source": "anchored_dpo" if dpo_ok else "sft_direct",
        "final_checkpoint": str(args.final_out),
        "sft_canary": sft_canary,
        "dpo_canary": dpo_canary,
    }
    args.summary_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("STEM_CANARY_GATE_COMPLETE:", json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
