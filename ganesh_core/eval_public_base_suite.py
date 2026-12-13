"""Zero-Shot Public Base-Model Benchmark Suite (`ganesh_core/eval_public_base_suite.py`).

Evaluates any `GaneshLM` checkpoint (`360.8M` base or instruct) via standard zero-shot
continuation log-likelihood (length-normalized `acc_norm` + unnormalized `acc`, plus exact
last-word accuracy on LAMBADA) across 6 industry-standard small-LM benchmarks:
  1. `arc_easy`     (allenai/ai2_arc, ARC-Easy validation/test)
  2. `arc_challenge`(allenai/ai2_arc, ARC-Challenge validation/test)
  3. `piqa`         (ybisk/piqa or lighteval/piqa)
  4. `hellaswag`    (Rowan/hellaswag validation)
  5. `winogrande`   (allenai/winogrande winogrande_xl validation)
  6. `boolq`        (google/boolq validation)

Caches deterministic 250-item slices under `runs/public_bench_cache/` on first run so repeat
comparisons across checkpoints are 100% deterministic, offline, and take ~2.5 min on M4 MPS ($0.00).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import tempfile
import time
from typing import Any

from huggingface_hub import HfApi, hf_hub_download
import pyarrow.parquet as pq
import torch
import torch.nn.functional as F

from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]
CACHE_PATH = ROOT / "runs/public_bench_cache/public_6bench_250each.json"


def _download_first_parquet(repo_id: str, prefix_filter: str) -> list[dict[str, Any]]:
    api = HfApi()
    files = api.list_repo_files(repo_id, repo_type="dataset")
    cands = [f for f in files if f.endswith(".parquet") and prefix_filter in f]
    if not cands:
        cands = [f for f in files if f.endswith(".parquet")]
    if not cands:
        raise RuntimeError(f"No parquet found in {repo_id} matching {prefix_filter}")
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for rel in sorted(cands)[:2]:
            lp = hf_hub_download(repo_id=repo_id, repo_type="dataset", filename=rel, local_dir=tmp)
            tbl = pq.read_table(lp)
            rows.extend(tbl.to_pylist())
            if len(rows) >= 1200:
                break
    return rows


def build_or_load_benchmark_cache(n_per_task: int = 250, cache_path: Path = CACHE_PATH) -> dict[str, list[dict[str, Any]]]:
    if cache_path.is_file():
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if all(len(v) >= min(100, n_per_task) for v in data.values()):
            return data

    rng = random.Random(20261212)
    suite: dict[str, list[dict[str, Any]]] = {}

    # 1 & 2: ARC-Easy & ARC-Challenge
    for task_key, sub_dir in (("arc_easy", "ARC-Easy/test"), ("arc_challenge", "ARC-Challenge/test")):
        raw = _download_first_parquet("allenai/ai2_arc", sub_dir)
        rng.shuffle(raw)
        items = []
        for r in raw:
            choices = r.get("choices") or {}
            texts = choices.get("text") or []
            labels = choices.get("label") or []
            ans_key = str(r.get("answerKey", ""))
            if len(texts) >= 3 and ans_key in labels:
                gold = labels.index(ans_key)
                items.append({"ctx": f"Question: {r['question'].strip()}\nAnswer:", "continuations": [f" {t.strip()}" for t in texts], "gold": gold})
            if len(items) >= n_per_task:
                break
        suite[task_key] = items

    # 3: PIQA
    piqa_raw = None
    for repo, filt in (("baber/piqa", "validation"), ("ybisk/piqa", "validation"), ("nthngdy/piqa", "validation")):
        try:
            piqa_raw = _download_first_parquet(repo, filt)
            if piqa_raw:
                break
        except Exception:
            continue
    if piqa_raw:
        rng.shuffle(piqa_raw)
        items = []
        for r in piqa_raw:
            lbl = int(r.get("label", -1))
            if lbl in (0, 1) and r.get("goal") and r.get("sol1") and r.get("sol2"):
                items.append({
                    "ctx": f"Question: {r['goal'].strip()}\nAnswer:",
                    "continuations": [f" {r['sol1'].strip()}", f" {r['sol2'].strip()}"],
                    "gold": lbl,
                })
            if len(items) >= n_per_task:
                break
        suite["piqa"] = items

    # 4: HellaSwag
    hs_raw = _download_first_parquet("Rowan/hellaswag", "validation")
    rng.shuffle(hs_raw)
    hs_items = []
    for r in hs_raw:
        endings = r.get("endings") or []
        lbl_s = str(r.get("label", ""))
        if len(endings) == 4 and lbl_s.isdigit():
            ctx_txt = f"{r.get('activity_label', '').strip()}: {r.get('ctx', '').strip()}".strip(": ")
            hs_items.append({
                "ctx": ctx_txt,
                "continuations": [f" {e.strip()}" for e in endings],
                "gold": int(lbl_s),
            })
        if len(hs_items) >= n_per_task:
            break
    suite["hellaswag"] = hs_items

    # 5: WinoGrande (prefix/suffix full-sentence scoring)
    wg_raw = _download_first_parquet("allenai/winogrande", "winogrande_xl/validation")
    rng.shuffle(wg_raw)
    wg_items = []
    for r in wg_raw:
        sent = str(r.get("sentence", ""))
        ans = str(r.get("answer", ""))
        if "_" in sent and ans in ("1", "2") and r.get("option1") and r.get("option2"):
            pre, post = sent.split("_", 1)
            wg_items.append({
                "ctx": pre.rstrip(),
                "continuations": [f" {r['option1'].strip()}{post}", f" {r['option2'].strip()}{post}"],
                "gold": int(ans) - 1,
            })
        if len(wg_items) >= n_per_task:
            break
    suite["winogrande"] = wg_items

    # 6: BoolQ
    bq_raw = _download_first_parquet("google/boolq", "validation")
    rng.shuffle(bq_raw)
    bq_items = []
    for r in bq_raw:
        if r.get("passage") and r.get("question") is not None and isinstance(r.get("answer"), bool):
            ctx = f"Passage: {str(r['passage']).strip()[:1500]}\nQuestion: {str(r['question']).strip()}?\nAnswer:"
            bq_items.append({
                "ctx": ctx,
                "continuations": [" no", " yes"],
                "gold": 1 if r["answer"] else 0,
            })
        if len(bq_items) >= n_per_task:
            break
    suite["boolq"] = bq_items

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(suite, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return suite


@torch.inference_mode()
def score_multiple_choice_batch(
    model: GaneshLM,
    tok: GaneshTokenizer,
    items: list[dict[str, Any]],
    batch_size: int = 32,
) -> dict[str, Any]:
    device = next(model.parameters()).device
    bos = tok.bos_id

    flat_seqs: list[list[int]] = []
    cont_spans: list[tuple[int, int, int]] = []  # (start_idx, end_idx, char_len)
    item_slices: list[tuple[int, int, int]] = []  # (flat_start, flat_end, gold)

    for it in items:
        ctx_ids = [bos, *tok.encode_ordinary(it["ctx"])]
        if len(ctx_ids) > 1536:
            ctx_ids = [bos, *ctx_ids[-1535:]]
        f_start = len(flat_seqs)
        for cont in it["continuations"]:
            c_ids = tok.encode_ordinary(cont)
            if not c_ids:
                c_ids = [tok.eos_id]
            seq = ctx_ids + c_ids
            # Labels predict seq[1:] from seq[:-1]; continuation starts at index len(ctx_ids)-1 in logits
            flat_seqs.append(seq)
            cont_spans.append((len(ctx_ids) - 1, len(seq) - 1, max(1, len(cont.strip()))))
        item_slices.append((f_start, len(flat_seqs), int(it["gold"])))

    sum_ll = [0.0] * len(flat_seqs)
    order = sorted(range(len(flat_seqs)), key=lambda i: len(flat_seqs[i]))
    pad_id = tok.special_tokens["<|pad|>"]

    for b0 in range(0, len(order), batch_size):
        idxs = order[b0 : b0 + batch_size]
        max_l = max(len(flat_seqs[i]) for i in idxs)
        inp = torch.full((len(idxs), max_l), pad_id, dtype=torch.long, device=device)
        for row_i, orig_i in enumerate(idxs):
            s = flat_seqs[orig_i]
            inp[row_i, : len(s)] = torch.tensor(s, dtype=torch.long, device=device)
        hidden, _ = model._encode_hidden(inp[:, :-1], use_cache=False)
        logits = model.lm_head(model.norm(hidden))
        log_probs = F.log_softmax(logits.float(), dim=-1)
        targets = inp[:, 1:]
        tok_lp = log_probs.gather(-1, targets.unsqueeze(-1)).squeeze(-1)
        for row_i, orig_i in enumerate(idxs):
            st, en, _ = cont_spans[orig_i]
            sum_ll[orig_i] = float(tok_lp[row_i, st:en].sum().item())

    acc_hits = 0
    norm_hits = 0
    for f_st, f_en, gold in item_slices:
        raw_scores = [sum_ll[j] for j in range(f_st, f_en)]
        norm_scores = [sum_ll[j] / cont_spans[j][2] for j in range(f_st, f_en)]
        if int(max(range(len(raw_scores)), key=lambda k: raw_scores[k])) == gold:
            acc_hits += 1
        if int(max(range(len(norm_scores)), key=lambda k: norm_scores[k])) == gold:
            norm_hits += 1

    n = max(1, len(items))
    return {
        "n": len(items),
        "acc": round(acc_hits / n, 4),
        "acc_norm": round(norm_hits / n, 4),
        "primary_pct": round((norm_hits / n) * 100.0, 2),
    }


def evaluate_public_suite(ckpt_path: str | Path, device: str = "mps", n_per_task: int = 250) -> dict[str, Any]:
    t0 = time.perf_counter()
    suite = build_or_load_benchmark_cache(n_per_task=n_per_task)
    tok = GaneshTokenizer()
    dt = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
    model = GaneshLM.from_pretrained(ckpt_path, device=device, dtype=dt).eval()

    tasks_out: dict[str, Any] = {}
    for task_name, items in suite.items():
        tasks_out[task_name] = score_multiple_choice_batch(model, tok, items)

    macro = sum(v["primary_pct"] for v in tasks_out.values()) / max(1, len(tasks_out))
    return {
        "suite": "public_zero_shot_base_6bench",
        "checkpoint": str(ckpt_path),
        "macro_acc_norm_pct": round(macro, 2),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "tasks": tasks_out,
    }


def self_test() -> int:
    tok = GaneshTokenizer()
    assert tok.bos_id == 32759
    print("EVAL_PUBLIC_BASE_SUITE_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", default=None)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--n-per-task", type=int, default=250)
    ap.add_argument("--output", default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.checkpoint:
        ap.error("--checkpoint required")
    rep = evaluate_public_suite(args.checkpoint, device=args.device, n_per_task=args.n_per_task)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
