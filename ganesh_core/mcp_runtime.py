"""Internal tools, synchronous MCP transports, and Ganesh multi-turn inference."""
from __future__ import annotations

from copy import deepcopy
import json
import os
import queue
import subprocess
import threading
import time
from typing import Any, Callable, TYPE_CHECKING
from urllib.request import Request, urlopen

from ganesh_core.verifiers import validate_json_schema

if TYPE_CHECKING:
    from ganesh_core.model import GaneshLM
    from ganesh_core.tokenizer import GaneshTokenizer


class InternalToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[Callable, dict]] = {}

    def register(self, name: str, description: str, parameters: dict, fn: Callable) -> None:
        if not name or name in self._tools:
            raise ValueError(f"Empty or duplicate tool name: {name!r}")
        if not callable(fn) or not isinstance(parameters, dict):
            raise TypeError("Expected a callable and a JSON Schema object")
        self._tools[name] = (fn, deepcopy({"name": name, "description": description, "parameters": parameters}))

    def list_schemas(self) -> list[dict]:
        return deepcopy([schema for _, schema in self._tools.values()])

    def call(self, name: str, arguments: dict) -> Any:
        if not isinstance(arguments, dict):
            raise TypeError("Tool arguments must be an object")
        return self._tools[name][0](**arguments)


class MCPError(RuntimeError):
    """Protocol, transport, or remote tool execution failure."""


class _MCPClient:
    def initialize(self) -> dict:
        result = self._request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                              "clientInfo": {"name": "ganesh", "version": "1.0.0"}})
        if result.get("protocolVersion") != "2024-11-05":
            raise MCPError("Server did not negotiate protocol 2024-11-05")
        self._notify("notifications/initialized", {})
        self.server_info = result
        return result

    def list_tools(self) -> list[dict]:
        schemas, params, cursors = [], {}, set()
        while True:
            result = self._request("tools/list", params)
            schemas.extend({"name": t["name"], "description": t.get("description", ""),
                            "parameters": t["inputSchema"]} for t in result["tools"])
            cursor = result.get("nextCursor")
            if cursor is None:
                return schemas
            if cursor in cursors:
                raise MCPError("Repeated tools/list cursor")
            cursors.add(cursor)
            params = {"cursor": cursor}

    def call_tool(self, name: str, arguments: dict) -> Any:
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        texts = [item["text"] for item in result.get("content", []) if item.get("type") == "text"]
        if result.get("isError"):
            raise MCPError("\n".join(texts) or "Remote tool failed")
        parsed = []
        for text in texts:
            try:
                parsed.append(json.loads(text))
            except ValueError:
                parsed.append(text)
        return parsed[0] if len(parsed) == 1 else parsed

    @staticmethod
    def _result(response: Any, request_id: int) -> Any:
        if not isinstance(response, dict) or response.get("jsonrpc") != "2.0" or response.get("id") != request_id:
            raise MCPError("Invalid or mismatched JSON-RPC response")
        if "error" in response:
            raise MCPError(str(response["error"]))
        if "result" not in response:
            raise MCPError("JSON-RPC response is missing result")
        return response["result"]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class MCPStdioClient(_MCPClient):
    """Initialize on construction. Requests are serialized and have bounded waits."""

    def __init__(self, command: list[str], timeout: float = 10.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.timeout, self._next_id = timeout, 0
        self._lock = threading.RLock()
        self._inbox: queue.Queue = queue.Queue()
        self._closed = False
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
                                        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        try:
            self.initialize()
        except BaseException:
            self.close()
            raise

    def _read(self) -> None:
        try:
            for line in self.process.stdout:
                self._inbox.put(json.loads(line))
        except Exception as exc:
            self._inbox.put(MCPError(f"Invalid server output: {exc}"))
        finally:
            self._inbox.put(MCPError("MCP server closed stdout"))

    def _send(self, message: dict) -> None:
        if self._closed:
            raise MCPError("Client is closed")
        self.process.stdin.write(json.dumps(message, allow_nan=False) + "\n")
        self.process.stdin.flush()

    def _notify(self, method: str, params: dict) -> None:
        with self._lock:
            self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict) -> Any:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    response = self._inbox.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    self.close()
                    raise TimeoutError(f"MCP {method} timed out") from None
                if isinstance(response, Exception):
                    raise response
                if isinstance(response, dict) and "method" in response:
                    if "id" in response:
                        self._send({"jsonrpc": "2.0", "id": response["id"],
                                    "error": {"code": -32601, "message": "Client method not supported"}})
                    continue
                return self._result(response, request_id)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # Termination also unblocks a reader waiting on a partial output line.
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self._reader.join(timeout=1)
            self.process.stdin.close()
            self.process.stdout.close()


class MCPHttpClient(_MCPClient):
    """JSON-response HTTP POST transport (not the legacy HTTP+SSE transport)."""

    def __init__(self, url: str, timeout: float = 10.0, headers: dict[str, str] | None = None) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.url, self.timeout = url, timeout
        self.headers = dict(headers or {})
        self._next_id, self._closed = 0, False
        self._lock = threading.RLock()
        self.initialize()

    def _post(self, message: dict) -> Any:
        if self._closed:
            raise MCPError("Client is closed")
        headers = {**self.headers, "Content-Type": "application/json", "Accept": "application/json"}
        request = Request(self.url, data=json.dumps(message, allow_nan=False).encode(), headers=headers, method="POST")
        with urlopen(request, timeout=self.timeout) as response:
            session_id = response.headers.get("Mcp-Session-Id")
            if session_id:
                self.headers["Mcp-Session-Id"] = session_id
            body = response.read()
        return json.loads(body) if body.strip() else None

    def _request(self, method: str, params: dict) -> Any:
        with self._lock:
            self._next_id += 1
            return self._result(self._post({"jsonrpc": "2.0", "id": self._next_id,
                                            "method": method, "params": params}), self._next_id)

    def _notify(self, method: str, params: dict) -> None:
        with self._lock:
            self._post({"jsonrpc": "2.0", "method": method, "params": params})

    def close(self) -> None:
        self._closed = True


