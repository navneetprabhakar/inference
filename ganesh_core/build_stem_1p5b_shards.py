"""Pack `+1.50B` (`1,500,512,256` train + `16,777,216` val) Zero-Replay, `0%`-Chat, `13`-Gram-Decontaminated
STEM, Multi-Step Word-Math, English Wikipedia, and Concise-QA `.u16` Shards (`datasets/base_v3_stem_1p5b`).

4 Targeted Streams (`STEM_1P5B_MIX`, `replay_factor <= 1.0`, `1,075,158` eval 13-grams filtered):
  1. `openstax_finemath_stem` (35% = ~525.2M tok):
     - All 15 local OpenStax math, algebra, calculus, statistics, university/college physics, chemistry,
       organic chemistry, biology, microbiology, astronomy, data science, and Python textbooks + `finemath-4plus`
       (shards 00002..00063, zero overlap with Phase-2).
  2. `word_math_gsm_numina` (25% = ~375.1M tok):
     - Decontaminated `openai/gsm8k` train + `meta-math/MetaMathQA` (395k word/math problems) +
       `AI-MO/NuminaMath-CoT` (859k step-by-step math solutions) + Python-verified prose-to-operator derivations.
  3. `en_wikipedia_fineweb_stem` (25% = ~375.1M tok):
     - `wikimedia/wikipedia` (`20231101.en` full English Wikipedia encyclopedic articles) + Simple English Wikipedia
       + `HuggingFaceTB/smollm-corpus` (`fineweb-edu-dedup` & `cosmopedia-v2`, shards 00002+).
  4. `concise_qa_boolq_web_anchor` (15% = ~225.1M tok):
     - Concise `Question -> short term / yes / no` calibration (`google/boolq` train, `ai2_arc` train,
       `openbookqa` train, `commonsense_qa` train, `trivia_qa` train, local SQuAD v2 train) + general
       `fineweb-edu-dedup` & structured Python/code anchor (`0%` conversational filler, locks `PIQA >= 70%`).
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import tempfile
import time
from typing import Any

from huggingface_hub import HfApi, hf_hub_download
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import (
    disk_guard,
    extract_openstax_stem_documents,
    generate_code_and_mcp_schema_docs,
    is_clean_text,
)
from ganesh_core.build_stem_recall_local import (
    STEM_OPENSTAX_BOOKS,
    build_eval_13gram_banlist,
    is_decontaminated,
    iter_anchor_replay,
    iter_encyclopedic_wiki_and_short_qa,
    iter_prose_word_math_and_stem,
)
from ganesh_core.stream_v3_2b_shards import _chunk_token_body, _DocSpoolWriter, _iter_spool
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

STEM_1P5B_MIX: dict[str, float] = {
    "openstax_finemath_stem": 0.35,
    "word_math_gsm_numina": 0.25,
    "en_wikipedia_fineweb_stem": 0.25,
    "concise_qa_boolq_web_anchor": 0.15,
}


def _hf_get(repo: str, filename: str) -> Path:
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"
    try:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True))
    except Exception:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename))


def build_stem_1p5b_shards(
    output_dir: Path,
    *,
    target_train_tokens: int = 1_500_512_256,  # 5,724 steps * 262,144 tok/step on 4x A100
    target_val_tokens: int = 16_777_216,
    seq_len: int = 4096,
    shard_tokens: int = 52_428_800,
    seed: int = 2026121507,
    min_free_gb: float = 20.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    out = Path(output_dir)
    if out.exists():
        shutil.rmtree(out)
    disk_guard(out, int((target_train_tokens + target_val_tokens) * 2.4), min_free_gb)

    tok = GaneshTokenizer()
    bos, eos = tok.bos_id, tok.eos_id
    max_body = seq_len - 2
    seen_hashes: set[bytes] = set()
    stats: Counter = Counter()
    ban = build_eval_13gram_banlist()
    print(f"[+0.0m] Indexed {len(ban):,} benchmark 13-grams for strict decontamination", flush=True)

    need = {("train", s): math.ceil(target_train_tokens * w * 1.02) for s, w in STEM_1P5B_MIX.items()}
    for s, w in STEM_1P5B_MIX.items():
        need[("val", s)] = math.ceil(target_val_tokens * w * 1.12)

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pack_1p5b_", dir=out.parent) as tmp_s:
        work = Path(tmp_s)
        spools = {
            (sp, s): _DocSpoolWriter(work / f"{sp}_{s}.spool")
            for sp in ("train", "val")
            for s in STEM_1P5B_MIX
        }

        def stream_done(s: str) -> bool:
            return spools[("train", s)].tokens >= need[("train", s)] and spools[("val", s)].tokens >= need[("val", s)]

        def pick_split(s: str, digest: bytes) -> str:
            want_val = spools[("val", s)].tokens < need[("val", s)]
            want_tr = spools[("train", s)].tokens < need[("train", s)]
            if want_val and (digest[0] < 6 or not want_tr):
                return "val"
            return "train"

        def ingest_texts(s: str, texts: list[str], *, check_13gram: bool = True) -> None:
            clean_batch: list[tuple[str, bytes]] = []
            for t in texts:
                if stream_done(s):
                    break
                if not t or len(t) < 48 or "<|" in t:
                    continue
                if not is_clean_text(t):
                    continue
                if check_13gram and not is_decontaminated(t, ban):
                    stats["decontam_dropped"] += 1
                    continue
                d = hashlib.blake2b(t.strip().encode("utf-8", errors="ignore"), digest_size=16).digest()
                if d in seen_hashes:
                    continue
                seen_hashes.add(d)
                clean_batch.append((t, d))
            if not clean_batch:
                return
            encoded = tok.enc.encode_ordinary_batch([x[0] for x in clean_batch], num_threads=8)
            for (_, d), body_ids in zip(clean_batch, encoded):
                if stream_done(s):
                    break
                sp = pick_split(s, d)
                if spools[(sp, s)].tokens >= need[(sp, s)]:
                    sp = "val" if sp == "train" else "train"
                    if spools[(sp, s)].tokens >= need[(sp, s)]:
                        continue
                for seg in _chunk_token_body(body_ids, max_body=max_body, min_body=20):
                    spools[(sp, s)].append([bos, *seg, eos])
                    stats[f"{s}_docs"] += 1
                    if spools[(sp, s)].tokens >= need[(sp, s)]:
                        break

        def log_p(msg: str) -> None:
            tr_m = {s: round(spools[("train", s)].tokens / 1e6, 1) for s in STEM_1P5B_MIX}
            print(
                f"[+{(time.perf_counter()-t0)/60:4.1f}m] {msg} | train_M={tr_m} | decontam_drops={stats['decontam_dropped']}",
                flush=True,
            )

        # =====================================================================
        # STREAM 1: openstax_finemath_stem (35% = ~525.2M tok)
        # =====================================================================
        log_p("Stream 1/4: openstax_finemath_stem (15 OpenStax STEM textbooks + FineMath-4plus shards 00002+)")
        os_batch: list[str] = []
        os_root = ROOT / "raw_data/openstax"
        for book in STEM_OPENSTAX_BOOKS:
            bdir = os_root / book
            if not bdir.is_dir():
                continue
            for doc, _ in extract_openstax_stem_documents(bdir, tok, max_doc_tokens=2048, min_chars=160):
                os_batch.append(doc)
                if len(os_batch) >= 512:
                    ingest_texts("openstax_finemath_stem", os_batch)
                    os_batch.clear()
        if os_batch:
            ingest_texts("openstax_finemath_stem", os_batch)
            os_batch.clear()
        log_p("  Ingested all 15 local OpenStax STEM textbook bundles")

        for idx_fm in range(2, 64):
            if stream_done("openstax_finemath_stem"):
                break
            rel_f = f"finemath-4plus/train-{idx_fm:05d}-of-00064.parquet"
            lp = _hf_get("HuggingFaceTB/finemath", rel_f)
            pf = pq.ParquetFile(lp)
            for rb in pf.iter_batches(batch_size=4096, columns=["text"]):
                ingest_texts("openstax_finemath_stem", [str(v) for v in rb.column(0).to_pylist() if v])
                if stream_done("openstax_finemath_stem"):
                    break
            log_p(f"  Processed {rel_f}")

        # =====================================================================
        # STREAM 2: word_math_gsm_numina (25% = ~375.1M tok)
        # =====================================================================
        log_p("Stream 2/4: word_math_gsm_numina (GSM8K train + MetaMathQA-395K + NuminaMath-CoT + verified derivations)")
        wm_batch: list[str] = []
        for doc in iter_prose_word_math_and_stem(seed, ban):
            wm_batch.append(doc)
            if len(wm_batch) >= 2048:
                ingest_texts("word_math_gsm_numina", wm_batch, check_13gram=False)
                wm_batch.clear()
                if stream_done("word_math_gsm_numina"):
                    break
        if wm_batch:
            ingest_texts("word_math_gsm_numina", wm_batch, check_13gram=False)
            wm_batch.clear()
        log_p("  Ingested GSM8K train + 45k Python-verified prose-to-operator derivations")

        # MetaMathQA-395K (multi-step prose word problems & MATH solutions)
        if not stream_done("word_math_gsm_numina"):
            try:
                mm_path = _hf_get("meta-math/MetaMathQA", "MetaMathQA-395K.json")
                mm_rows = json.loads(mm_path.read_text(encoding="utf-8"))
                random.Random(seed + 17).shuffle(mm_rows)
                for r in mm_rows:
                    q = str(r.get("query", "")).strip()
                    a = str(r.get("response", "")).strip()
                    if q and a:
                        wm_batch.append(f"Question: {q}\nAnswer: {a}")
                    if len(wm_batch) >= 4096:
                        ingest_texts("word_math_gsm_numina", wm_batch)
                        wm_batch.clear()
                        if stream_done("word_math_gsm_numina"):
                            break
                if wm_batch:
                    ingest_texts("word_math_gsm_numina", wm_batch)
                    wm_batch.clear()
                log_p("  Ingested MetaMathQA-395K")
            except Exception as exc:
                print(f"  [warn] MetaMathQA skipped ({exc}); continuing with NuminaMath-CoT", flush=True)

        # NuminaMath-CoT (5 parquet shards, ~859k problems)
        for idx_nm in range(5):
            if stream_done("word_math_gsm_numina"):
                break
            rel_nm = f"data/train-{idx_nm:05d}-of-00005.parquet"
            lp = _hf_get("AI-MO/NuminaMath-CoT", rel_nm)
            pf = pq.ParquetFile(lp)
            for rb in pf.iter_batches(batch_size=4096, columns=["problem", "solution"]):
                probs = rb.column(0).to_pylist()
                sols = rb.column(1).to_pylist()
                docs = [
                    f"Question: {str(p).strip()}\nAnswer: {str(s).strip()}"
                    for p, s in zip(probs, sols)
                    if p and s
                ]
                ingest_texts("word_math_gsm_numina", docs)
                if stream_done("word_math_gsm_numina"):
                    break
            log_p(f"  Processed NuminaMath-CoT {rel_nm}")

        # Fallback top-up from FineMath-4plus late shards if still short
        for idx_fm in range(50, 64):
            if stream_done("word_math_gsm_numina"):
                break
            lp = _hf_get("HuggingFaceTB/finemath", f"finemath-4plus/train-{idx_fm:05d}-of-00064.parquet")
            pf = pq.ParquetFile(lp)
            for rb in pf.iter_batches(batch_size=4096, columns=["text"]):
                ingest_texts("word_math_gsm_numina", [str(v) for v in rb.column(0).to_pylist() if v])
                if stream_done("word_math_gsm_numina"):
                    break

        # =====================================================================
        # STREAM 3: en_wikipedia_fineweb_stem (25% = ~375.1M tok)
        # =====================================================================
        log_p("Stream 3/4: en_wikipedia_fineweb_stem (English Wikipedia 20231101.en + FineWeb-Edu-Dedup + Cosmopedia-v2)")
        wiki_goal_tr = int(need[("train", "en_wikipedia_fineweb_stem")] * 0.62)
        for idx_wk in range(41):
            if spools[("train", "en_wikipedia_fineweb_stem")].tokens >= wiki_goal_tr:
                break
            rel_wk = f"20231101.en/train-{idx_wk:05d}-of-00041.parquet"
            lp = _hf_get("wikimedia/wikipedia", rel_wk)
            pf = pq.ParquetFile(lp)
            for rb in pf.iter_batches(batch_size=4096, columns=["title", "text"]):
                titles = rb.column(0).to_pylist()
                bodies = rb.column(1).to_pylist()
                docs = [
                    f"# {str(ti).strip()}\n\n{str(bo).strip()}"
                    for ti, bo in zip(titles, bodies)
                    if ti and bo and len(str(bo)) >= 280
                ]
                ingest_texts("en_wikipedia_fineweb_stem", docs)
                if spools[("train", "en_wikipedia_fineweb_stem")].tokens >= wiki_goal_tr:
                    break
            log_p(f"  Processed English Wikipedia {rel_wk}")

        # Top up remaining ~38% of Stream 3 with Cosmopedia-v2 & FineWeb-Edu-Dedup (shards 00002+)
        for idx_cp in range(2, 40):
            if stream_done("en_wikipedia_fineweb_stem"):
                break
            rel_cp = (
                f"cosmopedia-v2/train-{idx_cp:05d}-of-00104.parquet"
                if idx_cp % 2 == 0
                else f"fineweb-edu-dedup/train-{idx_cp:05d}-of-00234.parquet"
            )
            lp = _hf_get("HuggingFaceTB/smollm-corpus", rel_cp)
            pf = pq.ParquetFile(lp)
            for rb in pf.iter_batches(batch_size=4096, columns=["text"]):
                ingest_texts("en_wikipedia_fineweb_stem", [str(v) for v in rb.column(0).to_pylist() if v])
                if stream_done("en_wikipedia_fineweb_stem"):
                    break
            log_p(f"  Processed smollm-corpus {rel_cp}")

        # =====================================================================
        # STREAM 4: concise_qa_boolq_web_anchor (15% = ~225.1M tok, 0% chat!)
        # =====================================================================
        log_p("Stream 4/4: concise_qa_boolq_web_anchor (BoolQ/ARC/OBQA/CSQA/TriviaQA concise QA + Web/Code anchor)")
        s4_batch: list[str] = []

        # 4a. BoolQ train split (`passage\nQuestion: ...?\nAnswer: yes/no` — directly fixes BoolQ raw log-prob!)
        bq_lp = _hf_get("google/boolq", "data/train-00000-of-00001.parquet")
        bq_rows = pq.read_table(bq_lp).to_pylist()
        random.Random(seed + 41).shuffle(bq_rows)
        for i in range(0, len(bq_rows), 4):
            grp = bq_rows[i : i + 4]
            s4_batch.append(
                "\n\n".join(
                    f"{str(r['passage']).strip()}\nQuestion: {str(r['question']).strip()}?\nAnswer: {'yes' if r['answer'] else 'no'}"
                    for r in grp
                )
            )
        ingest_texts("concise_qa_boolq_web_anchor", s4_batch)
        s4_batch.clear()

        # 4b. Simple English Wiki + ARC/OBQA/CSQA/TriviaQA train short-answer QAs + SQuAD grounded reading
        for doc in iter_encyclopedic_wiki_and_short_qa(seed + 55, ban):
            s4_batch.append(doc)
            if len(s4_batch) >= 2048:
                ingest_texts("concise_qa_boolq_web_anchor", s4_batch, check_13gram=False)
                s4_batch.clear()
                if spools[("train", "concise_qa_boolq_web_anchor")].tokens >= int(need[("train", "concise_qa_boolq_web_anchor")] * 0.45):
                    break
        for doc in iter_anchor_replay(seed + 66, ban):
            s4_batch.append(doc)
            if len(s4_batch) >= 1024:
                ingest_texts("concise_qa_boolq_web_anchor", s4_batch, check_13gram=False)
                s4_batch.clear()
        if s4_batch:
            ingest_texts("concise_qa_boolq_web_anchor", s4_batch, check_13gram=False)
            s4_batch.clear()
        log_p("  Ingested BoolQ train + concise short-answer QA + SQuAD grounded reading")

        # 4c. Structured Python/JSON code (~25M tok) + general FineWeb-Edu anchor (locks PIQA >= 70% & HellaSwag)
        code_batch = list(generate_code_and_mcp_schema_docs(seed + 77, count=30_000))
        for st_c in range(0, len(code_batch), 2048):
            ingest_texts("concise_qa_boolq_web_anchor", code_batch[st_c : st_c + 2048])
        del code_batch

        for idx_fw in range(60, 140):
            if stream_done("concise_qa_boolq_web_anchor"):
                break
            rel_fw = f"fineweb-edu-dedup/train-{idx_fw:05d}-of-00234.parquet"
            lp = _hf_get("HuggingFaceTB/smollm-corpus", rel_fw)
            pf = pq.ParquetFile(lp)
            for rb in pf.iter_batches(batch_size=4096, columns=["text"]):
                ingest_texts("concise_qa_boolq_web_anchor", [str(v) for v in rb.column(0).to_pylist() if v])
                if stream_done("concise_qa_boolq_web_anchor"):
                    break
            log_p(f"  Processed anchor {rel_fw}")

        for sp in ("train", "val"):
            for s in STEM_1P5B_MIX:
                spools[(sp, s)].close()
                req_s = math.ceil((target_train_tokens if sp == "train" else target_val_tokens) * STEM_1P5B_MIX[s])
                if spools[(sp, s)].tokens < req_s:
                    raise RuntimeError(f"Underfilled {sp}/{s}: got {spools[(sp, s)].tokens} < {req_s}")

        # =====================================================================
        # INTERLEAVE ZERO-REPLAY `.u16` SHARDS
        # =====================================================================
        log_p("Interleaving 4 zero-replay 0%-chat STEM/Recall streams into .u16 shards")
        stage_out = work / "final_out"
        stage_out.mkdir()
        manifest: dict[str, Any] = {
            "version": 3,
            "milestone": "stem_recall_1p5b",
            "seed": seed,
            "dtype": "<u2",
            "seq_len": seq_len,
            "max_replay_factor": 1.0,
            "eval_13grams_filtered": len(ban),
            "decontaminated_drops": int(stats["decontam_dropped"]),
            "requested_tokens": {"train": target_train_tokens, "val": target_val_tokens},
            "requested_mix": STEM_1P5B_MIX,
            "splits": {},
            "files": [],
        }

        for split, tgt in (("train", target_train_tokens), ("val", target_val_tokens)):
            split_dir = stage_out / split
            split_dir.mkdir()
            iters = {s: iter(_iter_spool(spools[(split, s)].path)) for s in STEM_1P5B_MIX}
            counts: Counter = Counter()
            docs_written: Counter = Counter()
            shard_idx, shard_toks, handle, hasher = 0, 0, None, None

            def close_shard() -> None:
                nonlocal handle
                if handle is not None:
                    handle.close()
                    handle = None
                    manifest["files"].append({
                        "path": f"{split}/{split}_{shard_idx:05d}.u16",
                        "tokens": shard_toks,
                        "bytes": shard_toks * 2,
                        "sha256": hasher.hexdigest(),  # type: ignore[union-attr]
                    })

            try:
                while any(counts[s] < math.ceil(tgt * STEM_1P5B_MIX[s]) for s in STEM_1P5B_MIX):
                    s = min(
                        (k for k in STEM_1P5B_MIX if counts[k] < math.ceil(tgt * STEM_1P5B_MIX[k])),
                        key=lambda k: counts[k] / STEM_1P5B_MIX[k],
                    )
                    blob = next(iters[s])
                    n_t = len(blob) // 2
                    if handle is None or shard_toks + n_t > shard_tokens:
                        if handle is not None:
                            close_shard()
                            shard_idx += 1
                        shard_toks = 0
                        hasher = hashlib.sha256()
                        handle = (split_dir / f"{split}_{shard_idx:05d}.u16").open("wb")
                    disk_guard(work, len(blob) + 65536, min_free_gb)
                    handle.write(blob)
                    hasher.update(blob)  # type: ignore[union-attr]
                    shard_toks += n_t
                    counts[s] += n_t
                    docs_written[s] += 1
            finally:
                close_shard()

            for s in STEM_1P5B_MIX:
                spools[(split, s)].path.unlink(missing_ok=True)

            tot_split = sum(counts.values())
            manifest["splits"][split] = {
                "tokens": tot_split,
                "stream_tokens": dict(counts),
                "documents": dict(docs_written),
                "stream_percent": {s: round(100.0 * counts[s] / tot_split, 3) for s in STEM_1P5B_MIX},
                "unique": {
                    s: {
                        "documents": spools[(split, s)].docs,
                        "tokens": spools[(split, s)].tokens,
                        "replay_factor": round(counts[s] / spools[(split, s)].tokens, 4),
                    }
                    for s in STEM_1P5B_MIX
                },
            }
            for s, info in manifest["splits"][split]["unique"].items():
                assert info["replay_factor"] <= 1.0, f"Replay factor > 1.0 on {split}/{s}: {info}"

        (stage_out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        stage_out.rename(out)

    from ganesh_core.trainer import PretrainShardDataset

    tr_ds = PretrainShardDataset(out / "train", seq_len)
    va_ds = PretrainShardDataset(out / "val", seq_len)
    sample = tr_ds[0]
    assert "doc_ids" in sample and "pos_ids" in sample
    print(
        f"STEM_1P5B_SHARDS_READY in {(time.perf_counter()-t0)/60:.2f} min: "
        f"train_windows={len(tr_ds):,} val_windows={len(va_ds):,}",
        flush=True,
    )
    return manifest


def self_test() -> int:
    ban = build_eval_13gram_banlist()
    assert len(ban) > 500_000
    assert abs(sum(STEM_1P5B_MIX.values()) - 1.0) < 1e-9
    print("BUILD_STEM_1P5B_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-dir", type=Path, default=ROOT / "datasets/base_v3_stem_1p5b")
    ap.add_argument("--target-train-tokens", type=int, default=1_500_512_256)
    ap.add_argument("--target-val-tokens", type=int, default=16_777_216)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    m = build_stem_1p5b_shards(
        args.output_dir,
        target_train_tokens=args.target_train_tokens,
        target_val_tokens=args.target_val_tokens,
    )
    print(json.dumps(m["splits"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
