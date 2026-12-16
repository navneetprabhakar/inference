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


if __name__ == "__main__":
    unittest.main()
