from __future__ import annotations

import unittest

from ganesh_core.stem_verifier import (
    PYTHON_STEM_TOOL,
    execute_python_stem,
    extract_stem_answer,
    validate_stem_ast,
    verify_stem_answer,
)


class TestStemVerifier(unittest.TestCase):
    def test_ast_blocks_unsafe_imports_and_dunders(self) -> None:
        self.assertFalse(validate_stem_ast("import os\nos.system('ls')")[0])
        self.assertFalse(validate_stem_ast("import subprocess")[0])
        self.assertFalse(validate_stem_ast("().__class__.__bases__[0].__subclasses__()")[0])
        self.assertFalse(validate_stem_ast("open('/etc/passwd').read()")[0])
        self.assertTrue(validate_stem_ast("import sympy as sp\nx = sp.Symbol('x')\nprint(sp.solve(x**2 - 9, x))")[0])

    def test_execute_python_stem_sympy_and_math(self) -> None:
        r1 = execute_python_stem("import sympy as sp\nx = sp.Symbol('x')\nprint(sp.integrate(3*x**2, (x, 0, 4)))")
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["output"], "64")

        r2 = execute_python_stem("from fractions import Fraction\nFraction(1, 3) + Fraction(1, 6)")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["output"], "1/2")

        r_bad = execute_python_stem("while True:\n    pass", timeout_sec=0.25)
        self.assertFalse(r_bad["ok"])

    def test_verify_stem_answer_symbolic_and_latex(self) -> None:
        self.assertEqual(PYTHON_STEM_TOOL["name"], "python_stem_exec")
        self.assertEqual(extract_stem_answer("Therefore the result is \\boxed{\\frac{\\sqrt{2}}{2}}."), "\\frac{\\sqrt{2}}{2}")
        self.assertTrue(verify_stem_answer("Final: \\boxed{\\frac{1}{\\sqrt{2}}}", "\\frac{\\sqrt{2}}{2}"))
        self.assertTrue(verify_stem_answer("\\boxed{\\left( 3, \\frac{\\pi}{2} \\right)}", "(3, pi/2)"))
        self.assertTrue(verify_stem_answer("#### 1,250.5", "1250.50"))
        self.assertFalse(verify_stem_answer("\\boxed{42}", "43"))

    def test_bug_c1_unsupervised_corrupted_assistant_turn_and_c4_gate_prompt(self) -> None:
        from ganesh_core.build_unified_nonconflicting_v4 import build_two_turn_python_error_recovery
        from ganesh_core.eval_ganesh_stem import build_precision_gate_40
        from ganesh_core.tokenizer import IGNORE_INDEX, GaneshTokenizer

        tok = GaneshTokenizer()
        seed = [
            {
                "tools": [PYTHON_STEM_TOOL],
                "messages": [
                    {"role": "system", "content": "Solve accurately."},
                    {"role": "user", "content": "Compute sqrt(144) + 5."},
                    {
                        "role": "assistant",
                        "thought": "Run Python.",
                        "tool_call": {"name": "python_stem_exec", "arguments": {"code": "import math\nans = math.sqrt(144) + 5\nprint(int(ans))"}},
                    },
                    {"role": "tool", "name": "python_stem_exec", "content": "17"},
                    {"role": "assistant", "thought": "State final boxed value.", "content": "The answer is \\boxed{17}."},
                ],
            }
        ]
        rec = build_two_turn_python_error_recovery(seed, target_n=1)
        self.assertEqual(len(rec), 1)
        self.assertIs(rec[0]["messages"][2].get("supervised"), False)

        enc = tok.encode_chat(rec[0]["messages"], tools=rec[0]["tools"])
        bad_code = rec[0]["messages"][2]["tool_call"]["arguments"]["code"]
        good_code = rec[0]["messages"][4]["tool_call"]["arguments"]["code"]
        sup_text = tok.decode([tid for tid, lbl in zip(enc["input_ids"], enc["labels"]) if lbl != IGNORE_INDEX])
        self.assertNotIn("Run Python.", sup_text)
        self.assertNotIn("math.sqroot(144)", sup_text)
        self.assertIn("math.sqrt(144)", sup_text)

        for item in build_precision_gate_40():
            if item["kind"] == "quant_stem":
                self.assertEqual(item["q"].count("\\boxed{}"), 1)

    def test_verify_cot_non_regression_hard_gate(self) -> None:
        from ganesh_core.eval_ganesh_stem import verify_cot_non_regression

        base_dual = {
            "tools_off_cot": {
                "math500": {"accuracy": 15.0},
                "gsm8k": {"accuracy": 13.0},
                "mmlu_stem_19": {"accuracy": 24.21},
                "precision_gate_40": {"accuracy": 40.0},
            }
        }
        cand_ok = {
            "tools_off_cot": {
                "math500": {"accuracy": 18.0},
                "gsm8k": {"accuracy": 13.0},
                "mmlu_stem_19": {"accuracy": 32.63},
                "precision_gate_40": {"accuracy": 47.5},
            }
        }
        self.assertTrue(verify_cot_non_regression(cand_ok, base_dual)["passed"])

        cand_drop = {
            "tools_off_cot": {
                "math500": {"accuracy": 14.0},
                "gsm8k": {"accuracy": 18.0},
                "mmlu_stem_19": {"accuracy": 35.0},
                "precision_gate_40": {"accuracy": 50.0},
            }
        }
        res_drop = verify_cot_non_regression(cand_drop, base_dual)
        self.assertFalse(res_drop["passed"])
        self.assertIn("cot_math500: 14.0 < 15.0", res_drop["regressions"])


if __name__ == "__main__":
    unittest.main()
