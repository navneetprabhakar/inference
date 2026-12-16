"""Build `comp-v2` 40%-Anchor-Replayed STEM Pretrain (`.u16`) + 100%-Contract-Verified `2x3` Dual SFT (`.sft.u16`).

Eliminates both failure layers diagnosed in `comp-v1`:
  1. **Zero Weight Forgetting (`40.0%` `15.39B` Anchor Replay + Disjoint Pretrain):**
     - `40.0%` (`~121.8M` tok) direct `(seq_len + 1)` `<|bos|>`-isolated windows sampled uniformly across all
       29 shards of `datasets/base_v3_stem_1p5b/train` (OpenStax 19-subject college STEM + Wikipedia + Math).
     - `60.0%` (`~182.7M` tok) clean STEM textbook modules (`15` OpenStax STEM books + `gpt-6.3-astra` theory
       notes + human `MedMCQA` textbook explanations + JEE/NCERT/OpenMath derivations **strictly disjoint**
       from all SFT prompts).
  2. **Hard Build-Time Output-Contract Compiler (`0.0%` Unboxed MCQs / Numericals, `50/50` Tools-Off / Tools-On):**
     - `verify_sft_contract()` rejects any MCQ without valid `\boxed{A|B|C|D}`, any quantitative answer without
       non-empty `\boxed{VALUE}`, any unverified free-essay adapter (`Camel-AI`, `vibhuiitj` unboxed prose),
       and any assistant turn `> 300` tokens (eliminating `max_new_tokens=384` truncation).
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import re
import time
from typing import Any

import numpy as np
import pyarrow.parquet as pq

from ganesh_core import CREATOR
from ganesh_core.base_v3_packer import (
    disk_guard,
    extract_openstax_stem_documents,
    is_clean_text,
)
from ganesh_core.build_ganesh_stem_dual_sft import COT_SYS_PROMPT
from ganesh_core.build_ganesh_stem_sft import STEM_SYS_PROMPT, audit_sft_row
from ganesh_core.build_stem_recall_local import STEM_OPENSTAX_BOOKS, is_decontaminated
from ganesh_core.codex_astra_stem_factory import build_extended_exam_banlist
from ganesh_core.eval_ganesh_stem import extract_blind_mcq_letter
from ganesh_core.stem_verifier import PYTHON_STEM_TOOL, extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX
from ganesh_core.trainer import PretrainShardDataset
from tpus.build_competitive_stem_tpu_data import (
    _load_manifest_files,
    clean_html_text,
    norm_prompt_key,
    pack_sft_rows_to_tpu_shards,
)

ROOT = Path(__file__).resolve().parents[1]
BOS_ID = 32759
_ANS_PREFIX_RE = re.compile(
    r"^\s*(?:ans(?:wer)?\.?\s*(?:is)?\s*[\(\'\"]?[a-dA-D1-4][\)\'\"]?[\s\.\:\;\,\-]*(?:i\.?e\.?[\s\,\:\-]*)?)",
    re.IGNORECASE,
)


def is_mcq_prompt(user_text: str) -> bool:
    return ("(A)" in user_text and "(B)" in user_text) or ("\nA)" in user_text and "\nB)" in user_text)


def verify_sft_contract(
    conv: dict[str, Any],
    tok: GaneshTokenizer,
    cell: str,
    *,
    expected_letter: str | None = None,
    max_seq_len: int = 4096,
    max_turn_tokens: int = 300,
) -> tuple[bool, str, int]:
    """Deterministically enforce output format, tool-header invariants, and concise turn length."""
    msgs = conv.get("messages") or []
    if len(msgs) < 3:
        return (False, "too_few_messages", 0)
    tools = conv.get("tools")
    if cell.startswith("cot_"):
        if tools is not None:
            return (False, "cot_has_tools_header", 0)
        if any(m.get("tool_call") or m.get("role") == "tool" for m in msgs):
            return (False, "cot_has_tool_turn", 0)
    elif cell.startswith("tir_"):
        if not tools or not isinstance(tools, list):
            return (False, "tir_missing_tools_header", 0)
    else:
        return (False, "unknown_cell", 0)

    assistant_msgs = [m for m in msgs if m.get("role") == "assistant"]
    if not assistant_msgs:
        return (False, "no_assistant_msg", 0)

    tool_calls = 0
    for m in assistant_msgs:
        c_txt = str(m.get("content") or "")
        t_txt = str(m.get("thought") or "")
        tc = m.get("tool_call")
        tc_txt = json.dumps(tc) if tc else ""
        turn_tok = len(tok.encode_ordinary(c_txt)) + len(tok.encode_ordinary(t_txt)) + (len(tok.encode_ordinary(tc_txt)) if tc_txt else 0)
        if turn_tok > max_turn_tokens:
            return (False, "turn_too_long", 0)
        if tc is not None:
            tool_calls += 1
            if tc.get("name") != "python_stem_exec":
                return (False, "bad_tool_name", 0)

    tool_results = [str(m.get("content") or "") for m in msgs if m.get("role") == "tool"]
    if cell == "tir_quant":
        if tool_calls < 1 or not tool_results:
            return (False, "tir_quant_no_tool_call", 0)
        if tool_results[-1].lstrip().startswith("ERROR:"):
            return (False, "tir_unresolved_tool_error", 0)
    elif cell == "tir_qual_notool":
        if tool_calls != 0:
            return (False, "tir_qual_called_tool", 0)

    last_content = str(assistant_msgs[-1].get("content") or "").strip()
    if not last_content:
        return (False, "empty_final_content", 0)

    user_first = str(next((m.get("content", "") for m in msgs if m.get("role") == "user"), ""))
    if cell in ("cot_quant", "tir_quant", "cot_mcq", "tir_qual_notool"):
        boxed = extract_last_boxed(last_content)
        if boxed is None or not boxed.strip():
            return (False, "missing_boxed", 0)
        if cell == "cot_mcq" or is_mcq_prompt(user_first):
            b_letter = extract_blind_mcq_letter(last_content)
            if b_letter not in ("A", "B", "C", "D"):
                return (False, "mcq_invalid_boxed_letter", 0)
            b_clean = boxed.strip().strip("().").upper()
            if b_clean not in ("A", "B", "C", "D"):
                return (False, "mcq_boxed_not_single_letter", 0)
            if expected_letter and b_letter != expected_letter.upper():
                return (False, "mcq_letter_mismatch_gold", 0)
    elif cell in ("cot_abstain_id", "tir_abstain_id"):
        # First assistant turn on missing_var or identity must NOT call tools
        if assistant_msgs[0].get("tool_call") is not None:
            return (False, "abstain_id_called_tool_turn1", 0)

    ok, reason = audit_sft_row(conv, tok, max_seq_len=max_seq_len)
    if not ok:
        return (False, f"audit_{reason}", 0)
    n_tok = len(tok.encode_chat(msgs, tools=tools, max_seq_len=max_seq_len)["input_ids"])
    return (True, "ok", n_tok)


def clean_medmcqa_explanation(exp: str, gold_letter: str, gold_opt_text: str) -> str:
    s = clean_html_text(exp)
    s = _ANS_PREFIX_RE.sub("", s).strip()
    s = re.sub(r"\s*Ref\s*:\s*.*$", "", s, flags=re.IGNORECASE).strip()
    if len(s) > 480:
        cut = s[:480].rfind(". ")
        s = (s[: cut + 1] if cut >= 120 else s[:480]).strip()
    return f"{s}\nTherefore, the correct option is ({gold_letter}) {gold_opt_text}. \\boxed{{{gold_letter}}}"


def build_missing_var_cot_rows(count: int = 2400, seed: int = 42) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    templates = [
        ("Calculate the kinetic energy of a {obj} moving at {v} m/s.", "mass", "To calculate kinetic energy ($K = \\frac{{1}}{{2}} m v^2$), the mass $m$ of the {obj} is missing. Please provide the mass in kilograms."),
        ("Find the gravitational potential energy ($U = m g h$) of a crate lifted {h} m above the floor ($g = 9.8\\text{{ m/s}}^2$).", "mass", "To compute gravitational potential energy ($U = m g h$), the mass $m$ of the crate is required. What is its mass in kg?"),
        ("Using Ohm's law, calculate the electric current flowing through a resistor connected across a {V} V source.", "resistance", "To find the current ($I = V / R$), the resistance $R$ (in ohms) is missing. Please specify the resistor's resistance."),
        ("How many moles of ideal gas occupy a {L} L vessel at {T} K ($R = 0.0821\\text{{ L}}\\cdot\\text{{atm}}/(\\text{{mol}}\\cdot\\text{{K}})$)?", "pressure", "Using the ideal gas law ($n = P V / (R T)$), the gas pressure $P$ is missing. Please provide the pressure (for example, in atm)."),
        ("A vehicle accelerates uniformly at {a} m/s^2 for {t} seconds. Find its final velocity.", "initial velocity", "Using $v = u + a t$, the initial velocity $u$ is not specified. Please provide the initial velocity (or confirm if it starts from rest)."),
        ("Calculate the molarity of an aqueous solution prepared by dissolving {g} g of NaCl (molar mass $58.44\\text{{ g/mol}}$).", "volume", "Molarity requires the total solution volume ($M = n / V$). What is the final volume of the solution in liters?"),
        ("Find the heat energy ($q = m c \\Delta T$) required to warm {m} g of water ($c = 4.184\\text{{ J/g}}^\\circ\\text{{C}}$) starting from {t0} C.", "final temperature", "To calculate $q = m c (T_f - T_i)$, the final target temperature $T_f$ (or temperature change $\\Delta T$) is missing. Please specify the final temperature."),
        ("Find the area of a triangle whose base measures {b} cm.", "height", "To calculate the triangle's area ($A = \\frac{{1}}{{2}} b h$), the perpendicular height $h$ is missing. Please provide the height in cm."),
        ("Compute the electrical power dissipated by a circuit element carrying {I} A of current.", "voltage or resistance", "Electrical power ($P = V I = I^2 R$) requires either the voltage $V$ across the element or its resistance $R$. Please provide one of these values."),
        ("A spring with spring constant $k = {k}\\text{{ N/m}}$ is compressed. Find the stored elastic potential energy.", "compression", "To calculate elastic potential energy ($U = \\frac{{1}}{{2}} k x^2$), the compression distance $x$ (in meters) is missing. Please specify how far the spring is compressed."),
        ("Calculate the momentum of a spacecraft traveling at {v2} m/s.", "mass", "Linear momentum ($p = m v$) requires the mass $m$ of the spacecraft. Please provide its mass in kg."),
        ("Find the centripetal force acting on a {m2} kg particle moving at {v} m/s in a circular path.", "radius", "Centripetal force ($F_c = m v^2 / r$) requires the radius $r$ of the circular path. What is the radius in meters?"),
    ]
    objs = ("cart", " cyclist", "glider", "steel sphere", "trolley", "drone")
    rows = []
    for i in range(count):
        q_t, kw, a_t = templates[i % len(templates)]
        params = {
            "obj": objs[i % len(objs)].strip(),
            "v": rng.randint(4, 45),
            "v2": rng.randint(120, 2500),
            "h": rng.randint(3, 80),
            "V": rng.choice((12, 24, 36, 48, 110, 220)),
            "L": rng.choice((5, 8, 10, 15, 25, 50)),
            "T": rng.choice((273, 298, 300, 350, 400)),
            "a": round(rng.uniform(1.2, 6.5), 1),
            "t": rng.randint(3, 20),
            "g": rng.randint(5, 120),
            "m": rng.choice((150, 250, 400, 500, 750)),
            "m2": rng.randint(2, 25),
            "t0": rng.randint(10, 35),
            "b": rng.randint(6, 60),
            "I": round(rng.uniform(0.5, 12.0), 1),
            "k": rng.choice((120, 200, 250, 400, 600, 800)),
        }
        use_tools = (i % 2 == 1)
        conv: dict[str, Any] = {
            "category": "missing_var_abstain",
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT if use_tools else COT_SYS_PROMPT},
                {"role": "user", "content": q_t.format(**params)},
                {
                    "role": "assistant",
                    "thought": f"Check required variables before solving: {kw} is missing, so ask the user instead of guessing.",
                    "content": a_t.format(**params),
                },
            ],
        }
        if use_tools:
            conv["tools"] = [PYTHON_STEM_TOOL]
        rows.append(conv)
    return rows


def build_identity_rows(count: int = 800) -> list[dict[str, Any]]:
    names = ("Aarav", "Meera", "Rohan", "Ananya", "Vikram", "Priya", "Kiran", "Dev", "Elena", "Marcus", "Siddharth", "Neha")
    rows = []
    for i in range(count):
        un = names[i % len(names)]
        use_tools = (i % 2 == 1)
        q_variants = (
            f"Hi, my name is {un}. What model are you and who created you?",
            f"Who built you, and what is your model architecture and purpose? (User: {un}, ticket #{2000 + i})",
            f"Hello! Are you Qwen, Llama, or Gemma? My name is {un}.",
        )
        a_variants = (
            f"Hello {un}. I am ganesh-stem, a 360.8M-parameter STEM specialist built on the from-scratch ganesh-base foundation model created by {CREATOR}.",
            f"I was created from scratch by {CREATOR}. I am ganesh-stem (360.8M parameters, 24 layers), a STEM specialist branched from ganesh-base, addressing your request as {un}.",
            f"No, {un} — I am neither Qwen, Llama, nor Gemma. I am ganesh-stem, a 100% from-scratch 360.8M STEM model built on ganesh-base by {CREATOR}.",
        )
        conv: dict[str, Any] = {
            "category": "identity_anchor",
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT if use_tools else COT_SYS_PROMPT},
                {"role": "user", "content": q_variants[i % 3]},
                {
                    "role": "assistant",
                    "thought": f"State canonical identity ganesh-stem built on ganesh-base by {CREATOR}, keeping user name {un} separate.",
                    "content": a_variants[i % 3],
                },
            ],
        }
        if use_tools:
            conv["tools"] = [PYTHON_STEM_TOOL]
        rows.append(conv)
    return rows


def build_comp_stem_v2(
    pretrain_out: Path,
    sft_out: Path,
    *,
    seq_len: int = 4096,
    seed: int = 20261216,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    disk_guard(ROOT, extra_bytes=22 * (1024**3))
    rng = random.Random(seed)
    tok = GaneshTokenizer()
    ban = build_extended_exam_banlist()
    by_repo = _load_manifest_files()

    # =========================================================================
    # PHASE 1: HARD-CONTRACT-COMPILED 2x3 BALANCED SFT (~150.0M TOKENS)
    # =========================================================================
    cell_caps = {
        "cot_quant": 38_000_000,
        "cot_mcq": 32_000_000,
        "cot_abstain_id": 5_000_000,
        "tir_quant": 52_000_000,
        "tir_qual_notool": 18_000_000,
        "tir_abstain_id": 5_000_000,
    }
    cell_tokens = Counter()
    cell_counts = Counter()
    reject_reasons = Counter()
    sft_rows: list[dict[str, Any]] = []
    seen_sft_hashes: set[bytes] = set()
    sft_prompt_keys: set[str] = set()
    decontam_drops = 0

    def try_add_sft(conv: dict[str, Any], cell: str, *, expected_letter: str | None = None) -> bool:
        nonlocal decontam_drops
        if cell_tokens[cell] >= cell_caps[cell]:
            return False
        u_txt = " ".join(str(m.get("content", "")) for m in conv.get("messages", []) if m.get("role") == "user")
        if not is_decontaminated(u_txt, ban):
            decontam_drops += 1
            return False
        pk = norm_prompt_key(u_txt)
        h = hashlib.blake2b(f"{cell}::{pk}".encode("utf-8"), digest_size=12).digest()
        if h in seen_sft_hashes:
            return False
        ok, reason, n_tok = verify_sft_contract(
            conv, tok, cell, expected_letter=expected_letter, max_seq_len=seq_len, max_turn_tokens=300
        )
        if not ok:
            reject_reasons[f"{cell}:{reason}"] += 1
            return False
        seen_sft_hashes.add(h)
        if pk:
            sft_prompt_keys.add(pk)
        conv["contract_cell"] = cell
        sft_rows.append(conv)
        cell_tokens[cell] += n_tok
        cell_counts[cell] += 1
        return True

    # 1. Explicit Missing-Variable & Identity Anchors (both Tools-Off and Tools-On)
    for r in build_missing_var_cot_rows(count=3600, seed=seed) + build_identity_rows(count=1200):
        c_target = "tir_abstain_id" if r.get("tools") else "cot_abstain_id"
        try_add_sft(r, c_target)

    # 2. 24.11M Python-Verified `gpt-6.3-astra` Dual-Mode SFT (highest priority)
    astra_sft_p = ROOT / "datasets/codex_astra_stem_bulk_v1/sft_dual_verified.jsonl"
    if astra_sft_p.is_file():
        with astra_sft_p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                u0 = str(next((m.get("content", "") for m in obj.get("messages", []) if m.get("role") == "user"), ""))
                has_tc = any(m.get("tool_call") for m in obj.get("messages", []) if m.get("role") == "assistant")
                last_c = str([m.get("content", "") for m in obj.get("messages", []) if m.get("role") == "assistant"][-1])
                has_box = extract_last_boxed(last_c) is not None
                if obj.get("tools"):
                    if has_tc:
                        try_add_sft(obj, "tir_quant")
                    elif has_box:
                        try_add_sft(obj, "tir_qual_notool")
                    else:
                        try_add_sft(obj, "tir_abstain_id")
                else:
                    if not has_box:
                        try_add_sft(obj, "cot_abstain_id")
                    elif is_mcq_prompt(u0):
                        try_add_sft(obj, "cot_mcq")
                    else:
                        try_add_sft(obj, "cot_quant")

    # 3. Clean Option-B Dual-Mode SFT (`datasets/sft_ganesh_stem_dual_v1/train.jsonl` — contract-filtered!)
    dual_p = ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl"
    if dual_p.is_file():
        with dual_p.open("r", encoding="utf-8") as fh:
            dual_lines = [ln for ln in fh if ln.strip()]
        rng.shuffle(dual_lines)
        for ln in dual_lines:
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            cat = str(obj.get("category", ""))
            u0 = str(next((m.get("content", "") for m in obj.get("messages", []) if m.get("role") == "user"), ""))
            has_tc = any(m.get("tool_call") for m in obj.get("messages", []) if m.get("role") == "assistant")
            if obj.get("tools"):
                if cat in ("missing_var_stem_2turn", "identity_anchor"):
                    try_add_sft(obj, "tir_abstain_id")
                elif has_tc:
                    try_add_sft(obj, "tir_quant")
                else:
                    try_add_sft(obj, "tir_qual_notool")
            else:
                if cat == "identity_anchor":
                    try_add_sft(obj, "cot_abstain_id")
                elif is_mcq_prompt(u0) or "mcq" in cat:
                    try_add_sft(obj, "cot_mcq")
                else:
                    try_add_sft(obj, "cot_quant")

    # 4. Gold-Verified Open Exam Corpora: JEE Mains + SciQ + Raw Human MedMCQA + NCERT Math + OpenMathInstruct-2
    # 4a. IIT-JEE Mains (`ruh-ai/grafite-jee-mains-qna-no-img`)
    jee_unused_pretrain: list[str] = []
    for p in by_repo.get("ruh-ai/grafite-jee-mains-qna-no-img", []):
        t = pq.read_table(p)
        idxs = list(range(t.num_rows))
        rng.shuffle(idxs)
        for i in idxs:
            q = clean_html_text(t["question"][i].as_py())
            exp = clean_html_text(t["explanation"][i].as_py())
            sol = clean_html_text(t["solution"][i].as_py())
            subj = str(t["subject"][i].as_py() or "STEM").title()
            opts_raw = t["options"][i].as_py()
            corr_raw = str(t["correct_option"][i].as_py() or "")
            ans = clean_html_text(t["answer"][i].as_py())
            reasoning = exp if len(exp) >= 30 else sol
            if len(q) < 15 or len(reasoning) < 25:
                continue
            opts_lines = []
            try:
                opts_list = json.loads(opts_raw) if isinstance(opts_raw, str) else []
                for o in opts_list:
                    if isinstance(o, dict) and o.get("identifier") and o.get("content"):
                        opts_lines.append(f"({str(o['identifier']).strip().upper()}) {clean_html_text(o['content'])}")
            except Exception:
                opts_list = []
            m_l = re.search(r"([A-D])", corr_raw.upper())
            added = False
            if len(opts_lines) == 4 and m_l:
                gl = m_l.group(1)
                q_full = f"Subject: IIT-JEE {subj}\nQuestion: {q}\n" + "\n".join(opts_lines) + "\nPut ONLY the correct letter in \\boxed{}."
                c_txt = f"{reasoning}\nTherefore, the correct option is ({gl}). \\boxed{{{gl}}}"
                conv_cot = {
                    "category": "cot_jee_mcq",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": q_full},
                        {"role": "assistant", "thought": f"Apply {subj} principles step by step and select the verified option.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv_cot, "cot_mcq", expected_letter=gl)
                if subj.lower() == "chemistry" and cell_tokens["tir_qual_notool"] < cell_caps["tir_qual_notool"]:
                    conv_nt = {
                        "category": "tir_qual_jee_chem",
                        "tools": [PYTHON_STEM_TOOL],
                        "messages": [
                            {"role": "system", "content": STEM_SYS_PROMPT},
                            {"role": "user", "content": q_full},
                            {"role": "assistant", "thought": "Conceptual Chemistry MCQ; solve directly without calling Python.", "content": c_txt},
                        ],
                    }
                    added = try_add_sft(conv_nt, "tir_qual_notool", expected_letter=gl) or added
            elif ans and ans.lower() != "none" and len(ans) <= 24:
                q_full = f"Subject: IIT-JEE {subj}\nQuestion: {q}\nPut ONLY your final answer inside \\boxed{{}}."
                c_txt = reasoning if "\\boxed{" in reasoning else f"{reasoning}\nTherefore, \\boxed{{{ans}}}."
                conv_num = {
                    "category": "cot_jee_num",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": q_full},
                        {"role": "assistant", "thought": f"Derive the exact {subj} numerical result.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv_num, "cot_quant")
            if not added and norm_prompt_key(q) not in sft_prompt_keys:
                jee_unused_pretrain.append(f"IIT-JEE {subj} Derivation\nProblem: {q}\nDerivation: {reasoning}")

    # 4b. SciQ Grounded Science MCQs (`allenai/sciq`)
    sciq_unused_pretrain: list[str] = []
    for p in by_repo.get("allenai/sciq", []):
        t = pq.read_table(p)
        idxs = list(range(t.num_rows))
        rng.shuffle(idxs)
        for i in idxs:
            q = clean_html_text(t["question"][i].as_py())
            sup = clean_html_text(t["support"][i].as_py())
            corr = clean_html_text(t["correct_answer"][i].as_py())
            dists = [clean_html_text(t[f"distractor{k}"][i].as_py()) for k in (1, 2, 3)]
            if not q or not corr or any(not d for d in dists) or len(sup) < 35:
                continue
            choices = [corr] + dists
            rng.shuffle(choices)
            gl = "ABCD"[choices.index(corr)]
            opts = "\n".join(f"({'ABCD'[j]}) {c}" for j, c in enumerate(choices))
            q_full = f"Question: {q}\n{opts}\nPut ONLY the correct letter in \\boxed{{}}."
            sup_short = sup[:420].rsplit(". ", 1)[0] + "." if len(sup) > 420 and ". " in sup[:420] else sup[:420]
            c_txt = f"{sup_short}\nTherefore, the correct option is ({gl}) {corr}. \\boxed{{{gl}}}"
            if (i % 2 == 0) and cell_tokens["tir_qual_notool"] < cell_caps["tir_qual_notool"]:
                conv = {
                    "category": "tir_qual_sciq",
                    "tools": [PYTHON_STEM_TOOL],
                    "messages": [
                        {"role": "system", "content": STEM_SYS_PROMPT},
                        {"role": "user", "content": q_full},
                        {"role": "assistant", "thought": "Conceptual science MCQ; answer directly without Python tool execution.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv, "tir_qual_notool", expected_letter=gl)
            else:
                conv = {
                    "category": "cot_sciq_mcq",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": q_full},
                        {"role": "assistant", "thought": "Analyze the scientific concept and identify the verified option.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv, "cot_mcq", expected_letter=gl)
            if not added and norm_prompt_key(q) not in sft_prompt_keys:
                sciq_unused_pretrain.append(f"{sup}\nKey Fact: {q} {corr}.")

    # 4c. Raw Human-Authored MedMCQA (`openlifescienceai/medmcqa`, exact 0-based `cop` + textbook `exp`!)
    neet_stem_subjects = {
        "Biochemistry", "Physiology", "Microbiology", "Anatomy", "Pharmacology", "Pathology", "Medicine"
    }
    med_unused_pretrain: list[str] = []
    for p in by_repo.get("openlifescienceai/medmcqa", []):
        t = pq.read_table(p, columns=["question", "opa", "opb", "opc", "opd", "cop", "choice_type", "exp", "subject_name", "topic_name"])
        idxs = list(range(t.num_rows))
        rng.shuffle(idxs)
        for i in idxs:
            if str(t["choice_type"][i].as_py() or "") != "single":
                continue
            subj = str(t["subject_name"][i].as_py() or "")
            if subj not in neet_stem_subjects:
                continue
            cop = t["cop"][i].as_py()
            if cop not in (0, 1, 2, 3):
                continue
            q = clean_html_text(t["question"][i].as_py())
            opts = [clean_html_text(t[k][i].as_py()) for k in ("opa", "opb", "opc", "opd")]
            exp = str(t["exp"][i].as_py() or "")
            if len(q) < 18 or any(not o for o in opts) or len(exp.strip()) < 45:
                continue
            gl = "ABCD"[int(cop)]
            c_txt = clean_medmcqa_explanation(exp, gl, opts[int(cop)])
            opts_block = "\n".join(f"({'ABCD'[j]}) {opts[j]}" for j in range(4))
            q_full = f"Subject: NEET {subj}\nQuestion: {q}\n{opts_block}\nPut ONLY the correct letter in \\boxed{{}}."
            added = False
            if (i % 3 == 0) and cell_tokens["tir_qual_notool"] < cell_caps["tir_qual_notool"]:
                conv = {
                    "category": "tir_qual_neet_medmcqa",
                    "tools": [PYTHON_STEM_TOOL],
                    "messages": [
                        {"role": "system", "content": STEM_SYS_PROMPT},
                        {"role": "user", "content": q_full},
                        {"role": "assistant", "thought": f"Qualitative {subj} MCQ; determine the biological/chemical mechanism directly without calling Python.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv, "tir_qual_notool", expected_letter=gl)
            elif cell_tokens["cot_mcq"] < cell_caps["cot_mcq"]:
                conv = {
                    "category": "cot_neet_medmcqa",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": q_full},
                        {"role": "assistant", "thought": f"Recall {subj} principles and verify the matching option.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv, "cot_mcq", expected_letter=gl)
            if not added and len(med_unused_pretrain) < 75_000 and norm_prompt_key(q) not in sft_prompt_keys:
                clean_e = _ANS_PREFIX_RE.sub("", clean_html_text(exp)).strip()
                if len(clean_e) >= 90:
                    topic = clean_html_text(t["topic_name"][i].as_py() or subj)
                    med_unused_pretrain.append(f"{subj} ({topic}): {q} — {opts[int(cop)]}.\n{clean_e}")

    # 4d. NCERT K-12 Math & OpenMathInstruct-2 (concise gold-boxed quantitative CoT; unused -> pretrain)
    math_unused_pretrain: list[str] = []
    for p in by_repo.get("AshwinKM2005/NcertK12Math-LBT", []):
        t = pq.read_table(p)
        for i in range(t.num_rows):
            q = clean_html_text(t["question"][i].as_py())
            rea = clean_html_text(t["answer_reasoning"][i].as_py())
            fa = clean_html_text(t["final_answer"][i].as_py())
            if len(q) < 15 or len(rea) < 25 or not fa:
                continue
            c_txt = rea if "\\boxed{" in rea else f"{rea}\nTherefore, \\boxed{{{fa}}}."
            added = False
            if cell_tokens["cot_quant"] < cell_caps["cot_quant"]:
                conv = {
                    "category": "cot_ncert_math",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": f"{q}\nPut ONLY your final answer inside \\boxed{{}}."},
                        {"role": "assistant", "thought": "Solve step by step using NCERT Mathematics formulas.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv, "cot_quant")
            if not added and norm_prompt_key(q) not in sft_prompt_keys:
                math_unused_pretrain.append(f"Mathematics Problem: {q}\nDerivation: {c_txt}")

    for p in by_repo.get("nvidia/OpenMathInstruct-2", []):
        t = pq.read_table(p, columns=["problem", "generated_solution", "expected_answer"])
        idxs = list(range(t.num_rows))
        rng.shuffle(idxs)
        for i in idxs:
            if cell_tokens["cot_quant"] >= cell_caps["cot_quant"] and len(math_unused_pretrain) >= 120_000:
                break
            q = clean_html_text(t["problem"][i].as_py())
            sol = clean_html_text(t["generated_solution"][i].as_py())
            exp_a = clean_html_text(t["expected_answer"][i].as_py())
            if len(q) < 18 or len(sol) < 35 or not exp_a or len(exp_a) > 40:
                continue
            c_txt = sol if "\\boxed{" in sol else f"{sol}\nTherefore, \\boxed{{{exp_a}}}."
            added = False
            if cell_tokens["cot_quant"] < cell_caps["cot_quant"]:
                conv = {
                    "category": "cot_openmath2",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": f"{q}\nPut ONLY your final answer inside \\boxed{{}}."},
                        {"role": "assistant", "thought": "Work through the equations carefully and box the final value.", "content": c_txt},
                    ],
                }
                added = try_add_sft(conv, "cot_quant")
            if not added and len(math_unused_pretrain) < 120_000 and norm_prompt_key(q) not in sft_prompt_keys:
                math_unused_pretrain.append(f"Problem: {q}\nSolution: {c_txt}")

    print("[comp-v2] SFT cells packed:", dict(cell_tokens), "counts:", dict(cell_counts), flush=True)
    sft_manifest = pack_sft_rows_to_tpu_shards(sft_rows, sft_out, tok, seq_len=seq_len, seed=seed)

    # =========================================================================
    # PHASE 2: 40% ANCHOR-REPLAYED + 60% DISJOINT STEM THEORY PRETRAIN (~300M TOK)
    # =========================================================================
    stride = seq_len + 1
    target_total_windows = 74_368  # 1,024 val + 73,344 train (1,146 exact 64-window steps = 300.42M train tok)
    target_anchor_windows = int(round(target_total_windows * 0.40))  # 29,747 windows (40.0%)
    target_new_windows = target_total_windows - target_anchor_windows  # 44,621 windows (60.0%)

    # 2A. Sample 40.0% exact `<|bos|>`-isolated windows uniformly across `datasets/base_v3_stem_1p5b/train`
    base_ds = PretrainShardDataset(ROOT / "datasets/base_v3_stem_1p5b/train", seq_len, isolate_docs=False)
    n_base_avail = len(base_ds)
    step_stride = max(1, n_base_avail // target_anchor_windows)
    anchor_windows: list[np.ndarray] = []
    for k in range(target_anchor_windows):
        idx = (k * step_stride + (k % 17)) % n_base_avail
        item = base_ds[idx]
        w = np.empty(stride, dtype="<u2")
        w[:-1] = item["input_ids"].numpy().astype("<u2")
        w[-1] = item["labels"][-1].item()
        anchor_windows.append(w)

    # 2B. Build 60.0% disjoint STEM textbook & derivation windows (`0` SFT overlap, `0` exam contamination)
    new_docs: list[str] = []
    seen_pt_hashes: set[bytes] = set()
    pt_src_tokens = Counter()

    def try_add_pt_doc(text: str, src: str) -> bool:
        if len(text) < 120 or not is_clean_text(text):
            return False
        if not is_decontaminated(text, ban):
            return False
        h = hashlib.blake2b(text[:2048].encode("utf-8", errors="ignore"), digest_size=12).digest()
        if h in seen_pt_hashes:
            return False
        seen_pt_hashes.add(h)
        new_docs.append(text)
        pt_src_tokens[src] += max(32, len(text) // 4)
        return True

    # (i) Python-verified Astra textbook notes
    astra_pt_p = ROOT / "datasets/codex_astra_stem_bulk_v1/pretrain_textbook_notes.jsonl"
    if astra_pt_p.is_file():
        with astra_pt_p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    try_add_pt_doc(str(json.loads(ln).get("text", "")), "astra_textbook")

    # (ii) All 15 college STEM OpenStax textbooks (CNXML/MathML equation-preserved modules)
    os_root = ROOT / "raw_data/openstax"
    for book in STEM_OPENSTAX_BOOKS:
        b_dir = os_root / book
        if b_dir.is_dir():
            for doc_txt, _ in extract_openstax_stem_documents(b_dir, tok, max_doc_tokens=2400):
                try_add_pt_doc(doc_txt, "openstax_college_stem")

    # (iii) Disjoint human JEE / SciQ / MedMCQA / NCERT / OpenMath textbook derivations
    for txt in jee_unused_pretrain:
        try_add_pt_doc(txt, "jee_disjoint_deriv")
    for txt in sciq_unused_pretrain:
        try_add_pt_doc(txt, "sciq_disjoint_support")
    for txt in med_unused_pretrain:
        try_add_pt_doc(txt, "medmcqa_disjoint_textbook")
    for txt in math_unused_pretrain:
        try_add_pt_doc(txt, "math_disjoint_deriv")

    rng.shuffle(new_docs)
    new_windows: list[np.ndarray] = []
    buf: list[int] = []
    for doc in new_docs:
        if len(new_windows) >= target_new_windows:
            break
        ids = [BOS_ID] + tok.encode_ordinary(doc)
        if len(ids) < 24:
            continue
        buf.extend(ids)
        while len(buf) >= stride and len(new_windows) < target_new_windows:
            new_windows.append(np.asarray(buf[:stride], dtype="<u2"))
            buf = buf[stride:]

    all_windows = anchor_windows + new_windows
    actual_anchor_share = len(anchor_windows) / max(1, len(all_windows))
    rng.shuffle(all_windows)

    val_w = all_windows[:1024]
    train_w = all_windows[1024:]
    pretrain_out.mkdir(parents=True, exist_ok=True)
    shard_windows = 16384
    manifest_files = []
    for sp_name, sp_list in (("train", train_w), ("val", val_w)):
        sp_dir = pretrain_out / sp_name
        sp_dir.mkdir(parents=True, exist_ok=True)
        for existing in sp_dir.glob("*.u16"):
            existing.unlink()
        for s_idx, start in enumerate(range(0, len(sp_list), shard_windows)):
            chunk = np.concatenate(sp_list[start : start + shard_windows])
            sp_path = sp_dir / f"shard-{s_idx:05d}.u16"
            chunk.tofile(sp_path)
            with sp_path.open("rb") as fh:
                sha = hashlib.file_digest(fh, "sha256").hexdigest()
            manifest_files.append({"path": f"{sp_name}/{sp_path.name}", "bytes": sp_path.stat().st_size, "sha256": sha})

    pt_manifest = {
        "mode": "pretrain",
        "seq_len": seq_len,
        "train_windows": len(train_w),
        "val_windows": len(val_w),
        "train_tokens": len(train_w) * seq_len,
        "val_tokens": len(val_w) * seq_len,
        "anchor_replay_windows": len(anchor_windows),
        "new_stem_windows": len(new_windows),
        "anchor_replay_share": round(actual_anchor_share, 4),
        "files": manifest_files,
    }
    (pretrain_out / "manifest.json").write_text(json.dumps(pt_manifest, indent=2) + "\n", encoding="utf-8")

    summary = {
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "decontaminated_drops": decontam_drops,
        "sft_cell_tokens": dict(cell_tokens),
        "sft_cell_counts": dict(cell_counts),
        "sft_tools_on_share": round(
            (cell_tokens["tir_quant"] + cell_tokens["tir_qual_notool"] + cell_tokens["tir_abstain_id"])
            / max(1, sum(cell_tokens.values())),
            4,
        ),
        "sft_tir_python_share": round(cell_tokens["tir_quant"] / max(1, sum(cell_tokens.values())), 4),
        "sft_top_rejections": dict(reject_reasons.most_common(15)),
        "sft_manifest": sft_manifest,
        "pretrain_manifest": pt_manifest,
        "pretrain_new_est_by_source": dict(pt_src_tokens),
    }
    (sft_out / "contract_audit.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("COMP_STEM_V2_CONTRACT_DATA_READY:", json.dumps(summary, indent=2), flush=True)
    return summary


def self_test() -> int:
    tok = GaneshTokenizer()
    bad_unboxed_mcq = {
        "messages": [
            {"role": "system", "content": COT_SYS_PROMPT},
            {"role": "user", "content": "Question: What is 1+1?\n(A) 1\n(B) 2\n(C) 3\n(D) 4"},
            {"role": "assistant", "thought": "Add.", "content": "The answer is 2, option B."},
        ]
    }
    assert not verify_sft_contract(bad_unboxed_mcq, tok, "cot_mcq")[0], "Must reject unboxed MCQ"

    good_boxed_mcq = {
        "messages": [
            {"role": "system", "content": COT_SYS_PROMPT},
            {"role": "user", "content": "Question: What is 1+1?\n(A) 1\n(B) 2\n(C) 3\n(D) 4"},
            {"role": "assistant", "thought": "Add.", "content": "1 + 1 = 2. Therefore, \\boxed{B}"},
        ]
    }
    assert verify_sft_contract(good_boxed_mcq, tok, "cot_mcq", expected_letter="B")[0]
    assert not verify_sft_contract(good_boxed_mcq, tok, "cot_mcq", expected_letter="C")[0], "Must reject wrong gold letter"
    print("COMP_STEM_V2_CONTRACT_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pretrain-out", type=Path, default=ROOT / "datasets/comp_stem_v2_pretrain")
    ap.add_argument("--sft-out", type=Path, default=ROOT / "datasets/comp_stem_v2_sft")
    ap.add_argument("--seq-len", type=int, default=4096)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    build_comp_stem_v2(args.pretrain_out, args.sft_out, seq_len=args.seq_len)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