class ToolHub:
    def __init__(self, internal_registry: InternalToolRegistry | None = None, mcp_clients: list | None = None) -> None:
        self.internal_registry = internal_registry if internal_registry is not None else InternalToolRegistry()
        self.mcp_clients = list(mcp_clients or [])

    def _catalog(self) -> tuple[list[dict], dict]:
        schemas, routes = [], {}
        sources = [(self.internal_registry.list_schemas(), self.internal_registry.call)]
        sources.extend((client.list_tools(), client.call_tool) for client in self.mcp_clients)
        for entries, execute in sources:
            for schema in entries:
                name = schema["name"]
                if name in routes:
                    raise ValueError(f"Duplicate tool name: {name}")
                schemas.append(schema)
                routes[name] = execute
        return schemas, routes

    def list_tool_schemas(self) -> list[dict]:
        return self._catalog()[0]

    def execute_tool(self, name: str, arguments: dict) -> dict:
        try:
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise TypeError("Tool name must be a string and arguments an object")
            schemas, routes = self._catalog()
            if name not in routes:
                raise KeyError(f"Unknown tool: {name}")
            schema_entry = next((s for s in schemas if s.get("name") == name), None)
            in_schema = (schema_entry or {}).get("inputSchema") or (schema_entry or {}).get("parameters")
            if isinstance(in_schema, dict):
                ok_s, err_s = validate_json_schema(arguments, in_schema)
                if not ok_s:
                    return {"ok": False, "name": name, "result": None, "error": f"schema_validation_failed: {err_s}"}
            result = routes[name](name, arguments)
            return {"ok": True, "name": name, "result": result, "error": None}
        except Exception as exc:
            return {"ok": False, "name": name, "result": None, "error": str(exc)}


class ChatSession:
    """Persistent history. chat(text) returns one response plus a history snapshot.

    Callable generators return new tokens only. A tool budget permits that many
    executions plus one final generation; unfinished/invalid calls are never run.
    """

    def __init__(self, model_or_generate_fn: GaneshLM | Callable, tokenizer: GaneshTokenizer,
                 tool_hub: ToolHub | None = None, system_prompt: str | None = None,
                 max_new_tokens: int = 256, max_tool_rounds: int = 4, temperature: float = 0.0) -> None:
        if max_new_tokens <= 0 or max_tool_rounds < 0:
            raise ValueError("max_new_tokens must be positive; max_tool_rounds must be nonnegative")
        self.model_or_generate_fn, self.tokenizer, self.tool_hub = model_or_generate_fn, tokenizer, tool_hub
        self.max_new_tokens, self.max_tool_rounds, self.temperature = max_new_tokens, max_tool_rounds, temperature
        self.messages: list[dict] = []
        if system_prompt is not None:
            self.messages.append({"role": "system", "content": system_prompt})

    def chat(self, content: str) -> dict:
        if not isinstance(content, str):
            raise TypeError("User content must be a string")
        schemas = self.tool_hub.list_tool_schemas() if self.tool_hub else []
        self.messages.append({"role": "user", "content": content})
        calls = []
        for round_index in range(self.max_tool_rounds + 1):
            prompt_ids = self.tokenizer.encode_chat(self.messages, tools=schemas, for_generation=True)["input_ids"]
            generator = self.model_or_generate_fn
            if hasattr(generator, "generate"):
                gen_ids = generator.generate(prompt_ids, max_new_tokens=self.max_new_tokens,
                                             temperature=self.temperature, eos_id=self.tokenizer.eos_id)
            else:
                gen_ids = generator(prompt_ids, self.max_new_tokens)
            turn = self.tokenizer.parse_assistant_turn(list(gen_ids))
            thought = turn.get("thought")
            if turn["kind"] == "text":
                self.messages.append({"role": "assistant", "content": turn["content"], "thought": thought})
                return self._response(turn["content"], thought, calls, turn["ended"])
            if turn["kind"] == "invalid_tool_call" or not turn["ended"]:
                return self._response("", thought, calls, False, "Invalid or incomplete tool call")
            if round_index == self.max_tool_rounds:
                return self._response("", thought, calls, False, "Tool round limit reached")
            call = turn["tool_call"]
            if not isinstance(call.get("name"), str) or not isinstance(call.get("arguments"), dict):
                return self._response("", thought, calls, False, "Invalid tool name or arguments")
            self.messages.append({"role": "assistant", "tool_call": call, "thought": thought})
            result = (self.tool_hub.execute_tool(call["name"], call["arguments"]) if self.tool_hub else
                      {"ok": False, "name": call["name"], "result": None, "error": "No tool hub configured"})
            calls.append({**deepcopy(call), **deepcopy(result)})
            self.messages.append({"role": "tool", "name": call["name"], "content": result})
        raise AssertionError("Unreachable")

    def _response(self, content: str, thought: str | None, calls: list, ended: bool, error: str | None = None) -> dict:
        response = {"content": content, "thought": thought, "tool_calls": calls,
                    "ended": ended, "messages": deepcopy(self.messages)}
        if error is not None:
            response["error"] = error
        return response
