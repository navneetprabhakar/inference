"""Deterministic Python verifiers for Basic Maths/Algebra, Multi-Turn State Holding, and MCP JSON Schema Tool Calling,
plus On-Policy Rollout Sampling (`RSO-DPO`) directly compatible with `ganesh_core/dpo.py`.

Eliminates off-policy synthetic `rejected` wording artifacts by sampling candidate rollouts from our own SFT
checkpoint and pairing verified-passing on-policy rollouts (`chosen`) against verified-failing rollouts (`rejected`).
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any, Sequence

from ganesh_core import CREATOR, MODEL_NAME, data_audit
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer

_DIRTY_OUT_RE = re.compile(
    r"<\||<(?:number|name|person|email|phone|url|address|location|org|date|time|id|unk|redacted|pii)>|"
    r"\[(?:REDACTED|PII)\]|ChatGPT|OpenAI|Anthropic|Claude|Gemini|DeepSeek|Qwen|Llama|Mistral",
    re.I,
)
_NUM_RE = re.compile(r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:/\d+)?")
_EQ_STEP_RE = re.compile(r"([-+*/()\d \t.^]+)=\s*([-+]?\d+(?:\.\d+)?)")


def has_4gram_loop(text: str, threshold: int = 3) -> bool:
    words = text.lower().split()
    if len(words) < 8:
        return False
    counts: dict[tuple[str, ...], int] = {}
    for idx in range(len(words) - 3):
        ng = tuple(words[idx : idx + 4])
        counts[ng] = counts.get(ng, 0) + 1
        if counts[ng] >= threshold:
            return True
    return False


def token_boundary_present(haystack: str, needle: str) -> bool:
    pat = r"(?<![A-Za-z0-9_-])(?<!\d\.)" + re.escape(str(needle)) + r"(?![A-Za-z0-9_-])(?!\.\d)"
    return bool(re.search(pat, haystack, flags=re.I))


def safe_eval_arithmetic(expr: str) -> Decimal:
    """Evaluate an arithmetic expression via Python AST without `eval()`."""
    normalized = (
        expr.replace("^", "**")
        .replace("×", "*")
        .replace("⋅", "*")
        .replace("÷", "/")
        .replace("−", "-")
        .replace("–", "-")
        .strip()
    )
    tree = ast.parse(normalized, mode="eval")

    def _eval(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.UnaryOp):
            val = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return val
            if isinstance(node.op, ast.USub):
                return -val
            raise ValueError("Unsupported unary op")
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise ZeroDivisionError("Division by zero")
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                if right == 0:
                    raise ZeroDivisionError("Division by zero")
                return left // right
            if isinstance(node.op, ast.Pow):
                if abs(right) > 24 or right != int(right):
                    return Decimal(str(float(left) ** float(right)))
                return left ** int(right)
        raise ValueError(f"Unsupported AST node: {type(node).__name__}")

    return _eval(tree)


def _to_decimal(token: str | int | float | Decimal) -> Decimal | None:
    if isinstance(token, Decimal):
        return token
    if isinstance(token, (int, float)) and not isinstance(token, bool):
        return Decimal(str(token))
    s = str(token).replace(",", "").strip()
    if "/" in s:
        parts = s.split("/")
        if len(parts) == 2:
            try:
                num, den = Decimal(parts[0]), Decimal(parts[1])
                return None if den == 0 else num / den
            except InvalidOperation:
                return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def extract_final_number(text: str) -> Decimal | None:
    if not text:
        return None
    for marker in (r"Final:\s*([-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:/\d+)?)", r"answer(?:\s+is)?\s*[:=]?\s*([-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:/\d+)?)"):
        matches = re.findall(marker, text, flags=re.I)
        if matches:
            val = _to_decimal(matches[-1])
            if val is not None:
                return val
    eq_rhs = re.findall(r"=\s*([-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:/\d+)?)", text)
    if eq_rhs:
        val = _to_decimal(eq_rhs[-1])
        if val is not None:
            return val
    nums = _NUM_RE.findall(text)
    return _to_decimal(nums[-1]) if nums else None


def verify_step_equations(text: str, tol: Decimal = Decimal("1e-3")) -> tuple[bool, str]:
    """Verify intermediate `expr = number` equations inside scratchpad/content when checkable."""
    if not text:
        return True, "ok"
    for raw_line in text.splitlines():
        line = re.sub(r"^\s*(?:step\s*)?\d+\s*[).:]\s*", "", raw_line, flags=re.I).strip()
        for raw_lhs, raw_rhs in _EQ_STEP_RE.findall(line):
            lhs = raw_lhs.strip()
            if not lhs or not any(op in lhs for op in ("+", "-", "*", "/", "^")):
                continue
            try:
                lhs_val = safe_eval_arithmetic(lhs)
            except Exception:
                continue
            rhs_val = _to_decimal(raw_rhs)
            if rhs_val is not None and abs(lhs_val - rhs_val) > tol:
                return False, f"invalid_intermediate_step:{lhs}!={raw_rhs}"
    return True, "ok"


def verify_hygiene(
    parsed_turn: dict[str, Any],
    *,
    require_identity: bool = False,
    forbid_user_name_as_self: str | None = None,
    max_words: int | None = None,
) -> tuple[bool, str]:
    if not parsed_turn.get("ended", False):
        return False, "missing_eos"
    content = str(parsed_turn.get("content") or "").strip()
    thought = str(parsed_turn.get("thought") or "").strip()
    combined = f"{thought}\n{content}".strip()
    if _DIRTY_OUT_RE.search(combined):
        return False, "dirty_or_third_party_leak"
    if has_4gram_loop(content) or has_4gram_loop(thought):
        return False, "4gram_repetition_loop"
    if parsed_turn.get("kind") == "text" and not content:
        return False, "empty_text_response"
    if require_identity:
        if MODEL_NAME.lower() not in content.lower() or CREATOR.lower() not in content.lower():
            return False, "missing_canonical_identity"
    if forbid_user_name_as_self:
        bad_pat = rf"\b(?:i am|my name is)\s+{re.escape(forbid_user_name_as_self)}\b"
        if re.search(bad_pat, content, flags=re.I):
            return False, "persona_inversion"
    if max_words is not None and len(content.split()) > max_words:
        return False, f"exceeded_max_words:{len(content.split())}>{max_words}"
    return True, "ok"


def verify_math_turn(
    parsed_turn: dict[str, Any],
    *,
    expression: str | None = None,
    expected_value: str | int | float | Decimal | None = None,
    tol: Decimal = Decimal("1e-3"),
    check_intermediate_steps: bool = True,
) -> tuple[bool, float, str]:
    ok_h, reason_h = verify_hygiene(parsed_turn)
    if not ok_h:
        return False, 0.0, reason_h
    if parsed_turn.get("kind") != "text":
        return False, 0.0, "unexpected_tool_call_on_mental_math"

    target = _to_decimal(expected_value) if expected_value is not None else None
    if target is None and expression is not None:
        target = safe_eval_arithmetic(expression)
    if target is None:
        raise ValueError("Provide expression or expected_value")

    content = str(parsed_turn.get("content") or "")
    thought = str(parsed_turn.get("thought") or "")
    got = extract_final_number(content)
    if got is None or abs(got - target) > tol:
        return False, 0.1, f"wrong_final_number:got={got},expected={target}"

    if check_intermediate_steps:
        ok_steps, step_reason = verify_step_equations(f"{thought}\n{content}", tol=tol)
        if not ok_steps:
            return False, 0.35, step_reason

    has_clean_steps = 1.0 if (thought or "=" in content) else 0.9
    return True, has_clean_steps, "ok"


def verify_state_snapshot_turn(
    parsed_turn: dict[str, Any],
    *,
    current_state: dict[str, str | int],
    overwritten_old_values: Sequence[str | int] = (),
    max_words: int | None = None,
) -> tuple[bool, float, str]:
    ok_h, reason_h = verify_hygiene(parsed_turn, max_words=max_words)
    if not ok_h:
        return False, 0.0, reason_h
    if parsed_turn.get("kind") != "text":
        return False, 0.0, "unexpected_tool_call_on_state_query"
    content = str(parsed_turn.get("content") or "")

    active_vals = {str(v).lower() for v in current_state.values()}
    for slot, val in current_state.items():
        if not token_boundary_present(content, str(val)):
            return False, 0.2, f"missing_current_value:{slot}={val}"

    for old_val in overwritten_old_values:
        if str(old_val).lower() in active_vals:
            continue
        if token_boundary_present(content, str(old_val)):
            return False, 0.15, f"stale_overwritten_value_leaked:{old_val}"

    return True, 1.0, "ok"


def validate_json_schema(instance: Any, schema: dict[str, Any]) -> tuple[bool, str]:
    """Validate tool arguments against a JSON Schema Draft-07 object/primitive definition."""
    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(instance, dict):
            return False, "expected_object"
        props = schema.get("properties", {})
        required = schema.get("required", [])
        for req in required:
            if req not in instance:
                return False, f"missing_required_key:{req}"
        # Strict key hygiene: reject hallucinated argument keys whenever properties are defined
        if props and schema.get("additionalProperties", False) is False:
            for key in instance:
                if key not in props:
                    return False, f"hallucinated_unknown_key:{key}"
        elif props:
            for key in instance:
                if key not in props:
                    return False, f"hallucinated_unknown_key:{key}"
        for key, val in instance.items():
            if key in props:
                ok_sub, sub_reason = validate_json_schema(val, props[key])
                if not ok_sub:
                    return False, f"key_{key}:{sub_reason}"
        return True, "ok"

    if expected_type == "string":
        if not isinstance(instance, str) or not instance.strip():
            return False, "expected_nonempty_string"
    elif expected_type == "integer":
        if isinstance(instance, bool) or not isinstance(instance, int):
            return False, "expected_integer"
    elif expected_type == "number":
        if isinstance(instance, bool) or not isinstance(instance, (int, float)):
            return False, "expected_number"
    elif expected_type == "boolean":
        if not isinstance(instance, bool):
            return False, "expected_boolean"
    elif expected_type == "array":
        if not isinstance(instance, list):
            return False, "expected_array"
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for elem in instance:
                ok_e, r_e = validate_json_schema(elem, item_schema)
                if not ok_e:
                    return False, f"array_item:{r_e}"

    if "enum" in schema and instance not in schema["enum"]:
        return False, f"invalid_enum:{instance}"
    return True, "ok"


def verify_mcp_tool_turn(
    parsed_turn: dict[str, Any],
    *,
    tools: Sequence[dict[str, Any]],
    expected_tool: str | None = None,
    expected_args: dict[str, Any] | None = None,
    should_abstain: bool = False,
    should_ask_clarification: bool = False,
) -> tuple[bool, float, str]:
    ok_h, reason_h = verify_hygiene(parsed_turn)
    if not ok_h:
        return False, 0.0, reason_h

    kind = parsed_turn.get("kind")
    content = str(parsed_turn.get("content") or "").strip()

    if should_abstain:
        if kind != "text":
            return False, 0.0, "false_positive_tool_call_when_abstaining"
        return True, 1.0, "ok"

    if should_ask_clarification:
        if kind != "text":
            return False, 0.0, "premature_tool_call_with_missing_required_arg"
        if "?" not in content:
            return False, 0.25, "missing_clarifying_question_mark"
        return True, 1.0, "ok"

    if kind != "tool_call":
        return False, 0.0, f"expected_tool_call_got_{kind}"
    tc = parsed_turn.get("tool_call")
    if not isinstance(tc, dict):
        return False, 0.0, "malformed_tool_call_dict"
    name = tc.get("name")
    args = tc.get("arguments")
    if expected_tool is not None and name != expected_tool:
        return False, 0.1, f"wrong_tool_name:got={name},expected={expected_tool}"

    tool_map = {t["name"]: (t.get("inputSchema") or t.get("parameters") or {"type": "object"}) for t in tools}
    if name not in tool_map:
        return False, 0.0, f"unknown_tool:{name}"
    ok_sch, sch_reason = validate_json_schema(args, tool_map[name])
    if not ok_sch:
        return False, 0.2, f"schema_violation:{sch_reason}"

    if expected_args is not None:
        for k, exp_v in expected_args.items():
            got_v = args.get(k)
            if isinstance(exp_v, str) and isinstance(got_v, str):
                if got_v.strip().lower() != exp_v.strip().lower():
                    return False, 0.3, f"arg_mismatch:{k}:got={got_v},expected={exp_v}"
            elif isinstance(exp_v, (int, float)) and not isinstance(exp_v, bool) and isinstance(got_v, (int, float)):
                if abs(float(got_v) - float(exp_v)) > 1e-4:
                    return False, 0.3, f"arg_mismatch:{k}:got={got_v},expected={exp_v}"
            elif got_v != exp_v:
                return False, 0.3, f"arg_mismatch:{k}:got={got_v},expected={exp_v}"

    return True, 1.0, "ok"


@dataclass
class RolloutVerifySpec:
    category: str
    prompt_messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    verifier_kind: str  # 'math' | 'state' | 'mcp' | 'chat'
    verifier_kwargs: dict[str, Any]


def grade_parsed_rollout(parsed_turn: dict[str, Any], spec: RolloutVerifySpec) -> tuple[bool, float, str]:
    if spec.verifier_kind == "math":
        return verify_math_turn(parsed_turn, **spec.verifier_kwargs)
    if spec.verifier_kind == "state":
        return verify_state_snapshot_turn(parsed_turn, **spec.verifier_kwargs)
    if spec.verifier_kind == "mcp":
        return verify_mcp_tool_turn(parsed_turn, tools=spec.tools or [], **spec.verifier_kwargs)
    if spec.verifier_kind == "chat":
        ok, reason = verify_hygiene(parsed_turn, **spec.verifier_kwargs)
        return ok, (1.0 if ok else 0.0), reason
    raise ValueError(f"Unknown verifier_kind: {spec.verifier_kind}")


def parsed_turn_to_assistant_msg(parsed_turn: dict[str, Any]) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant"}
    if parsed_turn.get("thought"):
        msg["thought"] = str(parsed_turn["thought"]).strip()
    if parsed_turn.get("kind") == "tool_call" and isinstance(parsed_turn.get("tool_call"), dict):
        msg["tool_call"] = parsed_turn["tool_call"]
        msg["content"] = ""
    else:
        msg["content"] = str(parsed_turn.get("content") or "").strip()
    return msg


def collect_onpolicy_dpo_pairs(
    model: GaneshLM,
    tokenizer: GaneshTokenizer,
    specs: Sequence[RolloutVerifySpec],
    *,
    num_rollouts: int = 8,
    temperature: float = 0.75,
    top_p: float = 0.92,
    max_new_tokens: int = 220,
    max_seq_len: int = 2048,
) -> dict[str, Any]:
    """Sample `G` on-policy completions per prompt (greedy + `G-1` nucleus rollouts), grade via Python verifiers,
    and emit audited `(chosen, rejected)` DPO pairs whenever a prompt yields both passing and failing rollouts.
    """
    if num_rollouts < 2:
        raise ValueError("num_rollouts must be >= 2")

    pairs: list[dict[str, Any]] = []
    stats = {
        "prompts_total": len(specs),
        "greedy_passed": 0,
        "any_rollout_passed": 0,
        "pairs_emitted": 0,
        "all_passed": 0,
        "all_failed": 0,
    }

    for spec in specs:
        prompt_enc = tokenizer.encode_chat(spec.prompt_messages, tools=spec.tools, for_generation=True)
        prompt_ids = prompt_enc["input_ids"]
        passing: list[tuple[float, dict[str, Any]]] = []
        failing: list[tuple[float, str, dict[str, Any]]] = []

        for r_idx in range(num_rollouts):
            temp = 0.0 if r_idx == 0 else temperature
            gen_ids = model.generate(
                prompt_ids,
                max_new_tokens=max_new_tokens,
                eos_id=tokenizer.eos_id,
                temperature=temp,
                top_p=top_p,
                repetition_penalty=1.0,
                no_repeat_ngram_size=0,
            )
            parsed = tokenizer.parse_assistant_turn(gen_ids)
            ok, score, reason = grade_parsed_rollout(parsed, spec)
            if r_idx == 0 and ok:
                stats["greedy_passed"] += 1
            asst_msg = parsed_turn_to_assistant_msg(parsed)
            if ok:
                passing.append((score, asst_msg))
            else:
                # Only keep non-empty rejected turns that can be cleanly tokenized in DPODataset
                has_payload = bool(asst_msg.get("content") or asst_msg.get("tool_call") or asst_msg.get("thought"))
                if has_payload:
                    failing.append((score, reason, asst_msg))

        if passing:
            stats["any_rollout_passed"] += 1
        if passing and not failing:
            stats["all_passed"] += 1
            continue
        if not passing:
            stats["all_failed"] += 1
            continue

        passing.sort(key=lambda x: x[0], reverse=True)
        failing.sort(key=lambda x: x[0])
        chosen_msg = passing[0][1]
        rej_reason, rejected_msg = failing[0][1], failing[0][2]

        candidate_row = {
            "category": f"onpolicy_{spec.category}",
            "prompt_messages": spec.prompt_messages,
            "chosen": chosen_msg,
            "rejected": rejected_msg,
            "tools": spec.tools,
            "reject_reason": rej_reason,
        }
        ok_dpo, _ = data_audit.audit_dpo_row(candidate_row, tokenizer, max_seq_len=max_seq_len)
        if ok_dpo:
            pairs.append(candidate_row)
            stats["pairs_emitted"] += 1

    return {"pairs": pairs, "stats": stats}


def self_test() -> None:
    import unittest

    class VerifiersTest(unittest.TestCase):
        def test_math_state_and_mcp_verifiers(self) -> None:
            # 1) Math bracket precedence + intermediate step verification
            good_math = {
                "kind": "text",
                "thought": "1) 13 - 8 = 5\n2) 6 * 5 = 30",
                "content": "30",
                "ended": True,
            }
            ok, score, reason = verify_math_turn(good_math, expression="6 * (13 - 8)")
            self.assertTrue(ok, reason)
            self.assertEqual(score, 1.0)

            bad_bracket = {
                "kind": "text",
                "thought": "1) 6 * 13 = 78\n2) 78 - 8 = 70",
                "content": "70",
                "ended": True,
            }
            ok_b, _, reason_b = verify_math_turn(bad_bracket, expression="6 * (13 - 8)")
            self.assertFalse(ok_b)
            self.assertIn("wrong_final_number", reason_b)

            lucky_bad_step = {
                "kind": "text",
                "thought": "1) 13 - 8 = 6\n2) 6 * 5 = 30",
                "content": "30",
                "ended": True,
            }
            ok_l, _, reason_l = verify_math_turn(lucky_bad_step, expression="6 * (13 - 8)")
            self.assertFalse(ok_l)
            self.assertIn("invalid_intermediate_step", reason_l)

            # 2) State snapshot verifier (catches stale overwritten value leakage & slot missing)
            state_pass = {"kind": "text", "content": "port=7443 | region=ap-south-1 | workers=24", "ended": True}
            ok_s, _, _ = verify_state_snapshot_turn(
                state_pass,
                current_state={"port": 7443, "region": "ap-south-1", "workers": 24},
                overwritten_old_values=[6100, "us-east-2", 12],
            )
            self.assertTrue(ok_s)

            state_leak = {
                "kind": "text",
                "content": "port=7443 (previously 6100) | region=ap-south-1 | workers=24",
                "ended": True,
            }
            ok_sl, _, r_sl = verify_state_snapshot_turn(
                state_leak,
                current_state={"port": 7443, "region": "ap-south-1", "workers": 24},
                overwritten_old_values=[6100],
            )
            self.assertFalse(ok_sl)
            self.assertIn("stale_overwritten_value_leaked", r_sl)

            # 3) MCP JSON Schema verifier (catches boolean-for-int, hallucinated keys, premature calls, false calls)
            tools = [
                {
                    "name": "circuit_power_calc",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "voltage_v": {"type": "number"},
                            "resistance_ohm": {"type": "integer"},
                            "element_id": {"type": "string"},
                        },
                        "required": ["voltage_v", "resistance_ohm", "element_id"],
                    },
                }
            ]
            valid_tc = {
                "kind": "tool_call",
                "tool_call": {
                    "name": "circuit_power_calc",
                    "arguments": {"voltage_v": 24, "resistance_ohm": 8, "element_id": "R-10"},
                },
                "content": "",
                "ended": True,
            }
            self.assertTrue(verify_mcp_tool_turn(valid_tc, tools=tools, expected_tool="circuit_power_calc")[0])

            bool_for_int_tc = {
                "kind": "tool_call",
                "tool_call": {
                    "name": "circuit_power_calc",
                    "arguments": {"voltage_v": 24, "resistance_ohm": True, "element_id": "R-10"},
                },
                "content": "",
                "ended": True,
            }
            ok_bool, _, r_bool = verify_mcp_tool_turn(bool_for_int_tc, tools=tools, expected_tool="circuit_power_calc")
            self.assertFalse(ok_bool)
            self.assertIn("expected_integer", r_bool)

            hallucinated_key_tc = {
                "kind": "tool_call",
                "tool_call": {
                    "name": "circuit_power_calc",
                    "arguments": {"voltage_v": 24, "resistance_ohm": 8, "element_id": "R-10", "priority": 300},
                },
                "content": "",
                "ended": True,
            }
            ok_hk, _, r_hk = verify_mcp_tool_turn(hallucinated_key_tc, tools=tools, expected_tool="circuit_power_calc")
            self.assertFalse(ok_hk)
            self.assertIn("hallucinated_unknown_key:priority", r_hk)

            clarify_ok = {"kind": "text", "content": "What is the resistance in ohms for resistor R-10?", "ended": True}
            self.assertTrue(verify_mcp_tool_turn(clarify_ok, tools=tools, should_ask_clarification=True)[0])

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(VerifiersTest)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        raise SystemExit(1)
    print("VERIFIERS_SELFTEST_OK")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        self_test()


if __name__ == "__main__":
    main()


def linear_solution(equation: str):
    """Exact solution set for integer affine equations. Reject unsupported notation."""
    from fractions import Fraction

    def coefficients(side):
        side = re.sub(r"\s+", "", side.replace("−", "-"))
        if not re.fullmatch(r"[+-]?(?:\d+x?|x)(?:[+-](?:\d+x?|x))*", side):
            raise ValueError(f"Unsupported affine expression {side!r}")
        slope = intercept = 0
        for term in re.findall(r"[+-]?(?:\d+x?|x)", side):
            if term.endswith("x"):
                slope += int(term[:-1] if term[:-1] not in ("", "+", "-") else term[:-1] + "1")
            else:
                intercept += int(term)
        return slope, intercept

    left, right = equation.split("=")
    a, b = coefficients(left)
    c, d = coefficients(right)
    if a == c:
        return "all" if b == d else "none"
    return Fraction(d - b, a - c)


def verify_linear_steps(equation: str, steps: list[str]) -> bool:
    """Fail closed on unsupported steps and require the isolated final solution."""
    try:
        target = linear_solution(equation)
        if not steps or any(linear_solution(s) != target for s in steps):
            return False
        return re.sub(r"\s+", "", steps[-1]) == f"x={target}"
    except (TypeError, ValueError, ZeroDivisionError):
        return False
