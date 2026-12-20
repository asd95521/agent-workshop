"""Health diagnostics must be isolated, explicit and free of persistent side effects."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core.config import AppConfig, ConfigError, SecretGuardConfig, load_config
from agent_workshop.mcp_server.health import check_role_health
from agent_workshop.mcp_server.studio import sync_client_shortcuts
from agent_workshop.roles import create_role, create_team, load_role, update_role


class RoleHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project, self.user = self.root / "project", self.root / "user"
        self.cfg = AppConfig(self.root / "state")
        self.plugin = self.root / "plugin"
        self.skills = self.root / "codex/skills"
        self.roots = {"project_root": self.project, "user_root": self.user}
        self.targets = {"plugin_dir": self.plugin, "codex_skills_dir": self.skills}

    def install(self):
        self.plugin.mkdir()
        (self.plugin / "plugin.json").write_bytes(b"{}")
        self.skills.mkdir(parents=True)
        sync_client_shortcuts(self.cfg, target="all", **self.roots, **self.targets)

    def tree(self):
        return {p: (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
                for p in self.root.rglob("*")}

    def report(self, **options):
        before = self.tree()
        result = check_role_health(self.cfg, **self.roots, **self.targets, **options)
        self.assertEqual(before, self.tree())
        self.assertNotIn(self.root.name, json.dumps(result))
        return result

    @staticmethod
    def row(report, name, scope="project", kind="role"):
        return next(i for i in report["items"] if (i["name"], i["scope"], i["kind"]) == (name, scope, kind))

    @staticmethod
    def status(row, check, **where):
        return [c["status"] for c in row["checks"]
                if c["check"] == check and all(c.get(k) == v for k, v in where.items())]

    def test_shadowing_missing_members_and_broken_manifests_are_independent(self):
        for name in ("good", "broken", "missing"):
            for scope in ("user", "project"):
                create_role(name, scope=scope, **self.roots)
        create_role("unreadable", **self.roots)
        create_team("review", scope="user", members=["good", "broken", "missing", "absent"], **self.roots)
        self.install()
        roles = self.project / ".agent-workshop/roles"
        (roles / "broken/role.toml").write_bytes(b"bad = [private-data")
        (roles / "missing/role.toml").unlink()
        (roles / "unreadable/ROLE.md").write_bytes(b"\xff")
        (roles / "unreadable/PLAYBOOK.md").unlink()
        (roles / "unreadable/LESSONS.md").write_bytes(b"<!-- agent-workshop:lessons:bad -->")
        (self.user / "teams/review/TEAM.md").unlink()
        report = self.report()
        self.assertNotIn("private-data", json.dumps(report))
        self.assertEqual(self.row(report, "good")["status"], "ok")
        self.assertTrue(self.row(report, "good", "user")["shadowed"])
        self.assertEqual(self.row(report, "broken", "user")["status"], "ok")
        self.assertEqual(self.status(self.row(report, "broken"), "manifest"), ["invalid"])
        self.assertEqual(self.status(self.row(report, "missing"), "manifest"), ["missing"])
        self.assertFalse(self.row(report, "missing", "user")["shadowed"])
        row = self.row(report, "unreadable")
        self.assertEqual(self.status(row, "ROLE.md"), ["invalid"])
        self.assertEqual(self.status(row, "PLAYBOOK.md"), ["missing"])
        self.assertEqual(self.status(row, "LESSONS.md"), ["invalid"])
        team = self.row(report, "review", "user", "team")
        self.assertEqual(self.status(team, "TEAM.md"), ["missing"])
        self.assertEqual(self.status(team, "member", scope="project"), ["ok", "invalid"])
        self.assertEqual(self.status(team, "member", scope="user"), ["ok"])
        self.assertEqual(self.status(team, "member", name="absent"), ["missing"])

    def test_only_declared_indices_are_opened_and_contents_are_never_read(self):
        docs = self.project / "manuals"
        docs.mkdir(parents=True)
        index = docs / "index.md"
        index.write_bytes(b"unread content")
        other = docs / "unrelated.txt"
        other.write_bytes(b"do not open")
        directory = dict(path="manuals", name="local", summary="internal-reference")
        create_role("reader", knowledge=[directory, dict(directory, index_file="index.md")], **self.roots)
        opened = []
        original = Path.open

        def open_index(path, *args, **kwargs):
            if path.is_relative_to(docs):
                self.assertEqual((path, args), (index, ("rb",)))
                opened.append(path)
                return nullcontext(object())  # Any read attempt would fail.
            return original(path, *args, **kwargs)

        def inspect():
            result = check_role_health(self.cfg, **self.roots, **self.targets)
            self.assertNotIn("internal-reference", json.dumps(result))
            row = self.row(result, "reader")
            self.assertEqual(self.status(row, "knowledge"), ["ok", "ok"])
            return self.status(row, "index")

        with patch.object(Path, "open", open_index):
            self.assertEqual(inspect(), ["ok"])
        self.assertEqual(opened, [index])
        with patch.object(Path, "open", lambda p, *a, **k: self.reject(p) if p == index else original(p, *a, **k)):
            self.assertEqual(inspect(), ["denied"])
        index.unlink()
        self.assertEqual(inspect(), ["missing"])
        self.assertEqual(load_role("reader", **self.roots).name, "reader")
        index.mkdir()
        self.assertEqual(inspect(), ["wrong_type"])

    @staticmethod
    def reject(path):
        raise PermissionError(str(path))

    def test_invalid_knowledge_paths_do_not_hide_valid_sources(self):
        create_role("reader", **self.roots)
        (self.project / "folder").mkdir()
        (self.project / "file").write_bytes(b"private data")
        manifest = self.project / ".agent-workshop/roles/reader/role.toml"
        with manifest.open("a", encoding="utf-8") as f:
            for path in ("//example.invalid/share", "../external", "folder", "absent", "file"):
                f.write(f'\n[[knowledge]]\npath = "{path}"\nname = "ref"\nsummary = "source"\n')
        report = self.report()
        self.assertEqual(self.status(self.row(report, "reader"), "knowledge"),
                         ["network", "outside", "ok", "missing", "wrong_type"])
        self.assertNotIn("example.invalid", json.dumps(report))
        self.assertFalse(self.cfg.state_dir.exists())
        self.assertFalse(self.plugin.exists())
        self.assertFalse(self.skills.parent.exists())

    def test_out_of_bounds_index_keeps_directory_evidence_and_missing_parent_is_not_opened(self):
        create_role("reader", **self.roots)
        (self.project / "docs").mkdir()
        manifest = self.project / ".agent-workshop/roles/reader/role.toml"
        with manifest.open("a", encoding="utf-8") as f:
            for path, index in (("docs", "../outside"), ("absent", "index.md"), ("docs", "//example.invalid/s")):
                f.write(f'\n[[knowledge]]\npath = "{path}"\nindex_file = "{index}"\nname = "ref"\nsummary = "local"\n')
        row = self.row(self.report(), "reader")
        self.assertEqual(self.status(row, "knowledge"), ["ok", "missing", "ok"])
        self.assertEqual(self.status(row, "index"), ["outside", "not_checked", "network"])

    def test_skills_checked_by_client_without_opening_manuals_or_creating_shortcuts(self):
        create_role("reader", skills=["lookup", "unknown", "../unsafe", "shared"], **self.roots)
        result = self.report()
        row = self.row(result, "reader")
        self.assertEqual(self.status(row, "skill", position=1), ["unverified", "unverified"])
        self.assertEqual(self.status(row, "shortcut_agent"), ["client_missing"])
        self.assertNotIn("../unsafe", json.dumps(result))
        self.install()
        for directory in (self.skills / "lookup", self.project / ".agents/skills/shared"):
            directory.mkdir(parents=True)
            (directory / "SKILL.md").write_bytes(b"\xff")
        result = self.report()
        row = self.row(result, "reader")
        self.assertEqual(self.status(row, "skill", client="codex"), ["ok", "missing", "invalid", "ok"])
        self.assertEqual(self.status(row, "skill", client="antigravity"), ["missing", "missing", "invalid", "ok"])
        self.assertEqual(self.status(row, "skill", source="project"), ["ok", "ok"])
        self.assertEqual(self.status(row, "shortcut_skill"), ["ok", "ok"])
        self.assertEqual(result["context"], "not_checked")
        self.assertTrue(all(item["recognition"] == "unverified" for item in result["clients"].values()))

    @staticmethod
    def link(link, target):
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            import _winapi
            _winapi.CreateJunction(str(target), str(link))

    def test_user_skill_link_requires_pinned_physical_directory(self):
        create_role("reader", skills=["manual", "nested", "missing"], **self.roots)
        self.install()
        shared = self.root / "shared"
        (shared / "manual").mkdir(parents=True)
        (shared / "manual/SKILL.md").write_bytes(b"manual")
        self.link(self.user / "skills", shared)
        self.link(shared / "nested", shared / "manual")
        config = self.root / "settings.toml"
        for pin, want in ((None, "unsafe"), (self.root / "wrong", "unsafe"), (shared, "ok")):
            config.write_text("[roles]\n" + (f'skill_link_target = "{pin.as_posix()}"' if pin else ""),
                              encoding="utf8")
            self.cfg = load_config(config_path=config)
            row = self.row(self.report(), "reader")
            self.assertEqual(self.status(row, "skill", position=1), [want] * 2)
            self.assertEqual(self.status(row, "skill", position=2), ["unsafe"] * 2)
        self.assertEqual(self.status(row, "skill", position=3), ["missing"] * 2)
        self.link(self.skills / "manual", shared / "manual")
        self.link(self.project / ".agents/skills", shared)
        self.assertEqual(self.status(self.row(self.report(), "reader"), "skill", position=1),
                         ["ok", "ok"])  # Evidence must still come from the user root.
        self.assertEqual(self.status(self.row(self.report(), "reader"), "skill", source="user"),
                         ["ok", "ok"])

    def test_project_cannot_pin_a_skill_directory_or_redirect_scans(self):
        self.project.mkdir()
        project_config = self.project / ".agent-workshop.toml"
        project_config.write_text(f'[roles]\nskill_link_target = "{self.root.as_posix()}"', encoding="utf8")
        with self.assertRaisesRegex(ConfigError, "skill_link_target"):
            load_config(project_root=self.project)
        config = self.root / "user.toml"
        for target in ("relative", "//server/share", self.root.as_posix() + "/../other", 1):
            config.write_text("[roles]\nskill_link_target = " + json.dumps(target), encoding="utf8")
            with self.assertRaisesRegex(ConfigError, "skill_link_target"):
                load_config(config_path=config)

    def test_declared_skill_name_is_local_bounded_and_unique(self):
        from agent_workshop.mcp_server import health

        create_role("reader", skills=["reference", "alias", "duplicate", "incomplete"], **self.roots)
        self.install()
        common = self.user / "skills"
        for folder, body in (
            ("reference", b"unchanged"),
            ("folder", b"\xef\xbb\xbf---\r\nname: 'alias' # index\r\n---\r\nprivate note"),
            ("another", b'---\nname: "duplicate"\n---\n'),
            ("third", b"---\nname: duplicate\n---\n"),
            ("bad", b"---\nname: incomplete\n" + b"x" * 8200 + b"\n---\n"),
        ):
            (common / folder).mkdir(parents=True)
            (common / folder / "SKILL.md").write_bytes(body)
        with patch.object(health, "_declared_skills", wraps=health._declared_skills) as scan:
            result = self.report()
        self.assertEqual(sum(c.args[0] == common for c in scan.call_args_list), 1)
        row = self.row(result, "reader")
        self.assertEqual(self.status(row, "skill", client="codex"),
                         ["ok", "ok", "collision", "missing"])
        self.assertEqual(self.status(row, "skill", matched_by="frontmatter"), ["ok", "ok"])
        self.assertNotIn("private note", json.dumps(result))
        (common / "folder/SKILL.md").write_bytes(b"---\nname: alias\nname: second\n---\n")
        self.assertEqual(self.status(self.row(self.report(), "reader"), "skill", position=2),
                         ["missing", "missing"])

    def test_header_lookup_never_uses_linked_siblings_or_body_text(self):
        create_role("reader", skills=["alias"], **self.roots)
        self.install()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_bytes(b"---\nname: alias\n---\n")
        self.link(self.skills / "redirect", outside)
        for folder, body in (
            ("body", b"---\nname: another\n---\nname: alias\n"),
            ("nested", b"---\nsection:\n  name: alias\n---\n"),
            ("unfinished", b"---\nname: alias\n"),
            ("plain", b"name: alias\n"),
        ):
            (self.skills / folder).mkdir()
            (self.skills / folder / "SKILL.md").write_bytes(body)
        self.assertEqual(self.status(self.row(self.report(), "reader"), "skill"), ["missing"] * 2)

    def test_client_health_uses_the_same_scoped_names_and_integrity_as_sync(self):
        create_role("review", scope="user", **self.roots)
        create_team("review", scope="user", members=["review"], **self.roots)
        create_role("r" * 64, **self.roots)
        self.install()
        self.assertEqual(self.report()["attention"], 0)
        agent = self.plugin / "agents/review.md"
        agent.write_bytes(agent.read_bytes() + b"local edit")
        skill = self.plugin / "skills/review/SKILL.md"
        skill.write_bytes(re.sub(rb"<!-- agent-workshop-sync-sha256: .+? -->\n", b"", skill.read_bytes()))
        update_role("review", description="Changed", scope="user", **self.roots)
        row = self.row(self.report(), "review", "user")
        self.assertEqual(self.status(row, "shortcut_agent"), ["modified"])
        self.assertEqual(self.status(row, "shortcut_skill", client="antigravity"), ["unsigned"])
        self.assertEqual(self.status(row, "shortcut_skill", client="codex"), ["outdated"])
        self.assertEqual(self.row(self.report(), "review", "user", "team")["status"], "ok")
        create_role("team-review", scope="user", **self.roots)
        single = self.report(target="codex")
        self.assertEqual(set(single["clients"]), {"codex"})
        for row in (self.row(single, "team-review", "user"), self.row(single, "review", "user", "team")):
            self.assertEqual(self.status(row, "shortcut_skill"), ["collision"])

    def test_diagnostics_never_echo_private_content_or_error_paths(self):
        create_role("masked-name", **self.roots)
        create_role("reader", playbook_md="masked-content", **self.roots)
        create_role("other", **self.roots)
        self.cfg = AppConfig(self.cfg.state_dir, secret_guard=SecretGuardConfig(extra_patterns=("masked-",)))
        report = self.report()
        self.assertNotIn("masked-", json.dumps(report))
        self.assertEqual(self.status(self.row(report, ""), "manifest"), ["blocked"])
        self.assertEqual(self.status(self.row(report, "reader"), "PLAYBOOK.md"), ["blocked"])
        self.assertEqual(self.status(self.row(report, "other"), "manifest"), ["ok"])
