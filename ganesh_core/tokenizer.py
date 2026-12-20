"""Self-contained 32,768-vocab BPE tokenizer and clean chat/tool formatter.

Preserves BPE merge ranks 0..32758 and `<|bos|>=32759` for direct binary compatibility
with the 10.03B-token ClimbMix `.u16` shards on GCS, while providing clean modern
chat, thought (BODMAS scratchpad), and internal/MCP tool-call framing on IDs 32760..32767.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Iterable

import tiktoken

from ganesh_core import SPECIAL_TOKENS, VOCAB_SIZE

PAT_STR = (
    r"'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}+|\p{N}{1,2}"
    r"| ?[^\s\p{L}\p{N}]++[\r\n]*|\s*[\r\n]|\s+(?!\S)|\s+"
)
DEFAULT_VOCAB_PATH = Path(__file__).resolve().parent / "climbmix_32k.tiktoken"
IGNORE_INDEX = -100


class GaneshTokenizer:
    """Fast 32,768-token BPE tokenizer backed by `tiktoken.Encoding`."""

    def __init__(self, vocab_path: Path | str = DEFAULT_VOCAB_PATH) -> None:
        vocab_path = Path(vocab_path)
        mergeable_ranks: dict[bytes, int] = {}
        for line in vocab_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            b64_tok, rank_str = line.split()
            mergeable_ranks[base64.b64decode(b64_tok)] = int(rank_str)
        if len(mergeable_ranks) + len(SPECIAL_TOKENS) != VOCAB_SIZE:
            raise ValueError(
                f"Expected {VOCAB_SIZE} total tokens, got {len(mergeable_ranks)} BPE + {len(SPECIAL_TOKENS)} special"
            )
        self.special_tokens = dict(SPECIAL_TOKENS)
        self.special_ids = set(self.special_tokens.values())
        self.enc = tiktoken.Encoding(
            name="ganesh_32k",
            pat_str=PAT_STR,
            mergeable_ranks=mergeable_ranks,
            special_tokens=self.special_tokens,
        )

    @property
    def vocab_size(self) -> int:
        return VOCAB_SIZE

    @property
    def bos_id(self) -> int:
        return self.special_tokens["<|bos|>"]

    @property
    def eos_id(self) -> int:
        return self.special_tokens["<|eos|>"]

    @property
    def pad_id(self) -> int:
        return self.special_tokens["<|pad|>"]

    def special_id(self, token: str) -> int:
        return self.special_tokens[token]

    def encode_ordinary(self, text: str) -> list[int]:
        return self.enc.encode_ordinary(text)

    def encode(self, text: str, *, allow_special: bool = False) -> list[int]:
        if allow_special:
            return self.enc.encode(text, allowed_special="all")
        return self.enc.encode_ordinary(text)

    def decode(self, ids: Iterable[int], *, skip_special: bool = True) -> str:
        seq = [int(t) for t in ids if (not skip_special or int(t) not in self.special_ids)]
        return self.enc.decode(seq)

    def format_system_block(self, system_prompt: str | None = None, tools: list[dict[str, Any]] | None = None) -> str:
        parts: list[str] = []
        if system_prompt and system_prompt.strip():
            parts.append(system_prompt.strip())
        if tools:
            compact_tools = json.dumps(tools, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            parts.append(
                "Available tools (JSON Schema). Call a tool ONLY when needed by emitting JSON "
                '{"name":"<tool>","arguments":{...}} inside a tool_call turn:\n' + compact_tools
            )
        return "\n\n".join(parts)

    def encode_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        for_generation: bool = False,
        max_seq_len: int | None = None,
    ) -> dict[str, list[int]]:
        """Encode a multi-turn conversation into `input_ids` and `labels` (masked with -100 on non-assistant tokens).

        Supported message roles:
        - `{"role": "system", "content": "..."}` (optional, first message)
        - `{"role": "user", "content": "..."}`
        - `{"role": "assistant", "content": "...", "thought": "..." (optional), "tool_call": {"name": ..., "arguments": ...} (optional)}`
        - `{"role": "tool", "name": "...", "content": "..." | dict}`
        """
        sp = self.special_tokens
        ids: list[int] = [sp["<|bos|>"]]
        sup: list[bool] = [False]

        def append(toks: int | list[int], supervised: bool) -> None:
            seq = [toks] if isinstance(toks, int) else toks
            ids.extend(seq)
            sup.extend([supervised] * len(seq))

        idx = 0
        sys_text: str | None = None
        if messages and messages[0].get("role") == "system":
            sys_text = str(messages[0].get("content", ""))
            idx = 1
        full_sys = self.format_system_block(sys_text, tools)
        if full_sys:
            append(sp["<|system|>"], False)
            append(self.encode_ordinary(full_sys), False)
            append(sp["<|eos|>"], False)

        for msg in messages[idx:]:
            role = msg["role"]
            if role == "user":
                append(sp["<|user|>"], False)
                append(self.encode_ordinary(str(msg["content"]).strip()), False)
                append(sp["<|eos|>"], False)
            elif role == "assistant":
                sup_turn = bool(msg.get("supervised", True))
                append(sp["<|assistant|>"], False)
                thought = msg.get("thought")
                has_thought = bool(thought and str(thought).strip())
                if has_thought:
                    clean_th = str(thought).strip()
                    if clean_th.endswith("Final:"):
                        clean_th = clean_th[: -len("Final:")].strip()
                    append(sp["<|thought|>"], sup_turn)
                    append(self.encode_ordinary(clean_th), sup_turn)
                if "tool_call" in msg and msg["tool_call"] is not None:
                    call_obj = msg["tool_call"]
                    payload = json.dumps(
                        {"name": call_obj["name"], "arguments": call_obj.get("arguments", {})},
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                    append(sp["<|tool_call|>"], sup_turn)
                    append(self.encode_ordinary(payload), sup_turn)
                    append(sp["<|eos|>"], sup_turn)
                else:
                    content = str(msg.get("content", "")).strip()
                    if has_thought:
                        append(self.encode_ordinary(f"\nFinal: {content}" if content else "\nFinal:"), sup_turn)
                    elif content:
                        append(self.encode_ordinary(content), sup_turn)
                    append(sp["<|eos|>"], sup_turn)
            elif role == "tool":
                raw_res = msg.get("content", "")
                res_str = (
                    raw_res
                    if isinstance(raw_res, str)
                    else json.dumps(raw_res, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                )
                tool_payload = (
                    json.dumps({"name": msg["name"], "result": res_str}, ensure_ascii=False, separators=(",", ":"))
                    if "name" in msg
                    else res_str
                )
                append(sp["<|tool_result|>"], False)
                append(self.encode_ordinary(tool_payload), False)
                append(sp["<|eos|>"], False)
            else:
                raise ValueError(f"Unsupported role: {role!r}")

        if for_generation:
            append(sp["<|assistant|>"], False)
            if max_seq_len is not None and len(ids) > max_seq_len:
                raise ValueError(f"Prompt length {len(ids)} exceeds max_seq_len {max_seq_len}")
            return {"input_ids": ids}

        if max_seq_len is not None and len(ids) > max_seq_len + 1:
            ids = ids[: max_seq_len + 1]
            sup = sup[: max_seq_len + 1]

        input_ids = ids[:-1]
        labels = [tid if is_sup else IGNORE_INDEX for tid, is_sup in zip(ids[1:], sup[1:])]
        return {"input_ids": input_ids, "labels": labels}

    def parse_assistant_turn(self, generated_ids: list[int]) -> dict[str, Any]:
        """Parse generated tokens after `<|assistant|>` up to `<|eos|>` into thought, text, or tool_call."""
        sp = self.special_tokens
        seq = list(generated_ids)
        ended = bool(seq and seq[-1] == sp["<|eos|>"])
        if ended:
            seq = seq[:-1]

        thought_text: str | None = None
        if sp["<|thought|>"] in seq:
            t_start = seq.index(sp["<|thought|>"]) + 1
            if sp["<|tool_call|>"] in seq[t_start:]:
                tc_idx = seq.index(sp["<|tool_call|>"], t_start)
                thought_text = self.decode(seq[t_start:tc_idx]).strip()
                call_raw = self.decode(seq[tc_idx + 1 :]).strip()
                try:
                    call_obj = json.loads(call_raw)
                    if isinstance(call_obj, dict) and "name" in call_obj:
                        return {
                            "kind": "tool_call",
                            "ended": ended,
                            "thought": thought_text,
                            "tool_call": {"name": call_obj["name"], "arguments": call_obj.get("arguments", {})},
                            "raw": call_raw,
                        }
                except json.JSONDecodeError as err:
                    return {"kind": "invalid_tool_call", "ended": ended, "thought": thought_text, "error": str(err), "raw": call_raw}
            else:
                # Thought separated from final answer by newline `\nFinal: ` or `\n\n`
                full = self.decode(seq[t_start:]).strip()
                if "\nFinal:" in full:
                    th, ans = full.split("\nFinal:", 1)
                    return {"kind": "text", "ended": ended, "thought": th.strip(), "content": ans.strip()}
                return {"kind": "text", "ended": ended, "thought": None, "content": full}

        if seq and seq[0] == sp["<|tool_call|>"]:
            call_raw = self.decode(seq[1:]).strip()
            try:
                call_obj = json.loads(call_raw)
                if isinstance(call_obj, dict) and "name" in call_obj:
                    return {
                        "kind": "tool_call",
                        "ended": ended,
                        "thought": None,
                        "tool_call": {"name": call_obj["name"], "arguments": call_obj.get("arguments", {})},
                        "raw": call_raw,
                    }
            except json.JSONDecodeError as err:
                return {"kind": "invalid_tool_call", "ended": ended, "thought": None, "error": str(err), "raw": call_raw}

        return {"kind": "text", "ended": ended, "thought": thought_text, "content": self.decode(seq).strip()}


def train_bpe_from_texts(texts: Iterable[str], output_path: Path, vocab_size: int = VOCAB_SIZE) -> Path:
    """Optional utility: train a brand-new 32,768 BPE vocabulary from scratch using `rustbpe`."""
    import rustbpe

    bpe = rustbpe.Tokenizer()
    num_merges = vocab_size - len(SPECIAL_TOKENS)
    bpe.train_from_iterator(texts, num_merges, pattern=PAT_STR)
    ranks = bpe.get_mergeable_ranks()
    lines = [f"{base64.b64encode(tok).decode('ascii')} {rank}" for tok, rank in ranks]
    output_path = Path(output_path)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path
