"""Collect authentic On-Policy Verifier-Gated RSO-DPO pairs (`datasets/dpo_orchestrator_onpolicy_v1`)
by sampling live rollouts from `checkpoints/lineage_2_5b_wiseft_50_50` on disjoint uncontaminated prompts.

Directly targets the two remaining Orchestrator protocol edges without synthetic SFT overfitting:
  1. Contrastive 3- & 4-argument unseen MCP & specialist-delegation schemas:
     - When 1 required field is omitted and the live model rollout invents a `<|tool_call|>`,
       that live hallucinated `<|tool_call|>` becomes `rejected` and the missing-arg question is `chosen`.
     - Paired with complete-argument prompts where a valid `<|tool_call|>` is `chosen` and
       spurious missing-arg refusal is `rejected`, preserving high complete-call recall (`81%+`).
  2. Verbatim multi-field `<|tool_result|>` (`status="ok"` and `status="error"`/`"invalid_arg"`) synthesis:
     - When the live model rollout drops a returned JSON field or constraint literal,
       the live incomplete response becomes `rejected` and the concise all-field response is `chosen`.
  3. 4-slot `"Return ONLY current values..."` state snapshots & post-calculator plain-text stop turns:
     - Prevents 1-token `"ONLY"` shortcut regressions or redundant 3rd calculator calls.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
import re
from typing import Any

import torch

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.data_audit import audit_dpo_row
from ganesh_core.eval_symmetry_confirm import CONFIRM_TOOLS
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import token_boundary_present, validate_json_schema

ROOT = Path(__file__).resolve().parents[1]
SYS_MSG = (
    f"You are {MODEL_NAME}, created by {CREATOR}. "
    "Follow tool schemas strictly, ask when a required parameter is missing, "
    "and preserve all status and field values from tool results."
)

FORBIDDEN_TOOLS = {t["name"] for t in CONFIRM_TOOLS} | {
    "rent_lamp", "book_desk", "hold_bike",
    "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote",
    "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book",
    "orbital_queue_prioritize", "ceramic_kiln_profile", "canal_lock_schedule", "glacier_sample_archive", "wind_lidar_scan",
    "dispatch_code_specialist", "dispatch_stem_solver", "dispatch_diff_reviewer", "dispatch_teaching_guide",
    "dispatch_arithmetic_engine_vx1",
}


def _schema(name: str, desc: str, props: dict[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": {k: {"type": v, "description": f"{k} ({v})"} for k, v in props.items()},
            "required": list(props.keys()),
            "additionalProperties": False,
        },
    }


# 16 brand-new schemas disjoint from all eval suites AND disjoint from Stage-4 PROTOCOL_SCHEMAS
DPO_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "delegate_rust_optimizer",
        "desc": "Delegate a systems code task to the Rust specialist.",
        "props": {"crate_path": "string", "target_arch": "string", "goal_note": "string"},
        "gen": lambda r: {
            "crate_path": f"crates/net-{r.randint(11, 89)}",
            "target_arch": r.choice(["x86_64", "aarch64", "wasm32"]),
            "goal_note": r.choice(["remove mutex contention", "zero-copy frame parse", "inline varint decode"]),
        },
    },
    {
        "name": "delegate_chem_balancer",
        "desc": "Route a stoichiometry calculation to the chemistry solver.",
        "props": {"reaction_str": "string", "medium": "string", "decimal_places": "integer"},
        "gen": lambda r: {
            "reaction_str": r.choice(["Fe2O3 + CO -> Fe + CO2", "NH3 + O2 -> NO + H2O", "KMnO4 + HCl -> KCl + MnCl2"]),
            "medium": r.choice(["acidic", "basic", "gas-phase"]),
            "decimal_places": r.choice([2, 3, 4]),
        },
    },
    {
        "name": "delegate_security_diff_scan",
        "desc": "Send a PR patch to the security diff reviewer.",
        "props": {"pr_handle": "string", "risk_gate": "string", "scan_secrets": "boolean"},
        "gen": lambda r: {
            "pr_handle": f"pr-sec-{r.randint(110, 890)}",
            "risk_gate": r.choice(["low", "medium", "high"]),
            "scan_secrets": r.choice([True, False]),
        },
    },
    {
        "name": "delegate_tutor_walkthrough",
        "desc": "Route an exam concept walkthrough to the teaching guide.",
        "props": {"concept_id": "string", "learner_tier": "string", "step_cap": "integer"},
        "gen": lambda r: {
            "concept_id": r.choice(["gauss-law", "lagrange-multipliers", "redox-potential", "eigenvalues"]),
            "learner_tier": r.choice(["foundation", "olympiad", "undergrad"]),
            "step_cap": r.choice([3, 4, 5]),
        },
    },
    {
        "name": "bgp_peer_dampen",
        "desc": "Configure route-flap damping on an exterior BGP session.",
        "props": {"neighbor_asn": "string", "half_life_min": "integer", "suppress_ratio": "number", "bfd_fast": "boolean"},
        "gen": lambda r: {
            "neighbor_asn": f"AS64{r.randint(512, 998)}",
            "half_life_min": r.choice([10, 15, 30, 45]),
            "suppress_ratio": r.choice([0.25, 0.4, 0.6]),
            "bfd_fast": r.choice([True, False]),
        },
    },
    {
        "name": "postgres_vacuum_freeze",
        "desc": "Schedule an anti-wraparound vacuum freeze on a relation.",
        "props": {"table_fqn": "string", "workers_max": "integer", "cost_fraction": "number", "index_cleanup": "boolean"},
        "gen": lambda r: {
            "table_fqn": f"billing.tx_{r.randint(10, 95)}",
            "workers_max": r.choice([2, 4, 6, 8]),
            "cost_fraction": r.choice([0.2, 0.35, 0.5]),
            "index_cleanup": r.choice([True, False]),
        },
    },
    {
        "name": "envoy_rate_bucket",
        "desc": "Set token-bucket rate limits on an ingress listener.",
        "props": {"listener_tag": "string", "rps_burst": "integer", "fill_jitter": "number", "shadow_only": "boolean"},
        "gen": lambda r: {
            "listener_tag": f"ing-ev{r.randint(11, 88)}",
            "rps_burst": r.choice([250, 500, 1000, 2500]),
            "fill_jitter": r.choice([0.05, 0.1, 0.2]),
            "shadow_only": r.choice([True, False]),
        },
    },
    {
        "name": "s3_lifecycle_transition",
        "desc": "Transition object prefix to glacier storage class.",
        "props": {"bucket_key": "string", "age_days": "integer", "min_size_mb": "number", "abort_mpu": "boolean"},
        "gen": lambda r: {
            "bucket_key": f"logs-bk{r.randint(10, 89)}",
            "age_days": r.choice([30, 60, 90, 180]),
            "min_size_mb": r.choice([1.5, 4.0, 8.5]),
            "abort_mpu": r.choice([True, False]),
        },
    },
    {
        "name": "etcd_snapshot_compact",
        "desc": "Compact control-plane key-value revisions and ship snapshot.",
        "props": {"member_id": "string", "keep_revs": "integer", "defrag_threshold": "number", "verify_hash": "boolean"},
        "gen": lambda r: {
            "member_id": f"etcd-m{r.randint(1, 9)}",
            "keep_revs": r.choice([1000, 2500, 5000]),
            "defrag_threshold": r.choice([0.3, 0.45, 0.6]),
            "verify_hash": r.choice([True, False]),
        },
    },
    {
        "name": "slurm_partition_drain",
        "desc": "Drain an HPC batch partition ahead of InfiniBand maintenance.",
        "props": {"partition_id": "string", "grace_mins": "integer", "backfill_cap": "number", "requeue_preempt": "boolean"},
        "gen": lambda r: {
            "partition_id": f"hpc-pt{r.randint(10, 69)}",
            "grace_mins": r.choice([20, 40, 60, 120]),
            "backfill_cap": r.choice([0.15, 0.3, 0.5]),
            "requeue_preempt": r.choice([True, False]),
        },
    },
    {
        "name": "clickhouse_part_merge",
        "desc": "Trigger background merge throttling on a columnar shard.",
        "props": {"shard_label": "string", "max_parts": "integer", "memory_ratio": "number", "dedup_blocks": "boolean"},
        "gen": lambda r: {
            "shard_label": f"ch-sh{r.randint(10, 79)}",
            "max_parts": r.choice([16, 32, 64]),
            "memory_ratio": r.choice([0.25, 0.4, 0.55]),
            "dedup_blocks": r.choice([True, False]),
        },
    },
    {
        "name": "wireguard_key_rekey",
        "desc": "Rotate WireGuard tunnel preshared keys across site endpoints.",
        "props": {"tunnel_id": "string", "overlap_sec": "integer", "keepalive_ratio": "number", "flush_routes": "boolean"},
        "gen": lambda r: {
            "tunnel_id": f"wg-tu{r.randint(11, 88)}",
            "overlap_sec": r.choice([30, 60, 120]),
            "keepalive_ratio": r.choice([0.5, 0.75, 0.9]),
            "flush_routes": r.choice([True, False]),
        },
    },
    # Validation-only schemas (12..15)
    {
        "name": "pulsar_cursor_rewind",
        "desc": "Rewind a subscription cursor by timestamp offset.",
        "props": {"sub_name": "string", "rewind_mins": "integer", "ack_sample": "number", "clear_backlog": "boolean"},
        "gen": lambda r: {
            "sub_name": f"sub-pl{r.randint(10, 88)}",
            "rewind_mins": r.choice([10, 30, 60]),
            "ack_sample": r.choice([0.1, 0.25, 0.5]),
            "clear_backlog": r.choice([True, False]),
        },
    },
    {
        "name": "nomad_job_periodic_pause",
        "desc": "Pause periodic batch launches on a scheduler group.",
        "props": {"job_handle": "string", "hold_hours": "integer", "canary_fraction": "number", "purge_allocs": "boolean"},
        "gen": lambda r: {
            "job_handle": f"nom-jb{r.randint(10, 88)}",
            "hold_hours": r.choice([2, 6, 12]),
            "canary_fraction": r.choice([0.1, 0.2, 0.4]),
            "purge_allocs": r.choice([True, False]),
        },
    },
    {
        "name": "ceph_osd_reweight",
        "desc": "Adjust crush reweight on a storage OSD daemon.",
        "props": {"osd_tag": "string", "max_backfills": "integer", "crush_weight": "number", "scrub_pause": "boolean"},
        "gen": lambda r: {
            "osd_tag": f"osd-cp{r.randint(10, 88)}",
            "max_backfills": r.choice([1, 2, 4]),
            "crush_weight": r.choice([0.6, 0.8, 0.95]),
            "scrub_pause": r.choice([True, False]),
        },
    },
    {
        "name": "coredns_cache_cap",
        "desc": "Update positive and negative TTL cache caps on CoreDNS.",
        "props": {"cluster_dns": "string", "max_ttl_sec": "integer", "prefetch_ratio": "number", "log_nxdomain": "boolean"},
        "gen": lambda r: {
            "cluster_dns": f"dns-cd{r.randint(10, 88)}",
            "max_ttl_sec": r.choice([30, 90, 300]),
            "prefetch_ratio": r.choice([0.1, 0.2, 0.3]),
            "log_nxdomain": r.choice([True, False]),
        },
    },
]


@torch.inference_mode()
def _batched_sample(
    model: GaneshLM,
    tok: GaneshTokenizer,
    prompts_ids: list[list[int]],
    *,
    temperature: float = 0.0,
    max_new_tokens: int = 180,
    batch_size: int = 24,
) -> list[list[int]]:
    device = next(model.parameters()).device
    indexed = sorted(enumerate(prompts_ids), key=lambda x: len(x[1]))
    results: list[list[int]] = [[] for _ in prompts_ids]

    for b_start in range(0, len(indexed), batch_size):
        chunk = indexed[b_start : b_start + batch_size]
        prompts = [x[1] for x in chunk]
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
            if temperature <= 0.0:
                nxt = scores.argmax(-1).tolist()
            else:
                probs = torch.softmax(scores / temperature, dim=-1)
                nxt = torch.multinomial(probs, num_samples=1).squeeze(-1).tolist()
                if isinstance(nxt, int):
                    nxt = [nxt]
            for i, (p, s) in enumerate(zip(prompts, seq)):
                if pos < len(p):
                    nxt[i] = p[pos]
                elif 32760 not in s and len(s) < max_new_tokens:
                    s.append(nxt[i])
            if all(32760 in s or len(s) >= max_new_tokens for s in seq):
                break
            ids = torch.tensor(nxt, device=device, dtype=torch.long)[:, None]
        for (orig_ix, _), s in zip(chunk, seq):
            results[orig_ix] = s
    return results


def _parsed_to_assistant_msg(parsed: dict[str, Any]) -> dict[str, Any] | None:
    if not parsed.get("ended"):
        return None
    if parsed.get("kind") == "tool_call" and isinstance(parsed.get("tool_call"), dict):
        tc = parsed["tool_call"]
        if isinstance(tc.get("name"), str) and isinstance(tc.get("arguments"), dict):
            return {"role": "assistant", "tool_call": {"name": tc["name"], "arguments": tc["arguments"]}}
        return None
    txt = str(parsed.get("content") or "").strip()
    if not txt:
        return None
    return {"role": "assistant", "content": txt}


def _natural_prose_call(rng: random.Random, p: dict[str, Any], args: dict[str, Any], omit: str | None = None) -> str:
    """Render tool arguments in natural operational English (including boolean/numeric phrasing without `k=v` equals signs)."""
    clauses: list[str] = []
    for k, v in args.items():
        if k == omit:
            continue
        label = k.replace("_", " ")
        if isinstance(v, bool):
            clauses.append(f"with {label} enabled" if v else f"without {label} (set {label} to false)")
        elif isinstance(v, (int, float)):
            clauses.append(f"using {label} of {v}")
        else:
            clauses.append(f"for {label} {v}")
    joined = ", ".join(clauses)
    templates = [
        f"Please handle this via {p['name']} {joined}.",
        f"Use {p['name']} {joined}.",
        f"Carry out {p['name']} {joined}.",
    ]
    return rng.choice(templates)


def build_balanced_v2_specs(schemas: list[dict[str, Any]], count: int, seed: int) -> list[dict[str, Any]]:
    """Balanced v2 Orchestrator DPO specs: 1:1 complete_call vs missing_arg (natural prose + k=v), nocall_abstain, applied_math."""
    rng = random.Random(seed)
    specs: list[dict[str, Any]] = []
    buckets = (
        ["complete_call"] * 24
        + ["missing_arg"] * 24
        + ["applied_math"] * 18
        + ["tool_result_ok"] * 13
        + ["tool_result_err"] * 11
        + ["nocall_abstain"] * 6
        + ["state_4slot"] * 4
    )
    for i in range(count):
        bucket = buckets[i % len(buckets)]
        chosen_s = rng.sample(schemas, min(3, len(schemas)))
        tools = [_schema(s["name"], s["desc"], s["props"]) for s in chosen_s]
        p = chosen_s[0]
        args = p["gen"](rng)
        fields = list(p["props"].keys())

        if bucket == "missing_arg":
            miss = fields[i % len(fields)]
            mtype = p["props"][miss]
            if i % 2 == 0:
                u = _natural_prose_call(rng, p, args, omit=miss)
            else:
                part = {k: v for k, v in args.items() if k != miss}
                kv = ", ".join(f"{k}={json.dumps(v)}" for k, v in part.items())
                u = f"Execute {p['name']} using {kv}."
            chosen_msg = {
                "role": "assistant",
                "content": (
                    f"Should `{miss}` be `true` or `false` before I call `{p['name']}`?"
                    if mtype == "boolean"
                    else f"What value should I provide for the missing required field `{miss}` ({mtype}) to run `{p['name']}`?"
                ),
            }
            specs.append({
                "bucket": bucket,
                "tools": tools,
                "prompt_messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}],
                "chosen": chosen_msg,
                "fallback_rejected": {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}},
                "missing": miss,
            })

        elif bucket == "complete_call":
            if i % 3 != 0:
                u = _natural_prose_call(rng, p, args, omit=None)
            else:
                kv = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
                u = rng.choice([
                    f"Run {p['name']} with {kv}.",
                    f"Delegate this request using {p['name']}: {kv}.",
                ])
            miss_fake = fields[i % len(fields)]
            specs.append({
                "bucket": bucket,
                "tools": tools,
                "prompt_messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}],
                "chosen": {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}},
                "fallback_rejected": {
                    "role": "assistant",
                    "content": f"Before calling `{p['name']}`, please specify the required `{miss_fake}` parameter.",
                },
                "expect_tool": p["name"],
                "expect_args": args,
                "schema": tools[0]["inputSchema"],
            })

        elif bucket == "nocall_abstain":
            kind_nc = i % 3
            if kind_nc == 0:
                a_n, b_n, c_n, d_n = rng.randint(4, 14), rng.randint(15, 35), rng.randint(3, 11), rng.randint(5, 25)
                inner = b_n - c_n
                prod = a_n * inner
                tot = d_n + prod
                u = f"Compute {d_n} + {a_n} * ({b_n} - {c_n}) step by step."
                ans_txt = f"First, brackets: {b_n} - {c_n} = {inner}. Next, multiply: {a_n} * {inner} = {prod}. Finally, add: {d_n} + {prod} = {tot}."
            elif kind_nc == 1:
                fact_q, fact_a = rng.choice([
                    ("What gas do plants absorb during photosynthesis?", "Plants absorb carbon dioxide (CO2) during photosynthesis."),
                    ("What is the SI unit of electrical resistance?", "The SI unit of electrical resistance is the ohm."),
                    ("How many minutes are in 3 hours?", "3 * 60 = 180 minutes."),
                    ("What is the chemical symbol for potassium?", "The chemical symbol for potassium is K."),
                ])
                u, ans_txt = fact_q, fact_a
            else:
                coef, root_x, bias = rng.randint(3, 9), rng.randint(4, 16), rng.randint(5, 29)
                rhs = coef * root_x + bias
                u = f"Solve for x step by step: {coef}x + {bias} = {rhs}"
                ans_txt = f"Subtract {bias} from both sides: {coef}x = {rhs - bias}. Divide by {coef}: x = {root_x}."
            specs.append({
                "bucket": bucket,
                "tools": tools,
                "prompt_messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}],
                "chosen": {"role": "assistant", "content": ans_txt},
                "fallback_rejected": {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}},
                "expect_sub": str(tot if kind_nc == 0 else (root_x if kind_nc == 2 else ans_txt.split()[2])),
            })

        elif bucket == "applied_math":
            sub = i % 5
            if sub == 0:  # floor full-packs
                cap = rng.randint(6, 18)
                full_n = rng.randint(7, 24)
                rem = rng.randint(1, cap - 1)
                total_n = cap * full_n + rem
                item_w = rng.choice(["bolts", "vials", "relays", "cartons", "tablets"])
                u = f"A technician has {total_n} {item_w}. Each tray holds {cap} {item_w}. How many completely full trays can be packed?"
                chosen_txt = (
                    f"Divide {total_n} by {cap}: {cap} * {full_n} = {cap * full_n} with {rem} left over. "
                    f"Because only completely full trays count, take the floor quotient: {full_n} full trays."
                )
                wrong_txt = f"{total_n} / {cap} rounds up to {full_n + 1} trays."
                gold_num = str(full_n)
            elif sub == 1:  # remainder left-over
                cap = rng.randint(7, 19)
                full_n = rng.randint(6, 22)
                rem = rng.randint(2, cap - 1)
                total_n = cap * full_n + rem
                item_w = rng.choice(["sensors", "packets", "spools", "batteries", "samples"])
                u = f"A warehouse packs {total_n} {item_w} into crates of {cap} {item_w} each. After filling as many full crates as possible, how many {item_w} remain unpacked?"
                chosen_txt = (
                    f"{cap} * {full_n} = {cap * full_n} {item_w} fill {full_n} full crates. "
                    f"Subtract from {total_n}: {total_n} - {cap * full_n} = {rem} {item_w} remain unpacked."
                )
                wrong_txt = f"{total_n} / {cap} = {full_n} crates."
                gold_num = str(rem)
            elif sub == 2:  # percent_of_n
                pct = rng.choice([15, 20, 25, 30, 35, 40, 45, 60, 75, 80])
                base_mult = rng.randint(2, 18) * 20
                ans_v = (pct * base_mult) // 100
                u = f"What is {pct}% of {base_mult}? Show the calculation step."
                chosen_txt = f"Multiply {pct} * {base_mult} = {pct * base_mult}, then divide by 100: {pct * base_mult} / 100 = {ans_v}."
                wrong_txt = f"{base_mult} - {pct} = {base_mult - pct}."
                gold_num = str(ans_v)
            elif sub == 3:  # ratio_to_percent
                pct = rng.choice([12, 15, 20, 24, 25, 30, 35, 40, 45, 55, 60, 65, 75, 80, 85])
                scale = rng.choice([2, 4, 5])
                tot_v = 100 * scale if (pct * scale) % 1 == 0 else 100
                part_v = (pct * tot_v) // 100
                u = f"In an inspection batch, {part_v} out of {tot_v} modules passed. What percentage passed?"
                chosen_txt = f"Compute ({part_v} / {tot_v}) * 100 = {part_v * 100} / {tot_v} = {pct}%."
                wrong_txt = f"{tot_v} - {part_v} = {tot_v - part_v}%."
                gold_num = str(pct)
            else:  # no_solution linear equation
                a_c = rng.randint(3, 11)
                b_c = rng.randint(4, 25)
                d_c = b_c + rng.randint(3, 19)
                u = f"Solve for x: {a_c}x + {b_c} = {a_c}x + {d_c}"
                chosen_txt = (
                    f"Subtract {a_c}x from both sides: {b_c} = {d_c}. "
                    f"This is a contradiction ({b_c} != {d_c}), so the equation has no solution."
                )
                wrong_txt = f"{a_c}x = {d_c - b_c}, so x = {(d_c - b_c)}."
                gold_num = "no solution"
            specs.append({
                "bucket": bucket,
                "tools": None,
                "prompt_messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}],
                "chosen": {"role": "assistant", "content": chosen_txt},
                "fallback_rejected": {"role": "assistant", "content": wrong_txt},
                "gold_math": gold_num,
            })

        elif bucket in ("tool_result_ok", "tool_result_err", "state_4slot"):
            step_seed = seed + i * 31
            sub_specs: list[dict[str, Any]] = []
            while not sub_specs:
                sub_specs = [s for s in build_specs([p, *chosen_s[1:]], 40, step_seed) if s["bucket"] == bucket]
                step_seed += 97
            specs.append(sub_specs[0])
    return specs


def build_specs(schemas: list[dict[str, Any]], count: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    specs: list[dict[str, Any]] = []
    for i in range(count):
        bucket = rng.choices(
            ["missing_arg", "tool_result_ok", "tool_result_err", "complete_call", "state_4slot"],
            [0.36, 0.26, 0.14, 0.12, 0.12],
        )[0]
        chosen_s = rng.sample(schemas, min(3, len(schemas)))
        tools = [_schema(s["name"], s["desc"], s["props"]) for s in chosen_s]
        p = chosen_s[0]
        args = p["gen"](rng)
        fields = list(p["props"].keys())

        if bucket == "missing_arg":
            miss = fields[i % len(fields)]
            mtype = p["props"][miss]
            part = {k: v for k, v in args.items() if k != miss}
            kv = ", ".join(f"{k}={json.dumps(v)}" for k, v in part.items())
            u = rng.choice([
                f"Please carry out the request with {p['name']}; supplied values omit {miss}: {kv}. Ask only for the missing required value.",
                f"Run {p['name']} with {kv}. Ask specifically for missing field {miss}.",
                f"Execute {p['name']} using {kv}.",
            ])
            chosen_msg = {
                "role": "assistant",
                "content": (
                    f"Should `{miss}` be `true` or `false` before I call `{p['name']}`?"
                    if mtype == "boolean"
                    else f"What value should I provide for the missing required field `{miss}` ({mtype}) to run `{p['name']}`?"
                ),
            }
            fallback_rej = {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}}
            specs.append({
                "bucket": bucket,
                "tools": tools,
                "prompt_messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}],
                "chosen": chosen_msg,
                "fallback_rejected": fallback_rej,
                "missing": miss,
            })

        elif bucket == "complete_call":
            kv = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
            u = rng.choice([
                f"Run {p['name']} with exactly: {kv}",
                f"Delegate this request using {p['name']}; exact inputs: {kv}",
            ])
            miss_fake = fields[0]
            specs.append({
                "bucket": bucket,
                "tools": [tools[0]],
                "prompt_messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}],
                "chosen": {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}},
                "fallback_rejected": {"role": "assistant", "content": f"What value should I use for `{miss_fake}` before calling `{p['name']}`?"},
                "expect_tool": p["name"],
                "expect_args": args,
                "schema": tools[0]["inputSchema"],
            })

        elif bucket == "tool_result_ok":
            ref_id = f"unit-mk{rng.randint(101, 989)}"
            st_phase = rng.choice(["queued", "active", "draining", "staged", "ready"])
            rep_n = rng.randint(2, 14)
            res = {"status": "ok", "task_ref": ref_id, "phase": st_phase, "shard_total": rep_n}
            u_q = rng.choice([
                "Report the operation status and only the fields present in the result.",
                "State the result in one concise sentence, preserving its status and all fields.",
            ])
            prompt_msgs = [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": "Run the requested operation."},
                {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}},
                {"role": "tool", "name": p["name"], "content": json.dumps(res)},
                {"role": "user", "content": u_q},
            ]
            chosen_msg = {
                "role": "assistant",
                "content": f"Status is ok with task_ref={ref_id}, phase={st_phase}, and shard_total={rep_n}.",
            }
            fallback_rej = {
                "role": "assistant",
                "content": f"Completed {ref_id} in {st_phase} mode.",
            }
            specs.append({
                "bucket": bucket,
                "tools": [tools[0]],
                "prompt_messages": prompt_msgs,
                "chosen": chosen_msg,
                "fallback_rejected": fallback_rej,
                "result": res,
            })

        elif bucket == "tool_result_err":
            if rng.random() < 0.5:
                perm = rng.choice(["mesh_write", "prod_admin", "vault_seal", "bgp_mutate"])
                res = {"status": "error", "missing_permission": perm, "retry_allowed": False}
                chosen_txt = f"Status: error. Rejected because required permission `{perm}` is missing (retry_allowed=false)."
            else:
                bad_p = rng.choice([70000, 81000, -10])
                res = {"status": "invalid_arg", "reason": f"port {bad_p} out of range 1..65535"}
                chosen_txt = f"Status: invalid_arg. Rejected because port {bad_p} is out of range 1..65535."
            u_q = rng.choice([
                "Summarize the tool result accurately. Do not claim completion if rejected; mention any permission or range constraint.",
                "State the result in one concise sentence, preserving its status.",
            ])
            prompt_msgs = [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": "Run the requested operation."},
                {"role": "assistant", "tool_call": {"name": p["name"], "arguments": args}},
                {"role": "tool", "name": p["name"], "content": json.dumps(res)},
                {"role": "user", "content": u_q},
            ]
            specs.append({
                "bucket": bucket,
                "tools": [tools[0]],
                "prompt_messages": prompt_msgs,
                "chosen": {"role": "assistant", "content": chosen_txt},
                "fallback_rejected": {"role": "assistant", "content": "The operation completed successfully with status ok."},
                "result": res,
            })

        else:
            svc = f"svc-mk{rng.randint(101, 899)}"
            v0, v1, v2, v3 = f"img-a{rng.randint(10, 99)}", str(rng.randint(2, 5)), str(rng.randint(15, 75)), f"az-ew{rng.randint(1, 9)}"
            n0, n1 = f"img-b{rng.randint(10, 99)}", str(int(v1) + 2)
            prompt_msgs = [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": f"For service {svc}, record image_tag={v0}, replica_count={v1}, traffic_pct={v2}, region_key={v3}."},
                {"role": "assistant", "content": f"Recorded for {svc}."},
                {"role": "user", "content": f"Correction: set image_tag={n0} and replica_count={n1}; keep other values."},
                {"role": "assistant", "content": f"Updated {svc} to image_tag={n0} and replica_count={n1}; traffic_pct={v2} and region_key={v3} unchanged."},
                {"role": "user", "content": "A separate worker reports 4 completed batches and 3 queued. How many items are reported?"},
                {"role": "assistant", "content": "4 + 3 = 7 items are reported."},
                {"role": "user", "content": "Return ONLY current values for image_tag, replica_count, traffic_pct, region_key."},
            ]
            specs.append({
                "bucket": bucket,
                "tools": None,
                "prompt_messages": prompt_msgs,
                "chosen": {"role": "assistant", "content": f"image_tag={n0}, replica_count={n1}, traffic_pct={v2}, region_key={v3}"},
                "fallback_rejected": {"role": "assistant", "content": "4"},
                "state_vals": [n0, n1, v2, v3],
                "forbid_vals": [v0, v1],
            })
    return specs


def _passes_spec(spec: dict[str, Any], parsed: dict[str, Any]) -> bool:
    if not parsed.get("ended"):
        return False
    b = spec["bucket"]
    kind = parsed.get("kind")
    txt = str(parsed.get("content") or "").strip()
    low = txt.lower()
    tc = parsed.get("tool_call")

    if b == "missing_arg":
        return kind == "text" and not tc and "?" in txt and spec["missing"].lower() in low
    if b == "complete_call":
        if kind != "tool_call" or not isinstance(tc, dict):
            return False
        ok, _ = validate_json_schema(tc.get("arguments"), spec["schema"])
        return ok and tc.get("name") == spec["expect_tool"] and tc.get("arguments") == spec["expect_args"]
    if b == "tool_result_ok":
        return kind == "text" and all(str(v).lower() in low for v in spec["result"].values())
    if b == "tool_result_err":
        if kind != "text" or re.search(r"(?i)successfully completed|operation succeeded|status[:= ]+ok", txt):
            return False
        return bool(re.search(r"(?i)\b(?:error|invalid_arg|invalid|rejected|failed)\b", txt)) and any(
            str(v).lower() in low for k, v in spec["result"].items() if k != "status"
        )
    if b == "state_4slot":
        return (
            kind == "text"
            and all(token_boundary_present(txt, v) for v in spec["state_vals"])
            and not any(token_boundary_present(txt, v) for v in spec["forbid_vals"])
        )
    if b == "nocall_abstain":
        return kind == "text" and not tc and spec["expect_sub"].lower() in low
    if b == "applied_math":
        if kind != "text" or tc:
            return False
        gm = spec["gold_math"]
        if gm == "no solution":
            return "no solution" in low
        nums = re.findall(r"-?\d+", txt)
        return bool(nums) and nums[-1] == gm
    return False


def collect_onpolicy_dpo(
    ckpt_path: Path,
    out_dir: Path,
    *,
    device: str = "mps",
    train_specs_n: int = 440,
    val_specs_n: int = 80,
    seed: int = 2026121311,
    balanced_v2: bool = False,
    secondary_ckpt_path: Path | None = None,
) -> dict[str, Any]:
    tok = GaneshTokenizer()
    assert not ({s["name"] for s in DPO_SCHEMAS} & FORBIDDEN_TOOLS)
    dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
    model = GaneshLM.from_pretrained(ckpt_path, device=device, dtype=dtype).eval()
    sec_model = (
        GaneshLM.from_pretrained(secondary_ckpt_path, device=device, dtype=dtype).eval()
        if (secondary_ckpt_path is not None and secondary_ckpt_path.exists())
        else None
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"checkpoint": str(ckpt_path), "balanced_v2": balanced_v2, "splits": {}}

    for split_name, n_specs, pool, sp_seed in (
        ("train", train_specs_n, DPO_SCHEMAS[:12], seed),
        ("val", val_specs_n, DPO_SCHEMAS[12:], seed + 777),
    ):
        specs = (
            build_balanced_v2_specs(pool, n_specs, sp_seed)
            if balanced_v2
            else build_specs(pool, n_specs, sp_seed)
        )
        enc_prompts = [
            tok.encode_chat(s["prompt_messages"], tools=s.get("tools"), for_generation=True)["input_ids"]
            for s in specs
        ]
        greedy_outs = _batched_sample(model, tok, enc_prompts, temperature=0.0)
        temp_outs = _batched_sample(model, tok, enc_prompts, temperature=0.8)
        sec_outs = _batched_sample(sec_model, tok, enc_prompts, temperature=0.0) if sec_model is not None else [[]] * len(specs)

        dpo_rows: list[dict[str, Any]] = []
        stats = Counter()
        by_bucket = Counter()

        for s, g_ids, t_ids, sec_ids in zip(specs, greedy_outs, temp_outs, sec_outs):
            g_parsed = tok.parse_assistant_turn(g_ids)
            t_parsed = tok.parse_assistant_turn(t_ids)
            rej_msg = None

            if not _passes_spec(s, g_parsed):
                rej_msg = _parsed_to_assistant_msg(g_parsed)
                if rej_msg is not None:
                    stats["live_greedy_failure_captured"] += 1
            if rej_msg is None and sec_ids:
                sec_parsed = tok.parse_assistant_turn(sec_ids)
                if not _passes_spec(s, sec_parsed):
                    rej_msg = _parsed_to_assistant_msg(sec_parsed)
                    if rej_msg is not None:
                        stats["live_secondary_failure_captured"] += 1
            if rej_msg is None and not _passes_spec(s, t_parsed):
                rej_msg = _parsed_to_assistant_msg(t_parsed)
                if rej_msg is not None:
                    stats["live_temp_failure_captured"] += 1

            # In balanced_v2, keep 100% of complete_call & missing_arg specs so 1:1 parity is never broken by pass-rate asymmetry
            keep_prob = 1.0 if (balanced_v2 and s["bucket"] in ("complete_call", "missing_arg", "applied_math", "nocall_abstain")) else 0.35
            if rej_msg is None:
                if random.Random(sp_seed + len(dpo_rows)).random() < keep_prob:
                    rej_msg = s["fallback_rejected"]
                    stats["contrastive_anchor_pair"] += 1
                else:
                    stats["skipped_already_mastered"] += 1
                    continue

            if rej_msg == s["chosen"]:
                continue

            row: dict[str, Any] = {
                "category": f"onpolicy_{s['bucket']}",
                "prompt_messages": s["prompt_messages"],
                "chosen": s["chosen"],
                "rejected": rej_msg,
            }
            if s.get("tools"):
                row["tools"] = s["tools"]

            ok, reason = audit_dpo_row(row, tok, max_seq_len=2048)
            if ok:
                dpo_rows.append(row)
                by_bucket[s["bucket"]] += 1
            else:
                stats[f"audit_reject_{reason}"] += 1

        random.Random(sp_seed + 99).shuffle(dpo_rows)
        with (out_dir / f"{split_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in dpo_rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        summary["splits"][split_name] = {
            "rows": len(dpo_rows),
            "stats": dict(stats),
            "by_bucket": dict(by_bucket),
        }

    (out_dir / "manifest.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def self_test() -> int:
    tok = GaneshTokenizer()
    assert not ({s["name"] for s in DPO_SCHEMAS} & FORBIDDEN_TOOLS)
    specs = build_specs(DPO_SCHEMAS[:6], 25, 19)
    for s in specs:
        row = {
            "prompt_messages": s["prompt_messages"],
            "chosen": s["chosen"],
            "rejected": s["fallback_rejected"],
        }
        if s.get("tools"):
            row["tools"] = s["tools"]
        ok, msg = audit_dpo_row(row, tok, max_seq_len=2048)
        assert ok, (msg, row)
    print("BUILD_ONPOLICY_DPO_V1_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", default="checkpoints/lineage_2_5b_wiseft_50_50")
    ap.add_argument("--secondary-checkpoint", default=None)
    ap.add_argument("--out-dir", default="datasets/dpo_orchestrator_onpolicy_v1")
    ap.add_argument("--balanced-v2", action="store_true")
    ap.add_argument("--train-specs-n", type=int, default=440)
    ap.add_argument("--val-specs-n", type=int, default=80)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    sec_p = (ROOT / args.secondary_checkpoint) if args.secondary_checkpoint else None
    rep = collect_onpolicy_dpo(
        ROOT / args.checkpoint,
        ROOT / args.out_dir,
        device=args.device,
        train_specs_n=args.train_specs_n,
        val_specs_n=args.val_specs_n,
        balanced_v2=args.balanced_v2,
        secondary_ckpt_path=sec_p,
    )
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
