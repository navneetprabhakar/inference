"""Dependency-free MCP server. Run with python -m ganesh_core.builtin_mcp_server."""
from __future__ import annotations

import ast
import json
import math
import operator
import sys
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod, ast.Pow: operator.pow}
_UNITS = {
    "length": {"mm": .001, "cm": .01, "m": 1, "km": 1000, "in": .0254, "ft": .3048, "mi": 1609.344},
    "mass": {"mg": .001, "g": 1, "kg": 1000, "lb": 453.59237, "oz": 28.349523125},
    "time": {"s": 1, "min": 60, "h": 3600, "day": 86400},
    "data": {"B": 1, "KB": 1000, "MB": 1000000, "GB": 1000000000},
}
_UNIT_NAMES = [u for group in _UNITS.values() for u in group] + ["C", "F", "K"]


def calculate(expression: str) -> int | float:
    """Evaluate real arithmetic, bounded to prevent pathological CPU/memory use."""
    if not isinstance(expression, str) or len(expression) > 4096:
        raise ValueError("expression must be a string of at most 4096 characters")
    tree = ast.parse(expression.strip(), mode="eval")
    if sum(1 for _ in ast.walk(tree)) > 256:
        raise ValueError("Expression is too complex")

    def evaluate(node: ast.AST) -> int | float:
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            result = node.value
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            result = value if isinstance(node.op, ast.UAdd) else -value
        elif isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 10000:
                    raise ValueError("Exponent exceeds limit")
                if isinstance(left, int) and isinstance(right, int) and right > 0:
                    if left.bit_length() * right > 12000:
                        raise ValueError("Integer result exceeds limit")
            result = _OPS[type(node.op)](left, right)
        else:
            raise ValueError("Only numeric literals and arithmetic operators are allowed")
        if type(result) not in (int, float):
            raise ValueError("Result must be a real number")
        if isinstance(result, int) and result.bit_length() > 12000:
            raise ValueError("Integer result exceeds limit")
        if isinstance(result, float) and not math.isfinite(result):
            raise ValueError("Result must be finite")
        return result

    return evaluate(tree.body)


def unit_convert(value: int | float, from_unit: str, to_unit: str) -> int | float:
    """Convert compatible units; data prefixes are decimal (KB = 1000 B)."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("value must be a finite number")
    temperatures = ("C", "F", "K")
    if from_unit in temperatures and to_unit in temperatures:
        celsius = (value - 32) * 5 / 9 if from_unit == "F" else value - 273.15 if from_unit == "K" else value
        result = celsius * 9 / 5 + 32 if to_unit == "F" else celsius + 273.15 if to_unit == "K" else celsius
    else:
        group = next((g for g in _UNITS.values() if from_unit in g and to_unit in g), None)
        if group is None:
            raise ValueError("Unknown or incompatible units")
        result = value * group[from_unit] / group[to_unit]
    if not math.isfinite(result):
        raise ValueError("Converted value must be finite")
    return result


def text_stats(text: str) -> dict[str, int]:
    """Count Unicode characters, whitespace-separated words, and splitlines lines."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    return {"char_count": len(text), "word_count": len(text.split()), "line_count": len(text.splitlines())}


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS = [
    {"name": "calculate", "description": "Evaluate bounded real arithmetic with Python operator precedence, without names or calls.",
     "inputSchema": _schema({"expression": {"type": "string", "maxLength": 4096}}, ["expression"])},
    {"name": "unit_convert", "description": "Convert length, mass, temperature, time or decimal data units (KB = 1000 B). Units are case-sensitive.",
     "inputSchema": _schema({"value": {"type": "number"}, "from_unit": {"type": "string", "enum": _UNIT_NAMES},
                             "to_unit": {"type": "string", "enum": _UNIT_NAMES}}, ["value", "from_unit", "to_unit"])},
    {"name": "notes_store", "description": "Session notes: set/get/delete a key, or list all notes in sorted key order. For list, key is ignored.",
     "inputSchema": {**_schema({"action": {"type": "string", "enum": ["set", "get", "delete", "list"]},
                                "key": {"type": "string"}, "value": {"type": "string"}}, ["action", "key"]),
                     "allOf": [{"if": {"properties": {"action": {"const": "set"}}}, "then": {"required": ["value"]}}]}},
    {"name": "text_stats", "description": "Count Unicode characters, whitespace-separated words and splitlines lines (empty text has zero lines).",
     "inputSchema": _schema({"text": {"type": "string"}}, ["text"])},
]


class BuiltinMCPServer:
    """One instance owns one session's notes; stdout is reserved for JSON-RPC."""

    def __init__(self) -> None:
        self.notes: dict[str, str] = {}

    def notes_store(self, action: str, key: str, value: str | None = None) -> Any:
        if action == "set":
            if not isinstance(value, str):
                raise ValueError("set requires a string value")
            self.notes[key] = value
            return {"key": key, "value": value}
        if action == "get":
            if key not in self.notes:
                raise KeyError(f"Note not found: {key}")
            return self.notes[key]
        if action == "delete":
            existed = key in self.notes
            self.notes.pop(key, None)
            return {"deleted": existed}
        return dict(sorted(self.notes.items()))

    def handle(self, request: Any) -> dict | None:
        def error(code: int, message: str, request_id: Any = None) -> dict:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return error(-32600, "Invalid Request")
        request_id = request.get("id")
        if "id" in request and (type(request_id) not in (str, int, float, type(None))):
            return error(-32600, "Invalid request ID")
        if "id" not in request:
            return None  # Notifications never receive a response.
        method, params = request["method"], request.get("params", {})
        if not isinstance(params, dict):
            return error(-32602, "params must be an object", request_id)
        if method == "initialize":
            result = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "ganesh-builtin", "version": "1.0.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            tool = next((tool for tool in TOOLS if tool["name"] == name), None)
            if tool is None:
                return error(-32602, f"Unknown tool: {name}", request_id)
            schema = tool["inputSchema"]
            if not isinstance(arguments, dict) or set(arguments) - schema["properties"].keys() or set(schema["required"]) - arguments.keys():
                return error(-32602, "Invalid tool arguments", request_id)
            for key, value in arguments.items():
                prop = schema["properties"][key]
                valid = isinstance(value, str) if prop["type"] == "string" else type(value) in (int, float)
                if not valid or ("enum" in prop and value not in prop["enum"]):
                    return error(-32602, f"Invalid argument: {key}", request_id)
            functions = {"calculate": calculate, "unit_convert": unit_convert,
                         "notes_store": self.notes_store, "text_stats": text_stats}
            try:
                output = functions[name](**arguments)
                payload, failed = json.dumps(output, ensure_ascii=False, allow_nan=False), False
            except (ValueError, TypeError, ArithmeticError, SyntaxError, KeyError, RecursionError) as exc:
                payload, failed = json.dumps({"error": str(exc)}), True
            result = {"content": [{"type": "text", "text": payload}], "isError": failed}
        else:
            return error(-32601, f"Method not found: {method}", request_id)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> None:
    server = BuiltinMCPServer()
    for line in sys.stdin:
        try:
            request = json.loads(line, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, RecursionError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = server.handle(request)
        if response is not None:
            print(json.dumps(response, ensure_ascii=False, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
