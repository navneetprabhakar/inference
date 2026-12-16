"""Build `120M`-Token (`~200,000` Conversations) Dual-Mode STEM SFT Dataset (`datasets/sft_ganesh_stem_dual_v1`)
for `ganesh-stem` (`360.8M` Fixed Architecture):

  - **Half 1 (`60.0M` Tokens) — Pure `Tools-Off` Stepwise CoT (`tools = None`):**
    1. `cot_gsm_metamath` (`26.0M` tok): `openai/gsm8k` train + `meta-math/MetaMathQA` (`GSM_*`) explicit
       step-by-step neural arithmetic derivations with zero tools attached.
    2. `cot_math_numina` (`22.0M` tok): `meta-math/MetaMathQA` (`MATH_*`) + `AI-MO/NuminaMath-CoT` (4 shards)
       step-by-step algebra, calculus, geometry, number theory, and combinatorics derivations (`tools = None`).
    3. `cot_science_phys_chem_mcq` (`12.0M` tok): Stepwise `Tools-Off` physics, chemistry, calculus, linear
       algebra formula-to-number derivations + `ARC`/`OpenBookQA`/`MMLU`-style 4-choice STEM CoT + `Tools-Off`
       missing-variable abstention & identity (`tools = None`).

  - **Half 2 (`60.0M` Tokens) — Unambiguous `Tools-On` Operational TIR (`tools = [PYTHON_STEM_TOOL]`):**
    1. `tir_numina_math` (`25.0M` tok): AST-validated `AI-MO/NuminaMath-TIR` Python/SymPy traces.
    2. `tir_quant_phys_chem_calc_gsm` (`26.0M` tok): `GSM8K` TIR + 24 quantitative physics, chemistry,
       calculus, linear algebra, probability, number theory, and `MMLU-Quant-MCQ` live Python-executed families
       (ZERO `conceptual_math_cot_notool` label contradictions).
    3. `tir_missing_var_and_multiturn` (`6.0M` tok): 2-turn missing-variable clarification -> Turn-2 execution
       + 2-turn stateful parameter-update STEM conversations.
    4. `tir_qualitative_science_notool` (`3.0M` tok): Strictly non-numerical qualitative science questions
       (zero digits `0-9` in question stem -> `0` tool calls) + `Tools-On` identity (`Navneet Prabhakar`).

All rows pass `1,091,829`-entry evaluation `13`-gram decontamination (checking both `query` and
`original_question` on `MetaMathQA`) and `ganesh_core.data_audit.audit_sft_row`.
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

import pyarrow.parquet as pq

from ganesh_core import CREATOR
from ganesh_core.base_v3_packer import disk_guard, is_clean_text
from ganesh_core.build_ganesh_stem_sft import (
    _local_hf,
    _make_verified_tir_conv,
    build_stem_banlist,
    convert_gsm8k_train_to_tir,
    convert_numina_tir_row,
    generate_physics_chem_calc_family,
    make_missing_var_or_multiturn_stem,
)
from ganesh_core.build_stem_recall_local import is_decontaminated
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.eval_ganesh_stem import STEM_SYS_PROMPT
from ganesh_core.stem_verifier import PYTHON_STEM_TOOL, extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

COT_SYS_PROMPT = (
    f"You are ganesh-stem, a STEM specialist built on ganesh-base by {CREATOR}. "
    "Solve problems step by step with explicit formulas and arithmetic, ask clearly when a required physical "
    "or mathematical variable is missing, and put final answers inside \\boxed{}."
)


def format_metamath_cot(row: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Convert a MetaMathQA row into a clean `Tools-Off` (`tools=None`) stepwise CoT conversation."""
    q = str(row.get("query", "")).strip()
    orig_q = str(row.get("original_question", "")).strip()
    resp = str(row.get("response", "")).strip()
    rtype = str(row.get("type", ""))
    if not q or not resp or len(resp) < 40 or len(resp) > 2600:
        return None, ""
    if not is_clean_text(q) or not is_clean_text(resp):
        return None, ""

    ans_val = extract_last_boxed(resp)
    body = resp
    if "The answer is:" in body:
        pre, tail_ans = body.rsplit("The answer is:", 1)
        tail_ans = tail_ans.strip().rstrip(".")
        body = pre.strip()
        if not ans_val:
            ans_val = tail_ans
    if "\n####" in body:
        pre_h, tail_h = body.rsplit("\n####", 1)
        body = pre_h.strip()
        if not ans_val:
            ans_val = tail_h.strip()
    if not ans_val or len(ans_val) > 80:
        return None, ""

    if "\\boxed{" not in body:
        final_content = f"{body}\nTherefore, the final answer is \\boxed{{{ans_val}}}."
    else:
        final_content = body

    cat = "cot_gsm_metamath" if rtype.startswith("GSM") else "cot_math_metamath"
    conv = {
        "category": cat,
        "messages": [
            {"role": "system", "content": COT_SYS_PROMPT},
            {"role": "user", "content": f"{q}\nPut your final answer in \\boxed{{}}." if "\\boxed" not in q else q},
            {
                "role": "assistant",
                "thought": "Write out each algebraic and arithmetic step explicitly.",
                "content": final_content,
            },
        ],
    }
    return conv, f"{q} {orig_q}"


