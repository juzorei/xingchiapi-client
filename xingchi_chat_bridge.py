"""Мост OpenAI Chat Completions ↔ Responses API для пула Xingchi.

XingchiAPI принимает только Responses API с Codex Originator. Пул отдаёт
Chat Completions наружу и переводит запрос/ответ/SSE в Responses внутри.
"""

from __future__ import annotations

import json
import time
from typing import Any


class BridgeError(ValueError):
    """Некорректный Chat Completions запрос или Responses-ответ."""


def _text(content: Any) -> str:
    """Текст из content; не-текстовые части заменяются маркером, а не 400."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind in ("text", "input_text", "output_text"):
                value = part.get("text")
                if isinstance(value, str):
                    parts.append(value)
            elif kind in ("image", "input_image", "image_url"):
                parts.append("[image]")
            elif kind in ("file", "input_file"):
                parts.append("[file]")
            elif kind == "refusal":
                value = part.get("refusal")
                if isinstance(value, str):
                    parts.append(value)
        return "".join(parts)
    raise BridgeError("Некорректное содержимое сообщения.")


def _user_content(content: Any) -> Any:
    """Content для Responses: строка, если только текст, иначе список частей."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise BridgeError("Некорректное содержимое сообщения.")
    parts: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            parts.append({"type": "input_text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            value = part.get("text")
            if isinstance(value, str):
                parts.append({"type": "input_text", "text": value})
        elif kind in ("image", "input_image", "image_url"):
            url = None
            image_url = part.get("image_url")
            if isinstance(image_url, dict):
                url = image_url.get("url")
            elif isinstance(image_url, str):
                url = image_url
            elif isinstance(part.get("url"), str):
                url = part["url"]
            if isinstance(url, str) and url:
                parts.append({"type": "input_image", "image_url": url})
        elif kind in ("file", "input_file"):
            file_data = part.get("file_data") or part.get("data")
            if isinstance(file_data, str) and file_data:
                parts.append({
                    "type": "input_file",
                    "filename": part.get("filename") or part.get("name") or "file",
                    "file_data": file_data,
                })
        elif kind == "refusal":
            value = part.get("refusal")
            if isinstance(value, str):
                parts.append({"type": "input_text", "text": value})
    if not parts:
        return ""
    if len(parts) == 1 and parts[0].get("type") == "input_text":
        return parts[0]["text"]
    return parts


def _convert_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        raise BridgeError("tools должен быть списком.")
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise BridgeError("Поддерживаются только function-tools.")
        function = tool.get("function")
        if not isinstance(function, dict):
            raise BridgeError("У function-tool отсутствует function.")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise BridgeError("У function-tool отсутствует имя.")
        item: dict[str, Any] = {"type": "function", "name": name}
        if isinstance(function.get("description"), str):
            item["description"] = function["description"]
        if isinstance(function.get("parameters"), dict):
            item["parameters"] = function["parameters"]
        if function.get("strict") is True:
            item["strict"] = True
        converted.append(item)
    return converted


def _convert_tool_choice(value: Any) -> Any:
    if value in ("auto", "none", "required"):
        return value
    if isinstance(value, dict) and value.get("type") == "function":
        function = value.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and name:
            return {"type": "function", "name": name}
    raise BridgeError("Некорректный tool_choice.")


def _convert_response_format(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        raise BridgeError("Некорректный response_format.")
    kind = value.get("type")
    if kind == "text":
        return {"format": {"type": "text"}}
    if kind == "json_object":
        return {"format": {"type": "json_object"}}
    if kind == "json_schema":
        schema = value.get("json_schema")
        if not isinstance(schema, dict) or not isinstance(schema.get("name"), str):
            raise BridgeError("Некорректный json_schema.")
        fmt: dict[str, Any] = {
            "type": "json_schema",
            "name": schema["name"],
            "schema": schema.get("schema") if isinstance(schema.get("schema"), dict) else {},
        }
        if isinstance(schema.get("description"), str):
            fmt["description"] = schema["description"]
        if schema.get("strict") is True:
            fmt["strict"] = True
        return {"format": fmt}
    raise BridgeError("Неподдерживаемый response_format.")


def chat_to_responses(payload: dict[str, Any]) -> dict[str, Any]:
    """Преобразовать Chat Completions body в Responses API body."""
    if not isinstance(payload, dict):
        raise BridgeError("Тело запроса должно быть объектом JSON.")
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise BridgeError("Поле model обязательно.")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BridgeError("Поле messages должно быть непустым списком.")

    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            raise BridgeError("Некорректное сообщение.")
        role = message.get("role")
        content = _text(message.get("content"))
        if role in ("system", "developer"):
            if content:
                instructions.append(content)
        elif role == "user":
            items.append({
                "role": "user",
                "content": _user_content(message.get("content")),
            })
        elif role == "assistant":
            if content:
                items.append({"role": "assistant", "content": content})
            calls = message.get("tool_calls")
            if calls is not None:
                if not isinstance(calls, list):
                    raise BridgeError("Некорректные tool_calls ассистента.")
                for call in calls:
                    function = call.get("function") if isinstance(call, dict) else None
                    call_id = call.get("id") if isinstance(call, dict) else None
                    name = function.get("name") if isinstance(function, dict) else None
                    if not isinstance(call_id, str) or not call_id:
                        raise BridgeError("У tool_call ассистента отсутствует id.")
                    if not isinstance(name, str) or not name:
                        raise BridgeError("У tool_call ассистента отсутствует имя.")
                    arguments = function.get("arguments")
                    if isinstance(arguments, (dict, list)):
                        arguments = json.dumps(
                            arguments, ensure_ascii=False, separators=(",", ":")
                        )
                    elif arguments is None:
                        arguments = ""
                    elif not isinstance(arguments, str):
                        raise BridgeError("Некорректные arguments tool_call.")
                    items.append({
                        "type": "function_call",
                        "call_id": call_id,
                        "name": name,
                        "arguments": arguments,
                    })
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise BridgeError("У tool-сообщения отсутствует tool_call_id.")
            items.append({
                "type": "function_call_output",
                "call_id": call_id,
                "output": content,
            })
        else:
            raise BridgeError(f"Неподдерживаемая роль сообщения: {role!r}.")
    if not items:
        raise BridgeError("Нужно хотя бы одно сообщение user, assistant или tool.")

    if payload.get("n") not in (None, 1):
        raise BridgeError("Параметр n>1 не поддерживается.")
    tools = payload.get("tools")
    if payload.get("tool_choice") is not None and not tools:
        raise BridgeError("tool_choice без tools не поддерживается.")

    result: dict[str, Any] = {
        "model": model,
        "input": items,
        "stream": payload.get("stream") is True,
    }
    if instructions:
        result["instructions"] = "\n\n".join(instructions)
    maximum = payload.get("max_completion_tokens") or payload.get("max_tokens")
    if maximum is not None:
        if type(maximum) is not int or maximum <= 0:
            raise BridgeError("max_tokens должен быть положительным целым.")
        result["max_output_tokens"] = maximum
    for field in ("temperature", "top_p", "parallel_tool_calls"):
        value = payload.get(field)
        if value is not None:
            result[field] = value
    if payload.get("reasoning_effort") is not None:
        effort = payload["reasoning_effort"]
        if not isinstance(effort, str) or not effort:
            raise BridgeError("reasoning_effort должен быть непустой строкой.")
        result["reasoning"] = {"effort": effort}
    if tools:
        result["tools"] = _convert_tools(tools)
        if payload.get("tool_choice") is not None:
            result["tool_choice"] = _convert_tool_choice(payload["tool_choice"])
    if payload.get("response_format") is not None:
        result["text"] = _convert_response_format(payload["response_format"])
    return result


def _output_text(response: dict[str, Any]) -> str:
    chunks: list[str] = []
    output = response.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "output_text"
                    and isinstance(part.get("text"), str)
                ):
                    chunks.append(part["text"])
    return "".join(chunks)


def _output_refusal(response: dict[str, Any]) -> str:
    parts: list[str] = []
    output = response.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "refusal" and isinstance(item.get("refusal"), str):
                parts.append(item["refusal"])
                continue
            if item.get("type") != "message":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "refusal"
                    and isinstance(part.get("refusal"), str)
                ):
                    parts.append(part["refusal"])
    return "".join(parts)


def _output_tool_calls(response: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    output = response.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "function_call":
                continue
            call_id = item.get("call_id") or item.get("id") or ""
            name = item.get("name")
            arguments = item.get("arguments")
            if not isinstance(name, str):
                continue
            calls.append({
                "id": str(call_id),
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": arguments if isinstance(arguments, str) else "",
                },
            })
    return calls


def _usage(response: dict[str, Any]) -> dict[str, int] | None:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("input_tokens")
    completion = usage.get("output_tokens")
    total = usage.get("total_tokens")
    if type(prompt) is not int or type(completion) is not int:
        return None
    if type(total) is not int:
        total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def responses_to_chat(response: dict[str, Any], *, model: str) -> dict[str, Any]:
    """Преобразовать не-стриминговый Responses-ответ в Chat Completion."""
    if not isinstance(response, dict):
        raise BridgeError("Ответ апстрима не является объектом JSON.")
    if response.get("status") == "failed" or isinstance(response.get("error"), dict):
        raise BridgeError("Апстрим вернул failed-ответ Responses.")
    if not isinstance(response.get("output"), list):
        response_id = response.get("id")
        if response.get("object") != "response" and not (
            isinstance(response_id, str) and response_id.startswith("resp_")
        ):
            raise BridgeError("Апстрим вернул не Responses-ответ.")
    text = _output_text(response)
    refusal = _output_refusal(response)
    tool_calls = _output_tool_calls(response)
    message: dict[str, Any] = {"role": "assistant"}
    if tool_calls:
        message["content"] = text if text else None
        message["tool_calls"] = tool_calls
    elif refusal:
        message["content"] = None
        message["refusal"] = refusal
    else:
        message["content"] = text
    status = response.get("status")
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if reason == "max_output_tokens":
        finish = "length"
    elif reason == "content_filter" or (refusal and not tool_calls):
        finish = "content_filter"
    elif tool_calls:
        finish = "tool_calls"
    elif status == "incomplete":
        finish = "length"
    else:
        finish = "stop"
    result: dict[str, Any] = {
        "id": response.get("id") if isinstance(response.get("id"), str) else f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": response.get("created_at") if type(response.get("created_at")) is int else int(time.time()),
        "model": response.get("model") if isinstance(response.get("model"), str) else model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    usage = _usage(response)
    if usage is not None:
        result["usage"] = usage
    return result


class StreamTranslator:
    """Переводить события Responses SSE в чанки Chat Completions."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.started = False
        self.finished = False
        self.response_id: str | None = None
        self.created = int(time.time())
        self.tool_indexes: dict[str, int] = {}
        self.tool_arguments: dict[str, str] = {}
        self.tool_deltas: set[str] = set()
        self.tool_count = 0
        self.text_emitted = False
        self.refusal = False
        self.refusal_emitted = False

    def _chunk(self, delta: dict[str, Any], finish: str | None = None,
               usage: dict[str, int] | None = None) -> bytes:
        payload: dict[str, Any] = {
            "id": self.response_id or f"chatcmpl-{self.created}",
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if usage is not None:
            payload["usage"] = usage
        return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n".encode()

    def _ensure_started(self) -> list[bytes]:
        if self.started:
            return []
        self.started = True
        return [self._chunk({"role": "assistant", "content": ""})]

    def feed(self, event: dict[str, Any]) -> list[bytes]:
        if self.finished or not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "response.created":
            response = event.get("response")
            if isinstance(response, dict):
                if isinstance(response.get("id"), str):
                    self.response_id = response["id"]
                if type(response.get("created_at")) is int:
                    self.created = response["created_at"]
                if isinstance(response.get("model"), str):
                    self.model = response["model"]
            return self._ensure_started()
        if kind == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                return []
            self.text_emitted = True
            return self._ensure_started() + [self._chunk({"content": delta})]
        if kind == "response.output_text.done":
            text = event.get("text")
            if isinstance(text, str) and text and not self.text_emitted:
                self.text_emitted = True
                return self._ensure_started() + [self._chunk({"content": text})]
            return []
        if kind == "response.refusal.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                return []
            self.refusal = True
            self.refusal_emitted = True
            return self._ensure_started() + [self._chunk({"refusal": delta})]
        if kind == "response.refusal.done":
            text = event.get("refusal")
            if isinstance(text, str) and text and not self.refusal_emitted:
                self.refusal = True
                self.refusal_emitted = True
                return self._ensure_started() + [self._chunk({"refusal": text})]
            return []
        if kind == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                index = self.tool_count
                self.tool_count += 1
                item_id = item.get("id")
                if isinstance(item_id, str):
                    self.tool_indexes[item_id] = index
                    arguments = item.get("arguments")
                    self.tool_arguments[item_id] = (
                        arguments if isinstance(arguments, str) else ""
                    )
                call_id = item.get("call_id") or item.get("id") or ""
                name = item.get("name") if isinstance(item.get("name"), str) else ""
                return self._ensure_started() + [self._chunk({
                    "tool_calls": [{
                        "index": index,
                        "id": str(call_id),
                        "type": "function",
                        "function": {"name": name, "arguments": ""},
                    }]
                })]
            return []
        if kind == "response.function_call_arguments.delta":
            delta = event.get("delta")
            item_id = event.get("item_id")
            if not isinstance(delta, str) or not isinstance(item_id, str):
                return []
            index = self.tool_indexes.get(item_id)
            if index is None:
                return []
            self.tool_deltas.add(item_id)
            self.tool_arguments[item_id] = self.tool_arguments.get(item_id, "") + delta
            return [self._chunk({
                "tool_calls": [{
                    "index": index,
                    "function": {"arguments": delta},
                }]
            })]
        if kind == "response.function_call_arguments.done":
            item_id = event.get("item_id")
            arguments = event.get("arguments")
            if not isinstance(item_id, str) or not isinstance(arguments, str):
                return []
            index = self.tool_indexes.get(item_id)
            if index is None or item_id in self.tool_deltas:
                return []
            self.tool_deltas.add(item_id)
            self.tool_arguments[item_id] = arguments
            return [self._chunk({
                "tool_calls": [{
                    "index": index,
                    "function": {"arguments": arguments},
                }]
            })]
        if kind == "response.output_item.done":
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") != "function_call":
                return []
            item_id = item.get("id")
            arguments = item.get("arguments") if isinstance(item.get("arguments"), str) else ""
            if not isinstance(item_id, str):
                return []
            if item_id not in self.tool_indexes:
                index = self.tool_count
                self.tool_count += 1
                self.tool_indexes[item_id] = index
                self.tool_arguments[item_id] = arguments
                self.tool_deltas.add(item_id)
                call_id = item.get("call_id") or item_id
                name = item.get("name") if isinstance(item.get("name"), str) else ""
                return self._ensure_started() + [self._chunk({
                    "tool_calls": [{
                        "index": index, "id": str(call_id), "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }]
                })]
            if item_id not in self.tool_deltas and arguments:
                self.tool_deltas.add(item_id)
                self.tool_arguments[item_id] = arguments
                return [self._chunk({
                    "tool_calls": [{
                        "index": self.tool_indexes[item_id],
                        "function": {"arguments": arguments},
                    }]
                })]
            return []
        if kind in ("response.completed", "response.incomplete"):
            response = event.get("response")
            response = response if isinstance(response, dict) else {}
            usage = _usage(response)
            status = response.get("status")
            details = response.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else None
            chunks: list[bytes] = []
            if not self.text_emitted:
                full_text = _output_text(response)
                if full_text:
                    self.text_emitted = True
                    chunks.append(self._chunk({"content": full_text}))
            if not self.refusal_emitted:
                refusal_text = _output_refusal(response)
                if refusal_text:
                    self.refusal = True
                    self.refusal_emitted = True
                    chunks.append(self._chunk({"refusal": refusal_text}))
            if self.tool_count == 0:
                for call in _output_tool_calls(response):
                    index = self.tool_count
                    self.tool_count += 1
                    chunks.append(self._chunk({
                        "tool_calls": [{
                            "index": index, "id": call["id"], "type": "function",
                            "function": call["function"],
                        }]
                    }))
            if reason == "content_filter" or (self.refusal and not self.tool_count):
                finish = "content_filter"
            elif status == "incomplete" or reason == "max_output_tokens":
                finish = "length"
            elif self.tool_count:
                finish = "tool_calls"
            else:
                finish = "stop"
            for item_id, text in self.tool_arguments.items():
                if item_id in self.tool_deltas or not text:
                    continue
                index = self.tool_indexes.get(item_id)
                if index is None:
                    continue
                self.tool_deltas.add(item_id)
                chunks.append(self._chunk({
                    "tool_calls": [{
                        "index": index,
                        "function": {"arguments": text},
                    }]
                }))
            self.finished = True
            return self._ensure_started() + chunks + [
                self._chunk({}, finish=finish, usage=usage),
                b"data: [DONE]\n\n",
            ]
        if kind in ("response.failed", "error"):
            message = event.get("message")
            if not isinstance(message, str):
                response = event.get("response")
                if isinstance(response, dict) and isinstance(response.get("error"), dict):
                    message = response["error"].get("message")
            payload = {
                "error": {
                    "message": message if isinstance(message, str) else "Upstream Responses error",
                    "type": "upstream_error",
                }
            }
            self.finished = True
            return [f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode(),
                    b"data: [DONE]\n\n"]
        return []

    def abort(self, message: str) -> list[bytes]:
        """Завершить поток ошибкой, не выдавая пустой успешный ответ."""
        if self.finished:
            return []
        self.finished = True
        payload = {"error": {"message": message, "type": "upstream_error"}}
        return [
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode(),
            b"data: [DONE]\n\n",
        ]

    def finish(self) -> list[bytes]:
        if self.finished:
            return []
        return self.abort("Upstream stream ended without response.completed")


def parse_sse_data(raw: bytes) -> dict[str, Any] | None:
    """Разобрать одну строку SSE в событие Responses."""
    line = raw.strip()
    if not line.startswith(b"data:"):
        return None
    data = line[5:].strip()
    if not data or data == b"[DONE]":
        return None
    try:
        event = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    return event if isinstance(event, dict) else None
