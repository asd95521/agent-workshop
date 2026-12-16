"""Unit tests for agent_workshop.cli."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_workshop import __version__
from agent_workshop.cli import build_parser, main
from agent_workshop.roles import create_role


class CliTests(unittest.TestCase):
    def test_version_flag(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as ctx:
                main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(__version__, stdout.getvalue())

    def test_guard_clean_and_dirty_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "hello.py").write_text("print('ok')\n", encoding="utf-8")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = main(["guard", str(root), "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["clean"])
            self.assertEqual(payload["scanned_files"], 1)

            secret_val = "sk-" + "proj-" + ("Z9y8X7w6" * 3)
            (root / "leak.txt").write_text(f"token={secret_val}\n", encoding="utf-8")

            stdout2 = io.StringIO()
            stderr2 = io.StringIO()
            with redirect_stdout(stdout2), redirect_stderr(stderr2):
                rc2 = main(["memory", "guard", str(root), "--json"])
            self.assertEqual(rc2, 2)
            payload2 = json.loads(stdout2.getvalue())
            self.assertFalse(payload2["clean"])
            self.assertNotIn(secret_val, stdout2.getvalue())


class RoleCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.project = root / "project"
        self.state = root / "state"
        self.common = ["--project", str(self.project), "--user-dir", str(root / "user")]
        self.identity = ["--client", "codex", "--session", "chat-1"]
        self.lesson = ["learn", "editor", "--trigger", "Tables", "--rule", "Align columns",
                       "--reason", "Readability"]
        create_role("editor", project_root=self.project)

    def invoke(self, *args: str, group: str = "role", expected: int = 0, as_json: bool = True):
        command = [group, *self.common, "--state-dir", str(self.state), *args]
        if as_json:
            command.append("--json")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(command)
        self.assertEqual(code, expected, out.getvalue() + err.getvalue())
        self.assertEqual(err.getvalue(), "")
        if not as_json:
            return out.getvalue()
        result = json.loads(out.getvalue())
        if expected:
            self.assertTrue(result["error"])
        return result

    def test_learn_replay_topic_recall_record_hits_and_both_undo_forms(self) -> None:
        args = [*self.lesson, "--tier", "topic", "--tag", "style", "--tag", "format",
                "--scope", "reports", "--idempotency-key", "first", "--session-id", "chat-1"]
        first = self.invoke(*args)
        self.assertEqual(first["lesson_id"], "L001")
        self.assertFalse(first["deduplicated"])
        self.assertTrue(self.invoke(*args)["deduplicated"])
        self.assertEqual(self.invoke("recall", "editor")["entries"], [])
        recalled = self.invoke("recall", "editor", "--query", "Tables", "--topic-limit", "1")
        entry, = recalled["entries"]
        self.assertEqual(entry["tags"], ["style", "format"])
        self.assertEqual((entry["tier"], entry["scope"]), ("topic", "reports"))
        self.assertFalse(list(self.state.rglob("lesson_hits.json")))
        self.assertEqual(self.invoke("recall", "editor", "--tag", "other", "--tag", "format",
                                     "--record-hits")["entries"], [entry])
        hits, = self.state.glob("roles/*/lesson_hits.json")
        self.assertEqual(json.loads(hits.read_text(encoding="utf-8")), {"L001": 1})
        self.assertIn("topic_limit", self.invoke(
            "recall", "editor", "--topic-limit", "-1", expected=1,
        )["error"])
        self.invoke("undo", "editor", "--session-id", "wrong", expected=1)
        self.assertTrue(self.invoke("undo", "editor", "--session-id", "chat-1")["undone"])
        second = self.invoke(*self.lesson)
        self.assertEqual(second["tier"], "core")
        self.assertEqual(self.invoke("undo", "editor", second["lesson_id"])["lesson_id"], "L002")
        self.assertEqual(self.invoke("recall", "editor")["entries"], [])

    def test_consolidate_preview_apply_and_guarded_rollback(self) -> None:
        self.invoke(*self.lesson)
        second = self.invoke(*self.lesson)
        command = ["consolidate", "editor"]
        preview = self.invoke(*command)
        self.assertEqual(preview["source_hash"], second["file_hash"])
        self.assertEqual((preview["before_count"], preview["after_count"]), (2, 1))
        self.assertEqual(len(self.invoke("recall", "editor")["entries"]), 2)
        apply = [*command, "--apply", "--expected-source-hash", preview["source_hash"]]
        self.invoke(*apply, expected=1)
        self.invoke(*apply, "--expected-plan-hash", "stale", expected=1)
        result = self.invoke(*apply, "--expected-plan-hash", preview["plan_hash"])
        self.assertTrue(result["applied"])
        self.assertEqual(len(self.invoke("recall", "editor")["entries"]), 1)
        latest = self.invoke(*self.lesson, "--tag", "new")
        rollback = [*command, "--rollback", "--snapshot-id", result["snapshot_id"]]
        self.invoke(*rollback, expected=1)
        self.invoke(*rollback, "--expected-current-hash", latest["file_hash"], expected=1)
        restored = self.invoke(*rollback, "--expected-current-hash", latest["file_hash"],
                               "--confirm-overwrite")
        self.assertTrue(restored["restored"])
        self.assertEqual(restored["file_hash"], preview["source_hash"])
        self.assertEqual(len(self.invoke("recall", "editor")["entries"]), 2)

    def test_session_commands_empty_active_live_team_and_deactivated(self) -> None:
        self.assertEqual(self.invoke("active", *self.identity), {"active": False})
        self.assertEqual(self.invoke("active", *self.identity, as_json=False), "active: False\n")
        active = self.invoke("activate", "editor", *self.identity)
        self.assertTrue(active["active"])
        self.assertEqual(active["target_type"], "role")
        self.assertTrue((self.state / "sessions" / f"{active['session_key']}.json").is_file())
        other = self.state.parent / "separate"
        self.assertEqual(self.invoke("active", *self.identity, "--state-dir", str(other)),
                         {"active": False})
        self.invoke(*self.lesson)
        current = self.invoke("active", *self.identity)
        self.assertEqual(current["members_context"][0]["lesson_ids"], ["L001"])
        self.invoke("create", "panel", "--members", "editor", group="team")
        team = self.invoke("activate", "panel", "--team", *self.identity)
        self.assertEqual(team["target_type"], "team")
        self.assertEqual(team["members"], ["editor"])
        self.assertIn("team_md", team)
        self.assertEqual(self.invoke("active", *self.identity), team)
        stopped = self.invoke("deactivate", *self.identity)
        self.assertEqual(stopped, {"active": False, "deactivated": True,
                                   "session_key": active["session_key"]})
        self.assertEqual(self.invoke("active", *self.identity), {"active": False})
        self.assertFalse(self.invoke("deactivate", *self.identity)["deactivated"])
        self.invoke("active", "--client", "codex", "--session", "", expected=1)

    def test_team_run_uses_state_override_and_learning_obeys_config(self) -> None:
        config = self.project / ".agent-workshop.toml"
        config.write_text('[secret_guard]\nextra_patterns = ["Align columns"]\n', encoding="utf-8")
        self.assertIn("custom_pattern_0", self.invoke(*self.lesson, expected=1)["error"])
        with patch("agent_workshop.roles.cli_cmd.run_team", return_value={}) as run:
            self.invoke("run", "panel", group="team")
        self.assertEqual(run.call_args.kwargs["config"].state_dir, self.state)

    def test_invalid_cli_syntax_exits_two(self) -> None:
        for args in (["active", "--client", "codex"], ["deactivate", "--session", "chat-1"],
                     ["activate", "editor"], ["consolidate", "editor", "--apply", "--rollback"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main(["role", *args])
                self.assertEqual(error.exception.code, 2)

    def test_unknown_role_command_never_falls_through_to_distill(self) -> None:
        parsed = build_parser().parse_args(["role", "distill", "editor", *self.common, "--json"])
        out = io.StringIO()
        self.assertEqual(parsed.role_command, "distill")
        parsed.role_command = "unsupported"
        with patch("agent_workshop.roles.cli_cmd.distill_lessons", return_value={}) as distill:
            with redirect_stdout(out):
                code = parsed.handler(parsed)
        distill.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("unsupported", json.loads(out.getvalue())["error"])


if __name__ == "__main__":
    unittest.main()
