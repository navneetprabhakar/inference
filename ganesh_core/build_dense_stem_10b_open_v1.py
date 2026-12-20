"""10.00B-Token Zero-Replay Open-Source Internet STEM, NCERT, IIT-JEE & NEET Packer
for `ganesh-stem` (`497.1M`, `34` Layers) — `datasets/stem_497m_dense_10b_v1`.

Blueprint (`10.00B` Total Zero-Replay Tokens, Approved `$150` Cap Blueprint):
  1. Stage 1A (`warmup_pretrain`, `0.60B` tokens = `2,288` steps, `10` new blocks active, `24` trunk blocks frozen):
     - `50.0%` (`0.30B`) NCERT Class 6-12 + 15 OpenStax CNXML books + 117-ch textbook notes + Dolma-Chemistry
     - `50.0%` (`0.30B`) Clean `15.39B` trunk anchor (`base_v3_stem_1p5b/train` shards `0..5`)
  2. Stage 1B (`joint_pretrain`, `8.80B` tokens = `33,569` steps, all `34` blocks active, `lr=2.0e-5`, `wd=0.01`):
     - `70.0%` (`6.16B`) Pure Vetted Open-Source Internet STEM (4-Subject Balanced: Physics, Chemistry, Biology, Math):
       * Reuses `1.513B` already-decontaminated tokens from `stem_497m_dense_3p2b_v1/_tmp_reservoirs`
       * `BASF-AI/dolma-chemistry-only` (remaining shards 2..4)
       * `HuggingFaceTB/smollm-corpus` (`cosmopedia-v2` Physics/Chemistry/Biology/Calculus textbooks)
       * `HuggingFaceTB/smollm-corpus` (`fineweb-edu-dedup` Physics/Chemistry/Biology/Genetics/Physiology web tutorials)
       * `HuggingFaceTB/finemath` (`finemath-4plus`, score 4-5/5 derivations)
       * `open-web-math/open-web-math` (LaTeX mathematical physics, calculus, linear algebra)
       * `nvidia/OpenMathInstruct-2` (additional decontaminated math shards)
     - `30.0%` (`2.64B`) Zero-Replay Trunk Anchor (`1.21B` remaining `base_v3_stem_1p5b` shards `6..28` + `1.44B`
       freshly tokenized Simple English Wikipedia + ClimbMix + `python-edu` + general `fineweb-edu-dedup`).
  3. Stage 2 (`sft`, `~0.60B` positions = `~550k-600k` verified 6-pillar dialogues):
     - Primary open-source (`NuminaMath-1.5`, live AST-sandbox-verified `NuminaMath-TIR`, `OpenMathInstruct-2`,
       `OpenSciReasoning-60K`, `OpenScienceReasoning-2-50K`, NCERT-filtered `MedMCQA` [clinical MBBS surgery/radiology
       stripped!], `vibhuiitj` R1-verified NCERT, `JEE Main` banks, `NcertK12Math`, `KadamParth` NCERT 11-12 `"Explain..."`)
     - Plus verified `117`-chapter Codex `v1..v6` (automatically waiting for & ingesting `codex_jee_adv_neet_gap_v6`).
"""
from __future__ import annotations

import bz2
from collections import Counter
import csv
import hashlib
import html
import json
from pathlib import Path
import random
import re
import shutil
import sys
import time
from typing import Any
import xml.etree.ElementTree as ET

from huggingface_hub import HfApi, hf_hub_download
import numpy as np
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.build_dense_stem_3p2b_open_v1 import (
    _PY_TIR_RE,
    _TokenReservoir,
    _clean,
    _convert_numina_tir_rows,
    _sha256_file,
)
from ganesh_core.build_ganesh_stem_dual_sft import COT_SYS_PROMPT
from ganesh_core.build_stem_recall_local import is_decontaminated
from ganesh_core.build_unified_nonconflicting_v4 import (
    _assistant_tokens,
    _prompt_key,
    _split_grouped_zero_overlap,
    build_paired_stem_missing_vs_complete,
    build_two_turn_python_error_recovery,
)
from ganesh_core.codex_astra_stem_factory import CURRICULUM_SPECS, build_extended_exam_banlist
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.stem_verifier import extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer
from tpus.pack_sft import pack_sft_directory

csv.field_size_limit(sys.maxsize)

ROOT = Path(__file__).resolve().parents[1]
OUT_ROOT = ROOT / "datasets/stem_497m_dense_10b_v1"
PREV_TMP = ROOT / "datasets/stem_497m_dense_3p2b_v1/_tmp_reservoirs"
TIER1_MANIFEST = ROOT / "datasets/ganesh_training_vault/OPEN_SOURCE_STEM_TIER1_MANIFEST.json"
CODEX_V6_DIR = ROOT / "datasets/codex_jee_adv_neet_gap_v6"

# Strict STEM science/bio/chem/physics keyword filter for Cosmopedia-v2 & FineWeb-Edu
_SCIENCE_PRIORITY_RE = re.compile(
    r"\b(?:physics|mechanics|kinematics|thermodynamics|electromagnetism|electrostatics|magnetism|optics|"
    r"quantum|relativity|oscillation|wave|circuit|capacitor|inductor|chemistry|stoichiometry|molarity|"
    r"enthalpy|entropy|gibbs|equilibrium|electrochemistry|kinetics|organic|alkane|alkene|alkyne|benzene|"
    r"carbonyl|aldehyde|ketone|carboxylic|amine|isomer|stereochemistry|coordination|periodic|oxidation|"
    r"reduction|titration|biology|cell|mitosis|meiosis|genetics|chromosome|dna|rna|transcription|"
    r"translation|operon|enzyme|metabolism|photosynthesis|respiration|glycolysis|krebs|physiology|"
    r"neuron|hormone|immune|ecology|ecosystem|evolution|botany|zoology|calculus|derivative|integral|"
    r"differential equation|eigenvalue|matrix|determinant|vector|probability|combinatorics|polynomial)\b",
    re.I,
)

# Strict NEET/NCERT-aligned MedMCQA subjects ONLY (excludes surgery, radiology, forensics, dentistry, OBGYN, etc.)
_STRICT_NEET_MED_SUBJECTS = (
    "physiology", "biochemistry", "anatomy", "microbiology", "pharmacology", "biology", "genetics", "biophysics",
)
_CLINICAL_MBBS_EXCLUDE = (
    "surgery", "radiology", "forensic", "dental", "ophthalm", "orthopaed", "gynaec", "obstet",
    "anaesth", "psychiat", "pediatr", "skin", "dermat", "ent", "preventive", "community",
)


def _download_temp_shard(repo: str, filename: str, tmp_cache: Path) -> Path:
    tmp_cache.mkdir(parents=True, exist_ok=True)
    return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, cache_dir=str(tmp_cache)))


