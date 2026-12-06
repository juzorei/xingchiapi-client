from __future__ import annotations

import json
import unittest

from xingchi_chat_bridge import (
    BridgeError,
    StreamTranslator,
    chat_to_responses,
    parse_sse_data,
    responses_to_chat,
)


def events(payload: bytes) -> list[dict]:
    result = []
    for line in payload.decode("utf-8").splitlines():
        if line.startswith("data: ") and "[DONE]" not in line:
            result.append(json.loads(line[5:].strip()))
    return result


class ChatToResponsesTests(unittest.TestCase):
    def test_maps_messages_tools_and_limits(self) -> None:
        body = chat_to_responses({
            "model": "gpt-6.1-sol",
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                }]},
                {"role": "tool", "tool_call_id": "call_1", "content": "42"},
            ],
            "max_tokens": 32,
            "temperature": 0.2,
            "stream": True,
            "tools": [{
                "type": "function",
                "function": {
                    "name": "lookup", "description": "Lookup",
                    "parameters": {"type": "object"}, "strict": True,
                },
            }],
            "tool_choice": {"type": "function", "function": {"name": "lookup"}},
            "response_format": {"type": "json_object"},
            "reasoning_effort": "high",
        })

        self.assertEqual(body["model"], "gpt-6.1-sol")
        self.assertTrue(body["stream"])
        self.assertEqual(body["instructions"], "be brief")
        self.assertEqual(body["max_output_tokens"], 32)
        self.assertEqual(body["temperature"], 0.2)
        self.assertEqual(body["reasoning"], {"effort": "high"})
        self.assertEqual(body["text"], {"format": {"type": "json_object"}})
        self.assertEqual(body["tool_choice"], {"type": "function", "name": "lookup"})
        self.assertEqual(body["tools"], [{
            "type": "function", "name": "lookup", "description": "Lookup",
            "parameters": {"type": "object"}, "strict": True,
        }])
        self.assertEqual(body["input"], [
            {"role": "user", "content": "hi"},
            {"type": "function_call", "call_id": "call_1", "name": "lookup",
             "arguments": '{"q":"x"}'},
            {"type": "function_call_output", "call_id": "call_1", "output": "42"},
        ])

    def test_rejects_missing_messages_and_unsupported_tools(self) -> None:
        with self.assertRaises(BridgeError):
            chat_to_responses({"model": "m", "messages": []})
        with self.assertRaises(BridgeError):
            chat_to_responses({"model": "m"})
        with self.assertRaises(BridgeError):
            chat_to_responses({
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "web_search"}],
            })

    def test_image_content_becomes_input_image(self) -> None:
        body = chat_to_responses({
            "model": "m",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ]}],
        })
        self.assertEqual(body["input"], [{
            "role": "user",
            "content": [
                {"type": "input_text", "text": "look"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAA"},
            ],
        }])

    def test_file_content_and_unknown_parts_do_not_400(self) -> None:
        body = chat_to_responses({
            "model": "m",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "file"},
                {"type": "file", "file_data": "QUJD", "filename": "a.txt"},
                {"type": "audio", "data": "zzz"},
            ]}],
        })
        content = body["input"][0]["content"]
        self.assertIn({"type": "input_file", "filename": "a.txt", "file_data": "QUJD"}, content)
        self.assertEqual(
            [part["type"] for part in content], ["input_text", "input_file"]
        )
        with self.assertRaises(BridgeError):
            chat_to_responses({
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 0,
            })
        with self.assertRaises(BridgeError):
            chat_to_responses({
                "model": "m",
                "messages": [{
                    "role": "assistant", "content": None,
                    "tool_calls": [{"type": "function",
                                    "function": {"name": "lookup", "arguments": "{}"}}],
                }],
            })

    def test_max_completion_tokens_null_falls_back(self) -> None:
        body = chat_to_responses({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": None,
            "max_tokens": 16,
        })
        self.assertEqual(body["max_output_tokens"], 16)

    def test_json_schema_description_is_kept(self) -> None:
        body = chat_to_responses({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "answer", "description": "Answer",
                    "schema": {"type": "object"},
                    "strict": True,
                },
            },
        })
        self.assertEqual(body["text"], {"format": {
            "type": "json_schema", "name": "answer",
            "schema": {"type": "object"}, "description": "Answer",
            "strict": True,
        }})

    def test_empty_tools_are_skipped(self) -> None:
        body = chat_to_responses({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        })
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)
        with self.assertRaises(BridgeError):
            chat_to_responses({
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": "auto",
            })


