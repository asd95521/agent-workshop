"""Application-level checks for the offline token fixture and regression guard."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "token_budget.py"
spec = importlib.util.spec_from_file_location("token_budget", SCRIPT)
budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget)


class TokenBudgetTests(unittest.TestCase):
    def test_offline_fixture_checks_content_and_bytes_without_a_tokenizer(self):
        with tempfile.TemporaryDirectory() as temp:
            outside = Path(temp) / "outside"
            outside.mkdir()
            env = dict(os.environ, AGENT_WORKSHOP_USER_AGENTS_DIR=str(outside),
                       AGENT_WORKSHOP_CODEX_SKILLS_DIR=str(outside))
            run = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT), "--json", "--check"],
                cwd=temp, env=env, capture_output=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual(report["violations"], [])
            self.assertEqual(report["encoding"], "o200k_base")
            self.assertEqual(list(outside.iterdir()), [])
            self.assertNotIn("unread-index-body", run.stdout)
            self.assertNotIn("检查适用版本", run.stdout)
            self.assertNotIn(Path(temp).name, run.stdout)
        rows = report["measurements"]
        self.assertEqual(len(rows), 12)
        for row in rows.values():
            self.assertNotIn("tokens", row)
            self.assertGreater(row["bytes"], 0)
            self.assertGreater(row["reference_tokens"], 0)
        self.assertLess(rows["reference"]["bytes"], rows["full"]["bytes"])
        self.assertLess(rows["team"]["bytes"], rows["full"]["bytes"])
        self.assertNotEqual(report["content_sha256"]["team"], report["content_sha256"]["full"])

    def test_smaller_payload_cannot_hide_a_lost_instruction(self):
        measured = {"measurements": {"role": {"bytes": 8, "tokens": 2, "text_sha256": "text"}},
                    "content_sha256": {"role": "changed"}}
        limits = {"role": {"bytes": 10, "tokens": 4, "content_sha256": "original", "text_sha256": "text"}}
        self.assertEqual(budget.evaluate(measured, limits), ["role: content changed"])
        self.assertIn("scenario set changed", budget.evaluate(measured, {}))
        measured["content_sha256"]["role"] = "original"
        with patch.dict(measured["measurements"]["role"], {"text_sha256": "different"}):
            self.assertEqual(budget.evaluate(measured, limits), ["role: serialized text changed"])
        for unit, value in (("bytes", 11), ("tokens", 5)):
            with self.subTest(unit=unit), patch.dict(measured["measurements"]["role"], {unit: value}):
                self.assertEqual(budget.evaluate(measured, limits), [f"role: {unit} budget exceeded"])

    def test_missing_tokenizer_never_guesses_a_count(self):
        with patch.dict(sys.modules, {"tiktoken": None}):
            with self.assertRaisesRegex(SystemExit, "local o200k_base"):
                budget.token_counter()

    def test_token_mode_is_explicit_and_a_regression_fails_the_command(self):
        with (
            patch.object(sys, "argv", [str(SCRIPT), "--json", "--check", "--tokens"]),
            patch.object(budget, "token_counter", return_value=lambda _: 99999),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(budget.main(), 1)
        report = json.loads(stdout.getvalue())
        self.assertEqual(len(report["violations"]), 12)
        self.assertTrue(all(issue.endswith("tokens budget exceeded") for issue in report["violations"]))
