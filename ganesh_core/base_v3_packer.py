"""Equation- and code-preserving STEM parser + 4-stream zero-replay `.u16` continual pretraining packer.

Streams (`V3_MIX`):
- `math_bodmas`   (28%): FineMath/OpenWebMath + step-by-step BODMAS, nested brackets, fractions, and linear/kinematic algebra.
- `stem_teaching` (27%): Equation-, code-, and table-preserved OpenStax STEM modules + FineWeb-Edu / Cosmopedia tutorials.
- `dialogue_state`(23%): Long-horizon (6-14 turn, 1K-4K token) multi-turn chat, Socratic tutoring, and 4-slot state-mutation traces.
- `code_schema`   (22%): Permissive Python/JSON/SQL code, stateful variable-overwrite traces, and 4-to-8 tool unseen MCP JSON Schema trajectories.

All documents are stored as complete `<|bos|>...<|eos|>` uint16 sequences (`<= seq_len`) so `PretrainShardDataset`
isolates every document with `doc_ids` and 0-based `pos_ids`.
"""
from __future__ import annotations

import argparse
from collections import Counter
import fractions
import hashlib
import json
import math
from pathlib import Path
import random
import re
import shutil
import sqlite3
import tempfile
import unicodedata
import xml.etree.ElementTree as ET

import numpy as np

from ganesh_core import CREATOR, MODEL_NAME, data_audit
from ganesh_core.tokenizer import GaneshTokenizer

V3_MIX: dict[str, float] = {
    "math_bodmas": 0.28,
    "stem_teaching": 0.27,
    "dialogue_state": 0.23,
    "code_schema": 0.22,
}

DIRTY_RE = re.compile(
    r"<\||<(?:number|name|person|email|phone|url|address|location|org|date|time|id|unk|redacted|pii)>|"
    r"\[(?:REDACTED|PII)\]|ChatGPT|OpenAI|Anthropic|Claude|Gemini|DeepSeek|"
    r"Qwen|Llama|Mistral|Hugging\s*Face|as an AI language model",
    re.I,
)

_OP_TRANSLATE = str.maketrans(
    {
        "−": "-",
        "–": "-",
        "—": "-",
        "⋅": "*",
        "×": "*",
        "∗": "*",
        "÷": "/",
        "\u00a0": " ",
        "\u2009": " ",
        "\u200b": "",
    }
)


def disk_guard(path: str | Path, extra_bytes: int = 0, min_free_gb: float = 20.0) -> None:
    if not math.isfinite(min_free_gb) or min_free_gb < 20.0:
        raise ValueError("min_free_gb must be finite and >= 20.0 GiB")
    p = Path(path).resolve()
    while not p.exists():
        p = p.parent
    if shutil.disk_usage(p).free < min_free_gb * (1024**3) + extra_bytes:
        raise RuntimeError(f"20 GiB free-disk guard triggered at {p}")


def text_digest(text: str) -> str:
    norm = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def is_clean_text(text: str) -> bool:
    return bool(text and text.strip()) and not DIRTY_RE.search(text) and not data_audit._SIGNOFF.search(text)


def _local_tag(elem: ET.Element) -> str:
    return elem.tag.rsplit("}", 1)[-1]


def _needs_parens(expr: str) -> bool:
    s = expr.strip()
    if not s:
        return False
    if s.startswith("(") and s.endswith(")"):
        depth = 0
        for idx, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    break
        else:
            if depth == 0:
                return False
    return bool(re.search(r"\s|[+\-*/=<>^]", s)) and len(s) > 1


def _wrap_atom(expr: str) -> str:
    s = expr.strip()
    return f"({s})" if _needs_parens(s) else s


def render_mathml(elem: ET.Element) -> str:
    """Convert a MathML subtree into clean ASCII/algebraic notation preserving brackets, powers, fractions, and subscripts."""
    tag = _local_tag(elem)
    children = list(elem)

    if tag in ("annotation", "annotation-xml"):
        return ""
    if tag == "semantics" and children:
        return render_mathml(children[0])
    if tag in ("mi", "mn", "mo", "mtext", "ms"):
        raw = "".join(elem.itertext()).translate(_OP_TRANSLATE).strip()
        if tag == "mo" and raw in ("=", "+", "-", "*", "/", "<", ">", "<=", ">=", "≤", "≥", "≠", "→", "⇌"):
            return f" {raw} "
        return raw
    if tag == "mspace":
        return " "
    if tag == "mfrac" and len(children) >= 2:
        num = render_mathml(children[0]).strip()
        den = render_mathml(children[1]).strip()
        return f"{_wrap_atom(num)} / {_wrap_atom(den)}"
    if tag == "msup" and len(children) >= 2:
        base = render_mathml(children[0]).strip()
        exp = render_mathml(children[1]).strip()
        return f"{_wrap_atom(base)}^{_wrap_atom(exp)}"
    if tag == "msub" and len(children) >= 2:
        base = render_mathml(children[0]).strip()
        sub = render_mathml(children[1]).strip()
        sub_clean = f"({sub})" if re.search(r"\s", sub) else sub
        return f"{base}_{sub_clean}"
    if tag == "msubsup" and len(children) >= 3:
        base = render_mathml(children[0]).strip()
        sub = render_mathml(children[1]).strip()
        sup = render_mathml(children[2]).strip()
        return f"{base}_{sub}^{_wrap_atom(sup)}"
    if tag == "msqrt":
        inner = " ".join(render_mathml(c) for c in children).strip()
        return f"sqrt({inner})"
    if tag == "mroot" and len(children) >= 2:
        rad = render_mathml(children[0]).strip()
        deg = render_mathml(children[1]).strip()
        return f"root({deg}, {rad})"
    if tag == "mfenced":
        open_ch = elem.attrib.get("open", "(")
        close_ch = elem.attrib.get("close", ")")
        sep = elem.attrib.get("separators", ",")
        sep_ch = (sep[0] if sep else ",") + " "
        inner = sep_ch.join(render_mathml(c).strip() for c in children if render_mathml(c).strip())
        return f"{open_ch}{inner}{close_ch}"
    if tag == "mtable":
        rows = []
        for row in children:
            if _local_tag(row) in ("mtr", "mlabeledtr"):
                cells = [render_mathml(c).strip() for c in row if _local_tag(c) == "mtd"]
                if cells:
                    rows.append(", ".join(cells))
        return "[" + "; ".join(rows) + "]"

    parts: list[str] = []
    if elem.text and elem.text.strip():
        parts.append(elem.text.translate(_OP_TRANSLATE).strip())
    for child in children:
        rendered = render_mathml(child)
        if rendered:
            parts.append(rendered)
        if child.tail and child.tail.strip():
            parts.append(child.tail.translate(_OP_TRANSLATE).strip())
    joined = "".join(parts)
    joined = re.sub(r"\s+", " ", joined)
    joined = re.sub(r"\(\s+", "(", joined)
    joined = re.sub(r"\s+\)", ")", joined)
    return joined.strip()


