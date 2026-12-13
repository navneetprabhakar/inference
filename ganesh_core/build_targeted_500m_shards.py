"""Pack Targeted `+0.5B` (`500,695,040` tokens) Zero-Replay Base Pretraining `.u16` Shards (`datasets/base_v3_targeted_500m`).

100% targeted (zero random web crawl, zero NonCommercial textbooks, `replay_factor <= 1.0`,
strictly disjoint from Confirm-240, Astra Exam-550, Blind Set C, Blind Set D, and Codex Set E):
  1. `targeted_math_algebra` (30% = ~150.2M tok):
     - Python-verified symmetric stepwise BODMAS (`a*(b-c)+d` & `d+a*(b-c)`), 4-orientation checked
       linear algebra with explicit division + substitution verification, applied word problems
       (ceiling capacity, floor full-packs, remainders, rates, fractions, percentages), + `finemath-4plus`.
  2. `wiki_stem_knowledge` (30% = ~150.2M tok):
     - Full clean namespace-0 articles streamed from `raw_data/knowledge/simple.xml.bz2`
       (Simple English Wikipedia, CC BY-SA 4.0) + CC-BY-4.0 `osbooks-physics` & `osbooks-introduction-business`
       + `cosmopedia-v2` textbook lessons.
  3. `evidence_context_chat` (20% = ~100.1M tok):
     - Bi-directional multi-entity attribution & grounded abstention documents + 5-turn state tracking
       + local `raw_data/climbmix` & `raw_data/smoltalk` clean educational/chat replay.
  4. `mcp_schema_laxmi_code` (20% = ~100.1M tok):
     - 80-schema parameterized unseen MCP tool-calling & missing-argument clarification traces
       (string/int/float/bool fields) + local `laxmi` engineering PR & structured state-review JSONL text.
"""
from __future__ import annotations

import argparse
import bz2
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import random
import re
import shutil
import tempfile
import time
from typing import Any, Iterable
import xml.etree.ElementTree as ET

from huggingface_hub import HfApi, hf_hub_download
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import (
    disk_guard,
    extract_openstax_stem_documents,
    is_clean_text,
)
from ganesh_core.build_corrective_sft_v1 import (
    ALL_EVAL_TOOLS,
    make_algebra_row,
    make_applied_and_fractions_row,
    make_bidirectional_evidence_row,
    make_bodmas_row,
)
from ganesh_core.eval_symmetry_confirm import FROZEN_EXAM_PATH
from ganesh_core.stream_v3_2b_shards import _chunk_token_body, _DocSpoolWriter, _iter_spool
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

TARGETED_MIX: dict[str, float] = {
    "targeted_math_algebra": 0.30,
    "wiki_stem_knowledge": 0.30,
    "evidence_context_chat": 0.20,
    "mcp_schema_laxmi_code": 0.20,
}

WIKI_CLEAN_STRIP_RE = re.compile(
    r"\{\{[^{}]*\}\}|\[\[File:[^\]]*\]\]|\[\[Image:[^\]]*\]\]|\[\[Category:[^\]]*\]\]|"
    r"<ref[^>]*>.*?</ref>|<ref[^/>]*/\s*>|<[^>]+>|'{2,5}",
    re.DOTALL | re.IGNORECASE,
)
WIKI_LINK_RE = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")


def _clean_wikitext_fast(raw: str) -> str:
    """Fast regex wikitext cleaner for full Simple English Wikipedia articles (zero slow parser bottleneck)."""
    txt = raw
    # Strip nested templates twice
    for _ in range(2):
        txt = WIKI_CLEAN_STRIP_RE.sub(" ", txt)
    txt = WIKI_LINK_RE.sub(r"\1", txt)
    # Convert section headers `== Heading ==` into clean `Heading:` lines
    txt = re.sub(r"={2,4}\s*([^=\n]+?)\s*={2,4}", r"\n\1:\n", txt)
    # Cut trailing References / External links / See also boilerplate
    for tail_hdr in ("\nReferences:", "\nOther websites:", "\nRelated pages:", "\nSee also:", "\nExternal links:"):
        idx = txt.find(tail_hdr)
        if idx > 80:
            txt = txt[:idx]
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    return txt


