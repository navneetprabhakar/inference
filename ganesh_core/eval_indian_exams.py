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

from ganesh_core.eval_ganesh_stem import (
    STEM_COT_SYS_PROMPT,
    STEM_SYS_PROMPT,
    extract_blind_mcq_letter,
    solve_stem_case,
)
from ganesh_core.model import GaneshLM
from ganesh_core.stem_verifier import PYTHON_STEM_TOOL, extract_stem_answer, verify_stem_answer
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


@torch.no_grad()
def compute_mcq_option_confidence(
    model: GaneshLM,
    tok: GaneshTokenizer,
    prompt: str,
    content: str,
    pred_letter: str,
    *,
    enable_tools: bool,
    thought: str | None = None,
) -> float:
    """Compute the model's own in-distribution normalized posterior probability P(pred_letter | {A,B,C,D}) at `\\boxed{`."""
    if pred_letter not in ("A", "B", "C", "D"):
        return 0.0
    # Strip trailing `\boxed{...}` so we score the choice probability right at the decision point
    idx_b = content.rfind("\\boxed{")
    prefix_reasoning = content[:idx_b] if idx_b >= 0 else content[:900]
    body_txt = prefix_reasoning.rstrip() + "\nTherefore, the correct option is \\boxed{"
    clean_th = str(thought or "").strip()
    if clean_th.endswith("Final:"):
        clean_th = clean_th[: -len("Final:")].strip()
    sys_p = STEM_SYS_PROMPT if enable_tools else STEM_COT_SYS_PROMPT
    tools = [PYTHON_STEM_TOOL] if enable_tools else None
    enc = tok.encode_chat(
        [{"role": "system", "content": sys_p}, {"role": "user", "content": prompt}],
        tools=tools,
        for_generation=True,
    )
    sp = tok.special_tokens
    if clean_th:
        prefix_ids = [sp["<|thought|>"]] + tok.encode_ordinary(clean_th) + tok.encode_ordinary(f"\nFinal: {body_txt}")
    else:
        prefix_ids = tok.encode_ordinary(body_txt)
    ids = list(enc["input_ids"]) + prefix_ids
    max_ctx = model.config.max_seq_len
    if len(ids) >= max_ctx - 4:
        ids = ids[-(max_ctx - 4) :]
    dev = next(model.parameters()).device
    x = torch.tensor([ids], dtype=torch.long, device=dev)
    logits = model(input_ids=x)[0, -1].float()
    opt_ids = [tok.encode_ordinary(ch)[0] for ch in ("A", "B", "C", "D")]
    opt_probs = torch.softmax(logits[opt_ids], dim=-1).cpu().tolist()
    return round(float(opt_probs["ABCD".index(pred_letter)]), 4)