class ResponsesToChatTests(unittest.TestCase):
    def test_text_usage_and_length(self) -> None:
        result = responses_to_chat({
            "id": "resp_1", "created_at": 1700000000, "model": "gpt-6.1-sol",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "hel"}],
            }, {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "lo"}],
            }],
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        }, model="fallback")

        self.assertEqual(result["object"], "chat.completion")
        self.assertEqual(result["id"], "resp_1")
        self.assertEqual(result["created"], 1700000000)
        self.assertEqual(result["model"], "gpt-6.1-sol")
        choice = result["choices"][0]
        self.assertEqual(choice["message"], {"role": "assistant", "content": "hello"})
        self.assertEqual(choice["finish_reason"], "length")
        self.assertEqual(result["usage"], {
            "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
        })

    def test_failed_response_is_rejected(self) -> None:
        with self.assertRaises(BridgeError):
            responses_to_chat({
                "id": "resp_failed", "status": "failed",
                "error": {"message": "boom"},
            }, model="m")

    def test_content_filter_finish_reason(self) -> None:
        result = responses_to_chat({
            "id": "resp_3", "status": "incomplete",
            "incomplete_details": {"reason": "content_filter"},
            "output": [],
        }, model="m")
        self.assertEqual(result["choices"][0]["finish_reason"], "content_filter")

    def test_tool_calls(self) -> None:
        result = responses_to_chat({
            "id": "resp_2",
            "status": "completed",
            "output": [{
                "type": "function_call", "call_id": "call_1",
                "name": "lookup", "arguments": '{"q":1}',
            }],
        }, model="gpt-6.1-sol")

        choice = result["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(choice["message"]["tool_calls"], [{
            "id": "call_1", "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":1}'},
        }])
        self.assertNotIn("usage", result)


