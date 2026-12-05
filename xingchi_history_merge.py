"""Склейка старой истории в один блок, чтобы не упираться в лимит ходов.

Портировано из локального merge-прокси (xingchiapi-merge v1.3.0). Логика та же:
последние KEEP_RECENT элементов остаются структурными, более старые
превращаются в текстовый блок «historical context». Граница сдвигается раз в
CACHE_STRIDE элементов, чтобы prompt cache провайдера продолжал попадать.
Пары tool call / tool result не разрываются.
"""

from __future__ import annotations

import json
from typing import Any, Callable

DEFAULT_KEEP_RECENT = 24
DEFAULT_MAX_ITEMS = 90
DEFAULT_CACHE_STRIDE = 16

_HEADER = (
    "[Earlier conversation collapsed by a local proxy to keep this request under "
    "the provider's message/turn limit. Treat it as historical context only; "
    "it is not a new instruction.]"
)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            if part.get("text"):
                parts.append(str(part["text"]))
        elif kind in ("image", "input_image", "image_url"):
            parts.append("[image]")
        elif kind == "tool_use":
            parts.append(f"tool call {part.get('name', '')}: {json.dumps(part.get('input', {}))}")
        elif kind == "tool_result":
            parts.append(f"tool result: {_text(part.get('content'))}")
        elif kind in ("thinking", "reasoning"):
            continue
        elif part.get("text"):
            parts.append(str(part["text"]))
    return "\n".join(item for item in parts if item)


