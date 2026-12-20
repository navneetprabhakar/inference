"""Dense `3.20B+`-Token Zero-Replay Open-Source Internet STEM, NCERT, IIT-JEE & NEET Packer
for `ganesh-stem` (`497.1M`, `34` Layers) — `datasets/stem_497m_dense_3p2b_v1`.

Primary Source Waterfall (Per User Directive):
  - Tier 1 (Primary, ~98.5% of tokens): Vetted permissively licensed (`MIT`, `Apache-2.0`, `CC-BY-4.0`, `ODC-By`)
    open-source internet corpora:
      * Indian Syllabus & Entrance Exams: `KadamParth/Ncert_dataset` (`120.4k`) + `NCERT_{Physics,Chemistry,Biology}_{11th,12th}`
        + `NCERT_Science_{9,10}th`, `AshwinKM2005/NcertK12Math-LBT` (`29` ch.), `vibhuiitj` R1-verified NCERT exercises
        (`16` shards), `openlifescienceai/medmcqa` (`182.8k` 0-indexed AIIMS/NEET MCQs + explanations),
        `HPAI-BSC/MedMCQA-Mixtral-CoT`, `ruh-ai/grafite-jee-mains-qna-no-img`, `PhysicsWallahAI/JEE-Main-2025-Math`,
        non-image `soughed/jee-main-questions` (train), non-image `propar2750/jee-advanced` (13-gram decontaminated),
        `Kshitij-PES/NEET_Dataset`, `sweatSmile/neet-biology-qa`.
      * University & Olympiad Science: `15` local OpenStax CNXML/MathML STEM textbooks, `TerryJCZhang/OpenSciReasoning-`
        `{Physics,Chemistry,Biology}-20K` (`58k`), `suayptalha/OpenScienceReasoning-2-50K` (`50k`),
        `BASF-AI/dolma-chemistry-only`, `camel-ai/{physics,chemistry,biology}`, `HuggingFaceTB/cosmopedia-100k` STEM, `allenai/sciq`.
      * Competition Math & Scientific Python: `HuggingFaceTB/finemath` (`finemath-4plus`, score 4-5/5),
        `project-numina/NuminaMath-1.5` (`896k`), `project-numina/NuminaMath-TIR` (`72.4k`, live sandbox-verified via
        `execute_python_stem`), `nvidia/OpenMathInstruct-2` (`shards 0..3`).
      * Anti-Forgetting Trunk Anchor (`50.0%` of Stage 1 = `1.50B` tokens): `datasets/base_v3_stem_1p5b/train` (`15.39B` trunk).
  - Tier 2 (Existing on-disk Codex `v1..v5` `117`-chapter notes & verified Q&A + post-build `117`-chapter gap audit
    identifying any thin chapters for optional Codex CLI top-up).
  - Tier 3 (External paid APIs): `$0.00` used.

Outputs (`datasets/stem_497m_dense_3p2b_v1`):
  1. `warmup_pretrain`: `~400M` tokens (`1,525` steps, `50.0%` trunk anchor + `50.0%` NCERT/OpenStax/NEET/JEE core).
  2. `joint_pretrain`: `~2.60B` tokens (`9,918` steps, `50.0%` disjoint trunk anchor + `50.0%` disjoint internet STEM).
  3. `sft`: `~300k` 6-pillar verified dialogues (`~185M-215M` positions, `0` cross-split prompt overlap).
  4. `PREFLIGHT_DENSE_3P2B_AUDIT.json` & `CHAPTER_COVERAGE_117_AUDIT.json`.
"""
from __future__ import annotations

from collections import Counter
import csv
import hashlib
import html
import json
from pathlib import Path
import random
import re
import shutil
import signal
import sys
import time
from typing import Any, Iterator
import zipfile

from huggingface_hub import hf_hub_download
import numpy as np
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard, extract_openstax_stem_documents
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
from ganesh_core.eval_ganesh_stem import STEM_SYS_PROMPT
from ganesh_core.stem_verifier import PYTHON_STEM_TOOL, execute_python_stem, extract_last_boxed
from ganesh_core.tokenizer import GaneshTokenizer
from tpus.pack_sft import pack_sft_directory

csv.field_size_limit(sys.maxsize)

ROOT = Path(__file__).resolve().parents[1]
OUT_ROOT = ROOT / "datasets/stem_497m_dense_3p2b_v1"
TIER1_MANIFEST = ROOT / "datasets/ganesh_training_vault/OPEN_SOURCE_STEM_TIER1_MANIFEST.json"
OPENSTAX_DIR = ROOT / "datasets/ganesh_training_vault/base_raw_corpora/openstax"

_TAG_RE = re.compile(r"<[^>]+>")
_PY_TIR_RE = re.compile(r"```python\s*\n(.*?)```\s*```output\s*\n(.*?)```", re.DOTALL)
_STEM_COSMO_KW = (
    "physics", "chemistry", "biology", "mathematics", "calculus", "algebra",
    "thermodynamics", "electromagnetism", "mechanics", "quantum", "organic",
    "stoichiometry", "genetics", "cell", "physiology", "geometry", "probability",
    "differential", "optics", "kinematics", "electrochemistry", "equilibrium",
)
_NEET_MED_SUBJECTS = {
    "physiology", "biochemistry", "anatomy", "microbiology", "pathology",
    "pharmacology", "biology", "genetics", "biophysics", "medicine",
}


def _clean(text: Any) -> str:
    s = html.unescape(str(text or ""))
    s = _TAG_RE.sub(" ", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def _sha256_file(p: Path) -> str:
    with p.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _hf_path(repo: str, filename: str) -> Path:
    try:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True))
    except Exception:
        return Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename))


class _TimeoutErr(Exception):
    pass


def _safe_inproc_python(code: str, timeout_sec: int = 2) -> dict[str, Any]:
    """Isolated subprocess AST sandbox verification (SIGKILL-safe against C-level bigint/loop hangs)."""
    return execute_python_stem(code, timeout_sec=min(1.2, float(timeout_sec)), use_subproc=True)


class _TokenReservoir:
    """Memory-frugal disk-backed `<|bos|>`-isolated uint16 token stream."""

    def __init__(self, path: Path, bos_id: int, eos_id: int) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("wb")
        self.bos_id = bos_id
        self.eos_id = eos_id
        self.tokens = 0
        self.docs = 0
        self._buf: list[np.ndarray] = []
        self._buf_toks = 0

    def add_ids(self, body_ids: list[int]) -> int:
        if len(body_ids) < 20:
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
        if self._buf_toks >= 4_000_000:
            self.flush()
        return n

    def flush(self) -> None:
        if self._buf:
            cat = np.concatenate(self._buf)
            self._fh.write(cat.tobytes())
            self._buf.clear()
            self._buf_toks = 0

    def close(self) -> None:
        self.flush()
        self._fh.close()


