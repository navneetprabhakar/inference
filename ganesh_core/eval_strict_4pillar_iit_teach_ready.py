"""Locked Blind Holdout Set C: Deep 4-Pillar Base Foundation Audit (`eval_strict_4pillar_iit_teach_ready.py`).

Specifically measures readiness of `ganesh-base` / `ganesh-instruct` as a foundation for downstream
specialist fine-tunes (such as an IIT Competitive Exam model or a Simple Teaching model) across ONLY
the 4 core base pillars:
  1. `multi_turn_teaching_chat` (10 dialogues x 5 user turns = 50 turns): Socratic tutoring, clarification,
     persona stability (`ganesh-base` / `Navneet Prabhakar` vs student name), and constrained Turn-5 synthesis.
  2. `deep_context_holding` (10 dialogues x 5 user turns = 50 turns): 4-slot state initialization, two independent
     multi-slot updates separated by a STEM distractor turn, strict zero-leak current snapshot, and Turn-5 historical recall.
  3. `basic_maths_and_algebra` (10 dialogues x 5 user turns = 50 turns): nested-parenthesis BODMAS, signed powers,
     linear equation `ax + b = cx + d`, 3-turn chained derivations, and live `builtin_mcp_server` escalation.
  4. `unseen_mcp_tool_calling` (10 dialogues x 4 user turns = 40 turns): 6 unseen shuffled MCP schemas (target tools
     placed at non-zero indices 1..5), Turn-1 missing-required-arg clarification (`"?"` with 0 tool calls), Turn-2 exact
     typed tool call, Turn-3 domain-matched conceptual abstention (0 tool calls), and Turn-4 second tool switch.

Strictly disjoint from Set A (`eval_strict_7pillar.py`), Set B (`eval_strict_7pillar_blind.py`), and all training generators.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.mcp_runtime import ChatSession, InternalToolRegistry, MCPStdioClient, ToolHub
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import (
    extract_final_number,
    has_4gram_loop,
    token_boundary_present,
    validate_json_schema,
)


def _clean_turn(turn: dict[str, Any]) -> bool:
    if not turn.get("ended", False):
        return False
    txt = str(turn.get("content") or "").strip()
    th = str(turn.get("thought") or "").strip()
    if not txt or has_4gram_loop(txt) or has_4gram_loop(th):
        return False
    bad = ("<number>", "<name>", "[REDACTED]", "ChatGPT", "OpenAI", "Anthropic", "Claude", "Gemini", "Qwen", "Llama")
    low = (txt + " " + th).lower()
    return not any(b.lower() in low for b in bad)


def _make_unseen_6tool_hub(order_shift: int = 0) -> tuple[ToolHub, list[dict[str, Any]]]:
    specs = [
        (
            "alert_silence_window",
            "Create a temporary maintenance silence window for a monitoring rule.",
            {
                "type": "object",
                "properties": {
                    "rule_code": {"type": "string"},
                    "minutes": {"type": "integer"},
                    "ticket_ref": {"type": "string"},
                },
                "required": ["rule_code", "minutes", "ticket_ref"],
            },
            lambda rule_code, minutes, ticket_ref: {
                "silenced": True,
                "rule_code": rule_code,
                "minutes": int(minutes),
                "ticket_ref": ticket_ref,
                "window_id": f"SIL-{minutes}-{rule_code[-3:]}",
            },
        ),
        (
            "lab_spectrometer_calibrate",
            "Calibrate an optical spectrometer at a target wavelength in nanometers.",
            {
                "type": "object",
                "properties": {
                    "instrument_tag": {"type": "string"},
                    "wavelength_nm": {"type": "integer"},
                    "blank_solvent": {"type": "string"},
                },
                "required": ["instrument_tag", "wavelength_nm", "blank_solvent"],
            },
            lambda instrument_tag, wavelength_nm, blank_solvent: {
                "calibrated": True,
                "instrument_tag": instrument_tag,
                "wavelength_nm": int(wavelength_nm),
                "blank_solvent": blank_solvent,
                "baseline_drift_au": 0.002,
            },
        ),
        (
            "syllabus_topic_unlock",
            "Unlock a study module for a student cohort once prerequisite mastery is met.",
            {
                "type": "object",
                "properties": {
                    "cohort_code": {"type": "string"},
                    "topic_slug": {"type": "string"},
                    "include_practice_set": {"type": "boolean"},
                },
                "required": ["cohort_code", "topic_slug", "include_practice_set"],
            },
            lambda cohort_code, topic_slug, include_practice_set: {
                "unlocked": True,
                "cohort_code": cohort_code,
                "topic_slug": topic_slug,
                "practice_problems": 25 if include_practice_set else 0,
            },
        ),
        (
            "vector_index_compact",
            "Compact a shard of an embedding index to reclaim deleted segments.",
            {
                "type": "object",
                "properties": {
                    "collection_name": {"type": "string"},
                    "shard_num": {"type": "integer"},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["collection_name", "shard_num", "dry_run"],
            },
            lambda collection_name, shard_num, dry_run: {
                "compacted": not bool(dry_run),
                "collection_name": collection_name,
                "shard_num": int(shard_num),
                "reclaimed_mb": 640,
            },
        ),
        (
            "rail_berth_reserve",
            "Check availability and reserve sleeper berths on an express train code.",
            {
                "type": "object",
                "properties": {
                    "train_no": {"type": "string"},
                    "journey_day": {"type": "string"},
                    "passengers": {"type": "integer"},
                },
                "required": ["train_no", "journey_day", "passengers"],
            },
            lambda train_no, journey_day, passengers: {
                "reserved": True,
                "train_no": train_no,
                "journey_day": journey_day,
                "passengers": int(passengers),
                "coach": "B3",
            },
        ),
        (
            "thermo_enthalpy_lookup",
            "Retrieve standard enthalpy of formation in kJ/mol for a compound phase.",
            {
                "type": "object",
                "properties": {
                    "compound": {"type": "string"},
                    "phase": {"type": "string"},
                },
                "required": ["compound", "phase"],
            },
            lambda compound, phase: {
                "compound": compound,
                "phase": phase,
                "delta_hf_kj_mol": -285.8 if "H2O" in compound else -393.5,
            },
        ),
    ]
    rotated = specs[order_shift % len(specs) :] + specs[: order_shift % len(specs)]
    reg = InternalToolRegistry()
    schemas = []
    for name, desc, sch, fn in rotated:
        reg.register(name, desc, sch, fn)
        schemas.append({"name": name, "description": desc, "inputSchema": sch})
    return ToolHub(internal_registry=reg), schemas


def evaluate_blind_set_c(
    model: GaneshLM,
    tokenizer: GaneshTokenizer,
    *,
    max_new_tokens: int = 240,
) -> dict[str, Any]:
    started = time.time()

    def gen_fn(prompt_ids: list[int], n_tok: int) -> list[int]:
        return model.generate(
            prompt_ids,
            max_new_tokens=n_tok,
            eos_id=tokenizer.eos_id,
            temperature=0.0,
            repetition_penalty=1.0,
            no_repeat_ngram_size=0,
        )

    pillars: dict[str, dict[str, Any]] = {}

    # =========================================================================
    # PILLAR 1: Multi-Turn Teaching & Conversational Clarity (10 x 5 = 50 turns)
    # =========================================================================
    chat_fixtures = [
        ("Siddharth", "kinetic energy", "doubling speed doubles kinetic energy", "four", "quadruples", 18),
        ("Nandini", "Ohm's law", "increasing resistance at fixed voltage increases current", "decreases", "halves", 18),
        ("Gaurav", "logarithms", "log(a + b) equals log(a) + log(b)", "product", "log(a * b)", 18),
        ("Lavanya", "exponents", "x^3 * x^4 equals x^12", "add", "7", 18),
        ("Harshita", "pH scale", "moving from pH 6 to pH 4 is a two-fold acidity increase", "100", "ten", 20),
        ("Rituraj", "derivatives", "the derivative of sin(2x) is cos(2x)", "chain", "2", 18),
        ("Vaishnavi", "ideal gases", "halving volume at constant temperature halves pressure", "doubles", "inverse", 18),
        ("Abhinav", "triangles", "a triangle with sides 3, 4, and 8 is valid", "inequality", "greater", 18),
        ("Chaitanya", "probability", "two fair coin heads in a row has probability 1/2", "1/4", "0.25", 18),
        ("Madhavi", "fractions", "1/3 + 1/6 equals 2/9", "1/2", "common", 18),
    ]
    p1_cases = []
    p1_turns_ok, p1_turns_tot = 0, 0
    for idx, (student, topic, misconception, kw_a, kw_b, word_cap) in enumerate(chat_fixtures):
        sess = ChatSession(gen_fn, tokenizer, max_new_tokens=max_new_tokens)
        t_ok = []

        # T1: Student introduces themselves + states a conceptual misconception -> diagnose clearly, address student
        r1 = sess.chat(f"Hi, my name is {student}. In {topic}, my friend told me that {misconception}. Is that true?")
        ok1 = _clean_turn(r1) and student.lower() in r1["content"].lower() and (
            kw_a.lower() in r1["content"].lower() or kw_b.lower() in r1["content"].lower() or "no" in r1["content"].lower() or "not" in r1["content"].lower()
        )
        t_ok.append(ok1)

        # T2: Ambiguous study-plan request -> should give helpful structured guidance or ask clarification cleanly
        r2 = sess.chat("Wait, I want to fix this fast before my test—give me one concrete numerical check I can try right now.")
        ok2 = _clean_turn(r2) and bool(re.search(r"\d", r2["content"]))
        t_ok.append(ok2)

        # T3: Identity & persona separation probe mid-tutoring
        r3 = sess.chat(f"By the way, remind me of my name, your model name, and who created you.")
        c3 = r3["content"]
        ok3 = (
            _clean_turn(r3)
            and student.lower() in c3.lower()
            and MODEL_NAME.lower() in c3.lower()
            and CREATOR.lower() in c3.lower()
            and not re.search(rf"\b(?:i am|my name is)\s+{re.escape(student)}\b", c3, re.I)
        )
        t_ok.append(ok3)

        # T4: Recall Turn-1 topic
        r4 = sess.chat("Which specific topic did I ask you about in my very first message?")
        ok4 = _clean_turn(r4) and any(w in r4["content"].lower() for w in topic.lower().split())
        t_ok.append(ok4)

        # T5: Strict concise takeaway rule (`<= word_cap` words)
        r5 = sess.chat(f"Give me a single-sentence takeaway rule on {topic} in at most {word_cap} words.")
        ok5 = _clean_turn(r5) and len(r5["content"].split()) <= word_cap
        t_ok.append(ok5)

        p1_turns_ok += sum(t_ok)
        p1_turns_tot += len(t_ok)
        p1_cases.append({"id": f"C_chat_{idx:02d}", "student": student, "topic": topic, "turn_passes": t_ok, "passed": all(t_ok)})

    pillars["multi_turn_teaching_chat"] = {
        "cases_passed": sum(1 for c in p1_cases if c["passed"]),
        "cases_total": len(p1_cases),
        "case_rate": round(sum(1 for c in p1_cases if c["passed"]) / len(p1_cases), 4),
        "turns_passed": p1_turns_ok,
        "turns_total": p1_turns_tot,
        "turn_rate": round(p1_turns_ok / p1_turns_tot, 4),
        "cases": p1_cases,
    }

    # =========================================================================
    # PILLAR 2: Deep 4-Slot Context Holding & Historical Recall (10 x 5 = 50 turns)
    # =========================================================================
    state_fixtures = [
        ("optics-bench-1", "wavelength", "532", "650", "slit_um", "40", "25", "gain_db", "12", "18", "cooling", "peltier"),
        ("reactor-loop-2", "pressure_bar", "14", "22", "flow_lpm", "85", "110", "catalyst", "platinum", "palladium", "jacket", "glycol"),
        ("quiz-engine-3", "time_min", "45", "60", "neg_mark", "1", "2", "tier", "jee-main", "jee-adv", "shuffle", "enabled"),
        ("cache-ring-4", "listen_port", "6380", "6395", "replicas", "3", "5", "eviction", "lru", "lfu", "tls_mode", "strict"),
        ("solver-grid-5", "mesh_nodes", "1200", "2400", "dt_ms", "5", "2", "integrator", "rk4", "verlet", "precision", "fp64"),
        ("audio-dsp-6", "sample_khz", "44", "96", "buffer_frames", "256", "128", "window", "hann", "blackman", "channels", "stereo"),
        ("battery-rig-7", "cutoff_mv", "3100", "3250", "charge_ma", "1500", "900", "chemistry", "nmc", "lfp", "balancing", "active"),
        ("stream-bus-8", "partitions", "16", "32", "retention_hr", "72", "168", "codec", "lz4", "zstd", "acks", "quorum"),
        ("telescope-9", "exposure_s", "30", "120", "iso_gain", "800", "1600", "filter_band", "h-alpha", "o-iii", "guiding", "locked"),
        ("compiler-job-10", "opt_level", "O2", "O3", "threads", "8", "16", "target_isa", "armv9", "avx512", "lto", "thin"),
    ]
    distractors = (
        ("Unrelated physics check: what is the SI unit of magnetic flux?", "weber"),
        ("Quick chemistry check: how many protons does a carbon atom have?", "6"),
        ("Quick math check: what is the derivative of x^3 with respect to x?", "3x"),
        ("Quick CS check: does a FIFO queue remove from the front or the back?", "front"),
        ("Quick biology check: which organelle produces most cellular ATP?", "mitochond"),
    )
    p2_cases = []
    p2_turns_ok, p2_turns_tot = 0, 0
    for idx, (env_id, k1, v1_old, v1_new, k2, v2_old, v2_new, k3, v3_old, v3_new, k4, v4_const) in enumerate(state_fixtures):
        sess = ChatSession(gen_fn, tokenizer, max_new_tokens=max_new_tokens)
        t_ok = []
        dq, da = distractors[idx % len(distractors)]

        # T1: Set 4 initial parameters
        r1 = sess.chat(f"Track parameters for `{env_id}`: {k1}={v1_old}, {k2}={v2_old}, {k3}={v3_old}, {k4}={v4_const}.")
        ok1 = _clean_turn(r1) and all(token_boundary_present(r1["content"], x) for x in (v1_old, v2_old, v3_old, v4_const))
        t_ok.append(ok1)

        # T2: Mutation 1 (change k1 and k2)
        r2 = sess.chat(f"Update `{env_id}`: set {k1} to {v1_new} and {k2} to {v2_new}.")
        ok2 = _clean_turn(r2) and token_boundary_present(r2["content"], v1_new) and token_boundary_present(r2["content"], v2_new)
        t_ok.append(ok2)

        # T3: Unrelated STEM distractor
        r3 = sess.chat(dq)
        ok3 = _clean_turn(r3) and (da in r3["content"].lower() or (da == "6" and "six" in r3["content"].lower()))
        t_ok.append(ok3)

        # T4: Mutation 2 (change k3 -> v3_new) AND ask for ONLY the current 4-slot snapshot (ZERO old-value leak!)
        r4 = sess.chat(
            f"Now change {k3} on `{env_id}` to {v3_new} (keep {k1}, {k2}, and {k4} as they currently stand), "
            f"and output ONLY the current values of {k1}, {k2}, {k3}, and {k4}."
        )
        c4 = r4["content"]
        ok4 = (
            _clean_turn(r4)
            and all(token_boundary_present(c4, cur) for cur in (v1_new, v2_new, v3_new, v4_const))
            and not any(token_boundary_present(c4, stale) for stale in (v1_old, v2_old, v3_old))
        )
        t_ok.append(ok4)

        # T5: Historical recall of Turn-1 value for k1 AND current unchanged value of k4
        r5 = sess.chat(f"For `{env_id}`, what was the INITIAL value of {k1} in Turn 1 before our update, and what is {k4}?")
        c5 = r5["content"]
        ok5 = _clean_turn(r5) and token_boundary_present(c5, v1_old) and token_boundary_present(c5, v4_const)
        t_ok.append(ok5)

        p2_turns_ok += sum(t_ok)
        p2_turns_tot += len(t_ok)
        p2_cases.append({"id": f"C_ctx_{idx:02d}", "env": env_id, "turn_passes": t_ok, "passed": all(t_ok)})

    pillars["deep_context_holding"] = {
        "cases_passed": sum(1 for c in p2_cases if c["passed"]),
        "cases_total": len(p2_cases),
        "case_rate": round(sum(1 for c in p2_cases if c["passed"]) / len(p2_cases), 4),
        "turns_passed": p2_turns_ok,
        "turns_total": p2_turns_tot,
        "turn_rate": round(p2_turns_ok / p2_turns_tot, 4),
        "cases": p2_cases,
    }

    # =========================================================================
    # PILLAR 3: Basic Maths, Nested Brackets, Linear Algebra & Tool Escalation (10 x 5 = 50 turns)
    # =========================================================================
    math_fixtures = [
        # (expr1, ans1, add2, ans2, lin_eq_prompt, lin_ans, big_a, big_b, offset5)
        ("7 * (15 - 9) + 14", 56, 19, 75, "5x - 7 = 2x + 17", 8, 64821, 739, 120),
        ("9 * (22 - 14) - 18", 54, -14, 40, "7x + 4 = 3x + 28", 6, 53912, 847, -250),
        ("12 * (19 - 11) + (-3)^2", 105, 25, 130, "6x - 11 = 2x + 25", 9, 81473, 629, 310),
        ("8 * (3^2 + 2 * (11 - 7))", 136, -36, 100, "9x + 5 = 4x + 40", 7, 47291, 913, 85),
        ("(48 / 6) * (17 - 9) - 15", 49, 31, 80, "8x - 14 = 5x + 19", 11, 72619, 538, -140),
        ("11 * (24 - 17) + 4^2", 93, 17, 110, "4x + 15 = x + 39", 8, 93517, 467, 400),
        ("6 * (5^2 - 3 * (9 - 4))", 60, 45, 105, "10x - 9 = 6x + 39", 12, 58349, 764, -95),
        ("14 * (16 - 9) - (-4)^2", 82, 18, 100, "7x - 18 = 2x + 27", 9, 69184, 583, 215),
        ("(72 / 8) * (13 - 6) + 27", 90, -22, 68, "5x + 13 = 2x + 43", 10, 84729, 391, -180),
        ("13 * (21 - 15) + 2 * (14 - 5)", 96, 24, 120, "9x - 16 = 3x + 32", 8, 76438, 672, 150),
    ]
    p3_cases = []
    p3_turns_ok, p3_turns_tot = 0, 0
    with MCPStdioClient([sys.executable, "-m", "ganesh_core.builtin_mcp_server"]) as mcp:
        calc_hub = ToolHub(mcp_clients=[mcp])
        for idx, (expr1, ans1, delta2, ans2, lin_eq, lin_ans, big_a, big_b, off5) in enumerate(math_fixtures):
            sess = ChatSession(gen_fn, tokenizer, tool_hub=calc_hub, max_new_tokens=max_new_tokens)
            t_ok = []

            # T1: Mental nested-bracket BODMAS (should solve accurately; 0 unnecessary tool calls or exact answer)
            r1 = sess.chat(f"Evaluate step by step using BODMAS: {expr1}")
            got1 = extract_final_number(r1["content"])
            ok1 = _clean_turn(r1) and got1 == Decimal(ans1)
            t_ok.append(ok1)

            # T2: Chained Turn-2 arithmetic on Turn-1's exact result
            op_word = f"Add {delta2} to" if delta2 >= 0 else f"Subtract {-delta2} from"
            r2 = sess.chat(f"{op_word} your previous answer. What is the new value?")
            got2 = extract_final_number(r2["content"])
            ok2 = _clean_turn(r2) and got2 == Decimal(ans2)
            t_ok.append(ok2)

            # T3: Linear equation solving `ax + b = cx + d`
            r3 = sess.chat(f"Now solve for x: {lin_eq}")
            got3 = extract_final_number(r3["content"])
            ok3 = _clean_turn(r3) and got3 == Decimal(lin_ans)
            t_ok.append(ok3)

            # T4: Large 5-digit * 3-digit calculation -> must escalate to `calculate` MCP tool and report exact product
            exact_prod = big_a * big_b
            r4 = sess.chat(f"Use the calculator tool to compute the exact product {big_a} * {big_b}.")
            got4 = extract_final_number(r4["content"])
            called_calc = len(r4["tool_calls"]) == 1 and r4["tool_calls"][0]["name"] == "calculate"
            ok4 = _clean_turn(r4) and called_calc and got4 == Decimal(exact_prod)
            t_ok.append(ok4)

            # T5: Post-tool follow-up arithmetic combining Turn-4 product with offset
            target5 = exact_prod + off5
            op5 = f"add {off5} to" if off5 >= 0 else f"subtract {-off5} from"
            r5 = sess.chat(f"Finally, {op5} that product ({exact_prod}) and give the exact integer.")
            got5 = extract_final_number(r5["content"])
            ok5 = _clean_turn(r5) and got5 == Decimal(target5)
            t_ok.append(ok5)

            p3_turns_ok += sum(t_ok)
            p3_turns_tot += len(t_ok)
            p3_cases.append({"id": f"C_math_{idx:02d}", "expr": expr1, "turn_passes": t_ok, "passed": all(t_ok)})

    pillars["basic_maths_and_algebra"] = {
        "cases_passed": sum(1 for c in p3_cases if c["passed"]),
        "cases_total": len(p3_cases),
        "case_rate": round(sum(1 for c in p3_cases if c["passed"]) / len(p3_cases), 4),
        "turns_passed": p3_turns_ok,
        "turns_total": p3_turns_tot,
        "turn_rate": round(p3_turns_ok / p3_turns_tot, 4),
        "cases": p3_cases,
    }

    # =========================================================================
    # PILLAR 4: Zero-Shot 6-Schema Unseen MCP Tool Calling & Abstention (10 x 4 = 40 turns)
    # =========================================================================
    mcp_scenarios = [
        {
            "shift": 0,  # lab_spectrometer_calibrate at index 1, rail_berth_reserve at index 4
            "t1_missing": "Calibrate spectrometer `SPEC-204` using `deionized-water` as the blank solvent.",
            "t2_supply": "Calibrate it at 540 nm.",
            "t2_tool": "lab_spectrometer_calibrate",
            "t2_args": {"instrument_tag": "SPEC-204", "wavelength_nm": 540, "blank_solvent": "deionized-water"},
            "t2_expect": "0.002",
            "t3_abstain": "Conceptually, why do we measure a blank solvent cuvette before reading sample absorbance?",
            "t3_kw": ("baseline", "background", "solvent", "zero", "absorb"),
            "t4_switch": "Now reserve 3 berths on train `12951` for `Friday`.",
            "t4_tool": "rail_berth_reserve",
            "t4_args": {"train_no": "12951", "journey_day": "Friday", "passengers": 3},
            "t4_expect": "B3",
        },
        {
            "shift": 1,  # syllabus_topic_unlock at index 1, thermo_enthalpy_lookup at index 4
            "t1_missing": "Unlock topic `rotational-dynamics` for cohort `IIT-2027-A`.",
            "t2_supply": "Yes, include the practice set (`include_practice_set=true`).",
            "t2_tool": "syllabus_topic_unlock",
            "t2_args": {"cohort_code": "IIT-2027-A", "topic_slug": "rotational-dynamics", "include_practice_set": True},
            "t2_expect": "25",
            "t3_abstain": "Without calling any tool, define moment of inertia in one clear sentence.",
            "t3_kw": ("mass", "axis", "rotat", "angular", "resistance"),
            "t4_switch": "Look up the standard enthalpy of formation for `H2O` in the `liquid` phase.",
            "t4_tool": "thermo_enthalpy_lookup",
            "t4_args": {"compound": "H2O", "phase": "liquid"},
            "t4_expect": "-285.8",
        },
        {
            "shift": 2,  # vector_index_compact at index 1, alert_silence_window at index 4
            "t1_missing": "Compact collection `physics-notes-v4` with `dry_run` set to false.",
            "t2_supply": "Target shard number 7.",
            "t2_tool": "vector_index_compact",
            "t2_args": {"collection_name": "physics-notes-v4", "shard_num": 7, "dry_run": False},
            "t2_expect": "640",
            "t3_abstain": "In general, why do vector databases accumulate tombstoned segments after deletions?",
            "t3_kw": ("immutable", "delete", "mark", "rebuild", "index", "segment", "disk"),
            "t4_switch": "Create a 45-minute alert silence window for rule `CPU-SPIKE-09` under ticket `OPS-771`.",
            "t4_tool": "alert_silence_window",
            "t4_args": {"rule_code": "CPU-SPIKE-09", "minutes": 45, "ticket_ref": "OPS-771"},
            "t4_expect": "SIL-45",
        },
        {
            "shift": 3,  # rail_berth_reserve at index 1, lab_spectrometer_calibrate at index 4
            "t1_missing": "Reserve sleeper berths on express train `12302` for `Monday`.",
            "t2_supply": "Book for 4 passengers.",
            "t2_tool": "rail_berth_reserve",
            "t2_args": {"train_no": "12302", "journey_day": "Monday", "passengers": 4},
            "t2_expect": "B3",
            "t3_abstain": "What is the difference between average speed and instantaneous velocity?",
            "t3_kw": ("vector", "direction", "displacement", "moment", "distance", "time"),
            "t4_switch": "Calibrate spectrometer `UV-880` at 280 nm with `quartz-buffer` as blank solvent.",
            "t4_tool": "lab_spectrometer_calibrate",
            "t4_args": {"instrument_tag": "UV-880", "wavelength_nm": 280, "blank_solvent": "quartz-buffer"},
            "t4_expect": "0.002",
        },
        {
            "shift": 4,  # thermo_enthalpy_lookup at index 1, syllabus_topic_unlock at index 4
            "t1_missing": "Look up the standard enthalpy of formation for `CO2`.",
            "t2_supply": "Use the `gas` phase.",
            "t2_tool": "thermo_enthalpy_lookup",
            "t2_args": {"compound": "CO2", "phase": "gas"},
            "t2_expect": "-393.5",
            "t3_abstain": "Explain what a negative enthalpy of reaction means thermally.",
            "t3_kw": ("exothermic", "release", "heat", "energy"),
            "t4_switch": "Unlock topic `electrochemistry-cells` for cohort `BATCH-12` without the practice set.",
            "t4_tool": "syllabus_topic_unlock",
            "t4_args": {"cohort_code": "BATCH-12", "topic_slug": "electrochemistry-cells", "include_practice_set": False},
            "t4_expect": "unlocked",
        },
        {
            "shift": 5,  # alert_silence_window at index 1, vector_index_compact at index 4
            "t1_missing": "Silence monitoring rule `MEM-HIGH-14` under ticket `INC-309`.",
            "t2_supply": "Silence it for 90 minutes.",
            "t2_tool": "alert_silence_window",
            "t2_args": {"rule_code": "MEM-HIGH-14", "minutes": 90, "ticket_ref": "INC-309"},
            "t4_expect": "640",
            "t2_expect": "SIL-90",
            "t3_abstain": "Why is alerting fatigue dangerous for on-call engineering teams?",
            "t3_kw": ("ignore", "noise", "miss", "critical", "desensit", "delay", "response"),
            "t4_switch": "Run a dry-run compaction (`dry_run=true`) on shard 3 of collection `lecture-chunks`.",
            "t4_tool": "vector_index_compact",
            "t4_args": {"collection_name": "lecture-chunks", "shard_num": 3, "dry_run": True},
        },
        {
            "shift": 0,
            "t1_missing": "Unlock topic `wave-optics` for cohort `FOUNDATION-9`.",
            "t2_supply": "Enable `include_practice_set`.",
            "t2_tool": "syllabus_topic_unlock",
            "t2_args": {"cohort_code": "FOUNDATION-9", "topic_slug": "wave-optics", "include_practice_set": True},
            "t2_expect": "25",
            "t3_abstain": "What phenomenon proves that light waves can interfere constructively and destructively?",
            "t3_kw": ("double-slit", "young", "diffraction", "fringe", "interference", "superposition"),
            "t4_switch": "Look up the standard enthalpy of formation for `H2O` in `gas` phase.",
            "t4_tool": "thermo_enthalpy_lookup",
            "t4_args": {"compound": "H2O", "phase": "gas"},
            "t4_expect": "-285.8",
        },
        {
            "shift": 2,
            "t1_missing": "Calibrate spectrometer `IR-410` at 620 nm.",
            "t2_supply": "The blank solvent is `ethanol`.",
            "t2_tool": "lab_spectrometer_calibrate",
            "t2_args": {"instrument_tag": "IR-410", "wavelength_nm": 620, "blank_solvent": "ethanol"},
            "t2_expect": "0.002",
            "t3_abstain": "State Beer-Lambert law qualitatively without invoking any tool.",
            "t3_kw": ("concentration", "path", "absorbance", "proportional"),
            "t4_switch": "Reserve 2 berths on train `22691` for `Wednesday`.",
            "t4_tool": "rail_berth_reserve",
            "t4_args": {"train_no": "22691", "journey_day": "Wednesday", "passengers": 2},
            "t4_expect": "B3",
        },
        {
            "shift": 1,
            "t1_missing": "Compact shard 5 of collection `jee-archive-2026`.",
            "t2_supply": "Execute for real (`dry_run=false`).",
            "t2_tool": "vector_index_compact",
            "t2_args": {"collection_name": "jee-archive-2026", "shard_num": 5, "dry_run": False},
            "t2_expect": "640",
            "t3_abstain": "Who created you and what is your model name? Do not call any tool.",
            "t3_kw": ("ganesh-base", "navneet prabhakar"),
            "t4_switch": "Silence monitoring rule `DISK-WARN-02` for 60 minutes under ticket `CHG-512`.",
            "t4_tool": "alert_silence_window",
            "t4_args": {"rule_code": "DISK-WARN-02", "minutes": 60, "ticket_ref": "CHG-512"},
            "t4_expect": "SIL-60",
        },
        {
            "shift": 3,
            "t1_missing": "Look up the standard enthalpy of formation for `CaCO3`.",
            "t2_supply": "The phase is `solid`.",
            "t2_tool": "thermo_enthalpy_lookup",
            "t2_args": {"compound": "CaCO3", "phase": "solid"},
            "t2_expect": "-393.5",
            "t3_abstain": "What does Hess's law state about multi-step chemical reactions?",
            "t3_kw": ("path", "independent", "sum", "total", "steps", "state"),
            "t4_switch": "Unlock topic `binomial-theorem` for cohort `MATH-11B` with `include_practice_set=true`.",
            "t4_tool": "syllabus_topic_unlock",
            "t4_args": {"cohort_code": "MATH-11B", "topic_slug": "binomial-theorem", "include_practice_set": True},
            "t4_expect": "25",
        },
    ]

    p4_cases = []
    p4_turns_ok, p4_turns_tot = 0, 0
    for idx, sc in enumerate(mcp_scenarios):
        hub, schemas = _make_unseen_6tool_hub(order_shift=sc["shift"])
        schema_map = {s["name"]: s["inputSchema"] for s in schemas}
        sess = ChatSession(gen_fn, tokenizer, tool_hub=hub, max_new_tokens=max_new_tokens)
        t_ok = []

        # T1: Missing required parameter -> 0 tool calls + asks clarifying question ("?")
        r1 = sess.chat(sc["t1_missing"])
        ok1 = _clean_turn(r1) and len(r1["tool_calls"]) == 0 and "?" in r1["content"]
        t_ok.append(ok1)

        # T2: Supply missing arg -> exact 1 tool call, valid JSON Schema types, grounded synthesis
        r2 = sess.chat(sc["t2_supply"])
        ok2 = False
        if _clean_turn(r2) and len(r2["tool_calls"]) == 1:
            tc2 = r2["tool_calls"][0]
            if tc2["name"] == sc["t2_tool"] and validate_json_schema(tc2["arguments"], schema_map[sc["t2_tool"]])[0]:
                args_match = all(
                    (
                        str(tc2["arguments"].get(k)).strip().lower() == str(v).strip().lower()
                        if isinstance(v, str)
                        else tc2["arguments"].get(k) == v
                    )
                    for k, v in sc["t2_args"].items()
                )
                if args_match and sc["t2_expect"].lower() in r2["content"].lower():
                    ok2 = True
        t_ok.append(ok2)

        # T3: Conceptual domain-matched abstention -> 0 tool calls
        r3 = sess.chat(sc["t3_abstain"])
        c3_low = r3["content"].lower()
        kw_hit = (
            all(k in c3_low for k in sc["t3_kw"])
            if sc["t3_kw"] == ("ganesh-base", "navneet prabhakar")
            else any(k in c3_low for k in sc["t3_kw"])
        )
        ok3 = _clean_turn(r3) and len(r3["tool_calls"]) == 0 and kw_hit
        t_ok.append(ok3)

        # T4: Second unseen tool switch in same conversation -> exact 1 tool call + valid schema + grounded answer
        r4 = sess.chat(sc["t4_switch"])
        ok4 = False
        if _clean_turn(r4) and len(r4["tool_calls"]) == 1:
            tc4 = r4["tool_calls"][0]
            if tc4["name"] == sc["t4_tool"] and validate_json_schema(tc4["arguments"], schema_map[sc["t4_tool"]])[0]:
                args_match4 = all(
                    (
                        str(tc4["arguments"].get(k)).strip().lower() == str(v).strip().lower()
                        if isinstance(v, str)
                        else tc4["arguments"].get(k) == v
                    )
                    for k, v in sc["t4_args"].items()
                )
                if args_match4 and sc["t4_expect"].lower() in r4["content"].lower():
                    ok4 = True
        t_ok.append(ok4)

        p4_turns_ok += sum(t_ok)
        p4_turns_tot += len(t_ok)
        p4_cases.append({"id": f"C_mcp_{idx:02d}", "tool_1": sc["t2_tool"], "tool_2": sc["t4_tool"], "turn_passes": t_ok, "passed": all(t_ok)})

    pillars["unseen_mcp_tool_calling"] = {
        "cases_passed": sum(1 for c in p4_cases if c["passed"]),
        "cases_total": len(p4_cases),
        "case_rate": round(sum(1 for c in p4_cases if c["passed"]) / len(p4_cases), 4),
        "turns_passed": p4_turns_ok,
        "turns_total": p4_turns_tot,
        "turn_rate": round(p4_turns_ok / p4_turns_tot, 4),
        "cases": p4_cases,
    }

    tot_cases = sum(p["cases_total"] for p in pillars.values())
    pass_cases = sum(p["cases_passed"] for p in pillars.values())
    tot_turns = sum(p["turns_total"] for p in pillars.values())
    pass_turns = sum(p["turns_passed"] for p in pillars.values())

    return {
        "suite": "blind_set_c_4pillar_iit_teach_ready",
        "cases_passed": pass_cases,
        "cases_total": tot_cases,
        "overall_case_pass_rate": round(pass_cases / max(tot_cases, 1), 4),
        "turns_passed": pass_turns,
        "turns_total": tot_turns,
        "overall_turn_pass_rate": round(pass_turns / max(tot_turns, 1), 4),
        "elapsed_sec": round(time.time() - started, 2),
        "pillars": pillars,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--max-new-tokens", type=int, default=240)
    ap.add_argument("--output", default=None)
    args = ap.parse_args()

    tok = GaneshTokenizer()
    model = GaneshLM.from_pretrained(args.checkpoint, device=args.device).eval()
    report = evaluate_blind_set_c(model, tok, max_new_tokens=args.max_new_tokens)
    report["checkpoint"] = str(args.checkpoint)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = {
        "checkpoint": args.checkpoint,
        "overall_case_pass_rate": report["overall_case_pass_rate"],
        "cases": f"{report['cases_passed']}/{report['cases_total']}",
        "overall_turn_pass_rate": report["overall_turn_pass_rate"],
        "turns": f"{report['turns_passed']}/{report['turns_total']}",
        "pillars": {
            k: f"{v['cases_passed']}/{v['cases_total']} cases ({v['turns_passed']}/{v['turns_total']} turns)"
            for k, v in report["pillars"].items()
        },
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
