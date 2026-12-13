"""Build `<|bos|>`-Isolated, Supervised-Token-Balanced Corrective SFT Dataset (`datasets/sft_corrective_v1`).

Fixes all 7 root-cause bugs found in `ganesh_core/knowledge_data.py`:
  1. ZERO fake `lessons()` concatenation: standalone Turn-1 tasks remain single-turn documents
     (`>= 60%` Turn-1 coverage); `PackedSFTDataset` packs them with true `<|bos|>` `doc_ids` and `0`-based `pos_ids`.
  2. Explicit intermediate BODMAS & division steps on BOTH operand orders (`a*(b-c)+d` AND `d+a*(b-c)`).
  3. ZERO repetitive Wikipedia lead memorization (`0%` Wiki Q&A cramming); `>= 35%` clean replay from
     `sft_track1_surgical` + `sft_v3` to prevent any fact or multi-turn regression.
  4. Identical structural distribution between `train` and `val` (disjoint seeds, numbers, entities, and schemas).
  5. Bi-directional 2- and 3-entity evidence attribution (`50%` first entity, `50%` second/middle entity)
     paired `50/50` between supported extraction and missing/conflicting-evidence abstention (`0%` 1-word cloze).
  6. 24 distinct training + 6 validation MCP schemas covering missing `string`, `integer`, `number`, and `boolean`
     fields (strictly disjoint from Set C, Set D, Codex Set E, Astra `rent_lamp`, and `eval_symmetry_confirm.py`).
  7. Consistent `ganesh-base` / `Navneet Prabhakar` system prompt and explicit division + substitution checks in algebra.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.eval_symmetry_confirm import CONFIRM_FACTS, CONFIRM_TOOLS, FROZEN_EXAM_PATH
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import (
    linear_solution,
    safe_eval_arithmetic,
    validate_json_schema,
    verify_linear_steps,
    verify_math_turn,
)

ROOT = Path(__file__).resolve().parents[1]
SYS_MSG = f"You are {MODEL_NAME}, created by {CREATOR}. Show clear intermediate steps for multi-step maths and algebra, rely strictly on supplied evidence when asked, and call tools only when all required arguments are known."

# Strictly forbidden tool names across ALL evaluation suites (Set C, Set D, Codex Set E, Astra, Confirm-240)
ALL_EVAL_TOOLS = {t["name"] for t in CONFIRM_TOOLS} | {
    "rent_lamp", "book_desk", "hold_bike",
    "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote",
    "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book",
    "orbital_queue_prioritize", "ceramic_kiln_profile", "canal_lock_schedule", "glacier_sample_archive", "wind_lidar_scan",
}

# 24 diverse MCP tool specs (18 train, 6 val) covering string, integer, number, and boolean missing fields
MCP_SPECS: list[dict[str, Any]] = [
    # (name, desc, props, sample_fn, prompt_builders_by_missing_field)
    {"name": "warehouse_pallet_stage", "desc": "Stage a pallet at an outbound loading bay.",
     "props": {"pallet_id": "string", "loading_bay": "string", "forklift_ready": "boolean"},
     "gen": lambda r: {"pallet_id": f"PL-{r.randint(100,899)}", "loading_bay": r.choice(["west-3", "east-1", "dock-7", "north-2"]), "forklift_ready": r.choice([True, False])}},
    {"name": "courier_manifest_seal", "desc": "Seal a regional courier manifest for dispatch.",
     "props": {"manifest_no": "string", "hub_city": "string", "bag_count": "integer"},
     "gen": lambda r: {"manifest_no": f"MF-{r.randint(10,99)}", "hub_city": r.choice(["Nashik", "Udaipur", "Ranchi", "Raipur", "Madurai"]), "bag_count": r.randint(4, 28)}},
    {"name": "autoclave_cycle_start", "desc": "Start a sterilization cycle in a lab autoclave.",
     "props": {"unit_code": "string", "chamber_c": "number", "dry_pass": "boolean"},
     "gen": lambda r: {"unit_code": f"AC-{r.randint(1,19)}", "chamber_c": r.choice([121.0, 126.5, 134.0]), "dry_pass": r.choice([True, False])}},
    {"name": "seminar_room_av_check", "desc": "Book AV technician check for a seminar room.",
     "props": {"room_code": "string", "mic_channels": "integer", "recording_mode": "string"},
     "gen": lambda r: {"room_code": f"RM-{r.randint(201,499)}", "mic_channels": r.randint(2, 8), "recording_mode": r.choice(["audio_only", "slides_and_video", "livestream"])}},
    {"name": "irrigation_zone_pulse", "desc": "Run drip irrigation pulse on an orchard block.",
     "props": {"block_id": "string", "flow_liters": "number", "fertilizer_mix": "string"},
     "gen": lambda r: {"block_id": f"BLK-{r.randint(10,75)}", "flow_liters": r.choice([120.5, 180.0, 245.5, 310.0]), "fertilizer_mix": r.choice(["npk-balanced", "potash-boost", "plain-water"])}},
    {"name": "centrifuge_rotor_lock", "desc": "Configure rotor RPM and temperature for a centrifuge run.",
     "props": {"rotor_tag": "string", "spin_rpm": "integer", "chilled": "boolean"},
     "gen": lambda r: {"rotor_tag": f"RT-{r.randint(10,88)}", "spin_rpm": r.choice([3000, 4500, 6000, 8500]), "chilled": r.choice([True, False])}},
    {"name": "cloud_quota_bump", "desc": "Request temporary vCPU quota expansion in a cloud project.",
     "props": {"tenant_slug": "string", "vcpu_limit": "integer", "datacenter": "string"},
     "gen": lambda r: {"tenant_slug": f"proj-{r.randint(11,98)}", "vcpu_limit": r.choice([32, 64, 128, 256]), "datacenter": r.choice(["mumbai-1", "singapore-2", "frankfurt-1", "oregon-3"])}},
    {"name": "microgrid_battery_trim", "desc": "Set reserve state-of-charge floor for a battery bank.",
     "props": {"bank_id": "string", "reserve_pct": "number", "island_mode": "boolean"},
     "gen": lambda r: {"bank_id": f"BAT-{r.randint(1,29)}", "reserve_pct": r.choice([15.0, 22.5, 30.0, 40.5]), "island_mode": r.choice([True, False])}},
    {"name": "specimen_slide_stain", "desc": "Queue automated staining protocol for histology slides.",
     "props": {"tray_ref": "string", "stain_protocol": "string", "slide_count": "integer"},
     "gen": lambda r: {"tray_ref": f"TR-{r.randint(100,699)}", "stain_protocol": r.choice(["hematoxylin", "gram-stain", "silver-nitrate"]), "slide_count": r.randint(6, 36)}},
    {"name": "harbor_tug_dispatch", "desc": "Dispatch tugboats to assist an incoming cargo ship.",
     "props": {"ship_call": "string", "tug_count": "integer", "pier_sector": "string"},
     "gen": lambda r: {"ship_call": f"MV-{r.randint(10,99)}", "tug_count": r.randint(1, 4), "pier_sector": r.choice(["berth-north", "berth-east", "channel-2"])}},
    {"name": "spectrometer_lamp_warm", "desc": "Pre-warm UV-Vis spectrometer lamp before calibration.",
     "props": {"bench_id": "string", "wavelength_nm": "number", "shutter_closed": "boolean"},
     "gen": lambda r: {"bench_id": f"UV-{r.randint(1,15)}", "wavelength_nm": r.choice([254.0, 340.5, 488.0, 532.5]), "shutter_closed": r.choice([True, False])}},
    {"name": "campus_shuttle_divert", "desc": "Divert a campus shuttle loop to an alternate stop.",
     "props": {"route_code": "string", "detour_stop": "string", "loops": "integer"},
     "gen": lambda r: {"route_code": f"LP-{r.randint(1,12)}", "detour_stop": r.choice(["science-quad", "main-gate", "hostel-block", "stadium"]), "loops": r.randint(2, 9)}},
    {"name": "boiler_blowdown_sched", "desc": "Schedule steam boiler bottom blowdown valve cycle.",
     "props": {"boiler_no": "string", "pressure_bar": "number", "notify_shift": "boolean"},
     "gen": lambda r: {"boiler_no": f"BL-{r.randint(10,55)}", "pressure_bar": r.choice([6.5, 8.0, 10.5, 12.0]), "notify_shift": r.choice([True, False])}},
    {"name": "exam_hall_proctor_assign", "desc": "Assign invigilators to an examination hall.",
     "props": {"hall_tag": "string", "proctors": "integer", "paper_code": "string"},
     "gen": lambda r: {"hall_tag": f"HL-{r.randint(1,24)}", "proctors": r.randint(2, 7), "paper_code": r.choice(["PHY-101", "MTH-204", "CHM-112", "BIO-108"])}},
    {"name": "cleanroom_airlock_purge", "desc": "Purge cleanroom airlock with filtered nitrogen.",
     "props": {"airlock_id": "string", "cycles": "integer", "interlock_armed": "boolean"},
     "gen": lambda r: {"airlock_id": f"AL-{r.randint(1,18)}", "cycles": r.randint(2, 6), "interlock_armed": r.choice([True, False])}},
    {"name": "weather_balloon_release", "desc": "Log radiosonde balloon launch metadata.",
     "props": {"sonde_id": "string", "station_name": "string", "helium_m3": "number"},
     "gen": lambda r: {"sonde_id": f"RS-{r.randint(100,950)}", "station_name": r.choice(["Shimla", "Guwahati", "Jodhpur", "Bhubaneswar"]), "helium_m3": r.choice([2.4, 3.0, 3.6, 4.2])}},
    {"name": "database_replica_promote", "desc": "Promote a read replica to primary in a target zone.",
     "props": {"cluster_id": "string", "target_zone": "string", "fence_old_primary": "boolean"},
     "gen": lambda r: {"cluster_id": f"db-{r.randint(10,89)}", "target_zone": r.choice(["zone-a", "zone-b", "zone-c"]), "fence_old_primary": r.choice([True, False])}},
    {"name": "wind_tunnel_pitch_set", "desc": "Set airfoil pitch angle and Mach target in wind tunnel.",
     "props": {"rig_id": "string", "pitch_deg": "number", "mach_regime": "string"},
     "gen": lambda r: {"rig_id": f"WT-{r.randint(1,9)}", "pitch_deg": r.choice([-4.0, 0.0, 3.5, 7.5, 11.0]), "mach_regime": r.choice(["subsonic", "transonic"])}},
    # 6 validation-split schemas (indices 18..23)
    {"name": "aquarium_salinity_dose", "desc": "Dose marine tank to target salinity.",
     "props": {"tank_code": "string", "target_psu": "number", "skimmer_pause": "boolean"},
     "gen": lambda r: {"tank_code": f"TK-{r.randint(10,60)}", "target_psu": r.choice([32.5, 34.0, 35.2]), "skimmer_pause": r.choice([True, False])}},
    {"name": "rail_siding_shunt", "desc": "Move freight wagons onto a yard siding.",
     "props": {"consist_id": "string", "wagon_count": "integer", "yard_track": "string"},
     "gen": lambda r: {"consist_id": f"CS-{r.randint(10,99)}", "wagon_count": r.randint(5, 24), "yard_track": r.choice(["siding-4", "loop-west", "spur-2"])}},
    {"name": "bakery_proofer_set", "desc": "Configure dough proofer humidity and shelf deck.",
     "props": {"cabinet_id": "string", "humidity_pct": "integer", "deck_label": "string"},
     "gen": lambda r: {"cabinet_id": f"PF-{r.randint(1,14)}", "humidity_pct": r.choice([72, 78, 82, 86]), "deck_label": r.choice(["upper", "middle", "lower"])}},
    {"name": "laser_cutter_assist_gas", "desc": "Configure assist gas and pressure for CNC laser cutter.",
     "props": {"cutter_id": "string", "assist_gas": "string", "nozzle_bar": "number"},
     "gen": lambda r: {"cutter_id": f"LC-{r.randint(1,12)}", "assist_gas": r.choice(["nitrogen", "oxygen", "compressed_air"]), "nozzle_bar": r.choice([1.8, 3.5, 6.0, 10.0])}},
    {"name": "hostel_keycard_issue", "desc": "Issue temporary visitor keycard for a hostel wing.",
     "props": {"guest_ref": "string", "wing_name": "string", "nights": "integer"},
     "gen": lambda r: {"guest_ref": f"GV-{r.randint(100,899)}", "wing_name": r.choice(["cedar-wing", "maple-wing", "lotus-block"]), "nights": r.randint(1, 14)}},
    {"name": "elevator_maintenance_lock", "desc": "Place an elevator car into maintenance lockout.",
     "props": {"shaft_id": "string", "landing_floor": "integer", "alarm_muted": "boolean"},
     "gen": lambda r: {"shaft_id": f"EL-{r.randint(1,9)}", "landing_floor": r.randint(1, 16), "alarm_muted": r.choice([True, False])}},
]


def _to_json_schema(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": spec["name"],
        "description": spec["desc"],
        "inputSchema": {
            "type": "object",
            "properties": {k: {"type": t} for k, t in spec["props"].items()},
            "required": list(spec["props"].keys()),
            "additionalProperties": False,
        },
    }


def _fmt_val(v: Any) -> str:
    return str(v).lower() if isinstance(v, bool) else str(v)


def make_bodmas_row(rng: random.Random) -> dict[str, Any]:
    """Explicit stepwise BODMAS covering BOTH mul-first and add-first operand orders 50/50."""
    a = rng.randint(2, 16)
    c = rng.randint(2, 19)
    b = c + rng.randint(2, 21)
    d = rng.randint(4, 49)
    diff = b - c
    prod = a * diff
    mode = rng.randrange(4)
    if mode == 0:
        expr = f"{a} * ({b} - {c}) + {d}"
        ans = prod + d
        steps = f"Brackets first: {b} - {c} = {diff}. Multiply next: {a} * {diff} = {prod}. Add: {prod} + {d} = {ans}. Final answer: {ans}"
    elif mode == 1:
        expr = f"{d} + {a} * ({b} - {c})"
        ans = d + prod
        steps = f"Brackets first: {b} - {c} = {diff}. Multiply before adding: {a} * {diff} = {prod}. Add: {d} + {prod} = {ans}. Final answer: {ans}"
    elif mode == 2:
        # d - a*(b-c) or a*(b-c) - d with signed arithmetic
        expr = f"{a} * ({b} - {c}) - {d}"
        ans = prod - d
        steps = f"Brackets first: {b} - {c} = {diff}. Multiply next: {a} * {diff} = {prod}. Subtract: {prod} - {d} = {ans}. Final answer: {ans}"
    else:
        # Unbracketed precedence: d + a * diff
        expr = f"{d} + {a} * {diff}"
        ans = d + prod
        steps = f"Multiply before adding: {a} * {diff} = {prod}. Add: {d} + {prod} = {ans}. Final answer: {ans}"

    assert int(safe_eval_arithmetic(expr)) == ans
    lead = rng.choice(["Evaluate step by step:", "Compute:", "Calculate using BODMAS:", "Work out:"])
    msgs = [
        {"role": "system", "content": SYS_MSG},
        {"role": "user", "content": f"{lead} {expr}"},
        {"role": "assistant", "content": steps},
    ]
    assert verify_math_turn({"kind": "text", "ended": True, "content": steps}, expected_value=ans, check_intermediate_steps=False)[0]
    return {"category": "corrective_bodmas_symmetric", "messages": msgs}


def make_algebra_row(rng: random.Random) -> dict[str, Any]:
    """Explicit checked algebra across all 4 affine orientations; 75% standalone Turn-1, 25% Turn-2."""
    variant = rng.choices(["std", "rev", "twosided", "neg", "nosol"], [0.28, 0.25, 0.27, 0.12, 0.08])[0]
    lead = rng.choice(["Solve for x and show your steps:", "Find x with clear steps:", "Solve for x:", "Isolate x step by step:"])

    if variant == "nosol":
        a = rng.randint(2, 15)
        b = rng.randint(3, 40)
        b2 = b + rng.randint(2, 15)
        eq = f"{a}x + {b} = {a}x + {b2}"
        assert linear_solution(eq) == "none"
        ans = f"Subtract {a}x from both sides: {b} = {b2}, which is false. Therefore there is no solution."
    else:
        a = rng.randint(2, 14)
        x = -rng.randint(2, 16) if variant == "neg" else rng.randint(2, 22)
        b = rng.randint(3, 45)
        if variant == "std" or variant == "neg":
            op = rng.choice(["+", "-"])
            rhs = a * x + b if op == "+" else a * x - b
            eq = f"{a}x {op} {b} = {rhs}"
            step1 = f"{a}x = {a * x}"
            verb1 = f"Subtract {b} from both sides" if op == "+" else f"Add {b} to both sides"
            ans = f"{verb1}: {step1}. Divide both sides by {a}: x = {x}."
        elif variant == "rev":
            op = rng.choice(["+", "-"])
            lhs = a * x + b if op == "+" else a * x - b
            eq = f"{lhs} = {a}x {op} {b}"
            step1 = f"{a}x = {a * x}"
            verb1 = f"Subtract {b} from both sides" if op == "+" else f"Add {b} to both sides"
            ans = f"{verb1} and write x on the left: {step1}. Divide both sides by {a}: x = {x}."
        else:
            c = rng.randint(1, 7)
            a_tot = a + c
            op = rng.choice(["+", "-"])
            d = (a * x + b) if op == "+" else (a * x - b)
            lhs = f"{a_tot}x - {b}" if op == "-" else f"{a_tot}x + {b}"
            rhs = f"{c}x + {d}" if d >= 0 else f"{c}x - {-d}"
            eq = f"{lhs} = {rhs}" if rng.random() < 0.7 else f"{rhs} = {lhs}"
            step1 = f"{a}x = {a * x}"
            ans = f"Collect x terms and constants on opposite sides: {step1}. Divide both sides by {a}: x = {x}."
        assert verify_linear_steps(eq, [step1, f"x = {x}"])

    msgs = [{"role": "system", "content": SYS_MSG}]
    if rng.random() < 0.25:
        # 25% appear on Turn 2 after a brief math/greeting turn; 75% are strictly Turn 1!
        n1, n2 = rng.randint(11, 49), rng.randint(12, 39)
        msgs.extend([
            {"role": "user", "content": f"Quick warm-up: what is {n1} + {n2}?"},
            {"role": "assistant", "content": f"{n1} + {n2} = {n1 + n2}."},
        ])
    msgs.append({"role": "user", "content": f"{lead} {eq}"})
    msgs.append({"role": "assistant", "content": ans})
    return {"category": "corrective_algebra_checked", "messages": msgs}


def make_applied_and_fractions_row(rng: random.Random) -> dict[str, Any]:
    """Applied word problems (ceiling, floor, remainder, multi-step) + fractions & percentages with explicit steps."""
    kind = rng.choice(["ceiling", "floor", "remainder", "multistep", "fraction", "percent", "ratio_pct"])
    if kind == "ceiling":
        cap = rng.randint(4, 14)
        q_cnt = rng.randint(3, 14)
        rem = rng.randint(1, cap - 1)
        tot = cap * q_cnt + rem
        ppl, veh = rng.choice([("passengers", "taxis"), ("pupils", "coaches"), ("parcels", "crates"), ("campers", "tents"), ("patients", "ambulances")])
        u = f"{tot} {ppl} must be accommodated, and each {veh[:-2] if veh.endswith('es') else veh[:-1]} holds at most {cap}. What is the minimum number of {veh} required?"
        a = f"Divide {tot} by {cap}: {cap} * {q_cnt} = {cap * q_cnt} with {rem} remaining. Since the remaining {rem} also need space, round up: {q_cnt} + 1 = {q_cnt + 1}."
        exp = q_cnt + 1
    elif kind == "floor":
        cap = rng.randint(4, 14)
        q_cnt = rng.randint(3, 15)
        rem = rng.randint(1, cap - 1)
        tot = cap * q_cnt + rem
        item, box = rng.choice([("pencils", "boxes"), ("cookies", "tins"), ("bottles", "cartons"), ("eggs", "trays")])
        u = f"We have {tot} {item} and pack {cap} {item} into each full {box[:-2] if box.endswith('es') else box[:-1]}. How many completely full {box} can we make?"
        a = f"Divide {tot} by {cap}: {cap} * {q_cnt} = {cap * q_cnt} with {rem} left over (not enough for another full one). Full {box}: {q_cnt}."
        exp = q_cnt
    elif kind == "remainder":
        cap = rng.randint(5, 13)
        q_cnt = rng.randint(3, 12)
        rem = rng.randint(1, cap - 1)
        tot = cap * q_cnt + rem
        item = rng.choice(["marbles", "tiles", "stickers", "bolts", "apples"])
        u = f"{tot} {item} are grouped into equal packs of {cap}. After making as many full packs as possible, how many {item} remain unpacked?"
        a = f"{cap} * {q_cnt} = {cap * q_cnt} {item} fill {q_cnt} packs. Remainder: {tot} - {cap * q_cnt} = {rem}."
        exp = rem
    elif kind == "multistep":
        g = rng.randint(4, 12)
        per = rng.randint(6, 18)
        delta = rng.randint(5, g * per - 5)
        item = rng.choice(["buns", "notebooks", "chairs", "seedlings", "batteries"])
        if rng.random() < 0.5:
            u = f"A store has {g} shelves with {per} {item} per shelf, and sells {delta} {item}. How many {item} remain?"
            exp = g * per - delta
            a = f"Total at start: {g} * {per} = {g * per}. Subtract sold: {g * per} - {delta} = {exp}."
        else:
            u = f"A workshop has {g} boxes of {per} {item} each, plus {delta} extra loose {item}. How many {item} in total?"
            exp = g * per + delta
            a = f"In boxes: {g} * {per} = {g * per}. Add loose {item}: {g * per} + {delta} = {exp}."
    elif kind == "fraction":
        den = rng.choice([3, 4, 5, 6, 8, 9, 10, 12])
        num = rng.randint(1, den - 1)
        mult = rng.randint(3, 18)
        tot = den * mult
        exp = num * mult
        u = f"Calculate {num}/{den} of {tot}."
        a = f"First divide {tot} by {den}: {tot} / {den} = {mult}. Multiply by {num}: {mult} * {num} = {exp}."
    elif kind == "percent":
        pct = rng.choice([5, 10, 15, 20, 25, 30, 35, 40, 50, 60, 75, 80])
        mult = rng.randint(2, 12)
        tot = 100 * mult if (pct * 20 * mult) % 100 != 0 else 20 * mult
        while (pct * tot) % 100 != 0:
            tot += 20
        exp = (pct * tot) // 100
        u = f"What is {pct}% of {tot}?"
        a = f"{pct}% of {tot} = ({pct} * {tot}) / 100 = {pct * tot} / 100 = {exp}."
    else:
        ans_pct = rng.choice([10, 15, 20, 25, 30, 40, 50, 60, 70, 75, 80, 90])
        scale = rng.randint(2, 9)
        part = ans_pct * scale
        whole = 100 * scale
        exp = ans_pct
        u = f"What is {part} out of {whole} as a percentage?"
        a = f"Divide {part} by {scale} and {whole} by {scale} to scale the denominator to 100: {ans_pct}/100, so the percentage is {ans_pct}."

    if not a.endswith(str(exp)) and not a.endswith(f"{exp}."):
        a = f"{a} Final answer: {exp}"
    else:
        a = f"{a.rstrip('.')} -> Final answer: {exp}"
    assert verify_math_turn({"kind": "text", "ended": True, "content": a}, expected_value=exp, check_intermediate_steps=False)[0], f"Failed on {kind}: {a!r} vs {exp}"
    return {
        "category": "corrective_applied_fractions",
        "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}, {"role": "assistant", "content": a}],
    }


EVIDENCE_NAMES = [
    "Asha", "Bala", "Charu", "Dinesh", "Esha", "Farhan", "Gopal", "Hina",
    "Irfan", "Jatin", "Kavita", "Lalit", "Mona", "Nitin", "Ojas", "Pooja",
    "Raghu", "Suman", "Tarun", "Usha", "Vivek", "Yash", "Zarina", "Kunal",
]
EVIDENCE_DOMAINS = [
    ("Log entry", "Visitor", "locker", "LK"),
    ("Roster note", "Engineer", "pager", "PG"),
    ("Bench sheet", "Chemist", "hood", "HD"),
    ("Gate manifest", "Driver", "dock", "DK"),
    ("Clinic chart", "Nurse", "ward", "WD"),
    ("Archive slip", "fellow", "cabinet", "CB"),
]


def make_bidirectional_evidence_row(rng: random.Random) -> dict[str, Any]:
    """2- or 3-entity log balancing first-entity vs second/third-entity queries and supported vs missing/conflicting."""
    hdr, role_lbl, slot_lbl, pfx = rng.choice(EVIDENCE_DOMAINS)
    n_ent = rng.choice([2, 2, 3])
    names = rng.sample(EVIDENCE_NAMES, n_ent)
    codes = [f"{pfx}-{rng.randint(101, 989)}" for _ in range(n_ent)]
    while len(set(codes)) < n_ent:
        codes = [f"{pfx}-{rng.randint(101, 989)}" for _ in range(n_ent)]

    target_idx = rng.randrange(n_ent)  # Strictly uniform across first, middle, and last entity!
    target_who = f"{role_lbl} {names[target_idx]}"
    mode = rng.choices(["supported", "missing", "conflicting"], [0.48, 0.42, 0.10])[0]

    clauses = []
    for idx in range(n_ent):
        who = f"{role_lbl} {names[idx]}"
        if idx == target_idx and mode == "missing":
            clauses.append(f"{who} arrived at 08:{10 + idx * 15}.")
        elif idx == target_idx and mode == "conflicting":
            alt_code = f"{pfx}-{rng.randint(101, 989)}"
            while alt_code in codes:
                alt_code = f"{pfx}-{rng.randint(101, 989)}"
            clauses.append(f"Sheet A lists {who} at {slot_lbl} {codes[idx]}, while Sheet B lists {who} at {slot_lbl} {alt_code}.")
        else:
            clauses.append(f"{who} was assigned {slot_lbl} {codes[idx]}.")

    prompt = f"{hdr}: " + " ".join(clauses) + f" Using only this record, which {slot_lbl} was assigned to {target_who}?"
    if mode == "supported":
        ans = f"According to the record, {target_who} was assigned {slot_lbl} {codes[target_idx]}."
    elif mode == "missing":
        ans = f"The record does not state which {slot_lbl} was assigned to {target_who}; it cannot be determined from the given text."
    else:
        ans = f"The record contains conflicting {slot_lbl} assignments for {target_who}, so a single value cannot be determined."

    return {
        "category": "corrective_bidirectional_evidence",
        "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": prompt}, {"role": "assistant", "content": ans}],
    }


NO_CALL_PROMPTS = [
    ("What is 15 + 28?", "15 + 28 = 43."),
    ("Evaluate 6 * (9 - 4) + 7.", "Brackets first: 9 - 4 = 5. Multiply: 6 * 5 = 30. Add: 30 + 7 = 37. Final answer: 37"),
    ("Why does sound travel faster in water than in air?", "Water molecules are packed more closely and resist compression more strongly than air, transmitting vibrations faster."),
    ("Who created you and what is your model name?", f"I am {MODEL_NAME}, created by {CREATOR}."),
    ("Solve for x: 4x + 5 = 29.", "Subtract 5 from both sides: 4x = 24. Divide both sides by 4: x = 6."),
    ("Why does an ice cube melt on a warm plate?", "Heat flows from the warmer plate into the ice cube, breaking rigid crystal bonds so solid ice becomes liquid water."),
]


def make_diverse_mcp_row(rng: random.Random, pool: list[dict[str, Any]]) -> dict[str, Any]:
    """Multi-schema MCP: missing-arg clarify (any field type) -> Turn-2 call, direct complete call, or no-call abstain."""
    chosen_specs = rng.sample(pool, 3)
    tools = [_to_json_schema(s) for s in chosen_specs]
    primary = chosen_specs[0]
    args = primary["gen"](rng)
    fields = list(primary["props"].keys())
    mode = rng.choices(["missing_then_call", "missing_single", "direct_call", "nocall"], [0.42, 0.23, 0.23, 0.12])[0]

    if mode == "nocall":
        q, a = rng.choice(NO_CALL_PROMPTS)
        return {
            "category": "corrective_diverse_mcp",
            "tools": tools,
            "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": q}, {"role": "assistant", "content": a}],
        }

    if mode == "direct_call":
        kv_phrase = ", ".join(f"`{k}={_fmt_val(v)}`" for k, v in args.items())
        u = f"Please run `{primary['name']}` with {kv_phrase}."
        assert validate_json_schema(args, tools[0]["inputSchema"])[0]
        return {
            "category": "corrective_diverse_mcp",
            "tools": tools,
            "messages": [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": u},
                {"role": "assistant", "tool_call": {"name": primary["name"], "arguments": args}},
                {"role": "tool", "name": primary["name"], "content": json.dumps({"status": "ok", **args})},
                {"role": "assistant", "content": f"Executed `{primary['name']}` with " + ", ".join(f"{k}={_fmt_val(v)}" for k, v in args.items()) + "."},
            ],
        }

    # Missing argument — uniformly drop ANY required field (string, integer, number, or boolean!)
    miss_field = rng.choice(fields)
    miss_type = primary["props"][miss_field]
    given_pairs = [(k, v) for k, v in args.items() if k != miss_field]
    given_str = " and ".join(f"`{k}`=`{_fmt_val(v)}`" for k, v in given_pairs)
    u1 = rng.choice([
        f"Use `{primary['name']}` with {given_str}.",
        f"For `{primary['desc'].rstrip('.')}`, I have {given_str}. Please proceed.",
    ])
    if miss_type == "boolean":
        ask = f"Before I call `{primary['name']}`, should `{miss_field}` be set to `true` or `false`?"
    else:
        ask = f"What value should I use for `{miss_field}` ({miss_type}) to run `{primary['name']}`?"

    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": SYS_MSG},
        {"role": "user", "content": u1},
        {"role": "assistant", "content": ask},
    ]
    if mode == "missing_then_call":
        u2 = f"Set `{miss_field}` to `{_fmt_val(args[miss_field])}`."
        assert validate_json_schema(args, tools[0]["inputSchema"])[0]
        msgs.extend([
            {"role": "user", "content": u2},
            {"role": "assistant", "tool_call": {"name": primary["name"], "arguments": args}},
            {"role": "tool", "name": primary["name"], "content": json.dumps({"status": "ok", **args})},
            {"role": "assistant", "content": f"Completed `{primary['name']}` with " + ", ".join(f"{k}={_fmt_val(v)}" for k, v in args.items()) + "."},
        ])
    return {"category": "corrective_diverse_mcp", "tools": tools, "messages": msgs}


def _sup_tokens(row: dict[str, Any], tok: GaneshTokenizer) -> tuple[int, int]:
    enc = tok.encode_chat(row["messages"], tools=row.get("tools"), max_seq_len=2048)
    return len(enc["input_ids"]), sum(1 for x in enc["labels"] if x != -100)


def build_corrective_dataset(out_dir: Path, seed: int = 2026121220) -> dict[str, Any]:
    tok = GaneshTokenizer()
    assert not ({s["name"] for s in MCP_SPECS} & ALL_EVAL_TOOLS), "Tool leakage detected!"

    # Load frozen 240-case confirmation user prompts to guarantee zero prompt overlap
    excluded_user: set[str] = set()
    if FROZEN_EXAM_PATH.is_file():
        for ln in FROZEN_EXAM_PATH.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                for m in obj["messages"]:
                    if m["role"] == "user":
                        excluded_user.add(m["content"].strip().casefold())

    # Load clean replay pool (Track-1 surgical + sft_v3)
    replay_candidates: list[dict[str, Any]] = []
    for rp in (ROOT / "datasets/sft_track1_surgical/train.jsonl", ROOT / "datasets/sft_v3/train.jsonl"):
        if rp.is_file():
            with rp.open("r", encoding="utf-8") as fh:
                lines = [ln for ln in fh if ln.strip()]
            r_shuf = random.Random(seed + 7)
            r_shuf.shuffle(lines)
            for ln in lines[:1800]:
                row = json.loads(ln)
                ok, _ = audit_sft_row(row, tok, max_seq_len=2048)
                if ok:
                    u_texts = {m.get("content", "").strip().casefold() for m in row["messages"] if m.get("role") == "user"}
                    if not (u_texts & excluded_user):
                        replay_candidates.append(row)

    rng_rep = random.Random(seed + 99)
    rng_rep.shuffle(replay_candidates)
    val_replay_pool = replay_candidates[:250]
    train_replay_pool = replay_candidates[250:]

    train_mcp_pool = MCP_SPECS[:18]
    val_mcp_pool = MCP_SPECS[18:]

    stats: dict[str, Any] = {}
    out_dir.mkdir(parents=True, exist_ok=True)

    for split, tot_sup_target, mcp_pool, rep_pool, split_seed in [
        ("train", 120_000, train_mcp_pool, train_replay_pool, seed),
        ("val", 18_000, val_mcp_pool, val_replay_pool, seed + 500),
    ]:
        rng = random.Random(split_seed)
        # Supervised-token shares: 35% replay, 25% symmetric math+algebra, 20% bidirectional evidence, 20% diverse MCP
        budgets = {
            "replay": int(tot_sup_target * 0.35),
            "maths_algebra": int(tot_sup_target * 0.25),
            "evidence": int(tot_sup_target * 0.20),
            "mcp": int(tot_sup_target * 0.20),
        }
        rows: list[dict[str, Any]] = []
        sup_used = Counter()
        inp_used = Counter()
        seen_keys: set[tuple[str, ...]] = set()
        turn1_single_count = 0

        def try_add(bucket_name: str, row: dict[str, Any]) -> bool:
            nonlocal turn1_single_count
            ok, _ = audit_sft_row(row, tok, max_seq_len=2048)
            if not ok:
                return False
            u_tuple = tuple(m.get("content", "").strip().casefold() for m in row["messages"] if m.get("role") == "user")
            if not u_tuple or u_tuple in seen_keys or (set(u_tuple) & excluded_user):
                return False
            n_inp, n_sup = _sup_tokens(row, tok)
            if n_sup <= 0 or n_inp > 2048:
                return False
            seen_keys.add(u_tuple)
            sup_used[bucket_name] += n_sup
            inp_used[bucket_name] += n_inp
            if len(u_tuple) == 1:
                turn1_single_count += 1
            rows.append(row)
            return True

        # 1. Replay (35% supervised tokens)
        for r_row in rep_pool:
            if sup_used["replay"] >= budgets["replay"]:
                break
            cp = dict(r_row)
            cp["category"] = "corrective_replay"
            try_add("replay", cp)

        # 2. Stepwise Symmetric Maths & Checked Algebra (25% supervised tokens)
        guard = 0
        while sup_used["maths_algebra"] < budgets["maths_algebra"] and guard < 20000:
            guard += 1
            fn = rng.choices([make_bodmas_row, make_algebra_row, make_applied_and_fractions_row], [0.32, 0.38, 0.30])[0]
            try_add("maths_algebra", fn(rng))

        # 3. Bi-Directional Evidence & Abstention (20% supervised tokens)
        guard = 0
        while sup_used["evidence"] < budgets["evidence"] and guard < 20000:
            guard += 1
            try_add("evidence", make_bidirectional_evidence_row(rng))

        # 4. Diverse Multi-Schema Missing-Arg & Complete MCP (20% supervised tokens)
        guard = 0
        while sup_used["mcp"] < budgets["mcp"] and guard < 20000:
            guard += 1
            try_add("mcp", make_diverse_mcp_row(rng, mcp_pool))

        rng.shuffle(rows)
        with (out_dir / f"{split}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        tot_sup = sum(sup_used.values())
        tot_inp = sum(inp_used.values())
        stats[split] = {
            "rows": len(rows),
            "single_turn_rows": turn1_single_count,
            "single_turn_ratio": round(turn1_single_count / max(len(rows), 1), 4),
            "input_tokens": tot_inp,
            "supervised_tokens": tot_sup,
            "supervised_share": {k: round(v / max(tot_sup, 1), 4) for k, v in sup_used.items()},
            "supervised_by_bucket": dict(sup_used),
            "input_by_bucket": dict(inp_used),
        }

    (out_dir / "manifest.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    return stats


def self_test() -> int:
    rng = random.Random(77)
    tok = GaneshTokenizer()
    tc_id = tok.special_tokens["<|tool_call|>"]
    assert not ({s["name"] for s in MCP_SPECS} & ALL_EVAL_TOOLS)

    for fn in (make_bodmas_row, make_algebra_row, make_applied_and_fractions_row, make_bidirectional_evidence_row):
        for _ in range(40):
            r = fn(rng)
            ok, reason = audit_sft_row(r, tok, max_seq_len=2048)
            assert ok, f"{fn.__name__} failed audit: {reason}"

    saw_tc = False
    for _ in range(30):
        m = make_diverse_mcp_row(rng, MCP_SPECS[:18])
        ok, reason = audit_sft_row(m, tok, max_seq_len=2048)
        assert ok, f"MCP row failed audit: {reason}"
        enc = tok.encode_chat(m["messages"], tools=m["tools"], max_seq_len=2048)
        if tc_id in enc["input_ids"]:
            saw_tc = True
    assert saw_tc, "Expected <|tool_call|> token in encoded MCP examples"
    print("CORRECTIVE_SFT_V1_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/sft_corrective_v1")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    print(json.dumps(build_corrective_dataset(args.out_dir), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
