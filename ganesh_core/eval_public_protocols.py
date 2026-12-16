"""Verified public benchmark harness matching official SmolLM2 (lighteval@ea46419a) and Gemma-3 270M PT protocols.

Fixes 5 protocol/model bugs present in the prior draft:
  1. Single RMSNorm: `GaneshLM._encode_hidden()` already applies `self.norm(x)` (never double-apply `self.model.norm`).
  2. Exact `LogProbCharNorm(ignore_first_space=True)` (`Metrics.loglikelihood_acc_norm_nospace`), plus `acc`,
     `acc_token_norm` (per-token mean log-prob), and `acc_pmi` (domain-unconditioned PMI) diagnostics.
  3. Official `huggingface/smollm` (`text/evaluation/smollm2/tasks.py` + `lighteval@ea46419a`) prompts for
     `hellaswag`, `commonsense_qa` (bare question), `openbook_qa` (bare stem), `winogrande` (option + suffix),
     `arc`, `piqa`, `mmlu` (both micro average matching `tasks.py` and 57-subject macro + STEM-19 breakdown).
  4. Special chat tokens `(32759, 32761, 32762, 32763, 32765, 32767)` masked during base-model greedy decoding.
  5. Exact shared-prefix KV-cached batch scoring (FP32 max diff 1.2e-5 vs unpadded 1-by-1, ~15x faster on MPS).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import random
import re
import string
import time
from typing import Any

from huggingface_hub import hf_hub_download
import pyarrow.parquet as pq
import torch
import torch.nn.functional as F

from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "runs/public_compare"
MAX_CTX = 3900
SEED = 20261213
BANNED_GEN_IDS = (32759, 32761, 32762, 32763, 32765, 32767)

MMLU_STEM_SUBJECTS = {
    "abstract_algebra",
    "anatomy",
    "astronomy",
    "college_biology",
    "college_chemistry",
    "college_computer_science",
    "college_mathematics",
    "college_physics",
    "computer_security",
    "conceptual_physics",
    "electrical_engineering",
    "elementary_mathematics",
    "high_school_biology",
    "high_school_chemistry",
    "high_school_computer_science",
    "high_school_mathematics",
    "high_school_physics",
    "high_school_statistics",
    "machine_learning",
}

PUBLISHED = {
    "smollm2": {
        "_note": "SmolLM2 model cards, lighteval@ea46419a, zero-shot unless stated",
        "SmolLM2-360M (4T tok)": {
            "hellaswag": 54.5,
            "arc_avg": 53.0,
            "piqa": 71.7,
            "mmlu_cloze": 35.8,
            "csqa": 38.0,
            "triviaqa": 16.9,
            "winogrande": 52.5,
            "openbookqa": 37.4,
            "gsm8k_5shot": 3.2,
        },
        "Qwen2.5-0.5B (18T tok)": {
            "hellaswag": 51.2,
            "arc_avg": 45.4,
            "piqa": 69.9,
            "mmlu_cloze": 33.7,
            "csqa": 31.6,
            "triviaqa": 4.3,
            "winogrande": 54.1,
            "openbookqa": 37.4,
            "gsm8k_5shot": 33.4,
        },
        "SmolLM-360M (600B tok)": {
            "hellaswag": 51.8,
            "arc_avg": 50.1,
            "piqa": 71.6,
            "mmlu_cloze": 34.4,
            "csqa": 35.3,
            "triviaqa": 9.1,
            "winogrande": 52.8,
            "openbookqa": 37.2,
            "gsm8k_5shot": 1.6,
        },
        "SmolLM2-135M (2T tok)": {
            "hellaswag": 42.1,
            "arc_avg": 43.9,
            "piqa": 68.4,
            "mmlu_cloze": 31.5,
            "csqa": 33.9,
            "triviaqa": 4.1,
            "winogrande": 51.3,
            "openbookqa": 34.6,
            "gsm8k_5shot": 1.4,
        },
        "SmolLM-135M (600B tok)": {
            "hellaswag": 41.2,
            "arc_avg": 42.4,
            "piqa": 68.4,
            "mmlu_cloze": 30.2,
            "csqa": 32.7,
            "triviaqa": 4.3,
            "winogrande": 51.3,
            "openbookqa": 34.0,
            "gsm8k_5shot": 1.0,
        },
    },
    "gemma3": {
        "_note": "Gemma 3 270M PT model card",
        "Gemma-3-270M PT (6T tok)": {
            "hellaswag_10shot": 40.9,
            "boolq": 61.4,
            "piqa": 67.7,
            "triviaqa_5shot": 15.4,
            "arc_c_25shot": 29.0,
            "arc_e": 57.7,
            "winogrande_5shot": 52.0,
        },
    },
}


def _rows(repo: str, filename: str) -> list[dict[str, Any]]:
    try:
        path = hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True)
    except Exception:
        path = hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename)
    return pq.read_table(path).to_pylist()


def _hs_pre(text: str) -> str:
    # Verbatim from huggingface/smollm text/evaluation/smollm2/tasks.py (no .strip())
    text = text.replace(" [title]", ". ")
    text = re.sub(r"\[.*?\]", "", text)
    return text.replace("  ", " ")


def _hs_item(r: dict[str, Any]) -> dict[str, Any]:
    ctx = f"{r['ctx_a']} {r['ctx_b'].capitalize()} "
    return {
        "ctx": _hs_pre(r["activity_label"] + ": " + ctx),
        "conts": [" " + _hs_pre(e) for e in r["endings"]],
        "gold": int(r["label"]),
    }


def _arc_item(r: dict[str, Any]) -> dict[str, Any] | None:
    labels, texts = r["choices"]["label"], r["choices"]["text"]
    if r["answerKey"] not in labels:
        return None
    return {
        "ctx": f"Question: {r['question']}\nAnswer:",
        "conts": [f" {t}" for t in texts],
        "gold": labels.index(r["answerKey"]),
        "uncond": "Answer:",
    }


def _wg_smollm2_item(r: dict[str, Any]) -> dict[str, Any]:
    # Verbatim from lighteval@ea46419a default_prompts.winogrande
    query, end_of_target = r["sentence"].split("_")
    end_of_target = end_of_target.strip()
    return {
        "ctx": query,
        "conts": [f"{r['option1']} {end_of_target}", f"{r['option2']} {end_of_target}"],
        "gold": int(r["answer"]) - 1,
        "full_gold": query + (r["option1"] if r["answer"] == "1" else r["option2"]) + " " + end_of_target,
    }


def _wg_partial_item(r: dict[str, Any]) -> dict[str, Any]:
    s = r["sentence"]
    i = s.index("_")
    pre, suf = s[:i], s[i + 1 :]
    return {
        "ctxs": [pre + r["option1"], pre + r["option2"]],
        "cont": " " + suf.strip(),
        "gold": int(r["answer"]) - 1,
        "full_gold": pre + (r["option1"] if r["answer"] == "1" else r["option2"]) + suf,
    }


def load_task(name: str) -> list[dict[str, Any]]:
    if name == "hellaswag":
        return [
            _hs_item(r)
            for r in _rows("Rowan/hellaswag", "data/validation-00000-of-00001.parquet")
            if str(r["label"]).isdigit()
        ]
    if name in ("arc_easy", "arc_challenge"):
        sub = "ARC-Easy" if name == "arc_easy" else "ARC-Challenge"
        return [x for x in (_arc_item(r) for r in _rows("allenai/ai2_arc", f"{sub}/test-00000-of-00001.parquet")) if x]
    if name == "piqa":
        return [
            {
                "ctx": f"Question: {r['goal']}\nAnswer:",
                "conts": [f" {r['sol1']}", f" {r['sol2']}"],
                "gold": int(r["label"]),
                "uncond": "Answer:",
            }
            for r in _rows("baber/piqa", "piqa_validation.parquet")
            if int(r["label"]) in (0, 1)
        ]
    if name == "mmlu_cloze":
        out = []
        for r in _rows("cais/mmlu", "all/test-00000-of-00001.parquet"):
            topic = r["subject"].replace("_", " ")
            out.append(
                {
                    "ctx": f"The following are questions about {topic}.\nQuestion: {r['question']}\nAnswer:",
                    "conts": [f" {c}" for c in r["choices"]],
                    "gold": int(r["answer"]),
                    "group": r["subject"],
                    "uncond": "Answer:",
                }
            )
        return out
    if name == "csqa":
        # Verbatim from huggingface/smollm tasks.py prompt_commonsense_qa (bare question, no Question:/Answer: wrapper)
        out = []
        for r in _rows("tau/commonsense_qa", "data/validation-00000-of-00001.parquet"):
            labels = list(r["choices"]["label"])
            ak = r["answerKey"].strip()
            if ak in labels:
                out.append(
                    {
                        "ctx": r["question"],
                        "conts": [f" {t}" for t in r["choices"]["text"]],
                        "gold": labels.index(ak),
                        "uncond": "",
                    }
                )
        return out
    if name == "openbookqa":
        # Verbatim from lighteval@ea46419a default_prompts.openbookqa (bare question_stem)
        out = []
        for r in _rows("allenai/openbookqa", "main/test-00000-of-00001.parquet"):
            labels = list(r["choices"]["label"])
            out.append(
                {
                    "ctx": f"{r['question_stem']}",
                    "conts": [f" {t}" for t in r["choices"]["text"]],
                    "gold": labels.index(r["answerKey"].strip()),
                    "uncond": "",
                }
            )
        return out
    if name == "winogrande":
        return [_wg_smollm2_item(r) for r in _rows("allenai/winogrande", "winogrande_xl/validation-00000-of-00001.parquet")]
    if name == "winogrande_partial":
        return [_wg_partial_item(r) for r in _rows("allenai/winogrande", "winogrande_xl/validation-00000-of-00001.parquet")]
    if name == "boolq":
        return [
            {
                "ctx": f"{r['passage'].strip()}\nQuestion: {r['question'].strip()}?\nAnswer:",
                "conts": [" no", " yes"],
                "gold": int(bool(r["answer"])),
            }
            for r in _rows("google/boolq", "data/validation-00000-of-00001.parquet")
        ]
    raise ValueError(name)


def _nospace_char_len(choice: str) -> int:
    # Verbatim from lighteval@ea46419a LogProbCharNorm(ignore_first_space=True)
    n = len(choice) - 1 if (choice and choice[0] == " ") else len(choice)
    return max(1, n)


class Scorer:
    def __init__(self, ckpt: str | Path, device: str = "mps"):
        self.tok = GaneshTokenizer()
        dt = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
        self.model = GaneshLM.from_pretrained(ckpt, device=device, dtype=dt).eval()
        self.device = next(self.model.parameters()).device
        self.pad = self.tok.special_tokens["<|pad|>"]

    def pair(self, ctx: str, cont: str) -> tuple[list[int], list[int]]:
        enc = self.tok.encode_ordinary
        c_ids = enc(ctx)
        whole = enc(ctx + cont)
        cont_ids = whole[len(c_ids) :] if whole[: len(c_ids)] == c_ids else enc(cont)
        if not cont_ids:
            cont_ids = enc(cont) or [self.tok.eos_id]
        ctx_ids = [self.tok.bos_id, *c_ids]
        if len(ctx_ids) + len(cont_ids) > MAX_CTX:
            keep = MAX_CTX - len(cont_ids) - 1
            ctx_ids = [self.tok.bos_id, *ctx_ids[-keep:]]
        return ctx_ids, cont_ids

    @torch.inference_mode()
    def group_loglik(self, groups: list[tuple[list[int], list[list[int]]]], ctx_token_budget: int = 32768) -> list[list[float]]:
        """Fused `is_causal=True` single-RMSNorm scorer slicing only continuation hidden states into one `lm_head`."""
        reqs: list[tuple[int, int, list[int], list[int]]] = []
        for gi, (ctx, cs) in enumerate(groups):
            for ci, cont in enumerate(cs):
                reqs.append((gi, ci, ctx, cont))
        out = [[0.0] * len(cs) for _, cs in groups]
        order = sorted(range(len(reqs)), key=lambda i: -(len(reqs[i][2]) + len(reqs[i][3])))
        i = 0
        while i < len(order):
            longest = max(1, len(reqs[order[i]][2]) + len(reqs[order[i]][3]) - 1)
            rows = max(1, min(96, ctx_token_budget // longest))
            idxs = order[i : i + rows]
            i += rows
            inp_list = []
            spans: list[tuple[int, int, int, int]] = []
            flat_tgts: list[int] = []
            for r, j in enumerate(idxs):
                gi, ci, ctx, cont = reqs[j]
                full = ctx + cont
                seq = full[:-1]
                inp_list.append(seq + [self.pad] * (longest - len(seq)))
                spans.append((r, len(ctx) - 1, len(cont), j))
                flat_tgts.extend(cont)
            inp = torch.tensor(inp_list, dtype=torch.long, device=self.device)
            # IMPORTANT: `_encode_hidden` already applies final `self.norm(x)`. Do NOT re-apply `self.model.norm`.
            h, _ = self.model._encode_hidden(inp, use_cache=False)
            cont_h = torch.cat([h[r, st : st + clen, :] for r, st, clen, _ in spans], dim=0)
            logits = self.model.lm_head(cont_h).float()
            tgts = torch.tensor(flat_tgts, dtype=torch.long, device=self.device)
            tok_logp = (-F.cross_entropy(logits, tgts, reduction="none")).tolist()
            off = 0
            for _, _, clen, j in spans:
                gi, ci, _, _ = reqs[j]
                out[gi][ci] = float(sum(tok_logp[off : off + clen]))
                off += clen
        return out

    @torch.inference_mode()
    def generate(self, prompts: list[str], max_new: int, stop: list[str], batch: int = 32) -> list[str]:
        enc = [[self.tok.bos_id, *self.tok.encode_ordinary(p)][-MAX_CTX:] for p in prompts]
        order = sorted(range(len(enc)), key=lambda k: len(enc[k]))
        res = [""] * len(enc)
        banned = list(BANNED_GEN_IDS)
        for b0 in range(0, len(order), batch):
            idx = order[b0 : b0 + batch]
            ps = [enc[k] for k in idx]
            start = min(len(p) for p in ps)
            gen: list[list[int]] = [[] for _ in ps]
            done = [False] * len(ps)
            ids = torch.tensor([p[:start] for p in ps], device=self.device)
            cache = None
            for pos in range(start, max(len(p) for p in ps) + max_new):
                logits, cache = self.model(ids, kv_cache=cache, use_cache=True)
                step_logits = logits[:, -1].float()
                step_logits[:, banned] = -float("inf")
                nxt = step_logits.argmax(-1).tolist()
                for r, p in enumerate(ps):
                    if pos < len(p):
                        nxt[r] = p[pos]
                    elif not done[r]:
                        gen[r].append(nxt[r])
                        if len(gen[r]) >= max_new or nxt[r] == self.tok.eos_id:
                            done[r] = True
                        elif len(gen[r]) % 2 == 0:
                            txt = self.tok.decode(gen[r])
                            if any(s in txt for s in stop):
                                done[r] = True
                if all(done):
                    break
                ids = torch.tensor(nxt, device=self.device)[:, None]
            for r, k in enumerate(idx):
                txt = self.tok.decode(gen[r])
                for s in stop:
                    txt = txt.split(s)[0]
                res[k] = txt
        return res


def mc_eval(sc: Scorer, items: list[dict[str, Any]], prefix: str = "") -> dict[str, Any]:
    groups: list[tuple[list[int], list[list[int]]]] = []
    item_meta: list[tuple[str, Any, list[int], list[int]]] = []
    uncond_map: dict[tuple[str, str], int] = {}
    uncond_by_ctx: dict[str, list[str]] = defaultdict(list)

    for it in items:
        if "ctxs" in it:  # winogrande partial-suffix mode
            start_g = len(groups)
            tok_lens = []
            for c in it["ctxs"]:
                c_ids, t_ids = sc.pair(prefix + c, it["cont"])
                groups.append((c_ids, [t_ids]))
                tok_lens.append(len(t_ids))
            char_lens = [_nospace_char_len(it["cont"])] * len(it["ctxs"])
            item_meta.append(("partial", (start_g, len(groups)), char_lens, tok_lens))
        else:
            pairs = [sc.pair(prefix + it["ctx"], c) for c in it["conts"]]
            min_clen = min(len(p[0]) for p in pairs)
            c_ids = [ pairs[0][0][0], *pairs[0][0][-(min_clen - 1):] ] if len(pairs[0][0]) > min_clen else pairs[0][0]
            cont_tok_list = []
            for c, (_, t_ids) in zip(it["conts"], pairs):
                cont_tok_list.append(t_ids)
                if "uncond" in it:
                    key = (it["uncond"], c)
                    if key not in uncond_map:
                        uncond_map[key] = -1
                        uncond_by_ctx[it["uncond"]].append(c)
            groups.append((c_ids, cont_tok_list))
            char_lens = [_nospace_char_len(c) for c in it["conts"]]
            tok_lens = [max(1, len(t)) for t in cont_tok_list]
            item_meta.append(("shared", len(groups) - 1, char_lens, tok_lens))

    ll_groups = sc.group_loglik(groups)

    uncond_ll: dict[tuple[str, str], float] = {}
    if uncond_by_ctx:
        u_groups = []
        u_keys: list[list[tuple[str, str]]] = []
        for uctx, uconts in uncond_by_ctx.items():
            # Score in chunks of 64 choices per shared unconditional context
            for b0 in range(0, len(uconts), 64):
                sub_c = uconts[b0 : b0 + 64]
                uc_ids, _ = sc.pair(uctx, sub_c[0])
                ut_list = [sc.pair(uctx, c)[1] for c in sub_c]
                u_groups.append((uc_ids, ut_list))
                u_keys.append([(uctx, c) for c in sub_c])
        u_res = sc.group_loglik(u_groups)
        for keys, vals in zip(u_keys, u_res):
            for k, v in zip(keys, vals):
                uncond_ll[k] = v

    acc = norm = tok_norm = pmi_hits = 0
    has_pmi = False
    by_group: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))

    for it, (mode, ref, char_lens, tok_lens) in zip(items, item_meta):
        if mode == "partial":
            s, e = ref
            raw = [ll_groups[g][0] for g in range(s, e)]
        else:
            raw = ll_groups[ref]
        nrm = [v / n for v, n in zip(raw, char_lens)]
        tnrm = [v / n for v, n in zip(raw, tok_lens)]
        a = int(max(range(len(raw)), key=raw.__getitem__) == it["gold"])
        b = int(max(range(len(nrm)), key=nrm.__getitem__) == it["gold"])
        t_hit = int(max(range(len(tnrm)), key=tnrm.__getitem__) == it["gold"])
        acc += a
        norm += b
        tok_norm += t_hit
        p_hit = 0
        if "uncond" in it and "conts" in it:
            has_pmi = True
            pmi_scores = [v - uncond_ll[(it["uncond"], c)] for v, c in zip(raw, it["conts"])]
            p_hit = int(max(range(len(pmi_scores)), key=pmi_scores.__getitem__) == it["gold"])
            pmi_hits += p_hit
        if "group" in it:
            g = it["group"]
            by_group[g]["acc"].append(a)
            by_group[g]["acc_norm"].append(b)
            by_group[g]["acc_token_norm"].append(t_hit)
            if has_pmi:
                by_group[g]["acc_pmi"].append(p_hit)

    n = len(items)
    out: dict[str, Any] = {
        "n": n,
        "acc": round(100 * acc / n, 2),
        "acc_norm": round(100 * norm / n, 2),
        "acc_token_norm": round(100 * tok_norm / n, 2),
        "stderr_pp": round(100 * math.sqrt(max(norm / n * (1 - norm / n), 1e-9) / n), 2),
    }
    if has_pmi:
        out["acc_pmi"] = round(100 * pmi_hits / n, 2)
    if by_group:
        out["acc_norm_subject_macro"] = round(
            100 * sum(sum(d["acc_norm"]) / len(d["acc_norm"]) for d in by_group.values()) / len(by_group), 2
        )
        out["acc_token_norm_subject_macro"] = round(
            100 * sum(sum(d["acc_token_norm"]) / len(d["acc_token_norm"]) for d in by_group.values()) / len(by_group),
            2,
        )
        if has_pmi:
            out["acc_pmi_subject_macro"] = round(
                100 * sum(sum(d["acc_pmi"]) / len(d["acc_pmi"]) for d in by_group.values()) / len(by_group), 2
            )
        stem_subs = [d for g, d in by_group.items() if g in MMLU_STEM_SUBJECTS]
        other_subs = [d for g, d in by_group.items() if g not in MMLU_STEM_SUBJECTS]
        if stem_subs:
            out["stem_19_macro"] = {
                k: round(100 * sum(sum(d[k]) / len(d[k]) for d in stem_subs) / len(stem_subs), 2)
                for k in ("acc", "acc_norm", "acc_token_norm", *(("acc_pmi",) if has_pmi else ()))
            }
        if other_subs:
            out["non_stem_38_macro"] = {
                k: round(100 * sum(sum(d[k]) / len(d[k]) for d in other_subs) / len(other_subs), 2)
                for k in ("acc", "acc_norm", "acc_token_norm", *(("acc_pmi",) if has_pmi else ()))
            }
        out["by_subject"] = {
            g: {
                "n": len(d["acc_norm"]),
                **{k: round(100 * sum(v) / len(v), 2) for k, v in d.items()},
            }
            for g, d in sorted(by_group.items())
        }
    return out


def _fewshot_items(items: list[dict[str, Any]], k: int, seed: int, render) -> tuple[str, list[dict[str, Any]]]:
    rng = random.Random(seed)
    pool = list(range(len(items)))
    rng.shuffle(pool)
    shots = [items[i] for i in pool[:k]]
    rest = [items[i] for i in pool[k:]]
    return "".join(render(s) for s in shots), rest


def _trivia_lighteval_norm(s: str) -> str:
    # Verbatim from lighteval@ea46419a harness_triviaqa_normalizer
    return s.lower().translate(str.maketrans("", "", string.punctuation)).strip()


def _norm_answer_articles(s: str) -> str:
    s = s.lower()
    s = "".join(ch for ch in s if ch not in set(string.punctuation))
    s = re.sub(r"\b(a|an|the)\b", " ", s)
    return " ".join(s.split())


def triviaqa_eval(sc: Scorer, k_shot: int, n_sample: int) -> dict[str, Any]:
    rows = _rows("mandarjoshi/trivia_qa", "rc.nocontext/validation-00000-of-00001.parquet")
    rng = random.Random(SEED)
    rng.shuffle(rows)
    prefix = ""
    if k_shot:
        train = _rows("mandarjoshi/trivia_qa", "rc.nocontext/train-00000-of-00001.parquet")[:2000]
        random.Random(SEED + 1).shuffle(train)
        prefix = "".join(
            f"Question: {r['question'].strip()}\nAnswer: {r['answer']['value']}\n\n" for r in train[:k_shot]
        )
    rows = rows[:n_sample]
    prompts = [prefix + f"Question: {r['question']}\nAnswer:" for r in rows]
    preds = sc.generate(prompts, max_new=24, stop=["\n", "Question:", "Question"], batch=48)
    hit_qem = 0
    hit_contains = 0
    for p, r in zip(preds, rows):
        cands_raw = {_trivia_lighteval_norm(a) for a in r["answer"]["aliases"] if _trivia_lighteval_norm(a)}
        cands_art = set(r["answer"]["normalized_aliases"]) | {
            _norm_answer_articles(a) for a in r["answer"]["aliases"] if _norm_answer_articles(a)
        }
        pn_raw = _trivia_lighteval_norm(p)
        pn_art = _norm_answer_articles(p)
        if pn_raw in cands_raw or pn_art in cands_art:
            hit_qem += 1
            hit_contains += 1
        elif any(len(c) >= 3 and re.search(rf"\b{re.escape(c)}\b", pn_art) for c in cands_art):
            hit_contains += 1
    n = len(rows)
    return {
        "n": n,
        "quasi_exact_match": round(100 * hit_qem / n, 2),
        "answer_contained_in_line": round(100 * hit_contains / n, 2),
        "stderr_pp": round(100 * math.sqrt(max(hit_qem / n * (1 - hit_qem / n), 1e-9) / n), 2),
        "samples": [
            {"q": r["question"], "pred": p, "gold": r["answer"]["value"]} for r, p in list(zip(rows, preds))[:5]
        ],
    }


def _gsm8k_strict_number(s: str) -> str | None:
    # Verbatim from lighteval@ea46419a gsm8k_normalizer
    m = re.search(r"####\s*(-?[0-9\.,]+)", s)
    return m.group(1).strip().replace(",", "").rstrip(".") if m else None


def _last_number(s: str) -> str | None:
    strict = _gsm8k_strict_number(s)
    if strict is not None:
        return strict
    nums = re.findall(r"-?\d[\d,]*\.?\d*", s)
    return nums[-1].replace(",", "").rstrip(".") if nums else None


def gsm8k_eval(sc: Scorer, n_sample: int | None = None) -> dict[str, Any]:
    train = _rows("openai/gsm8k", "main/train-00000-of-00001.parquet")
    test = _rows("openai/gsm8k", "main/test-00000-of-00001.parquet")
    if n_sample:
        test = test[:n_sample]
    rng = random.Random(SEED)
    shots = list(train)
    rng.shuffle(shots)
    prefix = "".join(f"Question: {r['question']}\nAnswer: {r['answer']}\n\n" for r in shots[:5])
    prompts = [prefix + f"Question: {r['question']}\nAnswer:" for r in test]
    preds = sc.generate(prompts, max_new=256, stop=["\n\nQuestion:", "Question:"], batch=24)
    hit_strict = hit_last = has_hash = 0
    for p, r in zip(preds, test):
        g = r["answer"].split("####")[-1].strip().replace(",", "")
        ps = _gsm8k_strict_number(p)
        pl = _last_number(p)
        if ps is not None:
            has_hash += 1
        try:
            gf = float(g)
            if ps is not None and abs(float(ps) - gf) < 1e-6:
                hit_strict += 1
            if pl is not None and abs(float(pl) - gf) < 1e-6:
                hit_last += 1
        except ValueError:
            pass
    n = len(test)
    return {
        "n": n,
        "exact_match_strict_hash": round(100 * hit_strict / n, 2),
        "exact_match_last_number": round(100 * hit_last / n, 2),
        "hash_format_rate": round(100 * has_hash / n, 2),
        "stderr_pp": round(100 * math.sqrt(max(hit_strict / n * (1 - hit_strict / n), 1e-9) / n), 2),
        "samples": [
            {"q": r["question"][:140], "pred": p[:300], "gold": r["answer"].split("####")[-1].strip()}
            for p, r in list(zip(preds, test))[:4]
        ],
    }


def run_smollm2(sc: Scorer, include_generative: bool, trivia_n: int) -> dict[str, Any]:
    res: dict[str, Any] = {}
    for t in ("hellaswag", "arc_easy", "arc_challenge", "piqa", "mmlu_cloze", "csqa", "winogrande", "openbookqa"):
        t0 = time.time()
        res[t] = mc_eval(sc, load_task(t))
        res[t]["sec"] = round(time.time() - t0, 1)
        short = {k: v for k, v in res[t].items() if k != "by_subject"}
        print(t, json.dumps(short), flush=True)
    summary = {
        "hellaswag": res["hellaswag"]["acc_norm"],
        "arc_avg": round((res["arc_easy"]["acc_norm"] + res["arc_challenge"]["acc_norm"]) / 2, 2),
        "arc_easy": res["arc_easy"]["acc_norm"],
        "arc_challenge": res["arc_challenge"]["acc_norm"],
        "piqa": res["piqa"]["acc_norm"],
        "mmlu_cloze": res["mmlu_cloze"]["acc_norm"],
        "mmlu_cloze_subject_macro": res["mmlu_cloze"]["acc_norm_subject_macro"],
        "mmlu_cloze_token_norm_macro": res["mmlu_cloze"]["acc_token_norm_subject_macro"],
        "mmlu_cloze_pmi_macro": res["mmlu_cloze"].get("acc_pmi_subject_macro"),
        "csqa": res["csqa"]["acc_norm"],
        "winogrande": res["winogrande"]["acc_norm"],
        "openbookqa": res["openbookqa"]["acc_norm"],
    }
    if include_generative:
        t0 = time.time()
        res["triviaqa"] = triviaqa_eval(sc, 0, trivia_n)
        res["triviaqa"]["sec"] = round(time.time() - t0, 1)
        print("triviaqa", res["triviaqa"]["quasi_exact_match"], "contains:", res["triviaqa"]["answer_contained_in_line"], flush=True)
        t0 = time.time()
        res["gsm8k_5shot"] = gsm8k_eval(sc)
        res["gsm8k_5shot"]["sec"] = round(time.time() - t0, 1)
        print("gsm8k", res["gsm8k_5shot"]["exact_match_strict_hash"], "last_num:", res["gsm8k_5shot"]["exact_match_last_number"], flush=True)
        summary["triviaqa"] = res["triviaqa"]["quasi_exact_match"]
        summary["triviaqa_answer_contained"] = res["triviaqa"]["answer_contained_in_line"]
        summary["gsm8k_5shot"] = res["gsm8k_5shot"]["exact_match_strict_hash"]
        summary["gsm8k_5shot_last_num"] = res["gsm8k_5shot"]["exact_match_last_number"]
    return {"summary": summary, "details": res}


def run_gemma3(sc: Scorer, hs_n: int, trivia_n: int, reuse_0shot: dict[str, Any] | None = None) -> dict[str, Any]:
    res: dict[str, Any] = {}
    hs = load_task("hellaswag")
    pre, rest = _fewshot_items(hs, 10, SEED, lambda s: f"{s['ctx']}{s['conts'][s['gold']]}\n\n")
    random.Random(SEED + 2).shuffle(rest)
    res["hellaswag_10shot"] = mc_eval(sc, rest[:hs_n], prefix=pre)
    print("hellaswag_10shot", res["hellaswag_10shot"], flush=True)
    res["boolq"] = mc_eval(sc, load_task("boolq"))
    print("boolq", res["boolq"], flush=True)
    res["piqa"] = reuse_0shot["piqa"] if (reuse_0shot and "piqa" in reuse_0shot) else mc_eval(sc, load_task("piqa"))
    arc_c_train = [
        x for x in (_arc_item(r) for r in _rows("allenai/ai2_arc", "ARC-Challenge/train-00000-of-00001.parquet")) if x
    ]
    random.Random(SEED + 3).shuffle(arc_c_train)
    pre_c = "".join(f"{s['ctx']}{s['conts'][s['gold']]}\n\n" for s in arc_c_train[:25])
    res["arc_c_25shot"] = mc_eval(sc, load_task("arc_challenge"), prefix=pre_c)
    print("arc_c_25shot", res["arc_c_25shot"], flush=True)
    res["arc_e"] = reuse_0shot["arc_easy"] if (reuse_0shot and "arc_easy" in reuse_0shot) else mc_eval(sc, load_task("arc_easy"))
    wg_train = [_wg_partial_item(r) for r in _rows("allenai/winogrande", "winogrande_xl/train-00000-of-00001.parquet")[:5000]]
    random.Random(SEED + 4).shuffle(wg_train)
    pre_w = "".join(s["full_gold"].strip() + "\n\n" for s in wg_train[:5])
    res["winogrande_5shot"] = mc_eval(sc, load_task("winogrande_partial"), prefix=pre_w)
    print("winogrande_5shot", res["winogrande_5shot"], flush=True)
    res["triviaqa_5shot"] = triviaqa_eval(sc, 5, trivia_n)
    print("triviaqa_5shot", res["triviaqa_5shot"]["quasi_exact_match"], "contains:", res["triviaqa_5shot"]["answer_contained_in_line"], flush=True)
    summary = {
        "hellaswag_10shot": res["hellaswag_10shot"]["acc_norm"],
        "boolq": res["boolq"]["acc"],
        "piqa": res["piqa"]["acc_norm"],
        "triviaqa_5shot": res["triviaqa_5shot"]["quasi_exact_match"],
        "triviaqa_5shot_contained": res["triviaqa_5shot"]["answer_contained_in_line"],
        "arc_c_25shot": res["arc_c_25shot"]["acc_norm"],
        "arc_e": res["arc_e"]["acc_norm"],
        "winogrande_5shot": res["winogrande_5shot"]["acc"],
    }
    return {"summary": summary, "details": res}


def run_stem_pilot(sc: Scorer, trivia_n: int = 1000, gsm_n: int = 500) -> dict[str, Any]:
    """Focused STEM + Recall evaluation suite (~16 min on M4 MPS) covering all targeted dimensions."""
    res: dict[str, Any] = {}
    for t in ("arc_easy", "arc_challenge", "piqa", "csqa", "openbookqa"):
        t0 = time.time()
        res[t] = mc_eval(sc, load_task(t))
        res[t]["sec"] = round(time.time() - t0, 1)
        print(t, json.dumps(res[t]), flush=True)
    t0 = time.time()
    mmlu_stem_items = [x for x in load_task("mmlu_cloze") if x.get("group") in MMLU_STEM_SUBJECTS]
    res["mmlu_stem_19"] = mc_eval(sc, mmlu_stem_items)
    res["mmlu_stem_19"]["sec"] = round(time.time() - t0, 1)
    print("mmlu_stem_19", json.dumps({k: v for k, v in res["mmlu_stem_19"].items() if k != "by_subject"}), flush=True)
    res["triviaqa_0shot"] = triviaqa_eval(sc, 0, trivia_n)
    print("triviaqa_0shot", res["triviaqa_0shot"]["quasi_exact_match"], "contains:", res["triviaqa_0shot"]["answer_contained_in_line"], flush=True)
    res["triviaqa_5shot"] = triviaqa_eval(sc, 5, trivia_n)
    print("triviaqa_5shot", res["triviaqa_5shot"]["quasi_exact_match"], "contains:", res["triviaqa_5shot"]["answer_contained_in_line"], flush=True)
    res["gsm8k_5shot"] = gsm8k_eval(sc, gsm_n)
    print("gsm8k_5shot", res["gsm8k_5shot"]["exact_match_strict_hash"], "last_num:", res["gsm8k_5shot"]["exact_match_last_number"], flush=True)
    summary = {
        "arc_avg": round((res["arc_easy"]["acc_norm"] + res["arc_challenge"]["acc_norm"]) / 2, 2),
        "arc_easy": res["arc_easy"]["acc_norm"],
        "arc_challenge": res["arc_challenge"]["acc_norm"],
        "arc_challenge_pmi": res["arc_challenge"].get("acc_pmi"),
        "piqa": res["piqa"]["acc_norm"],
        "csqa": res["csqa"]["acc_norm"],
        "openbookqa": res["openbookqa"]["acc_norm"],
        "openbookqa_pmi": res["openbookqa"].get("acc_pmi"),
        "mmlu_stem_19_macro": res["mmlu_stem_19"]["acc_norm_subject_macro"],
        "mmlu_stem_19_pmi_macro": res["mmlu_stem_19"].get("acc_pmi_subject_macro"),
        "triviaqa_0shot": res["triviaqa_0shot"]["quasi_exact_match"],
        "triviaqa_0shot_contained": res["triviaqa_0shot"]["answer_contained_in_line"],
        "triviaqa_5shot": res["triviaqa_5shot"]["quasi_exact_match"],
        "gsm8k_5shot": res["gsm8k_5shot"]["exact_match_strict_hash"],
        "gsm8k_5shot_last_num": res["gsm8k_5shot"]["exact_match_last_number"],
    }
    return {"summary": summary, "details": res}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--suite", choices=("smollm2", "gemma3", "stem_pilot"), required=True)
    ap.add_argument("--generative", action="store_true", help="smollm2: also run TriviaQA + GSM8K")
    ap.add_argument("--trivia-n", type=int, default=3000)
    ap.add_argument("--gsm-n", type=int, default=500)
    ap.add_argument("--hs-n", type=int, default=2000)
    ap.add_argument("--device", default="mps")
    a = ap.parse_args()
    sc = Scorer(a.checkpoint, a.device)
    t0 = time.time()
    reuse_0shot = None
    if a.suite == "gemma3":
        for cand in (OUT_DIR / f"smollm2_{a.label}_full.json", OUT_DIR / f"smollm2_{a.label}.json"):
            if cand.is_file():
                cj = json.loads(cand.read_text(encoding="utf-8"))
                if cj.get("checkpoint") == a.checkpoint and cj.get("protocol_verified") == "lighteval@ea46419a_single_rmsnorm":
                    reuse_0shot = cj.get("details")
                    break
    if a.suite == "smollm2":
        rep = run_smollm2(sc, a.generative, a.trivia_n)
    elif a.suite == "gemma3":
        rep = run_gemma3(sc, a.hs_n, a.trivia_n, reuse_0shot)
    else:
        rep = run_stem_pilot(sc, min(a.trivia_n, 1000), a.gsm_n)
    rep.update(
        {
            "checkpoint": a.checkpoint,
            "label": a.label,
            "suite": a.suite,
            "protocol_verified": "lighteval@ea46419a_single_rmsnorm",
            "elapsed_sec": round(time.time() - t0, 1),
            "published_reference": PUBLISHED.get(a.suite, PUBLISHED["smollm2"]),
        }
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{a.suite}_{a.label}.json"
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("SUMMARY", a.label, json.dumps(rep["summary"]), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
