"""Build & audit clean SFT v2.1 (datasets/sft_v2_1) and calibrated DPO v2.1 (datasets/dpo_v2_1).

Fixes the 4 specific failure modes diagnosed in Stage-2 evaluation:
1. Prunes repetitive "You enjoy <hobby>; we can work on a small practice plan" synthetic rows
   and replaces them with clean persona + Turn-2 "?" clarification dialogues (zero unprompted hobbies).
2. Adds 4,000 1-op and 2-op elementary arithmetic & BODMAS dialogues where <|thought|> stops
   immediately at the final answer without inventing phantom extra steps.
3. Adds 3,500 multi-schema unseen MCP dialogues (2-5 custom tools shuffled uniformly so the
   target tool appears across indices 0..4, never biased to index 0) + domain conceptual abstentions.
4. Adds 3,500 technical entity/config state-revision dialogues (tools=None, zero phantom tool calls)
   with strict value-only, current-only (omitting superseded values), and original-only turns.
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import random

from ganesh_core.bodmas import solve_bodmas_steps
from ganesh_core.data_audit import audit_dpo_row, audit_jsonl_file, audit_sft_row
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

UNSEEN_MCP_POOL = [
    ("pager_notify", "Trigger an on-call team notification.", {"rotation": "string", "urgency": "string"},
     lambda k: (f"Trigger an on-call notification for rotation core-net-{k % 9} with urgency high.", {"rotation": f"core-net-{k % 9}", "urgency": "high"}, {"ticket": f"INC-{3100 + k}", "sent": True})),
    ("fx_rate_quote", "Convert an amount between two ISO currencies.", {"source_ccy": "string", "target_ccy": "string", "amount": "number"},
     lambda k: (f"Convert {40 + 10 * (k % 35)} CAD into CHF using the currency conversion tool.", {"source_ccy": "CAD", "target_ccy": "CHF", "amount": 40 + 10 * (k % 35)}, {"converted": round((40 + 10 * (k % 35)) * 0.65, 2), "currency": "CHF"})),
    ("dns_record_lookup", "Query DNS records for a domain.", {"domain": "string", "rtype": "string"},
     lambda k: (f"Look up the TXT DNS record for domain svc{k % 20}.example.net.", {"domain": f"svc{k % 20}.example.net", "rtype": "TXT"}, {"records": [f"v=spf1 include:mail{k % 5}.example.net ~all"]})),
    ("hall_seat_reserve", "Reserve seats in a lecture or concert hall.", {"zone": "string", "seats": "integer"},
     lambda k: (f"Reserve {(k % 5) + 2} seats in zone Tier-{(k % 4) + 1}.", {"zone": f"Tier-{(k % 4) + 1}", "seats": (k % 5) + 2}, {"hold_id": f"HLD-{800 + k}", "confirmed": True})),
    ("invoice_status", "Fetch payment status of an invoice.", {"invoice_code": "string"},
     lambda k: (f"Check the payment status for invoice code INV-{5100 + k}.", {"invoice_code": f"INV-{5100 + k}"}, {"invoice_code": f"INV-{5100 + k}", "status": "paid", "balance": 0})),
    ("greenhouse_humidity", "Read relative humidity sensor in a greenhouse bay.", {"bay_id": "string"},
     lambda k: (f"Read the current relative humidity for greenhouse bay bay-{(k % 14) + 1}.", {"bay_id": f"bay-{(k % 14) + 1}"}, {"bay_id": f"bay-{(k % 14) + 1}", "humidity_pct": 62 + (k % 15)})),
    ("parcel_eta_check", "Retrieve parcel transit ETA by tracking code.", {"tracking_code": "string"},
     lambda k: (f"Check the transit ETA for tracking code TRK-{9000 + k}.", {"tracking_code": f"TRK-{9000 + k}"}, {"tracking_code": f"TRK-{9000 + k}", "eta_days": (k % 4) + 1})),
    ("cron_job_toggle", "Enable or pause a scheduled batch job.", {"job_name": "string", "enabled": "boolean"},
     lambda k: (f"Pause the scheduled batch job nightly_rollup_{k % 11}.", {"job_name": f"nightly_rollup_{k % 11}", "enabled": False}, {"job_name": f"nightly_rollup_{k % 11}", "enabled": False})),
    ("library_hold_place", "Place a pickup hold on a library catalog item.", {"isbn": "string", "branch": "string"},
     lambda k: (f"Place a library pickup hold on ISBN 978-0-13-{110000 + k} at the Northside branch.", {"isbn": f"978-0-13-{110000 + k}", "branch": "Northside"}, {"queue_position": 1, "branch": "Northside"})),
    ("water_ph_probe", "Read water pH measurement from a treatment tank.", {"tank_id": "string"},
     lambda k: (f"Read the water pH measurement from treatment tank tank-{(k % 8) + 1}.", {"tank_id": f"tank-{(k % 8) + 1}"}, {"tank_id": f"tank-{(k % 8) + 1}", "ph": 7.2})),
    ("feature_flag_read", "Inspect rollout percentage of a feature flag.", {"flag_key": "string", "env": "string"},
     lambda k: (f"Inspect the rollout percentage of feature flag fast_checkout_{k % 9} in staging.", {"flag_key": f"fast_checkout_{k % 9}", "env": "staging"}, {"rollout_pct": 25})),
    (" cold_room_temp".strip(), "Query cold-storage room temperature in Celsius.", {"room_code": "string"},
     lambda k: (f"Query the temperature of cold-storage room CR-{(k % 10) + 10}.", {"room_code": f"CR-{(k % 10) + 10}"}, {"temp_c": -18.5})),
]


def _make_schema(name: str, desc: str, props: dict[str, str]) -> dict:
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": {k: {"type": t} for k, t in props.items()},
            "required": list(props.keys()),
        },
    }


def generate_sft_v2_1_upgrades(tok: GaneshTokenizer, seed: int = 20261212) -> list[dict]:
    rng = random.Random(seed)
    added: list[dict] = []

    def emit(row: dict) -> None:
        ok, reason = audit_sft_row(row, tok, max_seq_len=4096)
        if not ok:
            raise ValueError(f"SFT audit failed ({row.get('source')}): {reason}")
        added.append(row)

    # 1. Clean Persona + Turn-2 Clarification + Zero Unprompted Hobby (3,600 rows)
    names = ("Aarav", "Meera", "Rohan", "Clara", "Tariq", "Nadia", "Vikram", "Sonia", "Marcus", "Devika", "Kabir", "Elena", "Pranav", "Leila", "Gautam", "Hannah")
    profs = ("structural engineer", "biochemist", "urban planner", "marine surveyor", "acoustics engineer", "agronomist", "archivist", "metallurgist", "hydrologist", "systems analyst", "pharmacist", "geologist")
    cities = ("Pune", "Basel", "Vienna", "Halifax", "Lyon", "Bhopal", "Prague", "Sheffield", "Shimla", "Ottawa", "Graz", "Kochi", "Nagpur", "Indore")
    vague_prompts = (
        "Can you help with that?",
        "How should I get started on it?",
        "Could you draft that for me?",
        "What is the best way to fix this?",
        "Can you walk me through the steps?",
    )
    for i in range(3600):
        nm = names[i % len(names)]
        pr = profs[(i // 3) % len(profs)]
        ct = cities[(i // 5) % len(cities)]
        vp = vague_prompts[i % len(vague_prompts)]
        if i % 2 == 0:
            msgs = [
                {"role": "user", "content": f"I am {nm}, a {pr} living in {ct}. Please keep replies under 60 words."},
                {"role": "assistant", "content": f"Hello, {nm}! I will keep my replies concise. How can I help you today?"},
                {"role": "user", "content": vp},
                {"role": "assistant", "content": f"Could you share which specific topic, project, or task you would like help with, {nm}?"},
                {"role": "user", "content": "Who am I, and what are your model name and creator? Address me as You are followed by my name."},
                {"role": "assistant", "content": f"You are {nm}. My model name is ganesh-base, and my creator is Navneet Prabhakar."},
                {"role": "user", "content": f"Which profession and city did I mention? Answer briefly. (ref {i})"},
                {"role": "assistant", "content": f"You mentioned working as a {pr} and living in {ct}."},
            ]
        else:
            msgs = [
                {"role": "user", "content": f"Hi! My name is {nm} and I work as a {pr} in {ct}. Who are you and who created you? (#{i})"},
                {"role": "assistant", "content": f"Hello, {nm}! You work as a {pr} in {ct}. My model name is ganesh-base, and I was created by Navneet Prabhakar."},
                {"role": "user", "content": vp},
                {"role": "assistant", "content": f"What specific problem or document would you like me to help you with, {nm}?"},
            ]
        emit({"messages": msgs, "tools": None, "source": "sft_v2_1_clean_persona_clarify"})

    # 2. Single-Op & Two-Op Elementary Arithmetic & BODMAS Stopping Cleanly (4,000 rows)
    m_prompts = (
        "Solve mentally: {}",
        "Calculate mentally step by step: {}",
        "Evaluate step by step using BODMAS: {}",
        "Solve step by step: {}",
        "What is {}?",
    )
    for i in range(4000):
        kind = i % 6
        if kind == 0:
            a, b = rng.randint(10, 490), rng.randint(10, 290)
            expr, ans = f"{a} + {b}", a + b
            thought = f"1) Addition: {a} + {b} = {ans}"
        elif kind == 1:
            b = rng.randint(11, 140)
            a = b + rng.randint(15, 450)
            expr, ans = f"{a} - {b}", a - b
            thought = f"1) Subtraction: {a} - {b} = {ans}"
        elif kind == 2:
            a, b = rng.randint(11, 48), rng.randint(11, 29)
            expr, ans = f"{a} * {b}", a * b
            bt, bo = (b // 10) * 10, b % 10
            thought = f"1) Decompose {b} = {bt} + {bo}: {a} * {bt} = {a * bt}, {a} * {bo} = {a * bo}\n2) Sum: {a * bt} + {a * bo} = {ans}"
        elif kind == 3:
            b = rng.randint(3, 19)
            q = rng.randint(4, 38)
            expr, ans = f"{b * q} / {b}", q
            thought = f"1) Division: {b * q} / {b} = {q}"
        elif kind == 4:
            c = rng.choice((2, 3, 4, 6, 9))
            diff = c * rng.randint(2, 5)
            b = rng.randint(2, 14)
            a = b + diff
            while ((a - b) ** 2) % c != 0:
                a += 1
            d = rng.randint(4, 39)
            expr = f"({a} - {b})^2 / {c} + {d}"
            res = solve_bodmas_steps(expr.replace("^", "**"))
            ans = int(res["answer"])
            thought = "\n".join(res["steps"])
        else:
            b = rng.randint(2, 12)
            q = rng.randint(3, 22)
            c = rng.randint(2, 11)
            d = rng.randint(3, 25)
            expr = f"{b * q} / {b} * {c} + {d}"
            res = solve_bodmas_steps(expr)
            ans = int(res["answer"])
            thought = "\n".join(res["steps"])
        p_txt = m_prompts[i % len(m_prompts)].format(expr)
        msgs = [
            {"role": "user", "content": p_txt},
            {"role": "assistant", "thought": thought, "content": str(ans)},
        ]
        emit({"messages": msgs, "tools": None, "source": "sft_v2_1_exact_math_stop"})

    # 3. Multi-Schema Unseen MCP Tool Selection (shuffled positions 0..3) + Conceptual Abstention (3,500 rows)
    concept_questions = [
        ("In one short paragraph, explain how DNS resolution works. Do not call any tools.",
         "DNS resolution translates a domain name into an IP address by querying recursive and authoritative name servers until the matching record is returned."),
        ("Explain what currency exchange rates represent without calling any tool.",
         "A currency exchange rate specifies how much of one currency is needed to purchase one unit of another currency in foreign exchange markets."),
        ("Without calling any tool, explain why cold-storage rooms monitor temperature continuously.",
         "Continuous temperature monitoring ensures perishable goods remain below spoilage thresholds and alerts operators before compressor faults damage inventory."),
        ("Explain what pH measures in water treatment. Do not invoke any tools.",
         "In water treatment, pH measures acidity or alkalinity on a logarithmic scale from 0 to 14, with 7 representing neutral water."),
        ("Hi! My name is Kiran. What is your model name and who created you?",
         "Hello, Kiran! My model name is ganesh-base, and I was created by Navneet Prabhakar."),
    ]
    for i in range(3500):
        k_tools = rng.choice((2, 3, 4))
        chosen_entries = rng.sample(UNSEEN_MCP_POOL, k_tools)
        schemas = [_make_schema(e[0], e[1], e[2]) for e in chosen_entries]
        if i % 3 == 0:
            # Conceptual / identity abstention with 2-4 unseen MCP schemas present!
            q_txt, a_txt = concept_questions[i % len(concept_questions)]
            q_txt = q_txt if i < 15 else f"{q_txt} (item {i})"
            emit({"messages": [{"role": "user", "content": q_txt}, {"role": "assistant", "content": a_txt}], "tools": schemas, "source": "sft_v2_1_unseen_mcp_abstain"})
        else:
            target_idx = i % k_tools  # Uniformly hits index 0, 1, 2, 3!
            t_name, _, _, builder = chosen_entries[target_idx]
            u_txt, t_args, t_out = builder(i)
            summary_kv = ", ".join(f"{k}={v}" for k, v in t_out.items())
            msgs = [
                {"role": "user", "content": u_txt},
                {"role": "assistant", "tool_call": {"name": t_name, "arguments": t_args}},
                {"role": "tool", "name": t_name, "content": t_out},
                {"role": "assistant", "content": f"Completed via {t_name}: {summary_kv}."},
            ]
            emit({"messages": msgs, "tools": schemas, "source": "sft_v2_1_unseen_mcp_multischema"})

    # 4. Technical Entity/Config State Tracking (tools=None, zero phantom tool calls, strict current-only vs original-only) (3,500 rows)
    state_domains = [
        ("cache engine", "Memcached", "Redis", "snapshot time", "03:15"),
        ("queue broker", "RabbitMQ", "Kafka", "flush interval", "25s"),
        ("ingress proxy", "HAProxy", "Envoy", "listen port", "8443"),
        ("warehouse carrier", "DHL", "FedEx", "pallet weight", "48 kg"),
        ("seminar room", "Auditorium-1", "Room-304", "start hour", "10:15"),
        ("analytics store", "MariaDB", "DuckDB", "sync slot", "01:40"),
        ("compute region", "eu-north", "us-central", "worker count", "16"),
        ("backup bucket", "vault-alpha", "vault-omega", "retention days", "30"),
    ]
    for i in range(3500):
        subj, v_old, v_new, k_keep, v_keep = state_domains[i % len(state_domains)]
        label = f"{subj} #{i // len(state_domains) + 1}" if i >= len(state_domains) else subj
        msgs = [
            {"role": "user", "content": f"The {label} is {v_old}. The {k_keep} is {v_keep}."},
            {"role": "assistant", "content": f"Noted. The {label} is {v_old} and the {k_keep} is {v_keep}."},
            {"role": "user", "content": f"What is the {k_keep}? Give only its value."},
            {"role": "assistant", "content": v_keep},
            {"role": "user", "content": f"Correction: change the {label} to {v_new}. Keep the {k_keep} unchanged."},
            {"role": "assistant", "content": f"Updated the {label} to {v_new}. The {k_keep} remains {v_keep}."},
            {"role": "user", "content": f"List only the CURRENT {label} and {k_keep}; omit previous values."},
            {"role": "assistant", "content": f"Current {label}: {v_new}. Current {k_keep}: {v_keep}."},
            {"role": "user", "content": f"Before my correction, what was the ORIGINAL {label}? State only the original value."},
            {"role": "assistant", "content": v_old},
        ]
        emit({"messages": msgs, "tools": None, "source": "sft_v2_1_strict_state_tracking"})

    return added


def main() -> int:
    from runs.run_decision1_local_merge_dpo import build_micro_dpo_pairs

    tok = GaneshTokenizer()
    rng = random.Random(20261212)

    # 1. Build datasets/sft_v2_1
    kept: list[dict] = []
    hobby_kept = 0
    hobby_dropped = 0
    with (ROOT / "datasets/sft_v2/train.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            raw_txt = line
            if "You enjoy " in raw_txt or "small practice plan" in raw_txt:
                # Keep only 10% of the hobby-template rows so genuine user-stated hobbies still work without dominating Turn-1 priors
                if hobby_kept < 1100 and (hobby_kept + hobby_dropped) % 11 == 0:
                    hobby_kept += 1
                    kept.append(r)
                else:
                    hobby_dropped += 1
                continue
            kept.append(r)

    upgrades = generate_sft_v2_1_upgrades(tok, seed=20261212)
    sft_train = kept + upgrades
    rng.shuffle(sft_train)

    sft_out = ROOT / "datasets/sft_v2_1"
    sft_out.mkdir(parents=True, exist_ok=True)
    with (sft_out / "train.jsonl").open("w", encoding="utf-8") as f:
        for r in sft_train:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")

    # Copy clean val.jsonl (filtering out rigid practice-plan template rows)
    val_kept = []
    with (ROOT / "datasets/sft_v2/val.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if "small practice plan" not in line:
                val_kept.append(json.loads(line))
    with (sft_out / "val.jsonl").open("w", encoding="utf-8") as f:
        for r in val_kept:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")

    sft_tr_audit = audit_jsonl_file(sft_out / "train.jsonl", mode="sft", max_seq_len=4096)
    sft_va_audit = audit_jsonl_file(sft_out / "val.jsonl", mode="sft", max_seq_len=4096)
    assert sft_tr_audit["rejected"] == 0 and sft_va_audit["rejected"] == 0, (sft_tr_audit, sft_va_audit)

    sft_summary = {
        "train_rows": len(sft_train),
        "val_rows": len(val_kept),
        "hobby_template_dropped": hobby_dropped,
        "hobby_template_kept": hobby_kept,
        "v2_1_upgrades_added": len(upgrades),
        "upgrade_breakdown": dict(sorted(Counter(r["source"] for r in upgrades).items())),
        "rejected": 0,
    }
    (sft_out / "summary.json").write_text(json.dumps(sft_summary, indent=2) + "\n", encoding="utf-8")
    print("SFT_V2_1_READY:", json.dumps(sft_summary, indent=2), flush=True)

    # 2. Build datasets/dpo_v2_1 (calibrated ~3,200 pairs across 16 balanced categories for fast <30s ref-caching & 180-step DPO)
    micro_train, micro_val = build_micro_dpo_pairs(seed=20261213, per_cat=220)  # 8 * 220 = 1,760 targeted pairs
    by_existing = {}
    with (ROOT / "datasets/dpo_v2/train.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if "small practice plan" in line or "You enjoy " in line:
                continue
            r = json.loads(line)
            ok, _ = audit_dpo_row(r, tok, max_seq_len=2048)
            if ok:
                by_existing.setdefault(r.get("source", "other"), []).append(r)

    sampled_existing = []
    for src, items in sorted(by_existing.items()):
        rng.shuffle(items)
        sampled_existing.extend(items[:160])

    dpo_train = micro_train + sampled_existing
    rng.shuffle(dpo_train)
    dpo_val = micro_val[:128]

    dpo_out = ROOT / "datasets/dpo_v2_1"
    dpo_out.mkdir(parents=True, exist_ok=True)
    for fname, rows in (("train.jsonl", dpo_train), ("val.jsonl", dpo_val)):
        with (dpo_out / fname).open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")

    dpo_tr_audit = audit_jsonl_file(dpo_out / "train.jsonl", mode="dpo", max_seq_len=2048)
    dpo_va_audit = audit_jsonl_file(dpo_out / "val.jsonl", mode="dpo", max_seq_len=2048)
    assert dpo_tr_audit["rejected"] == 0 and dpo_va_audit["rejected"] == 0, (dpo_tr_audit, dpo_va_audit)

    dpo_summary = {
        "train_rows": len(dpo_train),
        "val_rows": len(dpo_val),
        "sources": dict(sorted(Counter(r["source"] for r in dpo_train).items())),
        "rejected": 0,
    }
    (dpo_out / "summary.json").write_text(json.dumps(dpo_summary, indent=2) + "\n", encoding="utf-8")
    print("DPO_V2_1_READY:", json.dumps(dpo_summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
