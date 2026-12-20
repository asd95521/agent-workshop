"""Resource, override, and secret-scanning contracts for Agent Workshop Studio."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core.config import AppConfig, ModulesConfig, SecretGuardConfig, tomllib
from agent_workshop.core.locking import FileLock, FileLockTimeout
from agent_workshop.core.secret_guard import scan_path
from agent_workshop.jobs import create_inbox_item, create_job, inbox
from agent_workshop.mcp_server import studio
from agent_workshop.mcp_server.schemas import TOOL_DEFINITIONS, validate_arguments
from agent_workshop.mcp_server.server import _validate_operation
from agent_workshop.mcp_server.studio import (
    MCP_APP_MIME_TYPE, STUDIO_APP_URI, _format_role_markdown, _format_team_markdown,
    build_studio_snapshot,
    load_studio_html, serialize_team,
)
from agent_workshop.roles import RolesError, create_role, create_team, delete_role, load_role, load_team, update_role


REPO_ROOT = Path(__file__).resolve().parents[2]
STUDIO_SOURCE = REPO_ROOT / "ui" / "studio" / "src" / "main.js"
OVERRIDE = "AGENT_WORKSHOP_STUDIO_HTML"


class AssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: set[str] = set()
        self.external: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        attribute = {"script": "src", "link": "href"}.get(tag)
        for name, value in attrs:
            if name == attribute and value and not value.strip().lower().startswith("data:"):
                self.external.append(value)


class ShortcutSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = AppConfig(self.root / "state")
        self.user = self.root / "user"
        self.project = self.root / "project"
        self.skills = self.root / ".codex" / "skills"
        self.plugin = self.root / "plugin"
        self.roots = {"user_root": self.user, "user_only": True}
        self.user_scope = {"scope": "user", "user_root": self.user}
        for context in (
            patch.object(Path, "home", return_value=self.root),
            patch.dict(os.environ, {studio.CODEX_SKILLS_DIR_ENV: "", studio.PLUGIN_DIR_ENV: str(self.plugin)}),
        ):
            context.start()
            self.addCleanup(context.stop)

    def _install(self) -> None:
        self.plugin.mkdir()
        (self.plugin / "plugin.json").write_text("{}", encoding="utf-8")
        self.skills.parent.mkdir()

    def test_both_clients_render_safe_mode_specific_shortcuts(self) -> None:
        self._install()
        private = self.root / "private workspace"
        create_role(
            "reader", description=f'Check "{private}"\n' + "读" * 1100, **self.user_scope,
            activation={"mode": "auto_session", "when": f"review {private.as_posix()}",
                        "workspaces": [str(private)], "file_globs": ["src/**/*.py", "*.md"]},
        )
        create_team("advice", members=["reader"], **self.user_scope, activation={
            "mode": "suggest", "when": f"discuss {private} 分析/private/notes " + r"D:\private\docs",
            "workspaces": [str(private)],
        })
        report = studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        self.assertFalse(report["partial_failure"])
        self.assertEqual(report["synced_roles"], ["reader"])
        self.assertEqual(report["synced_teams"], ["advice"])
        self.assertEqual(len(report["written_files"]), 6)
        for name in ("reader", "advice"):
            for path in (self.skills / name / "SKILL.md", self.plugin / "skills" / name / "SKILL.md",
                         self.plugin / "agents" / f"{name}.md"):
                with self.subTest(path=path):
                    text = path.read_text(encoding="utf-8")
                    desc = json.loads(text.splitlines()[2].removeprefix("description: "))
                    self.assertLessEqual(len(desc), 1024)
                    self.assertNotIn(private.name, text)
                    self.assertNotIn(str(private), desc)
                    self.assertNotIn(private.as_posix(), text)
                    self.assertNotIn("/private/notes", desc)
                    self.assertNotIn(r"D:\private\docs", desc)
                    self.assertIn(f'name="{name}"', text)
                    if name == "reader":
                        self.assertTrue(desc.endswith("..."))
                        for marker in ("[auto_session]", "review", "src/**/*.py", "*.md",
                                       'role_session(action="route", auto_activate=false)', '限指定工作区'):
                            self.assertIn(marker, desc)
                        for marker in ('role_session(action="route", auto_activate=false,',
                                       "不得绕过路由", "route_summary", "自动激活已暂停",
                                       "严禁自动执行 `team_run` 或 `collab_start`"):
                            self.assertIn(marker, text)
                    else:
                        self.assertTrue(desc.startswith("[panel] "))
                        self.assertIn("[suggest] discuss", desc)
                        self.assertIn('role_session(action="route", auto_activate=false,', text)
                        self.assertNotIn("先询问用户是否激活", text)
                    for marker in ("用户原话", "当前主模型", "不额外调用模型", "不主动询问",
                                   "当前项目根目录的绝对路径 project_root",
                                   "route:mention", "route:excluded", "route:uncertain", "route:none",
                                   ("route:role:" if name == "reader" else "route:team:") + name):
                        self.assertIn(marker, text)

    def test_long_project_slugs_keep_names_and_detect_truncated_collisions(self) -> None:
        self._install()
        name = "a" * 64
        roots = {"project_root": self.project, "user_root": self.user}
        create_role(name, **roots)
        create_team(name, members=[name], **roots)
        key = hashlib.sha256(self.project.as_posix().encode("utf-8")).hexdigest()[:12]
        report = studio.sync_client_shortcuts(self.cfg, target="all", **roots)
        for prefix in ("", "team-"):
            raw = f"proj-{key[:8]}-{prefix}{name}"
            slug = raw[:55] + "-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
            self.assertIn(f"{slug}/SKILL.md", report["written_files"])
            self.assertIn(f"agents/{slug}.md", report["written_files"])
            text = (self.skills / slug / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f"name: {slug}\n", text)
            self.assertIn(f'name="{name}"', text)
            self.assertIn("仅在所属项目", text)
            self.assertIn("信任", text)
            self.assertIn(f"agent-workshop-sync-owner: project:{key}", text)
        create_role(slug, **self.user_scope)
        with self.assertRaisesRegex(RolesError, f"shortcut slug collision: '{slug}'"), patch.object(
            studio, "atomic_write_text"
        ) as write:
            studio.sync_client_shortcuts(self.cfg, target="all", **roots)
        write.assert_not_called()

    def test_codex_protects_hidden_unowned_and_modified_files_on_write_and_prune(self) -> None:
        self._install()
        for name in ("clean", "edited", "legacy", "custom", "unsigned", "digest"):
            create_role(name, **self.user_scope)

        def sync():
            return studio.sync_codex_shortcuts(self.cfg, **self.roots)

        files = {
            "legacy": studio.SHORTCUT_MARKER + "\nlegacy\n",
            "custom": "unmanaged",
            "unsigned": studio.SHORTCUT_MARKER + "\n<!-- agent-workshop-sync-owner: user -->\n",
        }
        for name, content in files.items():
            directory = self.skills / name
            directory.mkdir(parents=True)
            (directory / "SKILL.md").write_text(content, encoding="utf-8")
        report = sync()
        self.assertEqual(report["skills_dir"], str(self.skills))
        self.assertEqual(report["synced_roles"], ["clean", "digest", "edited"])
        self.assertEqual(report["skipped_modified"], ["unsigned/SKILL.md"])
        self.assertCountEqual(report["skipped_unmanaged"], ["legacy/SKILL.md", "custom/SKILL.md"])
        clean = self.skills / "clean/SKILL.md"
        raw = clean.read_bytes()
        line = next(line for line in raw.splitlines(keepends=True) if b"sync-sha256:" in line)
        self.assertIn(hashlib.sha256(raw.replace(line, b"")).hexdigest().encode(), line)
        self.assertIn(b"<!-- agent-workshop-sync-owner: user -->", raw)
        for dot in (".system", ".hidden"):
            (self.skills / dot).mkdir()
            (self.skills / dot / "SKILL.md").write_bytes(raw)
        edited = self.skills / "edited/SKILL.md"
        edited.write_bytes(edited.read_bytes() + b"manual edit\n")
        digest = self.skills / "digest/SKILL.md"
        digest.write_bytes(re.sub(rb"sync-sha256: \w+", b"sync-sha256: " + b"0" * 64, digest.read_bytes()))
        before = {path: path.read_bytes() for path in self.skills.glob("*/SKILL.md") if path != clean}
        for prune in (False, True):
            if prune:
                for name in ("clean", "edited", "digest", "unsigned"):
                    delete_role(name, **self.user_scope)
            report = sync()
            self.assertCountEqual(report["skipped_modified"], [
                "edited/SKILL.md", "unsigned/SKILL.md", "digest/SKILL.md",
            ])
            self.assertCountEqual(report["skipped_unmanaged"], [
                ".system/SKILL.md", ".hidden/SKILL.md", "legacy/SKILL.md", "custom/SKILL.md",
            ])
            self.assertEqual(report["removed_files"], ["clean/SKILL.md"] if prune else [])
            self.assertEqual(report["synced_roles"], [] if prune else ["clean"])
            self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertFalse(clean.parent.exists())
        self.assertFalse(list(self.skills.rglob("*.lock")))
        self.assertTrue(list((self.cfg.state_dir / "locks").glob("*.lock")))

    def test_codex_does_not_prune_a_different_project_or_rewrite_damaged_bytes(self) -> None:
        self._install()
        roots = {"project_root": self.project, "user_root": self.user}
        create_role("reader", **roots)
        create_role("shared", **self.user_scope)
        studio.sync_codex_shortcuts(self.cfg, **roots)
        project_file, = self.skills.glob("proj-*/SKILL.md")
        original = project_file.read_bytes()
        user_file = self.skills / "shared/SKILL.md"
        damaged = user_file.read_bytes() + b"\xff"
        user_file.write_bytes(damaged)
        delete_role("reader", scope="project", **roots)
        report = studio.sync_codex_shortcuts(self.cfg, **self.roots)
        self.assertEqual(report["skipped_modified"], ["shared/SKILL.md"])
        self.assertEqual(project_file.read_bytes(), original)
        report = studio.sync_codex_shortcuts(self.cfg, **roots)
        self.assertEqual(report["removed_files"], [project_file.relative_to(self.skills).as_posix()])
        self.assertEqual(user_file.read_bytes(), damaged)

    def test_unchanged_shortcuts_are_never_rewritten_and_each_client_reports_complete_entries(self) -> None:
        self._install()
        create_role("reader", **self.user_scope)
        create_team("board", members=["reader"], **self.user_scope)

        def sync():
            return studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)

        def files():
            return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                    for root in (self.plugin, self.skills) for path in root.rglob("*.md")}

        self.assertEqual(len(sync()["written_files"]), 6)
        first = files()
        for path, (raw, _) in first.items():
            with self.subTest(path=path):
                line, = (line for line in raw.splitlines(keepends=True) if b"sync-sha256:" in line)
                self.assertIn(hashlib.sha256(raw.replace(line, b"")).hexdigest().encode(), line)
        with patch.object(studio, "atomic_write_text", side_effect=AssertionError("no-op write")):
            repeated = sync()
        self.assertEqual(files(), first)
        self.assertEqual(repeated["written_files"], [])
        self.assertEqual(repeated["removed_files"], [])
        agent = self.plugin / "agents/reader.md"
        agent.write_bytes(first[agent][0] + b"manual\n")
        manual = agent.read_bytes()
        update_role("reader", description="New description", **self.user_scope)
        changed = sync()
        self.assertCountEqual(changed["written_files"], ["reader/SKILL.md", "skills/reader/SKILL.md"])
        self.assertEqual(changed["clients"]["codex"]["synced_roles"], ["reader"])
        self.assertEqual(changed["clients"]["antigravity"]["synced_roles"], [])
        self.assertEqual(changed["clients"]["antigravity"]["synced_teams"], ["board"])
        self.assertEqual(changed["skipped_modified"], ["agents/reader.md"])
        self.assertEqual(agent.read_bytes(), manual)
        before = files()
        self.assertEqual(sync()["written_files"], [])
        self.assertEqual(files(), before)

    def test_antigravity_legacy_modified_and_ambiguous_shortcuts_survive_update_and_prune(self) -> None:
        self._install()
        cases = ("manual", "unsigned", "bad", "owners", "duplicate", "crlf", "marker", "moved")
        for name in (*cases, "intact"):
            create_role(name, **self.user_scope)

        def sync():
            return studio.sync_antigravity_shortcuts(self.cfg, **self.roots)

        def paths(name):
            return self.plugin / "skills" / name / "SKILL.md", self.plugin / "agents" / f"{name}.md"

        sync()
        before = {}
        for name in cases:
            for i, path in enumerate(paths(name)):
                raw = path.read_bytes()
                stamp, = (line for line in raw.splitlines(keepends=True) if b"sync-sha256:" in line)
                altered = {
                    "manual": raw + b"custom\n",
                    "unsigned": raw.replace(stamp, b""),
                    "bad": raw + b"\xff",
                    "owners": raw + b"<!-- agent-workshop-sync-owner: user -->\n",
                    "duplicate": raw + stamp,
                    "crlf": raw.replace(b"\n", b"\r\n"),
                    "marker": studio.SHORTCUT_MARKER.encode() + b"\n",
                    "moved": paths("intact")[i].read_bytes(),
                }[name]
                path.write_bytes(altered)
                before[path] = (altered, path.stat().st_mtime_ns)
        for prune in (False, True):
            if prune:
                for name in (*cases, "intact"):
                    delete_role(name, **self.user_scope)
            report = sync()
            self.assertNotIn("skipped_modified", report)  # Preserve the single-client contract.
            self.assertCountEqual(report["skipped_unmanaged"],
                                  [p.relative_to(self.plugin).as_posix() for p in before])
            self.assertEqual(report["written_files"], [])
            self.assertEqual(report["synced_roles"], [] if prune else ["intact"])
            self.assertCountEqual(report["removed_files"],
                                  ["agents/intact.md", "skills/intact/SKILL.md"] if prune else [])
            self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)

    def test_unreadable_entry_is_preserved_without_blocking_sibling_files(self) -> None:
        self._install()
        create_role("reader", **self.user_scope)
        studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        entry = self.plugin / "agents/reader.md"
        original = entry.read_bytes()
        read = Path.read_bytes

        def denied(file):
            if file == entry:
                raise PermissionError()
            return read(file)

        update_role("reader", description="Other files can change", **self.user_scope)
        for prune in (False, True):
            if prune:
                delete_role("reader", **self.user_scope)
            with patch.object(Path, "read_bytes", denied):
                result = studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
            self.assertEqual(entry.read_bytes(), original)
            self.assertEqual(result["skipped_unmanaged"], ["agents/reader.md"])
            self.assertEqual(result["clients"]["antigravity"]["synced_roles"], [])
            self.assertEqual(len(result["removed_files" if prune else "written_files"]), 2)

    def test_late_edit_is_rechecked_before_antigravity_writes(self) -> None:
        self._install()
        create_role("reader", **self.user_scope)
        studio.sync_antigravity_shortcuts(self.cfg, **self.roots)
        update_role("reader", description="New description", **self.user_scope)
        skill = self.plugin / "skills/reader/SKILL.md"
        apply = studio._apply_sync

        def concurrent_edit(plan, owners):
            skill.write_bytes(skill.read_bytes() + b"local change\n")
            apply(plan, owners)

        with patch.object(studio, "_apply_sync", concurrent_edit):
            report = studio.sync_antigravity_shortcuts(self.cfg, **self.roots)
        self.assertTrue(skill.read_bytes().endswith(b"local change\n"))
        self.assertEqual(report["skipped_unmanaged"], ["skills/reader/SKILL.md"])
        self.assertEqual(report["written_files"], ["agents/reader.md"])
        self.assertEqual(report["synced_roles"], [])


    def test_single_and_dual_sync_share_lock_through_discovery_and_write(self) -> None:
        self._install()
        create_role("reader", **self.user_scope)
        lock = self.cfg.state_dir / "locks/sync-shortcuts.lock"
        original_list, original_write = studio.list_roles, studio.atomic_write_text

        def discover(**kwargs):
            with self.assertRaises(FileLockTimeout), FileLock(lock, timeout=0):
                self.fail("unlocked discovery")
            return original_list(**kwargs)

        def write(path, content):
            with self.assertRaises(FileLockTimeout), FileLock(lock, timeout=0):
                self.fail("unlocked write")
            original_write(path, content)

        with patch.object(studio, "list_roles", discover), patch.object(studio, "atomic_write_text", write):
            for target in ("antigravity", "codex", "all"):
                studio.sync_client_shortcuts(self.cfg, target=target, **self.roots)
        with FileLock(lock, timeout=0):
            self.assertFalse(list(self.plugin.rglob("*.lock")))

    def test_invalid_definitions_never_trigger_cleanup_or_partial_writes(self) -> None:
        self._install()
        create_role("old", **self.user_scope)
        studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        delete_role("old", **self.user_scope)
        create_role("new", **self.user_scope)
        for kind in ("role", "team"):
            directory = self.user / f"{kind}s" / "broken"
            directory.mkdir(parents=True)
            manifest = directory / f"{kind}.toml"
            manifest.write_text("invalid = [", encoding="utf-8")
            with self.subTest(kind=kind), self.assertRaisesRegex(RolesError, "definitions"):
                studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
            for directory in (self.skills, self.plugin / "skills"):
                self.assertTrue((directory / "old/SKILL.md").exists())
                self.assertFalse((directory / "new").exists())
            manifest.unlink()

    def test_codex_secret_preflight_precedes_all_writes(self) -> None:
        self._install()
        create_role("first", **self.user_scope)
        create_team("last", members=["first"], **self.user_scope)
        for pattern in ("agent-workshop-sync-sha256", "team_run"):
            cfg = AppConfig(self.cfg.state_dir, secret_guard=SecretGuardConfig(extra_patterns=(pattern,)))
            with self.subTest(pattern=pattern), self.assertRaisesRegex(RolesError, "custom_pattern_0"):
                studio.sync_client_shortcuts(cfg, target="all", **self.roots)
            self.assertFalse(self.skills.exists())
            self.assertEqual([p.name for p in self.plugin.iterdir()], ["plugin.json"])

    def test_link_checks_precede_writes_to_either_client(self) -> None:
        self._install()
        create_role("new", **self.user_scope)
        stale = self.skills / "stale/SKILL.md"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"untouched")
        with self.assertRaisesRegex(RolesError, "Protected"):
            studio.sync_codex_shortcuts(self.cfg, skills_dir=self.skills / ".system", **self.roots)
        for link in (self.skills.parent, self.skills, stale.parent, stale):
            with self.subTest(link=link), patch.object(
                Path, "is_symlink", autospec=True, side_effect=lambda p: p == link,
            ), self.assertRaisesRegex(RolesError, "Linked managed"):
                studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        (self.root / "outside").hardlink_to(stale)
        with self.assertRaisesRegex(RolesError, "hard-linked"):
            studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        self.assertEqual(stale.read_bytes(), b"untouched")
        self.assertFalse((self.skills / "new").exists())
        self.assertFalse((self.plugin / "skills").exists())

    def test_real_linked_parent_rejected_without_following_it(self) -> None:
        self._install()
        linked = self.root / "linked"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.skills.parent), str(linked))
        else:
            linked.symlink_to(self.skills.parent, target_is_directory=True)
        with self.assertRaisesRegex(RolesError, "Linked managed"):
            studio.sync_codex_shortcuts(self.cfg, skills_dir=linked / "skills", **self.roots)
        self.assertFalse(self.skills.exists())

    def test_all_skips_only_missing_defaults_and_preserves_antigravity_shape(self) -> None:
        create_role("reader", **self.user_scope)
        self.plugin.mkdir()
        with self.assertRaisesRegex(RolesError, "No client"):
            studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        self.skills.parent.mkdir()
        report = studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
        self.assertEqual(report["clients"]["antigravity"]["status"], "skipped")
        self.assertEqual(report["clients"]["codex"]["status"], "ok")
        self.assertFalse(report["partial_failure"])
        with self.assertRaisesRegex(RolesError, "no plugin.json"):
            studio.sync_client_shortcuts(self.cfg, target="all", plugin_dir=self.plugin, **self.roots)
        (self.plugin / "plugin.json").write_text("{}", encoding="utf-8")
        missing = self.root / "absent/skills"
        with self.assertRaisesRegex(RolesError, "Codex parent"):
            studio.sync_client_shortcuts(self.cfg, target="all", codex_skills_dir=missing, **self.roots)
        self.assertFalse((self.plugin / "skills").exists())
        with patch.dict(os.environ, {studio.CODEX_SKILLS_DIR_ENV: str(missing)}):
            report = studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
            self.assertEqual(report["clients"]["codex"]["status"], "skipped")
            self.assertEqual(report["clients"]["antigravity"]["status"], "ok")
            self.assertFalse(report["partial_failure"])
        default = studio.sync_client_shortcuts(self.cfg, **self.roots)
        self.assertEqual(default, studio.sync_antigravity_shortcuts(self.cfg, **self.roots))
        self.assertEqual(set(default), {"plugin_dir", "synced_roles", "synced_teams",
                                       "written_files", "removed_files", "skipped_unmanaged"})

    def test_write_failure_reports_other_client_and_both_failures_raise(self) -> None:
        self._install()
        create_role("reader", **self.user_scope)
        write = studio.atomic_write_text
        for failed, other, root in (("antigravity", "codex", self.plugin),
                                    ("codex", "antigravity", self.skills)):
            update_role("reader", description=f"Change for {failed}", **self.user_scope)

            def fail_one(path, text):
                if root in path.parents:
                    raise OSError("write failed")
                write(path, text)

            with self.subTest(client=failed), patch.object(studio, "atomic_write_text", fail_one):
                result = studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)
                self.assertTrue(result["partial_failure"])
                self.assertEqual(result["clients"][failed]["status"], "error")
                self.assertEqual(result["clients"][other]["status"], "ok")
                self.assertEqual(result["written_files"], result["clients"][other]["written_files"])
                self.assertEqual(result["synced_roles"], ["reader"])
        update_role("reader", description="Final change", **self.user_scope)
        with patch.object(studio, "atomic_write_text", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(RolesError, "write failed"):
                studio.sync_client_shortcuts(self.cfg, target="all", **self.roots)


class StudioAppTests(unittest.TestCase):
    def test_job_and_inbox_snapshots_filter_before_paging_and_omit_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = AppConfig(root / "state")
            roots = {"project_root": root / "project", "user_root": root / "user"}
            project_key = f"project:{os.path.normcase(str(roots['project_root'].resolve()))}"
            for scope, count in (("user", 1), ("project", 20)):
                create_job("watch", scope=scope, **roots, schedule={"cron": "0 9 * * *"},
                           assignee={"name": "bot"})
                for i in range(count):
                    create_inbox_item(
                        job_id="watch", job_name="Watch", scope=scope,
                        owner_key=project_key if scope == "project" else "user",
                        run_id=f"{scope}-{i}", title="Title", summary="Summary",
                        severity="attention", report={"body": "long report"},
                        state_dir=cfg.state_dir,
                    )
            with patch.object(inbox, "_read_item_file", wraps=inbox._read_item_file) as reads, \
                    patch.object(inbox, "_rebuild_index_unlocked",
                                 wraps=inbox._rebuild_index_unlocked) as rebuild:
                snapshot = build_studio_snapshot(cfg, **roots, tab="jobs")
            self.assertEqual(reads.call_count, 21)
            self.assertEqual(rebuild.call_count, 1)
            self.assertEqual(snapshot["tab"], "jobs")
            self.assertTrue(snapshot["modules"]["jobs"])
            self.assertCountEqual([j["scope"] for j in snapshot["jobs"]], ["user", "project"])
            self.assertEqual(snapshot["inbox_summary"]["unread"], 21)
            self.assertEqual(len(snapshot["inbox_items"]), 20)
            self.assertTrue(all("report" not in item for item in snapshot["inbox_items"]))
            user = build_studio_snapshot(cfg, **roots, user_only=True, tab="inbox")
            self.assertEqual(user["tab"], "inbox")
            self.assertIsNone(user["project_root"])
            self.assertEqual([j["scope"] for j in user["jobs"]], ["user"])
            self.assertFalse(user["jobs"][0]["shadowed"])
            self.assertEqual(user["inbox_summary"]["total"], 1)
            self.assertEqual(user["inbox_summary"]["unread"], 1)
            self.assertEqual([i["scope"] for i in user["inbox_items"]], ["user"])

    def test_snapshot_and_counts_use_one_inbox_generation(self) -> None:
        from contextlib import contextmanager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = AppConfig(root / "state")
            roots = {"project_root": root / "project", "user_root": root / "user"}

            def deliver(run: str) -> None:
                create_inbox_item(
                    job_id="watch", job_name="Watch", scope="user", owner_key="user",
                    run_id=run, title="Title", summary="Summary", severity="action_required",
                    report={"body": "private report"}, state_dir=cfg.state_dir,
                )

            deliver("first")
            original = inbox._locked_inbox
            delivered = False

            @contextmanager
            def deliver_after_unlock(state):
                nonlocal delivered
                with original(state):
                    yield
                if not delivered:
                    delivered = True
                    deliver("second")

            with patch.object(inbox, "_locked_inbox", deliver_after_unlock):
                first = build_studio_snapshot(cfg, **roots, tab="bots")
            second = build_studio_snapshot(cfg, **roots, tab="inbox")
            self.assertTrue(delivered)
            for page, expected in ((first, 1), (second, 2)):
                self.assertEqual(len(page["inbox_items"]), expected)
                for key in ("total", "unread", "action_required"):
                    self.assertEqual(page["inbox_summary"][key], expected)

    def test_disabled_jobs_snapshot_leaves_state_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(root / "state", modules=ModulesConfig(jobs=False))
            snapshot = build_studio_snapshot(cfg, project_root=root, user_root=root / "user",
                                             tab="inbox")
            self.assertFalse(snapshot["modules"]["jobs"])
            self.assertEqual(snapshot["jobs"], [])
            self.assertEqual(snapshot["inbox_items"], [])
            self.assertEqual(snapshot["inbox_summary"], {
                "total": 0, "unread": 0, "read": 0, "resolved": 0, "archived": 0,
                "action_required": 0,
            })
            self.assertFalse(cfg.state_dir.exists())

    def test_role_markdown_shows_bound_skills_and_only_a_redacted_knowledge_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            private = root / "personal-folder"
            private.mkdir()
            (private / "index.md").write_text("Private file contents", encoding="utf-8")
            create_role("editor", scope="user", user_root=root, skills=["review", "lint"],
                        knowledge=[
                            {"name": "Notes", "path": str(private), "summary": "Local guidance",
                             "index_file": "index.md"},
                            {"name": "Manual", "path": "docs", "summary": "Public guidance",
                             "index_file": "guide.md"},
                        ])
            markdown = _format_role_markdown(load_role("editor", user_root=root))
            for expected in ("Bound Skills", "review", "lint", "Knowledge Index", "Notes",
                             "Local guidance", "Manual", "docs/guide.md", "Public guidance"):
                self.assertIn(expected, markdown)
            for hidden in (str(root), root.as_posix(), private.name, "Private file contents"):
                self.assertNotIn(hidden, markdown)

    def test_team_markdown_guards_manually_edited_charter_without_echoing_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            create_team("crew", members=["bot"], project_root=root)
            charter = load_team("crew", project_root=root).path / "TEAM.md"
            token = "ghp_" + "A1b2" * 7
            charter.write_text(token, encoding="utf-8")
            with self.assertRaisesRegex(RolesError, "team resource") as blocked:
                _format_team_markdown(load_team("crew", project_root=root))
            self.assertNotIn(token, str(blocked.exception))

    def test_preview_scans_the_full_value_before_truncating_at_the_utf8_byte_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            create_team("crew", kind="squad", members=["reviewer"], shared_state_files=["note.md"],
                        project_root=root)
            team = load_team("crew", project_root=root)
            prefix = ("A" * 1023 + "\n") * 63 + "B" * 1014 + " "
            token = "ghp_" + "A1b2" * 7
            self.assertLess(len(prefix), 65536)
            self.assertGreater(len(prefix + token), 65536)
            (team.state_dir / "note.md").write_bytes((prefix + token).encode("utf-8"))
            result = serialize_team(team)
            self.assertEqual(result["state_previews_redacted"], ["note.md"])
            preview = result["state_previews"]["note.md"]
            self.assertIn("REDACTED", preview)
            self.assertNotIn(token[:6], preview)
            self.assertNotIn(prefix, preview)

    def test_packaged_resource(self) -> None:
        self.assertEqual(STUDIO_APP_URI, "ui://agent-workshop/studio.html")
        self.assertEqual(MCP_APP_MIME_TYPE, "text/html;profile=mcp-app")
        with patch.dict(os.environ, {OVERRIDE: ""}):
            html = load_studio_html()
        self.assertTrue(html.strip())
        asset = resources.files("agent_workshop.mcp_server").joinpath("ui", "studio.html")
        self.assertTrue(asset.is_file())
        self.assertLess(len(asset.read_bytes()), 1024 * 1024)
        # Building the UI locally may leave a gitignored dependency directory.
        self.assertNotIn("node_modules/", html.split("<script>", 1)[0])
        self.assertIn("Agent Workshop Studio", html)
        self.assertNotIn("<!-- MARK -->", html)
        parser = AssetParser()
        parser.feed(html)
        parser.close()
        self.assertTrue({"html", "style", "script"} <= parser.tags)
        self.assertEqual(parser.external, [])

    def test_jobs_and_inbox_assets(self) -> None:
        asset = resources.files("agent_workshop.mcp_server").joinpath("ui", "studio.html")
        for path in (STUDIO_SOURCE.with_name("template.html"), STUDIO_SOURCE, asset):
            with self.subTest(path=path.name):
                code = path.read_text(encoding="utf-8")
                for marker in ('data-tab="jobs"', 'data-tab="inbox"', "count-inbox",
                               "studio_job_manage", "studio_inbox_manage", "isolate-only",
                               "merge_preview", "merge_apply", "sync_antigravity"):
                    self.assertTrue(marker in code, f"Missing Studio contract: {marker}")

    def test_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom.html"
            html = "<!doctype html><html><body>Studio override</body></html>"
            with patch.dict(os.environ, {OVERRIDE: str(path)}):
                with self.assertRaises(FileNotFoundError):
                    load_studio_html()
                for empty in ("", "  \n"):
                    with self.subTest(empty=empty):
                        path.write_text(empty, encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "empty"):
                            load_studio_html()
                path.write_text(html, encoding="utf-8")
                self.assertEqual(load_studio_html(), html)

    def assert_studio_rendering_contract(self, code: str) -> None:
        self.assertIn(r'pattern="[a-z0-9][a-z0-9_\\-]{0,63}"', code.replace(r'\"', '"'))
        self.assertIn(r"/^[a-z0-9][a-z0-9_-]{0,63}$/.test(", code)
        self.assertRegex(code, r"\.allowed_paths\s*\?\?\s*\w+\.allow_paths")
        self.assertIn("read-only-direct", code)

        inspection = code.split('"inspect_state"', 1)[1].split("state_previews", 1)[0]
        self.assertRegex(inspection, r"\.findings\?\.length")
        self.assertRegex(inspection, r"\.errors\?\.length")

        lint = code.split('"memory_lint"', 1)[1]
        self.assertIn(".checked_files", lint)
        for field in ("broken_links", "oversized_files", "schema_errors", "boundary_errors"):
            self.assertRegex(lint, rf"\.{field}\?\.length")
            self.assertRegex(lint, rf"\b{field}\s*:\s*\w+\.{field}")
        self.assertNotRegex(lint, r"\.(?:warnings|errors)\?*\.length")

        self.assertRegex(code, r"\.available_backends\s*\|\|\s*\[\]")
        self.assertNotRegex(code, r'\[\s*"antigravity",\s*"codex",\s*"dsh",\s*"generic"\s*\]')
        self.assertIn(".definition_errors", code)
        self.assertRegex(code, r'"guard_scan"\s*,\s*\{\s*target_path\s*:')

        # esbuild escapes non-ASCII strings in the single-file app.
        decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), code)
        for marker in (
            "user_only", "skills", "knowledge", "index_file", "core_lessons_limit",
            "LESSONS.md 保存冲突", "预览整理结果", "回滚上次整理", "回滚冲突",
            "expected_lessons_hash", "lessons_conflict", "accept-lesson-merge",
            "consolidate_preview", "consolidate_apply", "rollback_lessons",
            "before_count", "after_count", "keep_ids", "retire_ids", "merge_candidates",
            "conflict_groups", "stale_candidates", "expected_source_hash", "expected_plan_hash",
            "snapshot_id", "expected_current_hash", "confirm_overwrite",
        ):
            self.assertTrue(marker in decoded, f"Missing Studio contract: {marker}")
        self.assertIsNotNone(re.search(r"user_only\s*:\s*(?:Boolean\(|!!)", code))

    def test_studio_source_rendering_contract(self) -> None:
        code = STUDIO_SOURCE.read_text(encoding="utf-8")
        self.assert_studio_rendering_contract(code)

    def test_activation_and_dual_sync_source_contract(self) -> None:
        code = STUDIO_SOURCE.read_text(encoding="utf-8")
        template = STUDIO_SOURCE.with_name("template.html").read_text(encoding="utf-8")
        reader = code.split("function readActivation(data)", 1)[1].split("function renderCreate", 1)[0]
        for key in ("mode", "when", "workspaces", "file_globs", "priority"):
            self.assertIn(f'data.get("activation_{key}")', reader)
        self.assertIn("data.delete(key)", reader)
        self.assertIn('return { mode: "explicit" }', reader)
        self.assertIn('type="number" min="-1000" max="1000" step="1"', code)
        self.assertIn('maxlength="300"', code)
        self.assertIn("保存为 explicit 将清空既有激活条件", code)
        self.assertRegex(template, r'id="quick-sync"[^>]+title="[^"]*Antigravity[^"]*Codex')
        self.assertIn("同步双端入口", template)
        for button in ("quick-sync", "sync-shortcuts"):
            self.assertIn(f'byId("{button}").onclick = syncShortcuts', code)
        self.assertNotIn('operation: "sync_shortcuts"', code)
        for key in ("sync_preview", "sync_apply", "expected_plan_hash", "confirm_cleanup",
                    "written_files", "removed_files", "not_run"):
            self.assertIn(key, code)

    def test_packaged_studio_rendering_contract(self) -> None:
        with patch.dict(os.environ, {OVERRIDE: ""}):
            html = load_studio_html()
        self.assert_studio_rendering_contract(html)

    def test_role_templates_explicitly_set_layer_defaults(self) -> None:
        templates = resources.files("agent_workshop.roles").joinpath("templates", "roles")
        for name in ("blank-role", "code-reviewer", "doc-auditor"):
            with self.subTest(template=name):
                manifest = tomllib.loads(templates.joinpath(name, "role.toml").read_text(encoding="utf-8"))
                self.assertEqual(manifest["name"], name)
                self.assertEqual(manifest.get("skills"), [])
                self.assertEqual(manifest.get("core_lessons_limit"), 20)

    def run_studio_checks(self, checks: str) -> None:
        # Replace only the SDK import. Capture calls and drive the real handlers without a browser.
        source = STUDIO_SOURCE.read_text(encoding="utf-8").split("\n", 1)[1]
        harness = r"""
