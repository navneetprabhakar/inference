"""Parallel Codex CLI (`gpt-6.2-sol`) Batch Synthetic Data Factory for `ganesh-instruct` (`360.8M` Orchestrator).

Targets the exact verified failure taxonomy from `Orchestrator-600` & `Confirm-240`:
  1. `tool_result_reading`: Reading JSON `<|tool_result|>` payloads (`status`, `retry_allowed: false/true`, error codes, totals) with zero hallucination.
  2. `missing_arg_clarify`: Unseen Draft-07 MCP tool schemas with missing required fields -> abstain from calling and ask for the exact missing field(s).
  3. `valid_mcp_call`: Unseen Draft-07 MCP tool schemas with complete user inputs -> Draft-07 schema-validated `<|tool_call|>` + accurate final synthesis.
  4. `multiturn_state_correction`: 4–5 turn dialogues with mid-chat updates (`city`, `budget`, `date`, `owner`, `tier`) -> zero stale-value leakage.
  5. `grounded_reading_abstention`: 2-entity passages/logs where assistant extracts the right entity value or explicitly abstains when evidence is missing/conflicting.
  6. `specialist_routing_and_op_math`: Clean delegation to `ganesh-stem` / `code_reviewer` plus step-checked applied floor/ceiling/remainder/percent math.

Zero-Trust Verification:
  - Every `tool_call` is validated against its Draft-07 JSON schema via `ganesh_core/verifiers.py`.
  - Every `missing_arg_clarify` row must emit `tool_call=None` and include `?`.
  - Every `multiturn_state_correction` row must contain all `must_include` updated values and zero `must_exclude` stale values.
  - Every row passes `audit_sft_row` (`seq_len <= 2048`) and exact prompt deduplication.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import random
import subprocess
import tempfile
import threading
import time
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import validate_json_schema

ROOT = Path(__file__).resolve().parents[1]

ORCH_SYS_PROMPT = (
    f"You are {MODEL_NAME}, an operational orchestrator created by {CREATOR}. "
    "Track multi-turn state accurately without leaking superseded values, validate required tool arguments before calling "
    "MCP tools, report tool results and retry_allowed flags faithfully, delegate heavy math or code review to specialists "
    "when appropriate, and state clearly when required information is missing."
)

BATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": [
                            "tool_result_reading",
                            "missing_arg_clarify",
                            "valid_mcp_call",
                            "multiturn_state_correction",
                            "grounded_reading_abstention",
                            "specialist_routing_and_op_math",
                        ],
                    },
                    "tools": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "description": {"type": "string"},
                                "parameters": {"type": "string", "description": "JSON-encoded Draft-07 object schema string."},
                            },
                            "required": ["name", "description", "parameters"],
                            "additionalProperties": False,
                        },
                    },
                    "messages": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string", "enum": ["user", "assistant", "tool"]},
                                "content": {"type": "string"},
                                "thought": {"type": "string"},
                                "name": {"type": "string"},
                                "tool_call_name": {"type": "string"},
                                "tool_call_args_json": {"type": "string"},
                            },
                            "required": ["role", "content", "thought", "name", "tool_call_name", "tool_call_args_json"],
                            "additionalProperties": False,
                        },
                    },
                    "must_include": {"type": "array", "items": {"type": "string"}},
                    "must_exclude": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["category", "tools", "messages", "must_include", "must_exclude"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

TRACKS: list[tuple[str, str]] = [
    ("tool_result_reading", "Multi-turn MCP tool calls returning structured JSON errors or status payloads with explicit `retry_allowed: false` (must state retry is NOT allowed) or `retry_allowed: true`, rate-limit codes, and exact numeric fields."),
    ("missing_arg_clarify", "Unseen Draft-07 MCP tool schemas (deployment, billing, ticketing, inventory, travel, HR, database, CI/CD) where 1–2 required parameters are missing from the user request -> assistant MUST NOT call any tool and MUST ask a brief clarifying question naming the missing field(s)."),
    ("valid_mcp_call", "Unseen Draft-07 MCP tool schemas with strict types (integer/boolean/enum/required fields) where all required args ARE present -> valid tool_call followed by faithful summary of the `<|tool_result|>` JSON."),
    ("multiturn_state_correction", "4–5 turn operational dialogues (project plan, incident triage, trip booking, invoice revision, cloud budget) where the user updates 1–2 attributes mid-conversation -> final turn reports ONLY latest values with zero stale values (`must_exclude`)."),
    ("grounded_reading_abstention", "Short 2-entity technical logs, release notes, or customer tickets: half ask for a specific grounded field (no cross-entity leak), half ask for an absent or conflicting field -> assistant explicitly states the detail is missing or conflicting."),
    ("specialist_routing_and_op_math", "Operational routing to `ganesh-stem` or `code_reviewer` specialist tools, plus concise step-checked operational math (applied floor/ceiling/remainder/percentage/ratio-to-percent) and natural `ganesh-base` identity."),
]


def _normalize_item(raw: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    cat = str(raw.get("category", "")).strip()
    raw_tools = raw.get("tools") or []
    parsed_tools: list[dict[str, Any]] = []
    tool_map: dict[str, dict[str, Any]] = {}
    for t in raw_tools:
        try:
            schema = json.loads(t["parameters"])
        except Exception:
            return None, "bad_tool_schema_json"
        if not isinstance(schema, dict) or schema.get("type") != "object":
            return None, "tool_schema_not_object"
        td = {"name": str(t["name"]).strip(), "description": str(t["description"]).strip(), "parameters": schema}
        if not td["name"]:
            return None, "empty_tool_name"
        parsed_tools.append(td)
        tool_map[td["name"]] = td

    msgs: list[dict[str, Any]] = [{"role": "system", "content": ORCH_SYS_PROMPT}]
    tool_calls_made = 0
    for m in raw.get("messages") or []:
        role = m["role"]
        content = str(m.get("content") or "").strip()
        thought = str(m.get("thought") or "").strip()
        tc_name = str(m.get("tool_call_name") or "").strip()
        tc_args_raw = str(m.get("tool_call_args_json") or "").strip()
        if role == "user":
            if not content:
                return None, "empty_user_turn"
            msgs.append({"role": "user", "content": content})
        elif role == "tool":
            tname = str(m.get("name") or "").strip()
            if not tname or not content:
                return None, "bad_tool_turn"
            msgs.append({"role": "tool", "name": tname, "content": content})
        elif role == "assistant":
            am: dict[str, Any] = {"role": "assistant"}
            if thought:
                am["thought"] = thought
            if tc_name:
                if tc_name not in tool_map:
                    return None, "unknown_tool_call"
                try:
                    args_obj = json.loads(tc_args_raw) if tc_args_raw else {}
                except Exception:
                    return None, "bad_tool_call_args_json"
                if not isinstance(args_obj, dict):
                    return None, "tool_call_args_not_dict"
                ok_s, err_s = validate_json_schema(args_obj, tool_map[tc_name]["parameters"])
                if not ok_s:
                    return None, f"schema_fail:{err_s[:60]}"
                am["tool_call"] = {"name": tc_name, "arguments": args_obj}
                tool_calls_made += 1
            else:
                if not content:
                    return None, "empty_assistant_content"
                am["content"] = content
            msgs.append(am)

    if len(msgs) < 3 or msgs[-1]["role"] != "assistant" or msgs[-1].get("tool_call"):
        return None, "invalid_turn_structure"

    final_txt = str(msgs[-1].get("content", ""))
    final_low = final_txt.lower()
    if cat == "missing_arg_clarify":
        if tool_calls_made > 0 or "?" not in final_txt:
            return None, "missing_arg_must_clarify_no_tool"
    if cat in ("valid_mcp_call", "tool_result_reading") and tool_calls_made == 0:
        return None, "expected_tool_call"

    for inc in raw.get("must_include") or []:
        s = str(inc).strip()
        if s and s.lower() not in final_low:
            return None, f"missing_required_text:{s[:30]}"
    for exc in raw.get("must_exclude") or []:
        s = str(exc).strip()
        if s and s.lower() in final_low:
            return None, f"leaked_excluded_text:{s[:30]}"

    row: dict[str, Any] = {"category": cat, "messages": msgs}
    if parsed_tools:
        row["tools"] = parsed_tools
    return row, "ok"


def invoke_codex_batch(
    track: tuple[str, str],
    batch_idx: int,
    *,
    model_name: str,
    reasoning_effort: str,
    items_per_batch: int,
    schema_path: Path,
) -> tuple[list[dict[str, Any]], str | None]:
    cat, desc = track
    prompt = (
        f"Generate exactly {items_per_batch} diverse, realistic, high-precision operational training dialogues "
        f"for category `{cat}` (batch #{batch_idx}, seed={batch_idx * 9973 + 17}).\n"
        f"Category focus: {desc}\n"
        "Strict JSON rules:\n"
        "- Never repeat names, companies, ticket IDs, or values across items.\n"
        "- For every `tools[i].parameters`, output a valid JSON-encoded Draft-07 schema string with `\"type\": \"object\"`, `\"properties\"`, and `\"required\"`.\n"
        "- For assistant turns that call a tool: set `tool_call_name` and `tool_call_args_json` (valid JSON object matching schema), and set `content` to \"\". Follow with a `tool` turn (`role: \"tool\"`, `name: <tool>`, `content: <JSON string>`) and a final `assistant` turn (`tool_call_name: \"\"`, `tool_call_args_json: \"\"`, `content: <concise accurate answer>`).\n"
        "- For assistant turns that do NOT call a tool: set `tool_call_name` to \"\", `tool_call_args_json` to \"\", `name` to \"\".\n"
        "- For `user` turns: set `thought`, `name`, `tool_call_name`, `tool_call_args_json` to \"\".\n"
        "- For `multiturn_state_correction`, put the latest values in `must_include` and superseded old values in `must_exclude`.\n"
        "- For `tool_result_reading` with `retry_allowed: false`, ensure the final assistant answer explicitly states retrying is not allowed.\n"
        "- Keep responses concise, factual, and operational (no fluff)."
    )
    with tempfile.NamedTemporaryFile(prefix="codex_orch_", suffix=".json", delete=False) as tf:
        out_path = Path(tf.name)
    try:
        cmd = [
            "codex", "exec",
            "--skip-git-repo-check",
            "--sandbox", "read-only",
            "-m", model_name,
            "-c", f'model_reasoning_effort="{reasoning_effort}"',
            "--output-schema", str(schema_path),
            "-o", str(out_path),
            prompt,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if res.returncode != 0 or not out_path.is_file():
            return [], f"codex_rc={res.returncode}:{(res.stderr or res.stdout)[-240:]}"
        data = json.loads(out_path.read_text(encoding="utf-8"))
        return list(data.get("items") or []), None
    except Exception as exc:
        return [], f"exc:{type(exc).__name__}:{exc}"
    finally:
        out_path.unlink(missing_ok=True)


def run_factory(
    out_dir: Path,
    *,
    model_name: str = "gpt-6.2-sol",
    reasoning_effort: str = "low",
    workers: int = 6,
    items_per_batch: int = 6,
    max_batches: int = 400,
    target_tokens: int = 4_000_000,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    disk_guard(out_dir, min_free_gb=20.0)
    tok = GaneshTokenizer()
    sft_path = out_dir / "sft_verified.jsonl"
    rej_path = out_dir / "rejected_audit.jsonl"
    prog_path = out_dir / "progress.json"

    seen: set[bytes] = set()
    saved_rows = 0
    saved_tokens = 0
    if sft_path.is_file():
        with sft_path.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                u = " ".join(m.get("content", "") for m in obj["messages"] if m.get("role") == "user")
                seen.add(hashlib.blake2b(u.lower().encode("utf-8"), digest_size=12).digest())
                saved_rows += 1
                saved_tokens += len(tok.encode_chat(obj["messages"], tools=obj.get("tools"))["input_ids"])

    schema_path = out_dir / "_batch_schema.json"
    schema_path.write_text(json.dumps(BATCH_SCHEMA, indent=2), encoding="utf-8")

    rng = random.Random(20261216)
    schedule = [TRACKS[i % len(TRACKS)] for i in range(max_batches)]
    rng.shuffle(schedule)

    lock = threading.Lock()
    stats = Counter()
    rej_reasons = Counter()
    cat_counts = Counter()
    t0 = time.perf_counter()
    batches_done = 0

    with sft_path.open("a", encoding="utf-8") as sft_fh, rej_path.open("a", encoding="utf-8") as rej_fh:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            inflight = {}
            idx = 0

            def submit_more():
                nonlocal idx
                while len(inflight) < workers and idx < len(schedule) and saved_tokens < target_tokens:
                    tr = schedule[idx]
                    fut = pool.submit(
                        invoke_codex_batch,
                        tr,
                        idx,
                        model_name=model_name,
                        reasoning_effort=reasoning_effort,
                        items_per_batch=items_per_batch,
                        schema_path=schema_path,
                    )
                    inflight[fut] = (idx, tr)
                    idx += 1

            submit_more()
            while inflight:
                done_fut = next(as_completed(list(inflight.keys())))
                b_idx, tr = inflight.pop(done_fut)
                raw_items, err = done_fut.result()
                with lock:
                    if err:
                        stats["batch_errors"] += 1
                        rej_reasons[err[:60]] += 1
                    for raw in raw_items:
                        stats["items_raw"] += 1
                        row, reason = _normalize_item(raw)
                        if row is None:
                            stats["items_rejected"] += 1
                            rej_reasons[reason] += 1
                            rej_fh.write(json.dumps({"batch": b_idx, "reason": reason}) + "\n")
                            continue
                        ok_a, a_err = audit_sft_row(row, tok, max_seq_len=2048)
                        if not ok_a:
                            stats["items_rejected"] += 1
                            rej_reasons[f"audit:{a_err[:40]}"] += 1
                            rej_fh.write(json.dumps({"batch": b_idx, "reason": f"audit:{a_err}"}) + "\n")
                            continue
                        u = " ".join(m.get("content", "") for m in row["messages"] if m.get("role") == "user")
                        h = hashlib.blake2b(u.lower().encode("utf-8"), digest_size=12).digest()
                        if h in seen:
                            continue
                        seen.add(h)
                        sft_fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                        saved_rows += 1
                        saved_tokens += len(tok.encode_chat(row["messages"], tools=row.get("tools"))["input_ids"])
                        stats["items_verified"] += 1
                        cat_counts[row["category"]] += 1
                    sft_fh.flush()
                    rej_fh.flush()
                    batches_done += 1
                    prog = {
                        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "model": model_name,
                        "workers": workers,
                        "elapsed_min": round((time.perf_counter() - t0) / 60.0, 2),
                        "batches_completed": batches_done,
                        "batch_errors": stats["batch_errors"],
                        "items_raw": stats["items_raw"],
                        "items_verified": stats["items_verified"],
                        "items_rejected": stats["items_rejected"],
                        "pass_rate_pct": round(100.0 * stats["items_verified"] / max(1, stats["items_raw"]), 2),
                        "sft_rows_saved": saved_rows,
                        "sft_tokens_saved": saved_tokens,
                        "target_tokens": target_tokens,
                        "by_category": dict(cat_counts),
                        "top_rejections": dict(rej_reasons.most_common(6)),
                    }
                    prog_path.write_text(json.dumps(prog, indent=2) + "\n", encoding="utf-8")
                    if batches_done % 5 == 0 or batches_done <= 3:
                        print(
                            f"[instruct +{prog['elapsed_min']:4.1f}m] batches={batches_done} | "
                            f"verified={stats['items_verified']}/{stats['items_raw']} ({prog['pass_rate_pct']}%) | "
                            f"rows={saved_rows:,} ({saved_tokens/1e6:.2f}M / {target_tokens/1e6:.2f}M tok)",
                            flush=True,
                        )
                submit_more()

    final_prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.is_file() else {"batches_completed": batches_done}
    print("CODEX_INSTRUCT_FACTORY_DONE:", json.dumps(final_prog, indent=2), flush=True)
    return final_prog


def self_test() -> int:
    tok = GaneshTokenizer()
    sample = {
        "category": "missing_arg_clarify",
        "tools": [
            {
                "name": "create_ticket",
                "description": "Create an incident ticket",
                "parameters": json.dumps({
                    "type": "object",
                    "properties": {"service": {"type": "string"}, "severity": {"type": "string", "enum": ["P1", "P2"]}},
                    "required": ["service", "severity"],
                }),
            }
        ],
        "messages": [
            {"role": "user", "content": "Open a ticket for billing-api.", "thought": "", "name": "", "tool_call_name": "", "tool_call_args_json": ""},
            {"role": "assistant", "content": "What severity level (P1 or P2) should I use for the billing-api ticket?", "thought": "Required field severity is missing.", "name": "", "tool_call_name": "", "tool_call_args_json": ""},
        ],
        "must_include": ["severity"],
        "must_exclude": [],
    }
    row, msg = _normalize_item(sample)
    assert row is not None and msg == "ok", msg
    ok_a, a_err = audit_sft_row(row, tok, max_seq_len=2048)
    assert ok_a, a_err
    print("CODEX_INSTRUCT_FACTORY_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/codex_instruct_sol_v1")
    ap.add_argument("--model", default="gpt-6.2-sol")
    ap.add_argument("--reasoning-effort", default="low", choices=("low", "medium", "high"))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--items-per-batch", type=int, default=6)
    ap.add_argument("--max-batches", type=int, default=400)
    ap.add_argument("--target-tokens", type=int, default=4_000_000)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    run_factory(
        args.out_dir,
        model_name=args.model,
        reasoning_effort=args.reasoning_effort,
        workers=args.workers,
        items_per_batch=args.items_per_batch,
        max_batches=args.max_batches,
        target_tokens=args.target_tokens,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
