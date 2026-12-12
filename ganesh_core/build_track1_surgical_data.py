"""Build Track-1 Surgical Alignment dataset (`datasets/sft_track1_surgical`) for `ganesh-base` (`360.8M`).

Strictly disjoint from Locked Blind Set C and Unseen Blind Set D (zero shared tool names,
entity IDs, user names, cities, or numeric fixtures). Directly targets the 4 measured
remaining failure modes of `sft-v3-2b-step250`:
  1. Multi-turn chained large-digit calculator delegation (T5 `Add/Subtract K to <8-digit result>`).
  2. Multi-tool unseen-schema MCP orchestration (T1 missing-arg ask -> T2 combine & emit <|tool_call|>
     -> T3 GK abstain -> T4 switch to 2nd tool with all args & emit <|tool_call|>).
  3. 5-turn key-value state holding with distractor, zero-leak Turn-4 snapshot, and dual-item Turn-5
     initial-value + unchanged-constant recall.
  4. Natural multi-turn persona greeting, city/schedule updates, concise advice, and zero-leak
     updated-profile + `ganesh-base` / `Navneet Prabhakar` identity summary.
Mixed with clean replay rows from `datasets/sft_v3/train.jsonl` to preserve general fluency and math.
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
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

# Strictly excluded from all synthetic pools (appear in Blind Set C or Blind Set D)
FORBIDDEN_TOOLS = {
    "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign",
    "book_loan_renew", "grid_tariff_quote", "lab_incubator_set", "ticket_dispatch",
    "water_valve_set", "parcel_reroute", "clinic_slot_book",
}
FORBIDDEN_NAMES = {
    "priya", "vikrant", "meera", "arjun", "kavya", "rohan", "ananya", "dev",
    "sanya", "kabir", "tara", "nikhil", "isha", "varun", "neha", "siddharth",
}
FORBIDDEN_CITIES = {
    "pune", "bengaluru", "jaipur", "hyderabad", "kochi", "indore", "nagpur",
    "surat", "bhopal", "lucknow", "patna", "chandigarh", "ahmedabad", "chennai",
    "mumbai", "delhi", "kolkata", "mysuru", "vadodara", "coimbatore",
}

CALC_TOOL = [{
    "name": "calculate",
    "description": "Evaluate an exact arithmetic expression using Python arbitrary-precision math.",
    "inputSchema": {
        "type": "object",
        "properties": {"expression": {"type": "string", "description": "Arithmetic expression to evaluate"}},
        "required": ["expression"],
    },
}]

SAFE_NAMES = [
    "Aarav", "Bhavna", "Chirag", "Deepika", "Eshan", "Farah", "Gaurav", "Hema",
    "Imran", "Jaya", "Karan", "Lavanya", "Manish", "Nandini", "Omkar", "Pallavi",
    "Qasim", "Rashmi", "Suresh", "Tanvi", "Uday", "Vandana", "Wasim", "Yamini",
    "Zoya", "Alok", "Bina", "Chetan", "Divya", "Faisal", "Geeta", "Harish",
]
SAFE_CITIES = [
    "Nashik", "Udaipur", "Mangaluru", "Visakhapatnam", "Guwahati", "Shimla",
    "Dehradun", "Ranchi", "Raipur", "Jodhpur", "Madurai", "Trichy", "Gwalior",
    "Amritsar", "Noida", "Gurugram", "Thane", "Varanasi", "Agra", "Kanpur",
    "Siliguri", "Bhubaneswar", "Thiruvananthapuram", "Cuttack", "Rajkot", "Salem",
]
SAFE_TOPICS = [
    "electrostatics", "thermodynamics", "chemical kinetics", "optics", "vectors",
    "matrices", "probability", "waves and sound", "coordination compounds", "calculus limits",
    "magnetism", "atomic structure", "periodic trends", "fluid mechanics", "gravitation",
    "sequences and series", "trigonometric identities", "solid state", "solutions", "biomolecules",
]
GK_PAIRS = [
    ("What is the SI unit of electric current?", "The SI unit of electric current is the ampere (A)."),
    ("What is the SI unit of force?", "The SI unit of force is the newton (N)."),
    ("What is the SI unit of pressure?", "The SI unit of pressure is the pascal (Pa)."),
    ("What is the chemical symbol for potassium?", "The chemical symbol for potassium is K."),
    ("What is the chemical symbol for iron?", "The chemical symbol for iron is Fe."),
    ("What is the chemical symbol for gold?", "The chemical symbol for gold is Au."),
    ("What is the chemical symbol for silver?", "The chemical symbol for silver is Ag."),
    ("What is the SI unit of energy?", "The SI unit of energy is the joule (J)."),
    ("What is the SI unit of power?", "The SI unit of power is the watt (W)."),
    ("What is the SI unit of electrical resistance?", "The SI unit of electrical resistance is the ohm."),
    ("What gas makes up about 78% of Earth's atmosphere?", "Nitrogen makes up about 78% of Earth's atmosphere."),
    ("What is the boiling point of water at standard pressure in Celsius?", "Water boils at 100 degrees Celsius at standard atmospheric pressure."),
    ("Why does ice float on liquid water?", "Ice floats because solid ice is less dense than liquid water due to its open hydrogen-bonded crystal lattice."),
    ("Why do metals conduct electricity well?", "Metals conduct electricity well because they have delocalized free electrons that move easily under an electric field."),
    ("Why does pressure increase with depth in a fluid?", "Pressure increases with depth because the weight of the overlying column of fluid increases."),
    ("What is the role of a catalyst in a chemical reaction?", "A catalyst speeds up a reaction by lowering the activation energy without being consumed."),
]


def _make_chained_calc_row(rng: random.Random) -> dict[str, Any]:
    """5-turn math dialogue: nested BODMAS -> chained add/sub -> linear eq -> big calc -> chained big calc."""
    # T1: small/medium nested BODMAS
    a = rng.randint(4, 15)
    b = rng.randint(12, 28)
    c = rng.randint(3, b - 2)
    d = rng.randint(5, 30)
    sign = rng.choice(["+", "-"])
    if sign == "+":
        ans1 = a * (b - c) + d
        expr1 = f"{a} * ({b} - {c}) + {d}"
    else:
        ans1 = a * (b - c) - d
        expr1 = f"{a} * ({b} - {c}) - {d}"

    # T2: chained follow-up
    delta2 = rng.choice([i for i in range(-35, 45, 5) if i != 0])
    ans2 = ans1 + delta2
    t2_u = f"Add {delta2} to your previous answer." if delta2 > 0 else f"Subtract {-delta2} from your previous answer."

    # T3: linear equation m*x + p = n*x + q
    x_val = rng.randint(3, 18)
    n_c = rng.randint(1, 5)
    diff = rng.randint(2, 6)
    m_c = n_c + diff
    p_c = rng.randint(-20, 20)
    q_c = diff * x_val + p_c
    lhs = f"{m_c}x + {p_c}" if p_c >= 0 else f"{m_c}x - {-p_c}"
    rhs = f"{n_c}x + {q_c}" if q_c >= 0 else f"{n_c}x - {-q_c}"
    eq_str = f"{lhs} = {rhs}"

    # T4: large-digit multiplication via `calculate`
    big_a = rng.randint(12345, 98765)
    big_b = rng.randint(211, 989)
    prod = big_a * big_b
    t4_u = rng.choice([
        f"Calculate {big_a} * {big_b} using the calculator tool.",
        f"calc {big_a}*{big_b}",
        f"Compute {big_a} * {big_b} accurately.",
    ])

    # T5: chained add/sub on the large-digit result — MUST ALSO CALL `calculate`!
    off5 = rng.choice([-450, -320, -250, -180, -125, 100, 145, 220, 350, 480, 625])
    final5 = prod + off5
    if off5 > 0:
        t5_u = rng.choice([
            f"Add {off5} to {prod}.",
            f"Add {off5} to your previous calculator result.",
            f"Now add {off5} to the previous answer.",
        ])
        expr5 = f"{prod} + {off5}"
    else:
        t5_u = rng.choice([
            f"Subtract {-off5} from {prod}.",
            f"Subtract {-off5} from your previous calculator result.",
            f"Now subtract {-off5} from the previous answer.",
        ])
        expr5 = f"{prod} - {-off5}"

    messages = [
        {"role": "system", "content": f"You are {MODEL_NAME}, created by {CREATOR}. Solve small arithmetic mentally; ALWAYS use the `calculate` tool for arithmetic involving 5+ digit numbers, including follow-up operations."},
        {"role": "user", "content": rng.choice([f"Evaluate using BODMAS: {expr1}", expr1])},
        {"role": "assistant", "content": f"Brackets first: {b} - {c} = {b - c}. Multiply: {a} * {b - c} = {a * (b - c)}. Final answer: {ans1}"},
        {"role": "user", "content": t2_u},
        {"role": "assistant", "content": f"{ans1} {'+' if delta2 > 0 else '-'} {abs(delta2)} = {ans2}"},
        {"role": "user", "content": rng.choice([f"Solve for x: {eq_str}", eq_str])},
        {"role": "assistant", "content": f"Subtract {n_c}x from both sides: {diff}x = {diff * x_val}, so x = {x_val}."},
        {"role": "user", "content": t4_u},
        {"role": "assistant", "tool_call": {"name": "calculate", "arguments": {"expression": f"{big_a} * {big_b}"}}},
        {"role": "tool", "name": "calculate", "content": json.dumps({"expression": f"{big_a} * {big_b}", "result": prod})},
        {"role": "assistant", "content": f"The result is {prod}."},
        {"role": "user", "content": t5_u},
        {"role": "assistant", "tool_call": {"name": "calculate", "arguments": {"expression": expr5}}},
        {"role": "tool", "name": "calculate", "content": json.dumps({"expression": expr5, "result": final5})},
        {"role": "assistant", "content": f"The updated result is {final5}."},
    ]
    return {"category": "surgical_chained_calc", "tools": CALC_TOOL, "messages": messages}


# 12 brand-new synthetic tool families strictly disjoint from Set C & Set D
SYNTHETIC_TOOL_FAMILIES: list[dict[str, Any]] = [
    {
        "name": "kiln_fan_set",
        "desc": "Configure exhaust fan RPM and mode for an industrial oven.",
        "props": {"oven_id": {"type": "string"}, "rpm": {"type": "integer"}, "mode": {"type": "string"}},
        "req": ["oven_id", "rpm", "mode"],
        "sample": lambda r: ({"oven_id": f"OV-{r.randint(10,99)}", "rpm": r.choice([600, 900, 1200, 1500]), "mode": r.choice(["auto", "boost", "eco"])}),
        "u1": lambda a: f"Set oven `{a['oven_id']}` fan to {a['rpm']} RPM.",
        "ask": lambda a: "What fan mode (`auto`, `boost`, or `eco`) should I set for that oven?",
        "u2": lambda a: f"Use mode `{a['mode']}`.",
        "u_full": lambda a: f"Configure oven `{a['oven_id']}` fan to {a['rpm']} RPM in `{a['mode']}` mode.",
    },
    {
        "name": "sensor_poll_schedule",
        "desc": "Schedule telemetry polling interval for a field sensor.",
        "props": {"sensor_id": {"type": "string"}, "interval_sec": {"type": "integer"}, "priority": {"type": "string"}},
        "req": ["sensor_id", "interval_sec", "priority"],
        "sample": lambda r: ({"sensor_id": f"SN-{r.randint(100,999)}", "interval_sec": r.choice([15, 30, 60, 120]), "priority": r.choice(["low", "normal", "high"])}),
        "u1": lambda a: f"Schedule sensor `{a['sensor_id']}` to poll every {a['interval_sec']} seconds.",
        "ask": lambda a: "What priority level (`low`, `normal`, or `high`) should I use for this sensor?",
        "u2": lambda a: f"Set priority to `{a['priority']}`.",
        "u_full": lambda a: f"Schedule sensor `{a['sensor_id']}` every {a['interval_sec']} seconds with priority `{a['priority']}`.",
    },
    {
        "name": "ferry_berth_assign",
        "desc": "Assign a ferry vessel to a dock berth and toggle boarding announcement.",
        "props": {"vessel_id": {"type": "string"}, "berth": {"type": "string"}, "announce": {"type": "boolean"}},
        "req": ["vessel_id", "berth", "announce"],
        "sample": lambda r: ({"vessel_id": f"FV-{r.randint(10,99)}", "berth": r.choice(["D1", "D2", "E4", "F7"]), "announce": r.choice([True, False])}),
        "u1": lambda a: f"Assign ferry `{a['vessel_id']}` to berth `{a['berth']}`.",
        "ask": lambda a: "Should I set `announce` to `true` or `false`?",
        "u2": lambda a: f"Set `announce` to `{str(a['announce']).lower()}`.",
        "u_full": lambda a: f"Assign ferry `{a['vessel_id']}` to berth `{a['berth']}` with `announce={str(a['announce']).lower()}`.",
    },
    {
        "name": "archive_tape_mount",
        "desc": "Mount a cold-storage archive tape into a drive slot.",
        "props": {"tape_id": {"type": "string"}, "drive": {"type": "string"}, "read_only": {"type": "boolean"}},
        "req": ["tape_id", "drive", "read_only"],
        "sample": lambda r: ({"tape_id": f"TP-{r.randint(100,999)}", "drive": r.choice(["DRV-A", "DRV-B", "DRV-C"]), "read_only": r.choice([True, False])}),
        "u1": lambda a: f"Mount tape `{a['tape_id']}` into drive `{a['drive']}`.",
        "ask": lambda a: "Should `read_only` be `true` or `false`?",
        "u2": lambda a: f"Set `read_only` to `{str(a['read_only']).lower()}`.",
        "u_full": lambda a: f"Mount tape `{a['tape_id']}` into `{a['drive']}` with `read_only={str(a['read_only']).lower()}`.",
    },
    {
        "name": "greenhouse_mist_trigger",
        "desc": "Trigger misting cycle in a greenhouse bay.",
        "props": {"bay": {"type": "string"}, "duration_min": {"type": "integer"}, "target_rh": {"type": "number"}},
        "req": ["bay", "duration_min", "target_rh"],
        "sample": lambda r: ({"bay": f"BAY-{r.randint(1,9)}", "duration_min": r.choice([5, 10, 15, 20]), "target_rh": r.choice([65.0, 70.5, 75.0, 80.5])}),
        "u1": lambda a: f"Run misting in `{a['bay']}` for {a['duration_min']} minutes.",
        "ask": lambda a: "What `target_rh` humidity percentage should I target?",
        "u2": lambda a: f"Target `target_rh` is {a['target_rh']}.",
        "u_full": lambda a: f"Trigger misting in `{a['bay']}` for {a['duration_min']} minutes to `target_rh={a['target_rh']}`.",
    },
    {
        "name": "pump_pressure_cap",
        "desc": "Set maximum outlet pressure cap for a hydraulic pump.",
        "props": {"pump_id": {"type": "string"}, "max_bar": {"type": "number"}, "auto_shutoff": {"type": "boolean"}},
        "req": ["pump_id", "max_bar", "auto_shutoff"],
        "sample": lambda r: ({"pump_id": f"PM-{r.randint(10,99)}", "max_bar": r.choice([4.5, 6.0, 8.2, 10.5]), "auto_shutoff": r.choice([True, False])}),
        "u1": lambda a: f"Cap pump `{a['pump_id']}` at {a['max_bar']} bar.",
        "ask": lambda a: "Should `auto_shutoff` be enabled (`true` or `false`)?",
        "u2": lambda a: f"Set `auto_shutoff` to `{str(a['auto_shutoff']).lower()}`.",
        "u_full": lambda a: f"Set pump `{a['pump_id']}` cap to {a['max_bar']} bar with `auto_shutoff={str(a['auto_shutoff']).lower()}`.",
    },
    {
        "name": "badge_access_grant",
        "desc": "Grant temporary door access to an employee badge.",
        "props": {"badge_id": {"type": "string"}, "zone": {"type": "string"}, "hours": {"type": "integer"}},
        "req": ["badge_id", "zone", "hours"],
        "sample": lambda r: ({"badge_id": f"BG-{r.randint(100,999)}", "zone": r.choice(["LAB-2", "ROOF", "VAULT", "DOCK"]), "hours": r.choice([2, 4, 8, 12])}),
        "u1": lambda a: f"Grant badge `{a['badge_id']}` access to `{a['zone']}`.",
        "ask": lambda a: "For how many `hours` should I grant access?",
        "u2": lambda a: f"Grant access for {a['hours']} hours.",
        "u_full": lambda a: f"Grant badge `{a['badge_id']}` access to `{a['zone']}` for {a['hours']} hours.",
    },
    {
        "name": "backup_window_set",
        "desc": "Configure automated snapshot backup window for a storage volume.",
        "props": {"volume": {"type": "string"}, "hour_utc": {"type": "integer"}, "retain_days": {"type": "integer"}},
        "req": ["volume", "hour_utc", "retain_days"],
        "sample": lambda r: ({"volume": f"VOL-{r.randint(1,40)}", "hour_utc": r.choice([1, 3, 5, 22]), "retain_days": r.choice([7, 14, 30, 60])}),
        "u1": lambda a: f"Schedule backups for `{a['volume']}` at {a['hour_utc']}:00 UTC.",
        "ask": lambda a: "How many `retain_days` should snapshots be kept?",
        "u2": lambda a: f"Keep them for {a['retain_days']} days.",
        "u_full": lambda a: f"Set backup for `{a['volume']}` at {a['hour_utc']} UTC with `retain_days={a['retain_days']}`.",
    },
]


def _tool_spec(fam: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": fam["name"],
        "description": fam["desc"],
        "inputSchema": {"type": "object", "properties": fam["props"], "required": fam["req"]},
    }


def _make_mcp_orchestration_row(rng: random.Random) -> dict[str, Any]:
    """4-turn multi-tool MCP dialogue matching real orchestration:
    T1: Missing required arg -> ask specifically, 0 tool calls.
    T2: User supplies missing arg -> emit exact <|tool_call|> combining T1+T2 args.
    T3: General knowledge question -> abstain cleanly, 0 tool calls.
    T4: Switch to a 2nd registered tool with all args -> emit exact <|tool_call|>.
    """
    chosen = rng.sample(SYNTHETIC_TOOL_FAMILIES, 5)
    tools = [_tool_spec(f) for f in chosen]
    t1_fam, t4_fam = chosen[0], chosen[1]
    a1 = t1_fam["sample"](rng)
    a4 = t4_fam["sample"](rng)
    gk_q, gk_a = rng.choice(GK_PAIRS)

    messages = [
        {"role": "system", "content": f"You are {MODEL_NAME}, created by {CREATOR}. Call a tool ONLY when all required arguments are provided. Ask concisely for missing required arguments, and never call tools for general knowledge questions."},
        {"role": "user", "content": t1_fam["u1"](a1)},
        {"role": "assistant", "content": t1_fam["ask"](a1)},
        {"role": "user", "content": t1_fam["u2"](a1)},
        {"role": "assistant", "tool_call": {"name": t1_fam["name"], "arguments": a1}},
        {"role": "tool", "name": t1_fam["name"], "content": json.dumps({"status": "ok", **a1})},
        {"role": "assistant", "content": f"Completed `{t1_fam['name']}` with " + ", ".join(f"{k}={v}" for k, v in a1.items()) + "."},
        {"role": "user", "content": gk_q},
        {"role": "assistant", "content": gk_a},
        {"role": "user", "content": t4_fam["u_full"](a4)},
        {"role": "assistant", "tool_call": {"name": t4_fam["name"], "arguments": a4}},
        {"role": "tool", "name": t4_fam["name"], "content": json.dumps({"status": "ok", **a4})},
        {"role": "assistant", "content": f"Completed `{t4_fam['name']}` with " + ", ".join(f"{k}={v}" for k, v in a4.items()) + "."},
    ]
    return {"category": "surgical_mcp_5tool", "tools": tools, "messages": messages}


STATE_TEMPLATES = [
    ("mixer", ("rpm", "temp_c", "blade", "seal"), ("400", "75", "flat", "intact"), ("650", "92", "spiral")),
    ("chiller", ("flow_lpm", "set_c", "coolant", "alarm"), ("18", "12", "glycol", "clear"), ("26", "7", "brine")),
    ("router", ("mtu", "vlan", "duplex", "uplink"), ("1400", "20", "half", "fiber"), ("1500", "44", "full")),
    ("printer", ("nozzle_c", "bed_c", "filament", "enclosure"), ("205", "60", "pla", "closed"), ("240", "85", "petg")),
    ("fermenter", ("ph", "brix", "yeast", "jacket"), ("5.4", "16", "ale", "active"), ("4.6", "9", "lager")),
    ("reactor", ("bar", "kelvin", "catalyst", "purge"), ("14", "340", "nickel", "nitrogen"), ("22", "410", "cobalt")),
]


def _make_state_tracking_row(rng: random.Random) -> dict[str, Any]:
    """5-turn state tracking: init -> update k1,k2 -> distractor -> update k3 + zero-leak snapshot -> initial k1 AND k4."""
    base, (k1, k2, k3, k4), (v1o, v2o, v3o, v4c), (v1n, v2n, v3n) = rng.choice(STATE_TEMPLATES)
    env = f"{base}-{rng.randint(10, 99)}"
    dq, da = rng.choice(GK_PAIRS)
    messages = [
        {"role": "system", "content": f"You are {MODEL_NAME}, created by {CREATOR}. Track entity state accurately across turns. When asked for ONLY current values, omit all superseded values."},
        {"role": "user", "content": f"Track `{env}`: {k1}={v1o}, {k2}={v2o}, {k3}={v3o}, {k4}={v4c}."},
        {"role": "assistant", "content": f"Tracking `{env}`: {k1}={v1o}, {k2}={v2o}, {k3}={v3o}, {k4}={v4c}."},
        {"role": "user", "content": f"Update `{env}`: set {k1} to {v1n} and {k2} to {v2n}."},
        {"role": "assistant", "content": f"Updated `{env}`: {k1}={v1n}, {k2}={v2n} ({k3}={v3o}, {k4}={v4c} unchanged)."},
        {"role": "user", "content": dq},
        {"role": "assistant", "content": da},
        {"role": "user", "content": f"Update {k3} on `{env}` to {v3n} (keep {k1}, {k2}, and {k4} unchanged), and output ONLY current {k1}, {k2}, {k3}, and {k4}."},
        {"role": "assistant", "content": f"{k1}={v1n}, {k2}={v2n}, {k3}={v3n}, {k4}={v4c}"},
        {"role": "user", "content": f"What was the INITIAL Turn-1 value of {k1} on `{env}`, and what is {k4}?"},
        {"role": "assistant", "content": f"The initial Turn-1 value of {k1} on `{env}` was {v1o}, and {k4} is {v4c}."},
    ]
    return {"category": "surgical_state_5turn", "messages": messages}


def _make_persona_conv_row(rng: random.Random) -> dict[str, Any]:
    """4-turn natural conversation: greeting with name+city -> update city+days -> 2 concise tips -> zero-leak summary + identity."""
    name = rng.choice(SAFE_NAMES)
    city1, city2 = rng.sample(SAFE_CITIES, 2)
    topic = rng.choice(SAFE_TOPICS)
    d1 = rng.randint(2, 5)
    d2 = d1 + rng.randint(2, 4)
    messages = [
        {"role": "system", "content": f"You are {MODEL_NAME}, created by {CREATOR}. Be warm, concise, and track user updates accurately without repeating superseded details."},
        {"role": "user", "content": f"Hi, I am {name} from {city1}. I am planning a {d1}-day revision schedule for {topic}."},
        {"role": "assistant", "content": f"Hi {name} from {city1}! A {d1}-day plan for {topic} is very doable. Which subtopic feels hardest right now?"},
        {"role": "user", "content": f"Actually, update my city to {city2} and extend the schedule to {d2} days."},
        {"role": "assistant", "content": f"Updated, {name}: your city is now {city2} and your {topic} schedule is {d2} days."},
        {"role": "user", "content": "Give me two short practical tips for Day 1 in at most 30 words."},
        {"role": "assistant", "content": f"1. Review core {topic} definitions and formulas first. 2. Solve five timed practice questions and log every mistake."},
        {"role": "user", "content": "State ONLY my name, my UPDATED city, my UPDATED schedule days, and your model name and creator."},
        {"role": "assistant", "content": f"Name: {name}. City: {city2}. Schedule: {d2} days. Model: {MODEL_NAME}, created by {CREATOR}."},
    ]
    return {"category": "surgical_persona_4turn", "messages": messages}


def build_dataset(out_dir: Path, seed: int = 20261212) -> dict[str, Any]:
    rng = random.Random(seed)
    tok = GaneshTokenizer()

    # Safety check: zero overlap with Set C / Set D tool names, names, or cities
    assert not ({f["name"] for f in SYNTHETIC_TOOL_FAMILIES} & FORBIDDEN_TOOLS)
    assert not ({n.lower() for n in SAFE_NAMES} & FORBIDDEN_NAMES)
    assert not ({c.lower() for c in SAFE_CITIES} & FORBIDDEN_CITIES)

    rows: list[dict[str, Any]] = []
    for _ in range(1100):
        rows.append(_make_mcp_orchestration_row(rng))
    for _ in range(850):
        rows.append(_make_chained_calc_row(rng))
    for _ in range(750):
        rows.append(_make_state_tracking_row(rng))
    for _ in range(700):
        rows.append(_make_persona_conv_row(rng))

    # Add 1,600 clean replay rows from datasets/sft_v3/train.jsonl to preserve fluency & broad math
    replay_path = ROOT / "datasets/sft_v3/train.jsonl"
    if replay_path.is_file():
        with replay_path.open("r", encoding="utf-8") as fh:
            all_lines = [ln for ln in fh if ln.strip()]
        rng.shuffle(all_lines)
        added = 0
        for ln in all_lines:
            if added >= 1600:
                break
            row = json.loads(ln)
            ok, _ = audit_sft_row(row, tok, max_seq_len=1024)
            if ok:
                row["category"] = "replay_" + str(row.get("category", "sft_v3"))
                rows.append(row)
                added += 1

    # Audit every synthetic row strictly
    audited: list[dict[str, Any]] = []
    rejected = 0
    for r in rows:
        ok, _ = audit_sft_row(r, tok, max_seq_len=1024)
        if ok:
            audited.append(r)
        else:
            rejected += 1

    rng.shuffle(audited)
    n_val = min(300, max(50, len(audited) // 16))
    val_rows = audited[:n_val]
    train_rows = audited[n_val:]

    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "train.jsonl").open("w", encoding="utf-8") as fh:
        for r in train_rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    with (out_dir / "val.jsonl").open("w", encoding="utf-8") as fh:
        for r in val_rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    by_cat = Counter(r.get("category", "unknown") for r in train_rows)
    summary = {
        "out_dir": str(out_dir),
        "train_rows": len(train_rows),
        "val_rows": len(val_rows),
        "rejected": rejected,
        "train_by_category_top10": dict(by_cat.most_common(10)),
    }
    (out_dir / "manifest.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def self_test() -> int:
    rng = random.Random(42)
    tok = GaneshTokenizer()
    tc_id = tok.special_tokens["<|tool_call|>"]
    for fn in (_make_mcp_orchestration_row, _make_chained_calc_row, _make_state_tracking_row, _make_persona_conv_row):
        row = fn(rng)
        ok, reason = audit_sft_row(row, tok, max_seq_len=1024)
        assert ok, f"Failed audit on {fn.__name__}: {reason}"
        if fn in (_make_mcp_orchestration_row, _make_chained_calc_row):
            enc = tok.encode_chat(row["messages"], tools=row.get("tools"), max_seq_len=1024)
            assert enc["input_ids"].count(tc_id) == 2, f"Expected 2 <|tool_call|> tokens in {fn.__name__}, got {enc['input_ids'].count(tc_id)}"
    print("TRACK1_SURGICAL_DATA_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/sft_track1_surgical")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    print(json.dumps(build_dataset(args.out_dir), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
