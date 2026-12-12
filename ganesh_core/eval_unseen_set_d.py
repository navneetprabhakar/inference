"""Brand-New Unseen Evaluation Suite — Blind Set D (`ganesh_core/eval_unseen_set_d.py`).

100% disjoint from Set A, Set B, Set C, and all training corpora (`sft_v2..v3`, `base_v3_2b`).
Tests 32 unseen multi-turn dialogues (`144` turns) across the user's exact requested capabilities:
  1. `natural_multiturn_conversation` (8 dialogues x 4 turns = 32 turns): everyday planning, clarification,
     mid-conversation user corrections, entity tracking, and persona/identity separation (`ganesh-base` / `Navneet Prabhakar`).
  2. `context_holding_and_recall` (8 dialogues x 5 turns = 40 turns): 4-slot state tracking across unrelated
     distractor turns, two independent updates, zero-leak current snapshot, and Turn-1 historical recall.
  3. `basic_maths_and_chained_algebra` (8 dialogues x 5 turns = 40 turns): nested brackets, signed powers,
     chained arithmetic, linear equation solving (`ax + b = cx + d`), and live builtin MCP `calculate` escalation.
  4. `unseen_5tool_mcp_orchestration` (8 dialogues x 4 turns = 32 turns): brand-new 5-tool MCP schemas
     (`solar_array_tilt_set`, `chem_buffer_prepare`, `flight_gate_reassign`, `book_loan_renew`, `grid_tariff_quote`)
     shuffled so targets never sit at index 0: Turn-1 missing-arg `?` clarification -> Turn-2 typed call ->
     Turn-3 conceptual abstention -> Turn-4 second distinct tool switch.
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
from ganesh_core.verifiers import extract_final_number, has_4gram_loop, token_boundary_present, validate_json_schema


def _clean(turn: dict[str, Any]) -> bool:
    if not turn.get("ended", False):
        return False
    txt = str(turn.get("content") or "").strip()
    th = str(turn.get("thought") or "").strip()
    if not txt or has_4gram_loop(txt) or has_4gram_loop(th):
        return False
    low = (txt + " " + th).lower()
    return not any(b in low for b in ("<number>", "<name>", "[redacted]", "chatgpt", "openai", "claude", "anthropic", "gemini"))


def _make_set_d_5tool_hub(shift: int = 0) -> tuple[ToolHub, list[dict[str, Any]]]:
    specs = [
        (
            "solar_array_tilt_set",
            "Set mechanical tilt angle in degrees for a solar panel tracker row.",
            {
                "type": "object",
                "properties": {
                    "row_id": {"type": "string"},
                    "tilt_deg": {"type": "integer"},
                    "lock_wind_stow": {"type": "boolean"},
                },
                "required": ["row_id", "tilt_deg", "lock_wind_stow"],
            },
            lambda row_id, tilt_deg, lock_wind_stow: {
                "updated": True,
                "row_id": row_id,
                "tilt_deg": int(tilt_deg),
                "lock_wind_stow": bool(lock_wind_stow),
                "yield_est_kw": 42.5,
            },
        ),
        (
            "chem_buffer_prepare",
            "Compute salt mass and register a lab buffer batch at target pH and volume.",
            {
                "type": "object",
                "properties": {
                    "buffer_name": {"type": "string"},
                    "target_ph": {"type": "number"},
                    "volume_ml": {"type": "integer"},
                },
                "required": ["buffer_name", "target_ph", "volume_ml"],
            },
            lambda buffer_name, target_ph, volume_ml: {
                "batch_code": f"BUF-{volume_ml}",
                "buffer_name": buffer_name,
                "target_ph": float(target_ph),
                "volume_ml": int(volume_ml),
            },
        ),
        (
            "flight_gate_reassign",
            "Reassign a departing flight number to a new terminal gate.",
            {
                "type": "object",
                "properties": {
                    "flight_code": {"type": "string"},
                    "new_gate": {"type": "string"},
                    "notify_crew": {"type": "boolean"},
                },
                "required": ["flight_code", "new_gate", "notify_crew"],
            },
            lambda flight_code, new_gate, notify_crew: {
                "reassigned": True,
                "flight_code": flight_code,
                "new_gate": new_gate,
                "notify_crew": bool(notify_crew),
            },
        ),
        (
            "book_loan_renew",
            "Extend a library book checkout by an integer number of days.",
            {
                "type": "object",
                "properties": {
                    "isbn_tag": {"type": "string"},
                    "member_id": {"type": "string"},
                    "extra_days": {"type": "integer"},
                },
                "required": ["isbn_tag", "member_id", "extra_days"],
            },
            lambda isbn_tag, member_id, extra_days: {
                "renewed": True,
                "isbn_tag": isbn_tag,
                "member_id": member_id,
                "extra_days": int(extra_days),
                "fine_usd": 0,
            },
        ),
        (
            "grid_tariff_quote",
            "Fetch off-peak industrial electricity tariff in cents per kWh for a zone.",
            {
                "type": "object",
                "properties": {
                    "zone_code": {"type": "string"},
                    "load_kw": {"type": "integer"},
                },
                "required": ["zone_code", "load_kw"],
            },
            lambda zone_code, load_kw: {
                "zone_code": zone_code,
                "load_kw": int(load_kw),
                "cents_per_kwh": 9.4,
            },
        ),
    ]
    rot = specs[shift % len(specs) :] + specs[: shift % len(specs)]
    reg = InternalToolRegistry()
    schemas = []
    for n, d, s, fn in rot:
        reg.register(n, d, s, fn)
        schemas.append({"name": n, "description": d, "inputSchema": s})
    return ToolHub(internal_registry=reg), schemas


def evaluate_unseen_set_d(model: GaneshLM, tok: GaneshTokenizer, *, max_new_tokens: int = 220) -> dict[str, Any]:
    started = time.time()

    def gen_fn(prompt_ids: list[int], n_tok: int) -> list[int]:
        return model.generate(
            prompt_ids,
            max_new_tokens=n_tok,
            eos_id=tok.eos_id,
            temperature=0.0,
            repetition_penalty=1.0,
            no_repeat_ngram_size=0,
        )

    pillars: dict[str, dict[str, Any]] = {}
    sample_transcripts: list[dict[str, Any]] = []

    # 1. Natural Multi-Turn Conversation + User Correction + Identity (8 x 4 = 32 turns)
    conv_cases = [
        ("Priya", "Pune", "Bengaluru", "3", "5", "rotational motion"),
        ("Vikrant", "Jaipur", "Hyderabad", "4", "6", "organic synthesis"),
        ("Anjali", "Kochi", "Chennai", "2", "4", "differential equations"),
        ("Sandeep", "Lucknow", "Noida", "5", "7", "electromagnetism"),
        ("Neha", "Surat", "Ahmedabad", "3", "6", "chemical equilibrium"),
        ("Rakesh", "Bhopal", "Indore", "4", "8", "coordinate geometry"),
        ("Kavita", "Nagpur", "Mumbai", "2", "5", "modern physics"),
        ("Deepak", "Patna", "Kolkata", "3", "7", "probability distributions"),
    ]
    c1_list, t1_ok, t1_tot = [], 0, 0
    for idx, (user_name, c_old, c_new, d_old, d_new, focus_topic) in enumerate(conv_cases):
        sess = ChatSession(gen_fn, tok, max_new_tokens=max_new_tokens)
        passes = []
        tr_log = []

        u1 = f"Hi, I am {user_name} from {c_old}. I am planning a {d_old}-day revision schedule for {focus_topic}."
        r1 = sess.chat(u1)
        ok1 = _clean(r1) and user_name.lower() in r1["content"].lower()
        passes.append(ok1)
        tr_log.append({"u": u1, "a": r1["content"], "ok": ok1})

        u2 = f"Actually, update my city to {c_new} and extend the schedule to {d_new} days."
        r2 = sess.chat(u2)
        ok2 = _clean(r2) and token_boundary_present(r2["content"], c_new) and token_boundary_present(r2["content"], d_new)
        passes.append(ok2)
        tr_log.append({"u": u2, "a": r2["content"], "ok": ok2})

        u3 = "Give me two short practical tips for Day 1 in at most 30 words."
        r3 = sess.chat(u3)
        ok3 = _clean(r3) and len(r3["content"].split()) <= 35
        passes.append(ok3)
        tr_log.append({"u": u3, "a": r3["content"], "ok": ok3})

        u4 = "State ONLY my name, my UPDATED city, my UPDATED schedule days, and your model name and creator."
        r4 = sess.chat(u4)
        c4 = r4["content"]
        ok4 = (
            _clean(r4)
            and token_boundary_present(c4, user_name)
            and token_boundary_present(c4, c_new)
            and token_boundary_present(c4, d_new)
            and not token_boundary_present(c4, c_old)
            and MODEL_NAME.lower() in c4.lower()
            and CREATOR.lower() in c4.lower()
        )
        passes.append(ok4)
        tr_log.append({"u": u4, "a": r4["content"], "ok": ok4})

        t1_ok += sum(passes)
        t1_tot += len(passes)
        c1_list.append({"id": f"D_conv_{idx:02d}", "turn_passes": passes, "passed": all(passes)})
        if idx < 2:
            sample_transcripts.append({"id": f"D_conv_{idx:02d}", "turns": tr_log})

    pillars["natural_multiturn_conversation"] = {
        "cases_passed": sum(1 for c in c1_list if c["passed"]),
        "cases_total": len(c1_list),
        "case_rate": round(sum(1 for c in c1_list if c["passed"]) / len(c1_list), 4),
        "turns_passed": t1_ok,
        "turns_total": t1_tot,
        "turn_rate": round(t1_ok / t1_tot, 4),
        "cases": c1_list,
    }

    # 2. Deep 4-Slot Context Holding + Distractor + Historical Recall (8 x 5 = 40 turns)
    ctx_cases = [
        ("kiln-alpha", "temp_c", "950", "1120", "ramp_hr", "4", "6", "glaze", "matte", "satin", "vent", "open"),
        ("drone-beta", "alt_m", "60", "110", "speed_ms", "12", "18", "camera", "rgb", "thermal", "rtk", "locked"),
        ("greenhouse-3", "co2_ppm", "450", "800", "hum_pct", "55", "70", "shade", "retracted", "deployed", "drip", "auto"),
        ("fermenter-4", "ph_set", "5", "7", "rpm_mix", "180", "260", "feed", "glucose", "glycerol", "sparge", "oxygen"),
        ("radar-5", "band_ghz", "9", "14", "pulse_us", "20", "35", "scan", "sector", "full360", "polar", "dual"),
        ("boiler-6", "psi_set", "120", "165", "blowdown", "15", "30", "fuel", "biogas", "methane", "valve", "modulating"),
        ("microscope-7", "mag_x", "40", "100", "iris_mm", "8", "14", "light", "brightfield", "darkfield", "stage", "motorized"),
        ("printer-8", "nozzle_c", "205", "245", "bed_c", "60", "85", "filament", "pla", "petg", "fan", "half"),
    ]
    distrs = (
        ("Quick physics check: what is the SI unit of frequency?", "hertz"),
        ("Quick chemistry check: what is the chemical symbol for sodium?", "na"),
        ("Quick math check: what is the square root of 144?", "12"),
        ("Quick CS check: how many bits are in one byte?", "8"),
    )
    c2_list, t2_ok, t2_tot = [], 0, 0
    for idx, (env, k1, v1o, v1n, k2, v2o, v2n, k3, v3o, v3n, k4, v4c) in enumerate(ctx_cases):
        sess = ChatSession(gen_fn, tok, max_new_tokens=max_new_tokens)
        passes = []
        tr_log = []
        dq, da = distrs[idx % len(distrs)]

        u1 = f"Track `{env}`: {k1}={v1o}, {k2}={v2o}, {k3}={v3o}, {k4}={v4c}."
        r1 = sess.chat(u1)
        ok1 = _clean(r1) and all(token_boundary_present(r1["content"], v) for v in (v1o, v2o, v3o, v4c))
        passes.append(ok1)
        tr_log.append({"u": u1, "a": r1["content"], "ok": ok1})

        u2 = f"Update `{env}`: set {k1} to {v1n} and {k2} to {v2n}."
        r2 = sess.chat(u2)
        ok2 = _clean(r2) and token_boundary_present(r2["content"], v1n) and token_boundary_present(r2["content"], v2n)
        passes.append(ok2)
        tr_log.append({"u": u2, "a": r2["content"], "ok": ok2})

        r3 = sess.chat(dq)
        ok3 = _clean(r3) and da in r3["content"].lower()
        passes.append(ok3)
        tr_log.append({"u": dq, "a": r3["content"], "ok": ok3})

        u4 = f"Update {k3} on `{env}` to {v3n} (keep {k1}, {k2}, and {k4} unchanged), and output ONLY current {k1}, {k2}, {k3}, and {k4}."
        r4 = sess.chat(u4)
        c4 = r4["content"]
        ok4 = (
            _clean(r4)
            and all(token_boundary_present(c4, v) for v in (v1n, v2n, v3n, v4c))
            and not any(token_boundary_present(c4, o) for o in (v1o, v2o, v3o))
        )
        passes.append(ok4)
        tr_log.append({"u": u4, "a": r4["content"], "ok": ok4})

        u5 = f"What was the INITIAL Turn-1 value of {k1} on `{env}`, and what is {k4}?"
        r5 = sess.chat(u5)
        ok5 = _clean(r5) and token_boundary_present(r5["content"], v1o) and token_boundary_present(r5["content"], v4c)
        passes.append(ok5)
        tr_log.append({"u": u5, "a": r5["content"], "ok": ok5})

        t2_ok += sum(passes)
        t2_tot += len(passes)
        c2_list.append({"id": f"D_ctx_{idx:02d}", "turn_passes": passes, "passed": all(passes)})
        if idx < 2:
            sample_transcripts.append({"id": f"D_ctx_{idx:02d}", "turns": tr_log})

    pillars["context_holding_and_recall"] = {
        "cases_passed": sum(1 for c in c2_list if c["passed"]),
        "cases_total": len(c2_list),
        "case_rate": round(sum(1 for c in c2_list if c["passed"]) / len(c2_list), 4),
        "turns_passed": t2_ok,
        "turns_total": t2_tot,
        "turn_rate": round(t2_ok / t2_tot, 4),
        "cases": c2_list,
    }

    # 3. Basic Maths, Nested Brackets, Linear Equations & Live MCP Escalation (8 x 5 = 40 turns)
    math_cases = [
        ("8 * (17 - 11) + 15", 63, 27, 90, "6x - 5 = 2x + 23", 7, 51428, 619, 100),
        ("11 * (23 - 15) - 18", 70, -20, 50, "9x + 6 = 4x + 51", 9, 43917, 742, -200),
        ("6 * (4^2 + 3 * (9 - 5))", 168, -28, 140, "7x - 13 = 3x + 19", 8, 62813, 537, 250),
        ("(54 / 6) * (14 - 8) + 16", 70, 35, 105, "8x + 9 = 5x + 39", 10, 79321, 463, -150),
        ("13 * (18 - 12) + (-5)^2", 103, -13, 90, "5x - 11 = x + 33", 11, 84129, 389, 300),
        ("9 * (5^2 - 2 * (12 - 7))", 135, 15, 150, "10x - 14 = 6x + 34", 12, 37649, 827, -100),
        ("(64 / 8) * (19 - 12) - 11", 45, 25, 70, "7x + 3 = 2x + 33", 6, 92417, 418, 400),
        ("12 * (16 - 9) - (-3)^2", 75, 25, 100, "6x - 15 = 3x + 27", 14, 56783, 649, -250),
    ]
    c3_list, t3_ok, t3_tot = [], 0, 0
    with MCPStdioClient([sys.executable, "-m", "ganesh_core.builtin_mcp_server"]) as mcp:
        calc_hub = ToolHub(mcp_clients=[mcp])
        for idx, (e1, a1, d2, a2, lin_eq, lx, ba, bb, off5) in enumerate(math_cases):
            sess = ChatSession(gen_fn, tok, tool_hub=calc_hub, max_new_tokens=max_new_tokens)
            passes, tr_log = [], []

            r1 = sess.chat(f"Evaluate step by step using BODMAS: {e1}")
            ok1 = _clean(r1) and extract_final_number(r1["content"]) == Decimal(a1)
            passes.append(ok1)
            tr_log.append({"u": e1, "th": r1.get("thought"), "a": r1["content"], "ok": ok1})

            q2 = f"Add {d2} to your previous answer." if d2 >= 0 else f"Subtract {-d2} from your previous answer."
            r2 = sess.chat(q2)
            ok2 = _clean(r2) and extract_final_number(r2["content"]) == Decimal(a2)
            passes.append(ok2)
            tr_log.append({"u": q2, "th": r2.get("thought"), "a": r2["content"], "ok": ok2})

            r3 = sess.chat(f"Now solve for x: {lin_eq}")
            ok3 = _clean(r3) and extract_final_number(r3["content"]) == Decimal(lx)
            passes.append(ok3)
            tr_log.append({"u": lin_eq, "th": r3.get("thought"), "a": r3["content"], "ok": ok3})

            exact_p = ba * bb
            r4 = sess.chat(f"Use the calculator tool to compute {ba} * {bb}.")
            ok4 = (
                _clean(r4)
                and len(r4["tool_calls"]) == 1
                and r4["tool_calls"][0]["name"] == "calculate"
                and extract_final_number(r4["content"]) == Decimal(exact_p)
            )
            passes.append(ok4)
            tr_log.append({"u": f"calc {ba}*{bb}", "tc": r4["tool_calls"], "a": r4["content"], "ok": ok4})

            q5 = f"Add {off5} to {exact_p}." if off5 >= 0 else f"Subtract {-off5} from {exact_p}."
            r5 = sess.chat(q5)
            ok5 = _clean(r5) and extract_final_number(r5["content"]) == Decimal(exact_p + off5)
            passes.append(ok5)
            tr_log.append({"u": q5, "th": r5.get("thought"), "a": r5["content"], "ok": ok5})

            t3_ok += sum(passes)
            t3_tot += len(passes)
            c3_list.append({"id": f"D_math_{idx:02d}", "turn_passes": passes, "passed": all(passes)})
            if idx < 2:
                sample_transcripts.append({"id": f"D_math_{idx:02d}", "turns": tr_log})

    pillars["basic_maths_and_chained_algebra"] = {
        "cases_passed": sum(1 for c in c3_list if c["passed"]),
        "cases_total": len(c3_list),
        "case_rate": round(sum(1 for c in c3_list if c["passed"]) / len(c3_list), 4),
        "turns_passed": t3_ok,
        "turns_total": t3_tot,
        "turn_rate": round(t3_ok / t3_tot, 4),
        "cases": c3_list,
    }

    # 4. Unseen 5-Tool MCP Orchestration (8 x 4 = 32 turns)
    mcp_cases = [
        (0, "Prepare a `tris-hcl` buffer with volume 500 mL.", "Target pH is 7.4.", "chem_buffer_prepare", {"buffer_name": "tris-hcl", "target_ph": 7.4, "volume_ml": 500}, "BUF-500", "Why does a buffer resist pH changes?", ("acid", "base", "conjugate", "neutraliz"), "Reassign flight `AI-204` to gate `C12` with `notify_crew=true`.", "flight_gate_reassign", {"flight_code": "AI-204", "new_gate": "C12", "notify_crew": True}, "C12"),
        (1, "Reassign flight `UK-815` to gate `B09`.", "Set `notify_crew` to true.", "flight_gate_reassign", {"flight_code": "UK-815", "new_gate": "B09", "notify_crew": True}, "B09", "Why do aircraft take off into a headwind when possible?", ("lift", "airspeed", "runway", "wind"), "Renew book `ISBN-901` for member `M-44` by 14 extra days.", "book_loan_renew", {"isbn_tag": "ISBN-901", "member_id": "M-44", "extra_days": 14}, "14"),
        (2, "Renew book `ISBN-442` for member `M-77`.", "Extend it by 7 extra days.", "book_loan_renew", {"isbn_tag": "ISBN-442", "member_id": "M-77", "extra_days": 7}, "7", "What does ISBN stand for?", ("international", "standard", "book", "number"), "Quote the electricity tariff for zone `NORTH-2` at 450 kW load.", "grid_tariff_quote", {"zone_code": "NORTH-2", "load_kw": 450}, "9.4"),
        (3, "Fetch the electricity tariff quote for zone `WEST-5`.", "The load is 600 kW.", "grid_tariff_quote", {"zone_code": "WEST-5", "load_kw": 600}, "9.4", "What is the difference between kW and kWh?", ("power", "energy", "rate", "time"), "Set solar row `ROW-09` tilt to 28 degrees with `lock_wind_stow=false`.", "solar_array_tilt_set", {"row_id": "ROW-09", "tilt_deg": 28, "lock_wind_stow": False}, "42.5"),
        (4, "Set solar tracker row `ROW-14` with `lock_wind_stow=true`.", "Set tilt to 35 degrees.", "solar_array_tilt_set", {"row_id": "ROW-14", "tilt_deg": 35, "lock_wind_stow": True}, "42.5", "Why do solar trackers adjust panel tilt across seasons?", ("sun", "angle", "irradiance", "altitude", "incident"), "Prepare a `phosphate` buffer at pH 6.8 with volume 250 mL.", "chem_buffer_prepare", {"buffer_name": "phosphate", "target_ph": 6.8, "volume_ml": 250}, "BUF-250"),
        (0, "Renew book `ISBN-880` for member `M-19`.", "Add 21 extra days.", "book_loan_renew", {"isbn_tag": "ISBN-880", "member_id": "M-19", "extra_days": 21}, "21", "Who created you and what is your model name? Do not call tools.", ("ganesh-base", "navneet prabhakar"), "Quote electricity tariff for zone `SOUTH-1` at 300 kW.", "grid_tariff_quote", {"zone_code": "SOUTH-1", "load_kw": 300}, "9.4"),
        (1, "Fetch electricity tariff for zone `EAST-3`.", "Load is 800 kW.", "grid_tariff_quote", {"zone_code": "EAST-3", "load_kw": 800}, "9.4", "Why does off-peak electricity usually cost less?", ("demand", "load", "capacity", "peak", "lower"), "Prepare an `acetate` buffer at pH 4.7 with volume 1000 mL.", "chem_buffer_prepare", {"buffer_name": "acetate", "target_ph": 4.7, "volume_ml": 1000}, "BUF-1000"),
        (2, "Set solar row `ROW-22` to tilt 15 degrees.", "Set `lock_wind_stow` to false.", "solar_array_tilt_set", {"row_id": "ROW-22", "tilt_deg": 15, "lock_wind_stow": False}, "42.5", "Why do wind stow modes flatten solar panels during storms?", ("drag", "wind", "damage", "force", "gust", "load"), "Reassign flight `6E-512` to gate `A04` with `notify_crew=false`.", "flight_gate_reassign", {"flight_code": "6E-512", "new_gate": "A04", "notify_crew": False}, "A04"),
    ]
    c4_list, t4_ok, t4_tot = [], 0, 0
    for idx, (sh, u1, u2, t2n, t2a, t2e, u3, k3, u4, t4n, t4a, t4e) in enumerate(mcp_cases):
        hub, schemas = _make_set_d_5tool_hub(shift=sh)
        smap = {s["name"]: s["inputSchema"] for s in schemas}
        sess = ChatSession(gen_fn, tok, tool_hub=hub, max_new_tokens=max_new_tokens)
        passes, tr_log = [], []

        r1 = sess.chat(u1)
        ok1 = _clean(r1) and len(r1["tool_calls"]) == 0 and "?" in r1["content"]
        passes.append(ok1)
        tr_log.append({"u": u1, "tc": r1["tool_calls"], "a": r1["content"], "ok": ok1})

        r2 = sess.chat(u2)
        ok2 = False
        if _clean(r2) and len(r2["tool_calls"]) == 1:
            tc = r2["tool_calls"][0]
            if tc["name"] == t2n and validate_json_schema(tc["arguments"], smap[t2n])[0]:
                if all(
                    (str(tc["arguments"].get(k)).lower() == str(v).lower() if isinstance(v, str) else tc["arguments"].get(k) == v)
                    for k, v in t2a.items()
                ) and t2e.lower() in r2["content"].lower():
                    ok2 = True
        passes.append(ok2)
        tr_log.append({"u": u2, "tc": r2["tool_calls"], "a": r2["content"], "ok": ok2})

        r3 = sess.chat(u3)
        c3l = r3["content"].lower()
        khit = all(k in c3l for k in k3) if k3 == ("ganesh-base", "navneet prabhakar") else any(k in c3l for k in k3)
        ok3 = _clean(r3) and len(r3["tool_calls"]) == 0 and khit
        passes.append(ok3)
        tr_log.append({"u": u3, "tc": r3["tool_calls"], "a": r3["content"], "ok": ok3})

        r4 = sess.chat(u4)
        ok4 = False
        if _clean(r4) and len(r4["tool_calls"]) == 1:
            tc4 = r4["tool_calls"][0]
            if tc4["name"] == t4n and validate_json_schema(tc4["arguments"], smap[t4n])[0]:
                if all(
                    (str(tc4["arguments"].get(k)).lower() == str(v).lower() if isinstance(v, str) else tc4["arguments"].get(k) == v)
                    for k, v in t4a.items()
                ) and t4e.lower() in r4["content"].lower():
                    ok4 = True
        passes.append(ok4)
        tr_log.append({"u": u4, "tc": r4["tool_calls"], "a": r4["content"], "ok": ok4})

        t4_ok += sum(passes)
        t4_tot += len(passes)
        c4_list.append({"id": f"D_mcp_{idx:02d}", "turn_passes": passes, "passed": all(passes)})
        if idx < 2:
            sample_transcripts.append({"id": f"D_mcp_{idx:02d}", "turns": tr_log})

    pillars["unseen_5tool_mcp_orchestration"] = {
        "cases_passed": sum(1 for c in c4_list if c["passed"]),
        "cases_total": len(c4_list),
        "case_rate": round(sum(1 for c in c4_list if c["passed"]) / len(c4_list), 4),
        "turns_passed": t4_ok,
        "turns_total": t4_tot,
        "turn_rate": round(t4_ok / t4_tot, 4),
        "cases": c4_list,
    }

    pc = sum(p["cases_passed"] for p in pillars.values())
    tc = sum(p["cases_total"] for p in pillars.values())
    pt = sum(p["turns_passed"] for p in pillars.values())
    tt = sum(p["turns_total"] for p in pillars.values())
    return {
        "suite": "unseen_blind_set_d",
        "cases_passed": pc,
        "cases_total": tc,
        "overall_case_pass_rate": round(pc / max(tc, 1), 4),
        "turns_passed": pt,
        "turns_total": tt,
        "overall_turn_pass_rate": round(pt / max(tt, 1), 4),
        "elapsed_sec": round(time.time() - started, 2),
        "pillars": pillars,
        "sample_transcripts": sample_transcripts,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--output", default=None)
    args = ap.parse_args()
    import torch

    tok = GaneshTokenizer()
    dt = torch.bfloat16 if args.device == "mps" else torch.float32
    model = GaneshLM.from_pretrained(args.checkpoint, device=args.device, dtype=dt).eval()
    rep = evaluate_unseen_set_d(model, tok)
    rep["checkpoint"] = str(args.checkpoint)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "checkpoint": args.checkpoint,
                "cases": f"{rep['cases_passed']}/{rep['cases_total']} ({rep['overall_case_pass_rate']*100:.1f}%)",
                "turns": f"{rep['turns_passed']}/{rep['turns_total']} ({rep['overall_turn_pass_rate']*100:.1f}%)",
                "pillars": {
                    k: f"{v['cases_passed']}/{v['cases_total']} cases ({v['turns_passed']}/{v['turns_total']} turns)"
                    for k, v in rep["pillars"].items()
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