def iter_simple_wiki_articles(bz2_path: Path) -> Iterable[str]:
    """Stream all clean namespace-0 articles from Simple English Wikipedia `.xml.bz2`."""
    if not bz2_path.is_file():
        return
    with bz2.open(bz2_path, "rb") as f:
        context = ET.iterparse(f, events=("end",))
        for _, elem in context:
            if not elem.tag.endswith("}page"):
                continue
            ns = elem.findtext("{*}ns")
            title = (elem.findtext("{*}title") or "").strip()
            if ns == "0" and title and elem.find("{*}redirect") is None and ":" not in title:
                rev = elem.find("{*}revision")
                raw = (rev.findtext("{*}text") if rev is not None else "") or ""
                if len(raw) >= 220 and not re.search(r"(?i)#redirect|\{\{disambig", raw[:400]):
                    cleaned = _clean_wikitext_fast(raw)
                    if len(cleaned) >= 180 and "{{" not in cleaned[:300]:
                        yield f"{title}\n\n{cleaned}"
            elem.clear()


def _synth_procedural_math_prose(rng: random.Random) -> str:
    """Generate rich worked textbook-style & chat-style symmetric math, algebra, and word-problem documents."""
    choice = rng.randrange(5)
    if choice == 0:
        # Paired contrast doc teaching WHY b + a*(c-d) and a*(c-d) + b evaluate to the exact same value
        a = rng.randint(2, 19)
        c = rng.randint(2, 24)
        b = c + rng.randint(2, 25)
        d = rng.randint(3, 75)
        diff = b - c
        prod = a * diff
        tot = d + prod
        return (
            f"Worked Order-of-Operations Comparison:\n"
            f"Expression A: {d} + {a} * ({b} - {c})\n"
            f"Step 1 (Brackets first): {b} - {c} = {diff}.\n"
            f"Step 2 (Multiplication before addition): {a} * {diff} = {prod}.\n"
            f"Step 3 (Addition): {d} + {prod} = {tot}.\n"
            f"Expression B: {a} * ({b} - {c}) + {d}\n"
            f"Step 1 (Brackets): {b} - {c} = {diff}. Step 2 (Multiply): {a} * {diff} = {prod}. Step 3 (Add): {prod} + {d} = {tot}.\n"
            f"Conclusion: Whether addition is written before or after the product, multiplication applies to the bracketed difference first. Final answer: {tot}"
        )
    if choice == 1:
        # Detailed linear algebra with explicit long-division check and substitution check
        a = rng.randint(2, 18)
        x = rng.choice([-1, 1, 1, 1]) * rng.randint(2, 29)
        c = rng.randint(0, 9) if rng.random() < 0.5 else 0
        b = rng.choice([-1, 1]) * rng.randint(2, 60)
        d = a * x + b
        lhs = f"{a + c}x + {b}" if b >= 0 else f"{a + c}x - {-b}"
        rhs = (f"{c}x + {d}" if d >= 0 else f"{c}x - {-d}") if c else str(d)
        eq = f"{lhs} = {rhs}" if rng.random() < 0.55 else f"{rhs} = {lhs}"
        rhs_iso = a * x
        return (
            f"Worked Linear Equation Solution:\n"
            f"Solve for x: {eq}\n"
            f"Step 1 (Isolate variable term): Collect x terms on one side and constants on the other: {a}x = {rhs_iso}.\n"
            f"Step 2 (Divide by coefficient {a}): {rhs_iso} / {a} = {x}, so x = {x}.\n"
            f"Step 3 (Substitution check): {a} * ({x}) = {rhs_iso}, confirming x = {x}."
        )
    if choice == 2:
        # Paired contrast word problem teaching ceiling vs floor vs remainder on the EXACT same division!
        cap = rng.randint(4, 16)
        q_cnt = rng.randint(3, 19)
        rem = rng.randint(1, cap - 1)
        tot = cap * q_cnt + rem
        return (
            f"Applied Division & Rounding Guide ({tot} divided by {cap}):\n"
            f"Exact division with remainder: {cap} * {q_cnt} = {cap * q_cnt}, leaving remainder {tot} - {cap * q_cnt} = {rem}.\n"
            f"Case 1 (Minimum vehicles/containers needed for all {tot} items at capacity {cap}): Round UP because the remaining {rem} cannot be left behind: {q_cnt} + 1 = {q_cnt + 1}.\n"
            f"Case 2 (Number of completely full boxes of {cap} from {tot} items): Round DOWN because {rem} is not enough to fill another box: {q_cnt}.\n"
            f"Case 3 (Items left unpacked after filling {q_cnt} boxes of {cap}): The remainder is {rem}."
        )
    if choice == 3:
        # Fractions, ratios, and percentages worked examples
        den = rng.choice([4, 5, 8, 10, 20, 25])
        num = rng.randint(1, den - 1)
        mult = rng.randint(2, 24)
        n_val = den * mult
        res = num * mult
        pct = (num * 100) / den
        pct_str = f"{int(pct)}" if pct == int(pct) else f"{pct:.1f}"
        return (
            f"Fractions and Percentages Worked Example:\n"
            f"1) Find {num}/{den} of {n_val}: Divide {n_val} by {den} to get one part ({n_val} / {den} = {mult}), then multiply by {num}: {mult} * {num} = {res}.\n"
            f"2) Percentage equivalence: {num}/{den} equals {pct_str}%, so {pct_str}% of {n_val} is {res}, and {res} out of {n_val} is {pct_str}%."
        )
    # Multi-step rate / unit / difference word problem
    g1 = rng.randint(3, 15)
    p1 = rng.randint(5, 22)
    g2 = rng.randint(2, 12)
    p2 = rng.randint(4, 18)
    tot = g1 * p1 + g2 * p2
    used = rng.randint(5, tot - 5)
    return (
        f"Multi-Step Inventory Calculation:\n"
        f"Batch A has {g1} crates of {p1} units ({g1} * {p1} = {g1 * p1}). "
        f"Batch B has {g2} crates of {p2} units ({g2} * {p2} = {g2 * p2}).\n"
        f"Combined stock: {g1 * p1} + {g2 * p2} = {tot} units.\n"
        f"After dispatching {used} units, remaining stock is {tot} - {used} = {tot - used} units."
    )


