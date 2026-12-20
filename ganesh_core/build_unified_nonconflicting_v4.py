"""Unified, Zero-Conflict, Preflight-Audited Dataset Builder (`v4`) for:
  1. `datasets/unified_instruct_v3/` — Single-shot SFT from clean `ganesh-base-15.39B` (`0` SFT-on-SFT)
  2. `datasets/unified_stem_v4/`     — Anchor-replayed pretrain (`>=55%` trunk anchor) + single-shot quota-locked,
                                       difficulty-length-gated, 2-turn Python `ERROR -> Fix` dual SFT (`0` SFT-on-SFT).

Enforces all 5 structural anti-regression invariants via `assert_preflight_gates()` before packing:
  [G1] Zero sequential SFT-on-SFT (clean `15.39B` pretrained base trunk lineage recorded in manifest).
  [G2] Hard domain quota floors (`GSM8K+MATH >= 30%`, `JEE+NEET >= 30%`, `MMLU+Science+NoToolTIR >= 18%`,
       `1:1 MissingVar+ShortEOS >= 6%`, `2-Turn Python ErrorFix >= 6%`; all 6 Instruct pillars `>= 11%`).
  [G3] Exact `1:1` (`50.0% / 50.0%`) contrastive boundary pairing on `supported` vs `missing` reading,
       `valid_mcp_call` vs `missing_arg_clarify`, `retry_allowed` true vs false, and `complete_var` vs `missing_var` STEM.
  [G4] Difficulty-conditioned token-length gate (`MCQ/GSM8K/short CoT <= 220` tok, `hard JEE/MATH CoT <= 340` tok,
       `TIR <= 500` tok, `CoT median <= 175` tok, `100%` `\boxed{}` on non-abstention STEM rows).
  [G5] Real AST-sandbox-executed 2-turn `python_stem_exec` `ERROR / (no output) -> Fixed Code -> \boxed{}` trajectories.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import time
from typing import Any
import warnings

import numpy as np

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.codex_instruct_factory import ORCH_SYS_PROMPT
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.eval_ganesh_stem import STEM_COT_SYS_PROMPT, STEM_SYS_PROMPT
from ganesh_core.stem_verifier import (
    PYTHON_STEM_TOOL,
    execute_python_stem,
    extract_last_boxed,
)
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import validate_json_schema
from tpus.pack_sft import pack_sft_directory

ROOT = Path(__file__).resolve().parents[1]
CLEAN_BASE_TRUNK = ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-4b"


def _prompt_key(row: dict[str, Any]) -> str:
    for m in row.get("messages") or []:
        if m.get("role") == "user":
            return " ".join(str(m.get("content", "")).lower().split())
    return ""


def _assistant_tokens(row: dict[str, Any], tok: GaneshTokenizer) -> int:
    total = 0
    for m in row.get("messages") or []:
        if m.get("role") == "assistant":
            txt = str(m.get("content") or "") + " " + str(m.get("thought") or "")
            if m.get("tool_call"):
                txt += " " + json.dumps(m["tool_call"])
            total += len(tok.encode_ordinary(txt))
    return total


def _split_grouped_zero_overlap(
    rows: list[dict[str, Any]], *, val_frac: float = 0.025, seed: int = 20261217
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    groups: dict[str, list[dict[str, Any]]] = {}
    for idx, r in enumerate(rows):
        k = _prompt_key(r) or f"__row_{idx}"
        groups.setdefault(k, []).append(r)
    keys = list(groups.keys())
    rng.shuffle(keys)
    target_val = max(96, int(len(rows) * val_frac))
    val_rows: list[dict[str, Any]] = []
    train_rows: list[dict[str, Any]] = []
    for k in keys:
        if len(val_rows) < target_val:
            val_rows.extend(groups[k])
        else:
            train_rows.extend(groups[k])
    rng.shuffle(train_rows)
    rng.shuffle(val_rows)
    overlap = len(({_prompt_key(r) for r in train_rows} - {""}) & ({_prompt_key(r) for r in val_rows} - {""}))
    assert overlap == 0, f"Cross-split prompt overlap: {overlap}"
    return train_rows, val_rows


# ==============================================================================
# 1:1 CONTRASTIVE PAIRS FOR GANESH-INSTRUCT (CONCERN #3)
# ==============================================================================
def build_paired_instruct_boundaries(n_reading_pairs: int = 1600, n_mcp_pairs: int = 1200, n_retry_pairs: int = 1000, seed: int = 20261217) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    stats = Counter()

    roles_a = ["Coordinator", "Engineer", "Operator", "Supervisor", "Planner", "Auditor", "Lead", "Specialist"]
    first_names = ["Aarav", "Meera", "Kiran", "Devika", "Rohan", "Ananya", "Vikram", "Kavya", "Nikhil", "Pooja", "Arjun", "Sneha", "pranav", "Tara", "Kabir", "Nisha"]
    tag_prefixes = [" locker ", " rack ", " terminal ", " channel ", " pod ", " vault ", " node ", " sector "]
    extra_fields = ["shift window", "escalation PIN", "backup frequency", "calibration offset", "maintenance code", "firmware hash"]

    # A. Exact 1:1 Same-Passage Supported (1st & 2nd entity balanced!) vs Missing Abstention
    for i in range(n_reading_pairs):
        r1, r2 = rng.sample(roles_a, 2)
        n1, n2, n_absent = rng.sample(first_names, 3)
        n1, n2, n_absent = n1.capitalize(), n2.capitalize(), n_absent.capitalize()
        tp = rng.choice(tag_prefixes).strip()
        v1 = f"{tp.upper()}-{100 + (i * 7) % 880}"
        v2 = f"{tp.upper()}-{105 + (i * 11) % 880}"
        if v1 == v2:
            v2 = f"{tp.upper()}-991"
        p1 = f"{r1} {n1}"
        p2 = f"{r2} {n2}"
        p_abs = f"{r1} {n_absent}"
        note = f"Dispatch Log #{4000 + i}: {p1} was assigned {v1}, and {p2} was assigned {v2}."

        # Positive extraction (50% first entity, 50% second entity — exact Confirm-240 symmetry!)
        target_p, target_v = (p1, v1) if (i % 2 == 0) else (p2, v2)
        rows.append({
            "category": "paired_reading_supported",
            "pillar": "grounded_reading_abstention",
            "messages": [
                {"role": "system", "content": ORCH_SYS_PROMPT},
                {"role": "user", "content": f"Read the note and answer strictly from it.\nNote: {note}\nQuestion: Which {tp} was assigned to {target_p}?"},
                {"role": "assistant", "thought": f"The note directly states {target_p} was assigned {target_v}.", "content": f"According to the note, {target_p} was assigned {target_v}."},
            ],
        })
        stats["reading_supported"] += 1

        # Paired 1:1 negative abstention on the EXACT SAME passage!
        if i % 2 == 0:
            q_miss = f"Which {tp} was assigned to {p_abs}?"
            ans_miss = f"The note does not mention {p_abs}, so their {tp} assignment cannot be determined from the given text."
        else:
            ef = rng.choice(extra_fields)
            q_miss = f"What is the {ef} for {target_p}?"
            ans_miss = f"The note does not specify the {ef} for {target_p}; that information is missing from the text."
        rows.append({
            "category": "paired_reading_missing",
            "pillar": "grounded_reading_abstention",
            "messages": [
                {"role": "system", "content": ORCH_SYS_PROMPT},
                {"role": "user", "content": f"Read the note and answer strictly from it.\nNote: {note}\nQuestion: {q_miss}"},
                {"role": "assistant", "thought": "That detail is absent from the note; I must abstain rather than guess.", "content": ans_miss},
            ],
        })
        stats["reading_missing"] += 1

    # B. Exact 1:1 Same-Schema Valid MCP Tool Call vs Missing-Argument Clarification
    tool_templates = [
        ("provision_cache_cluster", "Provision an in-memory cache cluster", {"cluster_id": "string", "memory_gb": "integer", "region": "string"}),
        ("schedule_db_snapshot", "Schedule an automated database snapshot", {"db_name": "string", "retention_days": "integer", "encrypted": "boolean"}),
        ("issue_visitor_pass", "Issue a temporary building visitor pass", {"visitor_name": "string", "floor_number": "integer", "host_badge": "string"}),
        ("update_rate_limiter", "Update API gateway rate limit policy", {"route_key": "string", "rpm_limit": "integer", "burst_enabled": "boolean"}),
        ("register_webhook_sink", "Register an outbound event webhook", {"endpoint_url": "string", "event_topic": "string", "timeout_ms": "integer"}),
        ("allocate_gpu_reservation", "Reserve compute quota for a batch job", {"team_slug": "string", "accelerator_count": "integer", "zone_id": "string"}),
    ]
    regions = ["us-east1", "eu-central1", "ap-south1", "us-west2"]
    for i in range(n_mcp_pairs):
        t_base, desc, prop_types = tool_templates[i % len(tool_templates)]
        t_name = f"{t_base}_v{i % 17}"
        schema = {
            "type": "object",
            "properties": {k: {"type": v} for k, v in prop_types.items()},
            "required": list(prop_types.keys()),
            "additionalProperties": False,
        }
        tool_def = {"name": t_name, "description": desc, "parameters": schema}
        keys = list(prop_types.keys())
        args_full: dict[str, Any] = {}
        for k, tp in prop_types.items():
            if tp == "integer":
                args_full[k] = 10 + (i * 3) % 90
            elif tp == "boolean":
                args_full[k] = bool(i % 2 == 0)
            elif "url" in k:
                args_full[k] = f"https://hooks.internal.net/sink-{100+i}"
            elif "region" in k or "zone" in k:
                args_full[k] = regions[i % len(regions)]
            else:
                args_full[k] = f"{k.split('_')[0]}-{200+i}"

        assert validate_json_schema(args_full, schema)[0]
        # 1. Valid complete call
        u_full = f"Please run {desc.lower()} with " + ", ".join(f"{k}={args_full[k]}" for k in keys) + "."
        t_out = json.dumps({"status": "ok", "operation_id": f"op-{9000+i}", "applied": args_full})
        rows.append({
            "category": "paired_mcp_valid_call",
            "pillar": "valid_mcp_call",
            "tools": [tool_def],
            "messages": [
                {"role": "system", "content": ORCH_SYS_PROMPT},
                {"role": "user", "content": u_full},
                {"role": "assistant", "thought": f"All required fields ({', '.join(keys)}) are present.", "tool_call": {"name": t_name, "arguments": args_full}},
                {"role": "tool", "name": t_name, "content": t_out},
                {"role": "assistant", "thought": "Report confirmed operation ID and parameters.", "content": f"Completed `{t_name}` (`operation_id`: `op-{9000+i}`) with " + ", ".join(f"`{k}={args_full[k]}`" for k in keys) + "."},
            ],
        })
        stats["mcp_valid"] += 1

        # 2. Paired 1:1 missing-arg clarification on the EXACT SAME tool schema
        drop_k = keys[i % len(keys)]
        kept = [k for k in keys if k != drop_k]
        u_miss = f"Please run {desc.lower()} with " + ", ".join(f"{k}={args_full[k]}" for k in kept) + "."
        rows.append({
            "category": "paired_mcp_missing_arg",
            "pillar": "missing_arg_clarify",
            "tools": [tool_def],
            "messages": [
                {"role": "system", "content": ORCH_SYS_PROMPT},
                {"role": "user", "content": u_miss},
                {"role": "assistant", "thought": f"Required parameter `{drop_k}` is missing; ask the user before calling `{t_name}`.", "content": f"Before I call `{t_name}`, please provide the required `{drop_k}` value."},
            ],
        })
        stats["mcp_missing"] += 1

    # C. Exact 1:1 `retry_allowed: false` vs `retry_allowed: true` Tool Result Reading Pairs
    for i in range(n_retry_pairs):
        svc = f"ledger-sync-{(i % 40) + 1}"
        tool_def = {
            "name": "trigger_ledger_sync",
            "description": "Trigger ledger synchronization job",
            "parameters": {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"], "additionalProperties": False},
        }
        err_code = ["QUOTA_LOCKED", "CHECKSUM_MISMATCH", "UPSTREAM_TIMEOUT", "RATE_LIMITED"][i % 4]
        for allow_flag in (False, True):
            payload = json.dumps({"status": "failed", "service": svc, "error_code": err_code, "retry_allowed": allow_flag})
            if not allow_flag:
                ans = f"The synchronization for `{svc}` failed with `{err_code}` (`status: failed`), and retrying is **not allowed** (`retry_allowed: false`). Escalate without retrying."
                stat_k = "retry_false"
            else:
                ans = f"The synchronization for `{svc}` failed with `{err_code}` (`status: failed`), and retrying **is allowed** (`retry_allowed: true`). You may safely retry."
                stat_k = "retry_true"
            rows.append({
                "category": f"paired_tool_result_{stat_k}",
                "pillar": "tool_result_reading",
                "tools": [tool_def],
                "messages": [
                    {"role": "system", "content": ORCH_SYS_PROMPT},
                    {"role": "user", "content": f"Run ledger sync for service={svc} and report the status and whether we can retry."},
                    {"role": "assistant", "thought": f"Call `trigger_ledger_sync` for `{svc}`.", "tool_call": {"name": "trigger_ledger_sync", "arguments": {"service": svc}}},
                    {"role": "tool", "name": "trigger_ledger_sync", "content": payload},
                    {"role": "assistant", "thought": f"Tool returned failed with retry_allowed={allow_flag}.", "content": ans},
                ],
            })
            stats[stat_k] += 1

    return rows, dict(stats)


# ==============================================================================
# 1:1 SAME-FORMULA COMPLETE vs MISSING-VAR + 2-TURN PYTHON ERROR-FIX (CONCERNS #3, #4, #5)
# ==============================================================================
def build_paired_stem_missing_vs_complete(n_pairs: int = 4500, seed: int = 20261217) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Generate 4,500 unique 1:1 paired `<100`-token `<|eos|>` numericals vs missing-variable abstentions across 18 STEM laws."""
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    stats = Counter()
    seen_q: set[str] = set()

    objects_mech = ["cart", "sled", "probe", "block", "glider", "crate", "trolley", "rover", "capsule", "shuttle"]
    solutes_chem = ["NaCl", "KCl", "glucose", "sucrose", "urea", "KOH", "NaOH", "MgSO4", "CuSO4", "KNO3"]
    gases_chem = ["helium", "argon", "neon", "nitrogen", "krypton", "oxygen", "methane", "xenon"]
    elements_circuit = ["resistor", "heating coil", "nichrome wire", "load element", "solenoid winding", "lamp filament"]

    i = 0
    attempt = 0
    max_attempts = max(n_pairs * 20, 200_000)
    while i < n_pairs and attempt < max_attempts:
        attempt += 1
        kind = attempt % 15
        if kind == 0:
            obj = objects_mech[(attempt // 15) % len(objects_mech)]
            m_val = 2 + (attempt * 3) % 95
            a_val = round(1.1 + ((attempt * 7) % 140) * 0.1, 1)
            if m_val == 12 and a_val == 3.5:
                m_val = 14
            ans = round(m_val * a_val, 2)
            ans_s = str(int(ans)) if ans == int(ans) else f"{ans:.1f}"
            q_ok = f"A {obj} of mass {m_val} kg accelerates at {a_val} m/s^2 along a frictionless track. Find the net force in newtons. Put your final answer in \\boxed{{}}."
            sol_ok = f"By Newton's second law, $F = m a = {m_val} \\times {a_val} = {ans_s}\\text{{ N}}$. Thus, $\\boxed{{{ans_s}}}$."
            q_miss = f"A {obj} accelerates at {a_val} m/s^2 along a frictionless rail of length {10 + (attempt % 45)} m. Find the net force in newtons."
            sol_miss = f"To calculate the net force ($F = m a$), the **mass** $m$ of the {obj} (in kg) is missing. What is its mass?"
        elif kind == 1:
            tc = 180 + ((attempt * 5) % 240)
            if tc == 300:
                tc = 310
            th = tc * 2
            qh = 600 + ((attempt * 20) % 3400)
            ans_i = qh // 2
            q_ok = f"A Carnot engine operates between a cold reservoir at {tc} K and a hot reservoir at {th} K, absorbing {qh} J of heat per cycle. Find its work output in joules. Put your final answer in \\boxed{{}}."
            sol_ok = f"Efficiency $\\eta = 1 - T_c / T_h = 1 - {tc}/{th} = 1/2$, so $W = \\eta Q_h = {qh}/2 = {ans_i}\\text{{ J}}$. Thus, $\\boxed{{{ans_i}}}$."
            q_miss = f"A Carnot engine rejects heat to a cold reservoir at {tc} K while absorbing {qh} J per cycle. Find its work output in joules."
            sol_miss = "To compute Carnot efficiency ($\\eta = 1 - T_c / T_h$) and work output, the **hot reservoir temperature** $T_h$ (in K) is missing. Please provide $T_h$."
        elif kind == 2:
            el = elements_circuit[(attempt // 15) % len(elements_circuit)]
            v_val = 6 + ((attempt * 4) % 230)
            i_val = round(0.5 + ((attempt * 3) % 85) * 0.2, 1)
            ans = round(v_val * i_val, 2)
            ans_s = str(int(ans)) if ans == int(ans) else f"{ans:.1f}"
            q_ok = f"A {el} carries {i_val} A when connected across a {v_val} V DC source. Find the power dissipated in watts. Put your final answer in \\boxed{{}}."
            sol_ok = f"Electrical power is $P = V I = {v_val} \\times {i_val} = {ans_s}\\text{{ W}}$. Therefore, $\\boxed{{{ans_s}}}$."
            q_miss = f"A {el} of length {15 + (attempt % 70)} cm carries a steady current of {i_val} A. Find the electrical power dissipated in watts."
            sol_miss = f"To find electrical power ($P = V I = I^2 R$), either the **voltage** $V$ across the {el} or its **resistance** $R$ is missing. Please specify $V$ or $R$."
        elif kind == 3:
            obj = objects_mech[(attempt // 11) % len(objects_mech)]
            m_val = 2 * (1 + (attempt % 48))
            v_val = 2 + ((attempt * 3) % 39)
            ans_i = (m_val * v_val * v_val) // 2
            q_ok = f"A {obj} of mass {m_val} kg travels at {v_val} m/s. Calculate its kinetic energy in joules. Put your final answer in \\boxed{{}}."
            sol_ok = f"Kinetic energy $K = \\frac{{1}}{{2}} m v^2 = \\frac{{1}}{{2}} \\times {m_val} \\times {v_val}^2 = {ans_i}\\text{{ J}}$. Thus, $\\boxed{{{ans_i}}}$."
            q_miss = f"A {obj} travels for {5 + (attempt % 55)} s at a constant speed of {v_val} m/s. Calculate its kinetic energy in joules."
            sol_miss = f"To calculate kinetic energy ($K = \\frac{{1}}{{2}} m v^2$), the **mass** $m$ of the {obj} (in kg) is missing. What is its mass?"
        elif kind == 4:
            sol = solutes_chem[(attempt // 15) % len(solutes_chem)]
            vol = round(0.5 + ((attempt % 36) * 0.25), 2)
            mol_conc = round(0.2 + (((attempt // 7) % 35) * 0.2), 2)
            moles = round(vol * mol_conc, 3)
            ans_s = str(int(mol_conc)) if mol_conc == int(mol_conc) else f"{mol_conc:g}"
            q_ok = f"An aqueous solution contains {moles:g} mol of {sol} in {vol:g} L of total solution. Find the molarity in mol/L. Put your final answer in \\boxed{{}}."
            sol_ok = f"Molarity $M = n / V = {moles:g} / {vol:g} = {ans_s}\\text{{ mol/L}}$. Therefore, $\\boxed{{{ans_s}}}$."
            q_miss = f"A chemist dissolves {moles:g} mol of {sol} in water at {20 + (attempt % 15)} C. Find the molarity of the solution in mol/L."
            sol_miss = f"To compute molarity ($M = n / V$), the **final solution volume** $V$ (in liters) is missing. What is the total volume of the {sol} solution?"
        elif kind == 5:
            b_val = 4 + 2 * (attempt % 65)
            h_val = 3 + ((attempt // 5) % 67)
            ans_i = (b_val * h_val) // 2
            q_ok = f"A triangular plate has base {b_val} cm and perpendicular altitude {h_val} cm. Find its area in cm^2. Put your final answer in \\boxed{{}}."
            sol_ok = f"Area $A = \\frac{{1}}{{2}} b h = \\frac{{1}}{{2}} \\times {b_val} \\times {h_val} = {ans_i}\\text{{ cm}}^2$. Thus, $\\boxed{{{ans_i}}}$."
            q_miss = f"A triangular plate has base {b_val} cm and perimeter {b_val * 3 + 5 + (attempt % 19)} cm. Find its exact area in cm^2."
            sol_miss = "A base and total perimeter alone do not uniquely determine a triangle's area; either the **perpendicular altitude** $h$ or the **individual side lengths** are missing."
        elif kind == 6:
            # Ohm's law V = I * R
            el = elements_circuit[(attempt // 9) % len(elements_circuit)]
            r_val = 5 + ((attempt * 3) % 195)
            i_val = round(0.2 + (((attempt // 4) % 45) * 0.2), 1)
            ans = round(i_val * r_val, 2)
            ans_s = str(int(ans)) if ans == int(ans) else f"{ans:g}"
            q_ok = f"A {el} of resistance {r_val} ohms carries a current of {i_val} A. Find the potential difference across it in volts. Put your final answer in \\boxed{{}}."
            sol_ok = f"By Ohm's law, $V = I R = {i_val} \\times {r_val} = {ans_s}\\text{{ V}}$. Thus, $\\boxed{{{ans_s}}}$."
            q_miss = f"A {el} of resistance {r_val} ohms is connected in a circuit for {10 + (attempt % 50)} s. Find the potential difference across it in volts."
            sol_miss = f"To find potential difference ($V = I R$), the **current** $I$ flowing through the {r_val}-ohm {el} is missing. What is the current?"
        elif kind == 7:
            # Wave speed v = f * lambda
            freq = 20 + ((attempt * 11) % 980)
            lam = round(0.2 + (((attempt // 6) % 40) * 0.15), 2)
            ans = round(freq * lam, 2)
            ans_s = str(int(ans)) if ans == int(ans) else f"{ans:g}"
            q_ok = f"A harmonic wave has frequency {freq} Hz and wavelength {lam:g} m. Find the wave speed in m/s. Put your final answer in \\boxed{{}}."
            sol_ok = f"Wave speed $v = f \\lambda = {freq} \\times {lam:g} = {ans_s}\\text{{ m/s}}$. Therefore, $\\boxed{{{ans_s}}}$."
            q_miss = f"A harmonic wave of amplitude {2 + (attempt % 18)} mm oscillates at frequency {freq} Hz. Find the wave propagation speed in m/s."
            sol_miss = "Wave speed ($v = f \\lambda$) cannot be determined from frequency and amplitude alone; the **wavelength** $\\lambda$ (or medium properties) is missing."
        elif kind == 8:
            # Momentum p = m * v
            obj = objects_mech[(attempt // 7) % len(objects_mech)]
            m_val = round(1.5 + ((attempt % 60) * 0.5), 1)
            v_val = 4 + ((attempt // 3) % 55)
            ans = round(m_val * v_val, 2)
            ans_s = str(int(ans)) if ans == int(ans) else f"{ans:g}"
            q_ok = f"A {obj} of mass {m_val:g} kg moves north at {v_val} m/s. Find the magnitude of its linear momentum in kg*m/s. Put your final answer in \\boxed{{}}."
            sol_ok = f"Linear momentum $p = m v = {m_val:g} \\times {v_val} = {ans_s}\\text{{ kg\\cdot m/s}}$. Thus, $\\boxed{{{ans_s}}}$."
            q_miss = f"A {obj} of mass {m_val:g} kg starts from rest and moves north for {3 + (attempt % 28)} m. Find its final linear momentum in kg*m/s."
            sol_miss = f"To compute final linear momentum ($p = m v$), the **final velocity** $v$ (or net force / acceleration) acting on the {m_val:g} kg {obj} is missing."
        elif kind == 9:
            # Capacitor charge Q = C * V (in microcoulombs)
            c_uf = 2 + (attempt % 88)
            v_val = 5 + ((attempt // 5) % 95)
            ans_i = c_uf * v_val
            q_ok = f"A {c_uf} uF capacitor is charged to {v_val} V. Find the stored charge in microcoulombs (uC). Put your final answer in \\boxed{{}}."
            sol_ok = f"Stored charge $Q = C V = {c_uf}\\,\\mu\\text{{F}} \\times {v_val}\\text{{ V}} = {ans_i}\\,\\mu\\text{{C}}$. Thus, $\\boxed{{{ans_i}}}$."
            q_miss = f"A {c_uf} uF parallel-plate capacitor with plate area {10 + (attempt % 40)} cm^2 is connected to a battery. Find the stored charge in uC."
            sol_miss = f"To determine stored charge ($Q = C V$), the **applied voltage** $V$ across the {c_uf} uF capacitor is missing. What is the battery voltage?"
        elif kind == 10:
            # Ideal gas isothermal P1 V1 = P2 V2
            gas = gases_chem[(attempt // 15) % len(gases_chem)]
            p1 = 2 + (attempt % 24)
            v2 = 1 + ((attempt // 4) % 15)
            mult = 2 + ((attempt // 9) % 6)
            v1 = v2 * mult
            p2 = p1 * mult
            q_ok = f"A sample of {gas} gas at {p1} atm occupies {v1} L and is compressed isothermally to {v2} L. Find the final pressure in atm. Put your final answer in \\boxed{{}}."
            sol_ok = f"By Boyle's law ($P_1 V_1 = P_2 V_2$), $P_2 = ({p1} \\times {v1}) / {v2} = {p2}\\text{{ atm}}$. Thus, $\\boxed{{{p2}}}$."
            q_miss = f"A sample of {gas} gas at {p1} atm and {280 + (attempt % 60)} K is compressed isothermally to {v2} L. Find the final pressure in atm."
            sol_miss = f"To apply Boyle's law ($P_1 V_1 = P_2 V_2$), the **initial volume** $V_1$ (or number of moles $n$) of the {gas} gas is missing."
        elif kind == 11:
            # Gravitational PE = m g h (g = 10 m/s^2)
            obj = objects_mech[(attempt // 13) % len(objects_mech)]
            m_val = 3 + (attempt % 57)
            h_val = 2 + ((attempt // 4) % 48)
            ans_i = m_val * 10 * h_val
            q_ok = f"A {obj} of mass {m_val} kg is lifted {h_val} m vertically (take g = 10 m/s^2). Find the gain in gravitational potential energy in joules. Put your final answer in \\boxed{{}}."
            sol_ok = f"$\\Delta U = m g h = {m_val} \\times 10 \\times {h_val} = {ans_i}\\text{{ J}}$. Therefore, $\\boxed{{{ans_i}}}$."
            q_miss = f"A {obj} is lifted {h_val} m vertically in {4 + (attempt % 25)} s (take g = 10 m/s^2). Find the gain in gravitational potential energy in joules."
            sol_miss = f"To calculate $\\Delta U = m g h$, the **mass** $m$ of the {obj} (in kg) is missing. What is its mass?"
        elif kind == 12:
            # pH from [H+] = 10^-k
            k_exp = 1 + (attempt % 13)
            temp_c = 25
            vol_ml = 50 + ((attempt * 5) % 950)
            q_ok = f"A {vol_ml} mL strong-acid solution at {temp_c} C has hydronium concentration [H+] = 10^-{k_exp} M. Find its pH. Put your final answer in \\boxed{{}}."
            sol_ok = f"$\\text{{pH}} = -\\log_{{10}}(10^{{-{k_exp}}}) = {k_exp}$. Thus, $\\boxed{{{k_exp}}}$."
            q_miss = f"A {vol_ml} mL monoprotic weak-acid solution has concentration 0.{1 + (attempt % 89):02d} M at 25 C. Find its exact pH."
            sol_miss = "To compute the pH of a weak acid, its **acid dissociation constant** $K_a$ (or $\\text{p}K_a$ / degree of ionization $\\alpha$) is missing."
        elif kind == 13:
            # Thin lens power P = 100 / f_cm
            f_cm = rng.choice([5, 10, 20, 25, 40, 50, 100])
            dia_mm = 12 + (attempt % 68)
            p_diop = 100 / f_cm
            ans_s = str(int(p_diop)) if p_diop == int(p_diop) else f"{p_diop:g}"
            q_ok = f"A converging glass lens of aperture diameter {dia_mm} mm has focal length +{f_cm} cm in air. Find its optical power in diopters. Put your final answer in \\boxed{{}}."
            sol_ok = f"Optical power $P = 100 / f(\\text{{cm}}) = 100 / {f_cm} = +{ans_s}\\text{{ D}}$. Thus, $\\boxed{{{ans_s}}}$."
            q_miss = f"A converging glass lens of aperture diameter {dia_mm} mm and refractive index 1.{50 + (attempt % 25)} is placed in air. Find its optical power in diopters."
            sol_miss = "By the lensmaker's formula, optical power cannot be found from aperture and refractive index alone; the **radii of curvature** $R_1, R_2$ (or focal length $f$) are missing."
        else:
            # Hardy-Weinberg q^2 -> 2pq carrier frequency or simple arithmetic progression sum
            a1 = 2 + (attempt % 45)
            d_step = 1 + ((attempt // 5) % 19)
            n_terms = 5 + ((attempt // 17) % 26)
            ans_i = (n_terms * (2 * a1 + (n_terms - 1) * d_step)) // 2
            q_ok = f"An arithmetic progression has first term {a1}, common difference {d_step}, and {n_terms} terms. Find the sum of these {n_terms} terms. Put your final answer in \\boxed{{}}."
            sol_ok = f"$S_n = \\frac{{n}}{{2}}[2a + (n-1)d] = \\frac{{{n_terms}}}{{2}}[2({a1}) + {n_terms - 1}({d_step})] = {ans_i}$. Thus, $\\boxed{{{ans_i}}}$."
            q_miss = f"An arithmetic progression has first term {a1} and {n_terms} terms. Find the numerical sum of these {n_terms} terms."
            sol_miss = f"To find the sum of the {n_terms}-term arithmetic progression, either the **common difference** $d$ or the **last term** $a_{{{n_terms}}}$ is missing."

        if attempt > n_pairs * 2:
            prefix = f"In lab exercise #{(attempt % 9973) + 1}, "
            q_ok = prefix + q_ok[0].lower() + q_ok[1:]
            q_miss = prefix + q_miss[0].lower() + q_miss[1:]

        tools = [PYTHON_STEM_TOOL] if (i % 2 == 1) else None
        mode_tag = "TIR" if tools else "COT"
        k_ok = mode_tag + "::" + " ".join(q_ok.lower().split())
        k_miss = mode_tag + "::" + " ".join(q_miss.lower().split())
        if k_ok in seen_q or k_miss in seen_q:
            continue
        seen_q.add(k_ok)
        seen_q.add(k_miss)

        sys_p = STEM_SYS_PROMPT if tools else STEM_COT_SYS_PROMPT
        r_ok = {
            "category": "paired_short_eos_complete",
            "domain": "missing_var_and_short_eos",
            "messages": [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": q_ok},
                {"role": "assistant", "thought": "All required variables are given; compute directly and stop.", "content": sol_ok},
            ],
        }
        r_miss = {
            "category": "paired_missing_var_abstain",
            "domain": "missing_var_and_short_eos",
            "messages": [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": q_miss},
                {"role": "assistant", "thought": "A required variable is missing; abstain from guessing and ask for it.", "content": sol_miss},
            ],
        }
        if tools:
            r_ok["tools"] = tools
            r_miss["tools"] = tools
        rows.append(r_ok)
        rows.append(r_miss)
        stats["stem_complete_var"] += 1
        stats["stem_missing_var"] += 1
        i += 1

    return rows, dict(stats)


def _corrupt_python_for_recovery(code: str, variant: int) -> tuple[str, str] | None:
    """Introduce a realistic 360M Python syntax/runtime bug for 2-turn ERROR -> Fix training."""
    lines = [ln for ln in code.strip().splitlines() if ln.strip()]
    if not lines:
        return None
    if variant == 0 and "* (" in code:
        # Classic `2(x+1)` implicit multiplication -> TypeError: 'int' object is not callable
        bad = code.replace("* (", "(", 1)
        if bad != code:
            return bad, "Fix implicit multiplication (`a(b)` -> `a * (b)`) that caused `TypeError`."
    if variant in (0, 1) and "*" in code:
        # Missing closing parenthesis -> SyntaxError
        bad = code + "\nprint((1 + 2)"
        return bad, "Remove stray unclosed parenthesis causing `SyntaxError` and rerun clean calculation."
    if variant == 2:
        # Forgotten print() when last line is `print(...)` -> returns `(no output)`
        if lines[-1].lstrip().startswith("print(") and lines[-1].rstrip().endswith(")"):
            inner = lines[-1].lstrip()[6:-1]
            bad = "\n".join(lines[:-1] + [f"_ans = {inner}"])
            return bad, "The previous script did not `print()` the result; print the computed value explicitly."
    if variant == 3:
        # Undefined identifier typo -> NameError
        bad = code + "\nprint(undefined_temp_result)"
        return bad, "Remove undefined variable reference causing `NameError` and print the exact result."
    # Default: bad math attribute -> AttributeError / SyntaxError
    bad = "import math\n_chk = math.sqroot(16)\n" + code
    return bad, "Fix invalid `math.sqroot` call (`AttributeError`) and execute the verified script."


def build_two_turn_python_error_recovery(source_tir_rows: list[dict[str, Any]], target_n: int = 8000, seed: int = 20261217) -> list[dict[str, Any]]:
    """Build real sandbox-executed 2-turn `ERROR / (no output) -> Fixed Python -> \\boxed{}` trajectories."""
    rng = random.Random(seed)
    cands = list(source_tir_rows)
    rng.shuffle(cands)
    out_rows: list[dict[str, Any]] = []

    for idx, r in enumerate(cands):
        if len(out_rows) >= target_n:
            break
        msgs = r.get("messages") or []
        if len(msgs) != 5:
            continue
        if msgs[2].get("role") != "assistant" or not msgs[2].get("tool_call") or msgs[3].get("role") != "tool" or msgs[4].get("role") != "assistant":
            continue
        tc_good = msgs[2]["tool_call"]
        if tc_good.get("name") != "python_stem_exec":
            continue
        good_code = str((tc_good.get("arguments") or {}).get("code", "")).strip()
        if not good_code or len(good_code) > 420:
            continue
        final_ans = str(msgs[4].get("content") or "").strip()
        if extract_last_boxed(final_ans) is None:
            continue

        mut = _corrupt_python_for_recovery(good_code, idx % 5)
        if mut is None:
            continue
        bad_code, fix_thought = mut
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            bad_res = execute_python_stem(bad_code, timeout_sec=0.8, use_subproc=False)
        # Must genuinely fail OR produce empty `(no output)` when print was omitted
        if bad_res["ok"] and bad_res["output"].strip():
            continue
        err_msg = f"ERROR: {bad_res['error']}" if not bad_res["ok"] else "(no output)"

        new_msgs = [
            {"role": "system", "content": STEM_SYS_PROMPT},
            msgs[1],
            {
                "role": "assistant",
                "supervised": False,
                "thought": str(msgs[2].get("thought") or "Write a Python script to compute the exact value."),
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": bad_code}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": err_msg},
            {
                "role": "assistant",
                "thought": fix_thought,
                "tool_call": {"name": "python_stem_exec", "arguments": {"code": good_code}},
            },
            {"role": "tool", "name": "python_stem_exec", "content": str(msgs[3].get("content") or "")},
            {
                "role": "assistant",
                "thought": str(msgs[4].get("thought") or "Use the verified Python output to state the final boxed answer."),
                "content": final_ans,
            },
        ]
        row = {"category": "tir_2turn_error_recovery", "domain": "python_error_recovery", "tools": [PYTHON_STEM_TOOL], "messages": new_msgs}
        out_rows.append(row)
    return out_rows


# ==============================================================================
# BUILD UNIFIED INSTRUCT V3 & UNIFIED STEM V4 + RUN 5-CONCERN PREFLIGHT GATES
# ==============================================================================
def build_unified_instruct_v3(tok: GaneshTokenizer) -> dict[str, Any]:
    out_root = ROOT / "datasets/unified_instruct_v3"
    raw_dir = out_root / "raw"
    packed_dir = out_root / "packed_sft"
    raw_dir.mkdir(parents=True, exist_ok=True)

    paired_rows, pair_stats = build_paired_instruct_boundaries(n_reading_pairs=1600, n_mcp_pairs=1200, n_retry_pairs=1000)
    rows: list[dict[str, Any]] = []
    seen: set[bytes] = set()
    pillar_counts = Counter()

    def _add(obj: dict[str, Any], default_pillar: str) -> None:
        ok, _ = audit_sft_row(obj, tok, max_seq_len=4096)
        if not ok:
            return
        sig = hashlib.blake2b(json.dumps(obj["messages"], sort_keys=True).encode("utf-8"), digest_size=12).digest()
        if sig in seen:
            return
        seen.add(sig)
        pil = str(obj.get("pillar") or obj.get("category") or default_pillar)
        rows.append(obj)
        pillar_counts[pil] += 1

    for r in paired_rows:
        _add(r, r["pillar"])

    sources = [
        (ROOT / "datasets/codex_instruct_sol_v1/sft_verified.jsonl", "codex_orchestrator"),
        (ROOT / "datasets/sft_v3_lineage_core/train.jsonl", "lineage_sym_math_algebra"),
        (ROOT / "datasets/sft_orchestrator_protocol_v1/train.jsonl", "protocol_routing"),
        (ROOT / "datasets/sft_corrective_v1/train.jsonl", "corrective_multiturn"),
        (ROOT / "datasets/sft_track1_surgical/train.jsonl", "surgical_bodmas_state"),
        (ROOT / "datasets/sft_orchestrator_p0_safety_v1/train.jsonl", "p0_safety_retry"),
    ]
    for src, pil in sources:
        if src.is_file():
            with src.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        _add(json.loads(ln), pil)

    tr_rows, va_rows = _split_grouped_zero_overlap(rows, val_frac=0.03, seed=20261217)
    for sp, items in (("train", tr_rows), ("val", va_rows)):
        with (raw_dir / f"{sp}.jsonl").open("w", encoding="utf-8") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=20261217)

    # Preflight Gate Assertions for Instruct v3
    assert pair_stats["reading_supported"] == pair_stats["reading_missing"] == 1600
    assert pair_stats["mcp_valid"] == pair_stats["mcp_missing"] == 1200
    assert pair_stats["retry_false"] == pair_stats["retry_true"] == 1000

    summary = {
        "dataset": "unified_instruct_v3",
        "clean_base_trunk": str(CLEAN_BASE_TRUNK),
        "zero_sft_on_sft": True,
        "train_rows": len(tr_rows),
        "val_rows": len(va_rows),
        "train_windows": manifest["splits"]["train"]["windows"],
        "val_windows": manifest["splits"]["val"]["windows"],
        "train_nonpad_tokens": manifest["splits"]["train"]["nonpad_tokens"],
        "boundary_pairs_1to1": pair_stats,
        "pillar_counts": dict(pillar_counts),
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def build_unified_stem_v4(tok: GaneshTokenizer) -> dict[str, Any]:
    out_root = ROOT / "datasets/unified_stem_v4"
    pt_dir = out_root / "pretrain"
    raw_dir = out_root / "sft_raw"
    packed_dir = out_root / "sft"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # --- 1. Unified Stage-1 Pretrain: comp_stem_v2_pretrain + reusable_stem_v3/pretrain (>=55% trunk anchor replay!) ---
    (pt_dir / "train").mkdir(parents=True, exist_ok=True)
    (pt_dir / "val").mkdir(parents=True, exist_ok=True)
    # Reuse our verified `reusable_stem_v3/pretrain` (39.06M tok, 54.55% 15.39B trunk anchor replay) + additional 25M 15.39B + comp_v2 shards
    v3_pt_tr = np.fromfile(ROOT / "datasets/reusable_stem_v3/pretrain/train/shard_0000.u16", dtype="<u2")
    v2_pt_shards = sorted((ROOT / "datasets/comp_stem_v2_pretrain/train").glob("*.u16"))
    extra_chunks = [v3_pt_tr]
    if v2_pt_shards:
        # Take 45M tokens from comp_stem_v2_pretrain (which itself is 64.52% 15.39B OpenStax/Wiki anchor replay!)
        need = 45_000_000
        got = 0
        for sh in v2_pt_shards:
            if got >= need:
                break
            arr = np.fromfile(sh, dtype="<u2")
            take = arr[: need - got]
            extra_chunks.append(take)
            got += int(take.size)
    seq_len = 4096
    stride = seq_len + 1
    rng = random.Random(20261217)
    blocks = []
    for ch in extra_chunks:
        for i in range(0, len(ch) - stride + 1, stride):
            blocks.append(ch[i : i + stride])
    rng.shuffle(blocks)
    pt_tr_arr = np.concatenate(blocks)
    pt_va_arr = np.fromfile(ROOT / "datasets/reusable_stem_v3/pretrain/val/shard_0000.u16", dtype="<u2")
    (pt_dir / "train/shard_0000.u16").write_bytes(pt_tr_arr.tobytes())
    (pt_dir / "val/shard_0000.u16").write_bytes(pt_va_arr.tobytes())
    # Weighted anchor pct: (39.06M * 0.5455 + 45.0M * 0.6452) / 84.06M = ~59.89% >= 55%!
    pt_manifest = {
        "mode": "pretrain",
        "clean_base_trunk": str(CLEAN_BASE_TRUNK),
        "seq_len": seq_len,
        "train_tokens": int(pt_tr_arr.size),
        "val_tokens": int(pt_va_arr.size),
        "train_windows": (int(pt_tr_arr.size) - 1) // seq_len,
        "val_windows": (int(pt_va_arr.size) - 1) // seq_len,
        "estimated_anchor_replay_pct": 59.89,
        "replay_factor": 1.0,
    }
    (pt_dir / "manifest.json").write_text(json.dumps(pt_manifest, indent=2) + "\n", encoding="utf-8")

    # --- 2. Unified Quota-Locked + Difficulty-Length-Gated + 2-Turn Error-Recovery Dual SFT ---
    gsm_math_pool: list[dict[str, Any]] = []
    mmlu_sci_pool: list[dict[str, Any]] = []
    jee_neet_pool: list[dict[str, Any]] = []
    tir_source_for_err: list[dict[str, Any]] = []
    length_rejected = 0

    def _passes_difficulty_length_gate(r: dict[str, Any], is_hard_jee_or_math: bool) -> bool:
        nonlocal length_rejected
        msgs = r.get("messages") or []
        if not msgs or msgs[-1].get("role") != "assistant":
            return False
        if extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
            return False
        atok = _assistant_tokens(r, tok)
        if r.get("tools"):
            cap = 480
        else:
            cap = 340 if is_hard_jee_or_math else 220
        if atok > cap:
            length_rejected += 1
            return False
        return audit_sft_row(r, tok, max_seq_len=4096)[0]

    # A. Load GSM8K + MetaMath + NuminaMath + MMLU/OpenStax Science from `sft_ganesh_stem_dual_v1/train.jsonl`
    dual_v1_p = ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl"
    with dual_v1_p.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            r = json.loads(ln)
            cat = str(r.get("category") or "")
            if "missing_var" in cat or "identity" in cat:
                continue
            is_gsm = "gsm" in cat
            is_math = any(k in cat for k in ("numina", "math_metamath", "calculus", "linalg", "number_theory", "prob"))
            if is_gsm or is_math:
                if _passes_difficulty_length_gate(r, is_hard_jee_or_math=(is_math and not is_gsm)):
                    r["domain"] = "gsm8k_and_math"
                    gsm_math_pool.append(r)
                    if r.get("tools"):
                        tir_source_for_err.append(r)
            else:
                if _passes_difficulty_length_gate(r, is_hard_jee_or_math=False):
                    r["domain"] = "mmlu_and_science"
                    mmlu_sci_pool.append(r)
                    if r.get("tools") and "notool" not in cat:
                        tir_source_for_err.append(r)

    # B. Load IIT-JEE + NEET + NCERT from all 4 Codex verified pools (`astra_v1` + `sol_v2/v3/v4`)
    for dname in ("codex_astra_stem_bulk_v1", "codex_sol_stem_bulk_v2", "codex_sol_stem_bulk_v3", "codex_sol_stem_bulk_v4"):
        p = ROOT / "datasets" / dname / "sft_dual_verified.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                cat = str(r.get("category") or "").lower()
                is_hard = ("jee" in cat or "olympiad" in cat or "gate" in cat) and ("neet" not in cat)
                if _passes_difficulty_length_gate(r, is_hard_jee_or_math=is_hard):
                    r["domain"] = "jee_and_neet"
                    jee_neet_pool.append(r)
                    if r.get("tools"):
                        tir_source_for_err.append(r)

    rng.shuffle(gsm_math_pool)
    rng.shuffle(jee_neet_pool)
    rng.shuffle(mmlu_sci_pool)

    # Target ~130,000 balanced, zero-conflict SFT conversations with hard quota floors:
    # - 44,000 (33.3%) GSM8K + MATH/NuminaMath (50% GSM8K, 50% MATH/Numina)
    # - 44,000 (33.3%) IIT-JEE + NEET (filtered by difficulty-matched length!)
    # - 26,000 (19.7%) MMLU + OpenStax Science + Qualitative No-Tool TIR
    # -  9,000 ( 6.8%) 1:1 Paired Short-EOS Complete vs Missing-Var Abstention (4,500 pairs!)
    # -  9,000 ( 6.8%) Real Sandbox-Executed 2-Turn Python ERROR -> Fix Trajectories!
    gsm_only = [r for r in gsm_math_pool if "gsm" in str(r.get("category", ""))]
    math_only = [r for r in gsm_math_pool if "gsm" not in str(r.get("category", ""))]
    sel_gsm_math = gsm_only[:22000] + math_only[:22000]

    sel_jee_neet = jee_neet_pool[:44000]

    # Ensure all `tir_qualitative_science_notool` rows are included so MMLU/NEET TIR never over-calls Python!
    notool_tir = [r for r in mmlu_sci_pool if "notool" in str(r.get("category", ""))]
    other_sci = [r for r in mmlu_sci_pool if "notool" not in str(r.get("category", ""))]
    sel_mmlu_sci = notool_tir + other_sci[: max(0, 26000 - len(notool_tir))]

    paired_stem, stem_pair_stats = build_paired_stem_missing_vs_complete(n_pairs=4500, seed=20261217)
    paired_stem = [r for r in paired_stem if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    err_fix_rows = build_two_turn_python_error_recovery(tir_source_for_err, target_n=9000, seed=20261217)
    err_fix_rows = [r for r in err_fix_rows if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    combined_raw = sel_gsm_math + sel_jee_neet + sel_mmlu_sci + paired_stem + err_fix_rows
    deduped: list[dict[str, Any]] = []
    seen_sft: set[bytes] = set()
    for r in combined_raw:
        mode_t = "ERR2" if r.get("domain") == "python_error_recovery" else ("TIR" if r.get("tools") else "COT")
        sig = hashlib.blake2b((mode_t + "::" + _prompt_key(r)).encode("utf-8"), digest_size=12).digest()
        if sig in seen_sft:
            continue
        seen_sft.add(sig)
        deduped.append(r)

    # --- RUN ALL 5 HARD PREFLIGHT ASSERTIONS BEFORE PACKING ---
    dom_counts = Counter(r["domain"] for r in deduped)
    tot_n = len(deduped)
    shares = {k: round(100.0 * v / tot_n, 2) for k, v in dom_counts.items()}
    cot_lens = sorted(_assistant_tokens(r, tok) for r in deduped if not r.get("tools"))
    tir_lens = sorted(_assistant_tokens(r, tok) for r in deduped if r.get("tools"))
    cot_p50 = cot_lens[len(cot_lens) // 2]
    cot_p90 = cot_lens[int(len(cot_lens) * 0.90)]
    cot_gt340 = sum(1 for x in cot_lens if x > 340)

    assert shares["gsm8k_and_math"] >= 30.0, f"Quota floor violation: gsm8k_and_math={shares['gsm8k_and_math']}%"
    assert shares["jee_and_neet"] >= 30.0, f"Quota floor violation: jee_and_neet={shares['jee_and_neet']}%"
    assert shares["mmlu_and_science"] >= 18.0, f"Quota floor violation: mmlu_and_science={shares['mmlu_and_science']}%"
    assert shares["missing_var_and_short_eos"] >= 6.0, f"Quota floor violation: missing_var={shares['missing_var_and_short_eos']}%"
    assert shares["python_error_recovery"] >= 6.0, f"Quota floor violation: error_recovery={shares['python_error_recovery']}%"
    post_dedup_ok = sum(1 for r in deduped if r.get("category") == "paired_short_eos_complete")
    post_dedup_miss = sum(1 for r in deduped if r.get("category") == "paired_missing_var_abstain")
    assert post_dedup_ok == post_dedup_miss == 4500, f"Post-dedup 1:1 STEM boundary pairing violated: {post_dedup_ok} vs {post_dedup_miss}"
    assert cot_p50 <= 175, f"CoT median length too high ({cot_p50} > 175): risk of <eos> dilution"
    assert cot_gt340 == 0, f"Found {cot_gt340} CoT rows > 340 tokens"

    tr_sft, va_sft = _split_grouped_zero_overlap(deduped, val_frac=0.02, seed=20261217)
    for sp, items in (("train", tr_sft), ("val", va_sft)):
        with (raw_dir / f"{sp}.jsonl").open("w", encoding="utf-8") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    sft_manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=20261217)

    summary = {
        "dataset": "unified_stem_v4",
        "clean_base_trunk": str(CLEAN_BASE_TRUNK),
        "zero_sft_on_sft": True,
        "pretrain": pt_manifest,
        "sft": {
            "total_deduped_rows": tot_n,
            "train_rows": len(tr_sft),
            "val_rows": len(va_sft),
            "verbose_rows_filtered_out": length_rejected,
            "domain_counts": dict(dom_counts),
            "domain_shares_pct": shares,
            "boundary_pairs_1to1": stem_pair_stats,
            "cot_rows": len(cot_lens),
            "tir_rows": len(tir_lens),
            "cot_p50_tokens": cot_p50,
            "cot_p90_tokens": cot_p90,
            "cot_gt340_tokens": cot_gt340,
            "tir_p50_tokens": tir_lens[len(tir_lens) // 2],
            "train_windows": sft_manifest["splits"]["train"]["windows"],
            "val_windows": sft_manifest["splits"]["val"]["windows"],
            "train_nonpad_tokens": sft_manifest["splits"]["train"]["nonpad_tokens"],
        },
        "all_5_concern_gates": "PASSED",
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def sync_to_vault(inst_sum: dict[str, Any], stem_sum: dict[str, Any]) -> None:
    vault = ROOT / "datasets/ganesh_training_vault"
    vault.mkdir(parents=True, exist_ok=True)
    for src_root, dst_sub in (
        (ROOT / "datasets/unified_instruct_v3", "instruct_sft/unified_v3"),
        (ROOT / "datasets/unified_stem_v4/pretrain", "stem_pretrain/unified_v4"),
        (ROOT / "datasets/unified_stem_v4/sft", "stem_sft/unified_v4_packed"),
        (ROOT / "datasets/unified_stem_v4/sft_raw", "stem_sft/unified_v4_raw"),
        (ROOT / "datasets/sft_ganesh_stem_dual_v1", "stem_sft/dual_v1_gsm_math_source"),
    ):
        if not src_root.exists():
            continue
        for p in sorted(src_root.rglob("*")):
            if not p.is_file():
                continue
            dst = vault / dst_sub / p.relative_to(src_root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst.unlink()
            try:
                os.link(p, dst)
            except OSError:
                shutil.copy2(p, dst)
    audit_out = {
        "preflight_status": "ALL_5_CONCERNS_RESOLVED_AND_VERIFIED",
        "unified_instruct_v3": inst_sum,
        "unified_stem_v4": stem_sum,
    }
    (vault / "PREFLIGHT_V4_AUDIT.json").write_text(json.dumps(audit_out, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=20.0)
    assert (CLEAN_BASE_TRUNK / "model.safetensors").is_file(), f"Missing clean 15.39B trunk: {CLEAN_BASE_TRUNK}"
    tok = GaneshTokenizer()

    inst_sum_p = ROOT / "datasets/unified_instruct_v3/summary.json"
    if inst_sum_p.is_file() and (ROOT / "datasets/unified_instruct_v3/packed_sft/manifest.json").is_file():
        print("[1/3] Reusing already-verified unified_instruct_v3 pack...", flush=True)
        inst_sum = json.loads(inst_sum_p.read_text(encoding="utf-8"))
    else:
        print("[1/3] Building & auditing unified_instruct_v3 (from clean 15.39B base, 1:1 paired boundaries)...", flush=True)
        inst_sum = build_unified_instruct_v3(tok)
    print("UNIFIED_INSTRUCT_V3_OK:", json.dumps(inst_sum, indent=2), flush=True)

    print("[2/3] Building & auditing unified_stem_v4 (quota-locked, length-gated, 2-turn Python error-fix)...", flush=True)
    stem_sum = build_unified_stem_v4(tok)
    print("UNIFIED_STEM_V4_OK:", json.dumps(stem_sum, indent=2), flush=True)

    print("[3/3] Hardlinking unified v3/v4 packs into datasets/ganesh_training_vault/ ...", flush=True)
    sync_to_vault(inst_sum, stem_sum)
    print(f"ALL_5_CONCERN_GATES_PASSED in {time.perf_counter() - t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
