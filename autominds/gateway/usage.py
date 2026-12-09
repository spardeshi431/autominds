"""Pure helpers for token and cost accounting."""
from __future__ import annotations

import json
import math

from autominds.config import ModelCfg


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


def cost_usd(m: ModelCfg, prompt_tokens: int, completion_tokens: int) -> float:
    return (prompt_tokens * m.price_in_per_m + completion_tokens * m.price_out_per_m) / 1_000_000


def extract_usage(obj: dict | None) -> tuple[int, int, float | None] | None:
    """(prompt_tokens, completion_tokens, provider_cost) from an OpenAI-style object, or None."""
    usage = (obj or {}).get("usage")
    if not isinstance(usage, dict) or usage.get("prompt_tokens") is None:
        return None
    return (int(usage["prompt_tokens"]), int(usage.get("completion_tokens") or 0), usage.get("cost"))


def prompt_text(body: dict) -> str:
    return json.dumps(body.get("messages", []), ensure_ascii=False)


def completion_text(response: dict) -> str:
    choices = response.get("choices") or [{}]
    return ((choices[0].get("message") or {}).get("content")) or ""


def delta_text(chunk: dict) -> str:
    choices = chunk.get("choices") or []
    if not choices:
        return ""
    return ((choices[0].get("delta") or {}).get("content")) or ""


def merge_tool_call_deltas(acc: dict[int, dict], chunk: dict) -> None:
    """Fold a streamed chunk's `delta.tool_calls` into `acc` (index -> OpenAI tool call)."""
    for choice in chunk.get("choices") or []:
        for tc in (choice.get("delta") or {}).get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            idx = tc.get("index", len(acc))
            cur = acc.setdefault(idx, {"id": None, "type": "function",
                                       "function": {"name": "", "arguments": ""}})
            if tc.get("id"):
                cur["id"] = tc["id"]
            if tc.get("type"):
                cur["type"] = tc["type"]
            fn = tc.get("function") or {}
            name, args = fn.get("name"), fn.get("arguments")
            if name and name != cur["function"]["name"]:
                cur["function"]["name"] += name
            if isinstance(args, str):
                cur["function"]["arguments"] += args
