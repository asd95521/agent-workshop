"""Compare the visible context evidence with the same saved snapshots used by sessions."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.roles import (
    RolesError, build_role_context, create_role, create_team, load_role, preview_context, update_role,
)
from agent_workshop.roles.session import _resolve_target


class ContextPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.user = self.root / "user"
        self.roots = {"user_root": self.user, "project_root": self.project}

    def tree(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def test_section_boundaries_track_prompt_instead_of_metadata(self):
        create_role("r", role_md="  检查🚀\r\n边界 ", playbook_md=" 方法 ",
                    skills=["lookup", "audit  "], lessons_md="手写经验",
                    knowledge=[dict(name="规范", path="ref", index_file="目录.md", summary="核对术语"),
                               dict(name="示例", path="cases", summary="示例清单")], **self.roots)
        role = load_role("r", **self.roots)
        whole = build_role_context(role)["prompt"]
        self.assertIn("检查🚀\n边界\n\n方法\n\n## Bound Skills\n\n- lookup\n- audit\n\n", whole)
        self.assertIn("- 规范 (ref/目录.md) — 核对术语\n- 示例 (cases) — 示例清单", whole)
        before = self.tree()
        for budget in [0, 1, 3, 8, whole.index("lookup") + 1, whole.index("目录") + 1,
                       whole.index("手写") + 1, len(whole), 16000]:
            with self.subTest(budget=budget):
                actual = build_role_context(role, char_budget=budget)
                self.assertEqual(len(actual["skills"]), 2)
                self.assertEqual(len(actual["knowledge_sources"]), 2)
                result = preview_context("role", "r", scope="project", char_budget=budget, **self.roots)
                row, = result["members"]
                self.assertEqual(row["prompt_chars"], len(actual["prompt"]))
                self.assertEqual(row["lesson_ids"], [])
                self.assertEqual([x["kind"] for x in row["sections"]], [
                    "role", "playbook", "skills", "skill", "skill", "knowledge", "index", "index", "handwritten",
                ])
                for part in row["sections"]:
                    if part["status"] == "omitted":
                        self.assertIsNone(part["start"])
                        self.assertIsNone(part["end"])
                        self.assertNotIn("excerpt", part)
                    else:
                        visible = actual["prompt"][part["start"]:part["end"]]
                        self.assertEqual(part["visible_chars"], len(visible))
                        if "excerpt" in part:
                            self.assertEqual(part["excerpt"], visible)
                if budget == 0:
                    self.assertTrue(all(x["reason"] == "budget" for x in row["sections"]))
                if budget == 8:
                    self.assertNotIn("lookup", json.dumps(result))
                    self.assertNotIn("目录", str(result))
                if budget == whole.index("目录") + 1:
                    first, last = [part for part in row["sections"] if part["kind"] == "index"]
                    self.assertEqual((first["status"], first["excerpt"]), ("partial", "- 规范 (ref/目"))
                    self.assertEqual(last["status"], "omitted")
        self.assertEqual(self.tree(), before)

    def test_team_pins_the_charter_but_resolves_members_in_session_order(self):
        for scope in ("project", "user"):
            create_role("editor", scope=scope, role_md=scope, **self.roots)
            create_team("review", scope=scope, members=["editor", "other"], team_md=f"{scope} 公约", **self.roots)
        create_role("other", scope="user", role_md="补充", **self.roots)
        state = self.root / "state"
        state.mkdir()
        (state / "history.json").write_bytes(b"untouched")
        before = self.tree()
        direct = preview_context("role", "editor", scope="user", **self.roots)
        self.assertEqual(direct["members"][0]["sections"][0]["excerpt"], "user")
        team = preview_context("team", "review", scope="user", **self.roots)
        self.assertEqual(team["charter"]["excerpt"], "user 公约")
        self.assertEqual([(m["name"], m["scope"]) for m in team["members"]],
                         [("editor", "project"), ("other", "user")])
        _, actual = _resolve_target("team", "review", scope="user", state_dir=state,
                                    query="", tags=[], **self.roots)
        self.assertEqual(team["transport"]["context_bytes"],
                         len(json.dumps(actual, ensure_ascii=False, indent=2).encode()))
        for member, ctx in zip(team["members"], actual["members_context"], strict=True):
            self.assertEqual(member["prompt_chars"], len(ctx["prompt"]))
            self.assertTrue(ctx["prompt"].startswith(member["sections"][0]["excerpt"]))
        tiny = preview_context("team", "review", scope="user", char_budget=0, **self.roots)
        self.assertEqual(tiny["charter"], team["charter"])
        self.assertEqual([m["prompt_chars"] for m in tiny["members"]], [0, 0])
        self.assertEqual(self.tree(), before)

    def test_no_material_body_opens_and_excerpts_hide_private_paths_before_clipping(self):
        docs = self.root / "Private folder"
        docs.mkdir()
        (docs / "index.md").write_bytes(b"unread content")
        create_role("reader", scope="user", role_md="注意 C:\\private folder\\file.md\n继续。\n• 普通项目\nhttps://example.org/guide",
                    playbook_md="位置 /home/private folder/item\npath:/private/guide\n" + "长" * 240,
                    knowledge=[dict(name="资料", path=str(docs), index_file="index.md", summary="手册")],
                    **self.roots)
        create_team("group", scope="user", members=["reader"],
                    team_md="目录 \\\\server\\share\\private folder\n公约", **self.roots)
        real_open = Path.open

        def check(path, *args, **kwargs):
            self.assertFalse(path.is_relative_to(docs))
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", check):
            for budget in (4, 12, 16000):
                report = preview_context("team", "group", scope="user", char_budget=budget, **self.roots)
                for hidden in ("private", "Private", "server", self.root.name, "unread content", "C:"):
                    self.assertNotIn(hidden, str(report))
                self.assertIn("路径已隐藏", str(report))
        role, playbook = report["members"][0]["sections"][:2]
        self.assertIn("• 普通项目", role["excerpt"])
        self.assertIn("https://example.org/guide", role["excerpt"])
        self.assertIn("继续。", role["excerpt"])
        self.assertIn("path:[路径已隐藏]", playbook["excerpt"])
        self.assertTrue(playbook["excerpt_shortened"])
        self.assertEqual(playbook["status"], "full")

    def test_secret_guard_checks_unseen_members_and_query_before_returning_anything(self):
        create_role("a", **self.roots)
        create_role("b", role_md="safe" * 6000 + "blocked-value", **self.roots)
        create_team("group", members=["a", "b"], **self.roots)
        create_team("unsafe", members=["a"], team_md="ok" * 250 + "blocked-value", **self.roots)
        create_team("broken", members=["absent"], **self.roots)
        before = self.tree()
        for kind, name, fields in [
            ("role", "b", {}), ("team", "group", {}), ("team", "unsafe", {}), ("team", "broken", {}),
            ("role", "a", {"query": "blocked-value"}), ("role", "a", {"tags": ["blocked-value"]}),
        ]:
            with self.subTest(name=name), self.assertRaises(RolesError) as caught:
                preview_context(kind, name, scope="project", char_budget=0,
                                extra_patterns=("blocked-value",), **fields, **self.roots)
            self.assertNotIn("blocked-value", str(caught.exception))
            self.assertNotIn(self.root.name, str(caught.exception))
        self.assertEqual(self.tree(), before)

    def test_context_bytes_do_not_guess_delivery_of_a_complete_session_receipt(self):
        create_role("r", role_md="中文", **self.roots)
        report = preview_context("role", "r", scope="project", **self.roots)
        base = report["transport"]["context_bytes"]
        for size in (8192, 8193):
            update_role("r", role_md="中文" + "x" * (size - base), **self.roots)
            result = preview_context("role", "r", scope="project", **self.roots)
            self.assertEqual(result["transport"], {"context_bytes": size, "status": "unverified"})
            self.assertFalse(result["members"][0]["budget_limited"])
            self.assertNotIn("context_deferred", result)

    def test_rejects_invalid_scope_and_limits(self):
        create_role("r", **self.roots)
        for fields in ({"scope": "auto"}, {"scope": None}, {"char_budget": -1}, {"char_budget": True},
                       {"topic_limit": False}, {"topic_limit": -1}, {"tags": "raw"}, {"query": 1}):
            with self.subTest(fields=fields), self.assertRaises(RolesError):
                preview_context("role", "r", **{"scope": "project", **fields}, **self.roots)
