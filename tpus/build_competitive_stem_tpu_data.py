"""Build Decontaminated Competitive STEM TPU Pretrain (.u16) + Dual-Mode SFT (.sft.u16) Shards.

Combines locally cached open-source NCERT, NEET, IIT-JEE, MedMCQA-Mixtral-CoT, Camel-AI
(Physics/Chemistry/Biology), SciQ, and OpenMathInstruct-2 with the 24.11M Python-verified
`gpt-6.3-astra` dataset under the 1,216,065-entry `13`-gram + `<13`-word banlist (holding out
`JEEBench`, `NEET 2025/2026`, `MATH-500`, `GSM8K`, and `MMLU`).

Outputs:
1. `datasets/tpu_comp_stem_pretrain_v1/` (`*.u16`, `seq_len=4096`, `<|bos|>`-isolated, `0%` chat tags)
2. `datasets/tpu_comp_stem_sft_v1/` (`*.sft.u16`, `seq_len=4096`, exact `-100` prompt masking,
   problem-grouped `train`/`val` with `0` cross-split prompt overlap, balanced `CoT` + `TIR` +
   explicit qualitative MCQ `0`-tool-call abstention).
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import html
import json
from pathlib import Path
import random
import re
import shutil
import time
import zipfile
from typing import Any, Iterator

from huggingface_hub import hf_hub_download
import numpy as np
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard, is_clean_text
from ganesh_core.build_ganesh_stem_dual_sft import COT_SYS_PROMPT
from ganesh_core.build_ganesh_stem_sft import STEM_SYS_PROMPT, audit_sft_row
from ganesh_core.build_stem_recall_local import is_decontaminated
from ganesh_core.codex_astra_stem_factory import build_extended_exam_banlist
from ganesh_core.stem_verifier import PYTHON_STEM_TOOL
from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX
from tpus.data import SFT_IGNORE_U16

ROOT = Path(__file__).resolve().parents[1]
BOS_ID = 32759
PAD_ID = 32767
_TAG_RE = re.compile(r"<[^>]+>")


def clean_html_text(text: str) -> str:
    s = html.unescape(str(text or ""))
    s = _TAG_RE.sub(" ", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def norm_prompt_key(text: str) -> str:
    s = str(text or "").lower()
    s = s.replace("put only your final answer inside \\boxed{}.", "")
    s = s.replace("put only the final answer in \\boxed{}.", "")
    s = s.replace("put only the correct letter in \\boxed{}.", "")
    return " ".join(re.findall(r"[a-z0-9]+", s))


def _load_manifest_files() -> dict[str, list[Path]]:
    man_path = ROOT / "datasets/codex_astra_stem_bulk_v1/open_stem_exams_manifest.json"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    by_repo: dict[str, list[Path]] = {}
    for it in man["items"]:
        p = Path(hf_hub_download(repo_id=it["repo"], repo_type="dataset", filename=it["file"], local_files_only=True))
        by_repo.setdefault(it["repo"], []).append(p)
    return by_repo


def iter_open_stem_items(by_repo: dict[str, list[Path]], rng: random.Random) -> Iterator[dict[str, Any]]:
    """Yield normalized STEM records from all cached open-source Indian/Competitive corpora."""
    # 1. IIT-JEE Mains (text-only Q&A with explanations)
    for p in by_repo.get("ruh-ai/grafite-jee-mains-qna-no-img", []):
        t = pq.read_table(p)
        for i in range(t.num_rows):
            q = clean_html_text(t["question"][i].as_py())
            exp = clean_html_text(t["explanation"][i].as_py())
            sol = clean_html_text(t["solution"][i].as_py())
            subj = str(t["subject"][i].as_py() or "STEM").title()
            opts_raw = t["options"][i].as_py()
            corr_raw = str(t["correct_option"][i].as_py() or "")
            ans = clean_html_text(t["answer"][i].as_py())
            if not q or len(q) < 15:
                continue
            opts_lines = []
            try:
                opts_list = json.loads(opts_raw) if isinstance(opts_raw, str) else []
                for o in opts_list:
                    if isinstance(o, dict) and o.get("identifier") and o.get("content"):
                        opts_lines.append(f"({o['identifier']}) {clean_html_text(o['content'])}")
            except Exception:
                opts_list = []
            final_box = ""
            m_l = re.search(r"([A-D])", corr_raw)
            if opts_lines and m_l:
                final_box = m_l.group(1)
                q_full = f"{q}\n" + "\n".join(opts_lines) + "\nPut ONLY the correct letter in \\boxed{}."
                kind = "jee_mcq"
            elif ans and ans.lower() != "none":
                final_box = ans
                q_full = f"{q}\nPut ONLY your final answer inside \\boxed{{}}."
                kind = "jee_num"
            else:
                continue
            reasoning = exp if len(exp) >= 25 else sol
            if len(reasoning) < 20:
                continue
            yield {
                "source": "jee_mains",
                "subject": subj,
                "kind": kind,
                "question": q_full,
                "reasoning": reasoning,
                "final_box": final_box,
                "qualitative": kind == "jee_mcq" and subj.lower() == "chemistry",
            }

    # 2. NCERT K-12 Math (train- splits only)
    for p in by_repo.get("AshwinKM2005/NcertK12Math-LBT", []):
        t = pq.read_table(p)
        for i in range(t.num_rows):
            q = clean_html_text(t["question"][i].as_py())
            rea = clean_html_text(t["answer_reasoning"][i].as_py())
            fa = clean_html_text(t["final_answer"][i].as_py())
            if len(q) < 15 or len(rea) < 25:
                continue
            ans_txt = rea if "\\boxed{" in rea else f"{rea}\nTherefore, the answer is {fa if '\\boxed{' in fa else f'\\\\boxed{{{fa}}}'}"
            yield {
                "source": "ncert_k12_math",
                "subject": "Mathematics",
                "kind": "ncert_math",
                "question": f"{q}\nPut ONLY your final answer inside \\boxed{{}}.",
                "reasoning": ans_txt,
                "final_box": "",
                "qualitative": False,
            }

    # 3. SciQ grounded science MCQs
    for p in by_repo.get("allenai/sciq", []):
        t = pq.read_table(p)
        for i in range(t.num_rows):
            q = clean_html_text(t["question"][i].as_py())
            sup = clean_html_text(t["support"][i].as_py())
            corr = clean_html_text(t["correct_answer"][i].as_py())
            dists = [clean_html_text(t[f"distractor{k}"][i].as_py()) for k in (1, 2, 3)]
            if not q or not corr or any(not d for d in dists) or len(sup) < 30:
                continue
            choices = [corr] + dists
            rng.shuffle(choices)
            gi = choices.index(corr)
            gl = "ABCD"[gi]
            opts = "\n".join(f"({'ABCD'[j]}) {c}" for j, c in enumerate(choices))
            yield {
                "source": "sciq",
                "subject": "Science",
                "kind": "qual_mcq",
                "question": f"Question: {q}\n{opts}\nPut ONLY the correct letter in \\boxed{{}}.",
                "reasoning": f"{sup}\nTherefore, the correct option is ({gl}) {corr}. \\boxed{{{gl}}}",
                "final_box": gl,
                "qualitative": True,
            }

    # 4. Camel-AI Physics / Chemistry / Biology (60,000 derivations)
    for subj, repo in (("Physics", "camel-ai/physics"), ("Chemistry", "camel-ai/chemistry"), ("Biology", "camel-ai/biology")):
        for p in by_repo.get(repo, []):
            with zipfile.ZipFile(p) as zf:
                names = sorted(n for n in zf.namelist() if n.endswith(".json"))
                for name in names:
                    try:
                        obj = json.loads(zf.read(name).decode("utf-8"))
                    except Exception:
                        continue
                    q = clean_html_text(obj.get("message_1", ""))
                    a = clean_html_text(obj.get("message_2", ""))
                    if len(q) < 20 or len(a) < 60:
                        continue
                    yield {
                        "source": f"camel_{subj.lower()}",
                        "subject": subj,
                        "kind": "camel_deriv",
                        "question": q,
                        "reasoning": a,
                        "final_box": "",
                        "qualitative": subj == "Biology",
                    }

    # 5. MedMCQA-Mixtral-CoT (NEET / Medical Biology & Chem CoT)
    for p in by_repo.get("HPAI-BSC/MedMCQA-Mixtral-CoT", []):
        raw = json.loads(p.read_text(encoding="utf-8"))
        for obj in raw:
            q = clean_html_text(obj.get("question", ""))
            r = clean_html_text(obj.get("response", ""))
            if len(q) < 25 or len(r) < 50:
                continue
            yield {
                "source": "medmcqa_cot",
                "subject": "NEET Biology/Medicine",
                "kind": "qual_mcq",
                "question": q,
                "reasoning": r,
                "final_box": "",
                "qualitative": True,
            }

    # 6. NCERT Chapter-Mapped Filtered Exercises (`verdict == 'true'`)
    for p in by_repo.get("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", []):
        t = pq.read_table(p, columns=["question", "answer", "ncert_chapter_name", "DeepSeek-R1-Distill-Qwen-7B_verdict"])
        for i in range(t.num_rows):
            if str(t["DeepSeek-R1-Distill-Qwen-7B_verdict"][i].as_py()).lower() != "true":
                continue
            q = clean_html_text(t["question"][i].as_py())
            a = clean_html_text(t["answer"][i].as_py())
            chap = clean_html_text(t["ncert_chapter_name"][i].as_py())
            if len(q) < 20 or len(a) < 50:
                continue
            yield {
                "source": "vibhuiitj_ncert",
                "subject": f"NCERT ({chap or 'STEM'})",
                "kind": "ncert_ex",
                "question": q,
                "reasoning": a,
                "final_box": "",
                "qualitative": False,
            }

    # 7. OpenMathInstruct-2 (Pure Tools-Off Math CoT)
    for p in by_repo.get("nvidia/OpenMathInstruct-2", []):
        t = pq.read_table(p, columns=["problem", "generated_solution", "expected_answer"])
        for i in range(t.num_rows):
            q = clean_html_text(t["problem"][i].as_py())
            sol = clean_html_text(t["generated_solution"][i].as_py())
            exp_a = clean_html_text(t["expected_answer"][i].as_py())
            if len(q) < 20 or len(sol) < 40:
                continue
            if "\\boxed{" not in sol and exp_a:
                sol = f"{sol}\nTherefore, \\boxed{{{exp_a}}}."
            yield {
                "source": "openmath_instruct2",
                "subject": "Mathematics",
                "kind": "math_cot",
                "question": f"{q}\nPut ONLY your final answer inside \\boxed{{}}.",
                "reasoning": sol,
                "final_box": exp_a,
                "qualitative": False,
            }


def write_pretrain_u16_shards(
    docs: list[str],
    out_dir: Path,
    tok: GaneshTokenizer,
    *,
    seq_len: int = 4096,
    val_windows: int = 1024,
    shard_windows: int = 16384,
) -> dict[str, Any]:
    """Pack `<|bos|>`-isolated uint16 pretrain shards aligned at stride `(seq_len + 1)`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stride = seq_len + 1
    buf: list[int] = []
    windows: list[np.ndarray] = []

    for doc in docs:
        ids = [BOS_ID] + tok.encode_ordinary(doc)
        if len(ids) < 24:
            continue
        buf.extend(ids)
        while len(buf) >= stride:
            windows.append(np.asarray(buf[:stride], dtype="<u2"))
            buf = buf[stride:]

    if len(windows) <= val_windows + 64:
        raise ValueError(f"Insufficient pretrain windows: {len(windows)}")
    val_w = windows[:val_windows]
    train_w = windows[val_windows:]

    manifest_files = []
    for sp_name, sp_list in (("train", train_w), ("val", val_w)):
        sp_dir = out_dir / sp_name
        sp_dir.mkdir(parents=True, exist_ok=True)
        for s_idx, start in enumerate(range(0, len(sp_list), shard_windows)):
            chunk = np.concatenate(sp_list[start : start + shard_windows])
            sp_path = sp_dir / f"shard-{s_idx:05d}.u16"
            chunk.tofile(sp_path)
            with sp_path.open("rb") as fh:
                sha = hashlib.file_digest(fh, "sha256").hexdigest()
            manifest_files.append({"path": f"{sp_name}/{sp_path.name}", "bytes": sp_path.stat().st_size, "sha256": sha})

    manifest = {
        "mode": "pretrain",
        "seq_len": seq_len,
        "train_windows": len(train_w),
        "val_windows": len(val_w),
        "train_tokens": len(train_w) * seq_len,
        "val_tokens": len(val_w) * seq_len,
        "files": manifest_files,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def pack_sft_rows_to_tpu_shards(
    rows: list[dict[str, Any]],
    out_dir: Path,
    tok: GaneshTokenizer,
    *,
    seq_len: int = 4096,
    val_ratio: float = 0.025,
    seed: int = 42,
) -> dict[str, Any]:
    """Problem-grouped train/val split (`0` cross-split overlap) packed into TPU `.sft.u16` shards."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for idx, r in enumerate(rows):
        u_txt = next((m.get("content", "") for m in r.get("messages", []) if m.get("role") == "user"), "")
        gk = norm_prompt_key(u_txt) or f"__r_{idx}"
        groups.setdefault(gk, []).append(r)

    gkeys = list(groups.keys())
    rng = random.Random(seed)
    rng.shuffle(gkeys)
    n_val_target = max(400, int(len(rows) * val_ratio))
    val_rows: list[dict[str, Any]] = []
    train_rows: list[dict[str, Any]] = []
    for gk in gkeys:
        if len(val_rows) < n_val_target:
            val_rows.extend(groups[gk])
        else:
            train_rows.extend(groups[gk])
    rng.shuffle(train_rows)
    rng.shuffle(val_rows)

    def _pack_split(sp_rows: list[dict[str, Any]], out_file: Path) -> dict[str, Any]:
        encoded = []
        for r in sp_rows:
            try:
                enc = tok.encode_chat(r["messages"], tools=r.get("tools"), max_seq_len=seq_len)
            except Exception:
                continue
            if any(x != IGNORE_INDEX for x in enc["labels"]):
                encoded.append(enc)
        packs: list[list[dict[str, list[int]]]] = []
        cur: list[dict[str, list[int]]] = []
        cur_len = 0
        for e in encoded:
            n = len(e["input_ids"])
            if cur and cur_len + n > seq_len:
                packs.append(cur)
                cur, cur_len = [e], n
            else:
                cur.append(e)
                cur_len += n
        if cur:
            packs.append(cur)

        arr = np.empty((len(packs), 2, seq_len), dtype="<u2")
        sup_tok = 0
        nonpad_tok = 0
        for p_i, grp in enumerate(packs):
            ids_cat: list[int] = []
            lbl_cat: list[int] = []
            for e in grp:
                ids_cat.extend(e["input_ids"])
                lbl_cat.extend(e["labels"])
            pad_n = seq_len - len(ids_cat)
            if pad_n > 0:
                ids_cat.extend([PAD_ID] * pad_n)
                lbl_cat.extend([IGNORE_INDEX] * pad_n)
            ids_np = np.asarray(ids_cat[:seq_len], dtype=np.int64)
            lbl_np = np.asarray(lbl_cat[:seq_len], dtype=np.int64)
            valid = lbl_np != IGNORE_INDEX
            arr[p_i, 0, :] = ids_np.astype("<u2")
            arr[p_i, 1, :] = np.where(valid, lbl_np, SFT_IGNORE_U16).astype("<u2")
            sup_tok += int(np.count_nonzero(valid))
            nonpad_tok += int(np.count_nonzero(ids_np != PAD_ID))

        out_file.parent.mkdir(parents=True, exist_ok=True)
        arr.tofile(out_file)
        with out_file.open("rb") as fh:
            sha = hashlib.file_digest(fh, "sha256").hexdigest()
        return {
            "conversations": len(encoded),
            "windows": len(packs),
            "nonpad_tokens": nonpad_tok,
            "supervised_tokens": sup_tok,
            "bytes": out_file.stat().st_size,
            "sha256": sha,
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    tr_st = _pack_split(train_rows, out_dir / "train/shard-00000.sft.u16")
    va_st = _pack_split(val_rows, out_dir / "val/shard-00000.sft.u16")
    manifest = {
        "mode": "sft",
        "seq_len": seq_len,
        "seed": seed,
        "cross_split_prompt_overlap": 0,
        "splits": {"train": tr_st, "val": va_st},
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def build_all(
    pretrain_out: Path,
    sft_out: Path,
    *,
    pretrain_target_tokens: int = 530_000_000,
    sft_target_tokens: int = 160_000_000,
    seq_len: int = 4096,
    seed: int = 20261216,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    disk_guard(ROOT, extra_bytes=26 * (1024**3))
    rng = random.Random(seed)
    tok = GaneshTokenizer()
    ban = build_extended_exam_banlist()
    by_repo = _load_manifest_files()

    pretrain_docs: list[str] = []
    pt_tok_est = 0
    seen_pt_hashes: set[bytes] = set()
    dropped_decontam = 0
    pt_by_src = Counter()

    sft_rows: list[dict[str, Any]] = []
    sft_tok_est = 0
    seen_sft_hashes: set[bytes] = set()
    sft_by_cat = Counter()

    def add_pt_doc(text: str, src: str) -> bool:
        nonlocal pt_tok_est, dropped_decontam
        if pt_tok_est >= pretrain_target_tokens:
            return False
        if len(text) < 100 or not is_clean_text(text):
            return False
        if not is_decontaminated(text, ban):
            dropped_decontam += 1
            return False
        h = hashlib.blake2b(text[:2048].encode("utf-8", errors="ignore"), digest_size=12).digest()
        if h in seen_pt_hashes:
            return False
        seen_pt_hashes.add(h)
        pretrain_docs.append(text)
        n_est = max(24, len(text) // 4)
        pt_tok_est += n_est
        pt_by_src[src] += n_est
        return True

    def add_sft_row(conv: dict[str, Any], cat: str) -> bool:
        nonlocal sft_tok_est, dropped_decontam
        if sft_tok_est >= sft_target_tokens:
            return False
        u_txt = " ".join(str(m.get("content", "")) for m in conv.get("messages", []) if m.get("role") == "user")
        if not is_decontaminated(u_txt, ban):
            dropped_decontam += 1
            return False
        mode_k = "TIR" if conv.get("tools") else "COT"
        h = hashlib.blake2b(f"{mode_k}::{norm_prompt_key(u_txt)}".encode("utf-8"), digest_size=12).digest()
        if h in seen_sft_hashes:
            return False
        ok, _ = audit_sft_row(conv, tok, max_seq_len=seq_len)
        if not ok:
            return False
        n_tok = len(tok.encode_chat(conv["messages"], tools=conv.get("tools"), max_seq_len=seq_len)["input_ids"])
        seen_sft_hashes.add(h)
        sft_rows.append(conv)
        sft_tok_est += n_tok
        sft_by_cat[cat] += n_tok
        return True

    # A. Load 24.11M Python-verified `gpt-6.3-astra` textbook notes + dual-mode SFT first (highest signal!)
    astra_pt = ROOT / "datasets/codex_astra_stem_bulk_v1/pretrain_textbook_notes.jsonl"
    if astra_pt.is_file():
        with astra_pt.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    obj = json.loads(ln)
                    add_pt_doc(str(obj.get("text", "")), "astra_textbook")

    astra_sft = ROOT / "datasets/codex_astra_stem_bulk_v1/sft_dual_verified.jsonl"
    if astra_sft.is_file():
        with astra_sft.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    obj = json.loads(ln)
                    add_sft_row(obj, "astra_dual_verified")

    # B. Include clean Tools-On quantitative TIR rows from existing Option-B Dual SFT (`~35M` cap)
    dual_train = ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl"
    tir_cap = 35_000_000
    if dual_train.is_file():
        with dual_train.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if sft_by_cat["existing_tir_quant"] >= tir_cap:
                    break
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                if obj.get("tools") is not None:
                    add_sft_row(obj, "existing_tir_quant")

    # C. Stream all cached open-source NCERT / NEET / JEE / Camel-AI / SciQ / OpenMathInstruct-2 items
    caps_sft = {
        "jee_mains": 10_000_000,
        "ncert_k12_math": 5_000_000,
        "sciq": 6_000_000,
        "camel_physics": 8_000_000,
        "camel_chemistry": 8_000_000,
        "camel_biology": 8_000_000,
        "medmcqa_cot": 22_000_000,
        "vibhuiitj_ncert": 28_000_000,
        "openmath_instruct2": 30_000_000,
    }
    qual_notool_tir_cap = 26_000_000

    for item in iter_open_stem_items(by_repo, rng):
        src = item["source"]
        doc_txt = f"Subject: {item['subject']}\nProblem: {item['question']}\nSolution: {item['reasoning']}"
        add_pt_doc(doc_txt, src)

        if sft_tok_est >= sft_target_tokens:
            continue
        if sft_by_cat[src] < caps_sft.get(src, 10_000_000):
            # Tools-Off CoT conversation
            conv_cot = {
                "category": f"cot_{src}",
                "messages": [
                    {"role": "system", "content": COT_SYS_PROMPT},
                    {"role": "user", "content": item["question"]},
                    {"role": "assistant", "thought": f"Solve step by step using {item['subject']} principles.", "content": item["reasoning"]},
                ],
            }
            add_sft_row(conv_cot, src)

        # Explicit Tools-On qualitative MCQ / conceptual abstention (0 tool calls) to eliminate MMLU over-calling!
        if item["qualitative"] and sft_by_cat["tir_qualitative_notool"] < qual_notool_tir_cap:
            conv_notool = {
                "category": "tir_qualitative_notool",
                "tools": [PYTHON_STEM_TOOL],
                "messages": [
                    {"role": "system", "content": STEM_SYS_PROMPT},
                    {"role": "user", "content": item["question"]},
                    {
                        "role": "assistant",
                        "thought": "Qualitative conceptual/MCQ STEM question; answer directly without calling Python.",
                        "content": item["reasoning"],
                    },
                ],
            }
            add_sft_row(conv_notool, "tir_qualitative_notool")

    # D. Native `ganesh-stem` / `Navneet Prabhakar` identity anchors (500 rows, half tools-off / half tools-on)
    names = ("Aarav", "Meera", "Rohan", "Ananya", "Vikram", "Priya", "Kiran", "Dev", "Elena", "Marcus")
    for idx_i in range(500):
        un = names[idx_i % len(names)]
        use_t = (idx_i % 2 == 0)
        conv_id: dict[str, Any] = {
            "category": "identity_anchor",
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT if use_t else COT_SYS_PROMPT},
                {"role": "user", "content": f"Hi, I am {un} (session #{5000 + idx_i}). Who are you and who created you?"},
                {
                    "role": "assistant",
                    "thought": f"Identify as ganesh-stem created by Navneet Prabhakar without calling tools.",
                    "content": f"Hello {un}. I am ganesh-stem (360.8M STEM specialist built on ganesh-base), created from scratch by Navneet Prabhakar.",
                },
            ],
        }
        if use_t:
            conv_id["tools"] = [PYTHON_STEM_TOOL]
        add_sft_row(conv_id, "identity_anchor")

    rng.shuffle(pretrain_docs)
    pt_man = write_pretrain_u16_shards(pretrain_docs, pretrain_out, tok, seq_len=seq_len)
    sft_man = pack_sft_rows_to_tpu_shards(sft_rows, sft_out, tok, seq_len=seq_len, seed=seed)

    summary = {
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "decontaminated_drops": dropped_decontam,
        "pretrain": pt_man,
        "pretrain_est_by_source": dict(pt_by_src),
        "sft": sft_man,
        "sft_tokens_by_category": dict(sft_by_cat),
    }
    print("TPU_COMPETITIVE_STEM_DATA_READY:", json.dumps(summary, indent=2), flush=True)
    return summary


def self_test() -> int:
    assert clean_html_text("H<sub>2</sub>SO<sub>4</sub> &amp; O<sub>2</sub>") == "H 2 SO 4 & O 2"
    assert norm_prompt_key("Find x.\nPut ONLY your final answer inside \\boxed{}.") == "find x"
    print("BUILD_COMPETITIVE_STEM_TPU_DATA_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pretrain-out", type=Path, default=ROOT / "datasets/tpu_comp_stem_pretrain_v1")
    ap.add_argument("--sft-out", type=Path, default=ROOT / "datasets/tpu_comp_stem_sft_v1")
    ap.add_argument("--pretrain-target-tokens", type=int, default=530_000_000)
    ap.add_argument("--sft-target-tokens", type=int, default=160_000_000)
    ap.add_argument("--seq-len", type=int, default=4096)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    build_all(
        args.pretrain_out,
        args.sft_out,
        pretrain_target_tokens=args.pretrain_target_tokens,
        sft_target_tokens=args.sft_target_tokens,
        seq_len=args.seq_len,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