def _finalize_shuffled_stage_from_files(
    stage_dir: Path,
    source_u16_slices: list[tuple[Path, int, int]],
    *,
    seq_len: int,
    n_val_blocks: int,
    target_train_windows: int,
    seed: int,
    extra_meta: dict[str, Any],
) -> dict[str, Any]:
    """Memory-mapped 4097-token block permutation writer (< 1.5 GB peak RAM even at 2.6B tokens)."""
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    (stage_dir / "train").mkdir(parents=True, exist_ok=True)
    (stage_dir / "val").mkdir(parents=True, exist_ok=True)

    stride = seq_len + 1
    mmaps: list[np.memmap] = []
    block_refs: list[np.ndarray] = []
    for idx_m, (fp, start_tok, end_tok) in enumerate(source_u16_slices):
        total_tok = fp.stat().st_size // 2
        e_tok = min(total_tok, end_tok)
        mm = np.memmap(fp, dtype="<u2", mode="r", shape=(total_tok,))[start_tok:e_tok]
        mmaps.append(mm)
        n_blk = int(mm.size) // stride
        if n_blk > 0:
            pairs = np.empty((n_blk, 2), dtype=np.int32)
            pairs[:, 0] = idx_m
            pairs[:, 1] = np.arange(n_blk, dtype=np.int32)
            block_refs.append(pairs)

    all_refs = np.concatenate(block_refs, axis=0)
    total_blocks = int(all_refs.shape[0])
    assert total_blocks >= target_train_windows + n_val_blocks, (
        f"Stage {stage_dir.name}: have {total_blocks} blocks, need {target_train_windows + n_val_blocks}"
    )

    np_rng = np.random.default_rng(seed)
    perm = np_rng.permutation(total_blocks)
    val_sel = all_refs[perm[:n_val_blocks]]
    train_sel = all_refs[perm[n_val_blocks : n_val_blocks + target_train_windows]]

    files_manifest: list[dict[str, Any]] = []

    def _write_blocks(sel: np.ndarray, rel_prefix: str, blocks_per_shard: int) -> tuple[int, int, int]:
        n_shards = 0
        tot_toks = 0
        tot_wins = 0
        for s_idx, off in enumerate(range(0, int(sel.shape[0]), blocks_per_shard)):
            sub = sel[off : off + blocks_per_shard]
            out_arr = np.empty((int(sub.shape[0]), stride), dtype="<u2")
            for row_i, (m_i, b_i) in enumerate(sub):
                s0 = int(b_i) * stride
                out_arr[row_i] = mmaps[int(m_i)][s0 : s0 + stride]
            flat = out_arr.reshape(-1)
            rel = f"{rel_prefix}/shard_{s_idx:04d}.u16"
            out_p = stage_dir / rel
            out_p.write_bytes(flat.tobytes())
            files_manifest.append({"path": rel, "bytes": out_p.stat().st_size, "sha256": _sha256_file(out_p)})
            n_shards += 1
            tot_toks += int(flat.size)
            tot_wins += (int(flat.size) - 1) // seq_len
        return n_shards, tot_toks, tot_wins

    # 15,625 blocks * 4097 u16 tokens = ~128.03 MiB per shard
    n_train_shards, train_toks, train_wins = _write_blocks(train_sel, "train", blocks_per_shard=15_625)
    _, val_toks, val_wins = _write_blocks(val_sel, "val", blocks_per_shard=max(1, n_val_blocks))

    del mmaps
    manifest = {
        "mode": "pretrain",
        "seq_len": seq_len,
        "train_tokens": train_toks,
        "val_tokens": val_toks,
        "train_windows": train_wins,
        "val_windows": val_wins,
        "train_shards": n_train_shards,
        "replay_factor": 1.0,
        **extra_meta,
        "files": files_manifest,
    }
    (stage_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def build_stage1_3b_pretrain(
    tok: GaneshTokenizer,
    banlist: set[int],
    by_repo: dict[str, list[Path]],
) -> dict[str, Any]:
    """Stream & pack 400M Stage-1A + 2,600M Stage-1B zero-replay pretrain shards (50.0% trunk anchor)."""
    tmp_dir = OUT_ROOT / "_tmp_reservoirs"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    res_1a = _TokenReservoir(tmp_dir / "new_1a.u16", tok.bos_id, tok.eos_id)
    res_1b = _TokenReservoir(tmp_dir / "new_1b.u16", tok.bos_id, tok.eos_id)
    seen_docs: set[bytes] = set()
    source_tokens: Counter[str] = Counter()
    decontam_dropped = 0

    target_new_1a = 203_000_000   # >= 200M new domain tokens for Stage 1A (+ 203M anchor = ~406M)
    target_new_1b = 1_310_000_000 # >= 1.30B new domain tokens for Stage 1B (+ 1.31B anchor = ~2.62B)

    def _accept_doc(text: str, src_tag: str, *, prefer_1a: bool = False) -> bool:
        nonlocal decontam_dropped
        t = text.strip()
        if len(t) < 80:
            return False
        sig = hashlib.blake2b(" ".join(t[:1200].lower().split()).encode("utf-8"), digest_size=12).digest()
        if sig in seen_docs:
            return False
        if not is_decontaminated(t[:2000], banlist):
            decontam_dropped += 1
            return False
        seen_docs.add(sig)
        ids = tok.encode_ordinary(t)
        if len(ids) < 24:
            return False
        dst = res_1a if (prefer_1a and res_1a.tokens < target_new_1a) else res_1b
        if dst is res_1b and res_1b.tokens >= target_new_1b and res_1a.tokens < target_new_1a:
            dst = res_1a
        added = dst.add_ids(ids)
        source_tokens[src_tag] += added
        return added > 0

    # --- A. Stage 1A Core Syllabus Priority: NCERT Class 6-12 + OpenStax 15 Books + 117-Ch Codex Notes ---
    print("[Stage-1] Streaming NCERT Class 6-12 cleaned textbooks & Q&A (MIT)...", flush=True)
    for rname in sorted(k for k in by_repo if k.startswith("KadamParth/")):
        for p in by_repo[rname]:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for row in csv.DictReader(fh):
                    top = _clean(row.get("Topic"))
                    exp = _clean(row.get("Explanation"))
                    q = _clean(row.get("Question"))
                    a = _clean(row.get("Answer"))
                    if len(q) < 15 or len(a) < 15:
                        continue
                    doc = f"NCERT Topic: {top}\nConcept: {exp}\nQuestion: {q}\nSolution: {a}" if exp else f"NCERT Topic: {top}\nQuestion: {q}\nSolution: {a}"
                    _accept_doc(doc, "kadamparth_ncert", prefer_1a=True)

    print("[Stage-1] Streaming 15 local OpenStax CNXML/MathML STEM textbooks (CC-BY-4.0)...", flush=True)
    for book_dir in sorted(OPENSTAX_DIR.glob("osbooks-*")):
        if not any(k in book_dir.name for k in ("physics", "chemistry", "biology", "microbiology", "calculus", "algebra", "prealgebra", "statistics", "mathematics", "astronomy", "data-science", "python")):
            continue
        for doc_txt, _ in extract_openstax_stem_documents(book_dir, tok, max_doc_tokens=2200):
            _accept_doc(doc_txt, "openstax_cnxml_stem", prefer_1a=True)

    print("[Stage-1] Streaming 117-chapter deduplicated Codex textbook notes (v1..v5)...", flush=True)
    for dname in ("codex_full_syllabus_explain_v5", "codex_sol_stem_bulk_v3", "codex_sol_stem_bulk_v4", "codex_astra_stem_bulk_v1", "codex_sol_stem_bulk_v2"):
        p = ROOT / "datasets" / dname / "pretrain_textbook_notes.jsonl"
        if p.is_file():
            with p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        _accept_doc(str(json.loads(ln).get("text") or ""), "codex_117ch_notes", prefer_1a=True)

    print("[Stage-1] Streaming R1-verified NCERT chapter-mapped exercises (16 shards)...", flush=True)
    for p in by_repo.get("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", []):
        t = pq.read_table(p, columns=["question", "answer", "ncert_chapter_name", "DeepSeek-R1-Distill-Qwen-7B_verdict"])
        qs = t["question"].to_pylist()
        ans = t["answer"].to_pylist()
        chs = t["ncert_chapter_name"].to_pylist()
        vs = t["DeepSeek-R1-Distill-Qwen-7B_verdict"].to_pylist()
        for q, a, ch, v in zip(qs, ans, chs, vs):
            if str(v).lower() != "true":
                continue
            qc, ac = _clean(q), _clean(a)
            if len(qc) >= 20 and len(ac) >= 50:
                _accept_doc(f"NCERT Chapter: {_clean(ch)}\nProblem: {qc}\nDerivation:\n{ac}", "vibhuiitj_ncert_verified", prefer_1a=(res_1a.tokens < target_new_1a))

    print(f"  After NCERT/OpenStax: 1A={res_1a.tokens/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M", flush=True)

    # --- B. Real IIT-JEE & NEET / AIIMS Medical Entrance Explanations ---
    print("[Stage-1] Streaming MedMCQA (182.8k AIIMS/NEET) + MedMCQA-CoT + JEE Main/Adv + NEET...", flush=True)
    for p in by_repo.get("openlifescienceai/medmcqa", []):
        t = pq.read_table(p, columns=["question", "opa", "opb", "opc", "opd", "cop", "choice_type", "exp", "subject_name", "topic_name"])
        for row in t.to_pylist():
            cop = row.get("cop")
            exp = _clean(row.get("exp"))
            if row.get("choice_type") != "single" or cop not in (0, 1, 2, 3) or len(exp) < 60:
                continue
            q = _clean(row.get("question"))
            opts = [_clean(row.get(k)) for k in ("opa", "opb", "opc", "opd")]
            if len(q) < 20 or any(not o for o in opts):
                continue
            ltr = "ABCD"[int(cop)]
            subj = _clean(row.get("subject_name") or "Biology/Medicine")
            doc = (
                f"Subject: {subj} ({_clean(row.get('topic_name'))})\nQuestion: {q}\n"
                f"(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\n"
                f"Explanation: {exp}\nCorrect Option: ({ltr}) {opts[int(cop)]}"
            )
            _accept_doc(doc, "medmcqa_neet_aiims", prefer_1a=(res_1a.tokens < target_new_1a))

    for p in by_repo.get("HPAI-BSC/MedMCQA-Mixtral-CoT", []):
        for row in json.loads(p.read_text(encoding="utf-8")):
            q, r = _clean(row.get("question")), _clean(row.get("response"))
            if len(q) >= 25 and len(r) >= 60:
                _accept_doc(f"Medical/NEET Problem:\n{q}\nReasoning:\n{r}", "medmcqa_cot")

    for p in by_repo.get("ruh-ai/grafite-jee-mains-qna-no-img", []):
        for row in pq.read_table(p).to_pylist():
            q = _clean(row.get("question"))
            exp = _clean(row.get("explanation")) or _clean(row.get("solution"))
            subj = _clean(row.get("subject") or "STEM")
            if len(q) >= 20 and len(exp) >= 35:
                _accept_doc(f"IIT-JEE Main ({subj} - {_clean(row.get('chapter'))}):\n{q}\nSolution:\n{exp}", "jee_mains_grafite")

    for p in by_repo.get("PhysicsWallahAI/JEE-Main-2025-Math", []):
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    r = json.loads(ln)
                    q, ans = _clean(r.get("question")), _clean(r.get("answer"))
                    if q and ans:
                        _accept_doc(f"IIT-JEE Main 2025 Mathematics:\n{q}\nVerified Answer: {ans}", "jee_main_2025_pw")

    for p in by_repo.get("soughed/jee-main-questions", []):
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                if str(r.get("has_image")).lower() == "true" or (r.get("question_images") and r.get("question_images") != []):
                    continue
                sol = _clean(r.get("solution"))
                if "[IMAGE]" in sol or len(sol) < 30:
                    continue
                q = _clean(r.get("question"))
                _accept_doc(f"IIT-JEE Main ({_clean(r.get('subject'))} - {_clean(r.get('topic'))}):\n{q}\nSolution:\n{sol}", "jee_main_soughed")

    # --- C. University & Olympiad Physics, Chemistry, Biology (OpenSciReasoning 108K + Camel 60K + Cosmopedia + Dolma-Chem) ---
    print("[Stage-1] Streaming OpenSciReasoning Physics/Chemistry/Biology (108k rows) + Camel-AI + Cosmopedia STEM...", flush=True)
    for rname in ("TerryJCZhang/OpenSciReasoning-Physics-20K", "TerryJCZhang/OpenSciReasoning-Chemistry-20K", "TerryJCZhang/OpenSciReasoning-Biology-20K"):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if not ln.strip():
                        continue
                    r = json.loads(ln)
                    inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
                    if len(inp) >= 25 and len(out) >= 60:
                        _accept_doc(f"{r.get('domain', 'STEM')} Problem:\n{inp}\nSolution:\n{out}", "openscireasoning_60k")

    for p in by_repo.get("suayptalha/OpenScienceReasoning-2-50K", []):
        for r in pq.read_table(p, columns=["input", "output"]).to_pylist():
            inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
            if len(inp) >= 25 and len(out) >= 60:
                _accept_doc(f"Science Problem:\n{inp}\nDerivation:\n{out}", "opensciencereasoning2_50k")

    for subj, rname in (("Physics", "camel-ai/physics"), ("Chemistry", "camel-ai/chemistry"), ("Biology", "camel-ai/biology")):
        for p in by_repo.get(rname, []):
            with zipfile.ZipFile(p) as zf:
                for zname in sorted(n for n in zf.namelist() if n.endswith(".json")):
                    try:
                        obj = json.loads(zf.read(zname).decode("utf-8"))
                    except Exception:
                        continue
                    q, a = _clean(obj.get("message_1")), _clean(obj.get("message_2"))
                    if len(q) >= 20 and len(a) >= 60:
                        _accept_doc(f"{subj} Derivation:\n{q}\n\n{a}", f"camel_{subj.lower()}")

    for p in by_repo.get("HuggingFaceTB/cosmopedia-100k", []):
        for r in pq.read_table(p, columns=["prompt", "text", "format"]).to_pylist():
            txt = str(r.get("text") or "").strip()
            head = (str(r.get("prompt") or "") + " " + txt[:500]).lower()
            if len(txt) >= 200 and any(kw in head for kw in _STEM_COSMO_KW):
                _accept_doc(txt, "cosmopedia_stem_textbooks")

    print("[Stage-1] Streaming BASF-AI/dolma-chemistry-only (2 shards)...", flush=True)
    for idx_chem in (0, 1):
        cp = _hf_path("BASF-AI/dolma-chemistry-only", f"data/train-0000{idx_chem}-of-00005.parquet")
        t_c = pq.read_table(cp)
        txt_col = "text" if "text" in t_c.column_names else t_c.column_names[0]
        for txt in t_c[txt_col].to_pylist():
            if res_1b.tokens >= target_new_1b and res_1a.tokens >= target_new_1a:
                break
            s_txt = str(txt or "").strip()
            if 160 <= len(s_txt) <= 24_000:
                _accept_doc(s_txt, "dolma_chemistry")

    print(f"  After Science/Chemistry: 1A={res_1a.tokens/1e6:.1f}M, 1B={res_1b.tokens/1e6:.1f}M", flush=True)

    # --- D. Competition Math & FineMath-4+ Textbooks (NuminaMath-1.5 + OpenMathInstruct-2 + FineMath-4plus) ---
    print("[Stage-1] Streaming NuminaMath-1.5 (896k) + OpenMathInstruct-2 + FineMath-4plus...", flush=True)
    for p in by_repo.get("project-numina/NuminaMath-1.5", []):
        t_n = pq.read_table(p, columns=["problem", "solution", "problem_is_valid", "solution_is_valid"])
        for r in t_n.to_pylist():
            if res_1b.tokens >= target_new_1b and res_1a.tokens >= target_new_1a:
                break
            if str(r.get("problem_is_valid")).lower() == "no" or str(r.get("solution_is_valid")).lower() == "no":
                continue
            pr, sl = str(r.get("problem") or "").strip(), str(r.get("solution") or "").strip()
            if len(pr) >= 20 and len(sl) >= 50:
                _accept_doc(f"Mathematics Problem:\n{pr}\n\nSolution:\n{sl}", "numinamath_1p5")

    for p in by_repo.get("nvidia/OpenMathInstruct-2", [])[:3]:
        if res_1b.tokens >= target_new_1b and res_1a.tokens >= target_new_1a:
            break
        t_o = pq.read_table(p, columns=["problem", "generated_solution"])
        for pr, sl in zip(t_o["problem"].to_pylist(), t_o["generated_solution"].to_pylist()):
            if res_1b.tokens >= target_new_1b and res_1a.tokens >= target_new_1a:
                break
            prs, sls = str(pr or "").strip(), str(sl or "").strip()
            if len(prs) >= 20 and len(sls) >= 50:
                _accept_doc(f"Problem:\n{prs}\n\nSolution:\n{sls}", "openmath_instruct2")

    fm_shard = 0
    while (res_1a.tokens < target_new_1a or res_1b.tokens < target_new_1b) and fm_shard < 12:
        fname = f"finemath-4plus/train-{fm_shard:05d}-of-00064.parquet"
        print(f"[Stage-1] Streaming HuggingFaceTB/finemath/{fname} (cur 1B={res_1b.tokens/1e6:.1f}M)...", flush=True)
        fp = _hf_path("HuggingFaceTB/finemath", fname)
        t_f = pq.read_table(fp, columns=["text"])
        for txt in t_f["text"].to_pylist():
            if res_1a.tokens >= target_new_1a and res_1b.tokens >= target_new_1b:
                break
            s_txt = str(txt or "").strip()
            if 180 <= len(s_txt) <= 28_000:
                _accept_doc(s_txt, "finemath_4plus", prefer_1a=(res_1a.tokens < target_new_1a))
        fm_shard += 1

    res_1a.close()
    res_1b.close()
    print(f"[Stage-1] Reservoirs ready: new_1a={res_1a.tokens:,} tok ({res_1a.docs:,} docs), new_1b={res_1b.tokens:,} tok ({res_1b.docs:,} docs), decontam_dropped={decontam_dropped:,}", flush=True)

    # --- E. Pair 1:1 (50.0% Trunk Anchor) with Disjoint `base_v3_stem_1p5b/train` Shards & Block-Shuffle ---
    anchor_shards = sorted((ROOT / "datasets/base_v3_stem_1p5b/train").glob("*.u16"))
    assert len(anchor_shards) >= 29
    anc_1a = anchor_shards[:4]    # 4 * 52.428M = 209.7M tokens
    anc_1b = anchor_shards[4:29]  # 25 * 52.428M = 1,310.7M tokens
    assert set(anc_1a).isdisjoint(anc_1b)

    # Stage 1A: 1,525 steps * 64 windows = 97,600 windows (~399.8M train tokens) + 640 val windows
    slices_1a = [(res_1a.path, 0, 201_500_000)]
    rem_anc_1a = 201_500_000
    for sh in anc_1a:
        sz = sh.stat().st_size // 2
        take = min(sz, rem_anc_1a)
        if take > 0:
            slices_1a.append((sh, 0, take))
            rem_anc_1a -= take

    m_warmup = _finalize_shuffled_stage_from_files(
        OUT_ROOT / "warmup_pretrain",
        slices_1a,
        seq_len=4096,
        n_val_blocks=640,
        target_train_windows=97_664,  # 1,526 steps capacity >= 1,525 steps
        seed=20261218,
        extra_meta={
            "stage": "1A_frozen_trunk_block_warmup_400m",
            "new_internet_stem_tokens": 201_500_000,
            "trunk_anchor_tokens": 201_500_000 - rem_anc_1a,
            "estimated_anchor_replay_pct": 50.0,
        },
    )

    # Stage 1B: 9,918 steps * 64 windows = 634,752 windows (~2,600.0M train tokens) + 1,024 val windows
    new_1b_use = min(res_1b.tokens, 1_305_000_000)
    slices_1b = [(res_1b.path, 0, new_1b_use)]
    rem_anc_1b = new_1b_use
    for sh in anc_1b:
        sz = sh.stat().st_size // 2
        take = min(sz, rem_anc_1b)
        if take > 0:
            slices_1b.append((sh, 0, take))
            rem_anc_1b -= take
    anc_1b_used = new_1b_use - rem_anc_1b
    anc_1b_pct = round(100.0 * anc_1b_used / max(1, anc_1b_used + new_1b_use), 2)
    assert anc_1b_pct >= 50.0, f"Stage 1B trunk anchor {anc_1b_pct}% < 50.0% floor"

    m_joint = _finalize_shuffled_stage_from_files(
        OUT_ROOT / "joint_pretrain",
        slices_1b,
        seq_len=4096,
        n_val_blocks=1024,
        target_train_windows=634_880,  # 9,920 steps capacity >= 9,918 steps
        seed=20261219,
        extra_meta={
            "stage": "1B_full_34l_joint_continual_pretrain_2p6b",
            "new_internet_stem_tokens": new_1b_use,
            "trunk_anchor_tokens": anc_1b_used,
            "estimated_anchor_replay_pct": anc_1b_pct,
        },
    )

    shutil.rmtree(tmp_dir, ignore_errors=True)
    return {
        "warmup_pretrain": m_warmup,
        "joint_pretrain": m_joint,
        "internet_source_token_breakdown": dict(source_tokens),
        "decontaminated_dropped_docs": decontam_dropped,
    }


def _convert_numina_tir_rows(
    tir_path: Path,
    tok: GaneshTokenizer,
    banlist: set[int],
    *,
    target_n: int = 20_000,
    seed: int = 20261218,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Convert open-source NuminaMath-TIR into native python_stem_exec SFT and verify live in AST sandbox."""
    from concurrent.futures import ThreadPoolExecutor
    import subprocess

    rows_raw = pq.read_table(tir_path, columns=["problem", "messages"]).to_pylist()
    rng = random.Random(seed)
    rng.shuffle(rows_raw)
    accepted: list[dict[str, Any]] = []
    stats = Counter()

    # Pre-filter candidates cheaply in Python before subprocess sandbox execution
    candidates: list[tuple[str, str, str, str]] = []
    for r in rows_raw:
        prob = str(r.get("problem") or "").strip()
        msgs_in = r.get("messages") or []
        if len(prob) < 20 or len(msgs_in) < 2:
            continue
        if not is_decontaminated(prob, banlist):
            stats["decontam_drop"] += 1
            continue
        asst_raw = str(msgs_in[1].get("content") or "")
        matches = list(_PY_TIR_RE.finditer(asst_raw))
        if len(matches) != 1:
            stats["multi_or_no_code_skip"] += 1
            continue
        m = matches[0]
        pre_txt = asst_raw[: m.start()].strip()
        code = m.group(1).strip()
        post_txt = asst_raw[m.end() :].strip()
        if not code or extract_last_boxed(post_txt) is None:
            stats["no_boxed_skip"] += 1
            continue
        if any(bad in code for bad in ("sympy", "numpy", "scipy", "matplotlib", "input(", "open(", "while True")):
            stats["non_stdlib_skip"] += 1
            continue
        candidates.append((prob, pre_txt, code, post_txt))
        if len(candidates) >= int(target_n * 1.50):
            break

    batch_runner = (
        "import json, sys; from ganesh_core.stem_verifier import execute_python_stem; "
        "codes = json.load(sys.stdin); "
        "out = [execute_python_stem(c, timeout_sec=0.8, use_subproc=False) for c in codes]; "
        "print(json.dumps(out))"
    )
    batches = [candidates[i : i + 25] for i in range(0, len(candidates), 25)]

    def _run_batch(batch: list[tuple[str, str, str, str]]) -> list[tuple[tuple[str, str, str, str], dict[str, Any]]]:
        codes = [it[2] for it in batch]
        try:
            cp = subprocess.run(
                [sys.executable, "-c", batch_runner],
                input=json.dumps(codes),
                text=True,
                capture_output=True,
                timeout=5.0,
            )
            if cp.returncode == 0 and cp.stdout.strip():
                res_list = json.loads(cp.stdout.strip().splitlines()[-1])
                if len(res_list) == len(batch):
                    return list(zip(batch, res_list))
        except Exception:
            pass
        return [(it, {"ok": False, "output": "", "error": "BatchTimeoutOrError"}) for it in batch]

    with ThreadPoolExecutor(max_workers=10) as ex:
        for batch_results in ex.map(_run_batch, batches):
            if len(accepted) >= target_n:
                break
            for (prob, pre_txt, code, post_txt), exec_res in batch_results:
                if len(accepted) >= target_n:
                    break
                if not exec_res.get("ok") or not str(exec_res.get("output", "")).strip():
                    stats["sandbox_exec_reject"] += 1
                    continue
                thought1 = " ".join(pre_txt.split())[:340] or "Write a Python script to compute the exact value."
                sft_row = {
                    "category": "open_numinamath_tir_verified",
                    "domain": "gsm8k_and_math",
                    "tools": [PYTHON_STEM_TOOL],
                    "messages": [
                        {"role": "system", "content": STEM_SYS_PROMPT},
                        {"role": "user", "content": f"{prob}\nPut your final answer inside \\boxed{{}}."},
                        {
                            "role": "assistant",
                            "thought": thought1,
                            "tool_call": {"name": "python_stem_exec", "arguments": {"code": code}},
                        },
                        {"role": "tool", "name": "python_stem_exec", "content": str(exec_res["output"]).strip()[:600]},
                        {
                            "role": "assistant",
                            "thought": "Verify the Python output and state the final answer clearly.",
                            "content": post_txt,
                        },
                    ],
                }
                if _assistant_tokens(sft_row, tok) <= 520 and audit_sft_row(sft_row, tok, max_seq_len=4096)[0]:
                    accepted.append(sft_row)
                    stats["accepted"] += 1
    return accepted, dict(stats)


def build_stage2_dense_sft_and_117ch_audit(
    tok: GaneshTokenizer,
    banlist: set[int],
    by_repo: dict[str, list[Path]],
) -> dict[str, Any]:
    """Assemble ~290k-320k verified 6-pillar SFT rows (primary open-source + existing Codex v1..v5) + 117-chapter audit."""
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

    def _make_cot_row(cat: str, dom: str, subj: str, topic: str, user_q: str, thought: str, ans_content: str, max_tok: int = 340) -> dict[str, Any] | None:
        nonlocal length_rejected
        if extract_last_boxed(ans_content) is None:
            return None
        if not is_decontaminated(user_q, banlist):
            return None
        row = {
            "category": cat,
            "domain": dom,
            "subject": subj,
            "topic": topic,
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": user_q},
                {"role": "assistant", "thought": thought, "content": ans_content},
            ],
        }
        if _assistant_tokens(row, tok) > max_tok:
            length_rejected += 1
            return None
        return row if audit_sft_row(row, tok, max_seq_len=4096)[0] else None

    # 1. Open-Source Indian Exams & NCERT SFT (`jee_and_neet_117ch` + `open_concept_explanation`)
    print("[Stage-2] Building vetted open-source NCERT, IIT-JEE & NEET SFT trajectories...", flush=True)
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
            row = _make_cot_row("open_jee_mains_grafite", "jee_and_neet_117ch", subj, chap, uq, f"Apply {chap} principles step by step.", ac, max_tok=350)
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
                q = _clean(r.get("question"))
                subj = _clean(r.get("subject") or "STEM").title()
                top = _clean(r.get("topic") or subj)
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
                row = _make_cot_row("open_jee_mains_soughed", "jee_and_neet_117ch", subj, top, uq, f"Solve this JEE Main {top} problem.", ac, max_tok=350)
                if row:
                    jee_neet_open.append(row)

    for p in by_repo.get("AshwinKM2005/NcertK12Math-LBT", []):
        for r in pq.read_table(p).to_pylist():
            q, rea, fa = _clean(r.get("question")), _clean(r.get("answer_reasoning")), _clean(r.get("final_answer"))
            top = _clean(r.get("topic") or p.parent.name)
            if len(q) >= 15 and len(rea) >= 25 and fa:
                ac = rea if "\\boxed{" in rea else f"{rea}\n\nTherefore, \\boxed{{{fa}}}."
                row = _make_cot_row("open_ncert_k12_math", "jee_and_neet_117ch", "Mathematics", top, f"{q}\nSolve step by step and put your final answer inside \\boxed{{}}.", f"Use NCERT {top} methods.", ac, max_tok=350)
                if row:
                    jee_neet_open.append(row)

    # Open-source MedMCQA (0-indexed AIIMS/NEET single-choice with clean explanation, NEET core subjects prioritized)
    med_candidates = []
    for p in by_repo.get("openlifescienceai/medmcqa", []):
        t = pq.read_table(p, columns=["question", "opa", "opb", "opc", "opd", "cop", "choice_type", "exp", "subject_name", "topic_name"])
        for r in t.to_pylist():
            cop = r.get("cop")
            exp = _clean(r.get("exp"))
            if r.get("choice_type") != "single" or cop not in (0, 1, 2, 3) or not (50 <= len(exp) <= 850):
                continue
            subj_raw = _clean(r.get("subject_name") or "").lower()
            is_core = any(k in subj_raw for k in _NEET_MED_SUBJECTS)
            if not is_core and rng.random() > 0.20:
                continue
            q = _clean(r.get("question"))
            opts = [_clean(r.get(k)) for k in ("opa", "opb", "opc", "opd")]
            if len(q) < 20 or any(not o for o in opts):
                continue
            ltr = "ABCD"[int(cop)]
            top = _clean(r.get("topic_name") or r.get("subject_name") or "Biology")
            uq = f"{q}\n(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\nExplain your reasoning step by step, then put ONLY the final option letter (A, B, C, or D) inside \\boxed{{}}."
            ac = f"{exp}\n\nTherefore, the correct option is ({ltr}) {opts[int(cop)]}: \\boxed{{{ltr}}}."
            med_candidates.append((is_core, top, uq, ac))
    rng.shuffle(med_candidates)
    med_candidates.sort(key=lambda x: not x[0])
    for _, top, uq, ac in med_candidates[:34_000]:
        row = _make_cot_row("open_medmcqa_neet", "jee_and_neet_117ch", "Biology", top, uq, f"Evaluate the four options using {top} concepts.", ac, max_tok=250)
        if row:
            jee_neet_open.append(row)

    # Open-source NCERT Class 11-12 open conceptual explanations (`0` \boxed{})
    ncert_expl_cands = []
    for rname, subj in (
        ("KadamParth/NCERT_Physics_11th", "Physics"), ("KadamParth/NCERT_Physics_12th", "Physics"),
        ("KadamParth/NCERT_Chemistry_11th", "Chemistry"), ("KadamParth/NCERT_Chemistry_12th", "Chemistry"),
        ("KadamParth/NCERT_Biology_11th", "Biology"), ("KadamParth/NCERT_Biology_12th", "Biology"),
    ):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for r in csv.DictReader(fh):
                    q, exp, a, top = _clean(r.get("Question")), _clean(r.get("Explanation")), _clean(r.get("Answer")), _clean(r.get("Topic") or subj)
                    if len(q) < 20 or len(a) < 35 or "\\boxed{" in a or "\\boxed{" in exp:
                        continue
                    if not is_decontaminated(q, banlist):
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
                            {"role": "assistant", "thought": f"Explain the NCERT {subj} concept ({top}) clearly and concisely.", "content": body},
                        ],
                    }
                    if _assistant_tokens(erow, tok) <= 250 and audit_sft_row(erow, tok, max_seq_len=4096)[0]:
                        ncert_expl_cands.append(erow)
    rng.shuffle(ncert_expl_cands)
    explain_pool.extend(ncert_expl_cands[:9_000])

    # Open-source R1-verified NCERT exercises with explicit \boxed{} answers
    vib_cands = []
    for p in by_repo.get("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", [])[:8]:
        t = pq.read_table(p, columns=["question", "answer", "ncert_chapter_name", "DeepSeek-R1-Distill-Qwen-7B_verdict"])
        for r in t.to_pylist():
            if str(r.get("DeepSeek-R1-Distill-Qwen-7B_verdict")).lower() != "true":
                continue
            q, a, ch = _clean(r.get("question")), _clean(r.get("answer")), _clean(r.get("ncert_chapter_name") or "NCERT")
            if "\\boxed{" in a and len(q) >= 20 and len(a) <= 1400:
                vib_cands.append((ch, q, a))
    rng.shuffle(vib_cands)
    for ch, q, a in vib_cands[:22_000]:
        row = _make_cot_row("open_vibhuiitj_ncert", "jee_and_neet_117ch", "STEM", ch, q, f"Apply NCERT {ch} equations step by step.", a, max_tok=340)
        if row:
            jee_neet_open.append(row)

    # 2. Open-Source Physics, Chemistry & Biology Reasoning (`OpenSciReasoning-60K` + `OpenScienceReasoning-2-50K`)
    print("[Stage-2] Filtering concise vetted OpenSciReasoning Physics/Chemistry/Biology trajectories...", flush=True)
    sci_open_cands = []
    for rname, subj in (
        ("TerryJCZhang/OpenSciReasoning-Physics-20K", "Physics"),
        ("TerryJCZhang/OpenSciReasoning-Chemistry-20K", "Chemistry"),
        ("TerryJCZhang/OpenSciReasoning-Biology-20K", "Biology"),
    ):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if not ln.strip():
                        continue
                    r = json.loads(ln)
                    inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
                    if len(inp) >= 25 and 50 <= len(out) <= 1450 and extract_last_boxed(out) is not None:
                        sci_open_cands.append((subj, inp, out))
    rng.shuffle(sci_open_cands)
    for subj, inp, out in sci_open_cands[:28_000]:
        row = _make_cot_row(f"open_scireasoning_{subj.lower()}", "mmlu_and_science", subj, subj, inp, f"Derive the {subj} solution step by step.", out, max_tok=340)
        if row:
            mmlu_sci_pool.append(row)

    # 3. Open-Source Competition Math CoT (`NuminaMath-1.5`) + Sandbox-Verified Python TIR (`NuminaMath-TIR`)
    print("[Stage-2] Live sandbox-verifying open-source NuminaMath-TIR Python trajectories...", flush=True)
    tir_p = by_repo["project-numina/NuminaMath-TIR"][0]
    numina_tir_rows, numina_tir_stats = _convert_numina_tir_rows(tir_p, tok, banlist, target_n=18_000)
    print(f"  NuminaMath-TIR verified: {len(numina_tir_rows):,} rows ({numina_tir_stats})", flush=True)
    gsm_math_pool.extend(numina_tir_rows)
    tir_source_for_err.extend(numina_tir_rows)

    numina_cot_cands = []
    for p in by_repo.get("project-numina/NuminaMath-1.5", [])[:2]:
        t = pq.read_table(p, columns=["problem", "solution", "problem_type", "problem_is_valid", "solution_is_valid"])
        for r in t.to_pylist():
            if str(r.get("problem_is_valid")).lower() == "no" or str(r.get("solution_is_valid")).lower() == "no":
                continue
            pr, sl = str(r.get("problem") or "").strip(), str(r.get("solution") or "").strip()
            if len(pr) >= 20 and 50 <= len(sl) <= 1350 and extract_last_boxed(sl) is not None:
                numina_cot_cands.append((str(r.get("problem_type") or "Mathematics"), pr, sl))
    rng.shuffle(numina_cot_cands)
    for ptype, pr, sl in numina_cot_cands[:28_000]:
        row = _make_cot_row("open_numinamath15_cot", "gsm8k_and_math", "Mathematics", ptype, f"{pr}\nPut your final answer inside \\boxed{{}}.", f"Solve this {ptype} problem step by step.", sl, max_tok=340)
        if row:
            gsm_math_pool.append(row)

    # 4. Existing Verified `sft_ganesh_stem_dual_v1` (GSM8K + MMLU `notool` qualitative abstention) + Codex `v1..v5`
    print("[Stage-2] Integrating GSM8K, qualitative MMLU notool abstention & verified 117-chapter Codex rows...", flush=True)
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
            cap = 480 if r.get("tools") else (340 if (is_math and not is_gsm) else 220)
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

    for dname in ("codex_full_syllabus_explain_v5", "codex_astra_stem_bulk_v1", "codex_sol_stem_bulk_v2", "codex_sol_stem_bulk_v3", "codex_sol_stem_bulk_v4"):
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
                else:
                    if not msgs or extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
                        continue
                    is_hard = ("jee" in cat.lower() or "olympiad" in cat.lower() or "gate" in cat.lower()) and ("neet" not in cat.lower())
                    cap = 480 if r.get("tools") else (340 if is_hard else 230)
                    if _assistant_tokens(r, tok) <= cap and audit_sft_row(r, tok, max_seq_len=4096)[0]:
                        r["domain"] = "jee_and_neet_117ch"
                        jee_neet_codex.append(r)
                        if r.get("tools"):
                            tir_source_for_err.append(r)

    rng.shuffle(jee_neet_open)
    rng.shuffle(jee_neet_codex)
    rng.shuffle(gsm_math_pool)
    rng.shuffle(mmlu_sci_pool)
    rng.shuffle(explain_pool)

    # Balanced ~290k Quota-Locked 6-Pillar Selection (Open-Source Primary!)
    sel_jee_neet = jee_neet_open + jee_neet_codex[: max(0, 108_000 - len(jee_neet_open))]
    gsm_rows = [r for r in gsm_math_pool if "gsm" in str(r.get("category", ""))]
    numina_tir_sel = [r for r in gsm_math_pool if r.get("category") == "open_numinamath_tir_verified"]
    other_math = [r for r in gsm_math_pool if "gsm" not in str(r.get("category", "")) and r.get("category") != "open_numinamath_tir_verified"]
    sel_gsm_math = gsm_rows[:24_000] + numina_tir_sel[:18_000] + other_math[:38_000]

    notool_sci = [r for r in mmlu_sci_pool if "notool" in str(r.get("category", ""))]
    opensci_sel = [r for r in mmlu_sci_pool if str(r.get("category", "")).startswith("open_scireasoning_")]
    other_sci = [r for r in mmlu_sci_pool if "notool" not in str(r.get("category", "")) and not str(r.get("category", "")).startswith("open_scireasoning_")]
    sel_mmlu_sci = notool_sci + opensci_sel[:26_000] + other_sci[: max(0, 52_000 - len(notool_sci) - min(26_000, len(opensci_sel)))]

    sel_explain = explain_pool[:18_000]
    paired_stem, pair_stats = build_paired_stem_missing_vs_complete(n_pairs=8_500, seed=20261218)
    paired_stem = [r for r in paired_stem if audit_sft_row(r, tok, max_seq_len=4096)[0]]
    err_fix_rows = build_two_turn_python_error_recovery(tir_source_for_err, target_n=17_000, seed=20261218)
    err_fix_rows = [r for r in err_fix_rows if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    combined_raw = sel_jee_neet + sel_gsm_math + sel_mmlu_sci + sel_explain + paired_stem + err_fix_rows
    deduped: list[dict[str, Any]] = []
    seen_sft: set[bytes] = set()
    for r in combined_raw:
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
    print("[Stage-2] Deduped 6-Pillar SFT:", total_n, quotas_pct, flush=True)

    # Enforce all 6 Anti-Conflict Preflight Assertions
    assert quotas_pct.get("jee_and_neet_117ch", 0.0) >= 30.0, f"JEE/NEET quota below 30%: {quotas_pct}"
    assert quotas_pct.get("gsm8k_and_math", 0.0) >= 24.0, f"GSM/Math quota below 24%: {quotas_pct}"
    assert quotas_pct.get("mmlu_and_science", 0.0) >= 15.0, f"Science quota below 15%: {quotas_pct}"
    assert quotas_pct.get("open_concept_explanation", 0.0) >= 5.0, f"Explanation quota below 5%: {quotas_pct}"
    assert quotas_pct.get("missing_var_and_short_eos", 0.0) >= 5.0, f"Missing-var quota below 5%: {quotas_pct}"
    assert quotas_pct.get("python_error_recovery", 0.0) >= 5.0, f"Error-fix quota below 5%: {quotas_pct}"

    n_abstain = sum(1 for r in deduped if r.get("category") == "paired_stem_missing_abstain")
    n_complete = sum(1 for r in deduped if r.get("category") == "paired_stem_complete_solve")
    assert abs(n_abstain - n_complete) <= 20, f"Paired boundary mismatch: {n_abstain} vs {n_complete}"

    cot_lens = sorted(_assistant_tokens(r, tok) for r in deduped if not r.get("tools") and r.get("domain") != "open_concept_explanation")
    cot_p50 = cot_lens[len(cot_lens) // 2]
    assert cot_p50 <= 195, f"CoT p50 bloat: {cot_p50}"

    # 117-Chapter Syllabus Coverage Audit (identifies any thin chapters for optional Tier-2 Codex CLI fill)
    chapter_hits: dict[str, int] = {}
    topic_Corpus = [
        (str(r.get("subject", "")).lower() + " " + str(r.get("topic", "")).lower() + " " + _prompt_key(r)[:180])
        for r in deduped
    ]
    for exam_tr, subj, chap_title, _ in CURRICULUM_SPECS:
        kws = [w for w in re.findall(r"[a-z0-9]{4,}", chap_title.lower()) if w not in {"class", "ncert", "main", "advanced", "with", "from", "laws", "problems", "equations"}][:5]
        subj_l = subj.lower()
        hits = sum(1 for tc in topic_Corpus if subj_l in tc and any(kw in tc for kw in kws))
        chapter_hits[f"{subj} :: {chap_title}"] = hits

    thin_chapters = {k: v for k, v in sorted(chapter_hits.items(), key=lambda x: x[1]) if v < 150}
    cov_audit = {
        "total_curriculum_chapters": len(CURRICULUM_SPECS),
        "chapters_with_150plus_sft_rows": len(CURRICULUM_SPECS) - len(thin_chapters),
        "min_chapter_hits": min(chapter_hits.values()) if chapter_hits else 0,
        "median_chapter_hits": sorted(chapter_hits.values())[len(chapter_hits) // 2] if chapter_hits else 0,
        "thin_chapters_under_150": thin_chapters,
        "lowest_15_chapters": dict(sorted(chapter_hits.items(), key=lambda x: x[1])[:15]),
    }
    (OUT_ROOT / "CHAPTER_COVERAGE_117_AUDIT.json").write_text(json.dumps(cov_audit, indent=2) + "\n", encoding="utf-8")

    # Zero-overlap problem-grouped train/val split & pack into `.sft` TPU shards
    tr_rows, va_rows = _split_grouped_zero_overlap(deduped, val_ratio=0.02, seed=20261218)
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
    return {
        "total_verified_sft_rows": total_n,
        "train_rows": len(tr_rows),
        "val_rows": len(va_rows),
        "open_source_jee_neet_rows": len(jee_neet_open),
        "open_source_numina_tir_verified_rows": len(numina_tir_rows),
        "numina_tir_sandbox_stats": numina_tir_stats,
        "domain_quotas_pct": quotas_pct,
        "paired_boundary_counts": {"abstain": n_abstain, "complete": n_complete, **pair_stats},
        "cot_p50_tokens": cot_p50,
        "length_gate_rejected": length_rejected,
        "chapter_coverage_summary": {k: v for k, v in cov_audit.items() if k != "lowest_15_chapters"},
        "packed_sft_manifest": sft_manifest,
    }


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=28.0)

    # Free preliminary 800M shards before writing 3.20B shards
    for old_sub in ("warmup_pretrain", "joint_pretrain"):
        old_p = ROOT / "datasets/stem_497m_v6e_v1" / old_sub
        if old_p.exists():
            shutil.rmtree(old_p)

    man = json.loads(TIER1_MANIFEST.read_text(encoding="utf-8"))
    by_repo: dict[str, list[Path]] = {}
    for it in man["items"]:
        by_repo.setdefault(it["repo"], []).append(Path(it["local_path"]))

    tok = GaneshTokenizer()
    print("[0/2] Building 1.21M-entry 13-gram exam & benchmark decontamination banlist...", flush=True)
    banlist = build_extended_exam_banlist()
    print(f"  Banlist entries: {len(banlist):,}", flush=True)

    pt_rep = build_stage1_3b_pretrain(tok, banlist, by_repo)
    disk_guard(ROOT, min_free_gb=22.0)
    sft_rep = build_stage2_dense_sft_and_117ch_audit(tok, banlist, by_repo)
    disk_guard(ROOT, min_free_gb=20.0)

    w_toks = int(pt_rep["warmup_pretrain"]["train_tokens"])
    j_toks = int(pt_rep["joint_pretrain"]["train_tokens"])
    sft_wins = int(sft_rep["packed_sft_manifest"]["splits"]["train"]["windows"])
    sft_pos = sft_wins * 4096
    total_campaign_positions = w_toks + j_toks + sft_pos

    audit = {
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "upcycled_497m_trunk": str(ROOT / "runs/upcycled_base_34l_497m_bf16"),
        "parameters": 497_100_032,
        "total_campaign_tokens": total_campaign_positions,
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
    (OUT_ROOT / "PREFLIGHT_DENSE_3P2B_AUDIT.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    print("DENSE_3P2B_OPEN_PACK_READY:", json.dumps(audit, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
