"""Build, deduplicate, stratify, and strictly audit Stage-1 sft_v2 and dpo_v2 datasets locally ($0.00)."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import random
import re
import shutil
import time

from ganesh_core.data_audit import audit_dpo_row, audit_sft_row
from ganesh_core.synth_conversations import build_conversation_corpora
from ganesh_core.synth_tools_math import build_tools_and_math_corpora
from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX
from ganesh_core.trainer import PackedSFTDataset, SFTConversationDataset

ROOT = Path(__file__).resolve().parents[1]
REDACTION_CHECK = re.compile(
    r"<(?:number|name|person|email|phone|url|address|location|org|date|time|id|unk|redacted|pii)>|\[(?:REDACTED|PII)\]",
    re.I,
)


def _disk_guard(path: Path, min_free_gb: float = 20.0) -> None:
    target = path if path.exists() else path.parent
    while not target.exists():
        target = target.parent
    free_gb = shutil.disk_usage(target).free / (1024**3)
    if free_gb < min_free_gb:
        raise RuntimeError(f"Free disk {free_gb:.2f} GiB is below {min_free_gb:.1f} GiB floor at {target}")


def _sft_fingerprint(row: dict) -> str:
    payload = json.dumps(
        {"tools": row.get("tools"), "messages": row.get("messages")},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dpo_fingerprint(row: dict) -> str:
    payload = json.dumps(
        {
            "tools": row.get("tools"),
            "prompt_messages": row.get("prompt_messages"),
            "chosen": row.get("chosen"),
            "rejected": row.get("rejected"),
            "messages_chosen": row.get("messages_chosen"),
            "messages_rejected": row.get("messages_rejected"),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_seed_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    _disk_guard(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    tmp.replace(path)


def build_datasets(
    *,
    raw_dir: Path = ROOT / "raw_data",
    sft_out: Path = ROOT / "datasets/sft_v2",
    dpo_out: Path = ROOT / "datasets/dpo_v2",
    max_sft_train_rows: int = 115000,
    sft_val_rows: int = 2400,
    max_dpo_train_rows: int = 16000,
    dpo_val_rows: int = 640,
    seed_upsample: int = 3,
    seed: int = 42,
) -> dict:
    t0 = time.monotonic()
    _disk_guard(ROOT)
    tok = GaneshTokenizer()
    rng = random.Random(seed)

    print("[1/5] Generating conversation + knowledge + persona + correction corpora...", flush=True)
    conv_sft, conv_dpo = build_conversation_corpora(raw_dir=str(raw_dir), seed=seed)

    print("[2/5] Generating mental BODMAS + internal/MCP tool + abstention corpora...", flush=True)
    tool_sft, tool_dpo = build_tools_and_math_corpora(seed=seed)

    extra_seeds: list[dict] = []
    for seed_file in sorted((ROOT / "datasets").glob("codex_*.jsonl")):
        loaded = _load_seed_jsonl(seed_file)
        print(f"  Loaded {len(loaded)} direct Codex seed rows from {seed_file.name}", flush=True)
        extra_seeds.extend(loaded)

    raw_sft = extra_seeds + conv_sft + tool_sft
    raw_dpo = conv_dpo + tool_dpo

    print(f"[3/5] Auditing & deduplicating {len(raw_sft)} SFT candidates (4096 seq_len)...", flush=True)
    seen_sft: set[str] = set()
    clean_sft_by_source: dict[str, list[dict]] = defaultdict(list)
    sft_reject_reasons: Counter[str] = Counter()
    sft_dups = 0
    for row in raw_sft:
        fp = _sft_fingerprint(row)
        if fp in seen_sft:
            sft_dups += 1
            continue
        ok, reason = audit_sft_row(row, tok, max_seq_len=4096)
        if not ok:
            sft_reject_reasons[reason] += 1
            continue
        raw_str = json.dumps(row.get("messages"), ensure_ascii=False)
        if REDACTION_CHECK.search(raw_str):
            sft_reject_reasons["redaction_placeholder_doublecheck"] += 1
            continue
        seen_sft.add(fp)
        src = str(row.get("source") or "unknown")
        clean_sft_by_source[src].append(row)

    # Stratified split into val and train so every source family is represented cleanly and disjointly
    total_clean_sft = sum(len(v) for v in clean_sft_by_source.values())
    if total_clean_sft < 1000:
        raise RuntimeError(f"Insufficient clean SFT rows: {total_clean_sft}")

    sft_val: list[dict] = []
    sft_train_pool: dict[str, list[dict]] = {}
    for src, items in sorted(clean_sft_by_source.items()):
        rng.shuffle(items)
        val_take = max(1, round(sft_val_rows * len(items) / total_clean_sft)) if len(items) >= 10 else 0
        sft_val.extend(items[:val_take])
        sft_train_pool[src] = items[val_take:]

    # Cap public general chat if needed so high-signal foundational skills aren't diluted, keeping <= max_sft_train_rows
    all_train_candidates = sum(len(v) for v in sft_train_pool.values())
    sft_train: list[dict] = []
    if all_train_candidates <= max_sft_train_rows:
        for src, items in sorted(sft_train_pool.items()):
            sft_train.extend(items)
    else:
        # Preserve 100% of codex_seed_* and core skill sources; scale down largest bulk sources proportionally
        protected_prefixes = ("codex_seed",)
        protected = [r for s, items in sorted(sft_train_pool.items()) if s.startswith(protected_prefixes) for r in items]
        remaining_budget = max(1000, max_sft_train_rows - len(protected))
        unprotected_total = sum(len(items) for s, items in sft_train_pool.items() if not s.startswith(protected_prefixes))
        sft_train.extend(protected)
        for s, items in sorted(sft_train_pool.items()):
            if s.startswith(protected_prefixes):
                continue
            take = min(len(items), max(1, round(remaining_budget * len(items) / max(1, unprotected_total))))
            sft_train.extend(items[:take])

    # Upsample direct Codex-authored multi-turn seed conversations ONLY inside train (zero train/val leakage)
    codex_train_seeds = [r for r in sft_train if str(r.get("source", "")).startswith("codex_seed")]
    if seed_upsample > 1 and codex_train_seeds:
        for _ in range(seed_upsample - 1):
            sft_train.extend(codex_train_seeds)

    rng.shuffle(sft_train)
    rng.shuffle(sft_val)

    print(f"[4/5] Auditing & stratifying {len(raw_dpo)} DPO candidates (2048 seq_len)...", flush=True)
    seen_dpo: set[str] = set()
    clean_dpo_by_source: dict[str, list[dict]] = defaultdict(list)
    dpo_reject_reasons: Counter[str] = Counter()
    dpo_dups = 0
    for row in raw_dpo:
        fp = _dpo_fingerprint(row)
        if fp in seen_dpo:
            dpo_dups += 1
            continue
        ok, reason = audit_dpo_row(row, tok, max_seq_len=2048)
        if not ok:
            dpo_reject_reasons[reason] += 1
            continue
        # Double-check chosen branch contains zero redaction placeholders
        chosen_text = json.dumps(
            {"prompt": row.get("prompt_messages"), "chosen": row.get("chosen"), "mc": row.get("messages_chosen")},
            ensure_ascii=False,
        )
        if REDACTION_CHECK.search(chosen_text):
            dpo_reject_reasons["chosen_redaction_placeholder"] += 1
            continue
        seen_dpo.add(fp)
        src = str(row.get("source") or "unknown")
        clean_dpo_by_source[src].append(row)

    total_clean_dpo = sum(len(v) for v in clean_dpo_by_source.values())
    if total_clean_dpo < 500:
        raise RuntimeError(f"Insufficient clean DPO rows: {total_clean_dpo}")

    dpo_val: list[dict] = []
    dpo_train: list[dict] = []
    num_dpo_sources = len(clean_dpo_by_source)
    per_source_val = max(1, dpo_val_rows // max(1, num_dpo_sources))
    per_source_train = max(1, max_dpo_train_rows // max(1, num_dpo_sources))
    for src, items in sorted(clean_dpo_by_source.items()):
        rng.shuffle(items)
        v_take = min(per_source_val, max(1, len(items) // 20))
        dpo_val.extend(items[:v_take])
        pool = items[v_take:]
        dpo_train.extend(pool[:per_source_train])

    rng.shuffle(dpo_train)
    rng.shuffle(dpo_val)

    print("[5/5] Writing datasets & verifying PackedSFTDataset token budget...", flush=True)
    _write_jsonl(sft_out / "train.jsonl", sft_train)
    _write_jsonl(sft_out / "val.jsonl", sft_val)
    _write_jsonl(dpo_out / "train.jsonl", dpo_train)
    _write_jsonl(dpo_out / "val.jsonl", dpo_val)

    sft_ds = SFTConversationDataset(sft_out / "train.jsonl", tok, 4096)
    packed_ds = PackedSFTDataset(sft_ds, 4096, seed=42)
    total_sft_tokens = sum(sft_ds.lengths)
    packed_steps_2ep = max(200, (2 * len(packed_ds) + 15) // 16)
    dpo_steps_1ep = (len(dpo_train) + 15) // 16

    sft_summary = {
        "train_rows": len(sft_train),
        "val_rows": len(sft_val),
        "unique_clean_candidates": total_clean_sft,
        "duplicates_dropped": sft_dups,
        "rejected_counts": dict(sft_reject_reasons),
        "train_sources": dict(sorted(Counter(str(r.get("source")) for r in sft_train).items())),
        "total_train_tokens": total_sft_tokens,
        "packed_4k_sequences": len(packed_ds),
        "packing_efficiency": round(total_sft_tokens / max(1, len(packed_ds) * 4096), 4),
        "planned_2epoch_steps_bs16": packed_steps_2ep,
    }
    dpo_summary = {
        "train_rows": len(dpo_train),
        "val_rows": len(dpo_val),
        "unique_clean_candidates": total_clean_dpo,
        "duplicates_dropped": dpo_dups,
        "rejected_counts": dict(dpo_reject_reasons),
        "train_sources": dict(sorted(Counter(str(r.get("source")) for r in dpo_train).items())),
        "planned_1epoch_steps_bs16": dpo_steps_1ep,
    }
    (sft_out / "summary.json").write_text(json.dumps(sft_summary, indent=2) + "\n", encoding="utf-8")
    (dpo_out / "summary.json").write_text(json.dumps(dpo_summary, indent=2) + "\n", encoding="utf-8")

    elapsed = round(time.monotonic() - t0, 2)
    return {"elapsed_sec": elapsed, "sft_v2": sft_summary, "dpo_v2": dpo_summary}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-sft-train-rows", type=int, default=100000)
    parser.add_argument("--max-dpo-train-rows", type=int, default=16000)
    args = parser.parse_args()
    report = build_datasets(
        max_sft_train_rows=args.max_sft_train_rows,
        max_dpo_train_rows=args.max_dpo_train_rows,
    )
    print(json.dumps(report, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
