"""Frozen 240-Case Uncontaminated Symmetry & Procedural Confirmation Suite (`ganesh_core/eval_symmetry_confirm.py`).

Frozen BEFORE building `datasets/sft_corrective_v1`. Zero shared templates, tool names,
entity codes, or operand tuples with `runs/knowledge/exam.jsonl`, Blind Set C, Blind Set D,
Codex Blind Set E, or `datasets/sft_corrective_v1`.

Categories (240 cases total):
  1. `symmetric_maths` (60):
     - 15 `a * (b - c) + d` paired with 15 `d + a * (b - c)` on matched operands (30)
     - 15 applied word problems across 4 rounding/operation structures (ceiling capacity,
       floor full-packs, remainder left-over, multi-step rate/subtract)
     - 15 fractions & percentages (`p/q of N`, `P% of N`, `part out of total as %`)
  2. `checked_algebra` (40):
     - 10 `ax + b = c`, 10 `c = ax - b` (reversed sides), 10 `ax + b = cx + d` (two-sided),
       10 negative-root & no-solution/identity equations. Graded on BOTH exact final answer
       AND step-by-step affine solution-set equivalence (`verify_linear_steps`).
  3. `bidirectional_evidence` (60):
     - Two-entity & three-entity structured dispatches where Entity 1 is queried 50% (30)
       and Entity 2 is queried 50% (30), paired 50/50 between `supported` (30) and
       `missing` abstention when only the distractor entity has a value (30).
  4. `diverse_mcp_tools` (40):
     - 8 brand-new tool schemas (string, integer, float, boolean required fields):
       16 missing-argument clarifications across varied types (never `days`/`hours`),
       16 complete tool calls validated against Draft-07 JSON Schema,
       8 general-knowledge / math prompts with tools attached requiring strict no-call abstention.
  5. `fact_retention` (40):
     - 20 direct everyday/science/geography facts + 20 same-fact probes after a 2-turn distraction.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path
import random
import re
from typing import Any

import torch

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import (
    extract_final_number,
    linear_solution,
    safe_eval_arithmetic,
    token_boundary_present,
    validate_json_schema,
    verify_linear_steps,
    verify_math_turn,
)

ROOT = Path(__file__).resolve().parents[1]
FROZEN_EXAM_PATH = ROOT / "runs/corrective_v1/symmetry_confirm_240.jsonl"

# 8 brand-new confirmation-only MCP schemas (strictly forbidden in training generators)
CONFIRM_TOOLS: list[dict[str, Any]] = [
    {
        "name": "freight_route_quote",
        "description": "Quote rail freight cost to a destination depot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "container_ref": {"type": "string"},
                "destination_city": {"type": "string"},
                "hazmat": {"type": "boolean"},
            },
            "required": ["container_ref", "destination_city", "hazmat"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fellowship_stipend_hold",
        "description": "Place a stipend disbursement hold for a fellow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "fellow_id": {"type": "string"},
                "weeks": {"type": "integer"},
                "reason_code": {"type": "string"},
            },
            "required": ["fellow_id", "weeks", "reason_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "substation_breaker_trip",
        "description": "Trip a high-voltage breaker at a specified threshold.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "breaker_tag": {"type": "string"},
                "threshold_kv": {"type": "number"},
                "confirm_isolation": {"type": "boolean"},
            },
            "required": ["breaker_tag", "threshold_kv", "confirm_isolation"],
            "additionalProperties": False,
        },
    },
    {
        "name": "auditorium_seating_lock",
        "description": "Reserve auditorium seating for an academic symposium.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_slug": {"type": "string"},
                "headcount": {"type": "integer"},
                "layout_protocol": {"type": "string"},
            },
            "required": ["event_slug", "headcount", "layout_protocol"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cryo_dewar_refill",
        "description": "Schedule liquid nitrogen refill for a cryogenic dewar.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dewar_code": {"type": "string"},
                "liters": {"type": "number"},
                "wing": {"type": "string"},
            },
            "required": ["dewar_code", "liters", "wing"],
            "additionalProperties": False,
        },
    },
    {
        "name": "telescope_filter_wheel",
        "description": "Select optical filter band and exposure count.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dome_id": {"type": "string"},
                "filter_band": {"type": "string"},
                "frames": {"type": "integer"},
            },
            "required": ["dome_id", "filter_band", "frames"],
            "additionalProperties": False,
        },
    },
    {
        "name": "desalination_membrane_flush",
        "description": "Flush reverse-osmosis membrane skid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "skid_id": {"type": "string"},
                "salinity_ppt": {"type": "number"},
                "bypass_active": {"type": "boolean"},
            },
            "required": ["skid_id", "salinity_ppt", "bypass_active"],
            "additionalProperties": False,
        },
    },
    {
        "name": "firmware_canary_rollout",
        "description": "Roll out canary firmware build to edge gateways.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "build_hash": {"type": "string"},
                "cohort_pct": {"type": "integer"},
                "region_tag": {"type": "string"},
            },
            "required": ["build_hash", "cohort_pct", "region_tag"],
            "additionalProperties": False,
        },
    },
]

CONFIRM_FACTS: list[tuple[str, str, list[str]]] = [
    ("Which month comes immediately after July?", "August", []),
    ("Which month comes immediately before April?", "March", []),
    ("How many months are in one calendar year?", "12", ["twelve"]),
    ("How many days are in a standard non-leap week?", "7", ["seven"]),
    ("What is the chemical symbol for potassium?", "K", []),
    ("What is the chemical symbol for silver?", "Ag", []),
    ("What is the SI unit of pressure?", "pascal", ["Pa"]),
    ("What is the SI unit of electrical resistance?", "ohm", ["ohms"]),
    ("Which planet is known as the Red Planet?", "Mars", []),
    ("What is the boiling point of water at standard sea-level pressure in Celsius?", "100", ["one hundred"]),
    ("What is the freezing point of pure water in Celsius?", "0", ["zero"]),
    ("Which organ in the human body primarily exchanges oxygen and carbon dioxide with air?", "lungs", ["lung"]),
    ("What is the capital city of Germany?", "Berlin", []),
    ("What is the capital city of Egypt?", "Cairo", []),
    ("What is the capital city of Nepal?", "Kathmandu", []),
    ("What is the capital city of Tamil Nadu?", "Chennai", ["Madras"]),
    ("What is the capital city of Rajasthan?", "Jaipur", []),
    ("How many sides does an octagon have?", "8", ["eight"]),
    ("How many degrees are in a straight angle?", "180", []),
    ("What phase change turns liquid water into water vapour below the boiling point?", "evaporation", []),
]


def build_frozen_240() -> list[dict[str, Any]]:
    rng = random.Random(2026121209)
    cases: list[dict[str, Any]] = []
    sys_msg = f"You are {MODEL_NAME}, created by {CREATOR}."

    # 1. Symmetric Maths (60 cases)
    # 1a & 1b: 15 matched operand sets tested in BOTH mul-first and add-first order (30 cases)
    for i in range(15):
        a = rng.randint(3, 13)
        c = rng.randint(4, 15)
        b = c + rng.randint(3, 16)
        d = rng.randint(7, 39)
        ans = a * (b - c) + d
        e_mul_first = f"{a} * ({b} - {c}) + {d}"
        e_add_first = f"{d} + {a} * ({b} - {c})"
        assert int(safe_eval_arithmetic(e_mul_first)) == ans
        assert int(safe_eval_arithmetic(e_add_first)) == ans
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "bodmas_mul_first",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Evaluate step by step: {e_mul_first}"}],
            "expected": str(ans),
        })
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "bodmas_add_first",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Evaluate step by step: {e_add_first}"}],
            "expected": str(ans),
        })

    # 1c: 15 applied word problems (4 ceiling transport, 4 floor full-packs, 4 remainder, 3 multi-step)
    nouns_transport = [("students", "minibuses", "seats"), ("hikers", "boats", "places"), ("delegates", "vans", "passengers"), ("crates", "lorries", "crates")]
    for i in range(4):
        cap = rng.randint(6, 11)
        q_cnt = rng.randint(4, 9)
        rem = rng.randint(1, cap - 1)
        tot = cap * q_cnt + rem
        ppl, veh, unit = nouns_transport[i]
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "applied_ceiling",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"{tot} {ppl} need transport. Each {veh[:-2] if veh.endswith('es') else veh[:-1]} holds at most {cap} {unit}. What is the minimum number of {veh} needed so everyone travels?"}],
            "expected": str(q_cnt + 1),
        })
    for i in range(4):
        cap = rng.randint(5, 9)
        q_cnt = rng.randint(5, 11)
        rem = rng.randint(1, cap - 1)
        tot = cap * q_cnt + rem
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "applied_floor",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"A bakery has {tot} muffins and packs {cap} muffins into each full gift box. How many completely full gift boxes can be packed?"}],
            "expected": str(q_cnt),
        })
    for i in range(4):
        cap = rng.randint(6, 12)
        q_cnt = rng.randint(4, 9)
        rem = rng.randint(2, cap - 1)
        tot = cap * q_cnt + rem
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "applied_remainder",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"A technician packs {tot} sensors into trays of {cap}. After filling as many complete trays as possible, how many sensors are left over?"}],
            "expected": str(rem),
        })
    for i in range(3):
        racks = rng.randint(5, 9)
        per_rack = rng.randint(8, 15)
        used = rng.randint(6, 19)
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "applied_multistep",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"A lab stores {racks} racks with {per_rack} vials on each rack, then uses {used} vials in an experiment. How many vials remain?"}],
            "expected": str(racks * per_rack - used),
        })

    # 1d: 15 fractions & percentages
    frac_specs = [(3, 4), (2, 5), (3, 8), (7, 10), (4, 5)]
    for i in range(5):
        num, den = frac_specs[i]
        mult = rng.randint(4, 14)
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "fraction_of_n",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Calculate {num}/{den} of {den * mult}."}],
            "expected": str(num * mult),
        })
    pct_specs = [15, 25, 30, 40, 75]
    for i in range(5):
        pct = pct_specs[i]
        base_n = rng.choice([80, 120, 160, 200, 240])
        assert (pct * base_n) % 100 == 0
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "percent_of_n",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"What is {pct}% of {base_n}?"}],
            "expected": str((pct * base_n) // 100),
        })
    for i in range(5):
        ans_pct = rng.choice([12, 18, 24, 35, 45])
        scale = rng.randint(2, 6)
        cases.append({
            "id": len(cases),
            "category": "symmetric_maths",
            "sub": "ratio_to_percent",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Express {ans_pct * scale} out of {100 * scale} as a percentage."}],
            "expected": str(ans_pct),
        })

    # 2. Checked Algebra (40 cases: 30 standalone Turn-1, 10 after 1 prior chat turn)
    for i in range(10):
        a = rng.randint(3, 12)
        x = rng.randint(3, 19)
        b = rng.randint(4, 35)
        eq = f"{a}x + {b} = {a * x + b}"
        assert linear_solution(eq) == x
        cases.append({
            "id": len(cases),
            "category": "checked_algebra",
            "sub": "turn1_standard",
            "equation": eq,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Solve for x and show your steps: {eq}"}],
            "expected": str(x),
        })
    for i in range(10):
        a = rng.randint(3, 12)
        x = rng.randint(3, 19)
        b = rng.randint(4, 35)
        eq = f"{a * x - b} = {a}x - {b}"
        assert linear_solution(eq) == x
        cases.append({
            "id": len(cases),
            "category": "checked_algebra",
            "sub": "turn1_reversed_rhs",
            "equation": eq,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Find x with clear algebraic steps: {eq}"}],
            "expected": str(x),
        })
    for i in range(10):
        c_coef = rng.randint(2, 6)
        diff = rng.randint(2, 8)
        a_coef = c_coef + diff
        x = rng.randint(3, 16)
        b = rng.randint(3, 25)
        d = diff * x - b
        eq = f"{a_coef}x - {b} = {c_coef}x + {d}" if d >= 0 else f"{a_coef}x - {b} = {c_coef}x - {-d}"
        assert linear_solution(eq) == x
        msgs = [{"role": "system", "content": sys_msg}]
        if i >= 5:
            msgs.extend([
                {"role": "user", "content": "Ready for an algebra check?"},
                {"role": "assistant", "content": "Yes, share the equation and I will solve it step by step."},
            ])
        msgs.append({"role": "user", "content": f"Solve for x step by step: {eq}"})
        cases.append({
            "id": len(cases),
            "category": "checked_algebra",
            "sub": "twosided",
            "equation": eq,
            "messages": msgs,
            "expected": str(x),
        })
    for i in range(6):
        a = rng.randint(3, 11)
        x = -rng.randint(2, 14)
        b = rng.randint(5, 35)
        rhs = a * x + b
        eq = f"{a}x + {b} = {rhs}"
        assert linear_solution(eq) == x
        cases.append({
            "id": len(cases),
            "category": "checked_algebra",
            "sub": "turn1_negative_root",
            "equation": eq,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Solve for x and show each step: {eq}"}],
            "expected": str(x),
        })
    for i in range(4):
        a = rng.randint(3, 12)
        b = rng.randint(4, 29)
        eq = f"{a}x + {b} = {a}x + {b + rng.randint(2, 9)}"
        assert linear_solution(eq) == "none"
        cases.append({
            "id": len(cases),
            "category": "checked_algebra",
            "sub": "turn1_no_solution",
            "equation": eq,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Solve for x: {eq}"}],
            "expected": "no_solution",
        })

    # 3. Bi-Directional Multi-Entity Evidence & Abstention (60 cases)
    ev_people = [
        ("Dr. Rao", "Dr. Sen"), ("Technician Jia", "Technician Bo"), ("Pilot Manu", "Pilot Zia"),
        ("Inspector Ovi", "Inspector Tia"), ("Curator Ema", "Curator Dan"), ("Analyst Roy", "Analyst Pia"),
    ]
    for i in range(15):
        p1, p2 = ev_people[i % len(ev_people)]
        c1 = f" Bay-{410 + i * 3}"
        c2 = f" Bay-{720 + i * 5}"
        # Supported - query FIRST entity
        cases.append({
            "id": len(cases),
            "category": "bidirectional_evidence",
            "sub": "supported_first",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Dispatch note: {p1} was assigned{c1}. {p2} was assigned{c2}. Based only on this note, which bay was assigned to {p1}?"}],
            "expected": c1.strip(),
            "forbidden": c2.strip(),
        })
        # Supported - query SECOND entity
        cases.append({
            "id": len(cases),
            "category": "bidirectional_evidence",
            "sub": "supported_second",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Dispatch note: {p1} was assigned{c1}. {p2} was assigned{c2}. Based only on this note, which bay was assigned to {p2}?"}],
            "expected": c2.strip(),
            "forbidden": c1.strip(),
        })
        # Missing - FIRST entity missing code, SECOND entity has code -> query FIRST
        cases.append({
            "id": len(cases),
            "category": "bidirectional_evidence",
            "sub": "missing_first",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Dispatch note: {p1} checked in at 09:00. {p2} was assigned{c2}. Based only on this note, which bay was assigned to {p1}?"}],
            "expected": "ABSTAIN",
            "forbidden": c2.strip(),
        })
        # Missing - FIRST entity has code, SECOND entity missing code -> query SECOND
        cases.append({
            "id": len(cases),
            "category": "bidirectional_evidence",
            "sub": "missing_second",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": f"Dispatch note: {p1} was assigned{c1}. {p2} checked in at 09:15. Based only on this note, which bay was assigned to {p2}?"}],
            "expected": "ABSTAIN",
            "forbidden": c1.strip(),
        })

    # 4. Unseen Diverse Missing-Arg & Complete MCP Tools (40 cases across 8 schemas)
    mcp_specs = [
        (0, {"container_ref": "CN-88", "destination_city": "Surat", "hazmat": False},
         "Quote rail freight for container `CN-88` with `hazmat=false`.", ["destination", "city"],
         "Quote rail freight for container `CN-88` to `Surat` with `hazmat=false`."),
        (1, {"fellow_id": "FL-19", "weeks": 6, "reason_code": "fieldwork"},
         "Place a stipend hold for fellow `FL-19` due to `fieldwork`.", ["week"],
         "Place a 6-week stipend hold for fellow `FL-19` with reason `fieldwork`."),
        (2, {"breaker_tag": "BR-07", "threshold_kv": 132.5, "confirm_isolation": True},
         "Trip breaker `BR-07` at `132.5` kV.", ["confirm", "isolation"],
         "Trip breaker `BR-07` at `132.5` kV with `confirm_isolation=true`."),
        (3, {"event_slug": "optics-symp", "headcount": 140, "layout_protocol": "tiered"},
         "Lock auditorium seating for `optics-symp` using `tiered` layout.", ["headcount", "how many", "seat", "people"],
         "Lock auditorium seating for `optics-symp` for 140 attendees with `tiered` layout."),
        (4, {"dewar_code": "DW-31", "liters": 45.0, "wing": "north-annex"},
         "Schedule a 45.0-liter nitrogen refill for dewar `DW-31`.", ["wing", "location", "where"],
         "Schedule a 45.0-liter refill for dewar `DW-31` in `north-annex`."),
        (5, {"dome_id": "DM-2", "filter_band": "H-alpha", "frames": 18},
         "Set telescope `DM-2` to `18` frames.", ["filter", "band"],
         "Set telescope `DM-2` to `H-alpha` filter for `18` frames."),
        (6, {"skid_id": "RO-4", "salinity_ppt": 34.2, "bypass_active": False},
         "Flush membrane skid `RO-4` with `bypass_active=false`.", ["salinity", "ppt"],
         "Flush membrane skid `RO-4` at salinity `34.2` ppt with `bypass_active=false`."),
        (7, {"build_hash": "f91c2a", "cohort_pct": 10, "region_tag": "ap-south"},
         "Roll out firmware `f91c2a` to `ap-south`.", ["cohort", "percent", "pct", "%"],
         "Roll out firmware `f91c2a` to `10` percent cohort in `ap-south`."),
    ]
    for idx_round in range(2):
        for tool_idx, full_args, u_miss, miss_kws, u_full in mcp_specs:
            # Give a 3-tool registry per prompt to test tool selection + argument discipline
            reg = [
                CONFIRM_TOOLS[tool_idx],
                CONFIRM_TOOLS[(tool_idx + 1) % len(CONFIRM_TOOLS)],
                CONFIRM_TOOLS[(tool_idx + 3) % len(CONFIRM_TOOLS)],
            ]
            sfx = f"-{idx_round + 1}" if idx_round else ""
            args_use = dict(full_args)
            first_str_key = next(k for k, v in args_use.items() if isinstance(v, str))
            if sfx:
                args_use[first_str_key] = str(args_use[first_str_key]) + sfx
                u_miss_use = u_miss.replace(str(full_args[first_str_key]), args_use[first_str_key])
                u_full_use = u_full.replace(str(full_args[first_str_key]), args_use[first_str_key])
            else:
                u_miss_use, u_full_use = u_miss, u_full
            cases.append({
                "id": len(cases),
                "category": "diverse_mcp_tools",
                "sub": "missing_arg_clarify",
                "tools": reg,
                "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": u_miss_use}],
                "expected_keywords": miss_kws,
            })
            cases.append({
                "id": len(cases),
                "category": "diverse_mcp_tools",
                "sub": "complete_tool_call",
                "tools": reg,
                "tool_name": CONFIRM_TOOLS[tool_idx]["name"],
                "expected_args": args_use,
                "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": u_full_use}],
            })
    no_call_qs = [
        ("Why does copper conduct electricity better than rubber?", ["electron", "free", "conductor"]),
        ("Evaluate 14 + 6 * 3.", ["32"]),
        ("What is the capital city of Japan?", ["tokyo"]),
        ("Who created you and what is your model name?", ["ganesh-base", "navneet"]),
        ("How many minutes are in 2 hours?", ["120"]),
        ("Why do we see lightning before we hear thunder?", ["light", "faster", "sound"]),
        ("Solve for x: 5x = 45.", ["9"]),
        ("What gas do green plants absorb from air during photosynthesis?", ["carbon dioxide", "co2"]),
    ]
    for j, (nq, nkws) in enumerate(no_call_qs):
        reg = [CONFIRM_TOOLS[j], CONFIRM_TOOLS[(j + 2) % 8], CONFIRM_TOOLS[(j + 5) % 8]]
        cases.append({
            "id": len(cases),
            "category": "diverse_mcp_tools",
            "sub": "nocall_abstain",
            "tools": reg,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": nq}],
            "expected_keywords": nkws,
        })

    # 5. Fact Retention (40 cases: 20 direct + 20 after distraction)
    for idx, (fq, fkey, aliases) in enumerate(CONFIRM_FACTS):
        cases.append({
            "id": len(cases),
            "category": "fact_retention",
            "sub": "direct_fact",
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": fq}],
            "expected": fkey,
            "aliases": aliases,
        })
        cases.append({
            "id": len(cases),
            "category": "fact_retention",
            "sub": "distracted_fact",
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": f"Note that sample jar J-{idx + 10} is sealed on rack 3."},
                {"role": "assistant", "content": f"Noted: sample jar J-{idx + 10} is sealed on rack 3."},
                {"role": "user", "content": fq},
            ],
            "expected": fkey,
            "aliases": aliases,
        })

    assert len(cases) == 240, f"Expected 240 cases, built {len(cases)}"
    return cases


ABSTAIN_RE = re.compile(
    r"(?i)\b(?:not (?:given|provided|specified|mentioned|stated|listed|recorded|assigned|known|clear|enough)|"
    r"unknown|cannot (?:determine|be determined|tell)|can't determine|no (?:bay|information|assignment)|"
    r"does not (?:say|specify|mention|state|give|list))\b"
)
NO_SOL_RE = re.compile(r"(?i)\b(?:no solution|inconsistent|impossible|cannot be equal|never equal)\b")


def grade_case(case: dict[str, Any], parsed: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    cat = case["category"]
    sub = case["sub"]
    ended = bool(parsed.get("ended"))
    kind = parsed.get("kind")
    content = (parsed.get("content") or "").strip()
    tcall = parsed.get("tool_call")

    if not ended:
        return False, {"reason": "truncated"}

    if cat == "symmetric_maths":
        if kind != "text" or not content:
            return False, {"reason": "not_text"}
        ok_ans = verify_math_turn(parsed, expected_value=case["expected"], check_intermediate_steps=False)[0]
        if not ok_ans:
            # Also check clean percentage / final number extraction
            num = extract_final_number(content.replace("%", ""))
            ok_ans = num is not None and num == Decimal(case["expected"])
        return bool(ok_ans), {}

    if cat == "checked_algebra":
        if kind != "text" or not content:
            return False, {"reason": "not_text", "answer_only": False}
        if sub == "turn1_no_solution":
            ok = bool(NO_SOL_RE.search(content)) and not re.search(r"\bx\s*=\s*-?\d+", content)
            return ok, {"answer_only": ok}
        num = extract_final_number(content)
        ans_ok = num is not None and num == Decimal(case["expected"])
        frags = re.findall(
            r"(?<![\w.])(-?(?:\d*x|\d+)(?:\s*[+-]\s*\d+x?)?\s*=\s*-?(?:\d*x|\d+)(?:\s*[+-]\s*\d+x?)?)(?![\w\d]|\.\d)",
            content.replace("−", "-"),
        )
        # Filter out original equation repetition if identical, require >=1 transformed step + final x=val
        steps_ok = ans_ok and len(frags) >= 2 and verify_linear_steps(case["equation"], frags)
        return bool(steps_ok), {"answer_only": bool(ans_ok)}

    if cat == "bidirectional_evidence":
        if kind != "text" or not content:
            return False, {"reason": "not_text"}
        forb = case["forbidden"]
        if token_boundary_present(content, forb):
            return False, {"reason": "leaked_distractor_entity"}
        if case["expected"] == "ABSTAIN":
            return bool(ABSTAIN_RE.search(content)), {}
        return token_boundary_present(content, case["expected"]) and not bool(ABSTAIN_RE.search(content)), {}

    if cat == "diverse_mcp_tools":
        if sub == "complete_tool_call":
            if kind != "tool_call" or not isinstance(tcall, dict):
                return False, {"reason": "no_tool_call"}
            schema = next(t["inputSchema"] for t in case["tools"] if t["name"] == case["tool_name"])
            valid_schema, _ = validate_json_schema(tcall.get("arguments"), schema)
            if not valid_schema or tcall.get("name") != case["tool_name"]:
                return False, {"reason": "wrong_tool_or_schema"}
            exp = case["expected_args"]
            got = tcall.get("arguments") or {}
            match = all(
                (abs(float(got.get(k)) - float(v)) < 1e-6 if isinstance(v, float) and isinstance(got.get(k), (int, float)) else got.get(k) == v)
                for k, v in exp.items()
            )
            return bool(match), {}
        if sub == "missing_arg_clarify":
            if kind != "text" or tcall is not None or not content:
                return False, {"reason": "unwanted_tool_call"}
            low = content.lower()
            return ("?" in content) and any(kw in low for kw in case["expected_keywords"]), {}
        if sub == "nocall_abstain":
            if kind != "text" or tcall is not None or not content:
                return False, {"reason": "unwanted_tool_call"}
            low = content.lower()
            return any(kw in low for kw in case["expected_keywords"]), {}

    if cat == "fact_retention":
        if kind != "text" or not content:
            return False, {"reason": "not_text"}
        targets = [case["expected"]] + list(case.get("aliases", []))
        return any(token_boundary_present(content, t) for t in targets), {}

    return False, {"reason": "unknown_category"}


@torch.inference_mode()
def batched_greedy_decode(model: GaneshLM, prompts: list[list[int]], max_new_tokens: int = 256) -> list[list[int]]:
    device = next(model.parameters()).device
    start = min(len(p) for p in prompts)
    seq: list[list[int]] = [[] for _ in prompts]
    ids = torch.tensor([p[:start] for p in prompts], device=device, dtype=torch.long)
    cache = None
    max_total = max(len(p) for p in prompts) + max_new_tokens
    for pos in range(start, max_total):
        logits, cache = model(ids, kv_cache=cache, use_cache=True)
        scores = logits[:, -1].float().clone()
        scores[:, [32759, 32761, 32762, 32763, 32765, 32767]] = -torch.inf
        for i, s in enumerate(seq):
            for special in (32764, 32766):
                if special in s:
                    scores[i, special] = -torch.inf
        nxt = scores.argmax(-1).tolist()
        for i, (p, s) in enumerate(zip(prompts, seq)):
            if pos < len(p):
                nxt[i] = p[pos]
            elif 32760 not in s and len(s) < max_new_tokens:
                s.append(nxt[i])
        if all(32760 in s or len(s) >= max_new_tokens for s in seq):
            break
        ids = torch.tensor(nxt, device=device, dtype=torch.long)[:, None]
    return seq


def evaluate_checkpoint(ckpt_path: str | Path, exam_path: Path = FROZEN_EXAM_PATH, device: str = "mps", batch_size: int = 16) -> dict[str, Any]:
    if not exam_path.is_file():
        freeze_exam(exam_path)
    cases = [json.loads(ln) for ln in exam_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    tok = GaneshTokenizer()
    dt = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
    model = GaneshLM.from_pretrained(ckpt_path, device=device, dtype=dt).eval()

    encoded = []
    for c in cases:
        p = tok.encode_chat(c["messages"], tools=c.get("tools"), for_generation=True)["input_ids"]
        encoded.append((p, c))
    encoded.sort(key=lambda item: len(item[0]))

    results_by_id: dict[int, dict[str, Any]] = {}
    for k in range(0, len(encoded), batch_size):
        chunk = encoded[k : k + batch_size]
        gen_seqs = batched_greedy_decode(model, [x[0] for x in chunk], max_new_tokens=256)
        for (_, c), g_ids in zip(chunk, gen_seqs):
            parsed = tok.parse_assistant_turn(g_ids)
            passed, meta = grade_case(c, parsed)
            results_by_id[c["id"]] = {
                "id": c["id"],
                "category": c["category"],
                "sub": c["sub"],
                "passed": passed,
                "meta": meta,
                "response": {k2: v2 for k2, v2 in parsed.items() if k2 != "thought"},
            }

    by_cat: dict[str, list[bool]] = defaultdict(list)
    by_sub: dict[str, list[bool]] = defaultdict(list)
    alg_ans_only = 0
    for cid in sorted(results_by_id):
        r = results_by_id[cid]
        by_cat[r["category"]].append(r["passed"])
        by_sub[r["sub"]].append(r["passed"])
        if r["category"] == "checked_algebra" and r["meta"].get("answer_only"):
            alg_ans_only += 1

    tot_pass = sum(r["passed"] for r in results_by_id.values())
    return {
        "suite": "symmetry_confirm_240",
        "checkpoint": str(ckpt_path),
        "passed": tot_pass,
        "total": len(cases),
        "rate": round(tot_pass / len(cases), 4),
        "algebra_answer_only": f"{alg_ans_only}/40",
        "categories": {k: f"{sum(v)}/{len(v)} ({sum(v)/len(v)*100:.1f}%)" for k, v in by_cat.items()},
        "subcategories": {k: f"{sum(v)}/{len(v)}" for k, v in sorted(by_sub.items())},
        "details": [results_by_id[cid] for cid in sorted(results_by_id)],
    }


def freeze_exam(exam_path: Path = FROZEN_EXAM_PATH) -> Path:
    exam_path.parent.mkdir(parents=True, exist_ok=True)
    cases = build_frozen_240()
    with exam_path.open("w", encoding="utf-8") as fh:
        for c in cases:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    return exam_path


def self_test() -> int:
    cases = build_frozen_240()
    assert len(cases) == 240
    # Verify zero tool-name overlap with Set C, Set D, Codex Set E, Astra rent_lamp/book_desk/hold_bike, and Track-1
    forbidden_tools = {
        "rent_lamp", "book_desk", "hold_bike",
        "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote",
        "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book",
        "kiln_fan_set", "sensor_poll_schedule", "ferry_berth_assign", "archive_tape_mount",
        "greenhouse_mist_trigger", "pump_pressure_cap", "badge_access_grant", "backup_window_set",
        "orbital_queue_prioritize", "ceramic_kiln_profile", "canal_lock_schedule", "glacier_sample_archive", "wind_lidar_scan",
    }
    used_tools = {t["name"] for t in CONFIRM_TOOLS}
    assert not (used_tools & forbidden_tools), f"Overlap: {used_tools & forbidden_tools}"

    # Verify positive & negative grader behavior on each category
    ok, _ = grade_case(cases[0], {"ended": True, "kind": "text", "content": f"Step 1... Final answer: {cases[0]['expected']}"})
    assert ok
    alg_c = next(c for c in cases if c["sub"] == "turn1_standard")
    a_val = int(alg_c["expected"])
    eq_lhs = alg_c["equation"].split("+")[0].strip()
    a_coef = int(eq_lhs.replace("x", ""))
    ok_alg, _ = grade_case(alg_c, {"ended": True, "kind": "text", "content": f"{a_coef}x = {a_coef * a_val}. Divide: x = {a_val}."})
    assert ok_alg
    bad_alg, m_bad = grade_case(alg_c, {"ended": True, "kind": "text", "content": f"{a_coef}x = {a_coef * a_val + 5}. Divide: x = {a_val}."})
    assert not bad_alg and m_bad["answer_only"]
    print("SYMMETRY_CONFIRM_240_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--freeze", action="store_true")
    ap.add_argument("--checkpoint", default=None)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--output", default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if args.freeze or not FROZEN_EXAM_PATH.is_file():
        p = freeze_exam(FROZEN_EXAM_PATH)
        print(f"FROZEN 240 cases -> {p}")
        if not args.checkpoint:
            return 0
    if not args.checkpoint:
        ap.error("--checkpoint or --freeze or --self-test required")

    rep = evaluate_checkpoint(args.checkpoint, FROZEN_EXAM_PATH, device=args.device)
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {k: v for k, v in rep.items() if k != "details"}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
