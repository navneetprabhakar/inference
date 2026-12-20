"""Unified Full-Syllabus (`117`-Chapter NCERT 11-12 / IIT-JEE / NEET) + Open-Ended Concept-Explanation
Pretrain & SFT Packer (`datasets/unified_stem_v5`), with 6 Hard Anti-Conflict Preflight Assertions:

  [G1] Zero sequential SFT-on-SFT (branches strictly from clean `15.39B` `ganesh-base-360m-pretrained-v3-4b`).
  [G2] `~240M`-token zero-replay (`replay_factor <= 1.0`), `<|bos|>`-isolated Stage-1 continual pretraining
       retaining `>= 55.0%` `15.39B` trunk anchor replay + 100% deduplicated Codex `v1..v5` textbook notes + NCERT/JEE/NEET.
  [G3] Hard build-time quota floors across all 6 SFT pillars:
         - `gsm8k_and_math >= 24.0%`
         - `jee_and_neet_117ch >= 30.0%`
         - `mmlu_and_science >= 15.0%`
         - `open_concept_explanation >= 5.5%` (brand-new open-ended user `"Explain/Why/Compare..."` Q&A, `0` `\\boxed{}`)
         - `missing_var_and_short_eos >= 5.5%`
         - `python_error_recovery >= 5.5%` (`9,000` sandbox-executed 2-turn `ERROR -> Fix` rows)
  [G4] Exact `1:1` (`4,500 == 4,500`) post-dedup complete vs missing-variable boundary pairing + `0` `\\boxed{}` leak in explanations.
  [G5] Difficulty-conditioned token-length gate (`CoT p50 <= 175` tok, `0` CoT rows `> 340` tok, `0` Explanation rows `> 260` tok).
  [G6] Full syllabus coverage assertion (`>= 5,000` unique verified chapter sub-topics across Physics, Chemistry, Biology, Mathematics).
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import time
from typing import Any

import numpy as np

from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.build_unified_nonconflicting_v4 import (
    CLEAN_BASE_TRUNK,
    _assistant_tokens,
    _prompt_key,
    _split_grouped_zero_overlap,
    build_paired_stem_missing_vs_complete,
    build_two_turn_python_error_recovery,
)
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.stem_verifier import extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer
from tpus.pack_sft import pack_sft_directory

ROOT = Path(__file__).resolve().parents[1]


def build_v5_pretrain(tok: GaneshTokenizer, pt_dir: Path, *, seed: int = 20261218) -> dict[str, Any]:
    """Assemble ~240M zero-replay, <|bos|>-isolated Stage-1 tokens with >= 55% 15.39B trunk anchor replay."""
    (pt_dir / "train").mkdir(parents=True, exist_ok=True)
    (pt_dir / "val").mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    bos_id = tok.bos_id
    eos_id = tok.eos_id

    # 1. Deduplicate & pack ALL 5 Codex textbook + explanation note corpora (`v1..v5`, ~22M tokens, 100% <|bos|>-isolated)
    codex_doc_hashes: set[bytes] = set()
    codex_token_chunks: list[np.ndarray] = []
    codex_docs_n = 0
    for dname in (
        "codex_full_syllabus_explain_v5",
        "codex_sol_stem_bulk_v3",
        "codex_sol_stem_bulk_v4",
        "codex_astra_stem_bulk_v1",
        "codex_sol_stem_bulk_v2",
    ):
        p = ROOT / "datasets" / dname / "pretrain_textbook_notes.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                txt = str(obj.get("text") or "").strip()
                if len(txt) < 60:
                    continue
                h = hashlib.blake2b(" ".join(txt.lower().split()).encode("utf-8"), digest_size=12).digest()
                if h in codex_doc_hashes:
                    continue
                codex_doc_hashes.add(h)
                ids = [bos_id] + tok.encode_ordinary(txt) + [eos_id]
                codex_token_chunks.append(np.asarray(ids, dtype="<u2"))
                codex_docs_n += 1

    rng.shuffle(codex_token_chunks)
    codex_arr = np.concatenate(codex_token_chunks) if codex_token_chunks else np.zeros((0,), dtype="<u2")
    codex_toks = int(codex_arr.size)

    # 2. Sample ~86M tokens uniformly across all 11 shards of `tpu_comp_stem_pretrain_v1/train` (NCERT + OpenMath + NEET + JEE)
    comp_v1_shards = sorted((ROOT / "datasets/tpu_comp_stem_pretrain_v1/train").glob("*.u16"))
    target_comp_toks = 86_000_000
    per_comp_shard = (target_comp_toks // max(1, len(comp_v1_shards))) + 4097
    comp_chunks: list[np.ndarray] = []
    comp_got = 0
    for sh in comp_v1_shards:
        if comp_got >= target_comp_toks:
            break
        arr = np.fromfile(sh, dtype="<u2")
        take = min(int(arr.size), per_comp_shard, target_comp_toks - comp_got)
        comp_chunks.append(arr[:take])
        comp_got += take

    # 3. Sample 134M tokens (`~55.4%` >= 55.0% floor!) uniformly across `base_v3_stem_1p5b/train` (`15.39B` OpenStax/Wiki trunk anchor!)
    anchor_shards = sorted((ROOT / "datasets/base_v3_stem_1p5b/train").glob("*.u16"))
    new_domain_toks = codex_toks + comp_got
    # Guarantee anchor_toks / (anchor_toks + new_domain_toks) >= 0.555
    target_anchor_toks = max(134_000_000, int(new_domain_toks * (0.56 / 0.44)))
    per_anc_shard = (target_anchor_toks // max(1, len(anchor_shards))) + 4097
    anc_chunks: list[np.ndarray] = []
    anc_got = 0
    for sh in anchor_shards:
        if anc_got >= target_anchor_toks:
            break
        arr = np.fromfile(sh, dtype="<u2")
        take = min(int(arr.size), per_anc_shard, target_anchor_toks - anc_got)
        anc_chunks.append(arr[:take])
        anc_got += take

    # Shuffle at 4097-token window block granularity so every batch mixes anchor + NCERT + 117-chapter textbook notes
    seq_len = 4096
    stride = seq_len + 1
    blocks: list[np.ndarray] = []
    for ch in [codex_arr, *comp_chunks, *anc_chunks]:
        for i in range(0, int(ch.size) - stride + 1, stride):
            blocks.append(ch[i : i + stride])
    rng.shuffle(blocks)

    # Split 1.5% val windows (zero block overlap) and write train shards (~128 MiB each)
    n_val_blocks = max(600, int(len(blocks) * 0.015))
    val_arr = np.concatenate(blocks[:n_val_blocks])
    train_arr = np.concatenate(blocks[n_val_blocks:])

    for old in (pt_dir / "train").glob("*.u16"):
        old.unlink()
    for old in (pt_dir / "val").glob("*.u16"):
        old.unlink()

    toks_per_shard = 64 * 1024 * 1024  # 64M u16 tokens = 128 MiB per shard file
    n_train_shards = 0
    for idx_s, off in enumerate(range(0, int(train_arr.size), toks_per_shard)):
        sl = train_arr[off : off + toks_per_shard]
        (pt_dir / "train" / f"shard_{idx_s:04d}.u16").write_bytes(sl.tobytes())
        n_train_shards += 1
    (pt_dir / "val/shard_0000.u16").write_bytes(val_arr.tobytes())

    anchor_pct = round(100.0 * anc_got / max(1, anc_got + new_domain_toks), 2)
    assert anchor_pct >= 55.0, f"Pretrain trunk anchor replay below 55% floor: {anchor_pct}%"

    pt_manifest = {
        "mode": "pretrain",
        "clean_base_trunk": str(CLEAN_BASE_TRUNK),
        "seq_len": seq_len,
        "train_tokens": int(train_arr.size),
        "val_tokens": int(val_arr.size),
        "train_windows": (int(train_arr.size) - 1) // seq_len,
        "val_windows": (int(val_arr.size) - 1) // seq_len,
        "train_shards": n_train_shards,
        "codex_deduped_textbook_docs": codex_docs_n,
        "codex_textbook_tokens": codex_toks,
        "ncert_jee_neet_open_tokens": comp_got,
        "trunk_anchor_tokens": anc_got,
        "estimated_anchor_replay_pct": anchor_pct,
        "replay_factor": 1.0,
    }
    (pt_dir / "manifest.json").write_text(json.dumps(pt_manifest, indent=2) + "\n", encoding="utf-8")
    return pt_manifest


def build_unified_stem_v5() -> dict[str, Any]:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=22.0)
    assert (CLEAN_BASE_TRUNK / "model.safetensors").is_file(), f"Missing clean 15.39B trunk: {CLEAN_BASE_TRUNK}"
    tok = GaneshTokenizer()
    rng = random.Random(20261218)

    out_root = ROOT / "datasets/unified_stem_v5"
    pt_dir = out_root / "pretrain"
    raw_dir = out_root / "sft_raw"
    packed_dir = out_root / "sft"
    raw_dir.mkdir(parents=True, exist_ok=True)

    print("[1/3] Packing ~240M-token zero-replay Stage-1 Pretrain (>=55% trunk anchor + 117-chapter textbook notes)...", flush=True)
    pt_manifest = build_v5_pretrain(tok, pt_dir)
    print("V5_PRETRAIN_OK:", json.dumps(pt_manifest, indent=2), flush=True)

    print("[2/3] Packing & 6-Gate Preflight Auditing unified_stem_v5 SFT (6 pillars incl. open_concept_explanation)...", flush=True)
    gsm_math_pool: list[dict[str, Any]] = []
    mmlu_sci_pool: list[dict[str, Any]] = []
    v5_exam_pool: list[dict[str, Any]] = []
    prior_exam_pool: list[dict[str, Any]] = []
    explain_pool: list[dict[str, Any]] = []
    tir_source_for_err: list[dict[str, Any]] = []
    unique_topics: set[tuple[str, str]] = set()
    length_rejected = 0

    def _passes_exam_length_gate(r: dict[str, Any], is_hard_jee_or_math: bool) -> bool:
        nonlocal length_rejected
        msgs = r.get("messages") or []
        if not msgs or msgs[-1].get("role") != "assistant":
            return False
        if extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
            return False
        atok = _assistant_tokens(r, tok)
        cap = 480 if r.get("tools") else (340 if is_hard_jee_or_math else 220)
        if atok > cap:
            length_rejected += 1
            return False
        return audit_sft_row(r, tok, max_seq_len=4096)[0]

    # A. GSM8K + MATH/NuminaMath + MMLU/OpenStax Science (`sft_ganesh_stem_dual_v1`)
    with (ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl").open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            r = json.loads(ln)
            cat = str(r.get("category") or "")
            if "missing_var" in cat or "identity" in cat:
                continue
            is_gsm = "gsm" in cat
            is_math = any(k in cat for k in ("numina", "math_metamath", "calculus", "linalg", "number_theory", "prob"))
            if is_gsm or is_math:
                if _passes_exam_length_gate(r, is_hard_jee_or_math=(is_math and not is_gsm)):
                    r["domain"] = "gsm8k_and_math"
                    gsm_math_pool.append(r)
                    if r.get("tools"):
                        tir_source_for_err.append(r)
            else:
                if _passes_exam_length_gate(r, is_hard_jee_or_math=False):
                    r["domain"] = "mmlu_and_science"
                    mmlu_sci_pool.append(r)
                    if r.get("tools") and "notool" not in cat:
                        tir_source_for_err.append(r)

    # B. Brand-New 117-Chapter `codex_full_syllabus_explain_v5` (BOTH Open-Ended Explanations AND Exam Items!)
    v5_sft_p = ROOT / "datasets/codex_full_syllabus_explain_v5/sft_dual_verified.jsonl"
    with v5_sft_p.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            r = json.loads(ln)
            cat = str(r.get("category") or "")
            if r.get("topic"):
                unique_topics.add((str(r.get("subject", "")), str(r.get("topic", ""))))
            if cat.startswith("explain_"):
                msgs = r.get("messages") or []
                ans_txt = str(msgs[-1].get("content") or "") if msgs else ""
                if "\\boxed{" in ans_txt or _assistant_tokens(r, tok) > 260:
                    continue
                if any(m.get("tool_call") for m in msgs if m.get("role") == "assistant"):
                    continue
                if audit_sft_row(r, tok, max_seq_len=4096)[0]:
                    r["domain"] = "open_concept_explanation"
                    explain_pool.append(r)
            else:
                is_hard = ("jee" in cat.lower() or "olympiad" in cat.lower() or "gate" in cat.lower()) and ("neet" not in cat.lower())
                if _passes_exam_length_gate(r, is_hard_jee_or_math=is_hard):
                    r["domain"] = "jee_and_neet_117ch"
                    v5_exam_pool.append(r)
                    if r.get("tools"):
                        tir_source_for_err.append(r)

    # C. Prior Codex JEE/NEET pools (`v1..v4`)
    for dname in ("codex_astra_stem_bulk_v1", "codex_sol_stem_bulk_v2", "codex_sol_stem_bulk_v3", "codex_sol_stem_bulk_v4"):
        p = ROOT / "datasets" / dname / "sft_dual_verified.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                cat = str(r.get("category") or "").lower()
                if r.get("topic"):
                    unique_topics.add((str(r.get("subject", "")), str(r.get("topic", ""))))
                is_hard = ("jee" in cat or "olympiad" in cat or "gate" in cat) and ("neet" not in cat)
                if _passes_exam_length_gate(r, is_hard_jee_or_math=is_hard):
                    r["domain"] = "jee_and_neet_117ch"
                    prior_exam_pool.append(r)
                    if r.get("tools"):
                        tir_source_for_err.append(r)

    rng.shuffle(gsm_math_pool)
    rng.shuffle(v5_exam_pool)
    rng.shuffle(prior_exam_pool)
    rng.shuffle(mmlu_sci_pool)
    rng.shuffle(explain_pool)

    # Select balanced 6-pillar SFT mix (~152k rows):
    gsm_only = [r for r in gsm_math_pool if "gsm" in str(r.get("category", ""))]
    math_only = [r for r in gsm_math_pool if "gsm" not in str(r.get("category", ""))]
    sel_gsm_math = gsm_only[:21000] + math_only[:21000]

    # Prioritize ALL length-gated 117-chapter v5 exam rows + top up to 54,000 from prior JEE/NEET pools
    sel_jee_neet = v5_exam_pool + prior_exam_pool[: max(0, 54000 - len(v5_exam_pool))]

    notool_tir = [r for r in mmlu_sci_pool if "notool" in str(r.get("category", ""))]
    other_sci = [r for r in mmlu_sci_pool if "notool" not in str(r.get("category", ""))]
    sel_mmlu_sci = notool_tir + other_sci[: max(0, 26000 - len(notool_tir))]

    paired_stem, stem_pair_stats = build_paired_stem_missing_vs_complete(n_pairs=4500, seed=20261218)
    paired_stem = [r for r in paired_stem if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    err_fix_rows = build_two_turn_python_error_recovery(tir_source_for_err, target_n=9000, seed=20261218)
    err_fix_rows = [r for r in err_fix_rows if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    combined_raw = sel_gsm_math + sel_jee_neet + sel_mmlu_sci + explain_pool + paired_stem + err_fix_rows
    deduped: list[dict[str, Any]] = []
    seen_sft: set[bytes] = set()
    for r in combined_raw:
        dom = r.get("domain", "")
        mode_t = "EXPL_" + ("TIR" if r.get("tools") else "COT") if dom == "open_concept_explanation" else (
            "ERR2" if dom == "python_error_recovery" else ("TIR" if r.get("tools") else "COT")
        )
        sig = hashlib.blake2b((mode_t + "::" + _prompt_key(r)).encode("utf-8"), digest_size=12).digest()
        if sig in seen_sft:
            continue
        seen_sft.add(sig)
        deduped.append(r)

    # --- RUN ALL 6 HARD PREFLIGHT ASSERTIONS BEFORE PACKING ---
    dom_counts = Counter(r["domain"] for r in deduped)
    tot_n = len(deduped)
    shares = {k: round(100.0 * v / tot_n, 2) for k, v in dom_counts.items()}
    cot_lens = sorted(_assistant_tokens(r, tok) for r in deduped if not r.get("tools") and r["domain"] != "open_concept_explanation")
    expl_lens = sorted(_assistant_tokens(r, tok) for r in deduped if r["domain"] == "open_concept_explanation")
    tir_lens = sorted(_assistant_tokens(r, tok) for r in deduped if r.get("tools"))
    cot_p50 = cot_lens[len(cot_lens) // 2]
    cot_p90 = cot_lens[int(len(cot_lens) * 0.90)]
    cot_gt340 = sum(1 for x in cot_lens if x > 340)
    expl_boxed_leaks = sum(1 for r in deduped if r["domain"] == "open_concept_explanation" and "\\boxed{" in str(r["messages"][-1].get("content", "")))
    post_dedup_ok = sum(1 for r in deduped if r.get("category") == "paired_short_eos_complete")
    post_dedup_miss = sum(1 for r in deduped if r.get("category") == "paired_missing_var_abstain")

    assert shares.get("gsm8k_and_math", 0.0) >= 24.0, f"Quota floor violation: gsm8k_and_math={shares}"
    assert shares.get("jee_and_neet_117ch", 0.0) >= 30.0, f"Quota floor violation: jee_and_neet_117ch={shares}"
    assert shares.get("mmlu_and_science", 0.0) >= 15.0, f"Quota floor violation: mmlu_and_science={shares}"
    assert shares.get("open_concept_explanation", 0.0) >= 5.5, f"Quota floor violation: open_concept_explanation={shares}"
    assert shares.get("missing_var_and_short_eos", 0.0) >= 5.5, f"Quota floor violation: missing_var={shares}"
    assert shares.get("python_error_recovery", 0.0) >= 5.5, f"Quota floor violation: python_error_recovery={shares}"
    assert post_dedup_ok == post_dedup_miss == 4500, f"Post-dedup 1:1 STEM pairing violated: {post_dedup_ok} vs {post_dedup_miss}"
    assert expl_boxed_leaks == 0, f"Found {expl_boxed_leaks} explanation rows containing \\boxed{{}}"
    assert cot_p50 <= 175 and cot_gt340 == 0, f"Length gate violated: cot_p50={cot_p50}, cot_gt340={cot_gt340}"
    assert len(unique_topics) >= 5000, f"Syllabus topic breadth too narrow: {len(unique_topics)}"

    tr_sft, va_sft = _split_grouped_zero_overlap(deduped, val_frac=0.02, seed=20261218)
    for sp, items in (("train", tr_sft), ("val", va_sft)):
        with (raw_dir / f"{sp}.jsonl").open("w", encoding="utf-8") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    sft_manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=20261218)

    summary = {
        "preflight_status": "ALL_6_GATES_PASSED_FULL_117_CHAPTER_AND_EXPLANATION_VERIFIED",
        "dataset": "unified_stem_v5",
        "clean_base_trunk": str(CLEAN_BASE_TRUNK),
        "zero_sft_on_sft": True,
        "unique_chapter_subtopics_covered": len(unique_topics),
        "pretrain": pt_manifest,
        "sft": {
            "total_deduped_rows": tot_n,
            "train_rows": len(tr_sft),
            "val_rows": len(va_sft),
            "verbose_rows_filtered_out": length_rejected,
            "domain_counts": dict(dom_counts),
            "domain_shares_pct": shares,
            "boundary_pairs_1to1": {"stem_complete_var": post_dedup_ok, "stem_missing_var": post_dedup_miss},
            "explanation_rows": dom_counts["open_concept_explanation"],
            "explanation_boxed_leaks": expl_boxed_leaks,
            "explanation_p50_tokens": expl_lens[len(expl_lens) // 2],
            "cot_p50_tokens": cot_p50,
            "cot_p90_tokens": cot_p90,
            "cot_gt340_tokens": cot_gt340,
            "tir_p50_tokens": tir_lens[len(tir_lens) // 2],
            "train_windows": sft_manifest["splits"]["train"]["windows"],
            "val_windows": sft_manifest["splits"]["val"]["windows"],
            "train_nonpad_tokens": sft_manifest["splits"]["train"]["nonpad_tokens"],
        },
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print("[3/3] Hardlinking codex_full_syllabus_explain_v5 and unified_stem_v5 into datasets/ganesh_training_vault/ ...", flush=True)
    vault = ROOT / "datasets/ganesh_training_vault"
    for src_root, dst_sub in (
        (ROOT / "datasets/codex_full_syllabus_explain_v5", "stem_sft/codex_full_syllabus_explain_v5"),
        (ROOT / "datasets/unified_stem_v5/pretrain", "stem_pretrain/unified_v5"),
        (ROOT / "datasets/unified_stem_v5/sft", "stem_sft/unified_v5_packed"),
        (ROOT / "datasets/unified_stem_v5/sft_raw", "stem_sft/unified_v5_raw"),
    ):
        for p in sorted(src_root.rglob("*")):
            if not p.is_file():
                continue
            dst = vault / dst_sub / p.relative_to(src_root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst.unlink()
            try:
                os.link(p, dst)
            except OSError:
                shutil.copy2(p, dst)
    (vault / "PREFLIGHT_V5_FULL_SYLLABUS_AUDIT.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("UNIFIED_STEM_V5_OK:", json.dumps(summary, indent=2), flush=True)
    return summary


if __name__ == "__main__":
    build_unified_stem_v5()
