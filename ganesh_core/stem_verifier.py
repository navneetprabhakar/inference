"""Deterministic AST-sandboxed Python STEM executor & symbolic/numeric answer verifier (`ganesh_core/stem_verifier.py`).

Used across:
  1. `ganesh-stem` (`360.8M`) Tool-Integrated Reasoning (TIR) dataset construction & trace filtering.
  2. Live `<|tool_call|> python_stem_exec` inference loop during `ganesh-stem` evaluation and serving.
  3. Verifier-gated On-Policy RSO-DPO rollout grading (`chosen` vs `rejected`).
"""
from __future__ import annotations

import ast
import builtins
import cmath
import collections
import decimal
import fractions
import functools
import io
import itertools
import math
import multiprocessing as mp
import re
import signal
import statistics
from typing import Any

import numpy as np
import sympy

PYTHON_STEM_TOOL: dict[str, Any] = {
    "name": "python_stem_exec",
    "description": (
        "Execute sandboxed Python (math, fractions, decimal, cmath, itertools, statistics, numpy, sympy) "
        "to compute exact arithmetic, solve algebraic or calculus equations, and verify scientific formulas."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": "Self-contained Python code that prints intermediate checks and the final result.",
            }
        },
        "required": ["code"],
        "additionalProperties": False,
    },
}

ALLOWED_MODULES: dict[str, Any] = {
    "math": math,
    "cmath": cmath,
    "fractions": fractions,
    "Fraction": fractions.Fraction,
    "decimal": decimal,
    "Decimal": decimal.Decimal,
    "itertools": itertools,
    "functools": functools,
    "collections": collections,
    "statistics": statistics,
    "numpy": np,
    "np": np,
    "sympy": sympy,
    "sp": sympy,
}

SAFE_BUILTINS: dict[str, Any] = {
    k: getattr(builtins, k)
    for k in (
        "abs",
        "all",
        "any",
        "bin",
        "bool",
        "chr",
        "complex",
        "dict",
        "divmod",
        "enumerate",
        "filter",
        "float",
        "format",
        "frozenset",
        "hex",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "map",
        "max",
        "min",
        "next",
        "oct",
        "ord",
        "pow",
        "print",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "slice",
        "sorted",
        "str",
        "sum",
        "tuple",
        "type",
        "zip",
        "Exception",
        "ValueError",
        "ZeroDivisionError",
        "ArithmeticError",
    )
}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "open",
    "input",
    "__import__",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
}


def validate_stem_ast(code: str) -> tuple[bool, str]:
    """Validate that Python snippet only imports allowed STEM libraries and accesses no dunder internals."""
    if not code or not code.strip():
        return False, "empty_code"
    if len(code) > 8000:
        return False, "code_too_long"
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        return False, f"syntax_error: {exc.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod not in ALLOWED_MODULES:
                    return False, f"forbidden_import:{root_mod}"
        elif isinstance(node, ast.ImportFrom):
            root_mod = (node.module or "").split(".")[0]
            if root_mod not in ALLOWED_MODULES:
                return False, f"forbidden_import_from:{root_mod}"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                return False, f"forbidden_dunder_attr:{node.attr}"
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                return False, f"forbidden_dunder_name:{node.id}"
            if node.id in FORBIDDEN_CALLS:
                return False, f"forbidden_name:{node.id}"
    return True, "ok"


def _safe_import(name: str, globals_dict=None, locals_dict=None, fromlist=(), level: int = 0):
    if level != 0:
        raise ImportError("Relative imports disabled in STEM sandbox")
    root_mod = name.split(".")[0]
    if root_mod not in ALLOWED_MODULES:
        raise ImportError(f"Module {name!r} is not permitted in STEM sandbox")
    return __import__(name, globals_dict, locals_dict, fromlist, 0)


def _run_validated_ast(code: str, max_output_chars: int = 1024) -> tuple[bool, str]:
    tree = ast.parse(code, mode="exec")
    buf = io.StringIO()
    sb_builtins = dict(SAFE_BUILTINS)
    sb_builtins["__import__"] = _safe_import

    def _sb_print(*args: Any, sep: str = " ", end: str = "\n", **_kwargs: Any) -> None:
        buf.write(sep.join(str(a) for a in args) + end)
        if buf.tell() > max_output_chars * 4:
            raise RuntimeError("Output limit exceeded")

    sb_builtins["print"] = _sb_print
    env: dict[str, Any] = {
        "__builtins__": sb_builtins,
        "math": math,
        "Fraction": fractions.Fraction,
        "Decimal": decimal.Decimal,
        "np": np,
        "sympy": sympy,
        "sp": sympy,
    }

    import contextlib

    last_expr_node: ast.Expr | None = None
    with contextlib.redirect_stdout(buf):
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last_expr_node = tree.body[-1]
            exec_mod = ast.Module(body=tree.body[:-1], type_ignores=[])
            exec(compile(exec_mod, "<stem_sandbox>", "exec"), env, env)
            val = eval(compile(ast.Expression(last_expr_node.value), "<stem_sandbox>", "eval"), env, env)
            out = buf.getvalue().strip()
            if not out and val is not None:
                out = str(val).strip()
        else:
            exec(compile(tree, "<stem_sandbox>", "exec"), env, env)
            out = buf.getvalue().strip()

    if len(out) > max_output_chars:
        out = out[:max_output_chars] + "...[truncated]"
    return True, out


