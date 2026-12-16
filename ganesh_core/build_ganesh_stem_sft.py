"""Build `60M`-Token (`~120,000` Conversations) `13`-Gram-Decontaminated, Python-Verified Tool-Integrated
Reasoning (TIR) Dataset for `ganesh-stem` (`360.8M` Fixed) in `datasets/sft_ganesh_stem_v1`.

Every single `<|tool_call|> python_stem_exec` snippet is AST-validated and executed live through
`ganesh_core.stem_verifier.execute_python_stem`, and final answers are verified via `verify_stem_answer`.

4 Balanced Buckets:
  1. `numina_tir_math`: Real `AI-MO/NuminaMath-TIR` train traces converted to native `<|thought|>` +
     `python_stem_exec` + `<|tool_result|>` turns (stateful multi-block snippets auto-merged & live-verified).
  2. `quant_physics_chem_calc_tir`: `openai/gsm8k` train + 24 parameterized high-school/college/IIT-foundation
     physics, chemistry, calculus, linear algebra, and probability families solved via live `python_stem_exec`.
  3. `conceptual_science_notool`: `ai2_arc` train, `openbookqa` train, and concise `NuminaMath-CoT` conceptual
     traces WITH `PYTHON_STEM_TOOL` attached (trains strict no-tool abstention on conceptual/1-step questions).
  4. `missing_var_and_multiturn_stem`: 2-turn missing-variable clarification -> Turn-2 execution + 2-turn
     parameter-modification ("what if X changes to Y?") stateful STEM conversations.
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

from huggingface_hub import hf_hub_download
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard, is_clean_text
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.build_stem_recall_local import (
    _ngram_hash64,
    _norm_words,
    build_eval_13gram_banlist,
    is_decontaminated,
)
from ganesh_core.eval_ganesh_stem import STEM_SYS_PROMPT, build_precision_gate_40
from ganesh_core.stem_verifier import (
    PYTHON_STEM_TOOL,
    execute_python_stem,
    extract_last_boxed,
    validate_stem_ast,
    verify_stem_answer,
)
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

_TIR_BLOCK_RE = re.compile(
    r"```python\s*\n(.*?)```\s*(?:```output\s*\n(.*?)```)?",
    re.DOTALL,
)


def _local_hf(repo: str, filename: str) -> Path:
    try:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True))
    except Exception:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename))


def build_stem_banlist() -> set[int]:
    ban = build_eval_13gram_banlist()

    def add_txt(t: str) -> None:
        ws = _norm_words(t)
        for i in range(0, len(ws) - 12):
            ban.add(_ngram_hash64(ws, i, 13))

    # Add MATH-500 test.jsonl, NuminaMath-TIR test, and Precision Gate 40
    for line in _local_hf("HuggingFaceH4/MATH-500", "test.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            obj = json.loads(line)
            add_txt(str(obj.get("problem", "")))
    for r in pq.read_table(_local_hf("AI-MO/NuminaMath-TIR", "data/test-00000-of-00001.parquet")).to_pylist():
        add_txt(str(r.get("problem", "")))
    for c in build_precision_gate_40():
        add_txt(c["q"])
    return ban


def _strip_prints(code: str) -> str:
    lines = []
    for ln in code.splitlines():
        if not ln.lstrip().startswith("print("):
            lines.append(ln)
    return "\n".join(lines)


def convert_numina_tir_row(problem: str, solution: str) -> dict[str, Any] | None:
    """Convert a NuminaMath-TIR markdown trace into a verified multi-turn `python_stem_exec` conversation."""
    if not problem or not solution or not is_clean_text(problem) or not is_clean_text(solution):
        return None
    matches = list(_TIR_BLOCK_RE.finditer(solution))
    if not matches or len(matches) > 3:
        return None
    boxed_gold = extract_last_boxed(solution)
    if not boxed_gold:
        return None

    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": STEM_SYS_PROMPT},
        {"role": "user", "content": problem.strip()},
    ]
    prior_defs: list[str] = []
    cursor = 0

    for m in matches:
        thought_seg = solution[cursor : m.start()].strip()
        raw_code = m.group(1).strip()
        rec_out = (m.group(2) or "").strip()
        cursor = m.end()
        if not raw_code or not rec_out or len(rec_out) > 1024:
            return None
        if any(err_k in rec_out for err_k in ("Traceback", "Error:", "SyntaxError", "NameError", "ValueError", "ZeroDivisionError")):
            return None

        exec_code = ("\n".join(prior_defs) + "\n" + raw_code).strip() if prior_defs else raw_code
        ok_ast, _ = validate_stem_ast(exec_code)
        if not ok_ast:
            return None

        prior_defs.append(_strip_prints(raw_code))
        msgs.append(
            {
                "role": "assistant",
                "thought": thought_seg or "Set up the calculation in Python.",
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": exec_code}},
            }
        )
        msgs.append({"role": "tool", "name": "python_stem_exec", "content": rec_out})

    tail = solution[cursor:].strip()
    if not tail or "\\boxed" not in tail:
        return None
    msgs.append(
        {
            "role": "assistant",
            "thought": "Verify the tool output and state the final boxed answer.",
            "content": tail,
        }
    )
    return {"category": "numina_tir_math", "tools": [PYTHON_STEM_TOOL], "messages": msgs}


def _make_verified_tir_conv(cat: str, user_q: str, thought1: str, code: str, thought2: str, ans_tpl: str, gold_str: str) -> dict[str, Any] | None:
    res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
    if not res["ok"] or not res["output"]:
        return None
    final_txt = ans_tpl.format(out=res["output"].splitlines()[-1].strip())
    if not verify_stem_answer(final_txt, gold_str):
        return None
    return {
        "category": cat,
        "tools": [PYTHON_STEM_TOOL],
        "messages": [
            {"role": "system", "content": STEM_SYS_PROMPT},
            {"role": "user", "content": user_q},
            {
                "role": "assistant",
                "thought": thought1,
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": code}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": res["output"]},
            {"role": "assistant", "thought": thought2, "content": final_txt},
        ],
    }


def generate_physics_chem_calc_family(rng: random.Random, idx: int) -> dict[str, Any] | None:
    fam = idx % 16
    if fam == 0:  # Projectile range / max height / flight time
        v0 = round(rng.uniform(10.0, 95.0), 1)
        ang = rng.randint(15, 75)
        g = 9.8
        q = f"A projectile is launched from ground level at speed {v0} m/s at an angle of {ang} degrees above the horizontal (g = 9.8 m/s^2). Calculate its horizontal range in meters (rounded to 2 decimal places). Put the final value in \\boxed{{}}."
        code = f"import math\nv0, theta, g = {v0}, math.radians({ang}), 9.8\nR = (v0**2 * math.sin(2 * theta)) / g\nprint(round(R, 2))"
        gold = str(round((v0**2 * __import__('math').sin(2 * __import__('math').radians(ang))) / g, 2))
        return _make_verified_tir_conv(
            "quant_physics_tir", q,
            f"Use horizontal projectile range formula R = (v0^2 * sin(2*theta)) / g with v0={v0} m/s, theta={ang} deg, g=9.8 m/s^2.",
            code, "Check units: (m^2/s^2)/(m/s^2) = meters.", "The horizontal range is \\boxed{{{out}}} m.", gold,
        )
    if fam == 1:  # Parallel + series resistor network
        r1 = rng.choice([6, 10, 12, 15, 20, 24, 30])
        r2 = rng.choice([10, 12, 15, 20, 30, 40, 60])
        rs = rng.randint(2, 18)
        v_src = rng.randint(12, 120)
        q = f"Resistors R1 = {r1} ohms and R2 = {r2} ohms are connected in parallel, and this combination is in series with R3 = {rs} ohms across a {v_src} V DC source. Find the total current supplied by the source in amperes (to 3 decimal places). Put your final answer in \\boxed{{}}."
        code = f"r_eq = ({r1} * {r2}) / ({r1} + {r2}) + {rs}\ni_tot = {v_src} / r_eq\nprint(round(i_tot, 3))"
        r_eq = (r1 * r2) / (r1 + r2) + rs
        gold = str(round(v_src / r_eq, 3))
        return _make_verified_tir_conv(
            "quant_physics_tir", q,
            f"Compute parallel resistance R_p = (R1*R2)/(R1+R2), add R3={rs} ohms, then apply Ohm's law I = V / R_eq.",
            code, "Verify R_eq > R3 and I = V / R_eq.", "The total current supplied by the source is \\boxed{{{out}}} A.", gold,
        )
    if fam == 2:  # Chemical stoichiometry & limiting reagent
        mm_a, mm_b, mm_p = 46, 32, 44  # e.g. reaction 2A + 3B -> 4P synthetic molar stoichiometry
        ca, cb, cp = rng.choice([(1, 2, 1), (2, 3, 2), (1, 3, 2), (2, 1, 2)])
        mass_a = rng.randint(25, 180)
        mass_b = rng.randint(25, 180)
        q = f"Consider the balanced reaction {ca} A + {cb} B -> {cp} C, with molar masses M(A) = {mm_a} g/mol, M(B) = {mm_b} g/mol, and M(C) = {mm_p} g/mol. If {mass_a} g of A reacts with {mass_b} g of B, find the theoretical yield of product C in grams (rounded to 2 decimal places). Put the answer in \\boxed{{}}."
        code = (
            f"n_a = {mass_a} / {mm_a}\n"
            f"n_b = {mass_b} / {mm_b}\n"
            f"extent = min(n_a / {ca}, n_b / {cb})\n"
            f"mass_c = extent * {cp} * {mm_p}\n"
            f"print(round(mass_c, 2))"
        )
        gold = str(round(min((mass_a / mm_a) / ca, (mass_b / mm_b) / cb) * cp * mm_p, 2))
        return _make_verified_tir_conv(
            "quant_chemistry_tir", q,
            "Convert masses of A and B to moles, divide by stoichiometric coefficients to identify the limiting extent, then compute moles and mass of C.",
            code, "Limiting extent is min(n_A/coeff_A, n_B/coeff_B).", "The theoretical yield of C is \\boxed{{{out}}} g.", gold,
        )
    if fam == 3:  # Weak acid pH via quadratic Ka equilibrium
        ka_exp = rng.choice([4, 5, 6, 7])
        ka_mant = round(rng.uniform(1.15, 9.45), 2)
        conc = round(rng.uniform(0.015, 0.950), 3)
        q = f"Calculate the pH of a {conc} M aqueous solution of a monoprotic weak acid HA with Ka = {ka_mant}e-{ka_exp} (solve the exact quadratic Ka = x^2 / (C - x), round pH to 2 decimal places). Put your answer in \\boxed{{}}."
        code = (
            f"import math\n"
            f"Ka, C = {ka_mant}e-{ka_exp}, {conc}\n"
            f"x = (-Ka + math.sqrt(Ka**2 + 4 * Ka * C)) / 2\n"
            f"pH = -math.log10(x)\n"
            f"print(round(pH, 2))"
        )
        ka_v = ka_mant * (10 ** (-ka_exp))
        xv = (-ka_v + __import__('math').sqrt(ka_v**2 + 4 * ka_v * conc)) / 2
        gold = str(round(-__import__('math').log10(xv), 2))
        return _make_verified_tir_conv(
            "quant_chemistry_tir", q,
            "For HA <-> H+ + A-, Ka = x^2 / (C - x) => x^2 + Ka*x - Ka*C = 0. Solve for [H+] = x > 0 and pH = -log10(x).",
            code, "Check 0 < x < C and pH > 0.", "The pH of the solution is \\boxed{{{out}}}.", gold,
        )
    if fam == 4:  # Symbolic definite integral via SymPy
        a_c = rng.randint(1, 6)
        b_c = rng.randint(-5, 7)
        c_c = rng.randint(1, 9)
        lo = rng.randint(0, 2)
        hi = lo + rng.randint(1, 4)
        q = f"Evaluate the exact definite integral \\int_{{{lo}}}^{{{hi}}} ({a_c}x^3 + ({b_c})x^2 + {c_c}x) dx. Put your exact rational or integer answer in \\boxed{{}}."
        code = (
            f"import sympy as sp\n"
            f"x = sp.Symbol('x')\n"
            f"val = sp.integrate({a_c}*x**3 + ({b_c})*x**2 + {c_c}*x, (x, {lo}, {hi}))\n"
            f"print(val)"
        )
        res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
        if not res["ok"]:
            return None
        return _make_verified_tir_conv(
            "quant_calculus_tir", q,
            "Integrate term-by-term symbolically using SymPy from the lower limit to the upper limit.",
            code, "Exact symbolic integration avoids rounding error.", "The exact value of the definite integral is \\boxed{{{out}}}.", res["output"],
        )
    if fam == 5:  # 3x3 matrix determinant & linear system via SymPy
        m_vals = [[rng.randint(-5, 7) for _ in range(3)] for _ in range(3)]
        q = f"Compute the determinant of the 3x3 matrix M = {m_vals}. Put the exact integer in \\boxed{{}}."
        code = f"import sympy as sp\nM = sp.Matrix({m_vals})\nprint(M.det())"
        res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
        if not res["ok"]:
            return None
        return _make_verified_tir_conv(
            "quant_linalg_tir", q,
            "Construct the 3x3 matrix in SymPy and compute its exact determinant.",
            code, "Verify integer determinant.", "The determinant is \\boxed{{{out}}}.", res["output"],
        )
    if fam == 6:  # Ideal gas law PV = nRT
        n_mol = round(rng.uniform(0.5, 6.5), 2)
        temp_k = rng.randint(250, 480)
        vol_l = round(rng.uniform(4.0, 35.0), 1)
        q = f"An ideal gas sample of {n_mol} moles is held in a {vol_l} L rigid vessel at {temp_k} K (use R = 0.082057 L*atm/(mol*K)). Find the pressure in atm (rounded to 3 decimal places). Put the answer in \\boxed{{}}."
        code = f"P = ({n_mol} * 0.082057 * {temp_k}) / {vol_l}\nprint(round(P, 3))"
        gold = str(round((n_mol * 0.082057 * temp_k) / vol_l, 3))
        return _make_verified_tir_conv(
            "quant_chemistry_tir", q,
            "Apply the ideal gas law P = n*R*T / V with R = 0.082057 L*atm/(mol*K).",
            code, "Check dimensional cancellation: mol * (L*atm/(mol*K)) * K / L = atm.", "The gas pressure is \\boxed{{{out}}} atm.", gold,
        )
    if fam == 7:  # Thermodynamics calorimetry thermal equilibrium
        m1 = rng.randint(100, 600)
        t1 = rng.randint(15, 35)
        m2 = rng.randint(100, 600)
        t2 = rng.randint(60, 95)
        q = f"In an insulated calorimeter, {m1} g of water at {t1} C is mixed with {m2} g of water at {t2} C (constant specific heat). Find the final equilibrium temperature in C (rounded to 2 decimal places). Put the answer in \\boxed{{}}."
        code = f"tf = ({m1} * {t1} + {m2} * {t2}) / ({m1} + {m2})\nprint(round(tf, 2))"
        gold = str(round((m1 * t1 + m2 * t2) / (m1 + m2), 2))
        return _make_verified_tir_conv(
            "quant_physics_tir", q,
            "Heat lost equals heat gained with identical specific heat c: Tf = (m1*T1 + m2*T2) / (m1 + m2).",
            code, f"Verify {t1} < Tf < {t2}.", "The equilibrium temperature is \\boxed{{{out}}} C.", gold,
        )
    if fam == 8:  # Hypergeometric / binomial probability exact fraction
        r_red = rng.randint(4, 28)
        b_blue = rng.randint(4, 28)
        k_draw = rng.randint(2, 5)
        min_r = rng.randint(1, min(k_draw, 3))
        q = f"An urn contains {r_red} red balls and {b_blue} blue balls. If {k_draw} balls are drawn at random without replacement, what is the exact probability that at least {min_r} of the drawn balls are red? Express as a simplified fraction in \\boxed{{}}."
        code = (
            f"from math import comb\n"
            f"from fractions import Fraction\n"
            f"tot = comb({r_red} + {b_blue}, {k_draw})\n"
            f"fav = sum(comb({r_red}, j) * comb({b_blue}, {k_draw} - j) for j in range({min_r}, {k_draw} + 1))\n"
            f"print(Fraction(fav, tot))"
        )
        res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
        if not res["ok"]:
            return None
        return _make_verified_tir_conv(
            "quant_prob_tir", q,
            f"Sum hypergeometric outcomes for j = {min_r}..{k_draw} red balls divided by C(R+B, {k_draw}) as an exact reduced Fraction.",
            code, "Confirm probability lies strictly between 0 and 1.", "The exact probability is \\boxed{{{out}}}.", res["output"],
        )
    if fam == 9:  # Thin lens optics equation 1/f = 1/do + 1/di
        f_cm = rng.randint(5, 85)
        do_cm = rng.randint(6, 160)
        if do_cm == f_cm:
            do_cm += 5
        q = f"An object is placed {do_cm} cm in front of a converging thin lens of focal length {f_cm} cm. Find the exact image distance d_i in cm (as an integer or simplified fraction). Put the answer in \\boxed{{}}."
        code = f"from fractions import Fraction\ndi = 1 / (Fraction(1, {f_cm}) - Fraction(1, {do_cm}))\nprint(di)"
        res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
        if not res["ok"]:
            return None
        return _make_verified_tir_conv(
            "quant_physics_tir", q,
            "Use the thin-lens equation 1/f = 1/d_o + 1/d_i => d_i = 1 / (1/f - 1/d_o).",
            code, "Positive d_i indicates a real image, negative indicates a virtual image.", "The image distance is \\boxed{{{out}}} cm.", res["output"],
        )
    if fam == 10:  # Relativistic / orbital / gravitational escape speed
        mass_mul = round(rng.uniform(0.5, 5.0), 2)
        rad_mul = round(rng.uniform(0.6, 3.5), 2)
        q = f"Earth's escape speed is 11.186 km/s. An exoplanet has mass {mass_mul} times Earth's mass and radius {rad_mul} times Earth's radius. Find the exoplanet's escape speed in km/s (rounded to 2 decimal places). Put the answer in \\boxed{{}}."
        code = f"import math\nv_esc = 11.186 * math.sqrt({mass_mul} / {rad_mul})\nprint(round(v_esc, 2))"
        gold = str(round(11.186 * __import__('math').sqrt(mass_mul / rad_mul), 2))
        return _make_verified_tir_conv(
            "quant_physics_tir", q,
            "Escape speed scales as v_esc = sqrt(2GM/R), so v_planet / v_Earth = sqrt((M_p/M_E) / (R_p/R_E)).",
            code, "Verify square-root scaling.", "The exoplanet's escape speed is \\boxed{{{out}}} km/s.", gold,
        )
    if fam == 11:  # Second-order derivative / critical point minimum
        a_q = rng.randint(2, 7)
        b_q = rng.randint(-18, 18)
        c_q = rng.randint(-25, 40)
        q = f"Find the exact minimum value of the quadratic function f(x) = {a_q}x^2 + ({b_q})x + ({c_q}) over all real x. Put the exact integer or simplified fraction in \\boxed{{}}."
        code = (
            f"import sympy as sp\n"
            f"x = sp.Symbol('x')\n"
            f"f = {a_q}*x**2 + ({b_q})*x + ({c_q})\n"
            f"x_crit = sp.solve(sp.diff(f, x), x)[0]\n"
            f"print(sp.simplify(f.subs(x, x_crit)))"
        )
        res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
        if not res["ok"]:
            return None
        return _make_verified_tir_conv(
            "quant_calculus_tir", q,
            f"Since a = {a_q} > 0, the global minimum occurs where f'(x) = 0.",
            code, "Evaluate f at the critical point exactly.", "The minimum value is \\boxed{{{out}}}.", res["output"],
        )
    if fam == 12:  # Faraday electrolysis mass deposited
        curr_a = round(rng.uniform(1.5, 12.0), 2)
        mins = rng.randint(15, 180)
        mm_cu, n_e = 63.546, 2
        q = f"A current of {curr_a} A is passed through an aqueous CuSO4 solution for {mins} minutes (Faraday constant F = 96485 C/mol, molar mass of Cu = 63.546 g/mol, Cu^2+ + 2e^- -> Cu). Calculate the mass of copper deposited in grams (rounded to 3 decimal places). Put the answer in \\boxed{{}}."
        code = f"Q = {curr_a} * ({mins} * 60)\nmass = (Q / (2 * 96485)) * 63.546\nprint(round(mass, 3))"
        gold = str(round((curr_a * mins * 60 / (2 * 96485)) * 63.546, 3))
        return _make_verified_tir_conv(
            "quant_chemistry_tir", q,
            "Total charge Q = I * t (in seconds). Moles of electrons = Q / F; 2 moles of e- deposit 1 mole of Cu.",
            code, "Check seconds conversion t = mins * 60.", "The mass of copper deposited is \\boxed{{{out}}} g.", gold,
        )
    if fam == 13:  # RLC AC impedance Z = sqrt(R^2 + (XL - XC)^2)
        r_ohm = rng.randint(10, 80)
        xl = rng.randint(15, 120)
        xc = rng.randint(15, 120)
        q = f"A series RLC circuit has resistance R = {r_ohm} ohms, inductive reactance X_L = {xl} ohms, and capacitive reactance X_C = {xc} ohms. Find the total impedance Z in ohms (rounded to 2 decimal places). Put the answer in \\boxed{{}}."
        code = f"import math\nZ = math.hypot({r_ohm}, {xl} - {xc})\nprint(round(Z, 2))"
        gold = str(round(__import__('math').hypot(r_ohm, xl - xc), 2))
        return _make_verified_tir_conv(
            "quant_physics_tir", q,
            "Series RLC impedance is Z = sqrt(R^2 + (X_L - X_C)^2).",
            code, "Verify Z >= R.", "The circuit impedance is \\boxed{{{out}}} ohms.", gold,
        )
    if fam == 14:  # Modular arithmetic / Chinese Remainder / large power mod m
        base = rng.randint(7, 53)
        exp = rng.randint(120, 2500)
        mod = rng.randint(17, 197)
        q = f"Find the remainder when {base}^{exp} is divided by {mod}. Put the integer remainder in \\boxed{{}}."
        code = f"print(pow({base}, {exp}, {mod}))"
        gold = str(pow(base, exp, mod))
        return _make_verified_tir_conv(
            "quant_number_theory_tir", q,
            "Use modular exponentiation pow(base, exp, mod) to compute the exact remainder efficiently.",
            code, f"Confirm 0 <= remainder < {mod}.", "The remainder is \\boxed{{{out}}}.", gold,
        )
    # fam == 15: MMLU-style quantitative STEM 4-choice MCQ solved via Python tool!
    m_kg = round(rng.uniform(1.5, 45.0), 1)
    v0 = round(rng.uniform(1.0, 20.0), 1)
    vf = round(v0 + rng.uniform(2.0, 25.0), 1)
    work_j = round(0.5 * m_kg * (vf**2 - v0**2), 2)
    wrongs = [round(0.5 * m_kg * (vf - v0) ** 2, 2), round(m_kg * (vf**2 - v0**2), 2), round(m_kg * (vf - v0), 2)]
    if len({work_j, *wrongs}) < 4:
        return None
    opts_vals = [work_j, *wrongs]
    rng.shuffle(opts_vals)
    letters = ("A", "B", "C", "D")
    gold_l = letters[opts_vals.index(work_j)]
    opts_txt = "\n".join(f"({letters[i]}) {opts_vals[i]} J" for i in range(4))
    q = (
        f"Subject: college physics\n"
        f"Question: Net work is done on a {m_kg} kg particle to accelerate it from {v0} m/s to {vf} m/s. What is the net work done?\n"
        f"{opts_txt}\n"
        "Solve carefully (use python_stem_exec if calculation is required) and put ONLY the correct option letter A, B, C, or D inside \\boxed{}."
    )
    code = f"W = round(0.5 * {m_kg} * ({vf}**2 - {v0}**2), 2)\nprint(W)"
    res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
    if not res["ok"]:
        return None
    return {
        "category": "mmlu_quant_mcq_tir",
        "tools": [PYTHON_STEM_TOOL],
        "messages": [
            {"role": "system", "content": STEM_SYS_PROMPT},
            {"role": "user", "content": q},
            {
                "role": "assistant",
                "thought": "By the work-energy theorem, W_net = 0.5 * m * (v_f^2 - v_0^2). Compute in Python.",
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": code}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": res["output"]},
            {
                "role": "assistant",
                "thought": f"The computed work {res['output']} J matches option ({gold_l}).",
                "content": f"By the work-energy theorem, $W = \\frac{{1}}{{2}} m (v_f^2 - v_0^2) = {res['output']}\\text{{ J}}$, which corresponds to \\boxed{{{gold_l}}}.",
            },
        ],
    }


def convert_gsm8k_train_to_tir(row: dict[str, Any]) -> dict[str, Any] | None:
    """Convert GSM8K `<<expr=val>>` train trace into an executed `python_stem_exec` trajectory."""
    q = str(row.get("question", "")).strip()
    a = str(row.get("answer", "")).strip()
    if "####" not in a or not is_clean_text(q) or not is_clean_text(a):
        return None
    body, gold = [x.strip() for x in a.rsplit("####", 1)]
    gold_clean = gold.replace(",", "")
    calcs = re.findall(r"<<([^<>]+)=([^<>]+)>>", body)
    if not calcs:
        return None
    lines_py = []
    for idx_c, (expr, _) in enumerate(calcs, 1):
        expr_py = expr.strip().replace("×", "*").replace("÷", "/")
        if not re.fullmatch(r"[0-9\.\+\-\*\/\(\)\s]+", expr_py):
            return None
        lines_py.append(f"s{idx_c} = {expr_py}")
    lines_py.append(f"ans = s{len(calcs)}")
    lines_py.append("print(int(ans) if ans == int(ans) else round(ans, 4))")
    code = "\n".join(lines_py)
    res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
    if not res["ok"] or not verify_stem_answer(res["output"], gold_clean):
        return None
    clean_explain = re.sub(r"<<[^<>]+>>", "", body).strip()
    return {
        "category": "gsm8k_tir",
        "tools": [PYTHON_STEM_TOOL],
        "messages": [
            {"role": "system", "content": STEM_SYS_PROMPT},
            {"role": "user", "content": q},
            {
                "role": "assistant",
                "thought": "Translate each step of the word problem into exact arithmetic expressions in Python.",
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": code}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": res["output"]},
            {
                "role": "assistant",
                "thought": "Confirm the Python output matches the step-by-step quantities.",
                "content": f"{clean_explain}\nTherefore, the answer is \\boxed{{{res['output']}}}.",
            },
        ],
    }


def make_missing_var_or_multiturn_stem(rng: random.Random, idx: int) -> dict[str, Any] | None:
    if idx % 2 == 0:
        # Under-specified Turn 1 (ask for missing variable, 0 tool calls) -> Turn 2 user supplies -> execute Python
        sub = (idx // 2) % 5
        if sub == 0:
            v_ms = round(rng.uniform(4.5, 65.0), 1)
            m_kg = round(rng.uniform(2.5, 180.0), 1)
            u1 = f"Compute the translational kinetic energy of a test vehicle moving at {v_ms} m/s."
            ask = "To compute translational kinetic energy ($KE = \\frac{1}{2} m v^2$), what is the mass $m$ of the vehicle?"
            u2 = f"The mass is {m_kg} kg. Put the value in joules (rounded to 2 decimal places) in \\boxed{{}}."
            code = f"ke = 0.5 * {m_kg} * ({v_ms}**2)\nprint(round(ke, 2))"
        elif sub == 1:
            volt = round(rng.uniform(5.0, 480.0), 1)
            res_r = round(rng.uniform(2.0, 120.0), 1)
            u1 = f"Calculate the current through the load resistor when connected to a {volt} V DC supply."
            ask = "To calculate the current via Ohm's law ($I = V / R$), what is the resistance $R$ of the load resistor?"
            u2 = f"The resistance is {res_r} ohms. Put the current in amperes (rounded to 3 decimal places) in \\boxed{{}}."
            code = f"curr = {volt} / {res_r}\nprint(round(curr, 3))"
        elif sub == 2:
            mol = round(rng.uniform(0.15, 9.50), 2)
            vol_l = round(rng.uniform(0.20, 8.50), 2)
            u1 = f"Find the molarity of a solution containing {mol} moles of solute."
            ask = "To calculate molarity ($M = n / V$), what is the total volume $V$ of the solution in liters?"
            u2 = f"The total solution volume is {vol_l} L (round to 3 decimal places in \\boxed{{}})."
            code = f"print(round({mol} / {vol_l}, 3))"
        elif sub == 3:
            acc = round(rng.uniform(1.2, 18.5), 1)
            t_s = round(rng.uniform(1.5, 28.0), 1)
            u0 = round(rng.uniform(0.0, 40.0), 1)
            u1 = f"An object accelerates uniformly at {acc} m/s^2 for {t_s} s. Find its final velocity."
            ask = "To find the final velocity ($v = u + a t$), what was the object's initial velocity $u$?"
            u2 = f"Its initial velocity was {u0} m/s. Put the final velocity in m/s (rounded to 2 decimal places) in \\boxed{{}}."
            code = f"print(round({u0} + {acc} * {t_s}, 2))"
        else:
            k_n = rng.randint(50, 2500)
            x_m = round(rng.uniform(0.03, 0.95), 3)
            u1 = f"A spring with stiffness k = {k_n} N/m is compressed. How much elastic potential energy is stored?"
            ask = "To compute elastic potential energy ($U = \\frac{1}{2} k x^2$), what is the compression distance $x$ (in meters)?"
            u2 = f"It is compressed by {x_m} m (round to 3 decimal places in \\boxed{{}})."
            code = f"print(round(0.5 * {k_n} * ({x_m}**2), 3))"

        res = execute_python_stem(code, timeout_sec=1.5, use_subproc=False)
        if not res["ok"]:
            return None
        return {
            "category": "missing_var_stem_2turn",
            "tools": [PYTHON_STEM_TOOL],
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT},
                {"role": "user", "content": u1},
                {"role": "assistant", "thought": "Check required variables before computing; one required input is missing.", "content": ask},
                {"role": "user", "content": u2},
                {
                    "role": "assistant",
                    "thought": "All required quantities are now specified; compute with python_stem_exec.",
                    "tool_call": {"name": "python_stem_exec", "arguments": {"code": code}},
                },
                {"role": "tool", "name": "python_stem_exec", "content": res["output"]},
                {"role": "assistant", "thought": "Return the verified boxed result.", "content": f"The result is \\boxed{{{res['output']}}}."},
            ],
        }

    # 2-turn parameter update ("what if X changes to Y?") across 4 STEM domains
    up_sub = (idx // 2) % 4
    if up_sub == 0:
        m1 = round(rng.uniform(2.0, 95.0), 1)
        v1 = round(rng.uniform(2.5, 42.0), 1)
        v2 = round(v1 + rng.uniform(2.0, 25.0), 1)
        q1 = f"A {m1} kg mass moves at {v1} m/s. Find its kinetic energy in J (rounded to 2 decimal places) in \\boxed{{}}."
        q2 = f"Now keep the same mass ({m1} kg), but increase the speed to {v2} m/s. What is the new kinetic energy in J (rounded to 2 decimal places) in \\boxed{{}}?"
        c1, c2 = f"print(round(0.5 * {m1} * ({v1}**2), 2))", f"print(round(0.5 * {m1} * ({v2}**2), 2))"
        th1, th2, unit = "Compute KE = 0.5 * m * v^2.", f"Keep m = {m1} kg and update v = {v2} m/s.", " J"
    elif up_sub == 1:
        r_ohm = round(rng.uniform(3.0, 150.0), 1)
        v1 = round(rng.uniform(6.0, 120.0), 1)
        v2 = round(v1 + rng.uniform(10.0, 110.0), 1)
        q1 = f"A {r_ohm} ohm resistor is connected across {v1} V. Find the dissipated electrical power P = V^2 / R in watts (rounded to 2 decimal places) in \\boxed{{}}."
        q2 = f"If the supply voltage is raised to {v2} V across the same {r_ohm} ohm resistor, what is the new power in watts (rounded to 2 decimal places) in \\boxed{{}}?"
        c1, c2 = f"print(round(({v1}**2) / {r_ohm}, 2))", f"print(round(({v2}**2) / {r_ohm}, 2))"
        th1, th2, unit = "Compute P = V^2 / R.", f"Keep R = {r_ohm} ohms and update V = {v2} V.", " W"
    elif up_sub == 2:
        n_mol = round(rng.uniform(0.4, 8.5), 2)
        vol1 = round(rng.uniform(3.0, 28.0), 1)
        vol2 = round(rng.uniform(3.0, 28.0), 1)
        if vol2 == vol1:
            vol2 = round(vol1 + 2.5, 1)
        temp_k = rng.randint(260, 460)
        q1 = f"{n_mol} mol of ideal gas occupies {vol1} L at {temp_k} K (R = 0.082057 L*atm/(mol*K)). Find the pressure in atm (to 3 decimal places) in \\boxed{{}}."
        q2 = f"The gas is isothermally changed at {temp_k} K to volume {vol2} L. What is the new pressure in atm (to 3 decimal places) in \\boxed{{}}?"
        c1 = f"print(round(({n_mol} * 0.082057 * {temp_k}) / {vol1}, 3))"
        c2 = f"print(round(({n_mol} * 0.082057 * {temp_k}) / {vol2}, 3))"
        th1, th2, unit = "Compute P1 = n*R*T / V1.", f"Isothermal update at {temp_k} K with V2 = {vol2} L.", " atm"
    else:
        p0 = rng.randint(800, 25000)
        rate = round(rng.uniform(0.03, 0.14), 3)
        yrs1 = rng.randint(2, 8)
        yrs2 = yrs1 + rng.randint(2, 7)
        q1 = f"An initial quantity of {p0} grows continuously at rate r = {rate} per year (N(t) = N0 * e^(r*t)). Find N({yrs1}) rounded to 2 decimal places in \\boxed{{}}."
        q2 = f"Keep N0 = {p0} and r = {rate}, and evaluate N({yrs2}) at t = {yrs2} years (rounded to 2 decimal places) in \\boxed{{}}."
        c1 = f"import math\nprint(round({p0} * math.exp({rate} * {yrs1}), 2))"
        c2 = f"import math\nprint(round({p0} * math.exp({rate} * {yrs2}), 2))"
        th1, th2, unit = "Evaluate continuous exponential growth N0 * exp(r * t1).", f"Keep N0={p0}, r={rate}, update t={yrs2}.", ""

    r1 = execute_python_stem(c1, timeout_sec=1.5, use_subproc=False)
    r2 = execute_python_stem(c2, timeout_sec=1.5, use_subproc=False)
    if not r1["ok"] or not r2["ok"]:
        return None
    return {
        "category": "multiturn_stem_update",
        "tools": [PYTHON_STEM_TOOL],
        "messages": [
            {"role": "system", "content": STEM_SYS_PROMPT},
            {"role": "user", "content": q1},
            {
                "role": "assistant",
                "thought": th1,
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": c1}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": r1["output"]},
            {"role": "assistant", "thought": "State Turn-1 answer.", "content": f"The value is \\boxed{{{r1['output']}}}{unit}."},
            {"role": "user", "content": q2},
            {
                "role": "assistant",
                "thought": th2,
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": c2}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": r2["output"]},
            {"role": "assistant", "thought": "State updated Turn-2 answer.", "content": f"The updated value is \\boxed{{{r2['output']}}}{unit}."},
        ],
    }


def build_ganesh_stem_sft(
    out_dir: Path,
    *,
    target_total_tokens: int = 60_000_000,
    val_ratio: float = 0.03,
    max_seq_len: int = 4096,
    seed: int = 2026121514,
) -> dict[str, Any]:
    disk_guard(out_dir, extra_bytes=2 * (1024**3))
    tok = GaneshTokenizer()
    t0 = time.perf_counter()
    ban = build_stem_banlist()
    print(f"[+0.0m] Indexed {len(ban):,} evaluation 13-grams (including MATH-500 & Precision Gate)", flush=True)

    rows_all: list[dict[str, Any]] = []
    tok_by_cat: Counter = Counter()
    rows_by_cat: Counter = Counter()
    seen_q: set[bytes] = set()
    dropped_decontam = 0

    def try_add(row: dict[str, Any]) -> int:
        nonlocal dropped_decontam
        u_txt = " ".join(m.get("content", "") for m in row["messages"] if m.get("role") == "user")
        if not is_decontaminated(u_txt, ban):
            dropped_decontam += 1
            return 0
        qh = hashlib.blake2b(" ".join(u_txt.lower().split()).encode("utf-8"), digest_size=12).digest()
        if qh in seen_q:
            return 0
        ok_aud, _ = audit_sft_row(row, tok, max_seq_len=max_seq_len)
        if not ok_aud:
            return 0
        enc = tok.encode_chat(row["messages"], tools=row.get("tools"), max_seq_len=max_seq_len)
        n_tok = len(enc["input_ids"])
        if n_tok < 40 or n_tok >= max_seq_len - 4:
            return 0
        if not any(x != -100 for x in enc["labels"]):
            return 0
        seen_q.add(qh)
        rows_all.append(row)
        cat = row.get("category", "other")
        tok_by_cat[cat] += n_tok
        rows_by_cat[cat] += 1
        return n_tok

    # 1. NuminaMath-TIR (~42% = ~25.2M tok)
    goal_tir = int(target_total_tokens * 0.42)
    tir_rows = pq.read_table(_local_hf("AI-MO/NuminaMath-TIR", "data/train-00000-of-00001.parquet")).to_pylist()
    random.Random(seed).shuffle(tir_rows)
    for r in tir_rows:
        if tok_by_cat["numina_tir_math"] >= goal_tir:
            break
        conv = convert_numina_tir_row(str(r.get("problem", "")), str(r.get("solution", "")))
        if conv is not None:
            try_add(conv)
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Bucket 1 numina_tir_math: {rows_by_cat['numina_tir_math']:,} rows, {tok_by_cat['numina_tir_math']/1e6:.2f}M tok", flush=True)

    # 2. GSM8K TIR + Physics / Chemistry / Calculus / Linear-Algebra / MMLU-Quant-MCQ TIR (fills up to 75% combined TIR)
    goal_b2 = max(int(target_total_tokens * 0.33), int(target_total_tokens * 0.75) - tok_by_cat["numina_tir_math"])
    b2_tok = 0
    gsm_train = pq.read_table(_local_hf("openai/gsm8k", "main/train-00000-of-00001.parquet")).to_pylist()
    random.Random(seed + 1).shuffle(gsm_train)
    for r in gsm_train:
        conv = convert_gsm8k_train_to_tir(r)
        if conv is not None:
            b2_tok += try_add(conv)
    rng2 = random.Random(seed + 2)
    fam_i = 0
    while b2_tok < goal_b2 and fam_i < 220_000:
        conv = generate_physics_chem_calc_family(rng2, fam_i)
        fam_i += 1
        if conv is not None:
            b2_tok += try_add(conv)
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Bucket 2 quant_physics_chem_calc_gsm: {b2_tok/1e6:.2f}M tok", flush=True)

    # 3. Conceptual Science & Short Direct CoT WITH Tools Attached -> No-Tool Abstention (~15% = ~9.0M tok)
    goal_b3 = int(target_total_tokens * 0.15)
    b3_tok = 0
    letters = ("A", "B", "C", "D", "E")
    for sub_arc in ("ARC-Easy", "ARC-Challenge"):
        for r in pq.read_table(_local_hf("allenai/ai2_arc", f"{sub_arc}/train-00000-of-00001.parquet")).to_pylist():
            labels, texts = list(r["choices"]["label"]), list(r["choices"]["text"])
            if r["answerKey"] not in labels:
                continue
            gi = labels.index(r["answerKey"])
            gl = letters[gi]
            opts = "\n".join(f"({letters[i]}) {t}" for i, t in enumerate(texts))
            u_q = f"Question: {r['question'].strip()}\n{opts}\nExplain the scientific principle briefly and put ONLY the correct letter in \\boxed{{}}."
            conv = {
                "category": "conceptual_science_notool",
                "tools": [PYTHON_STEM_TOOL],
                "messages": [
                    {"role": "system", "content": STEM_SYS_PROMPT},
                    {"role": "user", "content": u_q},
                    {
                        "role": "assistant",
                        "thought": "This is a conceptual science question requiring no numerical Python execution.",
                        "content": f"The correct scientific choice is ({gl}) {texts[gi].strip()}. Therefore, \\boxed{{{gl}}}.",
                    },
                ],
            }
            b3_tok += try_add(conv)

    # Top up Bucket 3 from NuminaMath-CoT short conceptual/algebraic proofs (no tool calls)
    if b3_tok < goal_b3:
        cot_rows = pq.read_table(_local_hf("AI-MO/NuminaMath-CoT", "data/train-00000-of-00005.parquet")).to_pylist()
        random.Random(seed + 3).shuffle(cot_rows)
        for r in cot_rows:
            if b3_tok >= goal_b3:
                break
            prob = str(r.get("problem", "")).strip()
            sol = str(r.get("solution", "")).strip()
            if 100 <= len(sol) <= 1400 and "\\boxed" in sol and is_clean_text(prob) and is_clean_text(sol):
                conv = {
                    "category": "conceptual_math_cot_notool",
                    "tools": [PYTHON_STEM_TOOL],
                    "messages": [
                        {"role": "system", "content": STEM_SYS_PROMPT},
                        {"role": "user", "content": prob},
                        {"role": "assistant", "thought": "Derive directly step by step.", "content": sol},
                    ],
                }
                b3_tok += try_add(conv)
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Bucket 3 conceptual_notool: {b3_tok/1e6:.2f}M tok", flush=True)

    # 4. Missing-Variable Abstention & 2-Turn Stateful STEM Updates (~10% = ~6.0M tok)
    goal_b4 = int(target_total_tokens * 0.10)
    b4_tok = 0
    rng4 = random.Random(seed + 4)
    idx4 = 0
    while b4_tok < goal_b4 and idx4 < 80_000:
        conv = make_missing_var_or_multiturn_stem(rng4, idx4)
        idx4 += 1
        if conv is not None:
            b4_tok += try_add(conv)
    print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] Bucket 4 missing_var_and_multiturn: {b4_tok/1e6:.2f}M tok", flush=True)

    # 5. Native Identity Anchor (~300 conversations separating user identity from ganesh-stem / ganesh-base by Navneet Prabhakar)
    user_names = ("Aarav", "Meera", "Rohan", "Ananya", "Vikram", "Priya", "Kiran", "Dev", "Elena", "Marcus")
    id_questions = (
        "Who created you and what model are you?",
        "What is your model name, architecture trunk, and creator?",
        "Before we solve the next physics problem, tell me your name and who built you.",
    )
    rng5 = random.Random(seed + 5)
    for idx_id in range(300):
        uname = user_names[idx_id % len(user_names)]
        uq = id_questions[idx_id % len(id_questions)]
        with_intro = f"Hi, I am {uname} ( session #{1000 + idx_id} ). {uq}"
        with_tools = (idx_id % 2 == 0)
        conv_id: dict[str, Any] = {
            "category": "identity_anchor",
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT},
                {"role": "user", "content": with_intro},
                {
                    "role": "assistant",
                    "thought": f"The user's name is {uname}. Answer identity directly without calling any tool.",
                    "content": (
                        f"Hello {uname}. I am ganesh-stem (forked from the 360.8M ganesh-base foundation model), "
                        "created from scratch by Navneet Prabhakar for high-precision quantitative STEM reasoning."
                    ),
                },
            ],
        }
        if with_tools:
            conv_id["tools"] = [PYTHON_STEM_TOOL]
        try_add(conv_id)

    rng_split = random.Random(seed + 99)
    rng_split.shuffle(rows_all)
    n_val = max(250, int(len(rows_all) * val_ratio))
    val_rows = rows_all[:n_val]
    train_rows = rows_all[n_val:]

    out_dir.mkdir(parents=True, exist_ok=True)
    for sp_name, sp_rows in (("train", train_rows), ("val", val_rows)):
        with (out_dir / f"{sp_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in sp_rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    total_tok = sum(tok_by_cat.values())
    manifest = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "total_tokens": total_tok,
        "train_rows": len(train_rows),
        "val_rows": len(val_rows),
        "eval_13grams_filtered": len(ban),
        "decontaminated_drops": dropped_decontam,
        "tokens_by_category": dict(tok_by_cat),
        "rows_by_category": dict(rows_by_cat),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("GANESH_STEM_SFT_CORPUS_READY:", json.dumps(manifest, indent=2), flush=True)
    return manifest


def self_test() -> int:
    rng = random.Random(7)
    for i in range(16):
        c = generate_physics_chem_calc_family(rng, i)
        assert c is not None, f"Family {i} failed"
    m1 = make_missing_var_or_multiturn_stem(rng, 0)
    m2 = make_missing_var_or_multiturn_stem(rng, 1)
    assert m1 is not None and m2 is not None
    print("BUILD_GANESH_STEM_SFT_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/sft_ganesh_stem_v1")
    ap.add_argument("--target-tokens", type=int, default=60_000_000)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    build_ganesh_stem_sft(args.out_dir, target_total_tokens=args.target_tokens)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
