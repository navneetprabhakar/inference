"""Fast, disk-frugal streaming `+2.045B`-token zero-replay 4-stream `.u16` shard builder (`ganesh_core/stream_v3_2b_shards.py`).

Streams permissive Hugging Face parquet shards one file at a time (unlinking each temporary parquet shard
immediately after Rust multi-threaded BPE batch tokenization), enforces global 128-bit deduplication,
strict `DIRTY_RE` contamination filtering, `<|bos|>...<|eos|>` whole-document boundaries (`<= 4096` tokens),
and `replay_factor <= 1.0` across all 4 streams:
  - `math_bodmas`    (28%): Verified BODMAS/bracket/linear-algebra derivations + `HuggingFaceTB/finemath` (`finemath-4plus`)
  - `stem_teaching`  (27%): Equation/code/table-preserved `OpenStax` + `Cosmopedia-v2` + `FineWeb-Edu`
  - `dialogue_state` (23%): Audited `sft_v3` + long Socratic/state dialogues + `SmolTalk` + `UltraChat-200k`
  - `code_schema`    (22%): Variable-overwrite Python & unseen MCP traces + `glaive-function-calling-v2` + permissive `codeparrot-clean` / `github-code-clean`
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import tempfile
import time
from typing import Any, Iterable

from huggingface_hub import HfApi, hf_hub_download
import numpy as np
import pyarrow.parquet as pq

from ganesh_core import data_audit
from ganesh_core.base_v3_packer import (
    V3_MIX,
    disk_guard,
    extract_openstax_stem_documents,
    generate_code_and_mcp_schema_docs,
    generate_long_socratic_and_state_dialogues,
    generate_math_bodmas_derivations,
    is_clean_text,
    text_digest,
)
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]
PERMISSIVE_LICENSES = frozenset(
    {"mit", "apache-2.0", "bsd-3-clause", "bsd-2-clause", "isc", "cc0-1.0", "unlicense", "0bsd", "zlib", "odc-by"}
)
ALLOWED_CODE_EXTS = (".py", ".ts", ".tsx", ".js", ".json", ".sql", ".md", ".toml", ".yaml")


class _DocSpoolWriter:
    """Append-only length-prefixed `<|bos|>...<|eos|>` uint16 record spool (`<H` len + `<u2` payload)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = path.open("wb")
        self.docs = 0
        self.tokens = 0

    def append(self, ids: list[int]) -> None:
        n = len(ids)
        arr = np.asarray(ids, dtype="<u2")
        self.fh.write(struct.pack("<H", n))
        self.fh.write(arr.tobytes())
        self.docs += 1
        self.tokens += n

    def close(self) -> None:
        self.fh.close()


def _iter_spool(path: Path) -> Iterable[bytes]:
    with path.open("rb") as fh:
        while True:
            hdr = fh.read(2)
            if not hdr:
                break
            (n,) = struct.unpack("<H", hdr)
            payload = fh.read(n * 2)
            if len(payload) == n * 2:
                yield payload


def _chunk_token_body(body_ids: list[int], max_body: int = 3960, min_body: int = 24) -> list[list[int]]:
    """Split oversized prose/code documents into clean non-overlapping windows rather than discarding long textbooks/code."""
    if len(body_ids) < min_body:
        return []
    if len(body_ids) <= max_body:
        return [body_ids]
    out = []
    for start in range(0, len(body_ids), max_body):
        seg = body_ids[start : start + max_body]
        if len(seg) >= 64:
            out.append(seg)
    return out