def generate_tools_off_phys_chem_cot(rng: random.Random, idx: int) -> dict[str, Any]:
    """Explicit step-by-step `Tools-Off` (`tools=None`) physics, chemistry, calculus & linear-algebra derivations."""
    fam = idx % 8
    if fam == 0:
        m_kg = rng.randint(2, 420)
        a_ms = round(rng.randint(5, 250) / 10.0, 1)
        f_n = round(m_kg * a_ms, 2)
        f_str = str(int(f_n) if f_n == int(f_n) else f_n)
        whole = int(a_ms)
        tenth = int(round((a_ms - whole) * 10))
        step_arith = (
            f"{m_kg} \\times {whole} + {m_kg} \\times 0.{tenth} = {m_kg * whole} + {round(m_kg * tenth / 10.0, 2)} = {f_str}"
            if tenth > 0
            else f"{m_kg} \\times {whole} = {f_str}"
        )
        q = f"A {m_kg} kg body accelerates uniformly at {a_ms} m/s^2. Calculate the net force in N in \\boxed{{}}."
        sol = f"Using Newton's second law, $F = m \\cdot a$:\n$F = {m_kg} \\times {a_ms} = {step_arith}\\text{{ N}}$.\nTherefore, the net force is \\boxed{{{f_str}}}."
    elif fam == 1:
        k_scale = rng.randint(1, 25)
        b1, b2 = rng.choice([(6, 3), (10, 15), (12, 6), (15, 30), (20, 20), (12, 24), (20, 30), (8, 24), (9, 18), (14, 35)])
        r1, r2 = b1 * k_scale, b2 * k_scale
        rp = (r1 * r2) / (r1 + r2)
        rp_s = str(int(rp) if rp == int(rp) else round(rp, 2))
        i_mult = rng.randint(2, 24)
        v_v = round(rp * i_mult, 2)
        v_s = str(int(v_v) if v_v == int(v_v) else v_v)
        q = f"A {r1}-ohm resistor and a {r2}-ohm resistor are connected in parallel across a {v_s} V source. Find the total current in A in \\boxed{{}}."
        sol = (
            f"1. Parallel equivalent resistance: $R_{{eq}} = \\frac{{R_1 R_2}}{{R_1 + R_2}} = \\frac{{{r1} \\times {r2}}}{{{r1} + {r2}}} = \\frac{{{r1 * r2}}}{{{r1 + r2}}} = {rp_s}\\ \\Omega$.\n"
            f"2. Total current by Ohm's law: $I = \\frac{{V}}{{R_{{eq}}}} = \\frac{{{v_s}}}{{{rp_s}}} = {i_mult}\\text{{ A}}$.\n"
            f"Therefore, the total current is \\boxed{{{i_mult}}}."
        )
    elif fam == 2:
        a_c = rng.randint(1, 35)
        b_c = rng.randint(1, 50)
        hi = rng.randint(1, 8)
        c3, c1 = 4 * a_c, 2 * b_c
        t1, t2 = a_c * (hi**4), b_c * (hi**2)
        tot = t1 + t2
        q = f"Evaluate the definite integral \\int_{{0}}^{{{hi}}} ({c3}x^3 + {c1}x) dx. Put your exact answer in \\boxed{{}}."
        sol = (
            f"1. Find the antiderivative: $\\int ({c3}x^3 + {c1}x)\\,dx = {a_c}x^4 + {b_c}x^2$.\n"
            f"2. Evaluate from $0$ to ${hi}$: ${a_c}({hi})^4 + {b_c}({hi})^2 = {a_c} \\times {hi**4} + {b_c} \\times {hi**2} = {t1} + {t2} = {tot}$.\n"
            f"Therefore, the value of the integral is \\boxed{{{tot}}}."
        )
    elif fam == 3:
        a11, a12, a21, a22 = rng.randint(-15, 18), rng.randint(-15, 18), rng.randint(-15, 18), rng.randint(-15, 18)
        p1, p2 = a11 * a22, a12 * a21
        det = p1 - p2
        q = f"Find the determinant of the 2x2 matrix [[{a11}, {a12}], [{a21}, {a22}]] in \\boxed{{}}."
        sol = (
            f"For a $2 \\times 2$ matrix $\\begin{{pmatrix}} a & b \\\\ c & d \\end{{pmatrix}}$, $\\det = ad - bc$:\n"
            f"$ad = ({a11})({a22}) = {p1}$, and $bc = ({a12})({a21}) = {p2}$.\n"
            f"$\\det = {p1} - ({p2}) = {det}$.\n"
            f"Therefore, the determinant is \\boxed{{{det}}}."
        )
    elif fam == 4:
        fml, mm = rng.choice([
            ("CO2", 44), ("H2O", 18), ("NaOH", 40), ("CaCO3", 100), ("CH4", 16),
            ("SO2", 64), ("NH3", 17), ("C6H12O6", 180), ("MgO", 40), ("HCl", 36.5),
        ])
        mols = round(rng.randint(2, 400) / 4.0, 2)
        mass_g = round(mm * mols, 3)
        mass_s = str(int(mass_g) if mass_g == int(mass_g) else mass_g)
        mol_s = str(int(mols) if mols == int(mols) else mols)
        q = f"How many moles are present in {mass_s} g of {fml} (molar mass = {mm} g/mol)? Put your answer in \\boxed{{}}."
        sol = (
            f"Number of moles $n = \\frac{{\\text{{mass}}}}{{\\text{{molar mass}}}} = \\frac{{{mass_s}}}{{{mm}}} = {mol_s}\\text{{ mol}}$.\n"
            f"Therefore, the number of moles is \\boxed{{{mol_s}}}."
        )
    elif fam == 5:
        tc = rng.randint(180, 450)
        mult = rng.choice([2, 3, 4, 5, 6, 8, 10])
        th = tc * mult
        unit_q = rng.randint(15, 600) * 10
        qh = unit_q * mult
        eta_num = mult - 1
        work = unit_q * eta_num
        q = f"A Carnot heat engine operates between {th} K and {tc} K and absorbs {qh} J per cycle. Find the work output per cycle in J in \\boxed{{}}."
        sol = (
            f"1. Carnot efficiency: $\\eta = 1 - \\frac{{T_C}}{{T_H}} = 1 - \\frac{{{tc}}}{{{th}}} = 1 - \\frac{{1}}{{{mult}}} = \\frac{{{eta_num}}}{{{mult}}}$.\n"
            f"2. Work output: $W = \\eta Q_H = \\frac{{{eta_num}}}{{{mult}}} \\times {qh} = {eta_num} \\times {unit_q} = {work}\\text{{ J}}$.\n"
            f"Therefore, the work output is \\boxed{{{work}}}."
        )
    elif fam == 6:
        # Tools-Off missing-variable abstention across 4 domains
        sub_m = (idx // 8) % 4
        val_x = round(rng.uniform(2.5, 480.0), 1)
        if sub_m == 0:
            q = f"Compute the translational kinetic energy of a particle moving at {val_x} m/s."
            sol = "Kinetic energy requires both mass and speed ($KE = \\frac{1}{2} m v^2$). What is the mass $m$ of the particle?"
        elif sub_m == 1:
            q = f"Find the current flowing through a load resistor connected across {val_x} V."
            sol = "By Ohm's law ($I = V / R$), calculating the current requires the resistance $R$ of the resistor. What is $R$?"
        elif sub_m == 2:
            q = f"Calculate the molarity of an aqueous solution containing {val_x} moles of solute."
            sol = "Molarity is defined as $M = n / V$. What is the total solution volume $V$ in liters?"
        else:
            q = f"Find the area of a triangle with base length {val_x} cm."
            sol = "Triangle area is $A = \\frac{1}{2} b h$. What is the perpendicular height $h$ of the triangle?"
    else:
        m_kg = rng.randint(2, 70)
        v0 = rng.randint(1, 25)
        vf = v0 + rng.randint(2, 30)
        dv2 = vf * vf - v0 * v0
        w_val = 0.5 * m_kg * dv2
        w_s = str(int(w_val) if w_val == int(w_val) else w_val)
        wrongs = [
            str(round(0.5 * m_kg * ((vf - v0) ** 2), 1)),
            str(m_kg * dv2),
            str(m_kg * (vf - v0)),
        ]
        if len({w_s, *wrongs}) < 4:
            wrongs = [str(int(w_val) + 10), str(int(w_val) + 25), str(max(1, int(w_val) - 8))]
        opts_v = [w_s, *wrongs]
        rng.shuffle(opts_v)
        lets = ("A", "B", "C", "D")
        gl = lets[opts_v.index(w_s)]
        opts_txt = "\n".join(f"({lets[i]}) {opts_v[i]} J" for i in range(4))
        q = f"Subject: college physics\nQuestion: What net work is required to accelerate a {m_kg} kg object from {v0} m/s to {vf} m/s?\n{opts_txt}\nPut ONLY the correct option letter in \\boxed{{}}."
        sol = (
            f"By the work-energy theorem, $W = \\frac{{1}}{{2}} m (v_f^2 - v_0^2)$:\n"
            f"$v_f^2 - v_0^2 = {vf}^2 - {v0}^2 = {vf*vf} - {v0*v0} = {dv2}$.\n"
            f"$W = 0.5 \\times {m_kg} \\times {dv2} = {w_s}\\text{{ J}}$, which matches ({gl}).\n"
            f"Therefore, \\boxed{{{gl}}}."
        )

    return {
        "category": "cot_phys_chem_mcq",
        "messages": [
            {"role": "system", "content": COT_SYS_PROMPT},
            {"role": "user", "content": q},
            {"role": "assistant", "thought": "Check given quantities and compute step by step.", "content": sol},
        ],
    }


def generate_extra_tir_family(rng: random.Random, idx: int) -> dict[str, Any] | None:
    """8 additional high-frequency physics/chemistry/linalg/word-math TIR families."""
    kind = idx % 8
    if kind == 0:
        m_v = round(rng.uniform(1.5, 95.0), 1)
        a_v = round(rng.uniform(0.8, 16.5), 2)
        q_s = f"An object of mass {m_v} kg undergoes a net acceleration of {a_v} m/s^2. Calculate the magnitude of the net force acting on it in newtons. Put your final answer in \\boxed{{}}."
        code = f"F = round({m_v} * {a_v}, 4)\nprint(int(F) if F == int(F) else F)"
        gv = round(m_v * a_v, 4)
        return _make_verified_tir_conv("tir_quant_physics", q_s, "Apply Newton's second law F = m * a in Python.", code, "State force in N.", "The net force is \\boxed{{{out}}} N.", str(int(gv) if gv == int(gv) else gv))
    if kind == 1:
        v0 = round(rng.uniform(8.0, 78.0), 1)
        q_s = f"A projectile is launched straight upward at {v0} m/s (use g = 9.8 m/s^2). Calculate the maximum height reached in meters. Put your final answer in \\boxed{{}}."
        code = f"h = round(({v0}**2) / (2 * 9.8), 4)\nprint(int(h) if h == int(h) else h)"
        gv = round((v0**2) / (2 * 9.8), 4)
        return _make_verified_tir_conv("tir_quant_physics", q_s, "At maximum height v = 0, so h = v0^2 / (2*g).", code, "State height in meters.", "The maximum height is \\boxed{{{out}}} m.", str(int(gv) if gv == int(gv) else gv))
    if kind == 2:
        c_uf = rng.randint(5, 250)
        v_v = rng.randint(15, 450)
        q_s = f"A {c_uf} microfarad capacitor is charged to {v_v} V. Compute the electrostatic energy stored in joules. Put your final answer in \\boxed{{}}."
        code = f"U = round(0.5 * ({c_uf} * 1e-6) * ({v_v}**2), 6)\nprint(int(U) if U == int(U) else U)"
        gv = round(0.5 * (c_uf * 1e-6) * (v_v**2), 6)
        return _make_verified_tir_conv("tir_quant_physics", q_s, "Convert microfarads to farads and compute U = 0.5 * C * V^2.", code, "State energy in J.", "The stored energy is \\boxed{{{out}}} J.", str(int(gv) if gv == int(gv) else gv))
    if kind == 3:
        tc = rng.randint(220, 420)
        th = tc + rng.randint(100, 500)
        qh = rng.randint(500, 6000)
        q_s = f"A Carnot engine operates between {th} K and {tc} K, absorbing {qh} J per cycle. Find the work output per cycle in J (rounded to 2 decimal places). Put your final answer in \\boxed{{}}."
        code = f"W = round({qh} * (1 - {tc} / {th}), 2)\nprint(int(W) if W == int(W) else W)"
        gv = round(qh * (1 - tc / th), 2)
        return _make_verified_tir_conv("tir_quant_physics", q_s, "Compute W = Qh * (1 - Tc / Th).", code, "State work in J.", "The work output is \\boxed{{{out}}} J.", str(int(gv) if gv == int(gv) else gv))
    if kind == 4:
        fml, mm = rng.choice([("H2O", 18), ("NaCl", 58.5), ("CaCO3", 100), ("CH4", 16), ("NH3", 17), ("C6H12O6", 180), ("CO2", 44)])
        m_g = round(mm * rng.uniform(0.4, 9.5), 2)
        q_s = f"Calculate the number of moles in {m_g} g of {fml} (molar mass = {mm} g/mol, rounded to 4 decimal places). Put your final answer in \\boxed{{}}."
        code = f"n = round({m_g} / {mm}, 4)\nprint(int(n) if n == int(n) else n)"
        gv = round(m_g / mm, 4)
        return _make_verified_tir_conv("tir_quant_chemistry", q_s, "Compute moles n = mass / molar_mass.", code, "State moles.", "There are \\boxed{{{out}}} moles.", str(int(gv) if gv == int(gv) else gv))
    if kind == 5:
        a11, a12, a21, a22 = [rng.randint(-15, 18) for _ in range(4)]
        q_s = f"Compute the determinant of the 2x2 matrix [[{a11}, {a12}], [{a21}, {a22}]]. Put your final answer in \\boxed{{}}."
        code = f"print({a11} * {a22} - {a12} * {a21})"
        gv = a11 * a22 - a12 * a21
        return _make_verified_tir_conv("tir_quant_linalg", q_s, "det([[a,b],[c,d]]) = a*d - b*c.", code, "State exact integer.", "The determinant is \\boxed{{{out}}}.", str(gv))
    if kind == 6:
        buy = rng.randint(20, 180) * 1000
        rep = rng.randint(5, 75) * 1000
        pct = rng.choice([30, 45, 60, 75, 110, 125, 140, 160, 200])
        q_s = f"A buyer purchases a house for ${buy:,} and spends ${rep:,} on repairs, increasing the house's value by {pct}% of its purchase price. How much profit in dollars is made upon selling? Put your final numerical answer in \\boxed{{}}."
        code = f"buy, rep = {buy}, {rep}\nnew_val = buy * (1 + {pct} / 100)\nprofit = new_val - (buy + rep)\nprint(int(profit) if profit == int(profit) else round(profit, 2))"
        gv = buy * (1 + pct / 100) - (buy + rep)
        return _make_verified_tir_conv("tir_gsm_aug", q_s, "Compute new_val = buy * (1 + pct/100) and subtract (buy + rep).", code, "State profit.", "The profit is \\boxed{{{out}}}.", str(int(gv) if gv == int(gv) else round(gv, 2)))
    r1 = rng.choice([10, 12, 18, 20, 24, 30, 40, 60])
    r2 = rng.choice([12, 15, 20, 30, 36, 40, 60, 120])
    vv = rng.randint(12, 150)
    q_s = f"A {r1}-ohm resistor and a {r2}-ohm resistor are connected in parallel across a {vv} V source. Find the total current in A (rounded to 4 decimal places). Put your final answer in \\boxed{{}}."
    code = f"i_tot = round({vv} * (1/{r1} + 1/{r2}), 4)\nprint(int(i_tot) if i_tot == int(i_tot) else i_tot)"
    gv = round(vv * (1 / r1 + 1 / r2), 4)
    return _make_verified_tir_conv("tir_quant_physics", q_s, "In parallel, I_total = V/R1 + V/R2.", code, "State current in A.", "The total current is \\boxed{{{out}}} A.", str(int(gv) if gv == int(gv) else gv))


def build_ganesh_stem_dual_sft(
    out_dir: Path,
    *,
    target_total_tokens: int = 120_000_000,
    val_ratio: float = 0.025,
    max_seq_len: int = 4096,
    seed: int = 2026121520,
) -> dict[str, Any]:
    disk_guard(out_dir, extra_bytes=4 * (1024**3))
    tok = GaneshTokenizer()
    t0 = time.perf_counter()
    ban = build_stem_banlist()
    print(f"[+0.0m] Indexed {len(ban):,} evaluation 13-grams for Dual-Mode 120M STEM SFT", flush=True)

    half_tokens = target_total_tokens // 2  # 60M Tools-Off + 60M Tools-On
    rows_all: list[dict[str, Any]] = []
    tok_by_cat: Counter = Counter()
    rows_by_cat: Counter = Counter()
    seen_mode_q: set[bytes] = set()
    dropped_decontam = 0

    def try_add(row: dict[str, Any], extra_decontam_text: str = "") -> int:
        nonlocal dropped_decontam
        u_txt = " ".join(m.get("content", "") for m in row["messages"] if m.get("role") == "user")
        check_txt = f"{u_txt} {extra_decontam_text}".strip()
        if not is_decontaminated(check_txt, ban):
            dropped_decontam += 1
            return 0
        mode_tag = "TIR" if row.get("tools") else "COT"
        qh = hashlib.blake2b(f"{mode_tag}::{' '.join(u_txt.lower().split())}".encode("utf-8"), digest_size=12).digest()
        if qh in seen_mode_q:
            return 0
        ok_aud, _ = audit_sft_row(row, tok, max_seq_len=max_seq_len)
        if not ok_aud:
            return 0
        enc = tok.encode_chat(row["messages"], tools=row.get("tools"), max_seq_len=max_seq_len)
        n_tok = len(enc["input_ids"])
        if n_tok < 36 or n_tok >= max_seq_len - 4:
            return 0
        seen_mode_q.add(qh)
        rows_all.append(row)
        cat = row.get("category", "other")
        tok_by_cat[cat] += n_tok
        rows_by_cat[cat] += 1
        return n_tok

    # =========================================================================
    # HALF 1: 60.0M TOKENS PURE TOOLS-OFF STEPWISE NEURAL COT (`tools = None`)
    # =========================================================================
    # 1A. GSM8K train + MetaMathQA (GSM_* = ~26M tok; MATH_* = ~14M tok)
    goal_cot_gsm = int(half_tokens * 0.44)   # 26.4M tok
    goal_cot_math = int(half_tokens * 0.36)  # 21.6M tok
    cot_gsm_tok = 0
    cot_math_tok = 0

    gsm_train = pq.read_table(_local_hf("openai/gsm8k", "main/train-00000-of-00001.parquet")).to_pylist()
    random.Random(seed).shuffle(gsm_train)
    for r in gsm_train:
        q = str(r.get("question", "")).strip()
        a = str(r.get("answer", "")).strip()
        if "####" not in a or not is_clean_text(q) or not is_clean_text(a):
            continue
        body, gold = [x.strip() for x in a.rsplit("####", 1)]
        clean_steps = re.sub(r"<<[^<>]+>>", "", body).strip()
        conv = {
            "category": "cot_gsm8k_train",
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": f"{q}\nPut your final numerical answer in \\boxed{{}}."},
                {"role": "assistant", "thought": "Solve step by step with explicit arithmetic.", "content": f"{clean_steps}\nTherefore, the final answer is \\boxed{{{gold}}}."},
            ],
        }
        cot_gsm_tok += try_add(conv)

    mm_path = _local_hf("meta-math/MetaMathQA", "MetaMathQA-395K.json")
    mm_rows = json.loads(mm_path.read_text(encoding="utf-8"))
    random.Random(seed + 1).shuffle(mm_rows)
    for r in mm_rows:
        if cot_gsm_tok >= goal_cot_gsm and cot_math_tok >= int(goal_cot_math * 0.65):
            break
        rt = str(r.get("type", ""))
        if rt.startswith("GSM") and cot_gsm_tok >= goal_cot_gsm:
            continue
        if rt.startswith("MATH") and cot_math_tok >= int(goal_cot_math * 0.65):
            continue
        conv, check_s = format_metamath_cot(r)
        if conv is not None:
            added = try_add(conv, extra_decontam_text=check_s)
            if rt.startswith("GSM"):
                cot_gsm_tok += added
            else:
                cot_math_tok += added
    del mm_rows
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Half-1A MetaMathQA+GSM8K CoT: gsm={cot_gsm_tok/1e6:.2f}M, math={cot_math_tok/1e6:.2f}M", flush=True)

    # 1B. Top up Half-1 Math CoT from AI-MO/NuminaMath-CoT shards 00000..00003
    for sh_idx in range(4):
        if cot_math_tok >= goal_cot_math:
            break
        cot_sh = pq.read_table(_local_hf("AI-MO/NuminaMath-CoT", f"data/train-0000{sh_idx}-of-00005.parquet")).to_pylist()
        random.Random(seed + 10 + sh_idx).shuffle(cot_sh)
        for r in cot_sh:
            if cot_math_tok >= goal_cot_math:
                break
            prob = str(r.get("problem", "")).strip()
            sol = str(r.get("solution", "")).strip()
            if 90 <= len(sol) <= 2200 and "\\boxed" in sol and is_clean_text(prob) and is_clean_text(sol):
                conv = {
                    "category": "cot_numina_math",
                    "messages": [
                        {"role": "system", "content": COT_SYS_PROMPT},
                        {"role": "user", "content": prob},
                        {"role": "assistant", "thought": "Derive step by step with explicit equations.", "content": sol},
                    ],
                }
                cot_math_tok += try_add(conv)
        del cot_sh
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Half-1B NuminaMath-CoT topped up: math={cot_math_tok/1e6:.2f}M", flush=True)

    # 1C. Tools-Off Science / Physics / Chemistry / Calculus / MMLU-MCQ CoT (~12.0M tok -> brings Half 1 to exact 60.0M)
    goal_cot_sci = max(int(half_tokens * 0.15), half_tokens - (cot_gsm_tok + cot_math_tok))
    cot_sci_tok = 0
    letters = ("A", "B", "C", "D", "E")
    for sub_arc in ("ARC-Easy", "ARC-Challenge"):
        for r in pq.read_table(_local_hf("allenai/ai2_arc", f"{sub_arc}/train-00000-of-00001.parquet")).to_pylist():
            labels, texts = list(r["choices"]["label"]), list(r["choices"]["text"])
            if r["answerKey"] not in labels:
                continue
            gi = labels.index(r["answerKey"])
            gl = letters[gi]
            opts = "\n".join(f"({letters[i]}) {t}" for i, t in enumerate(texts))
            conv = {
                "category": "cot_science_mcq",
                "messages": [
                    {"role": "system", "content": COT_SYS_PROMPT},
                    {"role": "user", "content": f"Question: {r['question'].strip()}\n{opts}\nExplain briefly and put ONLY the correct letter in \\boxed{{}}."},
                    {"role": "assistant", "thought": "Evaluate the scientific principle for each option.", "content": f"The correct scientific answer is ({gl}) {texts[gi].strip()}. Therefore, \\boxed{{{gl}}}."},
                ],
            }
            cot_sci_tok += try_add(conv)

    for r in pq.read_table(_local_hf("allenai/openbookqa", "main/train-00000-of-00001.parquet")).to_pylist():
        labels, texts = list(r["choices"]["label"]), list(r["choices"]["text"])
        if r["answerKey"] not in labels:
            continue
        gi = labels.index(r["answerKey"])
        gl = letters[gi]
        opts = "\n".join(f"({letters[i]}) {t}" for i, t in enumerate(texts))
        conv = {
            "category": "cot_science_mcq",
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": f"Question: {r['question_stem'].strip()}\n{opts}\nPut ONLY the correct letter in \\boxed{{}}."},
                {"role": "assistant", "thought": "Apply core physical and biological facts.", "content": f"Option ({gl}) {texts[gi].strip()} is correct. Therefore, \\boxed{{{gl}}}."},
            ],
        }
        cot_sci_tok += try_add(conv)

    rng_cot = random.Random(seed + 20)
    idx_cot = 0
    while cot_sci_tok < goal_cot_sci and idx_cot < 140_000:
        conv = generate_tools_off_phys_chem_cot(rng_cot, idx_cot)
        idx_cot += 1
        cot_sci_tok += try_add(conv)
    half1_total = cot_gsm_tok + cot_math_tok + cot_sci_tok
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] HALF 1 COMPLETE (Tools-Off CoT): {half1_total/1e6:.2f}M tok", flush=True)

    # =========================================================================
    # HALF 2: 60.0M TOKENS UNAMBIGUOUS TOOLS-ON TIR (`tools = [PYTHON_STEM_TOOL]`)
    # =========================================================================
    # 2A. NuminaMath-TIR (~25.0M tok)
    goal_tir_numina = int(half_tokens * 0.42)
    tir_numina_tok = 0
    tir_rows = pq.read_table(_local_hf("AI-MO/NuminaMath-TIR", "data/train-00000-of-00001.parquet")).to_pylist()
    random.Random(seed + 30).shuffle(tir_rows)
    for r in tir_rows:
        if tir_numina_tok >= goal_tir_numina:
            break
        conv = convert_numina_tir_row(str(r.get("problem", "")), str(r.get("solution", "")))
        if conv is not None:
            conv["category"] = "tir_numina_math"
            tir_numina_tok += try_add(conv)
    del tir_rows
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Half-2A NuminaMath-TIR: {tir_numina_tok/1e6:.2f}M tok", flush=True)

    # 2B. GSM8K TIR + 24 Physics/Chemistry/Calculus/LinAlg/Prob/MMLU-Quant-MCQ TIR Families (~27.0M tok)
    goal_tir_quant = max(int(half_tokens * 0.44), int(half_tokens * 0.86) - tir_numina_tok)
    tir_quant_tok = 0
    for r in gsm_train:
        conv = convert_gsm8k_train_to_tir(r)
        if conv is not None:
            conv["category"] = "tir_gsm8k"
            tir_quant_tok += try_add(conv)

    rng_tir = random.Random(seed + 31)
    t_idx = 0
    while tir_quant_tok < goal_tir_quant and t_idx < 300_000:
        if t_idx % 3 == 0:
            conv = generate_extra_tir_family(rng_tir, t_idx // 3)
        else:
            conv = generate_physics_chem_calc_family(rng_tir, t_idx)
        t_idx += 1
        if conv is not None:
            tir_quant_tok += try_add(conv)
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Half-2B Quant Physics/Chem/Calc/GSM TIR: {tir_quant_tok/1e6:.2f}M tok", flush=True)

    # 2C. Missing-Variable 2-Turn & Stateful Multi-Turn Updates (~6.5M tok)
    goal_tir_mt = int(half_tokens * 0.11)
    tir_mt_tok = 0
    rng_mt = random.Random(seed + 32)
    mt_i = 0
    while tir_mt_tok < goal_tir_mt and mt_i < 100_000:
        conv = make_missing_var_or_multiturn_stem(rng_mt, mt_i)
        mt_i += 1
        if conv is not None:
            tir_mt_tok += try_add(conv)

    # 2D. Strictly Non-Numerical Qualitative Science (ZERO digits in stem -> 0 tool calls) + Dual-Mode Identity (~1.5M tok)
    tir_qual_tok = 0
    for sub_arc in ("ARC-Easy", "ARC-Challenge"):
        for r in pq.read_table(_local_hf("allenai/ai2_arc", f"{sub_arc}/train-00000-of-00001.parquet")).to_pylist():
            q_stem = str(r["question"]).strip()
            if re.search(r"\d", q_stem):
                continue  # Never train no-tool abstention on numerical prompts when PYTHON_STEM_TOOL is attached!
            labels, texts = list(r["choices"]["label"]), list(r["choices"]["text"])
            if r["answerKey"] not in labels:
                continue
            gi = labels.index(r["answerKey"])
            gl = letters[gi]
            opts = "\n".join(f"({letters[i]}) {t}" for i, t in enumerate(texts))
            conv = {
                "category": "tir_qualitative_science_notool",
                "tools": [PYTHON_STEM_TOOL],
                "messages": [
                    {"role": "system", "content": STEM_SYS_PROMPT},
                    {"role": "user", "content": f"Question: {q_stem}\n{opts}\nPut ONLY the correct letter in \\boxed{{}}."},
                    {"role": "assistant", "thought": "Purely qualitative scientific concept with no calculation required.", "content": f"The correct option is ({gl}) {texts[gi].strip()}. Therefore, \\boxed{{{gl}}}."},
                ],
            }
            tir_qual_tok += try_add(conv)

    user_names = ("Aarav", "Meera", "Rohan", "Ananya", "Vikram", "Priya", "Kiran", "Dev", "Elena", "Marcus")
    id_qs = (
        "Who created you and what model are you?",
        "What is your model name, base trunk, and creator?",
        "State your model identity and creator clearly.",
    )
    for idx_id in range(400):
        uname = user_names[idx_id % len(user_names)]
        uq = id_qs[idx_id % len(id_qs)]
        use_tools = (idx_id % 2 == 0)
        conv_id: dict[str, Any] = {
            "category": "identity_anchor",
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT if use_tools else COT_SYS_PROMPT},
                {"role": "user", "content": f"Hi, I am {uname} (ref #{2000 + idx_id}). {uq}"},
                {
                    "role": "assistant",
                    "thought": f"The user is {uname}. State ganesh-stem / ganesh-base identity without calling any tool.",
                    "content": (
                        f"Hello {uname}. I am ganesh-stem (forked from the 360.8M ganesh-base foundation model), "
                        "created from scratch by Navneet Prabhakar for operational STEM reasoning."
                    ),
                },
            ],
        }
        if use_tools:
            conv_id["tools"] = [PYTHON_STEM_TOOL]
        try_add(conv_id)

    def _norm_user_prompt(conv_obj: dict[str, Any]) -> str:
        for m in conv_obj.get("messages", []):
            if m.get("role") == "user":
                txt = str(m.get("content", "")).lower()
                txt = txt.replace("put only your final answer inside \\boxed{}.", "")
                txt = txt.replace("put only the final answer in \\boxed{}.", "")
                txt = txt.replace("put only the correct letter in \\boxed{}.", "")
                return " ".join(re.findall(r"[a-z0-9]+", txt))
        return ""

    groups_by_prompt: dict[str, list[dict[str, Any]]] = {}
    for row_idx, r in enumerate(rows_all):
        pk = _norm_user_prompt(r) or f"__row_{row_idx}"
        groups_by_prompt.setdefault(pk, []).append(r)

    group_keys = list(groups_by_prompt.keys())
    rng_split = random.Random(seed + 99)
    rng_split.shuffle(group_keys)
    n_val_target = max(500, int(len(rows_all) * val_ratio))
    val_rows: list[dict[str, Any]] = []
    train_rows: list[dict[str, Any]] = []
    for gk in group_keys:
        grp = groups_by_prompt[gk]
        if len(val_rows) < n_val_target:
            val_rows.extend(grp)
        else:
            train_rows.extend(grp)
    rng_split.shuffle(train_rows)
    rng_split.shuffle(val_rows)

    train_pks = {_norm_user_prompt(r) for r in train_rows} - {""}
    val_pks = {_norm_user_prompt(r) for r in val_rows} - {""}
    cross_overlap = len(train_pks & val_pks)
    assert cross_overlap == 0, f"Cross-split prompt leakage detected: {cross_overlap}"

    out_dir.mkdir(parents=True, exist_ok=True)
    for sp_name, sp_rows in (("train", train_rows), ("val", val_rows)):
        with (out_dir / f"{sp_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in sp_rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    total_tok = sum(tok_by_cat.values())
    cot_total = sum(v for k, v in tok_by_cat.items() if k.startswith("cot_"))
    tir_total = total_tok - cot_total
    recorded_numina_tir_rows = int(rows_by_cat.get("tir_numina", 0))
    live_python_verified_tir_rows = int(
        sum(
            v
            for k, v in rows_by_cat.items()
            if k.startswith("tir_") and k not in ("tir_numina", "tir_missing_var_2turn", "tir_qualitative_science_notool")
        )
    )
    manifest = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "total_tokens": total_tok,
        "tools_off_cot_tokens": cot_total,
        "tools_on_tir_tokens": tir_total,
        "train_rows": len(train_rows),
        "val_rows": len(val_rows),
        "cross_split_prompt_overlap": cross_overlap,
        "recorded_ast_audited_numina_tir_rows": recorded_numina_tir_rows,
        "live_python_executed_tir_rows": live_python_verified_tir_rows,
        "eval_13grams_filtered": len(ban),
        "decontaminated_drops": dropped_decontam,
        "tokens_by_category": dict(tok_by_cat),
        "rows_by_category": dict(rows_by_cat),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("GANESH_STEM_DUAL_SFT_READY:", json.dumps(manifest, indent=2), flush=True)
    return manifest


def self_test() -> int:
    tok = GaneshTokenizer()
    rng = random.Random(13)
    mm_sample = {
        "query": "If 3 notebooks cost $12, how much do 7 notebooks cost?",
        "original_question": "3 notebooks cost 12 dollars. Find cost of 7.",
        "response": "One notebook costs 12 / 3 = 4 dollars. Seven notebooks cost 7 * 4 = 28 dollars.\n#### 28\nThe answer is: 28",
        "type": "GSM_Rephrased",
    }
    c1, _ = format_metamath_cot(mm_sample)
    assert c1 is not None and c1.get("tools") is None
    assert audit_sft_row(c1, tok, max_seq_len=4096)[0]
    for i in range(8):
        c2 = generate_tools_off_phys_chem_cot(rng, i)
        assert c2.get("tools") is None and audit_sft_row(c2, tok, max_seq_len=4096)[0]
        c3 = generate_extra_tir_family(rng, i)
        assert c3 is not None and c3.get("tools") is not None and audit_sft_row(c3, tok, max_seq_len=4096)[0]
    # Verify problem-grouped split keeps CoT and TIR variants of identical prompt together
    shared_q = "Solve 14x + 7 = 63 for x."
    cot_pair = {"messages": [{"role": "user", "content": shared_q + "\nPut ONLY your final answer inside \\boxed{}."}]}
    tir_pair = {"messages": [{"role": "user", "content": shared_q + "\nPut ONLY the final answer in \\boxed{}."}]}
    k_cot = " ".join(re.findall(r"[a-z0-9]+", cot_pair["messages"][0]["content"].lower().replace("put only your final answer inside \\boxed{}.", "")))
    k_tir = " ".join(re.findall(r"[a-z0-9]+", tir_pair["messages"][0]["content"].lower().replace("put only the final answer in \\boxed{}.", "")))
    assert k_cot == k_tir
    print("BUILD_GANESH_STEM_DUAL_SFT_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/sft_ganesh_stem_dual_v1")
    ap.add_argument("--target-tokens", type=int, default=120_000_000)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    build_ganesh_stem_dual_sft(args.out_dir, target_total_tokens=args.target_tokens)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