def compute_official_exam_scoring(exam_name: str, traces: list[dict[str, Any]], *, mcq_conf_threshold: float) -> dict[str, Any]:
    """Compute official negative-marked exam scores for both Attempt-All and Model-Posterior Calibrated OMR."""
    if exam_name == "jeebench":
        max_slice = 0
        net_all = 0
        gross_all = 0
        net_cal = 0
        skipped_cal = 0
        for tr in traces:
            qt = tr["q_type"]
            ok = bool(tr["ok"])
            pred = str(tr.get("pred") or "").strip()
            conf = float(tr.get("mcq_confidence", 1.0))
            if qt == "MCQ":
                q_max = 3
                pts_all = 3 if ok else (0 if not pred else -1)
                # Calibrated OMR: bubble negative-marked MCQ only when model posterior >= threshold
                if (not pred) or (conf < mcq_conf_threshold):
                    pts_cal = 0
                    skipped_cal += 1
                else:
                    pts_cal = 3 if ok else -1
            else:
                # Official JEE Advanced Integer / Numeric: +4 correct, 0 negative marking (never skip!)
                q_max = 4
                pts_all = 4 if ok else 0
                pts_cal = pts_all
            max_slice += q_max
            net_all += pts_all
            gross_all += max(0, pts_all)
            net_cal += pts_cal
        scale = 360.0 / max(1, max_slice)
        return {
            "paper_max_marks": 360,
            "mcq_omr_conf_threshold": mcq_conf_threshold,
            "attempt_all_net_360": round(net_all * scale, 1),
            "calibrated_omr_net_360": round(net_cal * scale, 1),
            "zero_wrong_guess_ceiling_360": round(gross_all * scale, 1),
            "mcqs_skipped_by_calibration": skipped_cal,
        }

    # Official NTA NEET-UG: 180 compulsory questions = 720 marks (90 Bio = 360, 45 Chem = 180, 45 Phy = 180; +4 / -1 / 0)
    subj_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"n": 0, "ok_all": 0, "wr_all": 0, "ok_cal": 0, "wr_cal": 0, "bl_cal": 0})
    for tr in traces:
        s = tr.get("subject", "Biology")
        ok = bool(tr["ok"])
        pred = str(tr.get("pred") or "").strip()
        conf = float(tr.get("mcq_confidence", 0.0))
        d = subj_counts[s]
        d["n"] += 1
        if ok:
            d["ok_all"] += 1
        elif pred:
            d["wr_all"] += 1
        if (not pred) or (conf < mcq_conf_threshold):
            d["bl_cal"] += 1
        elif ok:
            d["ok_cal"] += 1
        else:
            d["wr_cal"] += 1

    target_qs = {"Biology": 90.0, "Chemistry": 45.0, "Physics": 45.0}
    net_all_720 = 0.0
    gross_all_720 = 0.0
    net_cal_720 = 0.0
    by_sec: dict[str, dict[str, float]] = {}
    for s, d in sorted(subj_counts.items()):
        w = target_qs.get(s, 60.0) / max(1, d["n"])
        sec_all = (4 * d["ok_all"] - 1 * d["wr_all"]) * w
        sec_gr = (4 * d["ok_all"]) * w
        sec_cal = (4 * d["ok_cal"] - 1 * d["wr_cal"]) * w
        net_all_720 += sec_all
        gross_all_720 += sec_gr
        net_cal_720 += sec_cal
        by_sec[s] = {
            "max_marks": round(target_qs.get(s, 60.0) * 4, 1),
            "attempt_all_net": round(sec_all, 1),
            "calibrated_omr_net": round(sec_cal, 1),
            "gross_positive": round(sec_gr, 1),
        }
    return {
        "paper_max_marks": 720,
        "mcq_omr_conf_threshold": mcq_conf_threshold,
        "attempt_all_net_720": round(net_all_720, 1),
        "calibrated_omr_net_720": round(net_cal_720, 1),
        "zero_wrong_guess_ceiling_720": round(gross_all_720, 1),
        "by_section": by_sec,
    }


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
    traces: list[dict[str, Any]] = []

    for idx_c, case in enumerate(cases):
        if case["q_type"] == "MCQ":
            prompt = (
                f"{case['question']}\n\n"
                "Explain your reasoning step by step, then put ONLY the final option letter (A, B, C, or D) inside \\boxed{}."
            )
        else:
            prompt = (
                f"{case['question']}\n\n"
                "Explain your reasoning step by step, then put the final numerical value inside \\boxed{}."
            )
        out = solve_stem_case(model, tok, prompt, enable_tools=enable_tools, max_new_tokens=512)
        ok, pred = grade_indian_exam_case(case, out["content"])
        mcq_conf = (
            compute_mcq_option_confidence(
                model,
                tok,
                prompt,
                out["content"],
                pred,
                enable_tools=enable_tools,
                thought=out.get("thought"),
            )
            if case["q_type"] == "MCQ" and pred
            else (1.0 if pred else 0.0)
        )
        correct += int(ok)
        used_tool += int(out["tool_calls"] > 0)
        tool_err += int(out["tool_errors"] > 0)
        by_subj[case["subject"]][0] += int(ok)
        by_subj[case["subject"]][1] += 1
        by_type[case["q_type"]][0] += int(ok)
        by_type[case["q_type"]][1] += 1
        traces.append(
            {
                "idx": idx_c,
                "exam": case["exam"],
                "subject": case["subject"],
                "q_type": case["q_type"],
                "question": case["question"][:700],
                "gold": case["gold"],
                "pred": pred,
                "mcq_confidence": mcq_conf,
                "ok": ok,
                "tool_calls": out["tool_calls"],
                "tool_errors": out["tool_errors"],
                "thought": str(out.get("thought") or "")[:400],
                "content": str(out.get("content") or "")[:1200],
            }
        )

    n = max(1, len(cases))
    is_jee = bool(cases and cases[0]["exam"] == "jeebench")
    official_scoring = compute_official_exam_scoring(
        "jeebench" if is_jee else "neet",
        traces,
        mcq_conf_threshold=(0.42 if is_jee else 0.36),
    )
    return {
        "n": len(cases),
        "correct": correct,
        "accuracy": round(correct / n, 4),
        "tool_use_rate": round(used_tool / n, 4),
        "tool_error_rate": round(tool_err / n, 4),
        "official_exam_scoring": official_scoring,
        "by_subject": {k: {"correct": v[0], "n": v[1], "acc": round(v[0] / max(1, v[1]), 4)} for k, v in sorted(by_subj.items())},
        "by_type": {k: {"correct": v[0], "n": v[1], "acc": round(v[0] / max(1, v[1]), 4)} for k, v in sorted(by_type.items())},
        "elapsed_sec": round(time.time() - t0, 2),
        "traces": traces,
    }


