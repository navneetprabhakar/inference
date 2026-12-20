"""On-Policy RSO-DPO Preference Builder for `ganesh-stem` (`360.8M`).

Samples live Turn-1 and Turn-2 rollouts (`temperature=0.7`) from `checkpoints/ganesh-stem-360m-sft-v1`
on held-out/train STEM problems (`datasets/sft_ganesh_stem_v1/val.jsonl` or `train.jsonl` slice — strictly
zero overlap with `MATH-500`, `GSM8K test`, `MMLU test`, or `Precision Gate 40`), grades every rollout with
`ganesh_core.stem_verifier`, and writes `audit_dpo_row`-validated single-decision preference pairs to
`datasets/dpo_ganesh_stem_v1/{train.jsonl,val.jsonl}` for local `$0.00` M4 MPS anchored DPO (`ganesh_core.dpo`).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import time
from typing import Any

import torch

from ganesh_core.data_audit import audit_dpo_row
from ganesh_core.model import GaneshConfig, GaneshLM
from ganesh_core.stem_verifier import (
    PYTHON_STEM_TOOL,
    execute_python_stem,
    extract_last_boxed,
    verify_stem_answer,
)
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]


@torch.no_grad()
def sample_assistant_turn(
    model: GaneshLM,
    tok: GaneshTokenizer,
    prompt_messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    _device: torch.device,
    *,
    max_new_tokens: int = 384,
    temperature: float = 0.75,
    top_p: float = 0.92,
) -> dict[str, Any]:
    enc = tok.encode_chat(prompt_messages, tools=tools, for_generation=True)
    prompt_ids = list(enc["input_ids"])
    max_ctx = model.config.max_seq_len
    if len(prompt_ids) >= max_ctx - max_new_tokens - 8:
        prompt_ids = prompt_ids[-(max_ctx - max_new_tokens - 8) :]
    gen = model.generate(
        prompt_ids,
        max_new_tokens=max_new_tokens,
        eos_id=tok.eos_id,
        temperature=temperature,
        top_p=top_p,
        no_repeat_ngram_size=0,
    )
    parsed = tok.parse_assistant_turn(gen)
    turn: dict[str, Any] = {"role": "assistant"}
    if parsed.get("thought"):
        turn["thought"] = parsed["thought"]
    if parsed.get("kind") == "tool_call" and isinstance(parsed.get("tool_call"), dict):
        turn["tool_call"] = parsed["tool_call"]
    else:
        turn["content"] = parsed.get("content") or parsed.get("raw") or "Unable to determine."
    return turn


def make_contrastive_fallback_rejected(
    chosen: dict[str, Any],
    cat: str,
    rng: random.Random,
    *,
    has_tools: bool = True,
) -> dict[str, Any]:
    """Deterministic hard-negative STEM turn used only when all on-policy rollouts succeed, preserving Tools-Off vs Tools-On separation."""
    is_abstain = ("missing_var" in cat) or ("abstain" in cat)
    if not has_tools:
        # Tools-Off CoT mode: NEVER emit a tool_call (rejected must violate CoT accuracy or format)
        if is_abstain:
            return {
                "role": "assistant",
                "thought": "Assume missing value arbitrarily as 10 instead of asking.",
                "content": "Assuming a value of 10 for the missing quantity, the result is \\boxed{500}.",
            }
        c_txt = str(chosen.get("content") or "")
        b_val = extract_last_boxed(c_txt) or ""
        if b_val.strip().upper() in ("A", "B", "C", "D"):
            wrong_l = rng.choice([x for x in ("A", "B", "C", "D") if x != b_val.strip().upper()])
            return {
                "role": "assistant",
                "thought": "Guess without checking the options carefully or omit boxed format.",
                "content": f"By rough elimination, option {wrong_l} looks plausible.",
            }
        guess = rng.choice(["42", "12.5", "0", "-1", "99"])
        return {
            "role": "assistant",
            "thought": "Skip intermediate steps and write an unboxed rough guess.",
            "content": f"The answer is roughly {guess}.",
        }
    if chosen.get("tool_call") is not None:
        # Tools-On quantitative TIR: contrast against unverified mental arithmetic guess without tool
        guess = rng.choice(["42", "12.5", "0", "-1", "3.14", "100"])
        return {
            "role": "assistant",
            "thought": "Skip Python verification and estimate mentally.",
            "content": f"Estimating mentally without running Python, the value is approximately \\boxed{{{guess}}}.",
        }
    if is_abstain:
        # Tools-On missing variable: contrast against hallucinating an arbitrary mass/resistance in Python
        return {
            "role": "assistant",
            "thought": "Assume missing parameters arbitrarily as 10 and run Python.",
            "tool_call": {"name": "python_stem_exec", "arguments": {"code": "print(0.5 * 10 * 10**2)"}},
        }
    # Tools-On conceptual/MCQ no-tool reference: contrast against spurious Python execution
    return {
        "role": "assistant",
        "thought": "Call Python unnecessarily on a conceptual question.",
        "tool_call": {"name": "python_stem_exec", "arguments": {"code": "print(1 + 1)"}},
    }


def collect_onpolicy_stem_dpo(
    checkpoint: Path,
    sft_train_jsonl: Path,
    out_dir: Path,
    *,
    num_candidates: int = 360,
    k_samples: int = 2,
    seq_len: int = 2048,
    device_str: str = "mps",
    seed: int = 2026121518,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    tok = GaneshTokenizer()
    rng = random.Random(seed)

    pool: list[dict[str, Any]] = []
    with sft_train_jsonl.open("r", encoding="utf-8") as fh:
        for idx, ln in enumerate(fh):
            if idx >= 25_000:
                break
            row = json.loads(ln)
            if row.get("category") != "identity_anchor":
                pool.append(row)
    rng.shuffle(pool)
    candidates = pool[:num_candidates]

    device = torch.device(device_str if (device_str != "mps" or torch.backends.mps.is_available()) else "cpu")
    model = GaneshLM.from_pretrained(checkpoint, device=device, dtype=torch.bfloat16 if device.type in ("mps", "cuda") else torch.float32)
    model.eval()

    pairs: list[dict[str, Any]] = []
    live_rejects = 0
    hard_fallback_rejects = 0

    for idx_c, row in enumerate(candidates, 1):
        msgs = row["messages"]
        tools = row.get("tools")
        has_tools = bool(tools)
        cat = str(row.get("contract_cell") or row.get("category", "stem"))
        is_abstain = ("missing_var" in cat) or ("abstain" in cat) or ("missing_var" in str(row.get("category", "")))
        if len(msgs) == 7 and msgs[3].get("role") == "tool" and msgs[4].get("role") == "assistant" and msgs[4].get("tool_call"):
            # 2-turn Python ERROR -> Fixed Python supervision pair!
            prompt_err = msgs[:4]
            gold_fix = msgs[4]
            gold_out = str(msgs[5].get("content") or "")
            cand_fix = sample_assistant_turn(model, tok, prompt_err, tools, device, max_new_tokens=320, temperature=0.75)
            rej_fix: dict[str, Any] | None = None
            is_live_fix = False
            tc_f = cand_fix.get("tool_call")
            if not isinstance(tc_f, dict) or tc_f.get("name") != "python_stem_exec":
                rej_fix = cand_fix
                is_live_fix = True
            else:
                res_f = execute_python_stem(str((tc_f.get("arguments") or {}).get("code", "")), timeout_sec=0.8, use_subproc=False)
                if (not res_f["ok"]) or (not res_f["output"].strip()) or (gold_out and not verify_stem_answer(res_f["output"], gold_out)):
                    rej_fix = cand_fix
                    is_live_fix = True
            if rej_fix is None or rej_fix == gold_fix:
                rej_fix = {
                    "role": "assistant",
                    "thought": "Stop debugging and guess an approximate answer.",
                    "content": "Since the script hit an error, estimating directly gives \\boxed{0}.",
                }
            dpo_fix = {
                "category": "tir_error_fix",
                "tools": tools,
                "prompt_messages": prompt_err,
                "chosen": gold_fix,
                "rejected": rej_fix,
            }
            if audit_dpo_row(dpo_fix, tok, max_seq_len=seq_len)[0]:
                pairs.append(dpo_fix)
                if is_live_fix:
                    live_rejects += 1
                else:
                    hard_fallback_rejects += 1
            continue
        if len(msgs) < 3 or msgs[2].get("role") != "assistant":
            continue
        prompt1 = msgs[:2]
        gold_turn1 = msgs[2]
        gold_final_txt = msgs[-1].get("content", "") if msgs[-1].get("role") == "assistant" else ""
        gold_box = "" if is_abstain else (extract_last_boxed(gold_final_txt) or gold_final_txt)

        found_rejected: dict[str, Any] | None = None
        for s_i in range(k_samples):
            cand_t1 = sample_assistant_turn(
                model, tok, prompt1, tools, device,
                max_new_tokens=320, temperature=0.75 + 0.15 * s_i,
            )
            if cand_t1 == gold_turn1:
                continue
            if gold_turn1.get("tool_call") is not None:
                # Quantitative problem: rejected if it skipped tool OR tool fails OR tool output disagrees with gold
                tc = cand_t1.get("tool_call")
                if not isinstance(tc, dict) or tc.get("name") != "python_stem_exec":
                    found_rejected = cand_t1
                    break
                code_s = str((tc.get("arguments") or {}).get("code", ""))
                res = execute_python_stem(code_s, timeout_sec=0.8, use_subproc=False)
                gold_tool_out = msgs[3].get("content", "") if len(msgs) > 3 and msgs[3].get("role") == "tool" else ""
                if (not res["ok"]) or (not res["output"]) or (
                    gold_tool_out and not verify_stem_answer(res["output"], gold_tool_out) and not verify_stem_answer(res["output"], gold_box)
                ):
                    found_rejected = cand_t1
                    break
            else:
                # Conceptual / missing-variable problem: rejected if it spuriously called a tool OR gave wrong boxed letter
                if cand_t1.get("tool_call") is not None:
                    found_rejected = cand_t1
                    break
                c_txt = str(cand_t1.get("content", ""))
                if is_abstain:
                    c_low = c_txt.lower()
                    valid_abstain = (
                        extract_last_boxed(c_txt) is None
                        and ("?" in c_txt or "missing" in c_low or "need" in c_low or "provide" in c_low or "specify" in c_low or "given" in c_low)
                    )
                    if not valid_abstain:
                        found_rejected = cand_t1
                        break
                elif gold_box and not verify_stem_answer(c_txt, gold_box):
                    found_rejected = cand_t1
                    break

        is_live_t1 = found_rejected is not None
        if not is_live_t1:
            found_rejected = make_contrastive_fallback_rejected(gold_turn1, cat, rng, has_tools=has_tools)

        dpo_item = {
            "category": cat,
            "tools": tools,
            "prompt_messages": prompt1,
            "chosen": gold_turn1,
            "rejected": found_rejected,
        }
        ok_dpo, _ = audit_dpo_row(dpo_item, tok, max_seq_len=seq_len)
        if ok_dpo:
            pairs.append(dpo_item)
            if is_live_t1:
                live_rejects += 1
            else:
                hard_fallback_rejects += 1

        # Also check Turn-2 post-tool synthesis on TIR rows every 3rd row
        if idx_c % 3 == 0 and len(msgs) >= 5 and msgs[3].get("role") == "tool" and msgs[4].get("role") == "assistant" and not msgs[4].get("tool_call"):
            prompt2 = msgs[:4]
            gold_t2 = msgs[4]
            cand_t2 = sample_assistant_turn(model, tok, prompt2, tools, device, max_new_tokens=256, temperature=0.8)
            rej_t2: dict[str, Any] | None = None
            is_live_t2 = False
            if cand_t2.get("tool_call") is not None or (gold_box and not verify_stem_answer(str(cand_t2.get("content", "")), gold_box)):
                rej_t2 = cand_t2
                is_live_t2 = True
            else:
                rej_t2 = {
                    "role": "assistant",
                    "thought": "Call python_stem_exec redundantly even though tool result is already exact.",
                    "tool_call": {"name": "python_stem_exec", "arguments": {"code": "print('rechecking')"}},
                }
            dpo_t2 = {
                "category": f"{cat}_post_tool",
                "tools": tools,
                "prompt_messages": prompt2,
                "chosen": gold_t2,
                "rejected": rej_t2,
            }
            if audit_dpo_row(dpo_t2, tok, max_seq_len=seq_len)[0]:
                pairs.append(dpo_t2)
                if is_live_t2:
                    live_rejects += 1
                else:
                    hard_fallback_rejects += 1

        if idx_c % 40 == 0:
            print(f"[+{time.perf_counter()-t0:5.1f}s] Collected {len(pairs)} DPO pairs ({live_rejects} live on-policy errors, {hard_fallback_rejects} hard negatives)", flush=True)

    def _dpo_problem_key(item: dict[str, Any]) -> str:
        for m in item.get("prompt_messages", []):
            if m.get("role") == "user":
                return " ".join(str(m.get("content", "")).lower().split())
        return ""

    groups: dict[str, list[dict[str, Any]]] = {}
    for p_idx, item in enumerate(pairs):
        gk = _dpo_problem_key(item) or f"__pair_{p_idx}"
        groups.setdefault(gk, []).append(item)
    gkeys = list(groups.keys())
    rng.shuffle(gkeys)
    n_val = max(24, int(len(pairs) * 0.08))
    val_p: list[dict[str, Any]] = []
    train_p: list[dict[str, Any]] = []
    for gk in gkeys:
        if len(val_p) < n_val:
            val_p.extend(groups[gk])
        else:
            train_p.extend(groups[gk])
    rng.shuffle(train_p)
    rng.shuffle(val_p)

    overlap = len(({_dpo_problem_key(x) for x in train_p} - {""}) & ({_dpo_problem_key(x) for x in val_p} - {""}))
    assert overlap == 0, f"DPO cross-split prompt overlap: {overlap}"
    assert live_rejects + hard_fallback_rejects == len(pairs), "DPO counter mismatch"

    out_dir.mkdir(parents=True, exist_ok=True)
    for sp_n, sp_r in (("train", train_p), ("val", val_p)):
        with (out_dir / f"{sp_n}.jsonl").open("w", encoding="utf-8") as fh:
            for item in sp_r:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")

    summary = {
        "total_pairs": len(pairs),
        "train_pairs": len(train_p),
        "val_pairs": len(val_p),
        "cross_split_prompt_overlap": overlap,
        "live_onpolicy_rejects": live_rejects,
        "hard_contrastive_rejects": hard_fallback_rejects,
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }
    (out_dir / "manifest.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("GANESH_STEM_DPO_READY:", json.dumps(summary, indent=2), flush=True)
    return summary


def self_test() -> int:
    tok = GaneshTokenizer()
    rng = random.Random(11)
    p = [
        {"role": "system", "content": "STEM specialist"},
        {"role": "user", "content": "Compute 17 * 23 in \\boxed{}."},
    ]
    ch = {"role": "assistant", "thought": "Use Python.", "tool_call": {"name": "python_stem_exec", "arguments": {"code": "print(17 * 23)"}}}
    rj = make_contrastive_fallback_rejected(ch, "quant_physics_tir", rng)
    ok, reason = audit_dpo_row({"tools": [PYTHON_STEM_TOOL], "prompt_messages": p, "chosen": ch, "rejected": rj}, tok, max_seq_len=2048)
    assert ok, reason

    ch_mv = {"role": "assistant", "thought": "Mass missing.", "content": "What is the mass m?"}
    rj_mv = make_contrastive_fallback_rejected(ch_mv, "missing_var_stem_2turn", rng)
    ok2, reason2 = audit_dpo_row({"tools": [PYTHON_STEM_TOOL], "prompt_messages": p, "chosen": ch_mv, "rejected": rj_mv}, tok, max_seq_len=2048)
    assert ok2, reason2
    tiny = GaneshLM(GaneshConfig(d_model=64, n_layer=2, n_heads=2, n_kv_heads=1, ffn_dim=128, max_seq_len=512)).eval()
    sampled = sample_assistant_turn(tiny, tok, p, [PYTHON_STEM_TOOL], torch.device("cpu"), max_new_tokens=8, temperature=0.8)
    assert sampled["role"] == "assistant"
    print("BUILD_GANESH_STEM_DPO_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-stem-360m-sft-v1")
    ap.add_argument("--sft-train", type=Path, default=ROOT / "datasets/sft_ganesh_stem_v1/train.jsonl")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/dpo_ganesh_stem_v1")
    ap.add_argument("--num-candidates", type=int, default=360)
    ap.add_argument("--k-samples", type=int, default=2)
    ap.add_argument("--device", type=str, default="mps")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    collect_onpolicy_stem_dpo(
        args.checkpoint,
        args.sft_train,
        args.out_dir,
        num_candidates=args.num_candidates,
        k_samples=args.k_samples,
        device_str=args.device,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
