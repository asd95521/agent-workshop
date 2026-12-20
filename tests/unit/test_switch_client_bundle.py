"""Exercise upgrade, reverse switch and failure recovery with no real client data."""

import argparse
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .test_client_status import fixture, stage_bundle, status
from scripts import switch_client_bundle as switch


class SwitchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home, self.repo, old = fixture(base)
        self.old = old.path
        self.new = base / "bundle B"
        self.new.mkdir()
        for path in self.repo.rglob("*"):
            if path.is_file():
                path.write_bytes(path.read_bytes().replace(b"1.0.4", b"1.0.5"))
        (self.repo / "skills/sample/SKILL.md").write_bytes(b"improved")
        args = argparse.Namespace(uv_bin="uv", python_bin=sys.executable, deps_from=None)
        stage_bundle(self.new, self.repo, self.new, args)
        self.forward = (self.home, self.old, self.new, self.repo, None)
        self.config = self.home / ".codex/config.toml"
        self.dest = status.locations(self.home, status.bundle_at(self.new))
        self.anti = self.dest["antigravity"]
        self.custom = self.anti / "skills/custom/SKILL.md"
        self.custom.parent.mkdir()
        self.custom.write_bytes(b"keep me")
        self.original = status.tree(self.anti)

    def approve(self):
        return switch.preview(*self.forward).report["plan_id"]

    def test_preview_upgrade_and_rollback(self):
        before = status.tree(self.home)
        preview = switch.preview(*self.forward).report
        self.assertEqual(before, status.tree(self.home))
        self.assertNotIn("private-value", json.dumps(preview))
        result = switch.apply(*self.forward, preview["plan_id"])
        self.assertEqual(result, preview)
        self.assertTrue(status.report(self.home, status.bundle_at(self.new), self.repo)["ok"])
        self.assertEqual(self.custom.read_bytes(), b"keep me")
        self.assertEqual(self.config.read_bytes(), before[".codex/config.toml"].replace(
            str(self.old).encode(), str(self.new).encode()))
        back = (self.home, self.new, self.old, self.repo, result["rollback_id"])
        plan = switch.preview(*back)
        self.assertFalse(plan.create_cache)
        switch.apply(*back, plan.report["plan_id"])
        self.assertEqual(status.tree(self.anti), self.original)
        self.assertEqual(self.config.read_bytes(), before[".codex/config.toml"])
        self.assertTrue(status.installed(status.installation(self.home, status.bundle_at(self.old))))
        self.assertTrue(self.dest["codex"].exists())

    def test_profile_changed_after_preview(self):
        approved = self.approve()
        self.config.write_bytes(self.config.read_bytes() + b"# concurrent edit\n")
        edited = status.tree(self.home)
        with self.assertRaisesRegex(switch.Conflict, "Plan changed"):
            switch.apply(*self.forward, approved)
        self.assertEqual(status.tree(self.home), edited)

    def test_custom_managed_file(self):
        approved = self.approve()
        custom = self.anti / "rules/AGENTS.md"
        custom.write_bytes(b"hand edited")
        with self.assertRaisesRegex(switch.Conflict, "local edits"):
            switch.apply(*self.forward, approved)
        self.assertEqual(custom.read_bytes(), b"hand edited")
        self.assertFalse(self.dest["codex"].exists())

    def test_modified_target_cache(self):
        folder = self.dest["codex"]
        folder.mkdir()
        (folder / "custom").touch()
        with self.assertRaisesRegex(switch.Conflict, "cache"):
            self.approve()

    def test_unexpected_runtime(self):
        (self.new / "runtime/extra.py").touch()
        with self.assertRaisesRegex(switch.Conflict, "checkout"):
            self.approve()

    def test_rollback_pin_covers_runtime_and_paths(self):
        result = switch.apply(*self.forward, self.approve())
        (self.old / "runtime/__main__.py").write_bytes(b"changed")
        with self.assertRaisesRegex(switch.Conflict, "rollback ID"):
            switch.preview(self.home, self.new, self.old, self.repo, result["rollback_id"])

    def test_interrupted_pointer_change(self):
        approved = self.approve()
        original = self.config.read_bytes()
        real = switch.replace

        def block_pointer(file, before, after):
            if file == self.config:
                raise PermissionError
            real(file, before, after)

        with patch.object(switch, "replace", block_pointer):
            with self.assertRaisesRegex(switch.Conflict, "Reverted"):
                switch.apply(*self.forward, approved)
        self.assertEqual(status.tree(self.anti), self.original)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(switch.preview(*self.forward).create_cache)

    def test_intervening_edit_during_recovery_survives(self):
        approved = self.approve()
        real = switch.replace
        managed = self.anti / "plugin.json"

        def interrupt(file, before, after):
            if file == self.config:
                managed.write_bytes(b"concurrent change")
                raise PermissionError
            real(file, before, after)

        with patch.object(switch, "replace", interrupt):
            with self.assertRaisesRegex(switch.Conflict, "Recovery incomplete"):
                switch.apply(*self.forward, approved)
        self.assertEqual(managed.read_bytes(), b"concurrent change")
        self.assertEqual((self.anti / "mcp_config.json").read_bytes(), self.original["mcp_config.json"])

    def test_post_switch_verification_failure(self):
        original = self.config.read_bytes()
        actual = status.installation

        def check(home, bundle):
            if bundle.path == self.new:
                raise ValueError
            return actual(home, bundle)

        with patch.object(status, "installation", check):
            with self.assertRaisesRegex(switch.Conflict, "Reverted"):
                switch.apply(*self.forward, self.approve())
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(status.tree(self.anti), self.original)