def write_answer_sheet_md(report: dict[str, Any], md_path: Path) -> None:
    lines = [
        f"# Past-Paper IIT-JEE (`JEEBench`) & `NEET 2025/2026` Reasoned Answer Sheet",
        f"- **Checkpoint:** `{report['checkpoint']}` (`{report['parameters']['total_parameters']:,}` params)",
        "",
    ]
    for mode_key in ("cot", "tir"):
        mode_lbl = "CoT (Tools-Off)" if mode_key == "cot" else "TIR (Tools-On, python_stem_exec)"
        lines.append(f"## Mode: {mode_lbl}")
        for exam_key, exam_title in (("jeebench", "IIT-JEE Advanced (JEEBench)"), ("neet_2025_2026", "NEET 2025/2026")):
            sl = report["modes"][mode_key][exam_key]
            lines.append(
                f"### {exam_title} — `{sl['correct']}/{sl['n']}` (`{sl['accuracy']*100:.2f}%`, "
                f"tool_use=`{sl['tool_use_rate']*100:.1f}%`, tool_err=`{sl['tool_error_rate']*100:.1f}%`)"
            )
            for tr in sl.get("traces", []):
                verdict = "PASS" if tr["ok"] else "FAIL"
                lines.append(
                    f"#### Q{tr['idx']+1} [{tr['exam']} | {tr['subject']} | {tr['q_type']}] — **{verdict}** "
                    f"(Gold: `{tr['gold']}` | Pred: `{tr['pred'] or 'EMPTY'}` | Tools: `{tr['tool_calls']}`)"
                )
                lines.append(f"**Question:** {tr['question']}")
                if tr["thought"]:
                    lines.append(f"**Plan:** {tr['thought']}")
                lines.append(f"**Model Answer & Reasoning:**\n\n{tr['content'] or '(empty)'}\n")
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate ganesh-stem on held-out JEEBench and NEET 2025/2026 in CoT + TIR modes")
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--tokenizer", default=None)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--jeebench-n", type=int, default=60)
    ap.add_argument("--neet-n", type=int, default=60)
    ap.add_argument("--output", required=True)
    ap.add_argument("--save-answer-sheet", type=Path, default=None)
    args = ap.parse_args()

    tok = GaneshTokenizer(args.tokenizer) if args.tokenizer else GaneshTokenizer()
    dt = torch.bfloat16 if args.device in ("mps", "cuda") else torch.float32
    model = GaneshLM.from_pretrained(args.checkpoint, device=args.device, dtype=dt)
    model.eval()
    p_sum = model.parameter_summary()
    assert p_sum["total_parameters"] in (360_763_392, 497_100_032), f"Architecture lock violation: {p_sum}"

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
    if args.save_answer_sheet is not None:
        write_answer_sheet_md(report, args.save_answer_sheet)
        print(f"[indian-exams] Saved reasoned answer sheet -> {args.save_answer_sheet}", flush=True)
    print(f"[indian-exams] Saved -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
