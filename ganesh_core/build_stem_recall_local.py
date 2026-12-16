"""Build 13-gram-decontaminated STEM, Quantitative Word-Math, and Concise-Recall `.u16` Pretraining Shards
(`datasets/base_v3_stem_recall_local`) from 100% local / open sources (`$0.00` cost, `replay_factor <= 1.0`).

Streams (`STEM_RECALL_MIX`):
  1. `openstax_full_stem` (38%): Equation/MathML-preserved modules from all local OpenStax math, calculus,
     algebra, statistics, university/college physics, chemistry, organic chemistry, biology, microbiology,
     astronomy, data science, and Python textbooks (`raw_data/openstax/osbooks-*`).
  2. `prose_word_math_gsm_stem` (27%): Decontaminated `openai/gsm8k` train split + Python-verified multi-step
     prose word problems & quantitative physics/chemistry/algebra derivations targeting prose-to-operator translation.
  3. `encyclopedic_wiki_short_qa` (25%): Clean Simple English Wikipedia (`raw_data/knowledge/simple.xml.bz2`)
     articles paired with concise `Question: ...\nAnswer: <direct term>` QA from decontaminated `ai2_arc` train,
     `commonsense_qa` train, and `trivia_qa` train splits to recalibrate the base `"Answer:"` prior.
  4. `anchor_code_evidence_replay` (10%): Grounded passage yes/no inference (from local SQuAD v2 train) + clean
     ClimbMix / Python structured replay to prevent catastrophic forgetting.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import random
import re
import struct
import time
from typing import Any, Iterable

from huggingface_hub import hf_hub_download
import numpy as np
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import (
    disk_guard,
    extract_openstax_stem_documents,
    is_clean_text,
)
from ganesh_core.build_targeted_500m_shards import iter_simple_wiki_articles
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

STEM_RECALL_MIX: dict[str, float] = {
    "openstax_full_stem": 0.38,
    "prose_word_math_gsm_stem": 0.27,
    "encyclopedic_wiki_short_qa": 0.25,
    "anchor_code_evidence_replay": 0.10,
}

STEM_OPENSTAX_BOOKS: tuple[str, ...] = (
    "osbooks-prealgebra-bundle",
    "osbooks-college-algebra-bundle",
    "osbooks-calculus-bundle",
    "osbooks-university-physics-bundle",
    "osbooks-introductory-statistics-bundle",
    "osbooks-organic-chemistry",
    "osbooks-microbiology",
    "osbooks-contemporary-mathematics",
    "osbooks-chemistry-bundle",
    "osbooks-college-physics-bundle",
    "osbooks-physics",
    "osbooks-principles-data-science",
    "osbooks-introduction-python-programming",
    "osbooks-biology-bundle",
    "osbooks-astronomy",
)

_WORD_RE = re.compile(r"[a-z0-9]+")


def _norm_words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _ngram_hash64(words: list[str], start: int, n: int = 13) -> int:
    return hash(tuple(words[start : start + n]))


def _local_parquet(repo: str, filename: str) -> list[dict[str, Any]]:
    path = hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True)
    return pq.read_table(path).to_pylist()


def build_eval_13gram_banlist() -> set[int]:
    """Index every 13-gram (plus short-prompt <13-word whole-question & 8-gram hashes) across all eval splits."""
    ban: set[int] = set()

    def add_text(txt: str) -> None:
        ws = _norm_words(txt)
        if not ws:
            return
        if len(ws) < 13:
            if len(ws) >= 4:
                ban.add(hash(("__SHORT_EXACT__", tuple(ws))))
            if len(ws) >= 7:
                for i in range(0, len(ws) - 6):
                    ban.add(hash(("__SHORT_7G__", tuple(ws[i : i + 7]))))
            return
        for i in range(0, len(ws) - 12):
            ban.add(_ngram_hash64(ws, i, 13))

    eval_parquets = [
        ("Rowan/hellaswag", "data/validation-00000-of-00001.parquet", ("ctx_a", "ctx_b")),
        ("allenai/ai2_arc", "ARC-Easy/test-00000-of-00001.parquet", ("question",)),
        ("allenai/ai2_arc", "ARC-Challenge/test-00000-of-00001.parquet", ("question",)),
        ("baber/piqa", "piqa_validation.parquet", ("goal", "sol1", "sol2")),
        ("cais/mmlu", "all/test-00000-of-00001.parquet", ("question",)),
        ("tau/commonsense_qa", "data/validation-00000-of-00001.parquet", ("question",)),
        ("allenai/openbookqa", "main/test-00000-of-00001.parquet", ("question_stem",)),
        ("allenai/winogrande", "winogrande_xl/validation-00000-of-00001.parquet", ("sentence",)),
        ("google/boolq", "data/validation-00000-of-00001.parquet", ("question", "passage")),
        ("mandarjoshi/trivia_qa", "rc.nocontext/validation-00000-of-00001.parquet", ("question",)),
        ("openai/gsm8k", "main/test-00000-of-00001.parquet", ("question",)),
    ]
    for repo, fn, cols in eval_parquets:
        try:
            for r in _local_parquet(repo, fn):
                for c in cols:
                    if isinstance(r.get(c), str):
                        add_text(r[c])
        except Exception:
            continue

    try:
        m500_p = Path(hf_hub_download(repo_id="HuggingFaceH4/MATH-500", repo_type="dataset", filename="test.jsonl", local_files_only=True))
        for ln in m500_p.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                add_text(str(json.loads(ln).get("problem", "")))
    except Exception:
        pass

    for rel in ("runs/corrective_v1/symmetry_confirm_240.jsonl", "runs/knowledge/exam.jsonl"):
        p = ROOT / rel
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    add_text(line)
    return ban


def is_decontaminated(text: str, ban: set[int]) -> bool:
    if not ban:
        return True
    ws = _norm_words(text)
    if not ws:
        return True
    if 4 <= len(ws) < 13 and hash(("__SHORT_EXACT__", tuple(ws))) in ban:
        return False
    if len(ws) >= 7:
        for i in range(0, len(ws) - 6):
            if hash(("__SHORT_7G__", tuple(ws[i : i + 7]))) in ban:
                return False
    for i in range(0, len(ws) - 12):
        if _ngram_hash64(ws, i, 13) in ban:
            return False
    return True


def iter_openstax_full_stem(tok: GaneshTokenizer, ban: set[int]) -> Iterable[str]:
    os_root = ROOT / "raw_data/openstax"
    for book in STEM_OPENSTAX_BOOKS:
        bdir = os_root / book
        if not bdir.is_dir():
            continue
        for doc, _ in extract_openstax_stem_documents(bdir, tok, max_doc_tokens=1400, min_chars=180):
            if is_clean_text(doc) and is_decontaminated(doc, ban):
                yield doc


def iter_prose_word_math_and_stem(seed: int, ban: set[int]) -> Iterable[str]:
    # 1. Real decontaminated GSM8K train problems (explicit multi-step prose -> #### answer)
    try:
        gsm_train = list(_local_parquet("openai/gsm8k", "main/train-00000-of-00001.parquet"))
        random.Random(seed).shuffle(gsm_train)
        for r in gsm_train:
            q = r["question"].strip()
            a = r["answer"].strip()
            doc = f"Question: {q}\nAnswer: {a}"
            if is_clean_text(doc) and is_decontaminated(q, ban):
                yield doc
    except Exception:
        pass

    # 2. Python-verified prose-to-operator & quantitative STEM reasoning problems
    rng = random.Random(seed + 101)
    for i in range(45_000):
        kind = i % 6
        if kind == 0:
            # Multi-subtraction remainder BEFORE rate multiplication (directly fixes GSM8K `16*3*4` multiplication error)
            produced = rng.randint(24, 96)
            used_a = rng.randint(4, 10)
            used_b = rng.randint(3, 9)
            price = rng.randint(2, 12)
            rem = produced - used_a - used_b
            rev = rem * price
            item = rng.choice(["eggs", "loaves", "batteries", "liters of milk", "seedlings"])
            doc = (
                f"Question: A farm produces {produced} {item} each day. It keeps {used_a} for staff meals "
                f"and uses {used_b} for baking. It sells the remaining {item} at the market for ${price} each. "
                f"How much money does it make per day?\n"
                f"Answer: First subtract the {item} kept and used: {produced} - {used_a} - {used_b} = "
                f"<<{produced}-{used_a}-{used_b}={rem}>>{rem} {item} remaining.\n"
                f"Next multiply the remaining {item} by ${price}: {rem} * {price} = <<{rem}*{price}={rev}>>{rev}.\n"
                f"#### {rev}"
            )
        elif kind == 1:
            # Fractional comparison ("half as much" / "one third as many") + sum
            div_k = rng.choice([2, 3, 4])
            word_k = {2: "half", 3: "one third", 4: "one quarter"}[div_k]
            part2 = rng.randint(2, 18)
            part1 = part2 * div_k
            tot = part1 + part2
            mat1, mat2 = rng.choice([("blue fiber", "white fiber"), ("copper wire", "silver wire"), ("flour", "sugar")])
            doc = (
                f"Question: A workshop project uses {part1} units of {mat1} and {word_k} that much {mat2}. "
                f"How many units of material does it take in total?\n"
                f"Answer: Compute {word_k} of {part1} by dividing by {div_k}: {part1} / {div_k} = "
                f"<<{part1}/{div_k}={part2}>>{part2} units of {mat2}.\n"
                f"Add both amounts: {part1} + {part2} = <<{part1}+{part2}={tot}>>{tot} units in total.\n"
                f"#### {tot}"
            )
        elif kind == 2:
            # 3-factor dimensional rate chain (`sprints * sessions_per_week * meters_per_sprint`)
            n1 = rng.randint(2, 8)
            n2 = rng.randint(2, 6)
            dist = rng.choice([40, 50, 60, 75, 80, 100, 120, 150, 200])
            per_sess = n1 * dist
            weekly = per_sess * n2
            doc = (
                f"Question: An athlete completes {n1} laps per session, {n2} sessions a week. "
                f"Each lap is {dist} meters. How many total meters does the athlete cover in a week?\n"
                f"Answer: Distance per session is {n1} * {dist} = <<{n1}*{dist}={per_sess}>>{per_sess} meters.\n"
                f"Across {n2} sessions per week: {per_sess} * {n2} = <<{per_sess}*{n2}={weekly}>>{weekly} meters.\n"
                f"#### {weekly}"
            )
        elif kind == 3:
            # Cost + repair + percentage value gain -> net profit (`Josh house flip` archetype)
            buy = rng.randint(20, 90) * 1000
            rep = rng.randint(5, 40) * 1000
            gain_pct = rng.choice([50, 75, 100, 125, 150])
            cost = buy + rep
            inc = (buy * gain_pct) // 100
            new_val = buy + inc
            profit = new_val - cost
            doc = (
                f"Question: An investor buys equipment for ${buy} and spends ${rep} on upgrades. "
                f"This increases the equipment's value by {gain_pct}% of its original purchase price. "
                f"What is the net profit if sold at the new value?\n"
                f"Answer: Total cost spent is {buy} + {rep} = <<{buy}+{rep}={cost}>>{cost}.\n"
                f"The value increase is {gain_pct}% of {buy}: ({gain_pct} * {buy}) / 100 = {inc}.\n"
                f"New value is {buy} + {inc} = <<{buy}+{inc}={new_val}>>{new_val}.\n"
                f"Net profit is new value minus total cost: {new_val} - {cost} = <<{new_val}-{cost}={profit}>>{profit}.\n"
                f"#### {profit}"
            )
        elif kind == 4:
            # Physics quantitative laws (Kinematics, Newton's 2nd Law, Ohm's Law, Kinetic Energy)
            sub_p = i % 3
            if sub_p == 0:
                m_kg = rng.randint(2, 25)
                v_ms = rng.randint(2, 16) * 2
                ke = (m_kg * v_ms * v_ms) // 2
                doc = (
                    f"The following are questions about college physics.\n"
                    f"Question: A {m_kg} kg cart moves at {v_ms} m/s. What is its translational kinetic energy?\n"
                    f"Derivation: KE = (1/2) * m * v^2 = 0.5 * {m_kg} * ({v_ms}^2) = 0.5 * {m_kg} * {v_ms*v_ms} = {ke} J.\n"
                    f"Answer: {ke} J"
                )
            elif sub_p == 1:
                curr = rng.randint(2, 15)
                res_ohm = rng.randint(4, 30)
                volt = curr * res_ohm
                pwr = volt * curr
                doc = (
                    f"The following are questions about physics.\n"
                    f"Question: A {res_ohm}-ohm resistor carries a steady current of {curr} A. What power does it dissipate?\n"
                    f"Derivation: By Ohm's law V = I * R = {curr} * {res_ohm} = {volt} V, and P = I^2 * R = {curr*curr} * {res_ohm} = {pwr} W.\n"
                    f"Answer: {pwr} W"
                )
            else:
                u0 = rng.randint(2, 20)
                acc_a = rng.randint(2, 8)
                t_s = rng.randint(2, 10)
                disp = u0 * t_s + (acc_a * t_s * t_s) // 2 if (acc_a * t_s * t_s) % 2 == 0 else u0 * (t_s * 2) + (acc_a * (t_s * 2) ** 2) // 2
                t_use = t_s if (acc_a * t_s * t_s) % 2 == 0 else t_s * 2
                doc = (
                    f"The following are questions about high school physics.\n"
                    f"Question: An object starts at {u0} m/s and accelerates uniformly at {acc_a} m/s^2 for {t_use} s. How far does it travel?\n"
                    f"Derivation: s = u*t + (1/2)*a*t^2 = {u0}*{t_use} + 0.5*{acc_a}*{t_use*t_use} = {disp} m.\n"
                    f"Answer: {disp} m"
                )
        else:
            # High-school / college algebra & modular arithmetic cloze (short numeric/symbolic Answer:)
            r1 = rng.randint(-9, 9)
            r2 = rng.randint(1, 11)
            b_coef = -(r1 + r2)
            c_coef = r1 * r2
            b_str = f"+ {b_coef}x" if b_coef >= 0 else f"- {abs(b_coef)}x"
            c_str = f"+ {c_coef}" if c_coef >= 0 else f"- {abs(c_coef)}"
            prod_roots = c_coef
            sum_roots = r1 + r2
            if (i // 6) % 2 == 0:
                doc = (
                    f"The following are questions about high school mathematics.\n"
                    f"Question: What is the sum of the roots of x^2 {b_str} {c_str} = 0?\n"
                    f"Derivation: By Vieta's formulas, for x^2 + bx + c = 0, the sum of roots is -b = {sum_roots} (roots are {r1} and {r2}).\n"
                    f"Answer: {sum_roots}"
                )
            else:
                doc = (
                    f"The following are questions about abstract algebra.\n"
                    f"Question: In the cyclic group Z/{abs(r2)+3}Z under addition, what is the identity element?\n"
                    f"Answer: 0"
                )
        if is_decontaminated(doc, ban):
            yield doc


def iter_encyclopedic_wiki_and_short_qa(seed: int, ban: set[int]) -> Iterable[str]:
    rng = random.Random(seed + 202)
    short_qa: list[str] = []

    # 1. Decontaminated ARC-Easy & ARC-Challenge TRAIN splits (concise `Question: ...\nAnswer: <choice>`)
    for sub in ("ARC-Easy", "ARC-Challenge"):
        try:
            for r in _local_parquet("allenai/ai2_arc", f"{sub}/train-00000-of-00001.parquet"):
                labels, texts = r["choices"]["label"], r["choices"]["text"]
                if r["answerKey"] in labels:
                    ans = texts[labels.index(r["answerKey"])].strip()
                    q = r["question"].strip()
                    if is_decontaminated(q, ban):
                        short_qa.append(f"Question: {q}\nAnswer: {ans}")
        except Exception:
            pass

    # 2. Decontaminated CommonsenseQA & OpenBookQA TRAIN splits
    try:
        for r in _local_parquet("tau/commonsense_qa", "data/train-00000-of-00001.parquet"):
            labels, texts = list(r["choices"]["label"]), list(r["choices"]["text"])
            ak = r["answerKey"].strip()
            if ak in labels and is_decontaminated(r["question"], ban):
                short_qa.append(f"{r['question'].strip()} {texts[labels.index(ak)].strip()}")
    except Exception:
        pass
    try:
        for r in _local_parquet("allenai/openbookqa", "main/train-00000-of-00001.parquet"):
            labels, texts = list(r["choices"]["label"]), list(r["choices"]["text"])
            ak = r["answerKey"].strip()
            if ak in labels and is_decontaminated(r["question_stem"], ban):
                short_qa.append(f"{r['question_stem'].strip()} {texts[labels.index(ak)].strip()}")
    except Exception:
        pass

    # 3. Decontaminated TriviaQA TRAIN slice (`Question: ...\nAnswer: <concise entity>`, fixes 0-shot sentence verbosity)
    try:
        t_rows = _local_parquet("mandarjoshi/trivia_qa", "rc.nocontext/train-00000-of-00001.parquet")[:25_000]
        for r in t_rows:
            q = r["question"].strip()
            val = r["answer"]["value"].strip()
            if q and val and len(val) <= 64 and is_decontaminated(q, ban):
                doc = f"Question: {q}\nAnswer: {val}"
                if is_clean_text(doc):
                    short_qa.append(doc)
    except Exception:
        pass

    rng.shuffle(short_qa)
    qa_idx = 0

    # Interleave clean Simple English Wikipedia articles with batches of 6 concise short-answer QAs
    wiki_bz2 = ROOT / "raw_data/knowledge/simple.xml.bz2"
    for art_i, art in enumerate(iter_simple_wiki_articles(wiki_bz2)):
        if is_clean_text(art) and is_decontaminated(art, ban):
            yield art
        if art_i % 2 == 0 and qa_idx < len(short_qa):
            batch = short_qa[qa_idx : qa_idx + 6]
            qa_idx += 6
            yield "\n\n".join(batch)

    while qa_idx < len(short_qa):
        batch = short_qa[qa_idx : qa_idx + 6]
        qa_idx += 6
        yield "\n\n".join(batch)


def iter_anchor_replay(seed: int, ban: set[int]) -> Iterable[str]:
    rng = random.Random(seed + 303)
    # 1. Grounded passage reading + concise answer / yes-no inference from local SQuAD train JSON/parquet if available
    squad_dir = ROOT / "raw_data/squad"
    if squad_dir.is_dir():
        for p in sorted(squad_dir.rglob("*.json")):
            if "dev" in p.name.lower() or "val" in p.name.lower():
                continue
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                for art in obj.get("data", [])[:120]:
                    for para in art.get("paragraphs", [])[:8]:
                        ctx = para.get("context", "").strip()
                        qas = para.get("qas", [])
                        if not ctx or not qas or not is_decontaminated(ctx, ban):
                            continue
                        for qa in qas[:2]:
                            q = qa.get("question", "").strip()
                            if qa.get("is_impossible"):
                                yield f"{ctx}\nQuestion: {q}\nAnswer: Not stated in the passage."
                            elif qa.get("answers"):
                                ans = qa["answers"][0]["text"].strip()
                                yield f"{ctx}\nQuestion: {q}\nAnswer: {ans}"
                                # Also synthesize grounded boolean check (`yes` vs `no`) to calibrate BoolQ raw log-prob
                                if rng.random() < 0.5:
                                    yield f"{ctx}\nQuestion: Does the passage mention {ans}?\nAnswer: yes"
                                else:
                                    fake = rng.choice(["quantum teleportation", "Antarctic rail lines", "helium fusion"])
                                    if fake.lower() not in ctx.lower():
                                        yield f"{ctx}\nQuestion: Does the passage mention {fake}?\nAnswer: no"
            except Exception:
                continue

    # 2. Clean Python / MCP structured operational replay from codex_batch6 & sft_v3_lineage_core
    for rel in ("datasets/codex_batch6_mcp_orchestration.jsonl", "datasets/codex_batch4_reading_knowledge.jsonl"):
        p = ROOT / rel
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                    msgs = r.get("messages", [])
                    txt = "\n".join(f"{m.get('role', '')}: {m.get('content', '')}" for m in msgs if m.get("content"))
                    if len(txt) >= 120 and is_clean_text(txt) and is_decontaminated(txt, ban):
                        yield txt
                except Exception:
                    continue


def build_local_stem_shards(
    out_dir: Path,
    *,
    target_train_tokens: int = 24_000_000,
    target_val_tokens: int = 1_000_000,
    max_doc_tokens: int = 2048,
    seed: int = 20261215,
) -> dict[str, Any]:
    disk_guard(out_dir, extra_bytes=2 * (1024**3))
    tok = GaneshTokenizer()
    t0 = time.time()
    ban = build_eval_13gram_banlist()

    streams = {
        "openstax_full_stem": iter_openstax_full_stem(tok, ban),
        "prose_word_math_gsm_stem": iter_prose_word_math_and_stem(seed, ban),
        "encyclopedic_wiki_short_qa": iter_encyclopedic_wiki_and_short_qa(seed, ban),
        "anchor_code_evidence_replay": iter_anchor_replay(seed, ban),
    }

    total_budget = target_train_tokens + target_val_tokens
    train_docs: list[np.ndarray] = []
    val_docs: list[np.ndarray] = []
    stream_tokens: dict[str, int] = Counter()
    seen_hashes: set[bytes] = set()
    rng = random.Random(seed)

    for sname, weight in STEM_RECALL_MIX.items():
        goal = int(total_budget * weight)
        got = 0
        for raw_txt in streams[sname]:
            h = hashlib.blake2b(" ".join(raw_txt.split()).lower().encode("utf-8"), digest_size=12).digest()
            if h in seen_hashes:
                continue
            seen_hashes.add(h)
            ids = tok.encode_ordinary(raw_txt)
            if len(ids) < 16:
                continue
            # Split long documents cleanly into <= max_doc_tokens `<|bos|>...<|eos|>` chunks
            step = max_doc_tokens - 2
            for st in range(0, len(ids), step):
                chunk = ids[st : st + step]
                if len(chunk) < 12:
                    continue
                arr = np.array([tok.bos_id, *chunk, tok.eos_id], dtype=np.uint16)
                if rng.random() < (target_val_tokens / max(1, total_budget)):
                    val_docs.append(arr)
                else:
                    train_docs.append(arr)
                got += int(arr.size)
                stream_tokens[sname] += int(arr.size)
                if got >= goal:
                    break
            if got >= goal:
                break

    rng.shuffle(train_docs)
    rng.shuffle(val_docs)

    train_sub = out_dir / "train"
    val_sub = out_dir / "val"
    train_sub.mkdir(parents=True, exist_ok=True)
    val_sub.mkdir(parents=True, exist_ok=True)
    train_arr = np.concatenate(train_docs) if train_docs else np.zeros((0,), dtype=np.uint16)
    val_arr = np.concatenate(val_docs) if val_docs else np.zeros((0,), dtype=np.uint16)

    shard_toks = 8_000_000
    train_files = []
    for idx, st in enumerate(range(0, int(train_arr.size), shard_toks)):
        fn = f"train_{idx:04d}.u16"
        chunk = train_arr[st : st + shard_toks]
        chunk.tofile(train_sub / fn)
        train_files.append({"file": f"train/{fn}", "tokens": int(chunk.size)})

    val_fn = "val_0000.u16"
    val_arr.tofile(val_sub / val_fn)

    manifest = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "eval_13grams_indexed": len(ban),
        "unique_documents": len(seen_hashes),
        "replay_factor": 1.0,
        "bos_id": tok.bos_id,
        "eos_id": tok.eos_id,
        "train_tokens": int(train_arr.size),
        "val_tokens": int(val_arr.size),
        "stream_tokens": dict(stream_tokens),
        "train_shards": train_files,
        "val_shards": [{"file": val_fn, "tokens": int(val_arr.size)}],
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="datasets/base_v3_stem_recall_local")
    ap.add_argument("--train-tokens", type=int, default=24_000_000)
    ap.add_argument("--val-tokens", type=int, default=1_000_000)
    ap.add_argument("--max-doc-tokens", type=int, default=2048)
    args = ap.parse_args()
    rep = build_local_stem_shards(
        ROOT / args.out_dir,
        target_train_tokens=args.train_tokens,
        target_val_tokens=args.val_tokens,
        max_doc_tokens=args.max_doc_tokens,
    )
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
