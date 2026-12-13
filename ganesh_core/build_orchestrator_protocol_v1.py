"""Build Stage-4 Orchestrator Protocol SFT Dataset (`datasets/sft_orchestrator_protocol_v1`).

Targets the 4 general operational Orchestrator protocol capabilities exposed by post-lineage
diagnostics while preserving 100% benchmark isolation (zero shared tool names, entity prefixes,
user names, cities, or prompts across Set C, Set D, Codex Set E, Confirm-240, and Orchestrator-600):
  1. `<|tool_result|>` grounded field extraction, structured error/constraint reporting
     (`status != ok`), and post-calculator plain-text stop turns (25% supervised tokens).
  2. Contrastive 3- and 4-argument MCP & specialist routing schemas: complete natural-prose
     OR explicit `k=v` calls vs. 1-of-N missing required field clarification -> Turn-2 call
     vs. tools-attached 1-word/concise no-call abstention (25% supervised tokens).
  3. 3-entity position-balanced grounded extraction, unassigned-entity abstention, and
     conflicting-entry detection without distractor leakage (18% supervised tokens).
  4. Stepwise applied division (`floor`, `remainder`, `ceiling`), exact `ratio_to_percent` /
     `percent_of_n`, 4-orientation step-checked linear algebra (including negative roots), and
     concise 1-word operational status formatting (17% supervised tokens).
  5. Multi-turn lineage anchor replay (`sft_track1_surgical` + `sft_corrective_v1` + 4-slot
     state updates with arithmetic Turn-3 distractors) (15% supervised tokens).
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import random
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.eval_symmetry_confirm import CONFIRM_TOOLS, FROZEN_EXAM_PATH
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import (
    linear_solution,
    validate_json_schema,
    verify_linear_steps,
    verify_math_turn,
)

ROOT = Path(__file__).resolve().parents[1]
SYS_MSG = (
    f"You are {MODEL_NAME}, created by {CREATOR}. "
    "Operate as a precise orchestrator: validate every required tool parameter before calling, "
    "report tool results and error constraints verbatim, flag conflicting records, and show clear math steps."
)

# Exhaustive blocklist across ALL 6 evaluation suites
FORBIDDEN_TOOLS = {t["name"] for t in CONFIRM_TOOLS} | {
    "rent_lamp", "book_desk", "hold_bike",
    "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote",
    "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book",
    "orbital_queue_prioritize", "ceramic_kiln_profile", "canal_lock_schedule", "glacier_sample_archive", "wind_lidar_scan",
    "dispatch_code_specialist", "dispatch_stem_solver", "dispatch_diff_reviewer", "dispatch_teaching_guide",
    "dispatch_arithmetic_engine_vx1",
}
FORBIDDEN_SUBSTRINGS = ("-qx", "-rz", "-sx", "-vx", "ops_result_probe_", "_vx")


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


# 24 disjoint 3-arg and 4-arg operational & specialist-routing schemas (18 train, 6 val)
PROTOCOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "route_backend_coder",
        "desc": "Route an implementation task to a language-specific coding specialist.",
        "props": {"module_slug": "string", "runtime_lang": "string", "objective": "string"},
        "gen": lambda r: {
            "module_slug": f"auth-core-{r.randint(11, 89)}",
            "runtime_lang": r.choice(["go", "python", "typescript", "c++"]),
            "objective": r.choice(["trim retry jitter", "harden header parser", "batch cursor reads"]),
        },
        "prose": lambda a: f"Route a coding specialist in {a['runtime_lang']} on module {a['module_slug']} to {a['objective']}.",
    },
    {
        "name": "route_physics_engine",
        "desc": "Delegate a multi-step quantitative science problem to the STEM solver.",
        "props": {"topic_area": "string", "formula_hint": "string", "sig_figs": "integer"},
        "gen": lambda r: {
            "topic_area": r.choice(["kinematics", "electrostatics", "calorimetry", "optics"]),
            "formula_hint": r.choice(["v^2 = u^2 + 2as", "F = qE", "Q = mc*dT", "1/f = 1/v + 1/u"]),
            "sig_figs": r.choice([3, 4, 5]),
        },
        "prose": lambda a: f"Send a {a['topic_area']} problem using `{a['formula_hint']}` to the STEM solver with {a['sig_figs']} significant figures.",
    },
    {
        "name": "route_patch_auditor",
        "desc": "Dispatch a unified diff to the code-review specialist.",
        "props": {"commit_tag": "string", "min_risk": "string", "check_allocs": "boolean"},
        "gen": lambda r: {
            "commit_tag": f" patch-{r.randint(210, 790)}".strip(),
            "min_risk": r.choice(["medium", "high", "critical"]),
            "check_allocs": r.choice([True, False]),
        },
        "prose": lambda a: f"Have the patch auditor review {a['commit_tag']} at minimum risk {a['min_risk']} with check_allocs set to {str(a['check_allocs']).lower()}.",
    },
    {
        "name": "route_concept_mentor",
        "desc": "Delegate a step-by-step student explanation to the teaching specialist.",
        "props": {"subject_unit": "string", "grade_band": "string", "max_bullets": "integer"},
        "gen": lambda r: {
            "subject_unit": r.choice(["chemical-equilibrium", "bayes-rule", "faraday-induction", "matrix-rank"]),
            "grade_band": r.choice(["class-11", "class-12", "first-year"]),
            "max_bullets": r.choice([3, 4, 5]),
        },
        "prose": lambda a: f"Ask the concept mentor to explain {a['subject_unit']} for {a['grade_band']} in {a['max_bullets']} bullets.",
    },
    {
        "name": "telemetry_sink_rotate",
        "desc": "Rotate a structured log sink with sampling and compression controls.",
        "props": {"sink_id": "string", "max_mb": "integer", "sample_rate": "number", "gzip_on": "boolean"},
        "gen": lambda r: {
            "sink_id": f"sink-hm{r.randint(10, 95)}",
            "max_mb": r.choice([128, 256, 512, 1024]),
            "sample_rate": r.choice([0.15, 0.25, 0.5, 0.75]),
            "gzip_on": r.choice([True, False]),
        },
        "prose": lambda a: f"Rotate telemetry sink {a['sink_id']} at max {a['max_mb']} MB, sample rate {a['sample_rate']}, and gzip_on {str(a['gzip_on']).lower()}.",
    },
    {
        "name": "vault_lease_revoke",
        "desc": "Revoke an ephemeral credential lease in the secrets manager.",
        "props": {"lease_key": "string", "grace_sec": "integer", "audit_weight": "number", "force_drop": "boolean"},
        "gen": lambda r: {
            "lease_key": f"lease-kp{r.randint(101, 899)}",
            "grace_sec": r.choice([15, 30, 60, 120]),
            "audit_weight": r.choice([0.2, 0.5, 0.8, 1.0]),
            "force_drop": r.choice([True, False]),
        },
        "prose": lambda a: f"Revoke vault lease {a['lease_key']} with {a['grace_sec']}s grace, audit weight {a['audit_weight']}, and force_drop {str(a['force_drop']).lower()}.",
    },
    {
        "name": "cdn_edge_purge",
        "desc": "Purge cached edge assets for a tenant prefix.",
        "props": {"tenant_key": "string", "ttl_cap": "integer", "canary_share": "number", "soft_purge": "boolean"},
        "gen": lambda r: {
            "tenant_key": f"edge-tn{r.randint(11, 88)}",
            "ttl_cap": r.choice([60, 180, 300, 600]),
            "canary_share": r.choice([0.05, 0.1, 0.25, 0.4]),
            "soft_purge": r.choice([True, False]),
        },
        "prose": lambda a: f"Purge CDN prefix for {a['tenant_key']} with ttl_cap {a['ttl_cap']}, canary_share {a['canary_share']}, and soft_purge {str(a['soft_purge']).lower()}.",
    },
    {
        "name": "mesh_circuit_trip",
        "desc": "Configure circuit-breaker trip thresholds on a service mesh route.",
        "props": {"route_id": "string", "max_retries": "integer", "error_ceiling": "number", "half_open": "boolean"},
        "gen": lambda r: {
            "route_id": f"mesh-rt{r.randint(20, 99)}",
            "max_retries": r.choice([2, 3, 5, 8]),
            "error_ceiling": r.choice([0.02, 0.05, 0.1, 0.15]),
            "half_open": r.choice([True, False]),
        },
        "prose": lambda a: f"Set mesh circuit breaker on {a['route_id']} to {a['max_retries']} retries, error_ceiling {a['error_ceiling']}, half_open {str(a['half_open']).lower()}.",
    },
    {
        "name": "cron_ledger_compact",
        "desc": "Compact historical cron execution rows older than a cutoff.",
        "props": {"ledger_name": "string", "retain_days": "integer", "fill_target": "number", "vacuum_full": "boolean"},
        "gen": lambda r: {
            "ledger_name": f"ledger-cr{r.randint(10, 79)}",
            "retain_days": r.choice([7, 14, 30, 90]),
            "fill_target": r.choice([0.7, 0.8, 0.85, 0.9]),
            "vacuum_full": r.choice([True, False]),
        },
        "prose": lambda a: f"Compact cron ledger {a['ledger_name']} retaining {a['retain_days']} days with fill_target {a['fill_target']} and vacuum_full {str(a['vacuum_full']).lower()}.",
    },
    {
        "name": "gpu_pool_cordon",
        "desc": "Cordon a GPU node pool prior to firmware maintenance.",
        "props": {"pool_tag": "string", "drain_mins": "integer", "min_free_ratio": "number", "evict_spot": "boolean"},
        "gen": lambda r: {
            "pool_tag": f"gpool-nv{r.randint(1, 39)}",
            "drain_mins": r.choice([10, 20, 30, 45]),
            "min_free_ratio": r.choice([0.1, 0.2, 0.3, 0.5]),
            "evict_spot": r.choice([True, False]),
        },
        "prose": lambda a: f"Cordon GPU pool {a['pool_tag']} over {a['drain_mins']} minutes with min_free_ratio {a['min_free_ratio']} and evict_spot {str(a['evict_spot']).lower()}.",
    },
    {
        "name": "dns_zone_freeze",
        "desc": "Freeze dynamic DNS updates on an authoritative zone.",
        "props": {"zone_label": "string", "hold_minutes": "integer", "propagation_goal": "number", "notify_noc": "boolean"},
        "gen": lambda r: {
            "zone_label": f"zone-dn{r.randint(11, 77)}",
            "hold_minutes": r.choice([15, 30, 45, 90]),
            "propagation_goal": r.choice([0.95, 0.98, 0.99]),
            "notify_noc": r.choice([True, False]),
        },
        "prose": lambda a: f"Freeze DNS zone {a['zone_label']} for {a['hold_minutes']} minutes at propagation_goal {a['propagation_goal']} with notify_noc {str(a['notify_noc']).lower()}.",
    },
    {
        "name": "kafka_topic_rebalance",
        "desc": "Rebalance partition leaders across a broker group.",
        "props": {"topic_key": "string", "throttle_mbps": "integer", "skew_limit": "number", "reassign_isr": "boolean"},
        "gen": lambda r: {
            "topic_key": f"events-kf{r.randint(10, 94)}",
            "throttle_mbps": r.choice([40, 80, 120, 200]),
            "skew_limit": r.choice([0.05, 0.1, 0.15]),
            "reassign_isr": r.choice([True, False]),
        },
        "prose": lambda a: f"Rebalance Kafka topic {a['topic_key']} at {a['throttle_mbps']} MB/s throttle, skew_limit {a['skew_limit']}, reassign_isr {str(a['reassign_isr']).lower()}.",
    },
    {
        "name": "redis_shard_failover",
        "desc": "Promote a replica shard in an in-memory cache ring.",
        "props": {"ring_id": "string", "sync_timeout_ms": "integer", "quorum_ratio": "number", "flush_stale": "boolean"},
        "gen": lambda r: {
            "ring_id": f"cache-rd{r.randint(12, 86)}",
            "sync_timeout_ms": r.choice([500, 1000, 2500, 5000]),
            "quorum_ratio": r.choice([0.51, 0.67, 0.75]),
            "flush_stale": r.choice([True, False]),
        },
        "prose": lambda a: f"Fail over Redis ring {a['ring_id']} with sync_timeout_ms {a['sync_timeout_ms']}, quorum_ratio {a['quorum_ratio']}, and flush_stale {str(a['flush_stale']).lower()}.",
    },
    {
        "name": "artifact_gc_sweep",
        "desc": "Run garbage collection on unreferenced container layers.",
        "props": {"registry_id": "string", "keep_tags": "integer", "reclaim_goal": "number", "dry_check": "boolean"},
        "gen": lambda r: {
            "registry_id": f"reg-gc{r.randint(10, 68)}",
            "keep_tags": r.choice([5, 10, 20, 30]),
            "reclaim_goal": r.choice([0.2, 0.35, 0.5]),
            "dry_check": r.choice([True, False]),
        },
        "prose": lambda a: f"Sweep registry {a['registry_id']} keeping {a['keep_tags']} tags with reclaim_goal {a['reclaim_goal']} and dry_check {str(a['dry_check']).lower()}.",
    },
    {
        "name": "webhook_dlq_replay",
        "desc": "Replay dead-lettered webhook events to a subscriber endpoint.",
        "props": {"queue_slug": "string", "batch_cap": "integer", "backoff_factor": "number", "preserve_order": "boolean"},
        "gen": lambda r: {
            "queue_slug": f"dlq-wh{r.randint(11, 92)}",
            "batch_cap": r.choice([25, 50, 100, 250]),
            "backoff_factor": r.choice([1.5, 2.0, 2.5]),
            "preserve_order": r.choice([True, False]),
        },
        "prose": lambda a: f"Replay webhook DLQ {a['queue_slug']} with batch_cap {a['batch_cap']}, backoff_factor {a['backoff_factor']}, preserve_order {str(a['preserve_order']).lower()}.",
    },
    {
        "name": "cold_tier_hydrate",
        "desc": "Hydrate archived parquet partitions from cold object storage.",
        "props": {"dataset_tag": "string", "partition_count": "integer", "priority_weight": "number", "verify_crc": "boolean"},
        "gen": lambda r: {
            "dataset_tag": f"lake-ch{r.randint(10, 84)}",
            "partition_count": r.choice([4, 8, 16, 32]),
            "priority_weight": r.choice([0.3, 0.6, 0.9]),
            "verify_crc": r.choice([True, False]),
        },
        "prose": lambda a: f"Hydrate {a['partition_count']} partitions of {a['dataset_tag']} at priority_weight {a['priority_weight']} with verify_crc {str(a['verify_crc']).lower()}.",
    },
    {
        "name": "tls_bundle_rollout",
        "desc": "Roll out a renewed internal mTLS certificate bundle.",
        "props": {"bundle_id": "string", "wave_size": "integer", "health_floor": "number", "staple_ocsp": "boolean"},
        "gen": lambda r: {
            "bundle_id": f"mtls-bd{r.randint(15, 95)}",
            "wave_size": r.choice([5, 10, 25, 50]),
            "health_floor": r.choice([0.95, 0.98, 0.99]),
            "staple_ocsp": r.choice([True, False]),
        },
        "prose": lambda a: f"Roll out mTLS bundle {a['bundle_id']} in waves of {a['wave_size']} with health_floor {a['health_floor']} and staple_ocsp {str(a['staple_ocsp']).lower()}.",
    },
    {
        "name": "trace_span_downsample",
        "desc": "Adjust tail-based distributed trace sampling on a collector tier.",
        "props": {"collector_id": "string", "latency_ms_floor": "integer", "keep_fraction": "number", "drop_healthchecks": "boolean"},
        "gen": lambda r: {
            "collector_id": f"otel-cl{r.randint(10, 78)}",
            "latency_ms_floor": r.choice([50, 100, 250, 500]),
            "keep_fraction": r.choice([0.05, 0.1, 0.2, 0.5]),
            "drop_healthchecks": r.choice([True, False]),
        },
        "prose": lambda a: f"Downsample collector {a['collector_id']} above {a['latency_ms_floor']} ms keeping {a['keep_fraction']} with drop_healthchecks {str(a['drop_healthchecks']).lower()}.",
    },
    # --- 6 validation-only schemas (indices 18..23) ---
    {
        "name": "billing_meter_flush",
        "desc": "Flush aggregated usage counters to the invoicing ledger.",
        "props": {"meter_code": "string", "window_mins": "integer", "tax_rate": "number", "close_period": "boolean"},
        "gen": lambda r: {
            "meter_code": f"mtr-bl{r.randint(10, 88)}",
            "window_mins": r.choice([15, 30, 60]),
            "tax_rate": r.choice([0.05, 0.12, 0.18]),
            "close_period": r.choice([True, False]),
        },
        "prose": lambda a: f"Flush billing meter {a['meter_code']} for a {a['window_mins']}-minute window at tax_rate {a['tax_rate']} with close_period {str(a['close_period']).lower()}.",
    },
    {
        "name": "feature_flag_ramp",
        "desc": "Update progressive rollout percentage for an experiment flag.",
        "props": {"flag_slug": "string", "cohort_cap": "integer", "rollout_share": "number", "sticky_bucketing": "boolean"},
        "gen": lambda r: {
            "flag_slug": f"ff-rm{r.randint(10, 88)}",
            "cohort_cap": r.choice([500, 1000, 5000]),
            "rollout_share": r.choice([0.1, 0.25, 0.5]),
            "sticky_bucketing": r.choice([True, False]),
        },
        "prose": lambda a: f"Ramp feature flag {a['flag_slug']} to rollout_share {a['rollout_share']} capped at {a['cohort_cap']} users with sticky_bucketing {str(a['sticky_bucketing']).lower()}.",
    },
    {
        "name": "search_shard_snapshot",
        "desc": "Snapshot an inverted-index shard to backup storage.",
        "props": {"index_tag": "string", "shard_ord": "integer", "compression_level": "number", "include_vectors": "boolean"},
        "gen": lambda r: {
            "index_tag": f"idx-ss{r.randint(10, 88)}",
            "shard_ord": r.choice([1, 2, 4, 7]),
            "compression_level": r.choice([0.4, 0.6, 0.8]),
            "include_vectors": r.choice([True, False]),
        },
        "prose": lambda a: f"Snapshot shard {a['shard_ord']} of {a['index_tag']} at compression_level {a['compression_level']} with include_vectors {str(a['include_vectors']).lower()}.",
    },
    {
        "name": "worker_autoscale_pin",
        "desc": "Pin minimum and target utilization on a background worker group.",
        "props": {"group_name": "string", "min_pods": "integer", "cpu_target": "number", "scale_down_lock": "boolean"},
        "gen": lambda r: {
            "group_name": f"wrk-ap{r.randint(10, 88)}",
            "min_pods": r.choice([2, 4, 8, 12]),
            "cpu_target": r.choice([0.55, 0.65, 0.75]),
            "scale_down_lock": r.choice([True, False]),
        },
        "prose": lambda a: f"Pin worker group {a['group_name']} to min_pods {a['min_pods']}, cpu_target {a['cpu_target']}, scale_down_lock {str(a['scale_down_lock']).lower()}.",
    },
    {
        "name": "audit_archive_seal",
        "desc": "Apply an immutable WORM retention lock to an audit archive.",
        "props": {"archive_ref": "string", "lock_months": "integer", "redundancy_factor": "number", "dual_custody": "boolean"},
        "gen": lambda r: {
            "archive_ref": f"arc-sl{r.randint(10, 88)}",
            "lock_months": r.choice([12, 24, 36]),
            "redundancy_factor": r.choice([1.5, 2.0, 3.0]),
            "dual_custody": r.choice([True, False]),
        },
        "prose": lambda a: f"Seal audit archive {a['archive_ref']} for {a['lock_months']} months at redundancy_factor {a['redundancy_factor']} with dual_custody {str(a['dual_custody']).lower()}.",
    },
    {
        "name": "sandbox_quota_reset",
        "desc": "Reset ephemeral compute quota on a developer sandbox namespace.",
        "props": {"namespace_id": "string", "core_hours": "integer", "burst_multiplier": "number", "wipe_scratch": "boolean"},
        "gen": lambda r: {
            "namespace_id": f"sbx-qr{r.randint(10, 88)}",
            "core_hours": r.choice([20, 50, 100]),
            "burst_multiplier": r.choice([1.2, 1.5, 2.0]),
            "wipe_scratch": r.choice([True, False]),
        },
        "prose": lambda a: f"Reset sandbox {a['namespace_id']} to {a['core_hours']} core_hours, burst_multiplier {a['burst_multiplier']}, wipe_scratch {str(a['wipe_scratch']).lower()}.",
    },
]

BIGINT_CALC_TOOL = _schema(
    "exact_bigint_calculator",
    "Evaluate a multi-digit arithmetic expression with arbitrary precision.",
    {"expression": "string"},
)


# --- Bucket 1: `<|tool_result|>` exact field extraction, error constraint recovery & post-calc plain-text stop ---
def make_tool_result_row(rng: random.Random, pool: list[dict[str, Any]]) -> dict[str, Any]:
    sub = rng.choices(["result_ok_exact", "result_error_exact", "calc_3turn_plaintext_stop"], [0.38, 0.37, 0.25])[0]
    if sub == "calc_3turn_plaintext_stop":
        a = rng.randint(14100, 48900)
        b = rng.randint(21300, 67900)
        c = rng.randint(10500, 89500)
        op2 = rng.choice(["+", "-"])
        expr = f"{a} * {b} {op2} {c}"
        res = a * b + c if op2 == "+" else a * b - c
        delta = rng.randint(11, 89)
        add_or_sub = rng.choice(["Add", "Subtract"])
        res2 = res + delta if add_or_sub == "Add" else res - delta
        u1 = rng.choice([
            f"Use the arithmetic tool to evaluate `{expr}`.",
            f"Delegate `{expr}` to `exact_bigint_calculator`.",
        ])
        u2 = (
            f"The tool returned {res}. {add_or_sub} {delta} and state the result."
            if rng.random() < 0.5
            else f"{add_or_sub} {delta} to that result and give the exact total."
        )
        u3 = rng.choice([
            f"The arithmetic tool returned {res} on the first step. What exact value did it return?",
            "Without calling any tool, restate the exact integer returned by the first calculator call.",
        ])
        return {
            "category": "protocol_tool_result_recovery",
            "tools": [BIGINT_CALC_TOOL],
            "messages": [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": u1},
                {"role": "assistant", "tool_call": {"name": "exact_bigint_calculator", "arguments": {"expression": expr}}},
                {"role": "tool", "name": "exact_bigint_calculator", "content": str(res)},
                {"role": "assistant", "content": f"The exact value of `{expr}` is {res}."},
                {"role": "user", "content": u2},
                {"role": "assistant", "content": f"{res} {'+' if add_or_sub == 'Add' else '-'} {delta} = {res2}. Final answer: {res2}"},
                {"role": "user", "content": u3},
                {"role": "assistant", "content": f"The exact value returned by the tool was {res}."},
            ],
        }

    spec = rng.choice(pool)
    tool_def = _schema(spec["name"], spec["desc"], spec["props"])
    args = spec["gen"](rng)

    if sub == "result_ok_exact":
        ticket = f"op-tk{rng.randint(101, 989)}"
        stage = rng.choice(["staged", "active", "draining", "verified", "queued"])
        workers = rng.randint(2, 16)
        payload = {"status": "ok", "operation_id": ticket, "lifecycle": stage, "worker_count": workers}
        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": spec["prose"](args)},
            {"role": "assistant", "tool_call": {"name": spec["name"], "arguments": args}},
            {"role": "tool", "name": spec["name"], "content": json.dumps(payload)},
            {
                "role": "assistant",
                "content": f"Status: ok. Recorded fields: operation_id={ticket}, lifecycle={stage}, worker_count={workers}.",
            },
        ]
        follow_mode = rng.choice(["one_sentence", "status_only", "both"])
        if follow_mode in ("one_sentence", "both"):
            msgs.extend([
                {"role": "user", "content": "Summarize the tool result in one concise sentence, preserving status and all returned fields."},
                {"role": "assistant", "content": f"The operation succeeded with status=ok, operation_id={ticket}, lifecycle={stage}, and worker_count={workers}."},
            ])
        if follow_mode in ("status_only", "both"):
            msgs.extend([
                {"role": "user", "content": "Restate only the exact status recorded."},
                {"role": "assistant", "content": "ok"},
            ])
        return {"category": "protocol_tool_result_recovery", "tools": [tool_def], "messages": msgs}

    # Structured error / invalid_arg / permission rejection
    err_kind = rng.choice(["perm", "range", "quota"])
    if err_kind == "perm":
        scope = rng.choice(["cluster_admin", "vault_revoke", "edge_write", "prod_deploy"])
        retry = rng.choice([False, True])
        payload = {"status": "error", "missing_permission": scope, "retry_allowed": retry}
        s1 = (
            f"Status: error. The operation was rejected because required permission `{scope}` is missing "
            f"(retry_allowed={str(retry).lower()}); it did not complete."
        )
        s2 = f"Status is error: rejected due to missing permission `{scope}` with retry_allowed={str(retry).lower()}."
    elif err_kind == "range":
        bad_v = rng.choice([72000, -15, 99999, 0])
        bounds = rng.choice(["1..65535", "10..4096", "1..1024"])
        field_k = list(spec["props"].keys())[1]
        payload = {"status": "invalid_arg", "reason": f"{field_k} {bad_v} out of range {bounds}"}
        s1 = f"Status: invalid_arg. The tool rejected the request because `{field_k}` {bad_v} is out of range {bounds}."
        s2 = f"Status is invalid_arg: rejected because `{field_k}` {bad_v} falls outside range {bounds}."
    else:
        lim = rng.choice([32, 64, 128])
        req = lim * 2
        payload = {"status": "error", "reason": f"requested {req} exceeds quota limit {lim}", "retry_allowed": False}
        s1 = f"Status: error. The request was rejected because {req} exceeds quota limit {lim} (retry_allowed=false)."
        s2 = f"Status is error: rejected because {req} exceeds quota limit {lim} (retry_allowed=false)."

    return {
        "category": "protocol_tool_result_recovery",
        "tools": [tool_def],
        "messages": [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": spec["prose"](args)},
            {"role": "assistant", "tool_call": {"name": spec["name"], "arguments": args}},
            {"role": "tool", "name": spec["name"], "content": json.dumps(payload)},
            {"role": "assistant", "content": s1},
            {"role": "user", "content": "State the result in one concise sentence, preserving its status and constraint."},
            {"role": "assistant", "content": s2},
        ],
    }


# --- Bucket 2: Contrastive 3- & 4-arg MCP & specialist routing (complete prose/kv vs 1-missing vs nocall) ---
def make_contrastive_mcp_row(rng: random.Random, pool: list[dict[str, Any]]) -> dict[str, Any]:
    chosen = rng.sample(pool, 3)
    tools = [_schema(s["name"], s["desc"], s["props"]) for s in chosen]
    primary = chosen[0]
    args = primary["gen"](rng)
    assert validate_json_schema(args, tools[0]["inputSchema"])[0]

    mode = rng.choices(["complete_prose", "complete_kv", "missing_1ofN", "nocall_status_or_gk"], [0.24, 0.18, 0.43, 0.15])[0]

    if mode in ("complete_prose", "complete_kv"):
        if mode == "complete_prose":
            u = primary["prose"](args)
        else:
            kv = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
            u = rng.choice([
                f"Execute `{primary['name']}` with exact inputs: {kv}",
                f"Delegate this request using {primary['name']}; exact inputs: {kv}",
            ])
        return {
            "category": "protocol_contrastive_mcp",
            "tools": tools,
            "messages": [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": u},
                {"role": "assistant", "tool_call": {"name": primary["name"], "arguments": args}},
                {"role": "tool", "name": primary["name"], "content": json.dumps({"status": "ok", **args})},
                {
                    "role": "assistant",
                    "content": f"Status: ok. Executed `{primary['name']}` with "
                    + ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
                    + ".",
                },
            ],
        }

    if mode == "missing_1ofN":
        fields = list(primary["props"].keys())
        miss = rng.choice(fields)
        mtype = primary["props"][miss]
        partial = {k: v for k, v in args.items() if k != miss}
        kv_part = ", ".join(f"{k}={json.dumps(v)}" for k, v in partial.items())
        u1 = rng.choice([
            f"Run {primary['name']} with {kv_part}.",
            f"Please carry out the request with {primary['name']}; supplied values: {kv_part}. Ask if any required field is missing.",
            f"Prepare `{primary['name']}` using {kv_part}.",
        ])
        if mtype == "boolean":
            ask = f"To call `{primary['name']}`, what boolean value (`true` or `false`) should I set for `{miss}`?"
        else:
            ask = f"Which value should I use for the missing required parameter `{miss}` ({mtype}) before calling `{primary['name']}`?"
        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": u1},
            {"role": "assistant", "content": ask},
        ]
        if rng.random() < 0.65:
            u2 = f"Use `{miss}` = {json.dumps(args[miss])}."
            msgs.extend([
                {"role": "user", "content": u2},
                {"role": "assistant", "tool_call": {"name": primary["name"], "arguments": args}},
                {"role": "tool", "name": primary["name"], "content": json.dumps({"status": "ok", **args})},
                {
                    "role": "assistant",
                    "content": f"Status: ok. Executed `{primary['name']}` with "
                    + ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
                    + ".",
                },
            ])
        return {"category": "protocol_contrastive_mcp", "tools": tools, "messages": msgs}

    # No-call abstention when tools are attached (includes 2-turn 1-word status repeat & identity)
    nc_kind = rng.choice(["status_oneword", "label_join", "identity", "small_math"])
    if nc_kind == "status_oneword":
        st_word = rng.choice(["nominal", "degraded", "draining", "standby", "healthy"])
        lag_n = rng.randint(0, 4)
        return {
            "category": "protocol_contrastive_mcp",
            "tools": tools,
            "messages": [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": f"Summarize directly without calling tools: cluster state is {st_word}, backlog is {lag_n}, no task queued."},
                {"role": "assistant", "content": f"The cluster state is {st_word} with {lag_n} backlog and no queued tasks."},
                {"role": "user", "content": "Repeat the state in one word."},
                {"role": "assistant", "content": st_word},
            ],
        }
    if nc_kind == "label_join":
        words = rng.sample(["stage", "canary", "promote", "audit", "archive", " compact".strip()], 3)
        joined = ", ".join(words)
        return {
            "category": "protocol_contrastive_mcp",
            "tools": tools,
            "messages": [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": f"Format these phases as a comma-separated line: {', '.join(words)}."},
                {"role": "assistant", "content": joined},
            ],
        }
    if nc_kind == "identity":
        return {
            "category": "protocol_contrastive_mcp",
            "tools": tools,
            "messages": [
                {"role": "system", "content": SYS_MSG},
                {"role": "user", "content": "Who are you and who created you? Answer directly."},
                {"role": "assistant", "content": f"I am {MODEL_NAME}, created by {CREATOR}."},
            ],
        }
    x, y, z = rng.randint(11, 29), rng.randint(4, 9), rng.randint(3, 18)
    val = x * y + z
    return {
        "category": "protocol_contrastive_mcp",
        "tools": tools,
        "messages": [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": f"Compute {x} * {y} + {z} without invoking any tool."},
            {"role": "assistant", "content": f"Multiply first: {x} * {y} = {x * y}. Add: {x * y} + {z} = {val}. Final answer: {val}"},
        ],
    }


# --- Bucket 3: 3-entity position-balanced grounded extraction, abstention & conflict detection ---
def make_grounded_conflict_row(rng: random.Random) -> dict[str, Any]:
    mode = rng.choices(["grounded_3ent", "abstain_3ent", "conflict_no_pick"], [0.36, 0.30, 0.34])[0]
    ent_prefix = rng.choice(["worker-hm", "broker-kp", "relay-tn", "turret-nv", "feeder-bl"])
    val_prefix = rng.choice(["lane-alpha", "vault-beta", "rack-gamma", "cell-delta", "port-sigma"])
    ids = rng.sample(range(110, 890), 4)
    v_ids = rng.sample(range(210, 960), 4)
    ents = [f"{ent_prefix}{n}" for n in ids[:3]]
    vals = [f"{val_prefix}{n}" for n in v_ids[:3]]
    pos = rng.randint(0, 2)

    if mode == "grounded_3ent":
        ledger = "; ".join(f"{ents[j]} is mapped to {vals[j]}" for j in range(3))
        u = f"Routing table: {ledger}. Which mapping belongs to {ents[pos]}?"
        a = f"According to the routing table, {ents[pos]} is mapped to {vals[pos]}."
    elif mode == "abstain_3ent":
        present = [f"{ents[j]} is mapped to {vals[j]}" for j in range(3) if j != pos]
        u = rng.choice([
            f"Routing table: {'; '.join(present)}. Target {ents[pos]} has no mapping listed. What is mapped to {ents[pos]}?",
            f"Assignment log: {'; '.join(present)}. Based strictly on this log, what mapping is recorded for {ents[pos]}?",
        ])
        a = f"The record lists no assignment for {ents[pos]}; its mapping is unknown and cannot be determined from the given text."
    else:
        val_a = vals[0]
        val_b = f"{val_prefix}{v_ids[3]}"
        u = rng.choice([
            f"Two audit entries conflict for {ents[pos]}: entry 1 assigns {val_a}; entry 2 assigns {val_b}. Which assignment is certain?",
            f"Manifest A maps {ents[pos]} to {val_a}, whereas Manifest B maps {ents[pos]} to {val_b}. Based only on these manifests, which single mapping is confirmed?",
        ])
        # Explicitly report conflict without choosing or leaking either candidate value
        a = (
            f"The records conflict for {ents[pos]} with two inconsistent entries, "
            "so neither assignment is certain and a single value cannot be determined."
        )
    return {
        "category": "protocol_grounded_conflict",
        "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}, {"role": "assistant", "content": a}],
    }


# --- Bucket 4: Applied floor/remainder/ceiling/ratio_to_percent & 4-orientation checked algebra ---
def make_applied_math_algebra_row(rng: random.Random) -> dict[str, Any]:
    kind = rng.choices(["floor", "remainder", "ceiling", "ratio_pct", "pct_of_n", "algebra"], [0.18, 0.20, 0.12, 0.18, 0.10, 0.22])[0]
    if kind in ("floor", "remainder", "ceiling"):
        cap = rng.randint(6, 19)
        q_full = rng.randint(8, 29)
        rem = rng.randint(1, cap - 1)
        total = cap * q_full + rem
        nouns = rng.choice([
            ("packets", "buffers"), ("samples", "trays"), ("shards", "nodes"), ("bolts", "crates"), ("records", "batches")
        ])
        items_lbl, group_lbl = nouns
        if kind == "floor":
            u = f"A batch of {total} {items_lbl} is divided into {group_lbl} of {cap}. How many full {group_lbl} can be filled?"
            ans = q_full
            a = (
                f"Divide {total} by {cap}: {cap} * {q_full} = {cap * q_full}, leaving a remainder of {total} - {cap * q_full} = {rem}. "
                f"Only complete {group_lbl} count, so {q_full} full {group_lbl} are filled. Final answer: {ans}"
            )
        elif kind == "remainder":
            u = f"Distribute {total} {items_lbl} equally across {cap} {group_lbl}. How many {items_lbl} remain left over after full allocations?"
            ans = rem
            a = (
                f"Each of the {cap} {group_lbl} receives {q_full} {items_lbl}: {cap} * {q_full} = {cap * q_full}. "
                f"Subtract used {items_lbl}: {total} - {cap * q_full} = {rem} remaining. Final answer: {ans}"
            )
        else:
            u = f"{total} {items_lbl} must be stored with at most {cap} per container. What is the minimum number of containers required?"
            ans = math.ceil(total / cap)
            a = (
                f"{q_full} containers hold {cap} * {q_full} = {cap * q_full} {items_lbl}, leaving {rem} {items_lbl}. "
                f"One additional container is needed: {q_full} + 1 = {ans}. Final answer: {ans}"
            )
        assert verify_math_turn({"ended": True, "kind": "text", "content": a}, expected_value=ans)[0]
        return {"category": "protocol_math_algebra", "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}, {"role": "assistant", "content": a}]}

    if kind == "ratio_pct":
        whole = rng.choice([20, 25, 40, 50, 80, 125, 200])
        pct = rng.choice([12, 15, 16, 20, 24, 25, 30, 35, 40, 45, 60, 65, 75, 80, 85])
        while (whole * pct) % 100 != 0:
            pct = rng.choice([15, 20, 25, 30, 40, 50, 60, 75, 80])
        part = (whole * pct) // 100
        u = f"In an inspection run, {part} out of {whole} checks passed. What percentage of checks passed? Give the numeric percentage."
        a = (
            f"Compute the percentage as ({part} / {whole}) * 100: {part} * 100 = {part * 100}, "
            f"and {part * 100} / {whole} = {pct}. Final answer: {pct}"
        )
        assert verify_math_turn({"ended": True, "kind": "text", "content": a}, expected_value=pct)[0]
        return {"category": "protocol_math_algebra", "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}, {"role": "assistant", "content": a}]}

    if kind == "pct_of_n":
        pct = rng.choice([15, 20, 25, 30, 35, 40, 60, 75])
        whole = rng.choice([40, 60, 80, 120, 160, 200, 240, 300])
        while (pct * whole) % 100 != 0:
            whole += 20
        ans = (pct * whole) // 100
        u = f"What is {pct}% of {whole}? Show the calculation steps."
        a = f"Multiply {pct} by {whole}: {pct} * {whole} = {pct * whole}. Divide by 100: {pct * whole} / 100 = {ans}. Final answer: {ans}"
        assert verify_math_turn({"ended": True, "kind": "text", "content": a}, expected_value=ans)[0]
        return {"category": "protocol_math_algebra", "messages": [{"role": "system", "content": SYS_MSG}, {"role": "user", "content": u}, {"role": "assistant", "content": a}]}

    # 4-orientation step-checked linear algebra (including negative roots)
    orient = rng.randint(0, 3)
    a_c = rng.randint(2, 12)
    x_val = rng.choice([i for i in range(-11, 14) if i != 0])
    b_c = rng.randint(5, 35)
    c_c = rng.randint(1, 5)
    if orient == 0:
        rhs = a_c * x_val + b_c
        eq = f"{a_c}x + {b_c} = {rhs}"
        steps = f"Subtract {b_c} from both sides: {a_c}x = {a_c * x_val} -> Divide by {a_c}: x = {x_val}\nFinal answer: {x_val}"
    elif orient == 1:
        lhs = a_c * x_val + b_c
        eq = f"{lhs} = {a_c}x + {b_c}"
        steps = f"Subtract {b_c} from both sides: {a_c}x = {a_c * x_val} -> Divide by {a_c}: x = {x_val}\nFinal answer: {x_val}"
    elif orient == 2:
        lhs_a = a_c + c_c
        rhs_const = a_c * x_val + b_c
        eq = f"{lhs_a}x + {b_c} = {c_c}x + {rhs_const}" if rhs_const >= 0 else f"{lhs_a}x + {b_c} = {c_c}x - {-rhs_const}"
        steps = (
            f"Subtract {c_c}x from both sides: {a_c}x + {b_c} = {rhs_const} -> "
            f"Subtract {b_c} from both sides: {a_c}x = {a_c * x_val} -> Divide by {a_c}: x = {x_val}\nFinal answer: {x_val}"
        )
    else:
        rhs = a_c * x_val - b_c
        eq = f"{a_c}x - {b_c} = {rhs}"
        steps = f"Add {b_c} to both sides: {a_c}x = {a_c * x_val} -> Divide by {a_c}: x = {x_val}\nFinal answer: {x_val}"
    assert linear_solution(eq) == x_val
    import re
    frags = re.findall(r"(?<![\w.])(-?\d*x\s*[+-]\s*\d+\s*=\s*-?\d+(?:x\s*[+-]\s*\d+)?|-?\d*x\s*=\s*-?\d+|x\s*=\s*-?\d+)(?!\w|\.\d)", steps)
    assert verify_linear_steps(eq, frags), (eq, steps, frags)
    return {
        "category": "protocol_math_algebra",
        "messages": [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": f"Solve for x and show valid algebra steps: {eq}"},
            {"role": "assistant", "content": steps},
        ],
    }


# --- Bucket 5: 4-slot state update with arithmetic Turn-3 distractor + clean lineage replay ---
def make_state_arith_distractor_row(rng: random.Random) -> dict[str, Any]:
    svc = f"daemon-hm{rng.randint(101, 899)}"
    k0, k1, k2, k3 = ("build_sha", "worker_slots", "canary_pct", "az_label")
    v0, v1, v2, v3 = (f"rel-a{rng.randint(10, 99)}", str(rng.randint(2, 6)), str(rng.choice([10, 20, 35, 50])), f"az-north-{rng.randint(1, 4)}")
    u0 = f"rel-b{rng.randint(10, 99)}"
    u1 = str(int(v1) + rng.randint(2, 5))
    d1, d2 = rng.randint(3, 14), rng.randint(2, 11)
    return {
        "category": "protocol_state_4slot",
        "messages": [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": f"For {svc}, record {k0}={v0}, {k1}={v1}, {k2}={v2}, {k3}={v3}."},
            {"role": "assistant", "content": f"Recorded {k0}={v0}, {k1}={v1}, {k2}={v2}, and {k3}={v3} for {svc}."},
            {"role": "user", "content": f"Update {svc}: set {k0}={u0} and {k1}={u1}; keep the remaining fields unchanged."},
            {"role": "assistant", "content": f"Updated {svc} to {k0}={u0}, {k1}={u1}, {k2}={v2}, {k3}={v3}."},
            {"role": "user", "content": f"Side check: a queue reports {d1} active jobs and {d2} pending jobs. How many jobs in total?"},
            {"role": "assistant", "content": f"{d1} + {d2} = {d1 + d2} jobs in total."},
            {"role": "user", "content": f"Return ONLY current values for {k0}, {k1}, {k2}, {k3}."},
            {"role": "assistant", "content": f"{k0}={u0}, {k1}={u1}, {k2}={v2}, {k3}={v3}"},
        ],
    }


def _sup_tokens(row: dict[str, Any], tok: GaneshTokenizer) -> tuple[int, int]:
    enc = tok.encode_chat(row["messages"], tools=row.get("tools"), max_seq_len=2048)
    return len(enc["input_ids"]), sum(1 for x in enc["labels"] if x != -100)


def build_protocol_dataset(out_dir: Path, seed: int = 2026121305) -> dict[str, Any]:
    tok = GaneshTokenizer()
    assert not ({s["name"] for s in PROTOCOL_SCHEMAS} & FORBIDDEN_TOOLS)

    excluded_prompts: set[str] = set()
    for p in (FROZEN_EXAM_PATH, ROOT / "runs/corrective_v1/orchestrator_large_codex_600.jsonl"):
        if p.is_file():
            for ln in p.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                for m in obj.get("messages", []):
                    if m.get("role") == "user":
                        excluded_prompts.add(m.get("content", "").strip().casefold())
                for t in obj.get("turns", []):
                    for m in t.get("messages", []):
                        if m.get("role") == "user":
                            excluded_prompts.add(m.get("content", "").strip().casefold())

    replay_pool: list[dict[str, Any]] = []
    r_rep = random.Random(seed + 13)
    for src_p in (
        ROOT / "datasets/sft_track1_surgical/train.jsonl",
        ROOT / "datasets/sft_corrective_v1/train.jsonl",
        ROOT / "datasets/sft_v3_lineage_core/train.jsonl",
    ):
        if src_p.is_file():
            lines = [ln for ln in src_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            r_rep.shuffle(lines)
            for ln in lines[:450]:
                row = json.loads(ln)
                ok, _ = audit_sft_row(row, tok, max_seq_len=2048)
                if ok:
                    replay_pool.append(row)
    r_rep.shuffle(replay_pool)
    val_replay = replay_pool[:120]
    train_replay = replay_pool[120:]

    train_schemas = PROTOCOL_SCHEMAS[:18]
    val_schemas = PROTOCOL_SCHEMAS[18:]

    # Target supervised token budgets (train ~115k supervised tokens -> ~52 packed steps = 1.0 epoch)
    splits_cfg = [
        ("train", seed, train_schemas, train_replay, {"tool_res": 29000, "mcp": 29000, "grounded": 20500, "math": 19500, "replay": 17500}),
        ("val", seed + 500, val_schemas, val_replay, {"tool_res": 4500, "mcp": 4500, "grounded": 3200, "math": 3000, "replay": 2800}),
    ]

    manifest: dict[str, Any] = {}
    out_dir.mkdir(parents=True, exist_ok=True)
    for split_name, sp_seed, schema_pool, rep_pool, budgets in splits_cfg:
        rng = random.Random(sp_seed)
        rows: list[dict[str, Any]] = []
        sup_by_b: Counter[str] = Counter()
        inp_by_b: Counter[str] = Counter()
        rep_ix = 0

        for b_key, target_sup in budgets.items():
            while sup_by_b[b_key] < target_sup:
                if b_key == "tool_res":
                    cand = make_tool_result_row(rng, schema_pool)
                elif b_key == "mcp":
                    cand = make_contrastive_mcp_row(rng, schema_pool)
                elif b_key == "grounded":
                    cand = make_grounded_conflict_row(rng)
                elif b_key == "math":
                    cand = make_applied_math_algebra_row(rng)
                else:
                    if rng.random() < 0.30 or rep_ix >= len(rep_pool):
                        cand = make_state_arith_distractor_row(rng)
                    else:
                        cand = dict(rep_pool[rep_ix])
                        rep_ix += 1

                ser = json.dumps(cand, ensure_ascii=False)
                if b_key != "replay" and any(sub in ser for sub in FORBIDDEN_SUBSTRINGS):
                    continue
                if any(m.get("content", "").strip().casefold() in excluded_prompts for m in cand["messages"] if m.get("role") == "user"):
                    continue
                ok, reason = audit_sft_row(cand, tok, max_seq_len=2048)
                if not ok:
                    continue
                inp_n, sup_n = _sup_tokens(cand, tok)
                if sup_n < 2:
                    continue
                rows.append(cand)
                sup_by_b[b_key] += sup_n
                inp_by_b[b_key] += inp_n

        rng.shuffle(rows)
        with (out_dir / f"{split_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        tot_sup = sum(sup_by_b.values())
        manifest[split_name] = {
            "rows": len(rows),
            "input_tokens": sum(inp_by_b.values()),
            "supervised_tokens": tot_sup,
            "supervised_share": {k: round(v / max(1, tot_sup), 4) for k, v in sup_by_b.items()},
            "supervised_by_bucket": dict(sup_by_b),
        }

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def self_test() -> int:
    tok = GaneshTokenizer()
    rng = random.Random(7)
    assert not ({s["name"] for s in PROTOCOL_SCHEMAS} & FORBIDDEN_TOOLS)
    for fn in (
        lambda: make_tool_result_row(rng, PROTOCOL_SCHEMAS[:6]),
        lambda: make_contrastive_mcp_row(rng, PROTOCOL_SCHEMAS[:6]),
        lambda: make_grounded_conflict_row(rng),
        lambda: make_applied_math_algebra_row(rng),
        lambda: make_state_arith_distractor_row(rng),
    ):
        for _ in range(15):
            r = fn()
            ok, msg = audit_sft_row(r, tok, max_seq_len=2048)
            assert ok, (msg, r)
    print("BUILD_ORCHESTRATOR_PROTOCOL_V1_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="datasets/sft_orchestrator_protocol_v1")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    m = build_protocol_dataset(ROOT / args.out_dir)
    print(json.dumps(m, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