import assert from "node:assert/strict";
const nodes = new Map();
const document = {getElementById(id) {
  if (!nodes.has(id)) nodes.set(id, {
    dataset: {},
    showModal() { this.open = true; }, focus() {},
    addEventListener(type, fn) { this[type] = fn; },
    setAttribute() {}, removeAttribute() {}, querySelectorAll() { return []; },
    querySelector() { return {}; }, elements: {namedItem: key => document.getElementById(key)},
  });
  return nodes.get(id);
}};
const calls = [];
let reply;
class App {
  connect() {
    this.ontoolinput({arguments:{user_only:true, project_root:"stale", user_root:"user"}});
  }
  getHostContext() {}
  getHostCapabilities() {}
  callServerTool(request) {
    calls.push(request);
    if (["studio_job_manage", "studio_inbox_manage", "studio_role_manage", "studio_team_manage",
         "studio_overview_action"].includes(request.name))
      console.log(JSON.stringify(request));
    return {structuredContent: reply(request.arguments)};
  }
}
"""
        result = subprocess.run(
            ["node", "--input-type=module"], input=harness + source + checks,
            text=True, capture_output=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Validate the wire requests against both the public schema and operation-specific gates.
        schemas = {tool["name"]: tool["inputSchema"] for tool in TOOL_DEFINITIONS}
        for line in result.stdout.splitlines():
            request = json.loads(line)
            name, arguments = request["name"], request["arguments"]
            with self.subTest(tool=name, operation=arguments["operation"]):
                _validate_operation(name, arguments)
                validate_arguments(schemas[name], arguments)

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_null_project_allows_auto_detection_unless_user_only_is_explicit(self) -> None:
        self.run_studio_checks(r"""