def _convert_glaive_row(system_txt: str, chat_txt: str) -> dict[str, Any] | None:
    """Convert a `glaive-function-calling-v2` row into native Ganesh `{"tools": [...], "messages": [...]}` format."""
    if not chat_txt or "USER:" not in chat_txt or "ASSISTANT:" not in chat_txt:
        return None
    clean_chat = chat_txt.replace("<|endoftext|>", "").strip()
    tools: list[dict[str, Any]] = []
    if system_txt and "{" in system_txt:
        # Extract JSON schema objects from system block
        dec = json.JSONDecoder()
        pos = 0
        while pos < len(system_txt):
            brace = system_txt.find("{", pos)
            if brace < 0:
                break
            try:
                obj, end = dec.raw_decode(system_txt, brace)
                if isinstance(obj, dict) and "name" in obj:
                    tools.append(
                        {
                            "name": str(obj["name"]),
                            "description": str(obj.get("description", "")),
                            "inputSchema": obj.get("parameters") or obj.get("inputSchema") or {"type": "object"},
                        }
                    )
                pos = end
            except json.JSONDecodeError:
                pos = brace + 1

    parts = re.split(r"\b(USER|ASSISTANT|FUNCTION RESPONSE):\s*", clean_chat)
    if len(parts) < 5:
        return None
    messages: list[dict[str, Any]] = []
    idx = 1
    last_tool_name = tools[0]["name"] if tools else "tool"
    while idx + 1 < len(parts):
        role_tag, body = parts[idx].strip(), parts[idx + 1].strip()
        idx += 2
        if not body:
            continue
        if role_tag == "USER":
            messages.append({"role": "user", "content": body})
        elif role_tag == "ASSISTANT":
            if "<functioncall>" in body:
                fc_raw = body.split("<functioncall>", 1)[1].strip()
                # Glaive often single-quotes stringified JSON arguments: `'{"k": "v"}'`
                fc_norm = re.sub(r'"arguments"\s*:\s*\'(\{.*?\})\'', r'"arguments": \1', fc_raw, flags=re.S)
                try:
                    fc_obj = json.loads(fc_norm)
                except Exception:
                    return None
                if not isinstance(fc_obj, dict) or "name" not in fc_obj:
                    return None
                args = fc_obj.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        return None
                if not isinstance(args, dict):
                    return None
                last_tool_name = str(fc_obj["name"])
                messages.append({"role": "assistant", "content": "", "tool_call": {"name": last_tool_name, "arguments": args}})
            else:
                messages.append({"role": "assistant", "content": body})
        elif role_tag == "FUNCTION RESPONSE":
            messages.append({"role": "tool", "name": last_tool_name, "content": body})

    if len(messages) < 2 or messages[-1]["role"] != "assistant":
        return None
    if messages[-1].get("tool_call") is not None:
        return None
    return {"tools": tools or None, "messages": messages}