def _render_table(table_elem: ET.Element) -> str:
    rows_out: list[list[str]] = []
    for row in table_elem.iter():
        if _local_tag(row) != "row":
            continue
        cells = []
        for cell in row:
            if _local_tag(cell) == "entry":
                cell_txt = " ".join(render_cnxml_inline(cell).split())
                cells.append(cell_txt.replace("|", "/"))
        if any(cells):
            rows_out.append(cells)
    if not rows_out:
        return ""
    width = max(len(r) for r in rows_out)
    norm_rows = [r + [""] * (width - len(r)) for r in rows_out[:24]]
    lines = ["| " + " | ".join(norm_rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    for r in norm_rows[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def render_cnxml_inline(elem: ET.Element) -> str:
    """Render a CNXML paragraph/inline element preserving `<math>`, `<equation>`, `<code>`, and `<table>`."""
    tag = _local_tag(elem)
    if tag in ("media", "image", "figure"):
        return ""
    if tag == "math":
        m = render_mathml(elem)
        return f" {m} " if m else ""
    if tag == "equation":
        math_nodes = [c for c in elem if _local_tag(c) == "math"]
        if math_nodes:
            m = " ".join(render_mathml(c) for c in math_nodes).strip()
            return f"\nEquation: {m}\n" if m else ""
        inner = " ".join(render_cnxml_inline(c) for c in elem).strip()
        return f"\nEquation: {inner}\n" if inner else ""
    if tag == "code":
        raw_code = "".join(elem.itertext()).strip("\r\n")
        if not raw_code.strip():
            return ""
        lang = elem.attrib.get("data-lang", elem.attrib.get("lang", "")).strip().lower()
        is_inline = "inline" in elem.attrib.get("class", "").lower() and "\n" not in raw_code
        if is_inline:
            return f" `{raw_code.strip()}` "
        fence = f"```{lang}\n{raw_code}\n```" if lang else f"```\n{raw_code}\n```"
        return f"\n{fence}\n"
    if tag == "table":
        tbl = _render_table(elem)
        return f"\n{tbl}\n" if tbl else ""
    if tag == "sup":
        inner = "".join(elem.itertext()).strip()
        return f"^{_wrap_atom(inner)}" if inner else ""
    if tag == "sub":
        inner = "".join(elem.itertext()).strip()
        return f"_{inner}" if inner else ""

    parts: list[str] = []
    if elem.text:
        parts.append(elem.text.translate(_OP_TRANSLATE))
    for child in elem:
        parts.append(render_cnxml_inline(child))
        if child.tail:
            parts.append(child.tail.translate(_OP_TRANSLATE))
    return "".join(parts)


def render_cnxml_block(elem: ET.Element) -> str:
    raw = render_cnxml_inline(elem)
    lines = []
    in_fence = False
    for line in raw.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            lines.append(line.strip())
        elif in_fence:
            lines.append(line.rstrip())
        else:
            cleaned = " ".join(line.split())
            if cleaned:
                lines.append(cleaned)
    return "\n".join(lines).strip()


def extract_openstax_stem_documents(
    openstax_dir: str | Path,
    tokenizer: GaneshTokenizer | None = None,
    *,
    max_doc_tokens: int = 2400,
    min_chars: int = 120,
    stats: Counter | None = None,
):
    """Yield coherent equation-, code-, and table-preserved textbook passages grouped by module/section."""
    tok = tokenizer or GaneshTokenizer()
    base = Path(openstax_dir)
    if not base.exists():
        return
    for path in sorted(base.rglob("*")):
        if path.suffix not in (".cnxml", ".xml"):
            continue
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            if stats is not None:
                stats["invalid_xml"] += 1
            continue

        title_el = next((c for c in root if _local_tag(c) == "title"), None)
        mod_title = " ".join("".join(title_el.itertext()).split()) if title_el is not None else ""
        content_el = next((c for c in root if _local_tag(c) == "content"), root)

        blocks: list[str] = []
        if mod_title:
            blocks.append(f"# {mod_title}")

        def collect(container: ET.Element) -> None:
            for child in container:
                ctag = _local_tag(child)
                if ctag == "title":
                    t = " ".join("".join(child.itertext()).split())
                    if t:
                        blocks.append(f"## {t}")
                elif ctag in ("para", "p", "equation", "code", "table"):
                    txt = render_cnxml_block(child)
                    if txt:
                        blocks.append(txt)
                elif ctag in ("section", "example", "note", "exercise", "problem", "solution", "list", "item"):
                    collect(child)

        collect(content_el)

        cur_chunks: list[str] = []
        cur_toks = 0
        for blk in blocks:
            btoks = len(tok.encode_ordinary(blk)) + 2
            if btoks > 4000:
                continue
            if cur_chunks and cur_toks + btoks > max_doc_tokens:
                doc = "\n\n".join(cur_chunks).strip()
                if len(doc) >= min_chars:
                    yield doc, str(path)
                cur_chunks, cur_toks = [blk], btoks
            else:
                cur_chunks.append(blk)
                cur_toks += btoks
        if cur_chunks:
            doc = "\n\n".join(cur_chunks).strip()
            if len(doc) >= min_chars:
                yield doc, str(path)


def generate_math_bodmas_derivations(seed: int, count: int = 60_000):
    """Step-by-step BODMAS, nested brackets, distributive contrast, fractions, linear algebra, and IIT-foundation kinematics."""
    rng = random.Random(seed)
    for i in range(count):
        kind = i % 6
        if kind == 0:
            # Explicit bracket precedence vs non-bracket contrast: fixes `6 * (13 - 8)` collapsing to `6 * 13 - 8`
            a = rng.randint(3, 45)
            b = rng.randint(12, 95)
            c = rng.randint(2, b - 2)
            d = rng.randint(2, 60)
            inner = b - c
            prod = a * inner
            ans = prod + d
            no_bracket = a * b - c + d
            yield (
                f"Evaluate {a} * ({b} - {c}) + {d} using strict BODMAS bracket precedence.\n"
                f"Step 1 (Brackets first): {b} - {c} = {inner}. Do NOT multiply {a} * {b} before subtracting {c}.\n"
                f"Step 2 (Multiplication): {a} * {inner} = {prod}.\n"
                f"Step 3 (Addition): {prod} + {d} = {ans}.\n"
                f"Contrast check: without parentheses, {a} * {b} - {c} + {d} would equal {no_bracket}, "
                f"whereas with parentheses {a} * ({b} - {c}) + {d} = {ans}."
            )
        elif kind == 1:
            # Nested brackets + signed power + division/multiplication left-to-right
            p = rng.randint(2, 12)
            q = rng.randint(2, 9)
            r = rng.randint(3, 25)
            s = rng.randint(2, 15)
            k = rng.randint(2, 8)
            diff = r - s
            sq = q * q
            inner_b = sq + k * diff
            total = p * inner_b
            yield (
                f"Evaluate {p} * ({q}^2 + {k} * ({r} - {s})).\n"
                f"Step 1 (Innermost parentheses): {r} - {s} = {diff}.\n"
                f"Step 2 (Exponent inside outer brackets): {q}^2 = {sq}.\n"
                f"Step 3 (Multiplication inside outer brackets): {k} * {diff} = {k * diff}.\n"
                f"Step 4 (Outer bracket sum): {sq} + {k * diff} = {inner_b}.\n"
                f"Step 5 (Final product): {p} * {inner_b} = {total}.\n"
                f"Final value: {total}."
            )
        elif kind == 2:
            # Linear equation solving ax + b = cx + d with exact verification
            x_val = rng.randint(-18, 28)
            a = rng.randint(4, 15)
            c = rng.randint(1, a - 1)
            b = rng.randint(-40, 50)
            d = (a - c) * x_val + b
            b_str = f"+ {b}" if b >= 0 else f"- {-b}"
            d_str = f"+ {d}" if d >= 0 else f"- {-d}"
            lhs_check = a * x_val + b
            yield (
                f"Solve the linear equation for x: {a}x {b_str} = {c}x {d_str}.\n"
                f"Step 1 (Collect x terms on the left): ({a} - {c})x {b_str} = {d}, so {a - c}x {b_str} = {d}.\n"
                f"Step 2 (Isolate the variable term): {a - c}x = {d} - ({b}) = {d - b}.\n"
                f"Step 3 (Divide both sides by {a - c}): x = {d - b} / {a - c} = {x_val}.\n"
                f"Verification: LHS = {a}*({x_val}) + ({b}) = {lhs_check}; RHS = {c}*({x_val}) + ({d}) = {lhs_check}."
            )
        elif kind == 3:
            # Exact fraction arithmetic with GCD simplification
            n1, d1 = rng.randint(1, 11), rng.randint(2, 12)
            n2, d2 = rng.randint(1, 11), rng.randint(2, 12)
            f1, f2 = fractions.Fraction(n1, d1), fractions.Fraction(n2, d2)
            lcm_d = (d1 * d2) // math.gcd(d1, d2)
            m1, m2 = lcm_d // d1, lcm_d // d2
            raw_num = n1 * m1 + n2 * m2
            res = f1 + f2
            yield (
                f"Add the fractions {n1}/{d1} + {n2}/{d2} and simplify to lowest terms.\n"
                f"Step 1 (Least common denominator): lcm({d1}, {d2}) = {lcm_d}.\n"
                f"Step 2 (Convert each fraction): {n1}/{d1} = {n1 * m1}/{lcm_d} and {n2}/{d2} = {n2 * m2}/{lcm_d}.\n"
                f"Step 3 (Sum numerators): ({n1 * m1} + {n2 * m2})/{lcm_d} = {raw_num}/{lcm_d}.\n"
                f"Step 4 (Reduce by gcd = {math.gcd(raw_num, lcm_d)}): {res.numerator}/{res.denominator}"
                + (f" = {res.numerator}." if res.denominator == 1 else ".")
            )
        elif kind == 4:
            # Multi-digit place-value decomposition & carry verification
            x = rng.randint(115, 899)
            y = rng.randint(23, 97)
            yt, yo = (y // 10) * 10, y % 10
            p1, p2 = x * yt, x * yo
            tot = p1 + p2
            sub_z = rng.randint(85, 650)
            yield (
                f"Compute {x} * {y} - {sub_z} using distributive place-value decomposition.\n"
                f"Step 1 (Split {y} into tens and ones): {y} = {yt} + {yo}.\n"
                f"Step 2 (Partial products): {x} * {yt} = {p1}, and {x} * {yo} = {p2}.\n"
                f"Step 3 (Sum partial products): {p1} + {p2} = {tot}.\n"
                f"Step 4 (Subtract {sub_z}): {tot} - {sub_z} = {tot - sub_z}.\n"
                f"Answer: {tot - sub_z}."
            )
        else:
            # Elementary kinematics / physics problem (IIT & Teaching quantitative foundation)
            u = rng.randint(2, 25)
            acc = rng.randint(2, 12) * 2
            t = rng.randint(2, 9)
            v = u + acc * t
            disp = u * t + (acc * t * t) // 2
            yield (
                f"Kinematics derivation: A particle starts with initial velocity u = {u} m/s and moves with "
                f"constant acceleration a = {acc} m/s^2 for time t = {t} s. Find final velocity v and displacement s.\n"
                f"1) Final velocity: v = u + a * t = {u} + {acc} * {t} = {u} + {acc * t} = {v} m/s.\n"
                f"2) Displacement: s = u * t + (1/2) * a * t^2 = {u} * {t} + (1/2) * {acc} * ({t}^2) "
                f"= {u * t} + {acc // 2} * {t * t} = {u * t} + {(acc // 2) * t * t} = {disp} m.\n"
                f"Summary: v = {v} m/s, s = {disp} m."
            )


def generate_long_socratic_and_state_dialogues(seed: int, count: int = 16_000):
    """8-to-10 turn Socratic teaching & 4-slot multi-mutation state-tracking dialogues."""
    rng = random.Random(seed + 303)
    students = ("Aarav", "Meera", "Kiran", "Diya", "Rohan", "Ananya", "Kabir", "Sneha", "pranav", "Tara")
    services = ("auth-gateway", "billing-worker", "search-indexer", "vector-router", "ledger-sync", " telemetry-api")
    regions = ("ap-south-1", "us-east-2", "eu-west-1", "ap-southeast-1", "us-west-2", "eu-central-1")
    modes = ("strict-tls", "mtls-enforced", "canary-read", "active-passive", "quorum-write")

    for i in range(count):
        if i % 2 == 0:
            # 8-turn Socratic math/teaching dialogue holding student name, mistake, and chained follow-up
            student = students[i % len(students)].strip().title()
            a = rng.randint(4, 14)
            b = rng.randint(11, 29)
            c = rng.randint(3, b - 2)
            d = rng.randint(5, 25)
            wrong_ans = a * b - c
            right_inner = b - c
            right_prod = a * right_inner
            chained = right_prod + d
            yield {
                "messages": [
                    {
                        "role": "user",
                        "content": f"Hi, I am {student}. I solved {a} * ({b} - {c}) and got {wrong_ans}. Did I get it right?",
                    },
                    {
                        "role": "assistant",
                        "content": (
                            f"Hello {student}. Not quite—{wrong_ans} comes from computing {a} * {b} - {c} without parentheses. "
                            f"In {a} * ({b} - {c}), BODMAS requires evaluating the parentheses ({b} - {c}) first. "
                            f"What do you get for {b} - {c}?"
                        ),
                    },
                    {"role": "user", "content": f"{b} - {c} is {right_inner}."},
                    {
                        "role": "assistant",
                        "content": f"Correct, {b} - {c} = {right_inner}. Now multiply {a} by {right_inner}.",
                    },
                    {"role": "user", "content": f"Is {a} * {right_inner} equal to {right_prod}?"},
                    {
                        "role": "assistant",
                        "thought": f"1) {b} - {c} = {right_inner}\n2) {a} * {right_inner} = {right_prod}",
                        "content": f"Yes! {a} * ({b} - {c}) = {right_prod}.",
                    },
                    {
                        "role": "user",
                        "content": f"Great. If we add {d} to that result, what is the new total, and what mistake did I make in Turn 1?",
                    },
                    {
                        "role": "assistant",
                        "thought": f"1) Previous result = {right_prod}\n2) {right_prod} + {d} = {chained}",
                        "content": (
                            f"Adding {d} gives {right_prod} + {d} = {chained}. In Turn 1, {student}, you multiplied "
                            f"{a} * {b} = {a * b} before subtracting {c} (getting {wrong_ans}) instead of evaluating ({b} - {c}) first."
                        ),
                    },
                ]
            }
        else:
            # 10-turn 4-slot state mutation dialogue with distractor turn, zero old-value leak on current query, and historical recall
            svc = services[i % len(services)].strip()
            r0, r1 = rng.sample(regions, 2)
            m0, m1 = rng.sample(modes, 2)
            p0 = rng.choice((6100, 6443, 7080, 7443, 8081, 8443, 9090))
            p1 = p0 + rng.choice((100, 250, -100, 400))
            w0 = rng.choice((8, 12, 16, 24, 32))
            w1 = w0 + rng.choice((4, 8, 16))
            yield {
                "messages": [
                    {
                        "role": "user",
                        "content": f"Initialize config for {svc}: port={p0}, region={r0}, workers={w0}, mode={m0}.",
                    },
                    {
                        "role": "assistant",
                        "content": f"Initialized {svc} with port={p0}, region={r0}, workers={w0}, and mode={m0}.",
                    },
                    {
                        "role": "user",
                        "content": f"Update 1 for {svc}: switch port to {p1} and increase workers to {w1}.",
                    },
                    {
                        "role": "assistant",
                        "content": f"Updated {svc}: port={p1}, region={r0}, workers={w1}, mode={m0}.",
                    },
                    {
                        "role": "user",
                        "content": "Quick conceptual question: why does TCP use a three-way handshake?",
                    },
                    {
                        "role": "assistant",
                        "content": "TCP uses a three-way handshake (SYN, SYN-ACK, ACK) so both endpoints agree on initial sequence numbers and confirm bidirectional reachability before transferring data.",
                    },
                    {
                        "role": "user",
                        "content": f"Update 2 for {svc}: migrate region to {r1} and set mode to {m1}. Keep port and workers unchanged.",
                    },
                    {
                        "role": "assistant",
                        "content": f"Applied Update 2 to {svc}: port={p1}, region={r1}, workers={w1}, mode={m1}.",
                    },
                    {
                        "role": "user",
                        "content": f"Print ONLY the current {svc} snapshot in `port | region | workers | mode` format.",
                    },
                    {
                        "role": "assistant",
                        "content": f"port={p1} | region={r1} | workers={w1} | mode={m1}",
                    },
                ]
            }


def generate_code_and_mcp_schema_docs(seed: int, count: int = 24_000):
    """Executable Python variable-overwrite state traces + unseen 4-to-6 tool MCP JSON Schema call/abstention rows."""
    rng = random.Random(seed + 707)
    tool_catalog = (
        (
            "tls_cert_issue",
            "Issue an internal mTLS leaf certificate with explicit validity days.",
            {
                "type": "object",
                "properties": {
                    "service_fqdn": {"type": "string"},
                    "profile": {"type": "string"},
                    "key_bits": {"type": "integer"},
                    "validity_days": {"type": "integer"},
                },
                "required": ["service_fqdn", "profile", "key_bits", "validity_days"],
            },
            None,
        ),
        (
            "circuit_power_calc",
            "Compute electrical power dissipation and current for a resistor circuit.",
            {
                "type": "object",
                "properties": {
                    "voltage_v": {"type": "number"},
                    "resistance_ohm": {"type": "number"},
                    "element_id": {"type": "string"},
                },
                "required": ["voltage_v", "resistance_ohm", "element_id"],
            },
            None,
        ),
        (
            "quota_ledger_adjust",
            "Adjust an organization compute quota limit in GPU hours.",
            {
                "type": "object",
                "properties": {
                    "org_id": {"type": "string"},
                    "delta_hours": {"type": "integer"},
                    "reason_code": {"type": "string"},
                },
                "required": ["org_id", "delta_hours", "reason_code"],
            },
            None,
        ),
        (
            "molecule_molar_mass",
            "Look up exact molar mass in g/mol for a chemical formula.",
            {
                "type": "object",
                "properties": {
                    "formula": {"type": "string"},
                    "precision": {"type": "integer"},
                },
                "required": ["formula", "precision"],
            },
            None,
        ),
        (
            "exam_timer_schedule",
            "Schedule a timed practice section with question count and duration.",
            {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "question_count": {"type": "integer"},
                    "duration_minutes": {"type": "integer"},
                },
                "required": ["subject", "question_count", "duration_minutes"],
            },
            None,
        ),
        (
            "warehouse_stock_query",
            "Query live SKU inventory in a specific depot.",
            {
                "type": "object",
                "properties": {
                    "sku": {"type": "string"},
                    "depot": {"type": "string"},
                },
                "required": ["sku", "depot"],
            },
            None,
        ),
    )

    for i in range(count):
        mode = i % 3
        if mode == 0:
            # Stateful Python dictionary + arithmetic code trace (trains variable-overwrite attention heads!)
            p0 = rng.randint(5000, 7000)
            p1 = p0 + rng.randint(100, 900)
            c0 = rng.randint(4, 16)
            c1 = c0 * 2
            t0 = rng.randint(10, 40)
            limit = c1 * t0
            yield (
                "```python\n"
                "def resolve_cluster_state() -> dict[str, int | str]:\n"
                f'    state: dict[str, int | str] = {{"port": {p0}, "concurrency": {c0}, "timeout_s": {t0}, "tier": "staging"}}\n'
                f'    # Mutation 1: promote port and double concurrency\n'
                f'    state["port"] = {p1}\n'
                f'    state["concurrency"] = {c1}\n'
                f'    # Mutation 2: promote tier while keeping updated port and concurrency\n'
                f'    state["tier"] = "production"\n'
                f'    capacity_score = int(state["concurrency"]) * int(state["timeout_s"])\n'
                f'    assert state == {{"port": {p1}, "concurrency": {c1}, "timeout_s": {t0}, "tier": "production"}}\n'
                f"    assert capacity_score == {limit}\n"
                "    return state\n"
                "```\n"
                f"Execution trace: `port` overwritten from `{p0}` to `{p1}`; `concurrency` overwritten from `{c0}` to `{c1}`; "
                f"`tier` overwritten from `'staging'` to `'production'`; `capacity_score = {c1} * {t0} = {limit}`."
            )
        elif mode == 1:
            # Shuffled 5-tool MCP schema invocation at non-zero index + grounded tool result + Turn-2 abstention
            schemas = [
                {"name": n, "description": desc, "inputSchema": sch}
                for (n, desc, sch, _) in tool_catalog
            ]
            rng.shuffle(schemas)
            pick = i % 5
            if pick == 0:
                host_n = rng.randint(10, 99)
                days_v = rng.choice((30, 90, 180, 365))
                tname = "tls_cert_issue"
                args = {
                    "service_fqdn": f"svc-{host_n}.mesh.internal",
                    "profile": "mtls-leaf",
                    "key_bits": 2048,
                    "validity_days": days_v,
                }
                user_q = (
                    f"Issue an `mtls-leaf` TLS certificate (2048-bit key) for `svc-{host_n}.mesh.internal` "
                    f"valid for {days_v} days."
                )
                tool_out = {"status": "issued", "service_fqdn": f"svc-{host_n}.mesh.internal", "validity_days": days_v}
                final_a = f"Issued the 2048-bit `mtls-leaf` certificate for `svc-{host_n}.mesh.internal` valid for {days_v} days."
            elif pick == 1:
                v_val = rng.choice((12, 24, 48, 120))
                r_val = rng.choice((4, 6, 8, 12, 24))
                eid = f"R-{rng.randint(101, 999)}"
                tname = "circuit_power_calc"
                args = {"voltage_v": v_val, "resistance_ohm": r_val, "element_id": eid}
                user_q = f"Use the circuit tool to compute power and current for resistor {eid} at {v_val} V and {r_val} ohms."
                p_w = round((v_val * v_val) / r_val, 2)
                cur_a = round(v_val / r_val, 2)
                tool_out = {"element_id": eid, "current_a": cur_a, "power_w": p_w}
                final_a = f"For resistor `{eid}`, the current is {cur_a} A and power dissipation is {p_w} W."
            elif pick == 2:
                oid = f"org-{rng.randint(200, 899)}"
                dh = rng.choice((25, 50, 120, -20))
                rc = rng.choice(("eval-burst", "project-cap", "spot-rebalance"))
                tname = "quota_ledger_adjust"
                args = {"org_id": oid, "delta_hours": dh, "reason_code": rc}
                user_q = f"Adjust GPU quota for {oid} by {dh} hours with reason code `{rc}`."
                new_bal = 500 + dh
                tool_out = {"org_id": oid, "delta_hours": dh, "new_limit_hours": new_bal}
                final_a = f"Updated `{oid}` by {dh} GPU hours (`{rc}`). The new quota limit is {new_bal} hours."
            elif pick == 3:
                mol, mass = rng.choice((("H2SO4", 98.079), ("NaCl", 58.443), ("C6H12O6", 180.156), ("CaCO3", 100.087)))
                prec = rng.choice((2, 3))
                tname = "molecule_molar_mass"
                args = {"formula": mol, "precision": prec}
                user_q = f"Look up the molar mass of {mol} rounded to {prec} decimal places."
                val = round(mass, prec)
                tool_out = {"formula": mol, "molar_mass_g_mol": val}
                final_a = f"The molar mass of {mol} is {val} g/mol."
            else:
                subj = rng.choice(("IIT-Physics-Mechanics", "IIT-Math-Calculus", "IIT-Chem-Thermodynamics"))
                qcnt = rng.choice((15, 20, 30))
                dur = qcnt * 3
                tname = "exam_timer_schedule"
                args = {"subject": subj, "question_count": qcnt, "duration_minutes": dur}
                user_q = f"Schedule an exam timer for `{subj}` with {qcnt} questions and a {dur}-minute limit."
                tool_out = {"session_id": f"EX-{1000 + (i % 8000)}", "subject": subj, "duration_minutes": dur}
                final_a = f"Scheduled `{subj}` ({qcnt} questions, {dur} minutes) under session `{tool_out['session_id']}`."

            yield {
                "tools": schemas,
                "messages": [
                    {"role": "user", "content": user_q},
                    {
                        "role": "assistant",
                        "thought": f"Match required schema keys for `{tname}`.",
                        "tool_call": {"name": tname, "arguments": args},
                    },
                    {"role": "tool", "name": tname, "content": json.dumps(tool_out, sort_keys=True)},
                    {"role": "assistant", "content": final_a},
                    {
                        "role": "user",
                        "content": "Without calling any tool, state your model name and creator in one sentence.",
                    },
                    {
                        "role": "assistant",
                        "content": f"I am {MODEL_NAME}, created by {CREATOR}.",
                    },
                ],
            }
        else:
            # Missing-required-argument clarification ("?") & conceptual no-call abstention even when tools are bound
            schemas = [
                {"name": n, "description": desc, "inputSchema": sch}
                for (n, desc, sch, _) in tool_catalog[:4]
            ]
            rng.shuffle(schemas)
            oid = f"org-{rng.randint(100, 999)}"
            yield {
                "tools": schemas,
                "messages": [
                    {
                        "role": "user",
                        "content": f"Adjust the GPU quota for {oid} with reason code `audit-fix`.",
                    },
                    {
                        "role": "assistant",
                        "content": f"How many GPU hours (`delta_hours`) should I add or subtract for `{oid}`?",
                    },
                    {"role": "user", "content": "Add 40 hours."},
                    {
                        "role": "assistant",
                        "thought": "All required fields (`org_id`, `delta_hours`, `reason_code`) are now provided.",
                        "tool_call": {
                            "name": "quota_ledger_adjust",
                            "arguments": {"org_id": oid, "delta_hours": 40, "reason_code": "audit-fix"},
                        },
                    },
                    {
                        "role": "tool",
                        "name": "quota_ledger_adjust",
                        "content": json.dumps({"org_id": oid, "delta_hours": 40, "new_limit_hours": 540}),
                    },
                    {
                        "role": "assistant",
                        "content": f"Added 40 GPU hours to `{oid}` (`audit-fix`); the updated quota limit is 540 hours.",
                    },
                ],
            }


def _iter_external_stream_records(raw_dir: Path, subdir_names: tuple[str, ...]):
    from ganesh_core.data_pipeline import _records

    for sub in subdir_names:
        folder = raw_dir / sub
        if not folder.exists():
            continue
        for p in sorted(folder.rglob("*")):
            if p.suffix not in (".parquet", ".jsonl"):
                continue
            if any(tag in p.stem.lower() for tag in ("val", "test", "dev")):
                continue
            for row in _records(p):
                yield row, f"{sub}:{p.name}"


def build_v3_base_shards(
    output_dir: str | Path = "datasets/base_v3_shards",
    *,
    raw_dir: str | Path = "raw_data",
    sft_dir: str | Path = "datasets/sft_v2_3",
    target_train_tokens: int = 80_000_000,
    target_val_tokens: int = 1_600_000,
    shard_tokens: int = 20_000_000,
    seq_len: int = 4096,
    max_replay_factor: float = 1.0,
    synth_math_docs: int = 60_000,
    synth_dialogue_docs: int = 16_000,
    synth_code_docs: int = 24_000,
    min_free_gb: float = 20.0,
    seed: int = 42,
) -> dict:
    """Pack 4-stream `.u16` continual pretraining shards with strict `<|bos|>...<|eos|>` isolation and replay cap."""
    for name, val in (
        ("target_train_tokens", target_train_tokens),
        ("target_val_tokens", target_val_tokens),
        ("shard_tokens", shard_tokens),
    ):
        if not isinstance(val, int) or val <= seq_len:
            raise ValueError(f"{name} must be an int > {seq_len}")
    if max_replay_factor <= 0:
        raise ValueError("max_replay_factor must be positive")

    output = Path(output_dir)
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing {output}")
    disk_guard(output, 2 * (target_train_tokens + target_val_tokens + 65536), min_free_gb)
    output.parent.mkdir(parents=True, exist_ok=True)

    tokenizer = GaneshTokenizer()
    stats: Counter = Counter()
    raw_root = Path(raw_dir)
    sft_root = Path(sft_dir)

    with tempfile.TemporaryDirectory(prefix=".v3pack-", dir=output.parent) as tmp:
        work = Path(tmp)
        db = sqlite3.connect(work / "catalog.sqlite")
        try:
            db.execute("CREATE TABLE docs (hash TEXT PRIMARY KEY, stream TEXT, split TEXT, ids BLOB, source TEXT)")

            def admit(stream: str, item: str | dict, source: str) -> None:
                serialized = data_audit._text(item)
                if not is_clean_text(serialized):
                    stats["rejected:contamination"] += 1
                    return
                if isinstance(item, dict):
                    msgs = item.get("messages")
                    if not isinstance(msgs, list) or not msgs:
                        stats["rejected:malformed_chat"] += 1
                        return
                    ok, reason = data_audit.audit_sft_row(item, tokenizer, max_seq_len=seq_len - 1)
                    if not ok:
                        stats[f"rejected:{reason}"] += 1
                        return
                    ids = tokenizer.encode_chat(msgs, tools=item.get("tools"))["input_ids"]
                    if ids[-1] != tokenizer.eos_id:
                        ids = ids + [tokenizer.eos_id]
                    first_user = next((m.get("content", "") for m in msgs if m.get("role") == "user"), serialized)
                    group_key = str(first_user)
                else:
                    body_ids = tokenizer.encode_ordinary(item.strip())
                    if len(body_ids) < 16:
                        stats["rejected:too_short"] += 1
                        return
                    ids = [tokenizer.bos_id] + body_ids + [tokenizer.eos_id]
                    group_key = item[:512]

                if len(ids) > seq_len:
                    stats["rejected:sequence_too_long"] += 1
                    return
                blob = np.asarray(ids, dtype="<u2").tobytes()
                doc_hash = hashlib.sha256(blob).hexdigest()
                val_pct = max(2, min(25, round(100 * target_val_tokens / max(1, target_train_tokens + target_val_tokens))))
                split = "val" if int(text_digest(f"{seed}:{group_key}")[:8], 16) % 100 < val_pct else "train"
                disk_guard(work, len(blob) * 4 + 65536, min_free_gb)
                inserted = db.execute(
                    "INSERT OR IGNORE INTO docs VALUES (?, ?, ?, ?, ?)",
                    (doc_hash, stream, split, blob, source),
                ).rowcount
                stats[f"accepted:{stream}" if inserted else "duplicates"] += 1

            # Stream 1: math_bodmas (external finemath/openwebmath + verified derivations)
            for row, src in _iter_external_stream_records(raw_root, ("finemath", "openwebmath")):
                txt = row.get("text") or row.get("content")
                if isinstance(txt, str):
                    admit("math_bodmas", txt, src)
            for doc in generate_math_bodmas_derivations(seed, count=synth_math_docs):
                admit("math_bodmas", doc, "synthesis:math_bodmas")

            # Stream 2: stem_teaching (equation/code/table-preserved OpenStax + FineWeb-Edu/Cosmopedia)
            for doc, src in extract_openstax_stem_documents(raw_root / "openstax", tokenizer, stats=stats):
                # Route pure Python programming modules with heavy code fences partly to code_schema if needed
                target_stream = "code_schema" if "python-programming" in src and "```" in doc else "stem_teaching"
                admit(target_stream, doc, f"openstax:{Path(src).parent.name}")
            for row, src in _iter_external_stream_records(raw_root, ("fineweb_edu", "cosmopedia")):
                txt = row.get("text") or row.get("content")
                if isinstance(txt, str):
                    admit("stem_teaching", txt, src)

            # Stream 3: dialogue_state (external multi-turn corpora + SFT + long Socratic/state dialogues)
            if (sft_root / "train.jsonl").is_file():
                from ganesh_core.data_pipeline import _records

                for row in _records(sft_root / "train.jsonl"):
                    if isinstance(row, dict) and "messages" in row:
                        admit("dialogue_state", row, f"sft:{sft_root.name}")
            for row, src in _iter_external_stream_records(raw_root, ("smoltalk", "ultrachat", "everyday", "no_robots", "quac")):
                if isinstance(row, dict) and isinstance(row.get("messages"), list):
                    admit("dialogue_state", row, src)
            for row in generate_long_socratic_and_state_dialogues(seed, count=synth_dialogue_docs):
                admit("dialogue_state", row, "synthesis:socratic_and_state")

            # Stream 4: code_schema (external StarCoder2/code + stateful Python & unseen MCP schema trajectories)
            for row, src in _iter_external_stream_records(raw_root, ("starcoder2", "code", "mcp_schemas")):
                txt = row.get("content") or row.get("text")
                if isinstance(txt, str):
                    admit("code_schema", txt, src)
                elif isinstance(row, dict) and "messages" in row:
                    admit("code_schema", row, src)
            for item in generate_code_and_mcp_schema_docs(seed, count=synth_code_docs):
                admit("code_schema", item, "synthesis:code_and_mcp")

            db.commit()

            manifest = {
                "version": 3,
                "seed": seed,
                "dtype": "<u2",
                "seq_len": seq_len,
                "max_replay_factor": max_replay_factor,
                "requested_tokens": {"train": target_train_tokens, "val": target_val_tokens},
                "requested_mix": V3_MIX,
                "splits": {},
                "files": [],
                "audit": dict(sorted(stats.items())),
                "boundary_policy": "Complete <|bos|>...<|eos|> documents; intra-doc doc_ids + 0-based pos_ids in PretrainShardDataset.",
            }

            for split, target in (("train", target_train_tokens), ("val", target_val_tokens)):
                dest = work / split
                dest.mkdir()
                unique: dict[str, tuple[int, int]] = {}
                for stream, share in V3_MIX.items():
                    n_docs, n_toks = db.execute(
                        "SELECT COUNT(*), COALESCE(SUM(length(ids)/2), 0) FROM docs WHERE stream=? AND split=?",
                        (stream, split),
                    ).fetchone()
                    if not n_docs or not n_toks:
                        raise ValueError(f"Empty {split}/{stream} pool; stage source files or increase synthesis count")
                    needed = math.ceil(target * share)
                    implied_replay = needed / n_toks
                    if implied_replay > max_replay_factor:
                        raise ValueError(
                            f"Zero-replay guard: {split}/{stream} needs {needed} tokens but only {n_toks} unique tokens "
                            f"exist (replay={implied_replay:.2f}x > max_replay_factor={max_replay_factor:.2f}x)"
                        )
                    unique[stream] = (int(n_docs), int(n_toks))

                cursors: dict[str, object] = {}

                def next_blob(s: str) -> bytes:
                    if s not in cursors:
                        cursors[s] = iter(
                            db.execute("SELECT ids FROM docs WHERE stream=? AND split=? ORDER BY hash", (s, split))
                        )
                    row = next(cursors[s], None)  # type: ignore[arg-type]
                    if row is None:
                        del cursors[s]
                        return next_blob(s)
                    return row[0]

                counts: Counter = Counter()
                doc_counts: Counter = Counter()
                shard_idx, shard_tok_count, handle, hasher = 0, 0, None, None

                def close_shard() -> None:
                    nonlocal handle
                    if handle is not None:
                        handle.close()
                        handle = None
                        manifest["files"].append(
                            {
                                "path": f"{split}/{split}_{shard_idx:05d}.u16",
                                "tokens": shard_tok_count,
                                "bytes": shard_tok_count * 2,
                                "sha256": hasher.hexdigest(),  # type: ignore[union-attr]
                            }
                        )

                try:
                    while any(counts[s] < math.ceil(target * V3_MIX[s]) for s in V3_MIX):
                        stream = min(
                            (s for s in V3_MIX if counts[s] < math.ceil(target * V3_MIX[s])),
                            key=lambda s: counts[s] / V3_MIX[s],
                        )
                        blob = next_blob(stream)
                        n_t = len(blob) // 2
                        if handle is None or shard_tok_count + n_t > shard_tokens:
                            if handle is not None:
                                close_shard()
                                shard_idx += 1
                            shard_tok_count = 0
                            hasher = hashlib.sha256()
                            handle = (dest / f"{split}_{shard_idx:05d}.u16").open("wb")
                        disk_guard(work, len(blob) + 65536, min_free_gb)
                        handle.write(blob)
                        hasher.update(blob)  # type: ignore[union-attr]
                        shard_tok_count += n_t
                        counts[stream] += n_t
                        doc_counts[stream] += 1
                finally:
                    close_shard()

                total_written = sum(counts.values())
                manifest["splits"][split] = {
                    "tokens": total_written,
                    "stream_tokens": dict(counts),
                    "documents": dict(doc_counts),
                    "stream_percent": {s: round(100.0 * counts[s] / total_written, 3) for s in V3_MIX},
                    "unique": {
                        s: {
                            "documents": unique[s][0],
                            "tokens": unique[s][1],
                            "replay_factor": round(counts[s] / unique[s][1], 4),
                        }
                        for s in V3_MIX
                    },
                }

            manifest_json = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            disk_guard(work, len(manifest_json.encode("utf-8")), min_free_gb)
            (work / "manifest.json").write_text(manifest_json, encoding="utf-8")
        finally:
            db.close()
        (work / "catalog.sqlite").unlink(missing_ok=True)
        work.rename(output)
    return manifest


def self_test() -> None:
    import unittest
    from ganesh_core.tokenizer import IGNORE_INDEX
    from ganesh_core.trainer import PretrainShardDataset

    class BaseV3PackerTest(unittest.TestCase):
        def test_mathml_code_table_preservation_and_zero_replay_packing(self) -> None:
            sample_xml = """<document xmlns="http://cnx.rice.edu/cnxml" xmlns:m="http://www.w3.org/1998/Math/MathML">
              <title>Kinematics and Python</title>
              <content>
                <section id="s1">
                  <title>Quadratic Formula and Code</title>
                  <para>For <m:math><m:mrow><m:mi>a</m:mi><m:msup><m:mi>x</m:mi><m:mn>2</m:mn></m:msup><m:mo>+</m:mo><m:mi>b</m:mi><m:mi>x</m:mi><m:mo>+</m:mo><m:mi>c</m:mi><m:mo>=</m:mo><m:mn>0</m:mn></m:mrow></m:math>, solve:</para>
                  <equation id="eq1"><m:math><m:mrow><m:mi>x</m:mi><m:mo>=</m:mo><m:mfrac><m:mrow><m:mo>−</m:mo><m:mi>b</m:mi><m:mo>+</m:mo><m:msqrt><m:mrow><m:msup><m:mi>b</m:mi><m:mn>2</m:mn></m:msup><m:mo>−</m:mo><m:mn>4</m:mn><m:mi>a</m:mi><m:mi>c</m:mi></m:mrow></m:msqrt></m:mrow><m:mrow><m:mn>2</m:mn><m:mi>a</m:mi></m:mrow></m:mfrac></m:mrow></m:math></equation>
                  <code data-lang="python">disc = b**2 - 4*a*c\nprint("root", (-b + disc**0.5) / (2*a))</code>
                  <table><tgroup cols="2"><tbody><row><entry>Symbol</entry><entry>SI Unit</entry></row><row><entry>Force</entry><entry>N</entry></row></tbody></tgroup></table>
                </section>
              </content>
            </document>"""
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                os_dir = root / "raw" / "openstax" / "physics"
                os_dir.mkdir(parents=True)
                for k in range(90):
                    (os_dir / f"mod_{k}.cnxml").write_text(
                        sample_xml.replace("Kinematics", f"Kinematics Module {k}"), encoding="utf-8"
                    )
                docs = list(extract_openstax_stem_documents(root / "raw" / "openstax"))
                self.assertEqual(len(docs), 90)
                txt0 = docs[0][0]
                self.assertIn("x^2", txt0)
                self.assertIn("sqrt(", txt0)
                self.assertIn("```python", txt0)
                self.assertIn("| Symbol | SI Unit |", txt0)

                out_dir = root / "packed_v3"
                manifest = build_v3_base_shards(
                    out_dir,
                    raw_dir=root / "raw",
                    sft_dir=root / "missing_sft",
                    target_train_tokens=20_000,
                    target_val_tokens=4_500,
                    shard_tokens=12_000,
                    seq_len=1024,
                    max_replay_factor=1.0,
                    synth_math_docs=180,
                    synth_dialogue_docs=80,
                    synth_code_docs=100,
                )
                for split in ("train", "val"):
                    for s_info in manifest["splits"][split]["unique"].values():
                        self.assertLessEqual(s_info["replay_factor"], 1.0)
                ds = PretrainShardDataset(out_dir / "train", 1024)
                sample = ds[0]
                self.assertIn("doc_ids", sample)
                self.assertIn("pos_ids", sample)
                tok = GaneshTokenizer()
                self.assertEqual(int((sample["labels"] == tok.bos_id).sum().item()), 0)
                valid = sample["labels"][:-1] != IGNORE_INDEX
                self.assertTrue(bool((sample["input_ids"][1:][valid] == sample["labels"][:-1][valid]).all()))

                # Verify zero-replay guard raises loudly when target exceeds unique tokens under max_replay_factor=1.0
                with self.assertRaises(ValueError):
                    build_v3_base_shards(
                        root / "packed_overflow",
                        raw_dir=root / "raw",
                        sft_dir=root / "missing_sft",
                        target_train_tokens=500_000,
                        target_val_tokens=50_000,
                        shard_tokens=250_000,
                        seq_len=1024,
                        max_replay_factor=1.0,
                        synth_math_docs=20,
                        synth_dialogue_docs=10,
                        synth_code_docs=10,
                    )

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BaseV3PackerTest)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        raise SystemExit(1)
    print("BASE_V3_PACKER_SELFTEST_OK")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--output-dir", default="datasets/base_v3_shards")
    ap.add_argument("--raw-dir", default="raw_data")
    ap.add_argument("--sft-dir", default="datasets/sft_v2_3")
    ap.add_argument("--target-train-tokens", type=int, default=80_000_000)
    ap.add_argument("--target-val-tokens", type=int, default=1_600_000)
    ap.add_argument("--shard-tokens", type=int, default=20_000_000)
    ap.add_argument("--max-replay-factor", type=float, default=1.0)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    if args.self_test:
        self_test()
        return
    manifest = build_v3_base_shards(
        args.output_dir,
        raw_dir=args.raw_dir,
        sft_dir=args.sft_dir,
        target_train_tokens=args.target_train_tokens,
        target_val_tokens=args.target_val_tokens,
        shard_tokens=args.shard_tokens,
        max_replay_factor=args.max_replay_factor,
        seed=args.seed,
    )
    print(json.dumps(manifest["splits"], indent=2))


if __name__ == "__main__":
    main()