def _subproc_worker(code: str, conn) -> None:
    try:
        ok, out = _run_validated_ast(code)
        conn.send((ok, out))
    except BaseException as exc:
        conn.send((False, f"{type(exc).__name__}: {exc}"))
    finally:
        conn.close()


def execute_python_stem(code: str, *, timeout_sec: float = 2.5, use_subproc: bool = False) -> dict[str, Any]:
    """Execute AST-validated STEM Python snippet safely with strict wall-clock timeout."""
    clean = code.strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:python)?\s*", "", clean)
        clean = re.sub(r"\s*```$", "", clean).strip()
    ok_ast, reason = validate_stem_ast(clean)
    if not ok_ast:
        return {"ok": False, "output": "", "error": reason}

    if use_subproc:
        ctx = mp.get_context("fork")
        parent_conn, child_conn = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_subproc_worker, args=(clean, child_conn), daemon=True)
        proc.start()
        child_conn.close()
        proc.join(timeout_sec)
        if proc.is_alive():
            proc.terminate()
            proc.join(0.5)
            parent_conn.close()
            return {"ok": False, "output": "", "error": "timeout"}
        if parent_conn.poll():
            ok_run, msg = parent_conn.recv()
            parent_conn.close()
            return {"ok": ok_run, "output": msg if ok_run else "", "error": "" if ok_run else msg}
        parent_conn.close()
        return {"ok": False, "output": "", "error": "worker_crashed"}

    # Fast in-process execution using SIGALRM when running on main thread (100x faster for 100k dataset rows)
    use_alarm = hasattr(signal, "SIGALRM")
    old_handler = None
    try:
        if use_alarm:
            def _alarm_hdl(_signum, _frame):
                raise TimeoutError("execution_timeout")

            old_handler = signal.signal(signal.SIGALRM, _alarm_hdl)
            signal.setitimer(signal.ITIMER_REAL, timeout_sec)
        ok_run, out = _run_validated_ast(clean)
        return {"ok": ok_run, "output": out, "error": ""}
    except ValueError as exc:
        # signal.signal raises ValueError if called outside main thread -> fall back to fork subprocess
        if "main thread" in str(exc):
            return execute_python_stem(clean, timeout_sec=timeout_sec, use_subproc=True)
        return {"ok": False, "output": "", "error": f"ValueError: {exc}"}
    except BaseException as exc:
        return {"ok": False, "output": "", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if use_alarm and old_handler is not None:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, old_handler)