const info = {user_root:"user", project_root:"detected", modules:{roles:true}, tab:"bots"};
app.ontoolinput({arguments:{project_root:null}});
reply = () => info;
await new Promise(resolve => setImmediate(resolve));
assert.equal(calls[0].arguments.project_root, null);
assert.equal(calls[0].arguments.user_only, false);
assert.equal(roots.project_root, "detected");
assert.equal(byId("toast").textContent, "");
app.ontoolresult({structuredContent:{...info, project_root:"host"}});
assert.equal(roots.project_root, "host");
assert.equal(byId("toast").textContent, "");
app.ontoolinput({arguments:{project_root:null, user_only:true}});
app.ontoolresult({structuredContent:info});
assert.match(byId("toast").textContent, /仅用户模式收到项目数据/);
assert.equal(roots.project_root, "host");
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_activation_forms_and_wire_requests(self) -> None:
        self.run_studio_checks(r"""
const tick = () => new Promise(resolve => setImmediate(resolve));
const activation = {mode:"auto_session", when:"review <src>", workspaces:["docs", "lib"],
                    file_globs:["*.spec", "docs/**"], priority:-1000,
                    keywords:["solver","算例审核"],workspace_trigger:true};
const bot = {name:"reader", scope:"user", activation, role_md:"", playbook_md:"",
             allow_paths:[], skills:[], knowledge:[],
             max_lessons:30, core_lessons_limit:20, lessons_md:"", backend:null, model:null, effort:null};
const team = {name:"panel", scope:"user", activation:{...activation, mode:"suggest"},
              kind:"panel", members:["reader"], shared_state_files:[], actions:{}};
const info = {user_root:"user", modules:{roles:true}, roles:[bot], teams:[team]};
reply = () => info;
await tick();
const fields = {activation_mode:"auto_session", activation_priority:"-1000",
  activation_keywords:"solver\n算例审核", activation_workspace_trigger:"on",
  activation_when:" review <src> ", activation_workspaces:" docs \r\n\nlib",
  activation_file_globs:"*.spec\ndocs/** "};
const data = new Map(Object.entries({...fields, description:"kept"}));
assert.deepEqual(readActivation(data), activation);
assert.deepEqual([...data], [["description", "kept"]]);
assert.throws(() => readActivation(new Map(Object.entries({...fields,activation_workspaces:""}))), /指定工作区/);
assert.throws(() => readActivation(new Map(Object.entries({...fields,activation_keywords:"a"}))), /关键词/);
assert.throws(() => readActivation(new Map([["activation_mode", "invalid"]])), /激活模式/);
for (const value of ["", "0.1", "1001", "-1001", "bad"])
  assert.throws(() => readActivation(new Map(Object.entries({...fields, activation_priority:value}))), /优先级/);
for (const value of ["\ntext", "a\rb", "<!--", "-->", "---", "x".repeat(301)])
  assert.throws(() => readActivation(new Map(Object.entries({...fields, activation_when:value}))), /单行/);
const conditions = {}, help = {};
const mode = byId("activation_mode");
mode.value = "explicit";
byId("activation_workspaces").nextElementSibling = {};
bindActivationForm({...byId("create-item"), querySelector: s => s.includes("conditions") ? conditions : help});
assert.equal(conditions.hidden, true);
assert.equal(conditions.disabled, true);
assert.match(help.textContent, /清空/);
mode.value = "auto_session";
mode.onchange();
assert.equal(conditions.hidden, false);
assert.equal(conditions.disabled, false);
assert.match(help.textContent, /不会自动执行 team_run/);
for (const [scope, expected] of [["project", /相对子路径/], ["user", /绝对路径或目录名/]]) {
  byId("scope").value = scope;
  byId("scope").onchange();
  assert.match(byId("activation_workspaces").nextElementSibling.textContent, expected);
}

globalThis.FormData = class extends Map {
  constructor(form) { super(Object.entries(form.values)); }
  getAll(key) { return this.has(key) ? [this.get(key)] : []; }
};
async function submit(id, values) {
  const form = byId(id);
  form.values = values;
  calls.length = 0;
  form.submit({preventDefault() {}});
  await tick();
  assert.doesNotMatch(byId("toast").className, /bad/, byId("toast").textContent);
  for (const {arguments: args} of calls)
    assert.equal(Object.keys(args).some(k => k.startsWith("activation_")), false);
  return calls[0];
}
for (const [item, isBot, label] of [[bot, true, "自动激活已暂停"], [team, false, "仅推荐"]]) {
  tab = isBot ? "bots" : "teams";
  reply = args => args.operation === "load" ? item :
    args.operation === "list_candidates" ? {candidates:[]} : args.operation === "update" ? {} : info;
  renderRecords();
  assert.ok(byId("records").innerHTML.includes(label));
  editMode = false;
  if (isBot) renderBot(item); else renderTeam(item);
  assert.ok(byId("detail").innerHTML.includes(label));
  assert.match(byId("detail").innerHTML, /review &lt;src&gt;/);
  renderCreate(isBot);
  assert.match(byId("detail").innerHTML, /name="activation_mode"/);
  const created = await submit("create-item", {...fields, name:item.name, scope:item.scope,
    activation_mode:item.activation.mode});
  assert.equal(created.name, isBot ? "studio_role_manage" : "studio_team_manage");
  assert.equal(created.arguments.operation, "create");
  assert.deepEqual(created.arguments.activation, item.activation);
  assert.ok(byId("detail").innerHTML.includes(label));
  assert.match(byId("detail").innerHTML, /name="activation_when"/);
  const defaults = isBot ? {skills:"", core_lessons_limit:"20", max_lessons:"30", allow_paths:"", lessons_md:""}
                         : {kind:"panel", members:"reader", max_rounds:"0", sandbox:"read-only"};
  if (isBot) {
    await submit("bot-editor", {...defaults, ...fields});
    assert.equal(calls.some(c => c.arguments.operation === "update"), false);
    editMode = true;
    renderBot(item);
    const changed = await submit("bot-editor", {...defaults, ...fields, activation_priority:"1000"});
    assert.deepEqual(changed.arguments, {...roots, ...identity(bot), operation:"update",
      activation:{...activation, priority:1000}});
    editMode = true;
    renderBot(item);
  }
  const update = await submit(isBot ? "bot-editor" : "team-editor", {
    ...defaults, ...fields, activation_mode:"explicit", activation_priority:"2000"});
  assert.equal(update.name, created.name);
  assert.equal(update.arguments.operation, "update");
  assert.deepEqual(update.arguments.activation, {mode:"explicit"});
}

clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_preview_form_sends_only_hints_and_escapes_results(self) -> None:
        self.run_studio_checks(r"""
reply = () => ({user_root:"user", modules:{roles:true}});
await new Promise(resolve => setImmediate(resolve));
renderOverview();
assert.match(byId("view").innerHTML, /自动激活已暂停/);
assert.match(routePreviewResult({candidates:[]}), /无候选/);
globalThis.FormData = class extends Map {
  constructor() { super([["query","hello"],["paths","one.md\nfile.dat"]]); }
};
reply = () => ({candidates:[{name:"reader",matched_keywords:["<word>"],matched_terms:[],
  matched_files:["<img>"], matched_workspaces:[], priority:1, downgraded_reason:"activation_paused"}]});
byId("route-preview").submit({preventDefault() {}});
await new Promise(resolve => setImmediate(resolve));
const req = calls.at(-1);
assert.equal(req.name, "studio_overview_action");
assert.deepEqual(req.arguments,{...roots,operation:"route_preview",query:"hello",paths:["one.md","file.dat"]});
const html = byId("route-result").innerHTML;
assert.match(html,/未激活/);
assert.match(html,/&lt;word&gt;/);
assert.match(html,/&lt;img&gt;/);
assert.doesNotMatch(html,/<img>/);
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_route_regression_is_explicit_scoped_and_escapes_the_comparison(self) -> None:
        self.run_studio_checks(r"""
const tick = () => new Promise(resolve => setImmediate(resolve));
const info = {user_root:"user",modules:{roles:true},roles:[
  {name:"mesh",scope:"user",activation:{mode:"suggest",keywords:["jacobian"]}}]};
reply = () => info;
await tick();
renderOverview();
assert.equal(calls.some(c=>c.arguments.operation==="route_regression"),false);
assert.equal(byId("batch-export").disabled,true);
assert.throws(()=>parseRegression('{"operation":"sync_shortcuts","cases":[]}'));
assert.throws(()=>parseRegression('{"cases":[{"id":"a"},{"id":"a"}]}'));
globalThis.FormData = class extends Map {
  constructor(form) {super(Object.entries(form.values));}
};
const form = byId("case-builder");
form.values={id:"one",query:"compare",paths:"src/a.py",first:"-",decision:"mention",intent:"route:mention"};
form.submit({preventDefault(){}});
await tick();
const stored = parseRegression(byId("batch-json").value);
assert.match(activationFields({},false,true),/草稿只允许目录名/);
assert.doesNotMatch(activationFields({},false,true),/可填写本机绝对路径/);
assert.deepEqual(stored.cases,[{id:"one",query:"compare",paths:["src/a.py"],intent:"route:mention",
  expected:{first:null,decision:"mention"}}]);
const side={passed:false,decision:"mention",reason:"mention",target:null,first:"role:user:mesh",
  candidates:[{rank:1,target:"role:user:mesh",priority:0,keywords:["<img>"],files:[],terms:[],signals:["keywords"]}],
  issues:[{field:"first",reason:"false_positive"}],outside_top_five:[]};
reply = () => ({scored:1,unscored:1,passed_before:0,passed_after:1,cases:[
 {id:"<id>",before:side,after:{...side,passed:true,issues:[]},changes:{
  ranks:[{target:"role:user:mesh",before:null,after:1}],changed:["decision"],evidence:["role:user:mesh"]}},
 {id:"other",before:{...side,decision:"rules_only",reason:"rules_only",passed:null},after:null,changes:null}]});
await byId("run-regression").onclick();
assert.deepEqual(calls.at(-1),{name:"studio_overview_action",arguments:{...roots,operation:"route_regression",...stored}});
const html=byId("regression-result").innerHTML;
for (const label of ["未计分","&lt;id&gt;","&lt;img&gt;","新增命中","误报","仅提及","无意图标签","草稿 · 1/1"])
  assert.ok(html.includes(label),label);
assert.doesNotMatch(html,/<img>/);
assert.equal(byId("batch-export").disabled,false);
renderOverview();
assert.deepEqual(parseRegression(byId("batch-json").value),stored);
byId("batch-json").oninput();
assert.equal(byId("batch-export").disabled,true);
assert.equal(byId("regression-result").innerHTML,"");
acceptSnapshot({...info,project_root:"project"},false);
renderOverview();
assert.equal(parseRegression(byId("batch-json").value).cases.length,0);
snapshot.modules.roles=false;
renderOverview();
assert.doesNotMatch(byId("view").innerHTML,/运行回归/);
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_history_is_scoped_on_demand_escaped_and_paged_locally(self) -> None:
        self.run_studio_checks(r"""
reply = () => ({user_root:"user", modules:{roles:true}});
await new Promise(resolve => setImmediate(resolve));
renderOverview();
assert.match(byId("view").innerHTML, /请先选择项目路径/);
assert.doesNotMatch(byId("view").innerHTML, /id="route-refresh"/);
acceptSnapshot({user_root:"user",project_root:"project", modules:{roles:true}}, false);
renderOverview();
assert.match(byId("view").innerHTML, /路由历史/);
assert.equal(calls.some(c => c.arguments.operation === "route_history"), false);
const container = byId("route-history");
reply = () => ({entries:[], limit:100});
await byId("route-refresh").onclick();
assert.match(container.innerHTML, /暂无路由记录/);
assert.deepEqual(calls.at(-1),{name:"studio_overview_action",arguments:{...roots,operation:"route_history"}});
const row = {time:"2026-12-16T03:20:00Z",client:"codex",chat:"ab1234",first:"role:<img>",
  signals:["when"],decision:"mention",target:null};
reply = () => ({entries:[...Array(8).fill(row), {...row,decision:"recommend",target:"team:crew"}],limit:100});
await byId("route-refresh").onclick();
const count = calls.length;
assert.match(container.innerHTML,/最近 9 次 · 推荐 1 次/);
const list = byId("route-log");
assert.match(list.innerHTML,/仅提及/);
assert.match(list.innerHTML,/&lt;img&gt;/);
assert.doesNotMatch(list.innerHTML,/<img>|crew/);
byId("route-next").onclick();
assert.match(list.innerHTML,/编队 crew/);
assert.equal(byId("route-next").disabled,true);
byId("route-prev").onclick();
assert.equal(byId("route-prev").disabled,true);
assert.equal(calls.length,count);
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_context_preview_is_manual_scoped_escaped_and_never_submits_edits(self) -> None:
        self.run_studio_checks(r"""
const tick = () => new Promise(resolve => setImmediate(resolve));
const bot = {name:"reader", scope:"user", activation:{mode:"explicit"}, role_md:"", playbook_md:"",
             allow_paths:[], skills:[], knowledge:[], max_lessons:30, core_lessons_limit:20, lessons_md:""};
const team = {name:"panel", scope:"user", activation:{mode:"explicit"}, kind:"panel",
              members:["reader"], shared_state_files:[], actions:{}};
const info = {user_root:"user", modules:{roles:true}, roles:[bot], teams:[team]};
reply = () => info;
await tick();
globalThis.FormData = class extends Map {
  constructor(form) { super(Object.entries(form.values)); }
};
for (const [item, kind] of [[bot, "role"], [team, "team"]]) {
  tab = kind === "role" ? "bots" : "teams";
  editMode = false;
  calls.length = 0;
  if (kind === "role") renderBot(item); else renderTeam(item);
  assert.match(byId("detail").innerHTML, /上下文预览/);
  assert.equal(calls.length, 0);
  const report = {target_type:kind,name:item.name,scope:item.scope,char_budget:7,transport:{context_bytes:8200},
    members:[{name:"reader",scope:"user",lesson_ids:[],prompt_chars:7,budget_limited:true,sections:[
      {kind:"role",status:"partial",start:0,end:7,visible_chars:7,chars:12,excerpt:"<img>",reason:"budget"},
      {kind:"lesson",position:2,status:"omitted",tier:"topic",lesson_id:"L000",reason:"no_match",chars:5,visible_chars:0},
    ]}]};
  if (kind === "team") report.charter = {kind:"charter",status:"full",chars:2,visible_chars:2,start:0,end:2,excerpt:"公约"};
  reply = () => report;
  const form = byId("context-preview");
  form.values = {query:"中文",tags:" one，two, ",char_budget:"7",topic_limit:"0"};
  form.submit({preventDefault() {}});
  await tick();
  assert.deepEqual(calls,[{name:toolFor(tab),arguments:{...roots,name:item.name,scope:"user",
    operation:"context_preview",query:"中文",tags:["one","two"],char_budget:7,topic_limit:0}}]);
  const result = byId("context-result");
  const html = result.innerHTML;
  for (const text of ["&lt;img&gt;","部分进入","未进入","专题未命中","字符预算不足","[0, 7)","MCP 传输未验证"])
    assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /L000|<img>/);
  assert.equal(html.includes("编队公约"),kind === "team");
  form.input();
  assert.equal(result.textContent,"");
  reply = () => ({...report,scope:"project"});
  form.submit({preventDefault() {}});
  await tick();
  assert.match(byId("toast").textContent,/预览与所选定义不符/);
}
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_health_check_is_manual_and_renders_distinct_client_evidence(self) -> None:
        self.run_studio_checks(r"""
reply = () => ({user_root:"user", modules:{roles:true}});
await new Promise(resolve => setImmediate(resolve));
renderOverview();
assert.ok(byId("view").innerHTML.includes("检查专员健康"));
assert.equal(calls.some(c => c.arguments.operation === "role_health"), false);
reply = () => ({context:"not_checked", clients:{codex:{status:"ok",recognition:"unverified"},
    antigravity:{status:"missing",recognition:"unverified"}}, attention:1, items:[
    {name:"ok-role",scope:"project",kind:"role",status:"ok",checks:[]},
    {name:"<reader>",scope:"user",kind:"role",shadowed:true,status:"attention",checks:[
      {check:"index",position:1,status:"missing"},{check:"skill",name:"<manual>",client:"codex",status:"ok",matched_by:"frontmatter"},
      {check:"shortcut_agent",client:"antigravity",status:"client_missing"}]}]});
await byId("role-health").onclick();
assert.deepEqual(calls.at(-1),{name:"studio_overview_action",arguments:{...roots,operation:"role_health",target:"all"}});
const html = byId("health-result").innerHTML;
for (const label of ["未验证","上下文 · 未检查","资料索引 · #1","Codex","Antigravity","&lt;reader&gt;",
                     "&lt;manual&gt;","按声明名匹配","被项目同名定义覆盖","未找到客户端目录"]) assert.ok(html.includes(label), label);
assert.ok(html.indexOf("&lt;reader&gt;") < html.indexOf("ok-role"));
snapshot.modules.roles = false;
renderOverview();
assert.equal(byId("view").innerHTML.includes("检查专员健康"), false);
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_both_shortcut_buttons_require_selection_preview_and_fresh_confirmation(self) -> None:
        self.run_studio_checks(r"""
const info = {user_root:"user", modules:{roles:true}, roles:[{name:"reader",scope:"user"}],
              teams:[{name:"board",scope:"user",members:["reader"]}]};
reply = () => info;
await new Promise(resolve => setImmediate(resolve));
renderOverview();
const dialog = byId("sync-dialog");
const choices = ["role:user:reader","team:user:board"].map(value => ({value,parentElement:{hidden:false}}));
byId("sync-choices").querySelectorAll = () => choices;
const result = byId("sync-report");
const hash = "d".repeat(64);
const setup = () => {
  byId("sync-client").value = "all";
  byId("sync-mode").value = "add";
  byId("sync-kind").value = "all";
  byId("sync-scope").value = "all";
  byId("sync-filter").value = "";
  choices.forEach(c => {c.checked = false; c.parentElement.hidden = false;});
};
const report = args => ({...args,can_apply:true,plan_hash:hash,status:"preview",planned:1,
  written_files:[],removed_files:[],clients:{codex:{status:"ready"},antigravity:{status:"skipped"}},
  files:[{client:"codex",key:"team:user:board",path:"<board>/SKILL.md",status:"planned",
          action:args.mode==="cleanup"?"remove":"add",diff:{sections:["body"],added_lines:1,removed_lines:0}},
         {client:"codex",key:"role:user:reader",path:"manual",status:"kept",action:"modified"}]});
reply = args => args.operation === "sync_apply" ? {...report(args),status:"stale",can_apply:false} : report(args);
for (const id of ["quick-sync","sync-shortcuts"]) {
  calls.length = 0;
  setup();
  dialog.open = false;
  await byId(id).onclick();
  assert.equal(dialog.open,true);
  assert.equal(byId("sync-preview").disabled,true);
  await byId("sync-preview").onclick();
  assert.equal(calls.length,0);
  byId("sync-kind").value = "team";
  byId("sync-kind").onchange();
  byId("sync-all").onclick();
  assert.equal(byId("sync-preview").disabled,false);
  await byId("sync-preview").onclick();
  const base = {...roots,target:"all",mode:"add",selection:["team:user:board"]};
  assert.deepEqual(calls,[{name:"studio_overview_action",arguments:{...base,operation:"sync_preview"}}]);
  for (const text of ["Antigravity","Codex","默认目录未找到","&lt;board&gt;","手工修改","待确认","确认写入"])
    assert.ok(result.innerHTML.includes(text),text);
  const old = byId("sync-apply").onclick;
  byId("sync-clear").onclick();
  await old();
  assert.equal(calls.length,1);
  byId("sync-all").onclick();
  await byId("sync-preview").onclick();
  await byId("sync-apply").onclick();
  assert.deepEqual(calls.at(-1).arguments,{...base,operation:"sync_apply",confirm:true,expected_plan_hash:hash});
  assert.match(result.innerHTML,/计划已变化/);
  await byId("sync-apply").onclick();
  assert.equal(calls.length,3);
}
byId("sync-mode").value = "cleanup";
byId("sync-mode").onchange();
assert.equal(byId("sync-selection").hidden,true);
await byId("sync-preview").onclick();
assert.deepEqual(calls.at(-1).arguments.selection,[]);
byId("confirm-cleanup").checked = false;
await byId("sync-apply").onclick();
assert.equal(calls.at(-1).arguments.operation,"sync_preview");
byId("confirm-cleanup").checked = true;
byId("confirm-cleanup").onchange();
await byId("sync-apply").onclick();
assert.equal(calls.at(-1).arguments.confirm_cleanup,true);
assert.equal(calls.at(-1).arguments.operation,"sync_apply");
reply = () => ({error:"unsupported <action>"});
await byId("sync-preview").onclick();
assert.match(result.innerHTML,/旧服务/);
assert.ok(result.innerHTML.includes("&lt;action&gt;"));
assert.equal(calls.some(c => c.arguments.operation === "sync_shortcuts"),false);
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_studio_requests_and_lesson_conflict_handling(self) -> None:
        self.run_studio_checks(r"""
const info = {user_root:"user", project_root:"project", modules:{roles:true}, roles:[], teams:[], templates:{roles:[]}};
reply = args => ({...info, ...args, status:"preview",plan_hash:"a".repeat(64),can_apply:false,planned:0,
                  files:[],clients:{antigravity:{status:"ready"}, codex:{status:"ready"}}});
const tick = () => new Promise(resolve => setImmediate(resolve));
await tick();
assert.equal(calls[0].arguments.user_only, true);
assert.equal(calls[0].arguments.project_root, null);
assert.equal(byId("toast").textContent, "");
calls.length = 0;
acceptSnapshot(info, false);
await refresh(roots, true);
const bot = {name:"test", scope:"user", lessons_md:"original\n", lessons_hash:"a".repeat(64),
             role_md:"", playbook_md:"",
             activation:{mode:"explicit", when:"", workspaces:[], file_globs:[], priority:0},
             allow_paths:[], skills:[], knowledge:[], core_lessons_limit:20, max_lessons:30,
             backend:null, model:null, effort:null};
await manage("load", bot);
tab = "teams";
await manage("load", bot);
await byId("quick-sync").onclick();
assert.equal(calls.length, 3);  // Opening the selector is local, even on an empty catalog.
byId("sync-mode").value = "cleanup";
byId("sync-mode").onchange();
await byId("sync-preview").onclick();
assert.equal(calls.at(-1).arguments.operation, "sync_preview");
assert.deepEqual(calls.map(c => c.name), [
  "studio_snapshot", "studio_role_manage", "studio_team_manage", "studio_overview_action",
]);
for (const {arguments: args} of calls) {
  assert.equal(args.user_only, true);
  assert.equal(args.project_root, null);
}
await refresh({...roots, project_root: "next"}, false);
assert.equal(calls.at(-1).arguments.user_only, false);
assert.equal(calls.at(-1).arguments.project_root, "next");

tab = "bots";
editMode = true;
renderBot(bot);
const editor = byId("lessons_md");
editor.value = "draft";
const form = byId("bot-editor");
const originalForm = byId("detail").innerHTML;
globalThis.FormData = class extends Map {
  constructor() { super(Object.entries({
    skills:"audit\ncheck", core_lessons_limit:"4", max_lessons:"30", allow_paths:"",
    knowledge_name:"Docs", knowledge_path:"docs", knowledge_summary:"Guide", knowledge_index_file:"",
    lessons_md:editor.value,
  })); }
  getAll(key) { return this.has(key) ? [this.get(key)] : []; }
};
calls.length = 0;
const other = {...bot, lessons_md:"other <session>\n", lessons_hash:"b".repeat(64)};
reply = args => args.operation === "update" ? {error:"Changed", code:"lessons_conflict"} : other;
form.submit({preventDefault() {}});
await tick();
assert.deepEqual(calls.map(c => c.arguments.operation), ["update", "load"]);
assert.equal(calls[0].arguments.expected_lessons_hash, "a".repeat(64));
assert.equal(calls[0].arguments.lessons_md, "draft");
assert.equal(calls[1].arguments.scope, bot.scope);
assert.equal(calls[1].arguments.project_root, "next");
assert.match(byId("toast").textContent, /LESSONS\.md 保存冲突/);
assert.equal(editor.value, "draft");
assert.equal(editor.readOnly, true);
assert.equal(byId("detail").innerHTML, originalForm);
assert.equal(bot.lessons_hash, "a".repeat(64));
assert.match(byId("lesson-conflict").innerHTML, /original/);
assert.match(byId("lesson-conflict").innerHTML, /other &lt;session&gt;/);
assert.equal(byId("lesson-merge").value, other.lessons_md);
form.submit({preventDefault() {}});
await tick();
await byId("consolidate-preview").onclick();
assert.equal(calls.length, 2);
byId("lesson-merge").value += "merged draft";
byId("accept-lesson-merge").onclick();
assert.equal(calls.length, 2);
assert.equal(editor.value, "other <session>\nmerged draft");
assert.equal(editor.readOnly, false);
assert.match(byId("lesson-conflict").innerHTML, /draft/);
assert.equal(bot.lessons_hash, other.lessons_hash);
assert.throws(() => showLessonConflict(bot, form, {...other, scope:"project"}), /同一专员/);
assert.throws(() => showLessonConflict(bot, form, {...other, lessons_hash:undefined}), /同一专员/);
assert.equal(editor.value, "other <session>\nmerged draft");
assert.match(lessonChanges("a\r\n", "a\n"), /原始字节/);
calls.length = 0;
reply = args => args.operation === "update" ? {...bot, lessons_md:editor.value, lessons_hash:"d".repeat(64)}
  : args.operation === "list_candidates" ? {candidates:[]} : {...info, project_root:args.project_root};
form.submit({preventDefault() {}});
await tick();
assert.equal(calls[0].arguments.operation, "update");
assert.equal(calls[0].arguments.expected_lessons_hash, other.lessons_hash);
assert.equal(calls[0].arguments.lessons_md, "other <session>\nmerged draft");
assert.equal(bot.lessons_hash, "d".repeat(64));
editMode=true;
renderBot(bot);
editor.value = bot.lessons_md;
const preview = {before_count:2, after_count:1, source_hash:"source", plan_hash:"plan",
  merge_candidates:[], keep_ids:[], retire_ids:[], conflict_groups:[], stale_candidates:[]};
const current = "c".repeat(64);
let stale = true;
reply = args => {
  if (args.operation === "consolidate_preview") return {...preview, plan_hash:stale ? "old" : "plan"};
  if (args.operation === "consolidate_apply" && stale) {
    stale = false;
    return {error:"LESSONS.md has changed. Refresh the consolidation preview."};
  }
  if (args.operation === "consolidate_apply") return {applied:true, snapshot_id:"snapshot"};
  if (args.operation === "rollback_lessons" && !args.confirm_overwrite)
    return {error:"LESSONS.md has subsequent changes (after=" + "a".repeat(64) + ", current=" + current + "). Provide expected_current_hash and confirm_overwrite=True to overwrite."};
  if (args.operation === "rollback_lessons") return {restored:true, snapshot_id:"snapshot"};
  if (calls.at(-2)?.arguments.operation === "rollback_lessons" && !calls.at(-2).arguments.confirm_overwrite)
    return {...bot, lessons_md:"new <note>"};
  return {...bot, lessons_md:"fresh\n", lessons_hash:"e".repeat(64)};
};
calls.length = 0;
await byId("consolidate-preview").onclick();
assert.deepEqual(calls.map(c => c.arguments.operation), ["consolidate_preview"]);
await byId("consolidate-apply").onclick();
assert.deepEqual(calls.map(c => c.arguments.operation),
  ["consolidate_preview", "consolidate_apply", "consolidate_preview"]);
assert.match(byId("toast").textContent, /重新核对/);
await byId("consolidate-apply").onclick();
assert.equal(calls[3].arguments.expected_source_hash, preview.source_hash);
assert.equal(calls[3].arguments.expected_plan_hash, preview.plan_hash);
assert.equal(editor.value, "fresh\n");
assert.equal(bot.lessons_hash, "e".repeat(64));
await byId("rollback-lessons").onclick();
assert.equal(calls.at(-2).arguments.operation, "rollback_lessons");
assert.equal(calls.at(-2).arguments.confirm_overwrite, undefined);
assert.equal(calls.at(-1).arguments.operation, "load");
assert.match(byId("consolidation").innerHTML, /回滚冲突/);
assert.match(byId("consolidation").innerHTML, /new &lt;note&gt;/);
assert.equal(editor.value, "fresh\n");
await byId("confirm-rollback").onclick();
const retry = calls.filter(c => c.arguments.operation === "rollback_lessons").at(-1).arguments;
assert.equal(retry.expected_current_hash, current);
assert.equal(retry.confirm_overwrite, true);

calls.length = 0;
editor.value = "fresh\r\n";
reply = args => args.operation === "update" ? bot : args.operation === "list_candidates" ? {candidates:[]} : info;
form.submit({preventDefault() {}});
await tick();
assert.equal(calls[0].arguments.operation, "update");
assert.deepEqual(calls[0].arguments, {
  user_root:"user", project_root:"next", user_only:false, name:bot.name, scope:bot.scope, operation:"update",
  skills:["audit", "check"], core_lessons_limit:4,
  knowledge:[{name:"Docs", path:"docs", summary:"Guide", index_file:null}],
});
editMode = true;
renderBot({...bot, lessons_hash:undefined});
assert.equal(editor.readOnly, true);
assert.match(byId("detail").innerHTML, /当前服务未返回经验版本/);
calls.length = 0;
editor.value = "stale";
form.submit({preventDefault() {}});
await tick();
assert.equal(calls.length, 0);
assert.match(byId("toast").textContent, /缺少经验版本/);
editor.value = bot.lessons_md;
form.submit({preventDefault() {}});
await tick();
assert.equal(calls[0].arguments.operation, "update");
assert.ok(!("lessons_md" in calls[0].arguments));
assert.ok(!("expected_lessons_hash" in calls[0].arguments));
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_jobs_and_inbox_interactions(self) -> None:
        self.run_studio_checks(r"""
const tick = () => new Promise(resolve => setImmediate(resolve));
const clickTab = tab => byId("tabs").onclick({target:{closest:() => ({dataset:{tab}})}});
const selectRow = async () => {
  byId("records").onclick({target:{closest:() => ({dataset:{index:"0"}})}});
  await tick();
};
const minimal = {user_root:"user", project_root:null, modules:{roles:true},
                 roles:[], teams:[], templates:{roles:[]}};
reply = () => minimal;
await tick();
assert.equal(byId("toast").textContent, "");
clickTab("overview");
assert.match(byId("view").innerHTML, /定时值守/);
assert.equal(byId("count-inbox").textContent, "0");
clickTab("jobs");
clickTab("inbox");
assert.equal(calls.length, 1);
assert.equal(toolFor("jobs"), "studio_job_manage");
assert.equal(toolFor("inbox"), "studio_inbox_manage");

const job = {scope:"user", job_id:"daily", name:"Daily check",
  schedule:{enabled:true, cron:"0 9 * * 1-5", timezone:"Asia/Shanghai"},
  source:{repo:".", base_branch:"main", watch_branches:["feat/*"], remote:"origin"},
  assignee:{name:"reviewer", target_type:"role"}, notify:{antigravity_conversation:true}};
const meta = {item_id:"inbox-example", title:"First report", job_name:job.name,
  job_id:job.job_id, scope:"user", run_id:"run-check", status:"unread", severity:"attention"};
const base = "a".repeat(40), head = "b".repeat(40);
const report = {base_branch:"main", base_oid:base, repo:".", assignee_context:job.assignee,
  branches:[
    {branch:"feat/one", head_oid:head, merge_status:"clean", changed_files:["src/<draft>.py"]},
    {branch:"feat/bad", head_oid:"c".repeat(40), merge_status:"conflict",
     conflict_paths:["src/conflict.py"], uncertainties:["missing test"]},
  ], pair_conflicts:[{left:"feat/one", right:"feat/bad", status:"skipped_base_conflict",
                      conflict_paths:[]}]};
report.pair_coverage = {planned:1, checked:0, clean:0, conflict:0,
  skipped_base_conflict:1, skipped_budget:0, unknown:0, invalid_rows:0};
const item = {...meta, report, summary:"配对检查 0/1，尚未判定。", review_stage:"reviewed", conversation_prompt:"<untrusted>",
  branch_reviews:[{branch:"feat/one", opinion:"review <img>", reason:"missing guard",
                   cited_lesson_ids:["L001"], uncertainties:["check again"]}]};
const info = {...minimal, modules:{roles:true, jobs:true},
  jobs:[{...job, scope:"project", name:"Hidden job"}, job],
  inbox_items:[{...meta, scope:"project", title:"Hidden report"}, meta],
  inbox_summary:{total:2, unread:2}};
const userRoots = {user_root:"user", project_root:null, user_only:true};
calls.length = 0;
acceptSnapshot(info, true);
clickTab("jobs");
assert.equal(byId("count-jobs").textContent, "1");
assert.equal(byId("count-inbox").textContent, "1");
assert.ok(byId("records").innerHTML.includes("Daily check"));
assert.ok(!byId("records").innerHTML.includes("Hidden job"));
byId("new-item").onclick();
assert.ok(!byId("detail").innerHTML.includes('value="project"'));
let previewOk = false;
let repoIdentity = "1".repeat(64);
let currentJob = job;
reply = args => {
  if (!args.operation) return info;
  if (args.operation === "load") return currentJob;
  if (args.operation === "sync_antigravity")
    return {display_name:"Synced name", sidecar_path:"daily/sidecar.json", dashboard_url:"sidecar://dashboard"};
  if (args.operation === "run_now") return {...meta, report, summary:item.summary, inbox_item_id:meta.item_id};
  if (args.operation === "merge_preview")
    return {can_merge:previewOk, merged:false, base_oid:base, branches:["feat/one"],
            target_oid:"d".repeat(40), repo_identity:repoIdentity};
  if (args.operation === "merge_apply") return {merged:true, new_head_oid:"e".repeat(40)};
  if (args.operation === "list") return {items:[meta], total:1, limit:20, offset:0};
  if (args.operation === "show") return item;
  if (args.operation === "mark") {
    meta.status = args.status;
    return {...item, status:args.status};
  }
  throw new Error("Unexpected operation " + args.operation);
};
await selectRow();
assert.deepEqual(calls.at(-1), {name:"studio_job_manage",
  arguments:{...userRoots, operation:"load", scope:"user", job_id:"daily"}});
for (const text of ["0 9 * * 1-5", "Asia/Shanghai", "main", "feat/*", "isolate-only"])
  assert.ok(byId("detail").innerHTML.includes(text), text);
await byId("sync-antigravity").onclick();
assert.equal(calls.at(-1).arguments.operation, "sync_antigravity");
for (const text of ["Synced name", "daily/sidecar.json", "sidecar://dashboard"])
  assert.ok(byId("sidecar-result").innerHTML.includes(text), text);
await byId("run-now").onclick();
assert.ok(calls.some(c => c.arguments.operation === "run_now"));
assert.ok(byId("job-report").innerHTML.includes("src/conflict.py"));
assert.match(byId("job-report").innerHTML, /配对检查 0\/1/);
const result = byId("merge-controls");
assert.ok(result.innerHTML.includes('value="feat/one"'));
assert.ok(!result.innerHTML.includes('value="feat/bad"'));
let picked = ["feat/one"];
byId("merge-choices").querySelectorAll = () => picked.map(value => ({value}));
await byId("merge-preview").onclick();
assert.ok(!byId("merge-plan").innerHTML?.includes('id="merge-apply"'));
previewOk = true;
for (repoIdentity of [undefined, "", 123]) {
  await byId("merge-preview").onclick();
  assert.match(byId("toast").textContent, /仓库标识/);
  assert.equal(byId("merge-plan").hidden, true);
  assert.ok(!byId("merge-plan").innerHTML.includes('id="merge-apply"'));
}
repoIdentity = "2".repeat(64);
await byId("merge-preview").onclick();
const tips = {...userRoots, job_id:"daily", scope:"user", expected_base_oid:base,
              branch_oids:{"feat/one":head}};
assert.deepEqual(calls.at(-1).arguments, {...tips, operation:"merge_preview"});
assert.ok(byId("merge-plan").innerHTML.includes('id="merge-apply"'));
await byId("merge-apply").onclick();
assert.equal(calls.at(-1).arguments.operation, "merge_preview");
byId("confirm-merge").checked = true;
picked = ["feat/bad"];
byId("merge-choices").onchange();
assert.ok(!byId("merge-plan").innerHTML.includes('id="merge-apply"'));
const count = calls.length;
await byId("merge-preview").onclick();
assert.equal(calls.length, count);
picked = ["feat/one"];
await byId("merge-preview").onclick();
currentJob = {...job, source:{...job.source, repo:"different-repo"}};
byId("confirm-merge").checked = true;
byId("confirm-merge").onchange();
await byId("merge-apply").onclick();
assert.equal(calls.some(c => c.arguments.operation === "merge_apply"), false);
assert.match(byId("toast").textContent, /配置已变更/);
currentJob = job;
repoIdentity = "3".repeat(64);
await byId("merge-preview").onclick();
assert.equal(byId("confirm-merge").checked, false);
byId("confirm-merge").checked = true;
byId("confirm-merge").onchange();
await byId("merge-apply").onclick();
assert.deepEqual(calls.filter(c => c.arguments.operation === "merge_apply"), [
  {name:"studio_job_manage", arguments:{...tips, operation:"merge_apply",
    expected_repo_identity:repoIdentity, confirm_merge:true}},
]);

clickTab("inbox");
assert.ok(byId("records").innerHTML.includes("First report"));
assert.ok(!byId("records").innerHTML.includes("Hidden report"));
assert.ok(!calls.some(c => c.arguments.operation === "show"));
await byId("inbox-unread").onclick();
assert.equal(calls.at(-1).arguments.status, "unread");
assert.equal(calls.at(-1).arguments.scope, "user");
await selectRow();
assert.deepEqual(calls.at(-1), {name:"studio_inbox_manage",
  arguments:{...userRoots, operation:"show", item_id:meta.item_id}});
for (const text of ["src/&lt;draft&gt;.py", "src/conflict.py", "基线问题，未检查", "review &lt;img&gt;",
                    "missing guard", "L001", "check again", "missing test", "clean", "conflict"])
  assert.ok(byId("detail").innerHTML.includes(text), text);
assert.ok(!byId("detail").innerHTML.includes("<img>"));
let copied;
Object.defineProperty(globalThis, "navigator", {value:{clipboard:{writeText:text => { copied = text; }}}});
await byId("copy-continuation").onclick();
for (const text of [meta.item_id, "reviewer", "isolate-only"])
  assert.ok(copied.includes(text), text);
assert.ok(!copied.includes("<untrusted>"));
assert.ok(!copied.includes("feat/one"));
assert.match(copied, /配对检查 0\/1.*尚未判定.*1 组因基线问题跳过/);
const pairHit = {...report, pair_conflicts:[
  {left:"one", right:"other", status:"conflict", conflict_paths:["pair.txt"]}]};
assert.match(renderReport({...item, report:pairHit}), /one × other · 冲突 pair.txt/);
const legacy = {...item, original_summary:"old <review>"};
assert.match(renderReport(legacy), /原始摘要与复核备注.*[\s\S]*old &lt;review&gt;/);
for (const invalid of [null, {checked:-1}, {checked:1}, {planned:10}, {checked:"1"},
                       {invalid_rows:1.5}, {unknown: "copy <unsafe>"}, {clean:NaN}]) {
  const invalidReport = {...report, pair_coverage:invalid && {...report.pair_coverage, ...invalid}};
  renderInboxItem({...item, report:invalidReport}, "", 0);
  await byId("copy-continuation").onclick();
  assert.match(copied, /覆盖未知/);
  assert.doesNotMatch(copied, /未发现|0\/1|<unsafe>|<untrusted>|feat\/one/);
}
const mixed = {...report, branches:Array.from("abcde", branch => ({branch})), pair_coverage:{
  planned:10,checked:4,clean:3,conflict:1,skipped_base_conflict:4,skipped_budget:2,unknown:0,invalid_rows:0}};
assert.match(pairCoverageText(mixed), /4\/10.*3 组无冲突.*1 组冲突.*4 组因基线问题.*2 组因检查次数限制/);
renderInboxItem(item, "", 0);
await byId("mark-read").onclick();
assert.deepEqual(calls.find(c => c.arguments.operation === "mark"), {name:"studio_inbox_manage",
  arguments:{...userRoots, operation:"mark", item_id:meta.item_id, status:"read"}});
assert.equal(byId("count-inbox").textContent, "0");
assert.equal(byId("count-inbox").hidden, true);
for (const {arguments:args} of calls) {
  assert.equal(args.user_only, true);
  assert.equal(args.project_root, null);
}
calls.length = 0;
acceptSnapshot({...info, modules:{jobs:false}}, true);
for (const panel of ["jobs", "inbox"]) {
  showTab(panel);
  assert.match(byId("view").innerHTML, /jobs.*禁用/);
  assert.ok(!byId("view").innerHTML.includes("<button"));
  await assert.rejects(manage(panel === "jobs" ? "delete" : "mark", panel === "jobs" ? job : item), /禁用/);
}
assert.equal(calls.length, 0);
clearTimeout(toastTimer);
""")

    @unittest.skipUnless(shutil.which("node"), "Studio interaction checks use the Node build runtime")
    def test_job_editor_scope_and_inbox_paging(self) -> None:
        self.run_studio_checks(r"""
const tick = () => new Promise(resolve => setImmediate(resolve));
const info = {user_root:"user", project_root:null, modules:{jobs:true, roles:true},
  roles:[], teams:[], templates:{roles:[]}, jobs:[], inbox_summary:{total:21},
  inbox_items:Array.from({length:20}, (_,i) => ({scope:"user", title:"Report " + i, status:"read"}))};
let current;
reply = args => {
  if (!args.operation) return {...info, project_root:args.project_root};
  if (args.operation === "create" || args.operation === "update") {
    current = args;
    info.jobs = [current];
    return current;
  }
  if (args.operation === "delete") {
    info.jobs = [];
    return {deleted:true};
  }
  if (args.operation === "list")
    return {items:[{title:"Older report", scope:"project", status:"archived"}], offset:20, total:21, limit:20};
  throw new Error(args.operation);
};
await tick();
showTab("jobs");
byId("new-item").onclick();
const values = {job_id:"qa", name:"Queue", scope:"project", target_type:"team", assignee_name:"audit",
  repo:"repo", cron:"0 9 * * *", timezone:"UTC", enabled:"on", base_branch:"trunk", remote:"origin",
  watch_branches:"feat/*\r\nfix/*", authors:"Lee", match_mode:"or", fetch:"on", max_branches:"10",
  inbox:"on", antigravity_conversation:"on"};
globalThis.FormData = class extends Map {
  constructor() { super(Object.entries(values)); }
};
const save = async () => {
  byId("job-editor").submit({preventDefault() {}});
  await tick();
};
await save();
assert.equal(current.operation, "create");
assert.equal(current.scope, "user");
assert.deepEqual(current.assignee, {target_type:"team", name:"audit", scope:null});
assert.deepEqual(current.source, {kind:"git-branches", repo:"repo", base_branch:"trunk", remote:"origin",
  watch_branches:["feat/*","fix/*"], authors:["Lee"], match_mode:"or", fetch:true, max_branches:10});
assert.deepEqual(current.schedule, {cron:"0 9 * * *", timezone:"UTC", enabled:true, reuse_conversation:false});
assert.deepEqual(current.notify, {inbox:true, antigravity_conversation:true});
byId("toggle-edit").onclick();
delete values.enabled;
values.job_id = "other";
await save();
assert.equal(current.operation, "update");
assert.equal(current.job_id, "qa");
assert.equal(current.scope, "user");
assert.equal(current.schedule.enabled, false);
assert.ok(byId("records").innerHTML.includes("已暂停"));
const remove = byId("delete-item");
remove.onclick();
assert.equal(calls.some(c => c.arguments.operation === "delete"), false);
remove.onclick();
await tick();
assert.deepEqual(calls.find(c => c.arguments.operation === "delete").arguments, {
  operation:"delete", job_id:"qa", scope:"user", project_root:null, user_root:"user", user_only:true,
});
assert.equal(byId("count-jobs").textContent, "0");
await refresh({...roots, project_root:"project"}, false);
showTab("jobs");
byId("new-item").onclick();
assert.ok(byId("detail").innerHTML.includes('value="project"'));
await save();
assert.equal(current.scope, "project");
assert.equal(current.project_root, "project");
assert.equal(current.user_only, false);
showTab("inbox");
await byId("inbox-next").onclick();
assert.deepEqual(calls.at(-1).arguments, {operation:"list", project_root:"project", user_root:"user",
  user_only:false, limit:20, offset:20});
assert.match(byId("records").innerHTML, /Older report/);
assert.match(byId("records").innerHTML, /已归档/);
// A delivery between the snapshot's page and summary queries can increase the count.
acceptSnapshot({...info, inbox_items:info.inbox_items.slice(0,1), inbox_summary:{total:2}}, true);
nodes.set("inbox-next", null);
showTab("inbox");
assert.match(byId("records").innerHTML, /Report 0/);
assert.ok(!byId("view").innerHTML.includes('id="inbox-next"'));
clearTimeout(toastTimer);
""")

    def test_studio_and_plugin_pass_secret_guard(self) -> None:
        studio = REPO_ROOT / "ui" / "studio"
        for name in ("package.json", "build.mjs", "src/template.html", "src/styles.css", "src/main.js"):
            with self.subTest(source=name):
                self.assertTrue((studio / name).is_file())
        resource = resources.files("agent_workshop.mcp_server").joinpath("ui", "studio.html")
        with resources.as_file(resource) as asset:
            for path in (REPO_ROOT / "plugins" / "antigravity", studio, asset):
                with self.subTest(path=path.name):
                    report = scan_path(path)
                    self.assertGreater(report.scanned_files, 0)
                    self.assertTrue(report.clean, report.to_dict())


if __name__ == "__main__":
    unittest.main()
