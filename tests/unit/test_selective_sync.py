"""Selective sync is derived from the full catalog and bound to an explicit preview."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core.config import AppConfig, ModulesConfig, SecretGuardConfig
from agent_workshop.core.locking import FileLock, FileLockTimeout
from agent_workshop.mcp_server import shortcut_sync, studio
from agent_workshop.mcp_server.shortcut_sync import shortcut_plan
from agent_workshop.roles import RolesError, create_role, create_team, delete_role, update_role


class SelectiveSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.user = self.root / "user"
        self.project = self.root / "project"
        self.plugin = self.root / "plugin"
        self.skills = self.root / "codex/skills"
        self.cfg = AppConfig(self.root / "state")
        self.roots = {"project_root": self.project, "user_root": self.user}
        self.args = {**self.roots, "plugin_dir": self.plugin, "codex_skills_dir": self.skills}
        self.plugin.mkdir()
        (self.plugin / "plugin.json").write_bytes(b"{}")
        self.skills.parent.mkdir()
        self.selection = ["role:user:reader"]

    def files(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns)
                for root in (self.plugin, self.skills) for p in root.rglob("*.md")}

    def preview(self, selection=(), **options):
        return shortcut_plan(self.cfg, operation="sync_preview", selection=selection, **{**self.args, **options})

    def apply(self, report, **edits):
        params = {k: report[k] for k in ("mode", "target", "selection")}
        params.update(expected_plan_hash=report["plan_hash"], confirm=True)
        return shortcut_plan(self.cfg, operation="sync_apply", **{**self.args, **params, **edits})

    def test_only_five_new_roles_are_written_and_large_retries_are_no_ops(self):
        for i in range(11):
            create_role(f"r{i}", scope="user", **self.roots)
        for i in range(3):
            create_team(f"t{i}", members=["r0", "r1"], scope="user", **self.roots)
        studio.sync_client_shortcuts(self.cfg, target="all", **self.args)
        for i in range(11, 16):
            create_role(f"r{i}", scope="user", **self.roots)
        before = self.files()
        self.assertEqual(len(before), 42)
        keys = [f"role:user:r{i}" for i in range(11, 16)]
        plan = self.preview(keys)
        self.assertEqual(plan["planned"], 15)
        self.assertEqual(plan["plan_hash"], self.preview(list(reversed(keys)))["plan_hash"])
        self.assertEqual(self.files(), before)
        self.assertNotIn(self.root.name, json.dumps(plan))
        self.assertTrue(all(f["action"] == "add" and f["diff"]["added_lines"] for f in plan["files"]))
        result = self.apply(plan)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(len(result["written_files"]), 15)
        after = self.files()
        self.assertEqual(len(after), 57)
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertEqual(self.apply(plan)["status"], "stale")
        same = self.preview(keys)
        self.assertEqual(same["planned"], 0)
        self.assertTrue(all(f["action"] == "same" for f in same["files"]))
        with patch.object(studio, "atomic_write_text", side_effect=AssertionError("unchanged write")):
            repeated = self.apply(same)
        self.assertEqual(repeated["written_files"], [])
        self.assertEqual(repeated["removed_files"], [])
        self.assertEqual(self.files(), after)

    def test_preview_never_creates_locks_or_directories_and_confirmations_are_strict(self):
        create_role("reader", scope="user", **self.roots)
        plan = self.preview(self.selection)
        self.assertEqual(self.preview(self.selection), plan)
        for selection in ([], self.selection * 2, ["role:user:../x"], ["role:user:unknown"]):
            with self.assertRaises(RolesError):
                self.preview(selection)
        for fields in ({"confirm": False}, {"confirm": 1}, {"confirm_cleanup": True},
                       {"expected_plan_hash": "bad"}, {"selection": []}):
            with self.assertRaises(RolesError):
                self.apply(plan, **fields)
        for options in ({"mode": "cleanup"}, {"mode": "bad"}, {"confirm": True}, {"target": "custom"}):
            with self.assertRaises(RolesError):
                self.preview(self.selection, **options)
        self.assertFalse(self.cfg.state_dir.exists())
        self.assertFalse(self.skills.exists())
        self.assertFalse((self.plugin / "agents").exists())
        self.assertFalse((self.plugin / "skills").exists())
        self.cfg = AppConfig(self.cfg.state_dir, modules=ModulesConfig(roles=False))
        with self.assertRaisesRegex(RolesError, "disabled"):
            self.preview(self.selection)
        with self.assertRaisesRegex(RolesError, "disabled"):
            self.apply(plan)

    def test_full_catalog_qualifies_team_even_when_its_role_and_members_are_not_selected(self):
        for scope in ("user", "project"):
            create_role("same", scope=scope, **self.roots)
            create_role("member", scope=scope, **self.roots)
            create_team("same", scope=scope, members=["member"], **self.roots)
        plan = self.preview(["team:user:same"], target="codex")
        self.assertEqual([f["path"] for f in plan["files"]], ["team-same/SKILL.md"])
        self.apply(plan)
        self.assertEqual(set(self.files()), {self.skills / "team-same/SKILL.md"})
        project = self.preview(["team:project:same"], target="antigravity")
        self.assertRegex(project["files"][0]["path"], r"skills/proj-[a-f0-9]{8}-team-same/SKILL.md")
        self.assertTrue(all("member" not in f["path"] for f in project["files"]))
        self.apply(project)
        self.assertEqual(len(self.files()), 3)
        create_role("team-same", scope="user", **self.roots)
        collision = self.preview(["team:user:same", "role:user:member"])
        self.assertEqual(collision["status"], "blocked")
        self.assertFalse(collision["can_apply"])
        self.assertEqual(sum(f["action"] == "conflict" for f in collision["files"]), 3)
        self.assertEqual(self.apply(collision)["status"], "blocked")
        self.assertEqual(len(self.files()), 3)
        with self.assertRaisesRegex(RolesError, "collision"):
            self.preview(mode="cleanup")

    def test_plan_fingerprint_binds_location_project_mode_selection_and_current_bytes(self):
        for name in ("reader", "other"):
            create_role(name, scope="user", **self.roots)
        plan = self.preview(self.selection)
        for fields in ({"target": "codex"}, {"selection": ["role:user:other"]}, {"mode": "update"},
                       {"codex_skills_dir": self.root / "another"},
                       {"project_root": self.root / "other-project"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.apply(plan, **fields)["status"], "stale")
                self.assertFalse(self.files())
        update_role("reader", description="Changed", scope="user", **self.roots)
        self.assertEqual(self.apply(plan)["status"], "stale")
        refreshed = self.preview(self.selection)
        changed = self.skills / "reader/SKILL.md"
        changed.parent.mkdir(parents=True)
        changed.write_text("hand-written", encoding="utf-8")
        before = self.files()
        self.assertEqual(self.apply(refreshed)["status"], "stale")
        self.assertEqual(self.files(), before)
        self.assertNotIn("hand-written", json.dumps(self.preview(self.selection)))
        self.assertFalse((self.plugin / "agents").exists())
        self.assertFalse((self.plugin / "skills").exists())

    def test_only_updates_selected_intact_files_and_never_exposes_local_contents(self):
        for name in ("reader", "other"):
            create_role(name, scope="user", **self.roots)
        self.apply(self.preview([*self.selection, "role:user:other"]))
        for name in ("reader", "other"):
            update_role(name, description="Changed", scope="user", **self.roots)
        only = self.preview(self.selection)
        self.assertEqual(only["planned"], 0)
        self.assertTrue(all(f["action"] == "update" and f["status"] == "kept" for f in only["files"]))
        before = self.files()
        self.apply(only)
        self.assertEqual(before, self.files())
        update = self.preview(self.selection, mode="update")
        self.assertEqual(update["planned"], 3)
        self.assertTrue(all(f["diff"]["removed_lines"] > 0 for f in update["files"]))
        self.apply(update)
        for path, data in before.items():
            if "other" in str(path.relative_to(self.root)):
                self.assertEqual(self.files()[path], data)
        agent = self.plugin / "agents/reader.md"
        agent.write_bytes(agent.read_bytes() + b"local-private-data")
        skill = self.plugin / "skills/reader/SKILL.md"
        skill.write_bytes(re.sub(rb"(?m)^<!-- agent-workshop-sync-sha256: .*? -->\n", b"", skill.read_bytes()))
        custom = self.skills / "reader/SKILL.md"
        custom.write_bytes(b"independent")
        protected = self.files()
        for mode in ("add", "update"):
            plan = self.preview(self.selection, mode=mode)
            self.assertFalse(plan["can_apply"])
            self.assertCountEqual([f["action"] for f in plan["files"]], ["modified", "unsigned", "unmanaged"])
            self.assertNotIn("local-private-data", str(plan))
            self.assertTrue(all(f["diff"] is None for f in plan["files"]))
            self.apply(plan)
            self.assertEqual(self.files(), protected)

    def test_cleanup_refuses_a_missing_manifest_and_partial_sync_never_scans_for_stale_files(self):
        create_role("reader", scope="user", **self.roots)
        create_team("team", members=["reader"], scope="user", **self.roots)
        for name, kind in (("reader", "role"), ("team", "team")):
            target = self.user / f"{kind}s" / name / f"{kind}.toml"
            saved = target.read_bytes()
            with patch.object(shortcut_sync, "_stale_paths", side_effect=AssertionError("unselected scan")):
                self.apply(self.preview([f"{kind}:user:{name}"]))
            before = self.files()
            target.unlink()
            with self.assertRaisesRegex(RolesError, "Incomplete definition"):
                self.preview(mode="cleanup")
            target.write_bytes(saved)
            self.assertEqual(self.files(), before)

    def test_long_project_names_and_external_owner_are_protected(self):
        name = "z" * 64
        create_role(name, **self.roots)
        key = f"role:project:{name}"
        plan = self.preview([key], target="codex")
        path = self.skills / plan["files"][0]["path"]
        self.assertEqual(len(path.parent.name), 64)
        self.apply(plan)
        create_role(path.parent.name, scope="user", **self.roots)
        before = self.files()
        foreign = self.preview([f"role:user:{path.parent.name}"], target="codex", mode="update",
                               project_root=None, user_only=True)
        self.assertEqual(foreign["files"][0]["reason"], "other_owner")
        result = self.apply(foreign, project_root=None, user_only=True)
        self.assertEqual(result["status"], "no_changes")
        self.assertEqual(self.files(), before)

    def test_existing_valid_file_changed_after_update_preview_rejects_all_clients(self):
        create_role("reader", scope="user", **self.roots)
        self.apply(self.preview(self.selection))
        update_role("reader", scope="user", description="new description", **self.roots)
        update = self.preview(self.selection, mode="update")
        file = self.skills / "reader/SKILL.md"
        file.write_bytes(file.read_bytes() + b"manual edit after preview")
        baseline = self.files()
        result = self.apply(update)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["written_files"], [])
        self.assertEqual(self.files(), baseline)
        self.assertEqual(self.apply(self.preview(self.selection, mode="update"))["status"], "applied")
        self.assertEqual(self.files()[file], baseline[file])

    def test_separate_cleanup_is_scoped_and_does_not_touch_manual_or_live_entries(self):
        create_role("reader", scope="user", **self.roots)
        create_role("old", **self.roots)
        self.apply(self.preview(["role:project:old"]))
        delete_role("old", scope="project", **self.roots)
        before = self.files()
        self.assertEqual(len(before), 3)
        self.assertEqual(self.preview(mode="cleanup", project_root=self.root / "another")["planned"], 0)
        self.assertEqual(self.preview(mode="cleanup", project_root=None, user_only=True)["planned"], 0)
        local = self.preview(self.selection)
        self.assertTrue(all(f["action"] == "add" for f in local["files"]))
        self.assertEqual(self.apply(local)["removed_files"], [])
        self.assertEqual({p: self.files()[p] for p in before}, before)
        stale = self.preview(mode="cleanup")
        self.assertEqual(stale["planned"], 3)
        with self.assertRaises(RolesError):
            self.apply(stale)
        edited = next(p for p in before if p.name == "SKILL.md")
        edited.write_bytes(edited.read_bytes() + b"manual")
        protected = self.files()
        self.assertEqual(self.apply(stale, confirm_cleanup=True)["status"], "stale")
        self.assertEqual(self.files(), protected)
        updated = self.preview(mode="cleanup")
        self.assertEqual(updated["planned"], 2)
        result = self.apply(updated, confirm_cleanup=True)
        self.assertEqual(len(result["removed_files"]), 2)
        self.assertEqual(result["written_files"], [])
        self.assertEqual(len(self.files()), 4)
        self.assertEqual(self.files()[edited], protected[edited])
        self.assertEqual(self.preview(mode="cleanup")["planned"], 0)

    def test_implicit_missing_client_is_skipped_and_explicit_missing_client_is_rejected(self):
        create_role("reader", scope="user", **self.roots)
        missing = self.root / "uninstalled"
        with patch.object(studio, "_default_plugin_dir", return_value=missing):
            report = self.preview(self.selection, plugin_dir=None)
            self.assertEqual(report["clients"]["antigravity"]["status"], "skipped")
            self.assertEqual(report["planned"], 1)
            with self.assertRaisesRegex(RolesError, "not installed"):
                self.preview(self.selection, target="antigravity", plugin_dir=None)
            with self.assertRaisesRegex(RolesError, "not installed"):
                self.preview(self.selection, plugin_dir=missing)
            self.apply(report, plugin_dir=None)
            self.assertFalse(missing.exists())
            self.assertTrue((self.skills / "reader/SKILL.md").is_file())

    def test_guard_and_last_client_links_stop_all_writes(self):
        create_role("reader", scope="user", **self.roots)
        plan = self.preview(self.selection)
        target = self.skills / "reader/SKILL.md"
        target.parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.write_bytes(b"untouched")
        os.link(outside, target)
        with self.assertRaises(RolesError):
            self.apply(plan)
        self.assertFalse((self.plugin / "skills").exists())
        self.assertEqual(outside.read_bytes(), b"untouched")
        target.unlink()
        for options in (dict(extra_patterns=("agent-workshop-sync-sha256",)),
                        dict(extra_blocked_filenames=("SKILL.md",))):
            self.cfg = AppConfig(self.cfg.state_dir, secret_guard=SecretGuardConfig(**options))
            with self.assertRaises(RolesError):
                self.apply(plan)
            self.assertFalse(self.files())

    def test_late_write_failure_stops_remaining_files_and_new_preview_only_repairs_missing(self):
        create_role("reader", scope="user", **self.roots)
        plan = self.preview(self.selection)
        original = studio.atomic_write_text
        attempted = []

        def write(path, text):
            attempted.append(path)
            if len(attempted) == 2:
                raise OSError("private failure details")
            original(path, text)

        with patch.object(studio, "atomic_write_text", write):
            result = self.apply(plan)
        self.assertTrue(result["partial_failure"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual([r["status"] for r in result["files"]], ["written", "failed", "not_run"])
        self.assertNotIn("private failure", str(result))
        self.assertEqual(len(attempted), 2)
        before = self.files()
        self.assertEqual(len(before), 1)
        self.assertEqual(self.apply(plan)["status"], "stale")
        retry = self.preview(self.selection)
        self.assertEqual(retry["planned"], 2)
        self.assertEqual(len(self.apply(retry)["written_files"]), 2)
        self.assertEqual({p: self.files()[p] for p in before}, before)

    def test_shared_lock_covers_rediscovery_and_each_action_is_rechecked(self):
        create_role("reader", scope="user", **self.roots)
        plan = self.preview(self.selection)
        lock = self.cfg.state_dir / "locks/sync-shortcuts.lock"
        catalog = studio._shortcut_catalog
        perform = shortcut_sync._perform

        def locked():
            with self.assertRaises(FileLockTimeout), FileLock(lock, timeout=0):
                self.fail("unlocked action")

        def discover(*args):
            locked()
            return catalog(*args)

        def late(item):
            locked()
            item.path.parent.mkdir(parents=True, exist_ok=True)
            item.path.write_bytes(b"new manual entry")
            perform(item)

        with patch.object(studio, "_shortcut_catalog", discover), patch.object(shortcut_sync, "_perform", late):
            result = self.apply(plan)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([r["status"] for r in result["files"]], ["failed", "not_run", "not_run"])
        self.assertEqual(result["written_files"], [])
        self.assertEqual(list(self.files().values())[0][0], b"new manual entry")
        with FileLock(lock, timeout=0):
            self.assertEqual(len(self.files()), 1)
