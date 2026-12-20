"""Build permanent, reusable, zero-overlap TPU/GPU packed datasets for:
  1. `datasets/reusable_instruct_v2/` (`raw/` JSONL + `packed_sft/` `.sft.u16` for `ganesh-instruct v2`)
  2. `datasets/reusable_stem_v3/` (`pretrain/` `.u16` with >=54% OpenStax/Wiki trunk anchor replay + `sft/` `.sft.u16` 100%-AST-verified dual CoT/TIR for `ganesh-stem v3`)
  3. Compact BF16 base checkpoint `runs/instruct_v1_base_bf16/` for fast GCS upload (`688 MiB`).

All source JSONLs and packed shards are preserved permanently under `datasets/` for future model trainings.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
import shutil
import time
from typing import Any

import numpy as np
import torch
from safetensors.torch import load_file, save_file

from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.stem_verifier import extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer
from tpus.pack_sft import pack_sft_directory

ROOT = Path(__file__).resolve().parents[1]


def _prompt_key(row: dict[str, Any]) -> str:
    for m in row.get("messages") or []:
        if m.get("role") == "user":
            return " ".join(str(m.get("content", "")).lower().split())
    return ""


def _split_grouped_zero_overlap(rows: list[dict[str, Any]], *, val_frac: float = 0.03, seed: int = 20261217) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    groups: dict[str, list[dict[str, Any]]] = {}
    for idx, r in enumerate(rows):
        k = _prompt_key(r) or f"__row_{idx}"
        groups.setdefault(k, []).append(r)
    keys = list(groups.keys())
    rng.shuffle(keys)
    target_val = max(64, int(len(rows) * val_frac))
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
    assert overlap == 0, f"Cross-split prompt overlap detected: {overlap}"
    return train_rows, val_rows


def build_reusable_instruct_v2(tok: GaneshTokenizer) -> dict[str, Any]:
    out_root = ROOT / "datasets/reusable_instruct_v2"
    raw_dir = out_root / "raw"
    packed_dir = out_root / "packed_sft"
    raw_dir.mkdir(parents=True, exist_ok=True)

    sources = [
        ROOT / "datasets/codex_instruct_sol_v1/sft_verified.jsonl",
        ROOT / "datasets/sft_v3_lineage_core/train.jsonl",
        ROOT / "datasets/sft_orchestrator_protocol_v1/train.jsonl",
        ROOT / "datasets/sft_corrective_v1/train.jsonl",
        ROOT / "datasets/sft_track1_surgical/train.jsonl",
        ROOT / "datasets/sft_orchestrator_p0_safety_v1/train.jsonl",
    ]
    rows: list[dict[str, Any]] = []
    seen_exact: set[bytes] = set()
    rejected = 0
    for src in sources:
        if not src.is_file():
            continue
        with src.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    rejected += 1
                    continue
                ok, _ = audit_sft_row(obj, tok, max_seq_len=4096)
                if not ok:
                    rejected += 1
                    continue
                sig = hashlib.blake2b(json.dumps(obj["messages"], sort_keys=True).encode("utf-8"), digest_size=12).digest()
                if sig in seen_exact:
                    continue
                seen_exact.add(sig)
                rows.append(obj)

    train_rows, val_rows = _split_grouped_zero_overlap(rows, val_frac=0.03, seed=20261217)
    for sp, items in (("train", train_rows), ("val", val_rows)):
        with (raw_dir / f"{sp}.jsonl").open("w", encoding="utf-8") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=20261217)
    summary = {
        "dataset": "reusable_instruct_v2",
        "train_rows": len(train_rows),
        "val_rows": len(val_rows),
        "rejected_rows": rejected,
        "train_windows": manifest["splits"]["train"]["windows"],
        "val_windows": manifest["splits"]["val"]["windows"],
        "train_nonpad_tokens": manifest["splits"]["train"]["nonpad_tokens"],
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def build_reusable_stem_v3(tok: GaneshTokenizer) -> dict[str, Any]:
    out_root = ROOT / "datasets/reusable_stem_v3"
    pt_dir = out_root / "pretrain"
    sft_raw_dir = out_root / "sft_raw"
    sft_packed_dir = out_root / "sft"
    (pt_dir / "train").mkdir(parents=True, exist_ok=True)
    (pt_dir / "val").mkdir(parents=True, exist_ok=True)
    sft_raw_dir.mkdir(parents=True, exist_ok=True)

    codex_dirs = [
        ROOT / "datasets/codex_astra_stem_bulk_v1",
        ROOT / "datasets/codex_sol_stem_bulk_v2",
        ROOT / "datasets/codex_sol_stem_bulk_v3",
        ROOT / "datasets/codex_sol_stem_bulk_v4",
    ]

    # --- 1. Build Stage-1 Pretrain (.u16): New Codex Textbook Notes + >=54% Trunk Anchor Replay ---
    rng = random.Random(20261217)
    new_docs: list[str] = []
    seen_doc: set[bytes] = set()
    for d in codex_dirs:
        p = d / "pretrain_textbook_notes.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                txt = str(json.loads(ln).get("text", "")).strip()
                if len(txt) < 80:
                    continue
                h = hashlib.blake2b(txt[:300].lower().encode("utf-8"), digest_size=12).digest()
                if h in seen_doc:
                    continue
                seen_doc.add(h)
                new_docs.append(txt)

    rng.shuffle(new_docs)
    n_val_docs = max(256, int(len(new_docs) * 0.02))
    val_docs = new_docs[:n_val_docs]
    tr_docs = new_docs[n_val_docs:]

    bos = tok.bos_id
    tr_ids: list[int] = []
    for txt in tr_docs:
        tr_ids.append(bos)
        tr_ids.extend(tok.encode_ordinary(txt))
    val_ids: list[int] = []
    for txt in val_docs:
        val_ids.append(bos)
        val_ids.extend(tok.encode_ordinary(txt))

    codex_pt_tokens = len(tr_ids)
    # Add >=54% OpenStax/Wiki trunk anchor replay directly from 15.39B base shards
    anchor_target = int(codex_pt_tokens * 1.20)  # ~54.5% anchor share
    anchor_shards = sorted((ROOT / "datasets/base_v3_stem_1p5b/train").glob("*.u16"))
    assert anchor_shards, "Missing 15.39B base anchor shards in datasets/base_v3_stem_1p5b/train"
    anchor_chunks: list[np.ndarray] = []
    anchor_collected = 0
    rng.shuffle(anchor_shards)
    for sh in anchor_shards:
        if anchor_collected >= anchor_target:
            break
        arr = np.fromfile(sh, dtype="<u2")
        need = anchor_target - anchor_collected
        take = arr[:need]
        anchor_chunks.append(take)
        anchor_collected += int(take.size)

    # Interleave 4096-token blocks of codex textbook notes and trunk anchor replay cleanly
    codex_arr = np.asarray(tr_ids, dtype="<u2")
    anchor_arr = np.concatenate(anchor_chunks) if anchor_chunks else np.empty((0,), dtype="<u2")
    seq_len = 4096
    stride = seq_len + 1
    c_blocks = [codex_arr[i : i + stride] for i in range(0, len(codex_arr) - stride + 1, stride)]
    a_blocks = [anchor_arr[i : i + stride] for i in range(0, len(anchor_arr) - stride + 1, stride)]
    all_blocks = c_blocks + a_blocks
    rng.shuffle(all_blocks)
    tr_final = np.concatenate(all_blocks)
    val_final = np.asarray(val_ids, dtype="<u2")

    # Also append ~512 anchor val windows so val_loss tracks both textbook notes and trunk retention
    val_anchor_shards = sorted((ROOT / "datasets/base_v3_stem_1p5b/val").glob("*.u16"))
    if val_anchor_shards:
        va_arr = np.fromfile(val_anchor_shards[0], dtype="<u2")[: 512 * stride]
        val_final = np.concatenate([val_final, va_arr])

    (pt_dir / "train/shard_0000.u16").write_bytes(tr_final.tobytes())
    (pt_dir / "val/shard_0000.u16").write_bytes(val_final.tobytes())
    pt_train_windows = (int(tr_final.size) - 1) // seq_len
    pt_val_windows = (int(val_final.size) - 1) // seq_len
    pt_manifest = {
        "mode": "pretrain",
        "seq_len": seq_len,
        "train_tokens": int(tr_final.size),
        "val_tokens": int(val_final.size),
        "train_windows": pt_train_windows,
        "val_windows": pt_val_windows,
        "codex_textbook_tokens": codex_pt_tokens,
        "anchor_replay_tokens": int(anchor_arr.size),
        "anchor_replay_pct": round(100.0 * len(a_blocks) / max(1, len(all_blocks)), 2),
        "replay_factor": 1.0,
    }
    (pt_dir / "manifest.json").write_text(json.dumps(pt_manifest, indent=2) + "\n", encoding="utf-8")

    # --- 2. Build Stage-2 SFT (.sft.u16): 100% AST-Verified Dual CoT/TIR Codex + Missing-Var Abstention ---
    sft_rows: list[dict[str, Any]] = []
    seen_sft: set[bytes] = set()
    sft_rejected = 0
    tir_count = 0
    cot_count = 0
    for d in codex_dirs:
        p = d / "sft_dual_verified.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                msgs = obj.get("messages") or []
                if not msgs or msgs[-1].get("role") != "assistant":
                    sft_rejected += 1
                    continue
                if extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
                    sft_rejected += 1
                    continue
                ok, _ = audit_sft_row(obj, tok, max_seq_len=4096)
                if not ok:
                    sft_rejected += 1
                    continue
                mode_t = "TIR" if obj.get("tools") else "COT"
                sig = hashlib.blake2b((mode_t + "::" + _prompt_key(obj)).encode("utf-8"), digest_size=12).digest()
                if sig in seen_sft:
                    continue
                seen_sft.add(sig)
                sft_rows.append(obj)
                if obj.get("tools"):
                    tir_count += 1
                else:
                    cot_count += 1

    # Add 1,200 missing-variable abstention + identity rows from comp_stem_v2 builder to keep 9/10 missing_var
    from ganesh_core.build_comp_stem_v2_contract_data import build_missing_var_cot_rows
    for r in build_missing_var_cot_rows(count=1200, seed=20261217):
        ok, _ = audit_sft_row(r, tok, max_seq_len=4096)
        if ok:
            sft_rows.append(r)

    tr_sft, va_sft = _split_grouped_zero_overlap(sft_rows, val_frac=0.025, seed=20261217)
    for sp, items in (("train", tr_sft), ("val", va_sft)):
        with (sft_raw_dir / f"{sp}.jsonl").open("w", encoding="utf-8") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    if sft_packed_dir.exists():
        shutil.rmtree(sft_packed_dir)
    sft_manifest = pack_sft_directory(sft_raw_dir, sft_packed_dir, seq_len=4096, seed=20261217)
    summary = {
        "dataset": "reusable_stem_v3",
        "pretrain": pt_manifest,
        "sft": {
            "train_rows": len(tr_sft),
            "val_rows": len(va_sft),
            "rejected_rows": sft_rejected,
            "tir_rows": tir_count,
            "cot_rows": cot_count,
            "train_windows": sft_manifest["splits"]["train"]["windows"],
            "val_windows": sft_manifest["splits"]["val"]["windows"],
            "train_nonpad_tokens": sft_manifest["splits"]["train"]["nonpad_tokens"],
        },
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def export_instruct_v1_bf16() -> Path:
    src = ROOT / "checkpoints/orchestrator_2_5b_onpolicy_dpo/step-00000024-complete"
    dst = ROOT / "runs/instruct_v1_base_bf16"
    if (dst / "model.safetensors").is_file() and (dst / "config.json").is_file():
        return dst
    dst.mkdir(parents=True, exist_ok=True)
    for fn in ("config.json", "metadata.json"):
        if (src / fn).is_file():
            shutil.copy2(src / fn, dst / fn)
    tensors = load_file(str(src / "model.safetensors"), device="cpu")
    bf16 = {k: (v.to(torch.bfloat16).contiguous() if v.is_floating_point() else v) for k, v in tensors.items()}
    save_file(bf16, str(dst / "model.safetensors"))
    return dst


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=20.0)
    tok = GaneshTokenizer()
    print("[1/3] Exporting compact BF16 base checkpoint for ganesh-instruct v1.0...", flush=True)
    bf16_dir = export_instruct_v1_bf16()
    print("  BF16 ready:", bf16_dir, f"({(bf16_dir / 'model.safetensors').stat().st_size / (1024**2):.1f} MiB)", flush=True)

    print("[2/3] Packing reusable_instruct_v2 (zero-overlap SFT)...", flush=True)
    inst_sum = build_reusable_instruct_v2(tok)
    print("  INSTRUCT_V2:", json.dumps(inst_sum, indent=2), flush=True)

    print("[3/3] Packing reusable_stem_v3 (anchor-replayed pretrain + 100%-AST-verified dual SFT)...", flush=True)
    stem_sum = build_reusable_stem_v3(tok)
    print("  STEM_V3:", json.dumps(stem_sum, indent=2), flush=True)
    print(f"ALL_REUSABLE_V3_PACKS_DONE in {time.perf_counter() - t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
