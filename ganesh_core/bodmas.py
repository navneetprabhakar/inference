"""Exact, bounded arithmetic and reproducible BODMAS teaching data."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from fractions import Fraction
import random
import re

CALCULATE_SCHEMA = {
    'name': 'calculate', 'description': 'Evaluate an arithmetic expression exactly.',
    'parameters': {'type': 'object', 'properties': {'expression': {'type': 'string'}},
                   'required': ['expression'], 'additionalProperties': False},
}


def _terminating(x: Fraction) -> bool:
    d = x.denominator
    for p in (2, 5):
        while d % p == 0:
            d //= p
    return d == 1


def _format(x: Fraction) -> str:
    if not _terminating(x):
        return f'{x.numerator}/{x.denominator}'
    n, d = abs(x.numerator), x.denominator
    whole, rem = divmod(n, d)
    digits = ''
    while rem:
        digit, rem = divmod(rem * 10, d)
        digits += str(digit)
    return ('-' if x < 0 else '') + str(whole) + ('.' + digits if digits else '')


@dataclass
class _Node:
    op: str
    children: list['_Node']
    value: Fraction | None = None

    def render(self) -> str:
        if self.value is not None:
            s = _format(self.value)
            return f'({s})' if self.value < 0 or '/' in s else s
        if self.op == '()':
            return '(' + self.children[0].render() + ')'
        if self.op in ('u+', 'u-'):
            return self.op[1] + self.children[0].render()
        return f'{self.children[0].render()} {"^" if self.op == "**" else self.op} {self.children[1].render()}'


def _parse(expr: str) -> _Node:
    if not isinstance(expr, str) or not expr.strip() or len(expr) > 2048:
        raise ValueError('Expected a nonempty arithmetic expression of at most 2048 characters')
    expr = expr.strip()
    try:
        tree = ast.parse(expr, mode='eval')
    except (SyntaxError, RecursionError) as exc:
        raise ValueError('Invalid arithmetic syntax') from exc
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant,
               ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.UAdd, ast.USub)
    nodes = list(ast.walk(tree))
    if len(nodes) > 256 or any(not isinstance(n, allowed) for n in nodes):
        raise ValueError('Only bounded numeric arithmetic is supported')
    tokens = re.findall(r'\*\*|(?:\d+(?:\.\d*)?|\.\d+)|[()+*/-]|\S', expr)
    pos = 0

    def atom():
        nonlocal pos
        t = tokens[pos]; pos += 1
        if t == '(':
            n = expression()
            if pos >= len(tokens) or tokens[pos] != ')':
                raise ValueError('Unbalanced brackets')
            pos += 1
            return _Node('()', [n])
        if not re.fullmatch(r'(?:\d+(?:\.\d*)?|\.\d+)', t) or len(t) > 100:
            raise ValueError('Only decimal numeric literals are supported')
        return _Node('', [], Fraction(t))

    def power():
        nonlocal pos
        n = atom()
        if pos < len(tokens) and tokens[pos] == '**':
            pos += 1
            n = _Node('**', [n, unary()])
        return n

    def unary():
        nonlocal pos
        if pos < len(tokens) and tokens[pos] in ('+', '-'):
            op = tokens[pos]; pos += 1
            return _Node('u' + op, [unary()])
        return power()

    def product():
        nonlocal pos
        n = unary()
        while pos < len(tokens) and tokens[pos] in ('*', '/'):
            op = tokens[pos]; pos += 1
            n = _Node(op, [n, unary()])
        return n

    def expression():
        nonlocal pos
        n = product()
        while pos < len(tokens) and tokens[pos] in ('+', '-'):
            op = tokens[pos]; pos += 1
            n = _Node(op, [n, product()])
        return n

    root = expression()
    if pos != len(tokens):
        raise ValueError('Unsupported syntax')
    return root


def solve_bodmas_steps(expr: str) -> dict:
    """Reduce bracket interiors, powers, products, then sums using exact fractions.

    Multiplication/division and addition/subtraction share precedence and reduce
    left to right. Powers follow Python's right-associative ** convention.
    Unsafe syntax, zero division and unbounded powers raise ValueError.
    """
    root = _parse(expr)
    steps = []
    needs_tool = False

    def inspect(n):
        nonlocal needs_tool
        if n.value is not None and abs(n.value) >= 1000:
            needs_tool = True
        for c in n.children:
            inspect(c)
    inspect(root)
    while root.value is None:
        candidates = []

        def visit(n, depth=0, parent=None):
            if n.value is not None:
                return
            for c in n.children:
                visit(c, depth + (n.op == '()'), n)
            if all(c.value is not None for c in n.children):
                priority = {'()': 4, '**': 3, 'u+': 2, 'u-': 2, '*': 1, '/': 1, '+': 0, '-': 0}[n.op]
                candidates.append((depth, priority, n, parent))
        visit(root)
        _, _, n, parent = max(candidates, key=lambda c: c[:2])
        bracket = parent is not None and parent.op == '()'
        before = parent.render() if bracket else n.render()
        a = n.children[0].value
        b = n.children[1].value if len(n.children) == 2 else None
        if abs(a) >= 1000 or (b is not None and abs(b) >= 1000):
            needs_tool = True
        if n.op == '**':
            if b.denominator != 1 or abs(b) > 12:
                raise ValueError('Exponent must be an integer between -12 and 12')
            if a == 0 and b < 0:
                raise ValueError('Division by zero')
            value = a ** int(b)
            needs_tool |= abs(value) > 10000
        elif n.op == '/':
            if b == 0:
                raise ValueError('Division by zero')
            value = a / b
            needs_tool |= not _terminating(value)
        elif n.op == '*': value = a * b
        elif n.op == '+': value = a + b
        elif n.op == '-': value = a - b
        elif n.op == 'u-': value = -a
        else: value = a
        if max(value.numerator.bit_length(), value.denominator.bit_length()) > 4096:
            raise ValueError('Arithmetic exceeds exact evaluation limit')
        label = {'()': 'Brackets', '**': 'Orders', '*': 'Multiplication', '/': 'Division',
                 '+': 'Addition', '-': 'Subtraction', 'u-': 'Negation', 'u+': 'Sign'}[n.op]
        n.value = value
        if bracket:
            parent.value = value
            label = 'Brackets'
        steps.append(f'{len(steps)+1}) {label}: {before} = {_format(value)} -> {root.render()}')
    return {'steps': steps, 'answer': _format(root.value), 'needs_tool': bool(needs_tool)}


def _problem(rng: random.Random, tool: bool, index: int) -> tuple[str, str]:
    a, b, c = (rng.randint(2, 18) for _ in range(3))
    if tool:
        expressions = [f'{rng.randint(1000, 99999)} * {b} + {c}',
                       f'({a} * {b} + 1) / 7 + 1 / 3', f'{rng.randint(22, 40)} ** 3 - {c}']
        expr = expressions[index % 3]
    else:
        expressions = [f'({a} + {b}) * 3 ** 2 / 2 - {c}', f'{a} - {b} - {c} * 2',
                       f'{a * 4} / 2 * 3 + {b}', f'{a}.5 + {b} * 0.25 - {c}',
                       f'({a} - {b}) * ({c} + 2)', f'{a} + {b % 5 + 2} ** 3 - {c}',
                       f'{a} * 2 - ({b} + {c}) / 4']
        expr = expressions[index % len(expressions)]
    prompts = [f'What is {expr}? Please show the steps.',
               f'Evaluate {expr} using the order of operations.',
               f'A puzzle awards a score given by {expr}. What score does the player earn?',
               f'In a classroom experiment, the final reading is calculated as {expr}. Find the reading.']
    if index % 5 == 4 and not tool:
        expr = f'({a} + {b}) * 3 - {c}'
        return expr, f'A club buys {a} red packs and {b} blue packs, each containing 3 pencils. It gives away {c} pencils. How many remain?'
    return expr, rng.choice(prompts)


def generate_bodmas_sft_examples(n_mental: int, n_tool: int, seed: int = 42) -> list[dict]:
    if n_mental < 0 or n_tool < 0:
        raise ValueError('Counts must be nonnegative')
    rng = random.Random(seed)
    rows = []
    for tool, count in ((False, n_mental), (True, n_tool)):
        for i in range(count):
            expr, prompt = _problem(rng, tool, i)
            result = solve_bodmas_steps(expr)
            assert result['needs_tool'] == tool
            messages = [{'role': 'user', 'content': prompt}]
            if tool:
                messages += [
                    {'role': 'assistant', 'thought': 'Delegate this large or non-terminating calculation for an exact result.',
                     'tool_call': {'name': 'calculate', 'arguments': {'expression': expr}}},
                    {'role': 'tool', 'name': 'calculate', 'content': {'answer': result['answer']}},
                    {'role': 'assistant', 'content': result['answer']},
                ]
            else:
                messages.append({'role': 'assistant', 'thought': '\n'.join(result['steps']),
                                 'content': result['answer']})
            rows.append({'source': 'bodmas_tool' if tool else 'bodmas_mental',
                         'tools': [CALCULATE_SCHEMA] if tool or i % 2 else None, 'messages': messages})
    return rows


def generate_bodmas_textbook_docs(n_docs: int, seed: int = 42) -> list[str]:
    if n_docs < 0:
        raise ValueError('Count must be nonnegative')
    rng = random.Random(seed)
    docs = []
    for i in range(n_docs):
        expr, prompt = _problem(rng, False, i)
        result = solve_bodmas_steps(expr)
        docs.append('BODMAS worked lesson\nBrackets first, then orders (powers), then division and '
                    'multiplication from left to right, then addition and subtraction from left to right. '
                    'Division does not take priority over multiplication. Subtraction can produce negative results. '
                    'The symbol ^ below denotes exponentiation.\n' + prompt + '\nExpression: ' + expr + '\n' +
                    '\n'.join(result['steps']) + '\nAnswer: ' + result['answer'])
    return docs