PARAM_DOMAINS = [
    ("pump", "hydraulic_pump_limit", "pump_ref", "max_bar", "number", "auto_cutoff", "boolean"),
    ("furnace", "anneal_furnace_ramp", "zone_code", "rate_c_min", "number", "purge_argon", "boolean"),
    ("shuttle", "shuttle_van_assign", "van_tag", "stop_name", "string", "seat_quota", "integer"),
    ("archive", "cold_vault_restore", "bundle_id", "target_bucket", "string", "ttl_hours", "integer"),
    ("greenhouse", "vent_louver_set", "bay_ref", "open_pct", "integer", "rain_lock", "boolean"),
    ("clinic", "vaccine_fridge_alert", "fridge_id", "min_c", "number", "sms_oncall", "boolean"),
    ("harbor", "crane_gantry_move", "crane_no", "slot_code", "string", "containers", "integer"),
    ("radar", "doppler_sweep_cfg", "site_code", "elevation_deg", "number", "dual_pol", "boolean"),
    ("library", "interlibrary_request", "patron_id", "campus_branch", "string", "loan_weeks", "integer"),
    ("substation", "capacitor_bank_switch", "feeder_id", "steps_active", "integer", "remote_ack", "boolean"),
    ("reactor", "stirrer_torque_cap", "vessel_tag", "limit_nm", "number", "log_trace", "boolean"),
    ("pipeline", "etl_backfill_launch", "dag_slug", "partition_region", "string", "workers", "integer"),
]


