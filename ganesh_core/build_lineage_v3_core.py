"""Build stratified Stage-1 multi-turn lineage dataset (`datasets/sft_v3_lineage_core`)
to restore the full 3-stage SFT lineage (`sft_v3` -> `sft_track1_surgical` -> `sft_corrective_v1`)
on top of `ganesh-base-360m-pretrained-v3-2.5b` without eroding Phase-2 step-checked algebra,
symmetric BODMAS, or bi-directional evidence representations.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import random
from typing import Any

from ganesh_core.data_audit import audit_sft_row
from ganesh_core.eval_symmetry_confirm import CONFIRM_TOOLS, FROZEN_EXAM_PATH
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

# Exclude 1-line step-less mental math rows from sft_v3 that omit intermediate BODMAS/algebra steps
EXCLUDED_V3_SOURCES = {
    "math_mental",
}

FORBIDDEN_EVAL_TOOLS = {t["name"] for t in CONFIRM_TOOLS} | {
    "rent_lamp", "book_desk", "hold_bike",
    "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote",
    "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book",
    "orbital_queue_prioritize", "ceramic_kiln_profile", "canal_lock_schedule", "glacier_sample_archive", "wind_lidar_scan",
    "dispatch_code_specialist", "dispatch_stem_solver", "dispatch_diff_reviewer", "dispatch_teaching_guide",
    "dispatch_arithmetic_engine_vx1",
}


def _load_excluded_prompts() -> set[str]:
    excluded: set[str] = set()
    for p in (
        FROZEN_EXAM_PATH,
        ROOT / "runs/corrective_v1/orchestrator_large_codex_600.jsonl",
    ):
        if p.is_file():
            for ln in p.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                for m in obj.get("messages", []):
                    if m.get("role") == "user":
                        excluded.add(m.get("content", "").strip().casefold())
                for t in obj.get("turns", []):
                    for m in t.get("messages", []):
                        if m.get("role") == "user":
                            excluded.add(m.get("content", "").strip().casefold())
    return excluded


def _row_clean(row: dict[str, Any], tok: GaneshTokenizer, excluded_prompts: set[str]) -> bool:
    tools = row.get("tools") or []
    for t in tools:
        tname = t.get("name", "") if isinstance(t, dict) else ""
        if tname in FORBIDDEN_EVAL_TOOLS or "_vx" in tname:
            return False
    for m in row.get("messages", []):
        if m.get("role") == "user" and m.get("content", "").strip().casefold() in excluded_prompts:
            return False
    ok, _ = audit_sft_row(row, tok, max_seq_len=2048)
    return ok


def build_lineage_core(
    out_dir: Path,
    *,
    target_v3_train: int = 2600,
    target_anchor_train: int = 650,
    target_val: int = 320,
    seed: int = 2026121301,
) -> dict[str, Any]:
    tok = GaneshTokenizer()
    rng = random.Random(seed)
    excluded_prompts = _load_excluded_prompts()

    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    sft_v3_train = ROOT / "datasets/sft_v3/train.jsonl"
    with sft_v3_train.open("r", encoding="utf-8") as fh:
        all_lines = [ln for ln in fh if ln.strip()]
    rng.shuffle(all_lines)

    # Cap per-source scan so indexing stays fast (<8s) while evenly covering all ~19 clean sources
    per_source_cap = 260
    for ln in all_lines:
        row = json.loads(ln)
        src = row.get("source") or row.get("category") or "unknown"
        if src in EXCLUDED_V3_SOURCES or len(buckets[src]) >= per_source_cap:
            continue
        if _row_clean(row, tok, excluded_prompts):
            buckets[src].append(row)

    # Stratified round-robin draw across all clean sft_v3 sources (prioritizing multi-turn rows first)
    for src in buckets:
        buckets[src].sort(key=lambda r: (sum(1 for m in r["messages"] if m.get("role") == "assistant") < 2, rng.random()))

    selected_v3: list[dict[str, Any]] = []
    sources = sorted(buckets.keys())
    idx = 0
    while len(selected_v3) < target_v3_train + target_val:
        progressed = False
        for src in sources:
            if idx < len(buckets[src]):
                selected_v3.append(buckets[src][idx])
                progressed = True
                if len(selected_v3) >= target_v3_train + target_val:
                    break
        if not progressed:
            break
        idx += 1

    # Add 20% Phase-2 anchor rows from sft_corrective_v1 so step-checked algebra & bidirectional reading stay anchored
    anchors: list[dict[str, Any]] = []
    corr_train = ROOT / "datasets/sft_corrective_v1/train.jsonl"
    if corr_train.is_file():
        corr_lines = [json.loads(ln) for ln in corr_train.read_text(encoding="utf-8").splitlines() if ln.strip()]
        rng.shuffle(corr_lines)
        for row in corr_lines:
            if row.get("category", "").startswith("corrective_") and _row_clean(row, tok, excluded_prompts):
                anchors.append(row)
                if len(anchors) >= target_anchor_train:
                    break

    rng.shuffle(selected_v3)
    val_rows = selected_v3[:target_val]
    train_rows = selected_v3[target_val:target_val + target_v3_train] + anchors
    rng.shuffle(train_rows)

    out_dir.mkdir(parents=True, exist_ok=True)
    for split_name, rows in (("train", train_rows), ("val", val_rows)):
        with (out_dir / f"{split_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    src_counts = Counter((r.get("source") or r.get("category") or "unknown") for r in train_rows)
    multiturn_count = sum(
        1 for r in train_rows if sum(1 for m in r["messages"] if m.get("role") == "assistant") >= 2
    )
    total_toks = sum(len(tok.encode_chat(r["messages"], tools=r.get("tools"), max_seq_len=2048)["input_ids"]) for r in train_rows)
    manifest = {
        "seed": seed,
        "train_rows": len(train_rows),
        "val_rows": len(val_rows),
        "train_input_tokens": total_toks,
        "multiturn_train_rows": multiturn_count,
        "multiturn_ratio": round(multiturn_count / max(1, len(train_rows)), 4),
        "source_counts": dict(src_counts.most_common()),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def self_test() -> int:
    tok = GaneshTokenizer()
    assert tok.bos_id == 32759
    print("BUILD_LINEAGE_V3_CORE_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="datasets/sft_v3_lineage_core")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    m = build_lineage_core(ROOT / args.out_dir)
    print(json.dumps(m, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