def extract_last_boxed(text: str) -> str | None:
    """Extract content of the last `\\boxed{...}` or `\\fbox{...}` expression with balanced braces."""
    idx = text.rfind("\\boxed")
    if idx < 0:
        idx = text.rfind("\\fbox")
    if idx < 0:
        return None
    if text[idx:].startswith("\\boxed "):
        return text[idx + len("\\boxed ") :].split("$")[0].split("\n")[0].strip()
    brace_start = text.find("{", idx)
    if brace_start < 0:
        return None
    depth = 0
    for i in range(brace_start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[brace_start + 1 : i].strip()
    return None


def extract_stem_answer(text: str) -> str:
    """Extract canonical final answer from boxed LaTeX, `####`, `Final:`, MCQ letter, or last numeric expression."""
    if not text:
        return ""
    boxed = extract_last_boxed(text)
    if boxed is not None:
        return boxed
    m_hash = re.search(r"####\s*([^\n]+)", text)
    if m_hash:
        return m_hash.group(1).strip().rstrip(".")
    m_ans = re.search(r"(?i)(?:final\s+answer|answer)\s*(?:is|:|=)\s*([^\n]+)", text)
    if m_ans:
        cand = m_ans.group(1).strip().rstrip(".")
        b2 = extract_last_boxed(cand)
        return b2 if b2 is not None else cand
    nums = re.findall(r"-?\d[\d,]*\.?\d*(?:/\d+)?", text)
    if nums:
        return nums[-1].replace(",", "")
    return text.strip().splitlines()[-1].strip().rstrip(".")


def _latex_to_sympy_str(expr: str) -> str:
    s = expr.strip()
    s = s.replace("\\left", "").replace("\\right", "").replace("\\$", "").replace("$", "")
    s = re.sub(r"\\(?:text|mathrm|mathbf|textbf)\s*\{([^{}]*)\}", r"\1", s)
    s = s.replace("\\pi", "(pi)").replace("π", "(pi)")
    s = s.replace("\\infty", "oo").replace("\\cdot", "*").replace("\\times", "*").replace("×", "*").replace("÷", "/")
    # Iteratively unwrap innermost {..} macros (\sqrt{..}, \frac{..}{..}) from inside out BEFORE converting { } -> ( )
    for _ in range(8):
        s_new = re.sub(r"\\sqrt\s*\{([^{}]*)\}", r"sqrt(\1)", s)
        s_new = re.sub(r"\\d?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"((\1)/(\2))", s_new)
        if s_new == s:
            break
        s = s_new
    s = s.replace("^", "**").replace("{", "(").replace("}", ")")
    s = s.replace("\\", "")
    s = re.sub(r"(\d)\s*\(", r"\1*(", s)
    s = re.sub(r"\)\s*\(", r")*(", s)
    s = re.sub(r"(\d)\s*([a-zA-Z])", r"\1*\2", s)
    return s.strip()


def _strip_currency_and_units(s: str) -> str:
    s = s.strip()
    s = s.replace("\\$", "").replace("$", "").replace("\\%", "%")
    # Strip trailing \text{...} or \mathrm{...} unit annotations inside \boxed{42 \text{ m/s}}
    s = re.sub(r"\s*\\(?:text|mathrm|textit|textbf)\s*\{[^{}]*\}\s*$", "", s).strip()
    return s


def _clean_norm_str(s: str) -> str:
    s = _strip_currency_and_units(s)
    s = re.sub(r"^\\?(?:boxed|text|mathrm)\{(.*)\}$", r"\1", s).strip()
    s = _strip_currency_and_units(s)
    s = s.replace(",", "").replace(" ", "").rstrip("%.")
    return s.lower()


def _try_float(s: str) -> float | None:
    c = _strip_currency_and_units(s).replace(",", "").rstrip("%.").strip()
    # Also handle numeric value followed by plain English unit word when gold is numeric, e.g. "18 dollars"
    m_unit = re.fullmatch(r"(-?\d+(?:\.\d+)?(?:/\d+)?)\s+[a-zA-Z][a-zA-Z/\^\-\s]*", c)
    if m_unit:
        c = m_unit.group(1)
    try:
        return float(c)
    except ValueError:
        pass
    if "/" in c and c.count("/") == 1:
        a, b = c.split("/")
        try:
            bv = float(b)
            return float(a) / bv if bv != 0 else None
        except ValueError:
            return None
    return None


def verify_stem_answer(pred_raw: str, gold_raw: str, *, rel_tol: float = 1e-4, abs_tol: float = 1e-6) -> bool:
    """Verify mathematical / scientific equivalence between predicted text (or extracted answer) and gold answer."""
    p_strip = pred_raw.strip()
    needs_extract = (
        "\n" in p_strip
        or "\\boxed" in p_strip
        or "\\fbox" in p_strip
        or "####" in p_strip
        or len(p_strip.split()) > 3
        or bool(re.search(r"(?i)\b(?:answer|therefore|thus)\b", p_strip))
    )
    pred = extract_stem_answer(p_strip) if needs_extract else p_strip
    gold = extract_last_boxed(gold_raw) or gold_raw.strip()
    if not pred or not gold:
        return False

    if _clean_norm_str(pred) == _clean_norm_str(gold):
        return True

    # Multiple-choice single letter match (e.g., "(B)" or "B" vs "B")
    if re.fullmatch(r"\(?[A-Ea-e]\)?", gold.strip()):
        g_let = gold.strip().strip("()").upper()
        m_let = re.fullmatch(r"\(?([A-Ea-e])\)?(?:[\.\):].*)?", pred.strip())
        if m_let:
            return m_let.group(1).upper() == g_let

    pf = _try_float(pred)
    gf = _try_float(gold)
    if pf is not None and gf is not None:
        return math.isclose(pf, gf, rel_tol=rel_tol, abs_tol=abs_tol)

    p_tup = pred.replace("\\left", "").replace("\\right", "").strip()
    g_tup = gold.replace("\\left", "").replace("\\right", "").strip()
    # Tuple / ordered pair comparison e.g. `(3, \pi/2)`
    if p_tup.startswith("(") and p_tup.endswith(")") and g_tup.startswith("(") and g_tup.endswith(")"):
        p_parts = [x.strip() for x in p_tup[1:-1].split(",")]
        g_parts = [x.strip() for x in g_tup[1:-1].split(",")]
        if len(p_parts) == len(g_parts) and len(p_parts) > 1:
            return all(verify_stem_answer(px, gx, rel_tol=rel_tol, abs_tol=abs_tol) for px, gx in zip(p_parts, g_parts))

    # SymPy symbolic / numeric equivalence
    try:
        ps = sympy.sympify(_latex_to_sympy_str(pred), locals={"pi": sympy.pi, "e": sympy.E, "sqrt": sympy.sqrt, "oo": sympy.oo})
        gs = sympy.sympify(_latex_to_sympy_str(gold), locals={"pi": sympy.pi, "e": sympy.E, "sqrt": sympy.sqrt, "oo": sympy.oo})
        diff = sympy.simplify(ps - gs)
        if diff == 0:
            return True
        if not ps.free_symbols and not gs.free_symbols:
            return math.isclose(complex(ps.evalf()).real, complex(gs.evalf()).real, rel_tol=rel_tol, abs_tol=abs_tol) and math.isclose(
                complex(ps.evalf()).imag, complex(gs.evalf()).imag, abs_tol=abs_tol
            )
    except Exception:
        return False
    return False