def _append_existing_u16(src: Path, dst_fh) -> int:
    if not src.is_file():
        return 0
    total_bytes = 0
    with src.open("rb") as sfh:
        while True:
            chunk = sfh.read(16 * 1024 * 1024)
            if not chunk:
                break
            dst_fh.write(chunk)
            total_bytes += len(chunk)
    return total_bytes // 2


class _AppendReservoir:
    def __init__(self, path: Path, bos_id: int, eos_id: int, seed_from: Path | None = None) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.bos_id = bos_id
        self.eos_id = eos_id
        self.tokens = 0
        self.docs = 0
        self._buf: list[np.ndarray] = []
        self._buf_toks = 0
        if seed_from is not None and seed_from.is_file() and not self.path.is_file():
            seed_from.replace(self.path)
        if self.path.is_file():
            self.tokens = self.path.stat().st_size // 2
            self._fh = self.path.open("ab")
        else:
            self._fh = self.path.open("wb")

    def add_ids(self, body_ids: list[int]) -> int:
        if len(body_ids) < 24:
            return 0
        arr = np.empty(len(body_ids) + 2, dtype="<u2")
        arr[0] = self.bos_id
        arr[1:-1] = body_ids
        arr[-1] = self.eos_id
        self._buf.append(arr)
        n = int(arr.size)
        self._buf_toks += n
        self.tokens += n
        self.docs += 1
        if self._buf_toks >= 6_000_000:
            self.flush()
        return n

    def flush(self) -> None:
        if self._buf:
            self._fh.write(np.concatenate(self._buf).tobytes())
            self._buf.clear()
            self._buf_toks = 0

    def close(self) -> None:
        self.flush()
        self._fh.close()


