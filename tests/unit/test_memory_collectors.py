"""Unit tests for memory log collectors and daily collection."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_workshop.memory import MemoryError
from agent_workshop.memory.collectors import (
    ClaudeCollector,
    CodexCollector,
    DialogueTurn,
    GenericJsonlCollector,
    collect_daily_memory,
    get_collector,
    list_collectors,
)
from agent_workshop.memory.collectors.base import strip_system_wrappers


class MemoryCollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.source = self.root / "session.jsonl"
        self.daily_file = self.root / "30-daily" / "2025-11-12.md"

    def write_log(self, *records: object) -> None:
        text = "\n".join(json.dumps(record) for record in records)
        self.source.write_text(text + "\n", encoding="utf-8")

    def collect(self, **options):
        return collect_daily_memory(
            memory_root=self.root,
            source=self.source,
            collector_name="generic",
            date_str="2025-11-12",
            **options,
        )

    def test_strip_system_wrappers(self) -> None:
        text = (
            "start\r\n<SYSTEM-REMINDER>first <system-reminder>nested</system-reminder>"
            " last</system-reminder>\r\n<system_message>second</SYSTEM_MESSAGE>\r\n"
            "<ENVIRONMENT_CONTEXT>third</environment_context>\r\n"
            "<INSTRUCTIONS>fourth</instructions>\r\n<user_rules>fifth</user_rules>\r\n"
            " \r\nend\r\n<user_rules>unpaired"
        )
        self.assertEqual(strip_system_wrappers(text), "start\n\nend\n<user_rules>unpaired")

    def test_turn_hash(self) -> None:
        turn = DialogueTurn("generic", "s1", "2025-11-12T08:00:00Z", None, " question ", "answer\n")
        digest = turn.turn_hash()
        self.assertRegex(digest, r"^[0-9a-f]{16}$")
        self.assertEqual(digest, replace(turn, timestamp_utc="", user_text="question").turn_hash())
        for change in (
            {"source_agent": "claude"},
            {"session_id": "s2"},
            {"assistant_text": "different answer"},
            {"user_text": "different question"},
        ):
            self.assertNotEqual(digest, replace(turn, **change).turn_hash())

    def test_generic_pairs_and_discovery(self) -> None:
        self.write_log(
            {"session_id": "a", "user": "Q1", "assistant": "A1"},
            {"session_id": "a", "user_text": "Q2", "assistant_text": "A2"},
            {"session_id": "b", "role": "user", "text": "Q3", "timestamp_utc": "2025-11-12"},
            {"session_id": "c", "role": "assistant", "text": "Unpaired"},
            {"session_id": "b", "role": "assistant", "content": "A3"},
            [],
        )
        with self.source.open("a", encoding="utf-8") as handle:
            handle.write("{invalid\n")
        (self.root / "ignored.txt").touch()
        collector = get_collector("generic")
        self.assertIsInstance(collector, GenericJsonlCollector)
        self.assertEqual(list_collectors(), ("claude", "codex", "generic"))
        self.assertEqual(collector.discover_files(self.root), [self.source])
        self.assertEqual(collector.discover_files(self.source), [self.source])
        turns = collector.parse_file(self.source)
        self.assertEqual(
            [(turn.session_id, turn.user_text, turn.assistant_text) for turn in turns],
            [("a", "Q1", "A1"), ("a", "Q2", "A2"), ("b", "Q3", "A3")],
        )
        self.assertEqual(turns[-1].timestamp_utc, "2025-11-12")

    def test_codex_event_and_response_items(self) -> None:
        def rollout(kind: str, **payload: object) -> dict[str, object]:
            return {"timestamp": "2025-11-12T08:00:00Z", "type": kind, "payload": payload}

        workspace = str(self.root / "project")
        self.write_log(
            rollout("session_meta", id="codex-session", cwd=workspace),
            rollout("event_msg", type="user_message", message="First question"),
            rollout("event_msg", type="agent_message", message="First answer"),
            rollout("response_item", role="assistant", content="First answer"),
            rollout(
                "response_item",
                role="user",
                content=[{"type": "input_text", "text": "Second question"}],
            ),
            rollout("response_item", role="user", content="<INSTRUCTIONS>context</INSTRUCTIONS>"),
            rollout(
                "response_item",
                role="assistant",
                content=[
                    {"type": "output_text", "text": "Second answer"},
                    {"type": "tool_use", "text": "Ignored"},
                    {"type": "text", "text": "More detail"},
                ],
            ),
        )
        turns = CodexCollector().parse_file(self.source)
        self.assertEqual(len(turns), 2)
        self.assertEqual(
            turns[0],
            DialogueTurn(
                "codex", "codex-session", "2025-11-12T08:00:00Z", workspace,
                "First question", "First answer",
            ),
        )
        self.assertEqual(turns[1].user_text, "Second question")
        self.assertEqual(turns[1].assistant_text, "Second answer\nMore detail")

    def test_claude_text_and_tool_blocks(self) -> None:
        identity = {"sessionId": "claude-session", "cwd": str(self.root / "project")}
        self.write_log(
            {
                **identity,
                "type": "user",
                "timestamp": "2025-11-12T08:00:00Z",
                "message": {"content": [{"type": "text", "text": "Question"}]},
            },
            {
                **identity,
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "text": "Ignored"}]},
            },
            {**identity, "type": "assistant", "message": {"content": "Answer"}},
        )
        self.assertEqual(
            ClaudeCollector().parse_file(self.source),
            [DialogueTurn(
                "claude", "claude-session", "2025-11-12T08:00:00Z", identity["cwd"],
                "Question", "Answer",
            )],
        )

    def test_dry_run_and_idempotent_deduplication(self) -> None:
        self.write_log(
            {"session_id": "s1", "user": "Question", "assistant": "Answer"},
            {
                "session_id": "s1",
                "user": "<user_rules>Hidden rules</user_rules> Question ",
                "assistant": "Answer",
            },
            {"session_id": "s1", "user": "<user_rules>only context</user_rules>", "assistant": "Ack"},
        )
        preview = self.collect(dry_run=True)
        self.assertEqual((preview["parsed_turns"], preview["added_turns"]), (3, 1))
        self.assertEqual(preview["skipped_duplicates"], 1)
        self.assertFalse(self.daily_file.parent.exists())

        first = self.collect()
        self.assertEqual((first["added_turns"], first["skipped_duplicates"]), (1, 1))
        content = self.daily_file.read_text(encoding="utf-8")
        turn = DialogueTurn("generic", "s1", "", None, "Question", "Answer")
        self.assertIn(f"<!-- turn-hash: generic:s1:{turn.turn_hash()} -->", content)
        self.assertNotIn("Hidden rules", content)
        self.assertNotIn("only context", content)

        second = self.collect()
        self.assertEqual((second["added_turns"], second["skipped_duplicates"]), (0, 2))
        self.assertEqual(self.daily_file.read_text(encoding="utf-8"), content)

    def test_redact_mode(self) -> None:
        token = "ghp_" + ("A1b2" * 6)
        custom_value = "fixture-" + ("M5n6" * 3)
        self.write_log({"user": f"Use {token}", "assistant": f"Found {custom_value}"})
        summary = self.collect(extra_patterns=(r"fixture-[A-Za-z0-9]{12}",))
        self.assertEqual((summary["added_turns"], summary["blocked_turns"]), (1, 0))
        result = self.daily_file.read_text(encoding="utf-8")
        self.assertIn("[REDACTED:github_token]", result)
        self.assertIn("[REDACTED:custom_pattern_0]", result)
        for value in (token, custom_value):
            self.assertNotIn(value, result)
            self.assertNotIn(value, json.dumps(summary))

    def test_block_mode_and_safe_findings(self) -> None:
        token = "ghp_" + ("C3d4" * 6)
        self.write_log(
            {"user": f"Use {token}", "assistant": "Found"},
            {"user": "Safe question", "assistant": "Safe response"},
        )
        summary = self.collect(mode="block")
        self.assertEqual((summary["added_turns"], summary["blocked_turns"]), (1, 1))
        self.assertEqual([item["rule"] for item in summary["findings"]], ["github_token"])
        self.assertNotIn(token, json.dumps(summary))
        result = self.daily_file.read_text(encoding="utf-8")
        self.assertNotIn(token, result)
        self.assertIn("Safe response", result)

    def test_redact_mode_rechecks_formatted_metadata(self) -> None:
        token = "ghp_" + ("E5f6" * 6)
        self.write_log({"session_id": token, "user": "Question", "assistant": "Answer"})
        summary = self.collect()
        self.assertEqual((summary["added_turns"], summary["blocked_turns"]), (0, 1))
        self.assertNotIn(token, json.dumps(summary))
        self.assertFalse(self.daily_file.exists())

    def test_invalid_regex_fails_closed(self) -> None:
        self.write_log({"user": "Question", "assistant": "Answer"})
        with self.assertRaisesRegex(MemoryError, "Invalid custom secret-guard regex"):
            self.collect(extra_patterns=("[",))
        summary = self.collect(mode="block", extra_patterns=("[",))
        self.assertEqual((summary["added_turns"], summary["blocked_turns"]), (0, 1))
        self.assertEqual(summary["findings"][0]["rule"], "scan_error")
        self.assertFalse(self.daily_file.exists())


if __name__ == "__main__":
    unittest.main()
