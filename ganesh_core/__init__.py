"""Ganesh Clean-Slate Foundational Model (~360.8M dense parameters, 4K context)."""
from __future__ import annotations

MODEL_NAME = "ganesh-base"
CREATOR = "Navneet Prabhakar"
DEFAULT_SYSTEM_PROMPT = (
    "You are ganesh-base, a helpful foundational AI assistant created by Navneet Prabhakar."
)
VOCAB_SIZE = 32_768

SPECIAL_TOKENS: dict[str, int] = {
    "<|bos|>": 32759,
    "<|eos|>": 32760,
    "<|system|>": 32761,
    "<|user|>": 32762,
    "<|assistant|>": 32763,
    "<|tool_call|>": 32764,
    "<|tool_result|>": 32765,
    "<|thought|>": 32766,
    "<|pad|>": 32767,
}
ID_TO_SPECIAL: dict[int, str] = {v: k for k, v in SPECIAL_TOKENS.items()}
