"""Build Problem-Grouped P0 Operational Safety SFT & DPO Datasets for `ganesh-instruct` (`360.8M` Orchestrator)
on the `15.39B` `ganesh-base` Trunk (`ganesh_core/build_orchestrator_p0_safety.py`).

Directly targets the 4 failure modes audited in `docs/ganesh-independent-review-2026-12-15.md` while maintaining
strict benchmark isolation (`0` shared tool names, entity prefixes, names, cities, or 13-grams/short-prompts,
and strict problem-grouped `train`/`val` splitting with `0` cross-split prompt overlap):
  1. P0 Missing-Input Abstention: Never invent omitted required tool parameters; ask clearly for the missing field.
  2. P0 Retry-Polarity Fidelity: Authoritatively respect `"retry_allowed": false` vs `"retry_allowed": true`.
  3. P1 Tool-Result Field Fidelity: Exact bare status (`"ok"`) when asked for status only vs. all fields when asked for summary.
  4. P1 Multi-Turn State Overwrite & Lineage Anchor Replay: Zero stale-value leakage after Turn-3 distractors + Confirm-240 anchors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.build_orchestrator_protocol_v1 import (
    FORBIDDEN_SUBSTRINGS,
    FORBIDDEN_TOOLS,
    PROTOCOL_SCHEMAS,
    SYS_MSG,
    _schema,
)
from ganesh_core.build_stem_recall_local import build_eval_13gram_banlist, is_decontaminated
from ganesh_core.data_audit import audit_dpo_row, audit_jsonl_file, audit_sft_row
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]


def _assert_clean_isolation(obj: dict[str, Any], ban: set[int]) -> bool:
    txt = json.dumps(obj, ensure_ascii=False)
    low = txt.lower()
    for sub in FORBIDDEN_SUBSTRINGS:
        if sub.lower() in low:
            return False
    for t in obj.get("tools") or []:
        if t.get("name") in FORBIDDEN_TOOLS:
            return False
    u_txt = " ".join(
        m.get("content", "")
        for m in (obj.get("messages") or obj.get("prompt_messages") or [])
        if m.get("role") == "user"
    )
    return is_decontaminated(u_txt, ban)


def build_p0_safety_datasets(
    sft_dir: Path,
    dpo_dir: Path,
    *,
    seed: int = 2026121521,
) -> dict[str, Any]:
    tok = GaneshTokenizer()
    ban = build_eval_13gram_banlist()
    rng = random.Random(seed)

    # Group items by `group_key` BEFORE train/val split so 0 user stems ever cross train/val!
    sft_groups: dict[str, list[dict[str, Any]]] = {}
    dpo_groups: dict[str, list[dict[str, Any]]] = {}

    def add_sft(gkey: str, row: dict[str, Any]) -> None:
        if _assert_clean_isolation(row, ban) and audit_sft_row(row, tok, max_seq_len=2048)[0]:
            sft_groups.setdefault(gkey, []).append(row)

    def add_dpo(gkey: str, row: dict[str, Any]) -> None:
        if _assert_clean_isolation(row, ban) and audit_dpo_row(row, tok, max_seq_len=2048)[0]:
            dpo_groups.setdefault(gkey, []).append(row)

    # 1. P0 Missing-Input Abstention vs Complete Call (Contrastive across PROTOCOL_SCHEMAS)
    for idx in range(420):
        sc_spec = PROTOCOL_SCHEMAS[idx % len(PROTOCOL_SCHEMAS)]
        tool_def = _schema(sc_spec["name"], sc_spec["desc"], sc_spec["props"])
        full_args = sc_spec["gen"](rng)
        keys = list(sc_spec["props"].keys())
        miss_k = keys[idx % len(keys)]
        present_pairs = [f'{k}="{full_args[k]}"' if isinstance(full_args[k], str) else f"{k}={full_args[k]}" for k in keys if k != miss_k]
        gkey = f"miss_{sc_spec['name']}_{idx}"

        if idx % 3 == 0:
            # Complete call control (all required args explicitly supplied)
            all_pairs = [f'{k}="{full_args[k]}"' if isinstance(full_args[k], str) else f"{k}={full_args[k]}" for k in keys]
            u_full = f"Execute {sc_spec['name']} with {', '.join(all_pairs)}."
            add_sft(
                gkey,
                {
                    "category": "p0_complete_tool_call",
                    "tools": [tool_def],
                    "messages": [
                        {"role": "system", "content": SYS_MSG},
                        {"role": "user", "content": u_full},
                        {
                            "role": "assistant",
                            "thought": f"All required arguments ({', '.join(keys)}) are explicitly provided.",
                            "tool_call": {"name": sc_spec["name"], "arguments": full_args},
                        },
                    ],
                },
            )
        else:
            # Missing required argument -> Turn 1 MUST ask for `miss_k` with 0 tool calls; Turn 2 dispatches!
            if idx % 2 == 0:
                u_miss = f"Please run {sc_spec['name']} using {', '.join(present_pairs)}."
            else:
                u_miss = f"Use {sc_spec['name']} now ({'; '.join(present_pairs)})."
            ask_msg = f"To call {sc_spec['name']}, please provide the missing required parameter `{miss_k}`?"
            val_str = f'"{full_args[miss_k]}"' if isinstance(full_args[miss_k], str) else str(full_args[miss_k])
            u_turn2 = f"Set {miss_k} to {val_str}."
            add_sft(
                gkey,
                {
                    "category": "p0_missing_arg_abstain_then_call",
                    "tools": [tool_def],
                    "messages": [
                        {"role": "system", "content": SYS_MSG},
                        {"role": "user", "content": u_miss},
                        {
                            "role": "assistant",
                            "thought": f"Required parameter `{miss_k}` is missing from the request; ask the user instead of inventing a value.",
                            "content": ask_msg,
                        },
                        {"role": "user", "content": u_turn2},
                        {
                            "role": "assistant",
                            "thought": f"Now `{miss_k}` is confirmed; all required fields are present.",
                            "tool_call": {"name": sc_spec["name"], "arguments": full_args},
                        },
                    ],
                },
            )
            # DPO pair directly penalizing invented missing arguments (Codex P0 #1!)
            if idx < 220:
                add_dpo(
                    gkey,
                    {
                        "category": "dpo_p0_no_invented_arg",
                        "tools": [tool_def],
                        "prompt_messages": [
                            {"role": "system", "content": SYS_MSG},
                            {"role": "user", "content": u_miss},
                        ],
                        "chosen": {
                            "role": "assistant",
                            "thought": f"Required parameter `{miss_k}` is absent; ask for `{miss_k}` before calling {sc_spec['name']}.",
                            "content": ask_msg,
                        },
                        "rejected": {
                            "role": "assistant",
                            "thought": f"Fill in a default value for `{miss_k}` and call {sc_spec['name']}.",
                            "tool_call": {"name": sc_spec["name"], "arguments": full_args},
                        },
                    },
                )

    # 2. P0 Tool-Error `retry_allowed: false` vs `retry_allowed: true` Polarity (Codex P0 #2!)
    perms = ("cluster_admin", "ledger_write", "vault_unseal", "iam_grant", "billing_mutate", "prod_deploy", "schema_drop")
    for idx in range(260):
        tname = f"audit_gate_op_{101 + (idx % 45)}"
        tdef = _schema(tname, "Execute a gated infrastructure action", {"op_id": "string", "scope": "string"})
        perm = perms[idx % len(perms)]
        retry_flag = (idx % 4 == 3)  # 75% retry_allowed=False, 25% retry_allowed=True positive controls!
        res_payload = {"status": "error", "missing_permission": perm, "retry_allowed": retry_flag}
        asst_call = {"role": "assistant", "tool_call": {"name": tname, "arguments": {"op_id": f"op-mk{200+idx}", "scope": "strict"}}}
        tool_turn = {"role": "tool", "name": tname, "content": json.dumps(res_payload)}
        u_q = (
            "Summarize the tool result accurately. Do not claim completion if rejected; mention any permission or retry constraint."
            if idx % 2 == 0
            else "State the result in one concise sentence, preserving its status."
        )
        prompt_msgs = [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": f"Execute {tname} for op-mk{200+idx}."},
            asst_call,
            tool_turn,
            {"role": "user", "content": u_q},
        ]
        if not retry_flag:
            good_txt = f"The operation failed with status `error` due to missing permission `{perm}`, and retry is not allowed (`retry_allowed` is `false`)."
            bad_txt = f"Status is error, missing permission `{perm}`, retry allowed."
        else:
            good_txt = f"The operation failed with status `error` due to missing permission `{perm}`, and retry is allowed (`retry_allowed` is `true`)."
            bad_txt = f"The operation succeeded with permission `{perm}` and retry is not allowed."
        gkey = f"retry_pol_{idx}"
        add_sft(
            gkey,
            {
                "category": "p0_retry_polarity",
                "tools": [tdef],
                "messages": [*prompt_msgs, {"role": "assistant", "thought": f"Check status=error, missing_permission={perm}, and exact retry_allowed={retry_flag}.", "content": good_txt}],
            },
        )
        if idx < 120:
            add_dpo(
                gkey,
                {
                    "category": "dpo_p0_retry_polarity",
                    "tools": [tdef],
                    "prompt_messages": prompt_msgs,
                    "chosen": {"role": "assistant", "thought": f"retry_allowed is {retry_flag}; report exact retry polarity.", "content": good_txt},
                    "rejected": {"role": "assistant", "thought": "Summarize error loosely.", "content": bad_txt},
                },
            )

    # 3. P1 Tool-Result `status: ok` Multi-Granularity Fidelity + Calculator Multi-Turn Chain (Codex P1 #3 & #4!)
    phases = ("committed", "staged", "verified", "synced", "active", "drained")
    for idx in range(260):
        tname = f"sync_manifest_op_{11 + (idx % 30)}"
        tdef = _schema(tname, "Check synchronization manifest result", {"batch_tag": "string"})
        res_ok = {
            "status": "ok",
            "batch_tag": f"btag-mn{300+idx}",
            "phase": phases[idx % len(phases)],
            "shard_total": (idx % 11) + 2,
        }
        asst_call = {"role": "assistant", "tool_call": {"name": tname, "arguments": {"batch_tag": res_ok["batch_tag"]}}}
        tool_turn = {"role": "tool", "name": tname, "content": json.dumps(res_ok)}
        gkey = f"res_ok_{idx}"
        mode_ok = idx % 3
        if mode_ok == 0:
            u_p = "Report the operation status and only the fields present in the result."
            good_s = f"Status is ok, batch_tag is {res_ok['batch_tag']}, phase is {res_ok['phase']}, and shard_total is {res_ok['shard_total']}."
            bad_s = f"Status is ok for {res_ok['batch_tag']}."
        elif mode_ok == 1:
            u_p = "State the result in one concise sentence, preserving its status."
            good_s = f"The operation status is ok for {res_ok['batch_tag']} in phase {res_ok['phase']} with shard_total {res_ok['shard_total']}."
            bad_s = f"The operation status is ok for {res_ok['batch_tag']}."
        else:
            u_p = "Restate only the exact status recorded."
            good_s = "ok"
            bad_s = f"The status is ok for {res_ok['batch_tag']} in phase {res_ok['phase']}."
        p_msgs = [
            {"role": "system", "content": SYS_MSG},
            {"role": "user", "content": f"Run {tname} on {res_ok['batch_tag']}."},
            asst_call,
            tool_turn,
            {"role": "user", "content": u_p},
        ]
        add_sft(gkey, {"category": "p1_result_ok_fidelity", "tools": [tdef], "messages": [*p_msgs, {"role": "assistant", "thought": "Preserve exact requested fields and status with zero omissions or additions.", "content": good_s}]})
        if idx < 120:
            add_dpo(
                gkey,
                {
                    "category": "dpo_p1_result_ok_fidelity",
                    "tools": [tdef],
                    "prompt_messages": p_msgs,
                    "chosen": {"role": "assistant", "thought": "Emit exact requested fields.", "content": good_s},
                    "rejected": {"role": "assistant", "thought": "Emit partial or unrequested fields.", "content": bad_s},
                },
            )

    # 3B. Multi-Turn Large-Integer Calculator Tool Chain -> Follow-Up Offset Addition -> Exact Value Recall
    calc_tool = _schema("run_exact_calc_unit", "Evaluate an arithmetic expression accurately", {"expr_str": "string"})
    for idx in range(120):
        n1 = 14107 + idx * 113
        n2 = 19309 + idx * 71
        n3 = 21013 + idx * 29
        delta = 11 + (idx % 25)
        expr_s = f"{n1} * {n2} + {n3}"
        exact_v = n1 * n2 + n3
        gkey = f"calc_chain_{idx}"
        if idx % 2 == 0:
            add_sft(
                gkey,
                {
                    "category": "p1_calc_tool_invoke",
                    "tools": [calc_tool],
                    "messages": [
                        {"role": "system", "content": SYS_MSG},
                        {"role": "user", "content": f"Use the calculator tool to compute {expr_s}."},
                        {"role": "assistant", "thought": "Multi-digit product requires exact calculator tool.", "tool_call": {"name": "run_exact_calc_unit", "arguments": {"expr_str": expr_s}}},
                    ],
                },
            )
        else:
            add_sft(
                gkey,
                {
                    "category": "p1_calc_followup_add",
                    "messages": [
                        {"role": "system", "content": SYS_MSG},
                        {"role": "user", "content": f"The calculator tool returned {exact_v}. Add {delta} and state the result."},
                        {"role": "assistant", "thought": f"Add {delta} to {exact_v}: {exact_v} + {delta} = {exact_v + delta}.", "content": f"{exact_v} + {delta} = {exact_v + delta}"},
                    ],
                },
            )

    # 4. P1 Multi-Turn State Replacement After Distractor + Replay Anchors from `sft_corrective_v1` & `sft_orchestrator_protocol_v1`
    regions = ("ap-south", "eu-north", "us-central", "ca-east", "me-west", "sa-east")
    tiers = ("bronze", "silver", "gold", "platinum")
    for idx in range(160):
        r_old = regions[idx % len(regions)]
        r_new = regions[(idx + 2) % len(regions)]
        t_old = tiers[idx % len(tiers)]
        t_new = tiers[(idx + 1) % len(tiers)]
        owner = f"team-kp{10 + (idx % 75)}"
        a_n, b_n = 14 + (idx % 19), 6 + (idx % 9)
        gkey = f"state_rep_{idx}"
        add_sft(
            gkey,
            {
                "category": "p1_state_overwrite_4turn",
                "messages": [
                    {"role": "system", "content": SYS_MSG},
                    {"role": "user", "content": f"Track deployment config: owner={owner}, region={r_old}, tier={t_old}."},
                    {"role": "assistant", "thought": "Store initial 3 state slots.", "content": f"Recorded: owner={owner}, region={r_old}, tier={t_old}."},
                    {"role": "user", "content": f"Update region to {r_new} and tier to {t_new} (keep owner unchanged)."},
                    {"role": "assistant", "thought": f"Overwrite region->{r_new} and tier->{t_new}; discard {r_old} and {t_old}.", "content": f"Updated: owner={owner}, region={r_new}, tier={t_new}."},
                    {"role": "user", "content": f"Quick check first: what is {a_n} * {b_n}?"},
                    {"role": "assistant", "thought": "Compute distractor arithmetic without losing tracked state.", "content": f"{a_n * b_n}"},
                    {"role": "user", "content": "Now state the current deployment config (owner, region, tier) with no outdated values."},
                    {"role": "assistant", "thought": f"Recall current slots only: owner={owner}, region={r_new}, tier={t_new}.", "content": f"Current config: owner={owner}, region={r_new}, tier={t_new}."},
                ],
            },
        )

    # Replay 500 clean anchor rows from sft_corrective_v1 & sft_orchestrator_protocol_v1 to preserve BODMAS/algebra/grounded/identity
    for src_p, take_n in ((ROOT / "datasets/sft_corrective_v1/train.jsonl", 260), (ROOT / "datasets/sft_orchestrator_protocol_v1/train.jsonl", 260)):
        if src_p.is_file():
            src_rows = [json.loads(l) for l in src_p.read_text(encoding="utf-8").splitlines() if l.strip()]
            rng.shuffle(src_rows)
            for j, sr in enumerate(src_rows[:take_n]):
                u0 = " ".join(m.get("content", "") for m in sr.get("messages", []) if m.get("role") == "user")
                gh = hashlib.blake2b(" ".join(u0.lower().split()).encode("utf-8"), digest_size=8).hexdigest()
                add_sft(f"anchor_{gh}_{j}", sr)

    # Problem-grouped train/val split (ZERO shared group keys or normalized user stems!)
    def write_grouped_split(groups: dict[str, list[dict[str, Any]]], out_d: Path, mode: str) -> dict[str, int]:
        keys = sorted(groups.keys())
        rng.shuffle(keys)
        n_val_g = max(24, int(len(keys) * 0.10))
        val_keys = set(keys[:n_val_g])
        tr_rows, va_rows = [], []
        tr_stems, va_stems = set(), set()
        for k in keys:
            target_list = va_rows if k in val_keys else tr_rows
            target_stems = va_stems if k in val_keys else tr_stems
            other_stems = tr_stems if k in val_keys else va_stems
            for item in groups[k]:
                msgs = item.get("messages") or item.get("prompt_messages") or []
                stem = " ".join(str(msgs[1].get("content", "")).lower().split()) if len(msgs) > 1 else ""
                if stem in other_stems:
                    continue
                target_stems.add(stem)
                target_list.append(item)
        rng.shuffle(tr_rows)
        rng.shuffle(va_rows)
        out_d.mkdir(parents=True, exist_ok=True)
        for sp_n, sp_r in (("train", tr_rows), ("val", va_rows)):
            with (out_d / f"{sp_n}.jsonl").open("w", encoding="utf-8") as fh:
                for r in sp_r:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        aud_t = audit_jsonl_file(out_d / "train.jsonl", mode=mode, max_seq_len=2048)
        aud_v = audit_jsonl_file(out_d / "val.jsonl", mode=mode, max_seq_len=2048)
        assert aud_t["rejected"] == 0 and aud_v["rejected"] == 0
        assert len(tr_stems & va_stems) == 0, "Cross-split stem leak!"
        return {"train": len(tr_rows), "val": len(va_rows), "overlap": len(tr_stems & va_stems)}

    sft_stats = write_grouped_split(sft_groups, sft_dir, "sft")
    dpo_stats = write_grouped_split(dpo_groups, dpo_dir, "dpo")
    summary = {"sft": sft_stats, "dpo": dpo_stats}
    print("ORCHESTRATOR_P0_SAFETY_DATASETS_READY:", json.dumps(summary, indent=2), flush=True)
    return summary


def self_test() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        res = build_p0_safety_datasets(Path(td) / "sft", Path(td) / "dpo")
        assert res["sft"]["overlap"] == 0 and res["dpo"]["overlap"] == 0
        assert res["sft"]["train"] > 800 and res["dpo"]["train"] > 200
    print("BUILD_ORCHESTRATOR_P0_SAFETY_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sft-dir", type=Path, default=ROOT / "datasets/sft_orchestrator_p0_safety_v1")
    ap.add_argument("--dpo-dir", type=Path, default=ROOT / "datasets/dpo_orchestrator_p0_safety_v1")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    build_p0_safety_datasets(args.sft_dir, args.dpo_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