class StreamTranslatorTests(unittest.TestCase):
    def test_text_stream(self) -> None:
        translator = StreamTranslator("gpt-6.1-sol")
        output = b""
        output += b"".join(translator.feed({
            "type": "response.created",
            "response": {"id": "resp_1", "model": "gpt-6.1-sol",
                         "created_at": 1700000000},
        }))
        output += b"".join(translator.feed({
            "type": "response.output_text.delta", "delta": "he",
        }))
        output += b"".join(translator.feed({
            "type": "response.output_text.delta", "delta": "llo",
        }))
        output += b"".join(translator.feed({
            "type": "response.completed",
            "response": {"status": "completed", "usage": {
                "input_tokens": 5, "output_tokens": 2, "total_tokens": 7,
            }},
        }))
        self.assertEqual(translator.finish(), [])
        payloads = events(output)
        self.assertEqual(payloads[0]["choices"][0]["delta"]["role"], "assistant")
        content = "".join(
            item["choices"][0]["delta"].get("content", "") for item in payloads
        )
        self.assertEqual(content, "hello")
        self.assertEqual(payloads[-1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(payloads[-1]["usage"]["total_tokens"], 7)
        self.assertTrue(output.endswith(b"data: [DONE]\n\n"))

    def test_tool_call_stream(self) -> None:
        translator = StreamTranslator("gpt-6.1-sol")
        output = b""
        for event in (
            {"type": "response.created", "response": {"id": "resp_1"}},
            {"type": "response.output_item.added", "item": {
                "type": "function_call", "id": "fc_1", "call_id": "call_1",
                "name": "lookup",
            }},
            {"type": "response.function_call_arguments.delta",
             "item_id": "fc_1", "delta": '{"q":'},
            {"type": "response.function_call_arguments.delta",
             "item_id": "fc_1", "delta": '"x"}'},
            {"type": "response.completed", "response": {"status": "completed"}},
        ):
            output += b"".join(translator.feed(event))
        payloads = events(output)
        tool_chunks = [
            item for item in payloads
            if item["choices"][0]["delta"].get("tool_calls")
        ]
        self.assertEqual(tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["id"],
                         "call_1")
        self.assertEqual(
            "".join(
                chunk["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
                for chunk in tool_chunks
            ),
            '{"q":"x"}',
        )
        self.assertEqual(payloads[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_text_done_fallback_without_deltas(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.output_text.done", "text": "hello",
        }))
        output += b"".join(translator.feed({
            "type": "response.completed", "response": {"status": "completed"},
        }))
        payloads = events(output)
        content = "".join(
            item["choices"][0]["delta"].get("content", "") for item in payloads
        )
        self.assertEqual(content, "hello")

    def test_tool_arguments_in_added_without_deltas(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.output_item.added", "item": {
                "type": "function_call", "id": "fc_1", "call_id": "call_1",
                "name": "lookup", "arguments": '{"q":"x"}',
            },
        }))
        output += b"".join(translator.feed({
            "type": "response.completed", "response": {"status": "completed"},
        }))
        payloads = events(output)
        arguments = "".join(
            chunk["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
            for chunk in payloads
            if chunk["choices"][0]["delta"].get("tool_calls")
        )
        self.assertEqual(arguments, '{"q":"x"}')

    def test_completed_carries_full_text_without_deltas(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [{
                    "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "hello"}],
                }],
            },
        }))
        payloads = events(output)
        content = "".join(
            item["choices"][0]["delta"].get("content", "") for item in payloads
        )
        self.assertEqual(content, "hello")

    def test_output_item_done_without_added_emits_arguments_once(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.output_item.done", "item": {
                "type": "function_call", "id": "fc_1", "call_id": "call_1",
                "name": "lookup", "arguments": '{"q":1}',
            },
        }))
        output += b"".join(translator.feed({
            "type": "response.completed", "response": {"status": "completed"},
        }))
        payloads = events(output)
        arguments = "".join(
            chunk["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
            for chunk in payloads
            if chunk["choices"][0]["delta"].get("tool_calls")
        )
        self.assertEqual(arguments, '{"q":1}')

    def test_failure_event_ends_stream(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.failed",
            "response": {"error": {"message": "boom"}},
        }))
        self.assertIn(b'"message": "boom"', output)
        self.assertTrue(output.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(translator.finish(), [])

    def test_missing_completed_event_aborts(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.finish())
        self.assertIn(b'"type": "upstream_error"', output)
        self.assertIn(b"response.completed", output)
        self.assertTrue(output.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(translator.finish(), [])

    def test_content_filter_finish_reason_in_stream(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "content_filter"},
            },
        }))
        payloads = events(output)
        self.assertEqual(
            payloads[-1]["choices"][0]["finish_reason"], "content_filter"
        )

    def test_completed_tool_call_without_events(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [{
                    "type": "function_call", "call_id": "call_1",
                    "name": "lookup", "arguments": '{"q":"x"}',
                }],
            },
        }))
        payloads = events(output)
        tool_chunks = [
            item for item in payloads
            if item["choices"][0]["delta"].get("tool_calls")
        ]
        self.assertEqual(tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["id"],
                         "call_1")
        self.assertEqual(
            tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"],
            '{"q":"x"}',
        )
        self.assertEqual(payloads[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_refusal_nonstream(self) -> None:
        result = responses_to_chat({
            "id": "resp_r", "status": "completed",
            "output": [{
                "type": "message", "role": "assistant",
                "content": [{"type": "refusal", "refusal": "no"}],
            }],
        }, model="m")
        choice = result["choices"][0]
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(choice["message"]["refusal"], "no")
        self.assertEqual(choice["finish_reason"], "content_filter")

    def test_refusal_stream(self) -> None:
        translator = StreamTranslator("m")
        output = b"".join(translator.feed({
            "type": "response.refusal.delta", "delta": "no",
        }))
        output += b"".join(translator.feed({
            "type": "response.completed", "response": {"status": "completed"},
        }))
        payloads = events(output)
        refusals = [
            item["choices"][0]["delta"]["refusal"]
            for item in payloads
            if "refusal" in item["choices"][0]["delta"]
        ]
        self.assertEqual(refusals, ["no"])
        self.assertEqual(payloads[-1]["choices"][0]["finish_reason"], "content_filter")


class ParseSseTests(unittest.TestCase):
    def test_parses_only_data_json(self) -> None:
        self.assertEqual(
            parse_sse_data(b'data: {"type":"response.created"}'),
            {"type": "response.created"},
        )
        self.assertIsNone(parse_sse_data(b"event: response.created"))
        self.assertIsNone(parse_sse_data(b"data: [DONE]"))
        self.assertIsNone(parse_sse_data(b"data: {bad"))
        self.assertIsNone(parse_sse_data(b"data: [1,2,3]"))


if __name__ == "__main__":
    unittest.main()