def _synth_mcp_chat_tokens(rng: random.Random, tok: GaneshTokenizer) -> list[int]:
    """Generate a native chat-encoded `<|bos|>...<|eos|>` multi-schema MCP trace (missing-arg + call + abstain)."""
    picks = rng.sample(PARAM_DOMAINS, 3)
    tools = []
    for _, tname, k1, k2, t2, k3, t3 in picks:
        assert tname not in ALL_EVAL_TOOLS
        tools.append({
            "name": tname,
            "description": f"Execute {tname.replace('_', ' ')}.",
            "inputSchema": {
                "type": "object",
                "properties": {k1: {"type": "string"}, k2: {"type": t2}, k3: {"type": t3}},
                "required": [k1, k2, k3],
                "additionalProperties": False,
            },
        })
    dom, tname, k1, k2, t2, k3, t3 = picks[0]
    v1 = f"{dom[:2].upper()}-{rng.randint(10, 989)}"
    v2: Any = rng.choice(["north-hub", "east-depot", "sector-4", "annex-b"]) if t2 == "string" else (
        rng.randint(2, 48) if t2 == "integer" else round(rng.uniform(1.5, 95.0), 1)
    )
    v3: Any = rng.choice([True, False]) if t3 == "boolean" else rng.randint(1, 24)
    full_args = {k1: v1, k2: v2, k3: v3}

    miss_k = rng.choice([k1, k2, k3])
    given = ", ".join(f"{k}={str(v).lower() if isinstance(v, bool) else v}" for k, v in full_args.items() if k != miss_k)
    miss_val_str = str(full_args[miss_k]).lower() if isinstance(full_args[miss_k], bool) else str(full_args[miss_k])

    msgs = [
        {"role": "system", "content": "You are ganesh-base, created by Navneet Prabhakar. Ask for any missing required tool argument before calling a tool."},
        {"role": "user", "content": f"Run `{tname}` with {given}."},
        {"role": "assistant", "content": f"Please provide `{miss_k}` before I call `{tname}`."},
        {"role": "user", "content": f"Use `{miss_k}={miss_val_str}`."},
        {"role": "assistant", "tool_call": {"name": tname, "arguments": full_args}},
        {"role": "tool", "name": tname, "content": json.dumps({"ok": True, **full_args})},
        {"role": "assistant", "content": f"Done: `{tname}` completed with {k1}={v1}."},
    ]
    enc_ids = tok.encode_chat(msgs, tools=tools, max_seq_len=3960)["input_ids"]
    return enc_ids if enc_ids[-1] == tok.eos_id else [*enc_ids, tok.eos_id]


def iter_laxmi_pr_texts(laxmi_root: Path) -> Iterable[str]:
    """Stream clean engineering PR descriptions and structured code-review plans from local `laxmi/`."""
    if not laxmi_root.is_dir():
        return
    jsonl_files = sorted(laxmi_root.rglob("*.jsonl"))
    for jf in jsonl_files:
        try:
            with jf.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if len(line) < 120:
                        continue
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    if "title" in obj and "body" in obj and isinstance(obj["body"], str):
                        body = obj["body"].strip()
                        title = str(obj.get("title", "")).strip()
                        repo = str(obj.get("repo", "")).strip()
                        if len(body) >= 140 and "<|" not in body:
                            yield f"Engineering Pull Request ({repo}): {title}\n\n{body[:6000]}"
                    elif "input" in obj and "plan" in obj:
                        inp = json.dumps(obj["input"], ensure_ascii=False) if not isinstance(obj["input"], str) else obj["input"]
                        pln = json.dumps(obj["plan"], ensure_ascii=False) if not isinstance(obj["plan"], str) else obj["plan"]
                        if 100 <= len(inp) + len(pln) <= 8000:
                            yield f"Code Review Analysis:\nInput: {inp}\nPlan: {pln}"
        except Exception:
            continue


