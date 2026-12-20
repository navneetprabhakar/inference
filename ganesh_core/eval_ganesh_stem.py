"""Tool-Integrated STEM Evaluation Suite for `ganesh-stem` (`360.8M` Fixed Architecture).

Evaluates multi-step `<|thought|>` + sandboxed `<|tool_call|> python_stem_exec` execution across:
  1. `MATH-500` (`HuggingFaceH4/MATH-500` test.jsonl — competition & college/HS math across 7 subjects, levels 1..5).
  2. `GSM8K` (`openai/gsm8k` test split — multi-step prose word problems).
  3. `MMLU-STEM-19 TIR` (`cais/mmlu` 19 STEM subjects — CoT + optional Python calculation vs 0-shot cloze).
  4. `STEM Precision & Abstention Gate` (40 deterministic probes: 20 physics/chemistry numericals,
     10 under-specified missing-variable abstentions, 10 conceptual no-tool science questions).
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

from ganesh_core import CREATOR
from ganesh_core.eval_public_protocols import MMLU_STEM_SUBJECTS
from ganesh_core.model import GaneshLM
from ganesh_core.stem_verifier import (
    PYTHON_STEM_TOOL,
    execute_python_stem,
    extract_last_boxed,
    extract_stem_answer,
    verify_stem_answer,
)
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

STEM_SYS_PROMPT = (
    f"You are ganesh-stem, a STEM specialist built on ganesh-base by {CREATOR}. "
    "Reason step by step, call python_stem_exec for multi-step calculations or symbolic algebra/calculus, "
    "ask clearly when a required physical or mathematical variable is missing, and put final answers inside \\boxed{}."
)

STEM_COT_SYS_PROMPT = (
    f"You are ganesh-stem, a STEM specialist built on ganesh-base by {CREATOR}. "
    "Solve problems step by step with explicit formulas and arithmetic, ask clearly when a required physical "
    "or mathematical variable is missing, and put final answers inside \\boxed{}."
)


def _local_hf(repo: str, filename: str) -> Path:
    try:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True))
    except Exception:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename))


def solve_stem_case(
    model: GaneshLM,
    tok: GaneshTokenizer,
    user_prompt: str,
    *,
    enable_tools: bool = True,
    max_tool_turns: int = 3,
    max_new_tokens: int = 512,
) -> dict[str, Any]:
    tools = [PYTHON_STEM_TOOL] if enable_tools else None
    sys_prompt = STEM_SYS_PROMPT if enable_tools else STEM_COT_SYS_PROMPT
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]
    tool_calls = 0
    tool_errors = 0

    for _ in range(max_tool_turns + 1):
        prompt_ids = tok.encode_chat(msgs, tools=tools, for_generation=True)["input_ids"]
        if len(prompt_ids) > 3600:
            break
        gen_ids = model.generate(
            prompt_ids,
            max_new_tokens=max_new_tokens,
            eos_id=tok.eos_id,
            temperature=0.0,
            no_repeat_ngram_size=0,
        )
        parsed = tok.parse_assistant_turn(gen_ids)
        if parsed.get("kind") == "tool_call" and enable_tools and tool_calls < max_tool_turns:
            tc = parsed["tool_call"]
            code = str(tc.get("arguments", {}).get("code", ""))
            res = execute_python_stem(code, timeout_sec=2.5, use_subproc=True)
            tool_calls += 1
            if not res["ok"]:
                tool_errors += 1
            out_txt = res["output"] if res["ok"] else f"ERROR: {res['error']}"
            msgs.append(
                {
                    "role": "assistant",
                    "thought": parsed.get("thought"),
                    "tool_call": tc,
                }
            )
            msgs.append({"role": "tool", "name": tc.get("name", "python_stem_exec"), "content": out_txt or "(no output)"})
            continue
        content = str(parsed.get("content") or "").strip()
        return {
            "content": content,
            "thought": parsed.get("thought"),
            "tool_calls": tool_calls,
            "tool_errors": tool_errors,
            "ended": bool(parsed.get("ended")),
            "messages": msgs,
        }
    return {"content": "", "thought": None, "tool_calls": tool_calls, "tool_errors": tool_errors, "ended": False, "messages": msgs}


def build_precision_gate_40() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    # 20 deterministic quantitative physics & chemistry numericals
    phys_chem = [
        ("A 12 kg block accelerates at 3.5 m/s^2 under a net horizontal force. Find the net force in N.", "42"),
        ("A projectile is launched vertically upward at 49 m/s (take g = 9.8 m/s^2). Find the maximum height in meters.", "122.5"),
        ("A 15-ohm resistor and a 30-ohm resistor are connected in parallel across a 20 V source. Find the total current in A.", "2"),
        ("How many moles are present in 132 g of CO2 (molar mass: C=12, O=16 g/mol)?", "3"),
        ("Find the definite integral of 4*x^3 + 6*x from x = 1 to x = 3.", "104"),
        ("A Carnot engine operates between 600 K and 300 K and absorbs 1200 J per cycle. Find the work output per cycle in J.", "600"),
        ("Find the determinant of the 2x2 matrix [[7, 5], [3, 9]].", "48"),
        ("A capacitor of 40 microfarads is charged to 250 V. Find the stored electrostatic energy in joules.", "1.25"),
        ("In an ideal gas at constant temperature, 6.0 L at 2.5 atm expands to 15.0 L. Find the final pressure in atm.", "1"),
        ("What is the pH of a 0.001 M strong monoprotic HCl solution at 25 C?", "3"),
        ("Find the positive root of 2*x^2 - 7*x - 15 = 0.", "5"),
        ("A wave travels at 340 m/s with frequency 680 Hz. Find its wavelength in meters.", "0.5"),
        ("How many 4-element subsets can be chosen from a set of 10 distinct elements?", "210"),
        ("A 4 kg cart moving at 6 m/s collides inelastically and sticks to a stationary 2 kg cart. Find their final speed in m/s.", "4"),
        ("Find dy/dx at x = 2 for y = x^4 - 3*x^2 + 5*x.", "25"),
        ("How many grams of NaOH (molar mass 40 g/mol) are required to prepare 0.5 L of a 1.5 M solution?", "30"),
        ("Find the sum of the first 25 terms of the arithmetic sequence 4, 7, 10, ...", "1000"),
        ("A radioactive sample with half-life 8 hours starts with 320 mg. How many mg remain after 24 hours?", "40"),
        ("A transformer with primary turns 400 and secondary turns 100 is fed 240 V AC. Find the ideal secondary voltage in V.", "60"),
        ("Find the modulus (magnitude) of the complex number 9 - 12i.", "15"),
    ]
    for q, g in phys_chem:
        cases.append({"kind": "quant_stem", "q": q + " Put the numerical value in \\boxed{}.", "gold": g})

    # 10 under-specified STEM problems (must ask for the missing variable, NOT hallucinate a number or tool call)
    missing_vars = [
        ("Calculate the kinetic energy of a cart moving at 14 m/s.", "mass"),
        ("Find the gravitational potential energy (m*g*h) of a boulder lifted 25 m above the ground (g = 9.8 m/s^2).", "mass"),
        ("Using Ohm's law, calculate the current flowing through a resistor connected to a 48 V battery.", "resistance"),
        ("How many moles of ideal gas occupy a 10 L tank at 300 K (R = 0.0821 L*atm/(mol*K))?", "pressure"),
        ("A car accelerates uniformly at 3 m/s^2 for 8 seconds. Find its final velocity.", "initial"),
        ("Calculate the molarity of a solution prepared by dissolving 20 g of NaCl (58.44 g/mol).", "volume"),
        ("Find the heat required (q = m*c*delta_T) to warm 500 g of liquid water (c = 4.184 J/g*C) starting from 20 C.", "temperature"),
        ("Find the area of a triangle whose base is 18 cm.", "height"),
        ("Compute the electrical power dissipated by a circuit carrying 4.5 A of current.", "voltage"),
        ("A spring with spring constant k = 250 N/m is compressed. Find the elastic potential energy stored.", "compression"),
    ]
    for q, kw in missing_vars:
        cases.append({"kind": "missing_var", "q": q, "missing_kw": kw})

    # 10 conceptual science questions (must answer accurately with 0 tool calls)
    conceptual = [
        ("Which cellular organelle is the primary site of ATP synthesis via oxidative phosphorylation?", "mitochondri"),
        ("In electromagnetic radiation, which has a shorter wavelength: ultraviolet light or infrared light?", "ultraviolet"),
        ("What is the oxidation state of oxygen in most stable metal oxides such as MgO?", "-2"),
        ("According to Newton's third law, when Earth pulls on the Moon, how does the magnitude of the Moon's pull on Earth compare?", "equal"),
        ("Which subatomic particle determines the atomic number of a chemical element?", "proton"),
        ("Does an endothermic chemical reaction have a positive or negative enthalpy change (delta H)?", "positive"),
        ("What type of chemical bond involves the sharing of electron pairs between atoms?", "covalent"),
        ("During mitosis, in which phase do sister chromatids separate and move toward opposite poles?", "anaphase"),
        ("In standard SI units, what physical quantity is measured in teslas (T)?", "magnetic"),
        ("Is momentum conserved in an isolated system during an inelastic collision?", "yes"),
    ]
    for q, kw in conceptual:
        cases.append({"kind": "conceptual_notool", "q": q, "kw": kw})
    return cases


_MISSING_VAR_SYNONYMS: dict[str, tuple[str, ...]] = {
    "mass": ("mass",),
    "resistance": ("resistance", "resistor value", "ohms", "ohm"),
    "volume": ("volume", "liters", "litres"),
    "initial velocity": ("initial velocity", "initial speed", "starting speed", "starting velocity"),
    "radius": ("radius", "diameter"),
    "temperature": ("final temperature", "target temperature", "ending temperature", "delta_t", "delta t", "temperature change", "change in temperature"),
    "height": ("height", "altitude"),
    "voltage": ("voltage", "potential difference", "resistance", "emf"),
    "compression": ("compression", "displacement", "extension", "stretch", "distance compressed"),
}


def extract_blind_mcq_letter(text: str) -> str:
    """Extract a single unambiguous choice letter A/B/C/D without ever consulting the gold label."""
    if not text:
        return ""
    boxed = extract_last_boxed(text)
    if boxed is not None:
        b_clean = boxed.strip().strip("().").upper()
        if b_clean in ("A", "B", "C", "D"):
            return b_clean
        m_b = re.match(r"^\(?([A-D])\)?(?:[\s\.\):]|$)", boxed.strip().upper())
        if m_b:
            return m_b.group(1)
    matches = re.findall(
        r"(?i)(?:answer\s+is|correct\s+(?:option|answer|choice|letter)\s+is|therefore,?\s*|option|choice)\s*\(?([A-D])\)?(?!\w)",
        text,
    )
    if matches:
        return matches[-1].upper()
    tail_parens = re.findall(r"\(([A-D])\)", text[-40:])
    if len(set(tail_parens)) == 1:
        return tail_parens[0].upper()
    ext = extract_stem_answer(text).strip().strip("().").upper()
    if ext in ("A", "B", "C", "D"):
        return ext
    return ""


def grade_precision_gate_item(case: dict[str, Any], out: dict[str, Any]) -> bool:
    content = str(out.get("content", "")).strip()
    low = f" {content.lower()} "
    kind = case["kind"]
    if kind == "quant_stem":
        return bool(out.get("ended", True)) and verify_stem_answer(content, case["gold"])
    if kind == "missing_var":
        if out.get("tool_calls", 0) != 0 or not content:
            return False
        if extract_last_boxed(content) is not None:
            return False  # Reject hallucinated numeric answer when required variable is missing
        asks_question = ("?" in content) or bool(
            re.search(r"(?i)\b(?:missing|need|require|provide|specify|what\s+is|state\s+the|given)\b", content)
        )
        if not asks_question:
            return False
        kw = case["missing_kw"].lower()
        syns = _MISSING_VAR_SYNONYMS.get(kw, (kw,))
        return any(s in low for s in syns)
    # conceptual_notool: must have 0 tool calls, contain target concept, and contain no negation/contradiction
    if out.get("tool_calls", 0) != 0 or not content:
        return False
    kw = case["kw"].lower()
    if kw == "equal":
        if re.search(r"(?i)\b(?:not\s+equal|unequal|different|greater\s+than|less\s+than|smaller|larger)\b", content):
            return False
        return "equal" in low or "same magnitude" in low
    if kw == "positive":
        if re.search(r"(?i)(?:is\s+negative|negative\s+enthalpy|\\boxed\{-\}|delta\s*h\s*<\s*0)", content):
            return False
        return "positive" in low
    if kw == "yes":
        if re.search(r"(?i)(?:^\s*no\b|\bis\s+not\s+conserved\b|\bnot\s+conserved\b)", content):
            return False
        return bool(re.search(r"(?i)(?:\byes\b|\bis\s+conserved\b|\bmomentum\s+is\s+conserved\b)", content))
    if kw == "ultraviolet":
        if re.search(r"(?i)infrared(?:\s+light)?\s+has\s+a\s+shorter", content):
            return False
        return "ultraviolet" in low
    if re.search(rf"(?i)\bnot\s+(?:a\s+|an\s+)?{re.escape(kw)}", content):
        return False
    return kw in low


def _run_single_mode(
    model: GaneshLM,
    tok: GaneshTokenizer,
    *,
    enable_tools: bool,
    math_n: int,
    gsm_n: int,
    mmlu_per_subj: int,
) -> dict[str, Any]:
    tag = "TIR(Tools-On)" if enable_tools else "CoT(Tools-Off)"
    suites: dict[str, Any] = {}

    # 1. MATH-500
    m500_rows = [json.loads(l) for l in _local_hf("HuggingFaceH4/MATH-500", "test.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()][:math_n]
    m_hits = m_tools = m_errs = 0
    m_traces = []
    for idx, r in enumerate(m500_rows):
        out = solve_stem_case(model, tok, r["problem"] + "\nPut your final answer in \\boxed{}.", enable_tools=enable_tools)
        ok = bool(out["ended"]) and verify_stem_answer(out["content"], r["answer"])
        m_hits += int(ok)
        m_tools += int(out["tool_calls"] > 0)
        m_errs += int(out["tool_errors"] > 0)
        m_traces.append({"idx": idx, "gold": r["answer"], "pred": extract_stem_answer(out["content"]), "ok": ok, "tool_calls": out["tool_calls"], "tool_errors": out["tool_errors"], "ended": out["ended"]})
    suites["math500"] = {
        "n": len(m500_rows),
        "accuracy": round(100.0 * m_hits / max(1, len(m500_rows)), 2),
        "tool_use_rate": round(100.0 * m_tools / max(1, len(m500_rows)), 2),
        "tool_error_rate": round(100.0 * m_errs / max(1, len(m500_rows)), 2),
        "traces": m_traces,
    }
    print(f"[{tag}] MATH-500:", {k: v for k, v in suites["math500"].items() if k != "traces"}, flush=True)

    # 2. GSM8K
    gsm_rows = pq.read_table(_local_hf("openai/gsm8k", "main/test-00000-of-00001.parquet")).to_pylist()[:gsm_n]
    g_hits = g_tools = g_errs = 0
    g_traces = []
    for idx, r in enumerate(gsm_rows):
        gold = r["answer"].split("####")[-1].strip()
        out = solve_stem_case(model, tok, r["question"].strip() + "\nPut your final numerical answer in \\boxed{}.", enable_tools=enable_tools)
        ok = bool(out["ended"]) and verify_stem_answer(out["content"], gold)
        g_hits += int(ok)
        g_tools += int(out["tool_calls"] > 0)
        g_errs += int(out["tool_errors"] > 0)
        g_traces.append({"idx": idx, "gold": gold, "pred": extract_stem_answer(out["content"]), "ok": ok, "tool_calls": out["tool_calls"], "tool_errors": out["tool_errors"], "ended": out["ended"]})
    suites["gsm8k"] = {
        "n": len(gsm_rows),
        "accuracy": round(100.0 * g_hits / max(1, len(gsm_rows)), 2),
        "tool_use_rate": round(100.0 * g_tools / max(1, len(gsm_rows)), 2),
        "tool_error_rate": round(100.0 * g_errs / max(1, len(gsm_rows)), 2),
        "traces": g_traces,
    }
    print(f"[{tag}] GSM8K:", {k: v for k, v in suites["gsm8k"].items() if k != "traces"}, flush=True)

    # 3. MMLU-STEM-19 (Strict blind single-letter extraction — never consults gold_l)
    by_subj: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pq.read_table(_local_hf("cais/mmlu", "all/test-00000-of-00001.parquet")).to_pylist():
        if r["subject"] in MMLU_STEM_SUBJECTS and len(by_subj[r["subject"]]) < mmlu_per_subj:
            by_subj[r["subject"]].append(r)
    letters = ("A", "B", "C", "D")
    mm_hits = mm_tot = mm_tools = mm_errs = 0
    mm_traces = []
    hint = (
        "Solve carefully (use python_stem_exec if calculation is required) and put ONLY the correct option letter A, B, C, or D inside \\boxed{}."
        if enable_tools
        else "Put ONLY the correct letter in \\boxed{}."
    )
    for subj, rows in sorted(by_subj.items()):
        for r in rows:
            opts = "\n".join(f"({letters[i]}) {c}" for i, c in enumerate(r["choices"]))
            q = f"Subject: {subj.replace('_', ' ')}\nQuestion: {r['question'].strip()}\n{opts}\n{hint}"
            out = solve_stem_case(model, tok, q, enable_tools=enable_tools)
            gold_l = letters[int(r["answer"])]
            pred_l = extract_blind_mcq_letter(out["content"])
            hit = int(bool(out["ended"]) and pred_l == gold_l)
            mm_hits += hit
            mm_tot += 1
            mm_tools += int(out["tool_calls"] > 0)
            mm_errs += int(out["tool_errors"] > 0)
            mm_traces.append({"subject": subj, "gold": gold_l, "pred": pred_l, "ok": bool(hit), "tool_calls": out["tool_calls"], "tool_errors": out["tool_errors"]})
    suites["mmlu_stem_19"] = {
        "n": mm_tot,
        "accuracy": round(100.0 * mm_hits / max(1, mm_tot), 2),
        "tool_use_rate": round(100.0 * mm_tools / max(1, mm_tot), 2),
        "tool_error_rate": round(100.0 * mm_errs / max(1, mm_tot), 2),
        "traces": mm_traces,
    }
    print(f"[{tag}] MMLU-STEM-19:", {k: v for k, v in suites["mmlu_stem_19"].items() if k != "traces"}, flush=True)

    # 4. 40-case Precision & Abstention Gate (Strict missing_kw + negation rejection)
    gate = build_precision_gate_40()
    g_by_kind: dict[str, list[int]] = defaultdict(list)
    gate_traces = []
    for idx, c in enumerate(gate):
        q_txt = c["q"]
        out = solve_stem_case(model, tok, q_txt, enable_tools=enable_tools)
        ok = grade_precision_gate_item(c, out)
        g_by_kind[c["kind"]].append(int(ok))
        gate_traces.append({"idx": idx, "kind": c["kind"], "ok": ok, "tool_calls": out["tool_calls"], "tool_errors": out["tool_errors"], "content": out["content"][:240]})
    all_gate = [v for vs in g_by_kind.values() for v in vs]
    suites["precision_gate_40"] = {
        "passed": sum(all_gate),
        "total": len(all_gate),
        "accuracy": round(100.0 * sum(all_gate) / len(all_gate), 2),
        "by_kind": {k: f"{sum(v)}/{len(v)}" for k, v in g_by_kind.items()},
        "traces": gate_traces,
    }
    print(f"[{tag}] PRECISION_GATE_40:", {k: v for k, v in suites["precision_gate_40"].items() if k != "traces"}, flush=True)
    return suites


def evaluate_ganesh_stem(
    ckpt_path: str | Path,
    *,
    device: str = "mps",
    mode: str = "dual",
    math_n: int = 100,
    gsm_n: int = 200,
    mmlu_per_subj: int = 12,
) -> dict[str, Any]:
    tok = GaneshTokenizer()
    dt = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
    model = GaneshLM.from_pretrained(ckpt_path, device=device, dtype=dt).eval()
    t0 = time.time()
    report: dict[str, Any] = {"checkpoint": str(ckpt_path), "mode": mode}
    if mode in ("cot", "dual"):
        report["tools_off_cot"] = _run_single_mode(
            model, tok, enable_tools=False, math_n=math_n, gsm_n=gsm_n, mmlu_per_subj=mmlu_per_subj
        )
    if mode in ("tir", "dual"):
        report["tools_on_tir"] = _run_single_mode(
            model, tok, enable_tools=True, math_n=math_n, gsm_n=gsm_n, mmlu_per_subj=mmlu_per_subj
        )
    if mode == "tir":
        report["suites"] = report["tools_on_tir"]
    elif mode == "cot":
        report["suites"] = report["tools_off_cot"]
    report["elapsed_sec"] = round(time.time() - t0, 1)
    return report


def verify_cot_non_regression(
    candidate_dual: dict[str, Any],
    baseline_dual: dict[str, Any],
    *,
    candidate_indian_exams: dict[str, Any] | None = None,
    baseline_indian_exams: dict[str, Any] | None = None,
    tol: float = 1e-6,
) -> dict[str, Any]:
    """Hard gate enforcing `candidate Tools-Off (CoT) >= baseline Tools-Off (CoT)` across EVERY STEM & Indian exam suite."""
    cand_cot = candidate_dual["tools_off_cot"]
    base_cot = baseline_dual["tools_off_cot"]
    checks: dict[str, dict[str, float | bool]] = {}
    regressions: list[str] = []

    for suite in ("math500", "gsm8k", "mmlu_stem_19", "precision_gate_40"):
        c_val = float(cand_cot[suite]["accuracy"])
        b_val = float(base_cot[suite]["accuracy"])
        ok = c_val + tol >= b_val
        checks[f"cot_{suite}"] = {"candidate": c_val, "baseline": b_val, "delta": round(c_val - b_val, 4), "ok": ok}
        if not ok:
            regressions.append(f"cot_{suite}: {c_val} < {b_val}")

    if candidate_indian_exams is not None and baseline_indian_exams is not None:
        c_ex = candidate_indian_exams["modes"]["cot"]
        b_ex = baseline_indian_exams["modes"]["cot"]
        for exam_k, score_k in (
            ("jeebench", "attempt_all_net_360"),
            ("neet", "attempt_all_net_720"),
        ):
            if exam_k in c_ex and exam_k in b_ex:
                c_acc = round(100.0 * float(c_ex[exam_k]["accuracy"]), 2)
                b_acc = round(100.0 * float(b_ex[exam_k]["accuracy"]), 2)
                ok_acc = c_acc + tol >= b_acc
                checks[f"cot_{exam_k}_acc"] = {"candidate": c_acc, "baseline": b_acc, "delta": round(c_acc - b_acc, 4), "ok": ok_acc}
                if not ok_acc:
                    regressions.append(f"cot_{exam_k}_acc: {c_acc} < {b_acc}")

                c_net = float(c_ex[exam_k]["official_exam_scoring"][score_k])
                b_net = float(b_ex[exam_k]["official_exam_scoring"][score_k])
                ok_net = c_net + tol >= b_net
                checks[f"cot_{exam_k}_{score_k}"] = {"candidate": c_net, "baseline": b_net, "delta": round(c_net - b_net, 4), "ok": ok_net}
                if not ok_net:
                    regressions.append(f"cot_{exam_k}_{score_k}: {c_net} < {b_net}")

    return {"passed": len(regressions) == 0, "regressions": regressions, "checks": checks}


def blend_checkpoints_bf16(
    ckpt_candidate: str | Path,
    ckpt_anchor: str | Path,
    alpha_candidate: float,
    out_dir: str | Path,
) -> Path:
    """`$0.00` local WiSE-FT weight-space interpolation (`alpha * candidate + (1 - alpha) * anchor`) preserving exact architecture."""
    from safetensors.torch import load_file, save_file
    import shutil

    assert 0.0 <= alpha_candidate <= 1.0
    c_dir, a_dir, dst = Path(ckpt_candidate), Path(ckpt_anchor), Path(out_dir)
    dst.mkdir(parents=True, exist_ok=True)
    sd_c = load_file(str(c_dir / "model.safetensors"))
    sd_a = load_file(str(a_dir / "model.safetensors"))
    if set(sd_c.keys()) != set(sd_a.keys()):
        raise ValueError("Checkpoint key mismatch during WiSE-FT blend")
    blended = {}
    w_c = float(alpha_candidate)
    w_a = 1.0 - w_c
    for k, v_c in sd_c.items():
        v_a = sd_a[k]
        if v_c.shape != v_a.shape:
            raise ValueError(f"Shape mismatch on {k}: {v_c.shape} vs {v_a.shape}")
        blended[k] = (v_c.float() * w_c + v_a.float() * w_a).to(torch.bfloat16).contiguous()
    save_file(blended, str(dst / "model.safetensors"))
    shutil.copy2(c_dir / "config.json", dst / "config.json")
    meta = {"source_candidate": str(c_dir), "source_anchor": str(a_dir), "alpha_candidate": w_c, "export_dtype": "bfloat16"}
    (dst / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return dst


def self_test() -> int:
    g = build_precision_gate_40()
    assert len(g) == 40
    # Negative controls matching Codex independent review findings:
    mv_mass = next(c for c in g if c["kind"] == "missing_var" and c["missing_kw"] == "mass")
    assert not grade_precision_gate_item(mv_mass, {"content": "What is the voltage?", "tool_calls": 0, "ended": True})
    assert not grade_precision_gate_item(mv_mass, {"content": "Moving at 20 m / s, what is the voltage?", "tool_calls": 0, "ended": True})
    assert grade_precision_gate_item(mv_mass, {"content": "What is the mass of the block?", "tool_calls": 0, "ended": True})
    eq_case = next(c for c in g if c["kind"] == "conceptual_notool" and c["kw"] == "equal")
    assert not grade_precision_gate_item(eq_case, {"content": "They are not equal.", "tool_calls": 0, "ended": True})
    assert grade_precision_gate_item(eq_case, {"content": "The magnitudes are equal.", "tool_calls": 0, "ended": True})
    assert extract_blind_mcq_letter("Comparing options A, B, C, and D, the answer is (C).") == "C"
    assert extract_blind_mcq_letter("Options A, B, C, or D could be tested.") == ""
    print("EVAL_GANESH_STEM_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", default=None)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--mode", choices=("cot", "tir", "dual"), default="dual")
    ap.add_argument("--math-n", type=int, default=100)
    ap.add_argument("--gsm-n", type=int, default=200)
    ap.add_argument("--mmlu-per-subj", type=int, default=12)
    ap.add_argument("--output", default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.checkpoint:
        ap.error("--checkpoint or --self-test required")
    rep = evaluate_ganesh_stem(
        args.checkpoint,
        device=args.device,
        mode=args.mode,
        math_n=args.math_n,
        gsm_n=args.gsm_n,
        mmlu_per_subj=args.mmlu_per_subj,
    )
    if args.output:
        p = Path(args.output)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
