from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_history_merge import merge_messages, merge_responses


def responses_items(count: int) -> list[dict]:
    items: list[dict] = [{"role": "developer", "content": "system prompt"}]
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        items.append({"role": role, "content": f"message {index}"})
    return items


def messages(count: int) -> list[dict]:
    result: list[dict] = []
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        result.append({"role": role, "content": [{"type": "text", "text": f"m{index}"}]})
    return result


class MergeResponsesTests(unittest.TestCase):
    def test_short_input_is_untouched(self) -> None:
        body = {"input": responses_items(10), "model": "m"}
        merged, stats = merge_responses(body)
        self.assertIs(merged, body)
        self.assertEqual(stats["collapsed"], 0)

    def test_long_input_collapses_old_items(self) -> None:
        body = {"input": responses_items(120), "previous_response_id": "resp_1"}
        merged, stats = merge_responses(body)
        self.assertLessEqual(len(merged["input"]), 90)
        self.assertGreater(stats["collapsed"], 0)
        self.assertNotIn("previous_response_id", merged)
        first = merged["input"][0]
        self.assertEqual(first["role"], "developer")
        self.assertIn("historical context only", str(merged["input"][1]))

    def test_system_prompt_stays_first(self) -> None:
        body = {"input": responses_items(120)}
        merged, _ = merge_responses(body)
        self.assertEqual(merged["input"][0], {"role": "developer", "content": "system prompt"})

    def test_tool_pairs_are_not_broken(self) -> None:
        items: list[dict] = [{"role": "developer", "content": "sys"}]
        for index in range(70):
            items.append({"role": "user", "content": f"u{index}"})
            items.append({"type": "function_call", "call_id": f"c{index}",
                          "name": "tool", "arguments": "{}"})
            items.append({"type": "function_call_output", "call_id": f"c{index}",
                          "output": f"r{index}"})
        merged, stats = merge_responses({"input": items})
        self.assertGreater(stats["collapsed"], 0)
        recent = [item for item in merged["input"] if isinstance(item, dict)]
        calls = {item.get("call_id") for item in recent if item.get("type") == "function_call"}
        outputs = {item.get("call_id") for item in recent if item.get("type") == "function_call_output"}
        self.assertTrue(outputs <= calls, "output без парного call в recent-блоке")

    def test_boundary_is_stable_between_adjacent_lengths(self) -> None:
        first, first_stats = merge_responses({"input": responses_items(120)})
        second, second_stats = merge_responses({"input": responses_items(121)})
        self.assertEqual(first_stats["collapsed"], second_stats["collapsed"])
        self.assertEqual(
            json.dumps(first["input"][:3], sort_keys=True),
            json.dumps(second["input"][:3], sort_keys=True),
        )

    def test_cache_stride_keeps_boundary_stable(self) -> None:
        first = merge_responses({"input": responses_items(120)})[0]
        second = merge_responses({"input": responses_items(121)})[0]
        collapsed_first = [item for item in first["input"] if item.get("role") != "developer"]
        collapsed_second = [item for item in second["input"] if item.get("role") != "developer"]
        self.assertIn("message 5", str(collapsed_second[0]))
        self.assertIn("message 5", str(collapsed_first[0]))


class MergeMessagesTests(unittest.TestCase):
    def test_long_messages_collapse(self) -> None:
        merged, stats = merge_messages({"messages": messages(120), "model": "claude"})
        self.assertLessEqual(len(merged["messages"]), 90)
        self.assertGreater(stats["collapsed"], 0)

    def test_tool_result_keeps_assistant_call(self) -> None:
        history: list[dict] = []
        for index in range(60):
            history.append({"role": "user", "content": [{"type": "text", "text": f"q{index}"}]})
            history.append({"role": "assistant", "content": [
                {"type": "tool_use", "id": f"t{index}", "name": "tool", "input": {}},
            ]})
            history.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"t{index}", "content": "ok"},
            ]})
        merged, _ = merge_messages({"messages": history})
        ids = {
            part.get("id")
            for message in merged["messages"]
            for part in (message.get("content") or [])
            if isinstance(part, dict) and part.get("type") == "tool_use"
        }
        result_ids = {
            part.get("tool_use_id")
            for message in merged["messages"]
            for part in (message.get("content") or [])
            if isinstance(part, dict) and part.get("type") == "tool_result"
        }
        self.assertTrue(result_ids <= ids)


if __name__ == "__main__":
    unittest.main()