def build_streaming_2b_shards(
    output_dir: str | Path = ROOT / "datasets/base_v3_2b",
    *,
    raw_dir: str | Path = ROOT / "raw_data",
    sft_dir: str | Path = ROOT / "datasets/sft_v3",
    target_train_tokens: int = 2_044_723_200,  # Exact 7,800 global steps at 262,144 tok/step
    target_val_tokens: int = 32_768_000,
    shard_tokens: int = 52_428_800,  # ~100 MiB per .u16 shard
    seq_len: int = 4096,
    min_free_gb: float = 20.0,
    seed: int = 42,
) -> dict[str, Any]:
    out = Path(output_dir)
    if out.exists():
        raise FileExistsError(f"Refusing to overwrite {out}")
    total_target = target_train_tokens + target_val_tokens
    disk_guard(out.parent if out.parent.exists() else ROOT, int(total_target * 2.5), min_free_gb)
    out.parent.mkdir(parents=True, exist_ok=True)

    tok = GaneshTokenizer()
    bos_id, eos_id = tok.bos_id, tok.eos_id
    api = HfApi()
    stats: Counter = Counter()
    seen_hashes: set[bytes] = set()
    t0 = time.perf_counter()

    # Exact per-stream token targets (+1% cushion in spools so round-robin interleaving never underflows)
    need_train = {s: math.ceil(target_train_tokens * share * 1.01) for s, share in V3_MIX.items()}
    need_val = {s: math.ceil(target_val_tokens * share * 1.03) for s, share in V3_MIX.items()}
    val_mod = max(15, min(250, round(1000 * target_val_tokens / total_target)))  # ~16 per 1000

    with tempfile.TemporaryDirectory(prefix=".v3_2b_work_", dir=out.parent) as tmp_str:
        work = Path(tmp_str)
        spool_dir = work / "spools"
        hf_tmp = work / "hf_cache"
        spool_dir.mkdir()
        hf_tmp.mkdir()

        spools: dict[tuple[str, str], _DocSpoolWriter] = {
            (split, stream): _DocSpoolWriter(spool_dir / f"{split}_{stream}.spool")
            for split in ("train", "val")
            for stream in V3_MIX
        }

        def stream_done(stream: str) -> bool:
            return (
                spools[("train", stream)].tokens >= need_train[stream]
                and spools[("val", stream)].tokens >= need_val[stream]
            )

        def pick_split(stream: str, group_text: str) -> str | None:
            tr_full = spools[("train", stream)].tokens >= need_train[stream]
            va_full = spools[("val", stream)].tokens >= need_val[stream]
            if tr_full and va_full:
                return None
            h_val = int(hashlib.blake2b(f"{seed}:{group_text[:256]}".encode("utf-8"), digest_size=4).hexdigest(), 16)
            want_val = (h_val % 1000) < val_mod
            if want_val and not va_full:
                return "val"
            if not want_val and not tr_full:
                return "train"
            return "val" if not va_full else "train"

        def admit_prose_batch(stream: str, texts: list[str], source: str) -> None:
            if not texts or stream_done(stream):
                return
            clean_texts = [t.strip() for t in texts if isinstance(t, str) and len(t) >= 80 and is_clean_text(t)]
            stats["rejected:dirty_or_short"] += len(texts) - len(clean_texts)
            if not clean_texts:
                return
            encoded_batch = tok.enc.encode_ordinary_batch(clean_texts, num_threads=8)
            for raw_txt, body in zip(clean_texts, encoded_batch):
                if stream_done(stream):
                    break
                split = pick_split(stream, raw_txt)
                if split is None:
                    break
                for seg in _chunk_token_body(body, max_body=seq_len - 2):
                    full_ids = [bos_id] + seg + [eos_id]
                    digest = hashlib.blake2b(np.asarray(full_ids, dtype="<u2").tobytes(), digest_size=12).digest()
                    if digest in seen_hashes:
                        stats["duplicates"] += 1
                        continue
                    seen_hashes.add(digest)
                    spools[(split, stream)].append(full_ids)
                    stats[f"accepted:{stream}:{source}"] += 1

        def admit_chat_row(stream: str, row: dict[str, Any], source: str) -> None:
            if stream_done(stream):
                return
            msgs = row.get("messages")
            if not isinstance(msgs, list) or len(msgs) < 2:
                return
            norm_msgs = []
            for m in msgs:
                if not isinstance(m, dict):
                    return
                role = {"human": "user", "prompter": "user", "gpt": "assistant", "bot": "assistant"}.get(
                    m.get("role"), m.get("role")
                )
                if role not in ("system", "user", "assistant", "tool"):
                    return
                nm = dict(m)
                nm["role"] = role
                if "content" not in nm or nm["content"] is None:
                    nm["content"] = str(nm.get("text") or "")
                norm_msgs.append(nm)
            if norm_msgs[-1]["role"] != "assistant" or not any(m["role"] == "user" for m in norm_msgs):
                return
            cand = {"messages": norm_msgs, "tools": row.get("tools")}
            txt = data_audit._text(cand)
            if not is_clean_text(txt):
                stats["rejected:chat_dirty"] += 1
                return
            try:
                enc = tok.encode_chat(norm_msgs, tools=cand["tools"])
            except Exception:
                stats["rejected:chat_encode"] += 1
                return
            ids = enc["input_ids"]
            if ids[-1] != eos_id:
                ids = ids + [eos_id]
            if len(ids) < 20 or len(ids) > seq_len:
                stats["rejected:chat_len"] += 1
                return
            digest = hashlib.blake2b(np.asarray(ids, dtype="<u2").tobytes(), digest_size=12).digest()
            if digest in seen_hashes:
                stats["duplicates"] += 1
                return
            first_u = next((str(m.get("content", "")) for m in norm_msgs if m["role"] == "user"), txt[:200])
            split = pick_split(stream, first_u)
            if split is None:
                return
            seen_hashes.add(digest)
            spools[(split, stream)].append(ids)
            stats[f"accepted:{stream}:{source}"] += 1

        def download_and_stream_parquet(
            repo_id: str,
            filename: str,
            *,
            revision: str | None = None,
            batch_size: int = 1024,
        ) -> Iterable[list[dict[str, Any]]]:
            disk_guard(work, 4 * (1024**3), min_free_gb)
            local_pq = Path(
                hf_hub_download(
                    repo_id=repo_id,
                    filename=filename,
                    repo_type="dataset",
                    revision=revision,
                    local_dir=hf_tmp / repo_id.replace("/", "__"),
                )
            )
            try:
                pf = pq.ParquetFile(local_pq)
                for batch in pf.iter_batches(batch_size=batch_size):
                    yield batch.to_pylist()
            finally:
                local_pq.unlink(missing_ok=True)

        def log_progress(label: str) -> None:
            tr_str = ", ".join(
                f"{s}={spools[('train', s)].tokens/1e6:.1f}M/{need_train[s]/1e6:.1f}M" for s in V3_MIX
            )
            print(f"[{time.perf_counter()-t0:6.1f}s] {label} | train: {tr_str}", flush=True)

        # =====================================================================
        # STREAM 1: math_bodmas (28% = ~573M train + ~9M val)
        # =====================================================================
        log_progress("Starting Stream 1 (math_bodmas)")
        synth_math = list(generate_math_bodmas_derivations(seed, count=150_000))
        for b_start in range(0, len(synth_math), 4096):
            admit_prose_batch("math_bodmas", synth_math[b_start : b_start + 4096], "synth_bodmas_algebra")
        del synth_math
        log_progress("math_bodmas local derivations packed")

        finemath_files = sorted(
            f for f in api.list_repo_files("HuggingFaceTB/finemath", repo_type="dataset")
            if f.startswith("finemath-4plus/train-") and f.endswith(".parquet")
        )
        for fm_file in finemath_files:
            if stream_done("math_bodmas"):
                break
            for rows in download_and_stream_parquet("HuggingFaceTB/finemath", fm_file, batch_size=2048):
                if stream_done("math_bodmas"):
                    break
                admit_prose_batch("math_bodmas", [r.get("text", "") for r in rows], "finemath_4plus")
            log_progress(f"math_bodmas after {Path(fm_file).name}")

        # =====================================================================
        # STREAM 2: stem_teaching (27% = ~552M train + ~8.6M val)
        # =====================================================================
        log_progress("Starting Stream 2 (stem_teaching)")
        raw_root = Path(raw_dir)
        os_texts, py_os_texts = [], []
        for doc, src in extract_openstax_stem_documents(raw_root / "openstax", tok):
            if "python-programming" in src and "```" in doc:
                py_os_texts.append(doc)
            else:
                os_texts.append(doc)
        admit_prose_batch("stem_teaching", os_texts, "openstax_eq_preserved")
        admit_prose_batch("code_schema", py_os_texts, "openstax_python")
        del os_texts, py_os_texts

        for cm_pq in sorted((raw_root / "climbmix").glob("*.parquet")):
            if stream_done("stem_teaching"):
                break
            pf = pq.ParquetFile(cm_pq)
            for batch in pf.iter_batches(batch_size=2048):
                admit_prose_batch("stem_teaching", [r.get("text", "") for r in batch.to_pylist()], "local_climbmix")
        log_progress("stem_teaching local openstax+climbmix packed")

        smollm_files = api.list_repo_files("HuggingFaceTB/smollm-corpus", repo_type="dataset")
        cosmo_files = sorted(f for f in smollm_files if f.startswith("cosmopedia-v2/train-") and f.endswith(".parquet"))
        fwedu_files = sorted(f for f in smollm_files if f.startswith("fineweb-edu-dedup/train-") and f.endswith(".parquet"))
        interleaved_stem = []
        for idx_s in range(max(len(cosmo_files), len(fwedu_files))):
            if idx_s < len(cosmo_files):
                interleaved_stem.append(("cosmopedia_v2", cosmo_files[idx_s]))
            if idx_s < len(fwedu_files):
                interleaved_stem.append(("fineweb_edu", fwedu_files[idx_s]))
        for tag_s, sf_path in interleaved_stem:
            if stream_done("stem_teaching"):
                break
            for rows in download_and_stream_parquet("HuggingFaceTB/smollm-corpus", sf_path, batch_size=2048):
                if stream_done("stem_teaching"):
                    break
                admit_prose_batch("stem_teaching", [r.get("text", "") for r in rows], tag_s)
            log_progress(f"stem_teaching after {tag_s}:{Path(sf_path).name}")

        # =====================================================================
        # STREAM 3: dialogue_state (23% = ~470M train + ~7.4M val)
        # =====================================================================
        log_progress("Starting Stream 3 (dialogue_state)")
        sft_train_path = Path(sft_dir) / "train.jsonl"
        if sft_train_path.is_file():
            with sft_train_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        admit_chat_row("dialogue_state", json.loads(line), "sft_v3")
        for row in generate_long_socratic_and_state_dialogues(seed, count=35_000):
            admit_chat_row("dialogue_state", row, "synth_socratic_state")
        if (raw_root / "smoltalk/smol.parquet").is_file():
            pf = pq.ParquetFile(raw_root / "smoltalk/smol.parquet")
            for batch in pf.iter_batches(batch_size=1024):
                for r in batch.to_pylist():
                    admit_chat_row("dialogue_state", r, "local_smoltalk")
        log_progress("dialogue_state local sft_v3+smoltalk packed")

        uc_files = sorted(
            f for f in api.list_repo_files("HuggingFaceH4/ultrachat_200k", repo_type="dataset")
            if "train_sft" in f and f.endswith(".parquet")
        )
        for ucf in uc_files:
            if stream_done("dialogue_state"):
                break
            for rows in download_and_stream_parquet("HuggingFaceH4/ultrachat_200k", ucf, batch_size=1024):
                if stream_done("dialogue_state"):
                    break
                for r in rows:
                    admit_chat_row("dialogue_state", r, "ultrachat_200k")
            log_progress(f"dialogue_state after {Path(ucf).name}")

        st_files = sorted(
            f for f in api.list_repo_files("HuggingFaceTB/smoltalk", repo_type="dataset")
            if f.startswith("data/all/train-") and f.endswith(".parquet")
        )
        for stf in st_files:
            if stream_done("dialogue_state"):
                break
            for rows in download_and_stream_parquet("HuggingFaceTB/smoltalk", stf, batch_size=1024):
                if stream_done("dialogue_state"):
                    break
                for r in rows:
                    admit_chat_row("dialogue_state", r, "hf_smoltalk")
            log_progress(f"dialogue_state after {Path(stf).name}")

        # =====================================================================
        # STREAM 4: code_schema (22% = ~450M train + ~7.1M val)
        # =====================================================================
        log_progress("Starting Stream 4 (code_schema)")
        code_prose_buf: list[str] = []
        for item in generate_code_and_mcp_schema_docs(seed, count=65_000):
            if isinstance(item, dict):
                admit_chat_row("code_schema", item, "synth_mcp_schema")
            else:
                code_prose_buf.append(item)
                if len(code_prose_buf) >= 2048:
                    admit_prose_batch("code_schema", code_prose_buf, "synth_state_code")
                    code_prose_buf.clear()
        if code_prose_buf:
            admit_prose_batch("code_schema", code_prose_buf, "synth_state_code")
            code_prose_buf.clear()
        log_progress("code_schema local state+MCP traces packed")

        # Stream glaive-function-calling-v2 (Apache-2.0 JSON Schema multi-turn tool calls, clarifications & abstentions)
        for rows in download_and_stream_parquet(
            "glaiveai/glaive-function-calling-v2",
            "default/train/0000.parquet",
            revision="refs/convert/parquet",
            batch_size=1024,
        ):
            if stream_done("code_schema"):
                break
            for r in rows:
                conv = _convert_glaive_row(str(r.get("system") or ""), str(r.get("chat") or ""))
                if conv is not None:
                    admit_chat_row("code_schema", conv, "glaive_fc_v2")
        log_progress("code_schema after glaive-function-calling-v2")

        # Stream permissive Python from codeparrot/codeparrot-clean
        cp_files = sorted(
            f for f in api.list_repo_files("codeparrot/codeparrot-clean", repo_type="dataset", revision="refs/convert/parquet")
            if f.endswith(".parquet")
        )
        for cpf in cp_files:
            if stream_done("code_schema"):
                break
            for rows in download_and_stream_parquet(
                "codeparrot/codeparrot-clean", cpf, revision="refs/convert/parquet", batch_size=1024
            ):
                if stream_done("code_schema"):
                    break
                batch_code = []
                for r in rows:
                    if r.get("autogenerated"):
                        continue
                    lic = str(r.get("license") or "").strip().lower()
                    if lic and lic not in PERMISSIVE_LICENSES:
                        continue
                    content = r.get("content")
                    if isinstance(content, str) and 120 <= len(content) <= 40_000:
                        path_hint = str(r.get("path") or "module.py")
                        batch_code.append(f"# File: {path_hint}\n{content}")
                admit_prose_batch("code_schema", batch_code, "codeparrot_permissive")
            log_progress(f"code_schema after codeparrot:{Path(cpf).name}")

        # Fallback additional permissive Python/TS/JSON/SQL from codeparrot/github-code-clean if needed
        if not stream_done("code_schema"):
            gh_files = sorted(
                f for f in api.list_repo_files("codeparrot/github-code-clean", repo_type="dataset")
                if f.startswith("data/train-") and f.endswith(".parquet")
            )
            for ghf in gh_files:
                if stream_done("code_schema"):
                    break
                for rows in download_and_stream_parquet("codeparrot/github-code-clean", ghf, batch_size=1024):
                    if stream_done("code_schema"):
                        break
                    batch_code = []
                    for r in rows:
                        lic = str(r.get("license") or "").strip().lower()
                        if lic not in PERMISSIVE_LICENSES:
                            continue
                        p_str = str(r.get("path") or "").lower()
                        if p_str and not p_str.endswith(ALLOWED_CODE_EXTS):
                            continue
                        code_txt = r.get("code") or r.get("content")
                        if isinstance(code_txt, str) and 120 <= len(code_txt) <= 40_000:
                            batch_code.append(f"# File: {r.get('path', 'code')}\n{code_txt}")
                    admit_prose_batch("code_schema", batch_code, "github_code_permissive")
                log_progress(f"code_schema after github-code:{Path(ghf).name}")

        for sp in spools.values():
            sp.close()

        # Verify strict zero-replay (`replay_factor <= 1.0`) across every split & stream before writing final shards!
        for split, tgt in (("train", target_train_tokens), ("val", target_val_tokens)):
            for s, share in V3_MIX.items():
                avail = spools[(split, s)].tokens
                req = math.ceil(tgt * share)
                if avail < req:
                    raise RuntimeError(
                        f"Zero-replay violation on {split}/{s}: collected {avail} unique tokens < required {req}"
                    )

        # =====================================================================
        # PHASE 2: Proportional Interleaving into Final `.u16` Shards
        # =====================================================================
        log_progress("Interleaving 4 zero-replay streams into final .u16 shards")
        stage_out = work / "final_out"
        stage_out.mkdir()
        manifest: dict[str, Any] = {
            "version": 3,
            "milestone": "2b",
            "seed": seed,
            "dtype": "<u2",
            "seq_len": seq_len,
            "max_replay_factor": 1.0,
            "requested_tokens": {"train": target_train_tokens, "val": target_val_tokens},
            "requested_mix": V3_MIX,
            "splits": {},
            "files": [],
            "audit": dict(sorted(stats.items())),
        }

        for split, tgt in (("train", target_train_tokens), ("val", target_val_tokens)):
            split_dir = stage_out / split
            split_dir.mkdir()
            iters = {s: iter(_iter_spool(spools[(split, s)].path)) for s in V3_MIX}
            counts: Counter = Counter()
            docs_written: Counter = Counter()
            shard_idx, shard_toks, handle, hasher = 0, 0, None, None

            def close_out_shard() -> None:
                nonlocal handle
                if handle is not None:
                    handle.close()
                    handle = None
                    manifest["files"].append(
                        {
                            "path": f"{split}/{split}_{shard_idx:05d}.u16",
                            "tokens": shard_toks,
                            "bytes": shard_toks * 2,
                            "sha256": hasher.hexdigest(),  # type: ignore[union-attr]
                        }
                    )

            try:
                while any(counts[s] < math.ceil(tgt * V3_MIX[s]) for s in V3_MIX):
                    stream = min(
                        (s for s in V3_MIX if counts[s] < math.ceil(tgt * V3_MIX[s])),
                        key=lambda s: counts[s] / V3_MIX[s],
                    )
                    blob = next(iters[stream])
                    n_t = len(blob) // 2
                    if handle is None or shard_toks + n_t > shard_tokens:
                        if handle is not None:
                            close_out_shard()
                            shard_idx += 1
                        shard_toks = 0
                        hasher = hashlib.sha256()
                        handle = (split_dir / f"{split}_{shard_idx:05d}.u16").open("wb")
                    disk_guard(work, len(blob) + 65536, min_free_gb)
                    handle.write(blob)
                    hasher.update(blob)  # type: ignore[union-attr]
                    shard_toks += n_t
                    counts[stream] += n_t
                    docs_written[stream] += 1
            finally:
                close_out_shard()

            # Unlink spools immediately to reclaim temporary disk
            for s in V3_MIX:
                spools[(split, s)].path.unlink(missing_ok=True)

            tot_split = sum(counts.values())
            manifest["splits"][split] = {
                "tokens": tot_split,
                "stream_tokens": dict(counts),
                "documents": dict(docs_written),
                "stream_percent": {s: round(100.0 * counts[s] / tot_split, 3) for s in V3_MIX},
                "unique": {
                    s: {
                        "documents": spools[(split, s)].docs,
                        "tokens": spools[(split, s)].tokens,
                        "replay_factor": round(counts[s] / spools[(split, s)].tokens, 4),
                    }
                    for s in V3_MIX
                },
            }

        (stage_out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        stage_out.rename(out)

    # Verify PretrainShardDataset loads train & val with intra-doc isolation
    from ganesh_core.trainer import PretrainShardDataset

    tr_ds = PretrainShardDataset(out / "train", seq_len)
    va_ds = PretrainShardDataset(out / "val", seq_len)
    _ = tr_ds[0], va_ds[0]
    print(
        f"BASE_V3_2B_SHARDS_READY in {(time.perf_counter()-t0)/60:.2f} min: "
        f"train_windows={len(tr_ds):,} val_windows={len(va_ds):,}",
        flush=True,
    )
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-dir", type=Path, default=ROOT / "datasets/base_v3_2b")
    ap.add_argument("--target-train-tokens", type=int, default=2_044_723_200)
    ap.add_argument("--target-val-tokens", type=int, default=32_768_000)
    ap.add_argument("--shard-tokens", type=int, default=52_428_800)
    args = ap.parse_args()
    manifest = build_streaming_2b_shards(
        args.output_dir,
        target_train_tokens=args.target_train_tokens,
        target_val_tokens=args.target_val_tokens,
        shard_tokens=args.shard_tokens,
    )
    print(json.dumps(manifest["splits"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