def _fast_write_shuffled_stage(
    stage_dir: Path,
    source_u16_slices: list[tuple[Path, int, int]],
    *,
    seq_len: int,
    n_val_blocks: int,
    target_train_windows: int,
    blocks_per_shard: int,
    seed: int,
    extra_meta: dict[str, Any],
) -> dict[str, Any]:
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    (stage_dir / "train").mkdir(parents=True, exist_ok=True)
    (stage_dir / "val").mkdir(parents=True, exist_ok=True)

    stride = seq_len + 1
    mmaps: list[np.ndarray] = []
    block_refs: list[np.ndarray] = []
    for idx_m, (fp, s_tok, e_tok) in enumerate(source_u16_slices):
        tot = fp.stat().st_size // 2
        et = min(tot, e_tok)
        n_blk = max(0, (et - s_tok) // stride)
        mm = np.memmap(fp, dtype="<u2", mode="r", shape=(tot,))[s_tok : s_tok + n_blk * stride].reshape(n_blk, stride)
        mmaps.append(mm)
        if n_blk > 0:
            pairs = np.empty((n_blk, 2), dtype=np.int32)
            pairs[:, 0] = idx_m
            pairs[:, 1] = np.arange(n_blk, dtype=np.int32)
            block_refs.append(pairs)

    all_refs = np.concatenate(block_refs, axis=0)
    assert int(all_refs.shape[0]) >= target_train_windows + n_val_blocks, (
        f"{stage_dir.name}: {all_refs.shape[0]} blocks < {target_train_windows + n_val_blocks}"
    )
    perm = np.random.default_rng(seed).permutation(int(all_refs.shape[0]))
    val_sel = all_refs[perm[:n_val_blocks]]
    train_sel = all_refs[perm[n_val_blocks : n_val_blocks + target_train_windows]]

    files_manifest: list[dict[str, Any]] = []

    def _emit(sel: np.ndarray, prefix: str, bps: int) -> tuple[int, int, int]:
        n_sh = 0
        t_tok = 0
        t_win = 0
        for s_idx, off in enumerate(range(0, int(sel.shape[0]), bps)):
            sub = sel[off : off + bps]
            out_arr = np.empty((int(sub.shape[0]), stride), dtype="<u2")
            src_ids = sub[:, 0]
            blk_ids = sub[:, 1]
            for m_i in np.unique(src_ids):
                mask = src_ids == m_i
                out_arr[mask] = mmaps[int(m_i)][blk_ids[mask]]
            flat = out_arr.reshape(-1)
            rel = f"{prefix}/shard_{s_idx:04d}.u16"
            out_p = stage_dir / rel
            out_p.write_bytes(flat.tobytes())
            files_manifest.append({"path": rel, "bytes": out_p.stat().st_size, "sha256": _sha256_file(out_p)})
            n_sh += 1
            t_tok += int(flat.size)
            t_win += (int(flat.size) - 1) // seq_len
        return n_sh, t_tok, t_win

    # 31,250 blocks * 4097 * 2B = ~256 MiB per shard (~69 shards for 8.80B)
    n_tr_sh, tr_tok, tr_win = _emit(train_sel, "train", bps=blocks_per_shard)
    _, va_tok, va_win = _emit(val_sel, "val", bps=max(1, n_val_blocks))
    del mmaps
    manifest = {
        "mode": "pretrain",
        "seq_len": seq_len,
        "train_tokens": tr_tok,
        "val_tokens": va_tok,
        "train_windows": tr_win,
        "val_windows": va_win,
        "train_shards": n_tr_sh,
        "replay_factor": 1.0,
        **extra_meta,
        "files": files_manifest,
    }
    (stage_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def stream_and_pack_9p4b_stage1(tok: GaneshTokenizer, banlist: set[int]) -> dict[str, Any]:
    warmup_m_path = OUT_ROOT / "warmup_pretrain/manifest.json"
    joint_m_path = OUT_ROOT / "joint_pretrain/manifest.json"
    if warmup_m_path.is_file() and joint_m_path.is_file():
        print("[Stage-1 10B] Reusing already-built Stage 1A warmup_pretrain and Stage 1B joint_pretrain...", flush=True)
        return {
            "warmup_pretrain": json.loads(warmup_m_path.read_text(encoding="utf-8")),
            "joint_pretrain": json.loads(joint_m_path.read_text(encoding="utf-8")),
            "internet_source_token_breakdown": {"reused_completed_stage1": True},
            "decontaminated_dropped_docs": 0,
        }
    tmp_dir = OUT_ROOT / "_tmp_reservoirs"
    tmp_hf = OUT_ROOT / "_tmp_hf_stream_cache"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Seed directly from the 1.513B already-decontaminated tokens built in task-7389!
    warmup_done = (OUT_ROOT / "warmup_pretrain/manifest.json").is_file()
    res_1a = _AppendReservoir(tmp_dir / "new_1a.u16", tok.bos_id, tok.eos_id, seed_from=None if warmup_done else (PREV_TMP / "new_1a.u16"))
    res_1b = _AppendReservoir(tmp_dir / "new_1b.u16", tok.bos_id, tok.eos_id, seed_from=PREV_TMP / "new_1b.u16")
    res_anc = _AppendReservoir(tmp_dir / "anc_extra.u16", tok.bos_id, tok.eos_id)

    target_1a = 0 if warmup_done else 302_000_000  # 0.30B new STEM (+ 0.30B anchor = 0.60B Stage 1A)
    target_1b = 6_175_000_000    # 6.175B new STEM (+ 2.65B anchor = 8.82B Stage 1B, 70.0% STEM / 30.0% anchor)
    target_anc_extra = 1_455_000_000  # + 1.51B existing base_v3_stem_1p5b = 2.965B total zero-replay anchor!

    print(f"[Stage-1 10B] Starting from seeded reservoirs: 1A={res_1a.tokens/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M, anc_extra={res_anc.tokens/1e6:.1f}M", flush=True)

    seen_docs: set[bytes] = set()
    added_by_src: Counter[str] = Counter({"seeded_tier1_ncert_openstax_exam_numina": res_1a.tokens + res_1b.tokens})
    decontam_drops = 0

    def _push_stem(txt: str, src: str, *, allow_1a: bool = False, cap_budget: int | None = None) -> int:
        nonlocal decontam_drops
        if cap_budget is not None and added_by_src[src] >= cap_budget:
            return 0
        if res_1a.tokens >= target_1a and res_1b.tokens >= target_1b:
            return 0
        s = txt.strip()
        if len(s) < 160 or len(s) > 32_000:
            return 0
        sig = hashlib.blake2b(" ".join(s[:1000].lower().split()).encode("utf-8"), digest_size=12).digest()
        if sig in seen_docs:
            return 0
        if not is_decontaminated(s[:1800], banlist):
            decontam_drops += 1
            return 0
        seen_docs.add(sig)
        ids = tok.encode_ordinary(s)
        dst = res_1a if (allow_1a and res_1a.tokens < target_1a) else res_1b
        if dst is res_1b and res_1b.tokens >= target_1b and res_1a.tokens < target_1a:
            dst = res_1a
        n = dst.add_ids(ids)
        added_by_src[src] += n
        return n

    def _stream_parquet_Then_unlink(repo: str, filename: str, col: str, handler) -> None:
        disk_guard(ROOT, min_free_gb=25.0)
        shutil.rmtree(tmp_hf, ignore_errors=True)
        fp = _download_temp_shard(repo, filename, tmp_hf)
        try:
            pf = pq.ParquetFile(fp)
            use_cols = [col] if col in pf.schema.names else [pf.schema.names[0]]
            if "prompt" in pf.schema.names and col == "text":
                use_cols.append("prompt")
            for batch in pf.iter_batches(batch_size=8192, columns=use_cols):
                d = batch.to_pydict()
                texts = d[use_cols[0]]
                prompts = d.get("prompt") or ([""] * len(texts))
                if not handler(texts, prompts):
                    break
        finally:
            shutil.rmtree(tmp_hf, ignore_errors=True)

    # 1. Remaining BASF-AI/dolma-chemistry-only shards 2..4 (~330M pure chemistry tokens; tops up 1A -> 302M too!)
    if res_1a.tokens < target_1a or res_1b.tokens < target_1b:
        for idx_c in (2, 3, 4):
            if res_1a.tokens >= target_1a and res_1b.tokens >= target_1b:
                break
            print(f"[Stage-1 10B] Streaming dolma-chemistry-only shard {idx_c} (1A={res_1a.tokens/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M)...", flush=True)
            _stream_parquet_Then_unlink(
                "BASF-AI/dolma-chemistry-only",
                f"data/train-0000{idx_c}-of-00005.parquet",
                "text",
                lambda texts, _p: [
                    _push_stem(str(t or ""), "dolma_chemistry_extra", allow_1a=True) for t in texts
                ] is not None and (res_1a.tokens < target_1a or res_1b.tokens < target_1b),
            )

    # 2. Cosmopedia-v2 Physics, Chemistry, Biology & Calculus Textbooks (cap ~1.60B pure textbook tokens)
    for idx_cos in range(28):
        if added_by_src["cosmopedia_v2_stem_textbooks"] >= 1_600_000_000 or (res_1a.tokens >= target_1a and res_1b.tokens >= target_1b):
            break
        fn = f"cosmopedia-v2/train-{idx_cos:05d}-of-00104.parquet"
        print(f"[Stage-1 10B] Streaming smollm-corpus/{fn} (cosmo={added_by_src['cosmopedia_v2_stem_textbooks']/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M)...", flush=True)

        def _handle_cosmo(texts, prompts):
            for t, pr in zip(texts, prompts):
                if added_by_src["cosmopedia_v2_stem_textbooks"] >= 1_600_000_000:
                    return False
                st = str(t or "")
                if len(st) >= 220 and _SCIENCE_PRIORITY_RE.search(str(pr or "") + " " + st[:600]):
                    _push_stem(st, "cosmopedia_v2_stem_textbooks", allow_1a=True, cap_budget=1_600_000_000)
            return added_by_src["cosmopedia_v2_stem_textbooks"] < 1_600_000_000

        _stream_parquet_Then_unlink("HuggingFaceTB/smollm-corpus", fn, "text", _handle_cosmo)

    # 3. FineWeb-Edu-Dedup Physics, Chemistry, Biology, Genetics & Physiology Tutorials (cap ~1.60B tokens; ALSO diverts non-STEM high-score educational prose to anc_extra up to 1.15B!)
    for idx_fw in range(26):
        need_fw_stem = added_by_src["fineweb_edu_science_bio_chem_phys"] < 1_600_000_000 and res_1b.tokens < target_1b
        need_anc = res_anc.tokens < 1_150_000_000
        if not need_fw_stem and not need_anc:
            break
        fn = f"fineweb-edu-dedup/train-{idx_fw:05d}-of-00234.parquet"
        print(f"[Stage-1 10B] Streaming smollm-corpus/{fn} (fw_stem={added_by_src['fineweb_edu_science_bio_chem_phys']/1e6:.1f}M, anc_extra={res_anc.tokens/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M)...", flush=True)

        def _handle_fw(texts, _prompts):
            for t in texts:
                st = str(t or "").strip()
                if len(st) < 200 or len(st) > 28_000:
                    continue
                if len(_SCIENCE_PRIORITY_RE.findall(st[:1200])) >= 2 and added_by_src["fineweb_edu_science_bio_chem_phys"] < 1_600_000_000:
                    _push_stem(st, "fineweb_edu_science_bio_chem_phys", allow_1a=False, cap_budget=1_600_000_000)
                elif res_anc.tokens < 1_150_000_000:
                    if is_decontaminated(st[:1500], banlist):
                        res_anc.add_ids(tok.encode_ordinary(st))
                if added_by_src["fineweb_edu_science_bio_chem_phys"] >= 1_600_000_000 and res_anc.tokens >= 1_150_000_000:
                    return False
            return True

        _stream_parquet_Then_unlink("HuggingFaceTB/smollm-corpus", fn, "text", _handle_fw)

    # 4. Top up `anc_extra` to 1.455B using `python-edu` (2 shards) + local `climbmix` + `simple.xml.bz2`
    for idx_py in (0, 1):
        if res_anc.tokens >= target_anc_extra:
            break
        fn = f"python-edu/train-{idx_py:05d}-of-00002.parquet"
        print(f"[Stage-1 10B] Streaming smollm-corpus/{fn} into trunk anchor (anc_extra={res_anc.tokens/1e6:.1f}M)...", flush=True)

        def _handle_py(texts, _p):
            for t in texts:
                if res_anc.tokens >= target_anc_extra:
                    return False
                st = str(t or "").strip()
                if 140 <= len(st) <= 24_000:
                    res_anc.add_ids(tok.encode_ordinary(st))
            return res_anc.tokens < target_anc_extra

        _stream_parquet_Then_unlink("HuggingFaceTB/smollm-corpus", fn, "text", _handle_py)

    for cm_p in sorted((ROOT / "datasets/ganesh_training_vault/base_raw_corpora/climbmix").glob("*.parquet")):
        if res_anc.tokens >= target_anc_extra:
            break
        t_cm = pq.read_table(cm_p)
        col_cm = "text" if "text" in t_cm.column_names else t_cm.column_names[0]
        for t in t_cm[col_cm].to_pylist():
            if res_anc.tokens >= target_anc_extra:
                break
            st = str(t or "").strip()
            if 140 <= len(st) <= 24_000 and is_decontaminated(st[:1500], banlist):
                res_anc.add_ids(tok.encode_ordinary(st))

    if res_anc.tokens < target_anc_extra:
        # One more general fineweb-edu shard if needed
        idx_fw_extra = 35
        while res_anc.tokens < target_anc_extra and idx_fw_extra < 45:
            fn = f"fineweb-edu-dedup/train-{idx_fw_extra:05d}-of-00234.parquet"
            print(f"[Stage-1 10B] Topping up anc_extra from {fn} ({res_anc.tokens/1e6:.1f}M)...", flush=True)
            _stream_parquet_Then_unlink(
                "HuggingFaceTB/smollm-corpus",
                fn,
                "text",
                lambda texts, _p: [
                    res_anc.add_ids(tok.encode_ordinary(str(t)))
                    for t in texts
                    if res_anc.tokens < target_anc_extra and 180 <= len(str(t or "")) <= 24_000
                ] is not None and res_anc.tokens < target_anc_extra,
            )
            idx_fw_extra += 1

    # 5. Open-Web-Math LaTeX Physics/Calculus/Linear Algebra (shards 0..7, cap ~650M tokens)
    if res_1a.tokens < target_1a or res_1b.tokens < target_1b:
        owm_info = HfApi().dataset_info("open-web-math/open-web-math")
        owm_files = sorted(s.rfilename for s in (owm_info.siblings or []) if s.rfilename.endswith(".parquet"))
    else:
        owm_files = []
    for fn in owm_files[:8]:
        if added_by_src["open_web_math_latex"] >= 650_000_000 or (res_1a.tokens >= target_1a and res_1b.tokens >= target_1b):
            break
        print(f"[Stage-1 10B] Streaming open-web-math/{fn} (owm={added_by_src['open_web_math_latex']/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M)...", flush=True)
        _stream_parquet_Then_unlink(
            "open-web-math/open-web-math",
            fn,
            "text",
            lambda texts, _p: [
                _push_stem(str(t or ""), "open_web_math_latex", cap_budget=650_000_000) for t in texts
            ] is not None and added_by_src["open_web_math_latex"] < 650_000_000 and res_1b.tokens < target_1b,
        )

    # 6. FineMath-4plus (score 4-5/5 derivations, shards 1..25 until target_1a & target_1b are 100% full!)
    fm_idx = 1
    while (res_1a.tokens < target_1a or res_1b.tokens < target_1b) and fm_idx < 40:
        fn = f"finemath-4plus/train-{fm_idx:05d}-of-00064.parquet"
        print(f"[Stage-1 10B] Streaming finemath/{fn} (1A={res_1a.tokens/1e6:.1f}M/{target_1a/1e6:.0f}M, 1B={res_1b.tokens/1e6:.1f}M/{target_1b/1e6:.0f}M)...", flush=True)
        _stream_parquet_Then_unlink(
            "HuggingFaceTB/finemath",
            fn,
            "text",
            lambda texts, _p: [
                _push_stem(str(t or ""), "finemath_4plus_extra", allow_1a=(res_1a.tokens < target_1a)) for t in texts
            ] is not None and (res_1a.tokens < target_1a or res_1b.tokens < target_1b),
        )
        fm_idx += 1

    res_1a.close()
    res_1b.close()
    res_anc.close()
    print(f"[Stage-1 10B] All reservoirs complete: 1A={res_1a.tokens:,}, 1B={res_1b.tokens:,}, anc_extra={res_anc.tokens:,}", flush=True)

    # --- Assemble Stage 1A (`0.60B` = 146,560 train windows = 2,290 steps capacity >= 2,288 steps, 50.0% anchor) ---
    anchor_base = sorted((ROOT / "datasets/base_v3_stem_1p5b/train").glob("*.u16"))
    assert len(anchor_base) >= 29
    anc_1a_shards = anchor_base[:6]   # 6 * 52.428M = 314.5M available
    anc_1b_shards = anchor_base[6:29] # 23 * 52.428M = 1,205.8M available (+ 1,455M anc_extra + unused tail of shard 5)

    warmup_manifest_path = OUT_ROOT / "warmup_pretrain/manifest.json"
    if warmup_manifest_path.is_file():
        print("[Stage-1 10B] Reusing already-built Stage 1A warmup_pretrain...", flush=True)
        m_warmup = json.loads(warmup_manifest_path.read_text(encoding="utf-8"))
    else:
        use_1a = 302_000_000
        slices_1a = [(res_1a.path, 0, use_1a)]
        rem_a1 = use_1a
        for sh in anc_1a_shards:
            take = min(sh.stat().st_size // 2, rem_a1)
            if take > 0:
                slices_1a.append((sh, 0, take))
                rem_a1 -= take
        assert rem_a1 == 0

        print("[Stage-1 10B] Block-shuffling & writing Stage 1A warmup_pretrain (0.60B tokens)...", flush=True)
        m_warmup = _fast_write_shuffled_stage(
            OUT_ROOT / "warmup_pretrain",
            slices_1a,
            seq_len=4096,
            n_val_blocks=512,
            target_train_windows=146_560,  # 2,290 steps capacity
            blocks_per_shard=31_250,
            seed=20261218,
            extra_meta={
                "stage": "1A_frozen_trunk_block_warmup_600m",
                "new_internet_stem_tokens": use_1a,
                "trunk_anchor_tokens": use_1a,
                "estimated_anchor_replay_pct": 50.0,
            },
        )
        # Free new_1a reservoir immediately
        res_1a.path.unlink(missing_ok=True)

    # --- Assemble Stage 1B (`8.80B` = 2,148,608 train windows = 33,572 steps capacity >= 33,569 steps, 70% STEM / 30% anchor) ---
    use_1b_stem = 6_166_000_000
    use_1b_anc = 2_644_000_000  # 2.644 / (6.166 + 2.644) = 30.01% trunk anchor!
    assert res_1b.tokens >= use_1b_stem, f"res_1b={res_1b.tokens} < {use_1b_stem}"
    slices_1b = [(res_1b.path, 0, use_1b_stem)]
    rem_a2 = use_1b_anc
    # Include unused zero-replay tail of anchor_base[5] (Stage 1A used [0:39.86M] of shard 5)
    sh5_len = anchor_base[5].stat().st_size // 2
    if sh5_len > 40_000_000:
        take5 = min(sh5_len - 40_000_000, rem_a2)
        slices_1b.append((anchor_base[5], 40_000_000, 40_000_000 + take5))
        rem_a2 -= take5
    for sh in [*anc_1b_shards, res_anc.path]:
        take = min(sh.stat().st_size // 2, rem_a2)
        if take > 0:
            slices_1b.append((sh, 0, take))
            rem_a2 -= take
    assert rem_a2 == 0, f"Anchor shortfall: {rem_a2}"

    print("[Stage-1 10B] Block-shuffling & writing Stage 1B joint_pretrain (8.80B tokens)...", flush=True)
    m_joint = _fast_write_shuffled_stage(
        OUT_ROOT / "joint_pretrain",
        slices_1b,
        seq_len=4096,
        n_val_blocks=1024,
        target_train_windows=2_148_608,  # 33,572 steps capacity
        blocks_per_shard=31_250,         # ~256 MiB per shard (~69 shards)
        seed=20261219,
        extra_meta={
            "stage": "1B_full_34l_joint_continual_pretrain_8p8b",
            "new_internet_stem_tokens": use_1b_stem,
            "trunk_anchor_tokens": use_1b_anc,
            "estimated_anchor_replay_pct": round(100.0 * use_1b_anc / (use_1b_stem + use_1b_anc), 2),
        },
    )
    shutil.rmtree(tmp_dir, ignore_errors=True)
    shutil.rmtree(ROOT / "datasets/stem_497m_dense_3p2b_v1", ignore_errors=True)
    return {
        "warmup_pretrain": m_warmup,
        "joint_pretrain": m_joint,
        "internet_source_token_breakdown": dict(added_by_src),
        "decontaminated_dropped_docs": decontam_drops,
    }


def build_stage2_0p6b_dense_sft(tok: GaneshTokenizer, banlist: set[int], by_repo: dict[str, list[Path]]) -> dict[str, Any]:
    """Pack ~560k-600k verified 6-pillar exam dialogues (~0.60B positions), stripping MBBS surgery/radiology from MedMCQA."""
    # Wait up to 25 minutes if parallel Codex CLI gap factory (`codex_jee_adv_neet_gap_v6`) is still running
    prog_v6 = CODEX_V6_DIR / "progress.json"
    wait_start = time.monotonic()
    while time.monotonic() - wait_start < 1500:
        if prog_v6.is_file():
            try:
                pr = json.loads(prog_v6.read_text(encoding="utf-8"))
                tot_v6 = int(pr.get("sft_tokens", 0)) + int(pr.get("pretrain_tokens", 0))
                if tot_v6 >= 20_000_000 or (time.time() - prog_v6.stat().st_mtime) > 120:
                    break
            except Exception:
                pass
        else:
            break
        time.sleep(15)

    rng = random.Random(20261218)
    raw_dir = OUT_ROOT / "sft_raw"
    packed_dir = OUT_ROOT / "sft"
    raw_dir.mkdir(parents=True, exist_ok=True)

    jee_neet_open: list[dict[str, Any]] = []
    jee_neet_codex: list[dict[str, Any]] = []
    gsm_math_pool: list[dict[str, Any]] = []
    mmlu_sci_pool: list[dict[str, Any]] = []
    explain_pool: list[dict[str, Any]] = []
    tir_source_for_err: list[dict[str, Any]] = []
    length_rejected = 0

    def _make_cot_row(cat: str, dom: str, subj: str, topic: str, uq: str, thought: str, ac: str, max_tok: int = 350) -> dict[str, Any] | None:
        nonlocal length_rejected
        if extract_last_boxed(ac) is None or not is_decontaminated(uq, banlist):
            return None
        row = {
            "category": cat,
            "domain": dom,
            "subject": subj,
            "topic": topic,
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": uq},
                {"role": "assistant", "thought": thought, "content": ac},
            ],
        }
        if _assistant_tokens(row, tok) > max_tok:
            length_rejected += 1
            return None
        return row if audit_sft_row(row, tok, max_seq_len=4096)[0] else None

    # 1. Vetted Open-Source JEE Main + NCERT K12 Math + Strict NCERT-Aligned MedMCQA + R1-Verified NCERT
    print("[Stage-2 0.6B] Packing open-source JEE Main, strict-NCERT MedMCQA, and R1-verified NCERT...", flush=True)
    for p in by_repo.get("ruh-ai/grafite-jee-mains-qna-no-img", []):
        for r in pq.read_table(p).to_pylist():
            q = _clean(r.get("question"))
            exp = _clean(r.get("explanation")) or _clean(r.get("solution"))
            subj = _clean(r.get("subject") or "Physics").title()
            chap = _clean(r.get("chapter") or r.get("topic") or subj)
            corr = str(r.get("correct_option") or "")
            ans = _clean(r.get("answer"))
            if len(q) < 20 or len(exp) < 25:
                continue
            opts_lines = []
            try:
                for o in (json.loads(r["options"]) if isinstance(r.get("options"), str) else []):
                    if isinstance(o, dict) and o.get("identifier") and o.get("content"):
                        opts_lines.append(f"({o['identifier']}) {_clean(o['content'])}")
            except Exception:
                pass
            m_l = re.search(r"([A-D])", corr)
            if opts_lines and m_l:
                ltr = m_l.group(1)
                uq = f"{q}\n" + "\n".join(opts_lines) + "\nExplain step by step, then put ONLY the final option letter inside \\boxed{}."
                ac = exp if "\\boxed{" in exp else f"{exp}\n\nTherefore, the correct option is \\boxed{{{ltr}}}."
            elif ans and ans.lower() != "none":
                uq = f"{q}\nSolve step by step and put the final value inside \\boxed{{}}."
                ac = exp if "\\boxed{" in exp else f"{exp}\n\nTherefore, the final answer is \\boxed{{{ans}}}."
            else:
                continue
            row = _make_cot_row("open_jee_mains_grafite", "jee_and_neet_117ch", subj, chap, uq, f"Apply {chap} principles step by step.", ac, max_tok=360)
            if row:
                jee_neet_open.append(row)

    for p in by_repo.get("soughed/jee-main-questions", []):
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                if str(r.get("has_image")).lower() == "true" or (r.get("question_images") and r.get("question_images") != []):
                    continue
                sol = _clean(r.get("solution"))
                if "[IMAGE]" in sol or len(sol) < 25:
                    continue
                q, subj, top = _clean(r.get("question")), _clean(r.get("subject") or "STEM").title(), _clean(r.get("topic") or "JEE")
                co = str(r.get("correct_option") or "").strip()
                num_a = _clean(r.get("numerical_answer"))
                opts = [_clean(r.get(f"option_{k}")) for k in (1, 2, 3, 4)]
                if co in ("1", "2", "3", "4") and all(opts):
                    ltr = "ABCD"[int(co) - 1]
                    uq = f"{q}\n(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\nExplain step by step, then put ONLY the final option letter inside \\boxed{{}}."
                    ac = f"{sol}\n\nTherefore, the correct option is \\boxed{{{ltr}}}."
                elif num_a and num_a.lower() != "none":
                    uq = f"{q}\nSolve step by step and put the final numerical value inside \\boxed{{}}."
                    ac = f"{sol}\n\nTherefore, \\boxed{{{num_a}}}."
                else:
                    continue
                row = _make_cot_row("open_jee_mains_soughed", "jee_and_neet_117ch", subj, top, uq, f"Solve this JEE Main {top} problem.", ac, max_tok=360)
                if row:
                    jee_neet_open.append(row)

    for p in by_repo.get("AshwinKM2005/NcertK12Math-LBT", []):
        for r in pq.read_table(p).to_pylist():
            q, rea, fa = _clean(r.get("question")), _clean(r.get("answer_reasoning")), _clean(r.get("final_answer"))
            top = _clean(r.get("topic") or p.parent.name)
            if len(q) >= 15 and len(rea) >= 25 and fa:
                ac = rea if "\\boxed{" in rea else f"{rea}\n\nTherefore, \\boxed{{{fa}}}."
                row = _make_cot_row("open_ncert_k12_math", "jee_and_neet_117ch", "Mathematics", top, f"{q}\nSolve step by step and put your final answer inside \\boxed{{}}.", f"Use NCERT {top} methods.", ac, max_tok=360)
                if row:
                    jee_neet_open.append(row)

    # STRICT NCERT-aligned MedMCQA ONLY (zero MBBS clinical surgery/radiology/forensics/OBGYN!)
    med_strict = []
    for p in by_repo.get("openlifescienceai/medmcqa", []):
        t = pq.read_table(p, columns=["question", "opa", "opb", "opc", "opd", "cop", "choice_type", "exp", "subject_name", "topic_name"])
        for r in t.to_pylist():
            cop = r.get("cop")
            exp = _clean(r.get("exp"))
            if r.get("choice_type") != "single" or cop not in (0, 1, 2, 3) or not (55 <= len(exp) <= 900):
                continue
            subj_raw = _clean(r.get("subject_name") or "").lower()
            if any(bad in subj_raw for bad in _CLINICAL_MBBS_EXCLUDE):
                continue
            if not any(ok in subj_raw for ok in _STRICT_NEET_MED_SUBJECTS):
                continue
            q = _clean(r.get("question"))
            opts = [_clean(r.get(k)) for k in ("opa", "opb", "opc", "opd")]
            if len(q) < 20 or any(not o for o in opts):
                continue
            ltr = "ABCD"[int(cop)]
            top = _clean(r.get("topic_name") or r.get("subject_name") or "Biology")
            uq = f"{q}\n(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\nExplain your reasoning step by step, then put ONLY the final option letter (A, B, C, or D) inside \\boxed{{}}."
            ac = f"{exp}\n\nTherefore, the correct option is ({ltr}) {opts[int(cop)]}: \\boxed{{{ltr}}}."
            med_strict.append((top, uq, ac))
    rng.shuffle(med_strict)
    for top, uq, ac in med_strict[:42_000]:
        row = _make_cot_row("open_medmcqa_neet_strict", "jee_and_neet_117ch", "Biology", top, uq, f"Evaluate the four options using {top} principles.", ac, max_tok=260)
        if row:
            jee_neet_open.append(row)

    # All 16 shards of R1-verified NCERT chapter-mapped exercises with \boxed{}
    vib_cands = []
    for p in by_repo.get("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", []):
        t = pq.read_table(p, columns=["question", "answer", "ncert_chapter_name", "DeepSeek-R1-Distill-Qwen-7B_verdict"])
        for r in t.to_pylist():
            if str(r.get("DeepSeek-R1-Distill-Qwen-7B_verdict")).lower() != "true":
                continue
            q, a, ch = _clean(r.get("question")), _clean(r.get("answer")), _clean(r.get("ncert_chapter_name") or "NCERT")
            if "\\boxed{" in a and len(q) >= 20 and len(a) <= 1500:
                vib_cands.append((ch, q, a))
    rng.shuffle(vib_cands)
    for ch, q, a in vib_cands[:65_000]:
        row = _make_cot_row("open_vibhuiitj_ncert", "jee_and_neet_117ch", "STEM", ch, q, f"Apply NCERT {ch} equations step by step.", a, max_tok=350)
        if row:
            jee_neet_open.append(row)

    # Open-source NCERT Class 11-12 open conceptual explanations (`0` \boxed{})
    ncert_expl = []
    for rname, subj in (
        ("KadamParth/NCERT_Physics_11th", "Physics"), ("KadamParth/NCERT_Physics_12th", "Physics"),
        ("KadamParth/NCERT_Chemistry_11th", "Chemistry"), ("KadamParth/NCERT_Chemistry_12th", "Chemistry"),
        ("KadamParth/NCERT_Biology_11th", "Biology"), ("KadamParth/NCERT_Biology_12th", "Biology"),
    ):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for r in csv.DictReader(fh):
                    q, exp, a, top = _clean(r.get("Question")), _clean(r.get("Explanation")), _clean(r.get("Answer")), _clean(r.get("Topic") or subj)
                    if len(q) < 20 or len(a) < 35 or "\\boxed{" in a or "\\boxed{" in exp or not is_decontaminated(q, banlist):
                        continue
                    body = f"{exp}\n\n{a}".strip() if (exp and exp not in a) else a
                    erow = {
                        "category": f"explain_open_ncert_{subj.lower()}",
                        "domain": "open_concept_explanation",
                        "subject": subj,
                        "topic": top,
                        "messages": [
                            {"role": "system", "content": COT_SYS_PROMPT},
                            {"role": "user", "content": q},
                            {"role": "assistant", "thought": f"Explain the NCERT {subj} concept ({top}) clearly.", "content": body},
                        ],
                    }
                    if _assistant_tokens(erow, tok) <= 255 and audit_sft_row(erow, tok, max_seq_len=4096)[0]:
                        ncert_expl.append(erow)
    rng.shuffle(ncert_expl)
    explain_pool.extend(ncert_expl[:22_000])

    # 2. OpenSciReasoning-60K + OpenScienceReasoning-2-50K (`mmlu_and_science`)
    print("[Stage-2 0.6B] Packing OpenSciReasoning-60K & OpenScienceReasoning-2-50K...", flush=True)
    sci_cands = []
    for rname, subj in (
        ("TerryJCZhang/OpenSciReasoning-Physics-20K", "Physics"),
        ("TerryJCZhang/OpenSciReasoning-Chemistry-20K", "Chemistry"),
        ("TerryJCZhang/OpenSciReasoning-Biology-20K", "Biology"),
    ):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        r = json.loads(ln)
                        inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
                        if len(inp) >= 25 and 50 <= len(out) <= 1500 and extract_last_boxed(out) is not None:
                            sci_cands.append((subj, inp, out))
    for p in by_repo.get("suayptalha/OpenScienceReasoning-2-50K", []):
        for r in pq.read_table(p, columns=["input", "output"]).to_pylist():
            inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
            if len(inp) >= 25 and 50 <= len(out) <= 1500 and extract_last_boxed(out) is not None:
                sci_cands.append(("STEM", inp, out))
    rng.shuffle(sci_cands)
    for subj, inp, out in sci_cands[:72_000]:
        row = _make_cot_row(f"open_scireasoning_{subj.lower()}", "mmlu_and_science", subj, subj, inp, f"Derive the {subj} solution step by step.", out, max_tok=355)
        if row:
            mmlu_sci_pool.append(row)

    # 3. Sandbox-Verified NuminaMath-TIR + NuminaMath-1.5 + OpenMathInstruct-2 (`gsm8k_and_math`)
    print("[Stage-2 0.6B] Live AST-sandbox-verifying NuminaMath-TIR & packing NuminaMath-1.5 / OpenMathInstruct-2...", flush=True)
    numina_tir_rows, numina_tir_stats = _convert_numina_tir_rows(
        by_repo["project-numina/NuminaMath-TIR"][0], tok, banlist, target_n=26_000
    )
    gsm_math_pool.extend(numina_tir_rows)
    tir_source_for_err.extend(numina_tir_rows)

    math_cot_cands = []
    for p in by_repo.get("project-numina/NuminaMath-1.5", []):
        t = pq.read_table(p, columns=["problem", "solution", "problem_type", "problem_is_valid", "solution_is_valid"])
        for r in t.to_pylist():
            if str(r.get("problem_is_valid")).lower() == "no" or str(r.get("solution_is_valid")).lower() == "no":
                continue
            pr, sl = str(r.get("problem") or "").strip(), str(r.get("solution") or "").strip()
            if len(pr) >= 20 and 45 <= len(sl) <= 1450 and extract_last_boxed(sl) is not None:
                math_cot_cands.append((str(r.get("problem_type") or "Mathematics"), pr, sl))
    for p in by_repo.get("nvidia/OpenMathInstruct-2", [])[:2]:
        t = pq.read_table(p, columns=["problem", "generated_solution"])
        for pr, sl in zip(t["problem"].to_pylist()[:180_000], t["generated_solution"].to_pylist()[:180_000]):
            prs, sls = str(pr or "").strip(), str(sl or "").strip()
            if len(prs) >= 20 and 45 <= len(sls) <= 1350 and extract_last_boxed(sls) is not None:
                math_cot_cands.append(("Mathematics", prs, sls))
    rng.shuffle(math_cot_cands)
    for ptype, pr, sl in math_cot_cands[:95_000]:
        row = _make_cot_row("open_math_verified_cot", "gsm8k_and_math", "Mathematics", ptype, f"{pr}\nPut your final answer inside \\boxed{{}}.", f"Solve this {ptype} problem step by step.", sl, max_tok=350)
        if row:
            gsm_math_pool.append(row)

    # 4. Existing GSM8K + MMLU `notool` qualitative abstention + ALL Codex `v1..v6` (incl. new JEE-Adv/NEET gap v6!)
    with (ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl").open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            r = json.loads(ln)
            cat = str(r.get("category") or "")
            if "missing_var" in cat or "identity" in cat:
                continue
            msgs = r.get("messages") or []
            if not msgs or extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
                continue
            is_gsm = "gsm" in cat
            is_math = any(k in cat for k in ("numina", "math_metamath", "calculus", "linalg", "number_theory", "prob"))
            cap = 480 if r.get("tools") else (340 if (is_math and not is_gsm) else 230)
            if _assistant_tokens(r, tok) > cap or not audit_sft_row(r, tok, max_seq_len=4096)[0]:
                continue
            if is_gsm or is_math:
                r["domain"] = "gsm8k_and_math"
                gsm_math_pool.append(r)
                if r.get("tools"):
                    tir_source_for_err.append(r)
            else:
                r["domain"] = "mmlu_and_science"
                mmlu_sci_pool.append(r)
                if r.get("tools") and "notool" not in cat:
                    tir_source_for_err.append(r)

    codex_v6_ingested = 0
    for dname in (
        "codex_jee_adv_neet_gap_v6",
        "codex_full_syllabus_explain_v5",
        "codex_astra_stem_bulk_v1",
        "codex_sol_stem_bulk_v2",
        "codex_sol_stem_bulk_v3",
        "codex_sol_stem_bulk_v4",
    ):
        p = ROOT / "datasets" / dname / "sft_dual_verified.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                cat = str(r.get("category") or "")
                msgs = r.get("messages") or []
                if cat.startswith("explain_"):
                    ans_txt = str(msgs[-1].get("content") or "") if msgs else ""
                    if "\\boxed{" not in ans_txt and _assistant_tokens(r, tok) <= 260 and not any(m.get("tool_call") for m in msgs if m.get("role") == "assistant"):
                        if audit_sft_row(r, tok, max_seq_len=4096)[0]:
                            r["domain"] = "open_concept_explanation"
                            explain_pool.append(r)
                            if dname == "codex_jee_adv_neet_gap_v6":
                                codex_v6_ingested += 1
                else:
                    if not msgs or extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
                        continue
                    cap = 500 if r.get("tools") else 355
                    if _assistant_tokens(r, tok) <= cap and audit_sft_row(r, tok, max_seq_len=4096)[0]:
                        r["domain"] = "jee_and_neet_117ch"
                        jee_neet_codex.append(r)
                        if dname == "codex_jee_adv_neet_gap_v6":
                            codex_v6_ingested += 1
                        if r.get("tools"):
                            tir_source_for_err.append(r)

    rng.shuffle(jee_neet_open)
    rng.shuffle(gmail_safe := jee_neet_codex)
    rng.shuffle(gsm_math_pool)
    rng.shuffle(mmlu_sci_pool)
    rng.shuffle(explain_pool)

    # Assemble ~560k-590k Quota-Balanced 6-Pillar SFT (~0.60B supervised window positions!)
    # Prioritize ALL codex_jee_adv_neet_gap_v6 + v1..v5 verified Indian exam rows + ALL vetted open-source JEE/NEET/NCERT!
    sel_jee_neet = (jee_neet_open + jee_neet_codex)[:215_000]
    sel_gsm_math = gsm_math_pool[:138_000]
    sel_mmlu_sci = mmlu_sci_pool[:98_000]
    sel_explain = explain_pool[:34_000]

    paired_stem, pair_stats = build_paired_stem_missing_vs_complete(n_pairs=16_500, seed=20261218)
    paired_stem = [r for r in paired_stem if audit_sft_row(r, tok, max_seq_len=4096)[0]]
    err_fix_rows = build_two_turn_python_error_recovery(tir_source_for_err, target_n=33_000, seed=20261218)
    err_fix_rows = [r for r in err_fix_rows if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    combined = sel_jee_neet + sel_gsm_math + sel_mmlu_sci + sel_explain + paired_stem + err_fix_rows
    deduped: list[dict[str, Any]] = []
    seen_sft: set[bytes] = set()
    for r in combined:
        dom = r.get("domain", "")
        mode_t = "EXPL" if dom == "open_concept_explanation" else ("ERR2" if dom == "python_error_recovery" else ("TIR" if r.get("tools") else "COT"))
        sig = hashlib.blake2b((mode_t + "::" + _prompt_key(r)).encode("utf-8"), digest_size=12).digest()
        if sig in seen_sft:
            continue
        seen_sft.add(sig)
        deduped.append(r)

    total_n = len(deduped)
    dom_counts = Counter(r["domain"] for r in deduped)
    quotas_pct = {k: round(100.0 * v / max(1, total_n), 2) for k, v in sorted(dom_counts.items())}
    print("[Stage-2 0.6B] Deduped 6-Pillar SFT:", total_n, quotas_pct, f"(codex_v6_ingested={codex_v6_ingested})", flush=True)

    assert quotas_pct.get("jee_and_neet_117ch", 0.0) >= 30.0, f"JEE/NEET quota < 30%: {quotas_pct}"
    assert quotas_pct.get("gsm8k_and_math", 0.0) >= 24.0, f"GSM/Math quota < 24%: {quotas_pct}"
    assert quotas_pct.get("mmlu_and_science", 0.0) >= 15.0, f"Science quota < 15%: {quotas_pct}"
    assert quotas_pct.get("open_concept_explanation", 0.0) >= 5.0, f"Explanation quota < 5%: {quotas_pct}"
    assert quotas_pct.get("missing_var_and_short_eos", 0.0) >= 5.0, f"Missing-var quota < 5%: {quotas_pct}"
    assert quotas_pct.get("python_error_recovery", 0.0) >= 5.0, f"Error-fix quota < 5%: {quotas_pct}"

    tr_rows, va_rows = _split_grouped_zero_overlap(deduped, val_frac=0.015, seed=20261218)
    for sp_name, rows in (("train", tr_rows), ("val", va_rows)):
        with (raw_dir / f"{sp_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                out_r = {"messages": r["messages"]}
                if r.get("tools"):
                    out_r["tools"] = r["tools"]
                fh.write(json.dumps(out_r, ensure_ascii=False) + "\n")

    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    sft_manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=42)
    # Remove raw_dir jsonls after packing `.sft` to save ~1.4 GiB local SSD
    shutil.rmtree(raw_dir, ignore_errors=True)

    return {
        "total_verified_sft_rows": total_n,
        "train_rows": len(tr_rows),
        "val_rows": len(va_rows),
        "codex_v6_gap_rows_ingested": codex_v6_ingested,
        "open_source_jee_neet_rows": len(jee_neet_open),
        "open_source_numina_tir_verified_rows": len(numina_tir_rows),
        "numina_tir_sandbox_stats": numina_tir_stats,
        "domain_quotas_pct": quotas_pct,
        "length_gate_rejected": length_rejected,
        "packed_sft_manifest": sft_manifest,
    }


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=35.0)
    man = json.loads(TIER1_MANIFEST.read_text(encoding="utf-8"))
    by_repo: dict[str, list[Path]] = {}
    for it in man["items"]:
        by_repo.setdefault(it["repo"], []).append(Path(it["local_path"]))

    tok = GaneshTokenizer()
    print("[0/2] Building 1.21M-entry 13-gram exam & benchmark decontamination banlist...", flush=True)
    banlist = build_extended_exam_banlist()

    pt_rep = stream_and_pack_9p4b_stage1(tok, banlist)
    disk_guard(ROOT, min_free_gb=25.0)
    sft_rep = build_stage2_0p6b_dense_sft(tok, banlist, by_repo)
    disk_guard(ROOT, min_free_gb=20.0)

    w_toks = int(pt_rep["warmup_pretrain"]["train_tokens"])
    j_toks = int(pt_rep["joint_pretrain"]["train_tokens"])
    sft_wins = int(sft_rep["packed_sft_manifest"]["splits"]["train"]["windows"])
    sft_pos = sft_wins * 4096
    audit = {
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "upcycled_497m_trunk": str(ROOT / "runs/upcycled_base_34l_497m_bf16"),
        "parameters": 497_100_032,
        "total_campaign_positions": w_toks + j_toks + sft_pos,
        "stage1a_warmup_tokens": w_toks,
        "stage1b_joint_pretrain_tokens": j_toks,
        "stage2_sft_positions": sft_pos,
        "stage1_summary": {
            "warmup_windows": pt_rep["warmup_pretrain"]["train_windows"],
            "joint_windows": pt_rep["joint_pretrain"]["train_windows"],
            "warmup_anchor_pct": pt_rep["warmup_pretrain"]["estimated_anchor_replay_pct"],
            "joint_anchor_pct": pt_rep["joint_pretrain"]["estimated_anchor_replay_pct"],
            "internet_source_token_breakdown": pt_rep["internet_source_token_breakdown"],
            "decontaminated_dropped_docs": pt_rep["decontaminated_dropped_docs"],
        },
        "stage2_summary": {k: v for k, v in sft_rep.items() if k != "packed_sft_manifest"},
        "stage2_train_windows": sft_wins,
    }
    (OUT_ROOT / "PREFLIGHT_DENSE_10B_AUDIT.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    print("DENSE_10B_OPEN_PACK_READY:", json.dumps(audit, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