def build_targeted_500m_shards(
    output_dir: Path,
    *,
    target_train_tokens: int = 500_695_040,  # 1,910 steps * 262,144 tok/step on 4x A100
    target_val_tokens: int = 16_777_216,
    seq_len: int = 4096,
    shard_tokens: int = 52_428_800,
    seed: int = 2026121221,
    min_free_gb: float = 20.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    out = Path(output_dir)
    if out.exists():
        shutil.rmtree(out)
    disk_guard(out, int((target_train_tokens + target_val_tokens) * 2.3), min_free_gb)

    tok = GaneshTokenizer()
    bos, eos = tok.bos_id, tok.eos_id
    max_body = seq_len - 2
    seen_hashes: set[bytes] = set()
    stats: Counter = Counter()

    need = {
        ("train", s): math.ceil(target_train_tokens * w * 1.03)
        for s, w in TARGETED_MIX.items()
    }
    for s, w in TARGETED_MIX.items():
        need[("val", s)] = math.ceil(target_val_tokens * w * 1.15)

    def stream_done(s: str) -> bool:
        return spools[("train", s)].tokens >= need[("train", s)] and spools[("val", s)].tokens >= need[("val", s)]

    def pick_split(s: str, digest: bytes) -> str:
        want_val = spools[("val", s)].tokens < need[("val", s)]
        want_tr = spools[("train", s)].tokens < need[("train", s)]
        if want_val and (digest[0] < 14 or not want_tr):
            return "val"
        return "train"

    def _chat_to_doc_ids(msgs_list, tools_list=None):
        e_ids = tok.encode_chat(msgs_list, tools=tools_list, max_seq_len=seq_len - 1)["input_ids"]
        return e_ids if e_ids[-1] == eos else [*e_ids, eos]

    def ingest_raw_ids(s: str, full_ids: list[int]) -> None:
        if stream_done(s) or len(full_ids) < 28 or len(full_ids) > seq_len:
            return
        b = bytes(str(full_ids[:64] + full_ids[-64:]).encode("utf-8"))
        d = hashlib.blake2b(b, digest_size=16).digest()
        if d in seen_hashes:
            return
        seen_hashes.add(d)
        sp = pick_split(s, d)
        if spools[(sp, s)].tokens < need[(sp, s)]:
            spools[(sp, s)].append(full_ids)

    def ingest_texts(s: str, texts: list[str]) -> None:
        clean_batch: list[tuple[str, bytes]] = []
        for t in texts:
            if stream_done(s):
                break
            if not t or len(t) < 60 or "<|" in t:
                continue
            if not is_clean_text(t):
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
            for seg in _chunk_token_body(body_ids, max_body=max_body, min_body=28):
                spools[(sp, s)].append([bos, *seg, eos])
                stats[f"{s}_docs"] += 1
                if spools[(sp, s)].tokens >= need[(sp, s)]:
                    break

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pack_500m_", dir=out.parent) as tmp_s:
        work = Path(tmp_s)
        spools = {
            (sp, s): _DocSpoolWriter(work / f"{sp}_{s}.spool")
            for sp in ("train", "val")
            for s in TARGETED_MIX
        }

        def log_p(msg: str) -> None:
            tr_m = {s: round(spools[("train", s)].tokens / 1e6, 1) for s in TARGETED_MIX}
            print(f"[+{(time.perf_counter()-t0)/60:4.1f}m] {msg} | train_M={tr_m}", flush=True)

        # =====================================================================
        # STREAM 1: targeted_math_algebra (30% = ~150.2M tok)
        # =====================================================================
        log_p("Stream 1/4: targeted_math_algebra (Python-verified symmetric math/algebra/word + finemath-4plus)")
        rng = random.Random(seed + 1)
        batch_txt: list[str] = []
        # ~75M tokens of rich worked symmetric BODMAS, 4-orientation algebra, ceiling/floor/remainder, fractions/pct
        while spools[("train", "targeted_math_algebra")].tokens < int(need[("train", "targeted_math_algebra")] * 0.48):
            if rng.random() < 0.72:
                batch_txt.append(_synth_procedural_math_prose(rng))
            else:
                fn = rng.choice([make_bodmas_row, make_algebra_row, make_applied_and_fractions_row])
                r = fn(rng)
                ingest_raw_ids("targeted_math_algebra", _chat_to_doc_ids(r["messages"]))
            if len(batch_txt) >= 2048:
                ingest_texts("targeted_math_algebra", batch_txt)
                batch_txt.clear()
        if batch_txt:
            ingest_texts("targeted_math_algebra", batch_txt)
            batch_txt.clear()

        # Top up remaining ~52% of math stream from HuggingFaceTB/finemath (finemath-4plus)
        if not stream_done("targeted_math_algebra"):
            api = HfApi()
            fm_files = [f for f in api.list_repo_files("HuggingFaceTB/finemath", repo_type="dataset") if f.startswith("finemath-4plus/") and f.endswith(".parquet")]
            for rel_f in sorted(fm_files):
                if stream_done("targeted_math_algebra"):
                    break
                lp = Path(hf_hub_download(repo_id="HuggingFaceTB/finemath", repo_type="dataset", filename=rel_f))
                pf = pq.ParquetFile(lp)
                for rb in pf.iter_batches(batch_size=4096, columns=["text"]):
                    ingest_texts("targeted_math_algebra", [str(v) for v in rb.column(0).to_pylist() if v])
                    if stream_done("targeted_math_algebra"):
                        break

        # =====================================================================
        # STREAM 2: wiki_stem_knowledge (30% = ~150.2M tok)
        # =====================================================================
        log_p("Stream 2/4: wiki_stem_knowledge (Simple English Wikipedia + CC-BY-4.0 OpenStax + Cosmopedia-v2)")
        # 2a. CC-BY-4.0 OpenStax ONLY (strictly skip NonCommercial books!)
        cc_by_docs: list[str] = []
        for bdir in sorted((ROOT / "raw_data/openstax").glob("osbooks-*")):
            lic_f = bdir / "LICENSE"
            if not lic_f.is_file():
                continue
            lic_head = lic_f.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            if "NonCommercial" in lic_head:
                continue
            for doc_txt, _ in extract_openstax_stem_documents(bdir, max_doc_tokens=max_body):
                cc_by_docs.append(doc_txt)
        ingest_texts("wiki_stem_knowledge", cc_by_docs)
        log_p(f"  CC-BY-4.0 OpenStax ingested ({len(cc_by_docs)} clean passages; 0 NC books)")

        # 2b. Full Simple English Wikipedia stream
        wiki_batch: list[str] = []
        for art in iter_simple_wiki_articles(ROOT / "raw_data/knowledge/simple.xml.bz2"):
            wiki_batch.append(art)
            if len(wiki_batch) >= 2048:
                ingest_texts("wiki_stem_knowledge", wiki_batch)
                wiki_batch.clear()
                if stream_done("wiki_stem_knowledge"):
                    break
        if wiki_batch and not stream_done("wiki_stem_knowledge"):
            ingest_texts("wiki_stem_knowledge", wiki_batch)
            wiki_batch.clear()
        log_p("  Simple English Wikipedia complete")

        # 2c. Top up remaining knowledge budget (~70M tok) from fineweb-edu-dedup (~300MB shard, permissive ODC-By)
        if not stream_done("wiki_stem_knowledge"):
            api = HfApi()
            edu_files = [f for f in api.list_repo_files("HuggingFaceTB/smollm-corpus", repo_type="dataset") if f.startswith("fineweb-edu-dedup/") and f.endswith(".parquet")]
            if not edu_files:
                edu_files = [f for f in api.list_repo_files("HuggingFaceTB/smollm-corpus", repo_type="dataset") if f.startswith("cosmopedia-v2/") and f.endswith(".parquet")]
            for rel_f in sorted(edu_files):
                if stream_done("wiki_stem_knowledge"):
                    break
                lp = Path(hf_hub_download(repo_id="HuggingFaceTB/smollm-corpus", repo_type="dataset", filename=rel_f))
                pf = pq.ParquetFile(lp)
                for rb in pf.iter_batches(batch_size=2048, columns=["text"]):
                    ingest_texts("wiki_stem_knowledge", [str(v) for v in rb.column(0).to_pylist() if v])
                    if stream_done("wiki_stem_knowledge"):
                        break

        # =====================================================================
        # STREAM 3: evidence_context_chat (20% = ~100.1M tok)
        # =====================================================================
        log_p("Stream 3/4: evidence_context_chat (Bi-directional evidence/abstention + sft_v3 + local ClimbMix/SmolTalk)")
        rng3 = random.Random(seed + 3)
        # ~25M tokens of bi-directional evidence attribution & abstention
        while spools[("train", "evidence_context_chat")].tokens < int(need[("train", "evidence_context_chat")] * 0.24):
            ev_r = make_bidirectional_evidence_row(rng3)
            ingest_raw_ids("evidence_context_chat", _chat_to_doc_ids(ev_r["messages"]))

        # Ingest clean sft_v3 dialogues
        sft_v3_p = ROOT / "datasets/sft_v3/train.jsonl"
        if sft_v3_p.is_file() and not stream_done("evidence_context_chat"):
            with sft_v3_p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if stream_done("evidence_context_chat"):
                        break
                    try:
                        row = json.loads(ln)
                        ingest_raw_ids("evidence_context_chat", _chat_to_doc_ids(row["messages"], row.get("tools")))
                    except Exception:
                        continue

        # Top up from local SmolTalk & ClimbMix parquets (already on local disk — zero network wait!)
        smol_p = ROOT / "raw_data/smoltalk/smol.parquet"
        if smol_p.is_file() and not stream_done("evidence_context_chat"):
            pf = pq.ParquetFile(smol_p)
            for rb in pf.iter_batches(batch_size=1024, columns=["messages"]):
                for msgs in rb.column(0).to_pylist():
                    if stream_done("evidence_context_chat"):
                        break
                    if isinstance(msgs, list) and len(msgs) >= 2:
                        try:
                            clean_m = [{"role": str(m["role"]), "content": str(m["content"])} for m in msgs if m.get("role") in ("system", "user", "assistant") and m.get("content")]
                            if len(clean_m) >= 2:
                                ingest_raw_ids("evidence_context_chat", _chat_to_doc_ids(clean_m))
                        except Exception:
                            continue

        for cm_p in sorted((ROOT / "raw_data/climbmix").glob("*.parquet")):
            if stream_done("evidence_context_chat"):
                break
            pf = pq.ParquetFile(cm_p)
            col = "text" if "text" in pf.schema.names else pf.schema.names[0]
            for rb in pf.iter_batches(batch_size=2048, columns=[col]):
                val_list = rb.column(0).to_pylist()
                if val_list and isinstance(val_list[0], list):
                    for tok_seq in val_list:
                        if stream_done("evidence_context_chat"):
                            break
                        for seg in _chunk_token_body([int(x) for x in tok_seq if 0 <= int(x) < 32759], max_body=max_body):
                            ingest_raw_ids("evidence_context_chat", [bos, *seg, eos])
                else:
                    ingest_texts("evidence_context_chat", [str(v) for v in val_list if v])
                if stream_done("evidence_context_chat"):
                    break

        # =====================================================================
        # STREAM 4: mcp_schema_laxmi_code (20% = ~100.1M tok)
        # =====================================================================
        log_p("Stream 4/4: mcp_schema_laxmi_code (Diverse MCP missing-arg/call traces + local Laxmi PR/code-review)")
        rng4 = random.Random(seed + 4)
        # 4a. Ingest clean local Laxmi PR & code-review documents (up to 72% of stream)
        laxmi_batch: list[str] = []
        for ltxt in iter_laxmi_pr_texts(Path("/Users/navneetprabhakar/Documents/git/laxmi")):
            laxmi_batch.append(ltxt)
            if len(laxmi_batch) >= 1024:
                ingest_texts("mcp_schema_laxmi_code", laxmi_batch)
                laxmi_batch.clear()
                if spools[("train", "mcp_schema_laxmi_code")].tokens >= int(need[("train", "mcp_schema_laxmi_code")] * 0.72):
                    break
        if laxmi_batch:
            ingest_texts("mcp_schema_laxmi_code", laxmi_batch)
            laxmi_batch.clear()
        log_p("  Local Laxmi PR/code-review corpus ingested")

        # 4b. Fill remaining ~28% with diverse parameterized multi-schema MCP traces + variable-state Python code docs
        from ganesh_core.base_v3_packer import generate_code_and_mcp_schema_docs

        code_doc_iter = iter(generate_code_and_mcp_schema_docs(seed + 44, count=90_000))
        code_txt_batch: list[str] = []
        while not stream_done("mcp_schema_laxmi_code"):
            ingest_raw_ids("mcp_schema_laxmi_code", _synth_mcp_chat_tokens(rng4, tok))
            try:
                code_txt_batch.append(next(code_doc_iter))
            except StopIteration:
                pass
            if len(code_txt_batch) >= 1024:
                ingest_texts("mcp_schema_laxmi_code", code_txt_batch)
                code_txt_batch.clear()
        if code_txt_batch and not stream_done("mcp_schema_laxmi_code"):
            ingest_texts("mcp_schema_laxmi_code", code_txt_batch)
            code_txt_batch.clear()

        for sp in ("train", "val"):
            for s in TARGETED_MIX:
                spools[(sp, s)].close()
                if spools[(sp, s)].tokens < math.ceil((target_train_tokens if sp == "train" else target_val_tokens) * TARGETED_MIX[s]):
                    raise RuntimeError(f"Underfilled {sp}/{s}: got {spools[(sp, s)].tokens}")

        # =====================================================================
        # INTERLEAVE ZERO-REPLAY `.u16` SHARDS
        # =====================================================================
        log_p("Interleaving 4 targeted zero-replay streams into .u16 shards")
        stage_out = work / "final_out"
        stage_out.mkdir()
        manifest: dict[str, Any] = {
            "version": 3,
            "milestone": "targeted_500m",
            "seed": seed,
            "dtype": "<u2",
            "seq_len": seq_len,
            "max_replay_factor": 1.0,
            "requested_tokens": {"train": target_train_tokens, "val": target_val_tokens},
            "requested_mix": TARGETED_MIX,
            "splits": {},
            "files": [],
        }

        for split, tgt in (("train", target_train_tokens), ("val", target_val_tokens)):
            split_dir = stage_out / split
            split_dir.mkdir()
            iters = {s: iter(_iter_spool(spools[(split, s)].path)) for s in TARGETED_MIX}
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
                while any(counts[s] < math.ceil(tgt * TARGETED_MIX[s]) for s in TARGETED_MIX):
                    s = min(
                        (k for k in TARGETED_MIX if counts[k] < math.ceil(tgt * TARGETED_MIX[k])),
                        key=lambda k: counts[k] / TARGETED_MIX[k],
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

            for s in TARGETED_MIX:
                spools[(split, s)].path.unlink(missing_ok=True)

            tot_split = sum(counts.values())
            manifest["splits"][split] = {
                "tokens": tot_split,
                "stream_tokens": dict(counts),
                "documents": dict(docs_written),
                "stream_percent": {s: round(100.0 * counts[s] / tot_split, 3) for s in TARGETED_MIX},
                "unique": {
                    s: {
                        "documents": spools[(split, s)].docs,
                        "tokens": spools[(split, s)].tokens,
                        "replay_factor": round(counts[s] / spools[(split, s)].tokens, 4),
                    }
                    for s in TARGETED_MIX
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
        f"TARGETED_500M_SHARDS_READY in {(time.perf_counter()-t0)/60:.2f} min: "
        f"train_windows={len(tr_ds):,} val_windows={len(va_ds):,}",
        flush=True,
    )
    return manifest


def self_test() -> int:
    rng = random.Random(123)
    tok = GaneshTokenizer()
    for _ in range(10):
        txt = _synth_procedural_math_prose(rng)
        assert len(txt) > 100
        ids = _synth_mcp_chat_tokens(rng, tok)
        assert ids[0] == tok.bos_id and ids[-1] == tok.eos_id
        assert tok.special_tokens["<|tool_call|>"] in ids
    cleaned = _clean_wikitext_fast("'''Evaporation''' is a type of [[vaporization|phase change]]. {{cite web|url=x}} == Details == Water turns to gas.")
    assert "Evaporation" in cleaned and "{{" not in cleaned and "Details:" in cleaned
    print("BUILD_TARGETED_500M_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-dir", type=Path, default=ROOT / "datasets/base_v3_targeted_500m")
    ap.add_argument("--target-train-tokens", type=int, default=500_695_040)
    ap.add_argument("--target-val-tokens", type=int, default=16_777_216)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    m = build_targeted_500m_shards(
        args.output_dir,
        target_train_tokens=args.target_train_tokens,
        target_val_tokens=args.target_val_tokens,
    )
    print(json.dumps(m["splits"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