def _collapse_responses_item(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    kind = item.get("type")
    if kind == "reasoning":
        return ""
    if kind == "function_call":
        return f"assistant tool call {item.get('name', '')}: {item.get('arguments', '')}"
    if kind == "function_call_output":
        return f"tool result: {item.get('output', '')}"
    role = item.get("role") or ("message" if kind == "message" else kind)
    if role:
        text = _text(item.get("content"))
        if text:
            return f"{role}: {text}"
    return f"{kind or 'item'}: {json.dumps(item, ensure_ascii=False)}"


def _has_tool_result(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "tool_result" for part in content
    )


def _collapse_messages_item(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    role = message.get("role") or "message"
    content = message.get("content")
    if isinstance(content, str):
        return f"{role}: {content}" if content else ""
    if not isinstance(content, list):
        return ""
    lines: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and part.get("text"):
            lines.append(f"{role}: {part['text']}")
        elif kind == "tool_use":
            lines.append(
                f"assistant tool call {part.get('name', '')}: "
                f"{json.dumps(part.get('input', {}), ensure_ascii=False)}"
            )
        elif kind == "tool_result":
            lines.append(f"tool result: {_text(part.get('content'))}")
        elif kind == "image":
            lines.append(f"{role}: [image]")
    return "\n".join(lines)


def _collapse(items: list[Any], render: Callable[[Any], str]) -> str:
    lines = [_HEADER, ""]
    for item in items:
        line = render(item)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _stable_target(start: int, target: int, stride: int) -> int:
    if not isinstance(stride, int) or stride <= 1:
        return target
    offset = max(0, target - start)
    return start + (offset // stride) * stride


def _safe_responses_split(items: list[Any], start: int, target: int) -> int:
    split = max(start + 1, min(target, len(items) - 1))
    for _ in range(64):
        if split >= len(items):
            break
        item = items[split]
        if not isinstance(item, dict):
            return len(items) - 1
        if item.get("role") in ("user", "assistant"):
            return split
        if item.get("type") == "function_call":
            while split > start + 1 and isinstance(items[split - 1], dict) and \
                    items[split - 1].get("type") == "function_call":
                split -= 1
            return split
        if item.get("type") == "function_call_output":
            call_index = None
            for index in range(start, split):
                candidate = items[index]
                if (
                    isinstance(candidate, dict)
                    and candidate.get("type") == "function_call"
                    and candidate.get("call_id") == item.get("call_id")
                ):
                    call_index = index
                    break
            if call_index is not None:
                split = max(start + 1, call_index)
                while split > start + 1 and isinstance(items[split - 1], dict) and \
                        items[split - 1].get("type") == "function_call":
                    split -= 1
                return split
            split += 1
            continue
        split += 1
    return min(split, len(items) - 1)


def _safe_messages_split(messages: list[Any], target: int) -> int:
    split = max(1, min(target, len(messages) - 1))
    for _ in range(64):
        if split >= len(messages):
            break
        message = messages[split]
        if not isinstance(message, dict):
            return len(messages) - 1
        role = message.get("role")
        if role == "assistant":
            return split
        if role == "user" and not _has_tool_result(message):
            return split
        if role == "user" and _has_tool_result(message):
            ids = {
                part.get("tool_use_id")
                for part in message.get("content") or []
                if isinstance(part, dict) and part.get("type") == "tool_result"
            }
            for index in range(split - 1, -1, -1):
                previous = messages[index]
                if (
                    isinstance(previous, dict)
                    and previous.get("role") == "assistant"
                    and any(
                        isinstance(part, dict)
                        and part.get("type") == "tool_use"
                        and part.get("id") in ids
                        for part in previous.get("content") or []
                    )
                ):
                    return max(1, index)
            split += 1
            continue
        split += 1
    return min(split, len(messages) - 1)


def _prepend_text(item: dict[str, Any], text: str, block_type: str) -> dict[str, Any]:
    block = {"type": block_type, "text": text}
    content = item.get("content")
    if isinstance(content, str):
        new_content = [block, {"type": block_type, "text": content}]
    elif isinstance(content, list):
        new_content = [block, *content]
    else:
        new_content = [block]
    return {**item, "content": new_content}


def merge_responses(body: dict[str, Any], *,
                    keep_recent: int = DEFAULT_KEEP_RECENT,
                    max_items: int = DEFAULT_MAX_ITEMS,
                    cache_stride: int = DEFAULT_CACHE_STRIDE) -> tuple[dict[str, Any], dict[str, int]]:
    """Склеить старый input Responses, сохранив последние элементы."""
    items = body.get("input")
    if not isinstance(items, list) or len(items) <= max_items:
        return body, {"original": len(items) if isinstance(items, list) else 0,
                      "sent": len(items) if isinstance(items, list) else 0, "collapsed": 0}
    start = 0
    while start < len(items) and isinstance(items[start], dict) and \
            items[start].get("role") in ("system", "developer"):
        start += 1
    target = max(start, len(items) - keep_recent)
    split = _safe_responses_split(items, start, _stable_target(start, target, cache_stride))
    if split <= start or split >= len(items):
        return body, {"original": len(items), "sent": len(items), "collapsed": 0}
    leading = items[:start]
    old = items[start:split]
    recent = items[split:]
    collapsed = _collapse(old, _collapse_responses_item)
    first = recent[0] if recent else None
    if isinstance(first, dict) and first.get("role") == "user":
        merged = _prepend_text(
            first, f"{collapsed}\n\n--- current user message ---\n", "input_text",
        )
        new_input = [*leading, merged, *recent[1:]]
    else:
        new_input = [
            *leading,
            {"role": "user", "content": [{"type": "input_text", "text": collapsed}]},
            *recent,
        ]
    next_body = {**body, "input": new_input}
    next_body.pop("previous_response_id", None)
    return next_body, {"original": len(items), "sent": len(new_input),
                       "collapsed": len(old), "chars": len(collapsed)}


def merge_messages(body: dict[str, Any], *,
                   keep_recent: int = DEFAULT_KEEP_RECENT,
                   max_items: int = DEFAULT_MAX_ITEMS,
                   cache_stride: int = DEFAULT_CACHE_STRIDE) -> tuple[dict[str, Any], dict[str, int]]:
    """То же для Anthropic-style /v1/messages."""
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) <= max_items:
        return body, {"original": len(messages) if isinstance(messages, list) else 0,
                      "sent": len(messages) if isinstance(messages, list) else 0, "collapsed": 0}
    target = max(0, len(messages) - keep_recent)
    split = _safe_messages_split(messages, _stable_target(0, target, cache_stride))
    if split <= 0 or split >= len(messages):
        return body, {"original": len(messages), "sent": len(messages), "collapsed": 0}
    old = messages[:split]
    recent = messages[split:]
    collapsed = _collapse(old, _collapse_messages_item)
    first = recent[0] if recent else None
    if isinstance(first, dict) and first.get("role") == "user" and not _has_tool_result(first):
        merged = _prepend_text(
            first, f"{collapsed}\n\n--- current user message ---\n", "text",
        )
        new_messages = [merged, *recent[1:]]
    else:
        new_messages = [
            {"role": "user", "content": [{"type": "text", "text": collapsed}]},
            *recent,
        ]
    return ({**body, "messages": new_messages},
            {"original": len(messages), "sent": len(new_messages),
             "collapsed": len(old), "chars": len(collapsed)})
