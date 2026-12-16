"""Held-out Indian Competitive Exam Evaluation Suite (`JEEBench` + `NEET 2025/2026`).

Evaluates `ganesh-stem` (`360.8M` fixed architecture) strictly in separated dual columns:
  - `CoT (Tools-Off)`: `enable_tools=False`
  - `TIR (Tools-On)`:  `enable_tools=True` (`python_stem_exec`)

Datasets (100% held-out and contamination-banned during pretrain + SFT packing):
  1. `daman1209arora/jeebench` (`test.json` — IIT-JEE Advanced Physics, Chemistry, Mathematics;
     single-choice `MCQ`, `Integer`, and `Numeric` problems).
  2. `geekyrakshit/indian-entrance-exams-benchmark` (`neet2025-code45` + `neet2026-code11` —
     text-only single-correct Physics, Chemistry, and Biology NEET MCQs).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import time
from typing import Any

from huggingface_hub import hf_hub_download
import pyarrow.parquet as pq
import torch

from ganesh_core.eval_ganesh_stem import extract_blind_mcq_letter, solve_stem_case
from ganesh_core.model import GaneshLM
from ganesh_core.stem_verifier import extract_stem_answer, verify_stem_answer
from ganesh_core.tokenizer import GaneshTokenizer

_LEADING_OPT_RE = re.compile(r"^\s*(?:\([1-4A-Da-d]\)|[1-4A-Da-d][\.\)])\s*")


def _local_hf_file(repo_id: str, filename: str) -> Path:
    try:
        return Path(hf_hub_download(repo_id=repo_id, repo_type="dataset", filename=filename, local_files_only=True))
    except Exception:
        return Path(hf_hub_download(repo_id=repo_id, repo_type="dataset", filename=filename))


def clean_neet_option(opt: str) -> str:
    return _LEADING_OPT_RE.sub("", str(opt).strip()).strip()


def load_jeebench_cases(limit: int = 90) -> list[dict[str, Any]]:
    """Load stratified held-out IIT-JEE Advanced single-answer problems (`MCQ`, `Integer`, `Numeric`)."""
    path = _local_hf_file("daman1209arora/jeebench", "test.json")
    raw = json.loads(path.read_text(encoding="utf-8"))
    allowed_types = ("MCQ", "Integer", "Numeric")
    by_bucket: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in raw:
        q_type = str(row.get("type", "")).strip()
        subj = str(row.get("subject", "")).strip()
        q_txt = str(row.get("question", "")).strip()
        gold = str(row.get("gold", "")).strip()
        if q_type not in allowed_types or not q_txt or not gold:
            continue
        if "<image" in q_txt.lower():
            continue
        by_bucket[(subj, q_type)].append(
            {
                "exam": "jeebench",
                "subject": subj,
                "q_type": q_type,
                "question": q_txt,
                "gold": gold,
            }
        )
    buckets = sorted(by_bucket.keys())
    selected: list[dict[str, Any]] = []
    idx = 0
    while len(selected) < limit:
        added = False
        for b in buckets:
            if idx < len(by_bucket[b]):
                selected.append(by_bucket[b][idx])
                added = True
                if len(selected) >= limit:
                    break
        if not added:
            break
        idx += 1
    return selected


def load_neet_cases(limit: int = 90) -> list[dict[str, Any]]:
    """Load stratified text-only single-correct NEET 2025 + 2026 MCQs across Physics, Chemistry, Biology."""
    files = (
        ("neet2025", "neet2025-code45/validation-00000-of-00001.parquet"),
        ("neet2026", "neet2026-code11/validation-00000-of-00001.parquet"),
    )
    by_subj: dict[str, list[dict[str, Any]]] = defaultdict(list)
    letters = ("A", "B", "C", "D")
    for paper, fn in files:
        path = _local_hf_file("geekyrakshit/indian-entrance-exams-benchmark", fn)
        for row in pq.read_table(path).to_pylist():
            figs = row.get("figure_names") or []
            q_txt = str(row.get("question", "")).strip()
            opts = row.get("options") or []
            corr = row.get("correct_option") or []
            subj = str(row.get("subject", "")).strip()
            if figs or "<image" in q_txt.lower() or "shown in the figure" in q_txt.lower():
                continue
            if len(opts) != 4 or not isinstance(corr, list) or len(corr) != 1:
                continue
            c_idx = int(corr[0])
            if not (0 <= c_idx < 4):
                continue
            clean_opts = [clean_neet_option(o) for o in opts]
            opt_lines = "\n".join(f"({letters[i]}) {clean_opts[i]}" for i in range(4))
            by_subj[subj].append(
                {
                    "exam": paper,
                    "subject": subj,
                    "q_type": "MCQ",
                    "question": f"{q_txt}\n\nOptions:\n{opt_lines}",
                    "gold": letters[c_idx],
                }
            )
    subjects = sorted(by_subj.keys())
    selected: list[dict[str, Any]] = []
    idx = 0
    while len(selected) < limit:
        added = False
        for s in subjects:
            if idx < len(by_subj[s]):
                selected.append(by_subj[s][idx])
                added = True
                if len(selected) >= limit:
                    break
        if not added:
            break
        idx += 1
    return selected


def grade_indian_exam_case(case: dict[str, Any], content: str) -> tuple[bool, str]:
    q_type = case["q_type"]
    gold = str(case["gold"]).strip()
    if q_type == "MCQ":
        pred = extract_blind_mcq_letter(content)
        return (pred == gold.upper(), pred)
    pred = extract_stem_answer(content)
    ok = verify_stem_answer(content, gold, rel_tol=1e-2, abs_tol=2e-2)
    return (ok, pred)


def run_exam_slice(
    model: GaneshLM,
    tok: GaneshTokenizer,
    cases: list[dict[str, Any]],
    *,
    enable_tools: bool,
) -> dict[str, Any]:
    t0 = time.time()
    correct = 0
    used_tool = 0
    tool_err = 0
    by_subj: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    by_type: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    for case in cases:
        if case["q_type"] == "MCQ":
            prompt = (
                f"{case['question']}\n\n"
                "Put ONLY the final option letter (A, B, C, or D) inside \\boxed{}."
            )
        else:
            prompt = (
                f"{case['question']}\n\n"
                "Put the final numerical value inside \\boxed{}."
            )
        out = solve_stem_case(model, tok, prompt, enable_tools=enable_tools, max_new_tokens=384)
        ok, _ = grade_indian_exam_case(case, out["content"])
        correct += int(ok)
        used_tool += int(out["tool_calls"] > 0)
        tool_err += int(out["tool_errors"] > 0)
        by_subj[case["subject"]][0] += int(ok)
        by_subj[case["subject"]][1] += 1
        by_type[case["q_type"]][0] += int(ok)
        by_type[case["q_type"]][1] += 1

    n = max(1, len(cases))
    return {
        "n": len(cases),
        "correct": correct,
        "accuracy": round(correct / n, 4),
        "tool_use_rate": round(used_tool / n, 4),
        "tool_error_rate": round(tool_err / n, 4),
        "by_subject": {k: {"correct": v[0], "n": v[1], "acc": round(v[0] / max(1, v[1]), 4)} for k, v in sorted(by_subj.items())},
        "by_type": {k: {"correct": v[0], "n": v[1], "acc": round(v[0] / max(1, v[1]), 4)} for k, v in sorted(by_type.items())},
        "elapsed_sec": round(time.time() - t0, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate ganesh-stem on held-out JEEBench and NEET 2025/2026 in CoT + TIR modes")
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--tokenizer", default="tokenizer/ganesh_32k.json")
    ap.add_argument("--device", default="mps")
    ap.add_argument("--jeebench-n", type=int, default=60)
    ap.add_argument("--neet-n", type=int, default=60)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()

    tok = GaneshTokenizer(args.tokenizer)
    dt = torch.bfloat16 if args.device in ("mps", "cuda") else torch.float32
    model = GaneshLM.from_pretrained(args.checkpoint, device=args.device, dtype=dt)
    model.eval()
    p_sum = model.parameter_summary()
    assert p_sum["total_parameters"] == 360_763_392, f"Architecture lock violation: {p_sum}"

    jee_cases = load_jeebench_cases(limit=args.jeebench_n)
    neet_cases = load_neet_cases(limit=args.neet_n)

    report: dict[str, Any] = {
        "checkpoint": args.checkpoint,
        "parameters": p_sum,
        "modes": {},
    }
    for mode_key, tools_on in (("cot", False), ("tir", True)):
        print(f"[indian-exams] mode={mode_key} JEEBench n={len(jee_cases)} ...", flush=True)
        jee_res = run_exam_slice(model, tok, jee_cases, enable_tools=tools_on)
        print(f"  JEEBench ({mode_key}): {jee_res['correct']}/{jee_res['n']} ({jee_res['accuracy']*100:.2f}%) tools={jee_res['tool_use_rate']*100:.1f}%", flush=True)

        print(f"[indian-exams] mode={mode_key} NEET 2025/2026 n={len(neet_cases)} ...", flush=True)
        neet_res = run_exam_slice(model, tok, neet_cases, enable_tools=tools_on)
        print(f"  NEET ({mode_key}): {neet_res['correct']}/{neet_res['n']} ({neet_res['accuracy']*100:.2f}%) tools={neet_res['tool_use_rate']*100:.1f}%", flush=True)

        report["modes"][mode_key] = {
            "jeebench": jee_res,
            "neet_2025_2026": neet_res,
        }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"[indian-exams] Saved -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
