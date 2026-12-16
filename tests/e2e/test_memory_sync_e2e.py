"""End-to-end tests for memory synchronization and its CLI."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_workshop.cli import main
from agent_workshop.core.paths import PathSecurityError
from agent_workshop.core.secret_guard import scan_file
from agent_workshop.memory import MemoryError
from agent_workshop.memory.sync import parse_sources_conf, sync_memory, verify_sync_manifest


class MemorySyncE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.target = self.root / "target"

    def write(self, path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def sync(self, **options):
        return sync_memory(source_dir=self.source, target_dir=self.target, **options)

    def cli(self, *args: str, status: int = 0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            actual = main(["memory", *args, "--json"])
        self.assertEqual(actual, status, stdout.getvalue() + stderr.getvalue())
        return json.loads(stdout.getvalue())

    def test_whitelist_and_incremental_sha256(self) -> None:
        notes = self.write(self.source / "notes" / "today.md", "first")
        self.write(self.source / "notes" / "ignored.txt", "excluded")
        self.write(self.source / "index.md", "index")
        self.write(self.source / "notes" / ".git" / "HEAD.md", "excluded")
        self.write(self.source / "notes" / "__pycache__" / "cached.md", "excluded")
        self.write(self.source / "notes" / ".sync.lock", "excluded")
        self.write(self.source / "notes" / ".sync-manifest.json", "excluded")
        conf = self.write(self.root / "sources.conf", " # comment\n\n notes\\**\\*.md  \n")
        self.assertEqual(parse_sources_conf(conf), ["notes/**/*.md"])
        options = {"sources_conf": conf, "allow_patterns": ("index.md",)}

        preview = self.sync(**options, dry_run=True)
        self.assertEqual(preview["copied_files"], 2)
        self.assertFalse(self.target.exists())

        initial = self.sync(**options)
        self.assertEqual((initial["copied_files"], initial["skipped_unchanged"]), (2, 0))
        mirror = self.target / "notes" / "today.md"
        self.assertEqual(mirror.read_bytes(), notes.read_bytes())
        manifest = json.loads(Path(initial["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["files"]), {"index.md", "notes/today.md"})
        self.assertEqual(
            manifest["files"]["notes/today.md"],
            {"sha256": hashlib.sha256(notes.read_bytes()).hexdigest(), "size": 5},
        )
        self.assertTrue(manifest["updated_at"])
        self.assertEqual(list((self.target / "notes").iterdir()), [mirror])
        os.utime(mirror, (1_700_000_000, 1_700_000_000))
        first_mtime = mirror.stat().st_mtime_ns

        repeated = self.sync(**options)
        self.assertEqual((repeated["copied_files"], repeated["skipped_unchanged"]), (0, 2))
        self.assertEqual(mirror.stat().st_mtime_ns, first_mtime)
        self.write(notes, "other")
        updated = self.sync(**options)
        self.assertEqual((updated["copied_files"], updated["skipped_unchanged"]), (1, 1))
        self.assertEqual(mirror.read_bytes(), b"other")

    def test_empty_allowlist_and_unsafe_config(self) -> None:
        conf = self.write(self.root / "sources.conf", "# only a comment\n")
        with self.assertRaisesRegex(MemoryError, "non-empty allowlist"):
            self.sync(sources_conf=conf)
        self.write(conf, "../outside.md\n")
        with self.assertRaises(PathSecurityError):
            parse_sources_conf(conf)
        self.assertFalse(self.target.exists())

    def test_delete_requires_opt_in(self) -> None:
        self.write(self.source / "keep.md", "keep")
        extra = self.write(self.target / "extra.md", "stay")
        self.assertEqual(self.sync(allow_patterns=("keep.md",))["deleted_files"], 0)
        self.assertTrue(extra.is_file())
        preview = self.sync(allow_patterns=("keep.md",), allow_delete=True, dry_run=True)
        self.assertEqual(preview["deleted_files"], 1)
        self.assertTrue(extra.is_file())

        result = self.sync(allow_patterns=("keep.md",), allow_delete=True)
        self.assertEqual(result["deleted_files"], 1)
        self.assertFalse(extra.exists())
        self.assertTrue((self.target / ".sync.lock").is_file())
        self.assertTrue(verify_sync_manifest(self.target)["valid"])

    def test_secrets_and_credentials_block_before_target_changes(self) -> None:
        token = "ghp_" + ("G7h8" * 6)
        self.write(self.source / "a-clean.md", "clean")
        self.write(self.source / "b-leak.md", f"Content {token}")
        self.write(self.source / "credentials.json", "{}")
        with self.assertRaises(MemoryError) as context:
            self.sync(allow_patterns=(".",))
        message = str(context.exception)
        self.assertIn("github_token", message)
        self.assertIn("blocked_credential_file", message)
        self.assertNotIn(token, message)
        self.assertFalse(self.target.exists())

        existing = self.write(self.target / "a-clean.md", "original")
        extra = self.write(self.target / "extra.md", "preserve")
        rc = self.cli(
            "sync", "--source", str(self.source), "--target", str(self.target),
            "--allow-path", ".", "--allow-delete", status=2,
        )
        self.assertNotIn(token, json.dumps(rc))
        self.assertEqual(set(self.target.iterdir()), {existing, extra})
        self.assertEqual(existing.read_bytes(), b"original")

    def test_sync_copies_the_content_that_was_scanned(self) -> None:
        token = "ghp_" + ("J9k0" * 6)
        original = self.write(self.source / "notes.md", "clean")

        def scan_and_change(path: Path, **options):
            result = scan_file(path, **options)
            self.write(original, token)
            return result

        with patch("agent_workshop.memory.sync.scan_file", side_effect=scan_and_change):
            self.sync(allow_patterns=("notes.md",))
        self.assertEqual((self.target / "notes.md").read_bytes(), b"clean")

    def test_manifest_detects_changed_missing_and_unsafe_entries(self) -> None:
        self.write(self.source / "changed.md", "before")
        self.write(self.source / "missing.md", "before")
        self.sync(allow_patterns=("*.md",))
        self.assertTrue(verify_sync_manifest(self.target)["valid"])

        self.write(self.target / "changed.md", "after")
        (self.target / "missing.md").unlink()
        report = verify_sync_manifest(self.target)
        self.assertFalse(report["valid"])
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["mismatched"], ["changed.md"])
        self.assertEqual(report["missing"], ["missing.md"])

        manifest = self.target / ".sync-manifest.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["files"]["../outside.md"] = payload["files"]["missing.md"]
        self.write(manifest, json.dumps(payload))
        self.assertTrue(verify_sync_manifest(self.target)["errors"])

    def test_full_memory_cli_json_flow(self) -> None:
        config = self.write(
            self.root / "test.toml",
            "[memory]\nroot = " + json.dumps(str(self.source)) + "\n",
        )
        use_config = ("--config", str(config))
        preview = self.cli("init", *use_config, "--dry-run", "--lang", "zh")
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["lang"], "zh")
        self.assertFalse((self.source / "00-index.md").exists())
        initialized = self.cli("init", *use_config)
        self.assertEqual(Path(initialized["memory_root"]), self.source.resolve())

        self.write(self.source / "50-projects" / "demo.md", "# Demo\n\nProject status.\n")
        route = self.cli("route", *use_config, "--project", "demo", "--query", "status")
        self.assertEqual(route["matched_cards"][0]["rel_path"], "50-projects/demo.md")
        self.assertTrue(self.cli("lint", *use_config, "--strict")["clean"])

        source_log = self.write(
            self.root / "session.jsonl",
            json.dumps({"session_id": "demo", "user": "What changed?", "assistant": "Fixed lint."}),
        )
        collected = self.cli(
            "collect", *use_config, "--source", str(source_log), "--collector", "generic",
            "--date", "2025-11-12",
        )
        self.assertEqual(collected["added_turns"], 1)
        self.assertTrue(Path(collected["daily_file"]).is_file())

        sync_args = ("--source", str(self.source), "--target", str(self.target), *use_config)
        result = self.cli("sync", *sync_args, "--allow-path", "00-index.md",
                          "--allow-path", "30-daily/")
        self.assertEqual(result["copied_files"], 2)
        self.assertTrue(self.cli("sync", *sync_args, "--verify-only")["valid"])
        self.write(self.target / "00-index.md", "tampered")
        self.assertFalse(self.cli("sync", *sync_args, "--verify-only", status=2)["valid"])

        self.write(self.source / "50-projects" / "demo.md", "# Demo\n\n[Missing](missing.md)\n")
        self.assertFalse(self.cli("lint", *use_config, "--strict", status=2)["clean"])

    def test_guard_merges_config_and_repeated_cli_patterns(self) -> None:
        config = self.write(
            self.root / "guard.toml",
            '[secret_guard]\nextra_patterns = ["policy-[0-9]{4}"]\n',
        )
        values = ("policy-" + "1234", "local-" + "5678", "extra-" + "9012")
        notes = self.write(self.source / "notes.md", " ".join(values))
        result = self.cli(
            "guard", str(notes), "--config", str(config),
            "--extra-pattern", r"local-[0-9]{4}", "--extra-pattern", r"extra-[0-9]{4}", status=2,
        )
        self.assertEqual(
            {finding["rule"] for finding in result["findings"]},
            {"custom_pattern_0", "custom_pattern_1", "custom_pattern_2"},
        )
        for value in values:
            self.assertNotIn(value, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
