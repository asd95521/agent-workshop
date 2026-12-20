"""Host judgments are supplied by fixtures. These tests make no model requests."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_workshop.roles import (
    RolesError, activate_session, create_role, create_team, deactivate_session, update_role,
)
from agent_workshop.roles.route_history import read_history, route_interaction


class RouteHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.state = root / "state"
        self.roots = dict(project_root=root / "private-project", user_root=root / "private-user")
        self.session = dict(client_id="codex", session_handle="private-chat", state_dir=self.state,
                            **self.roots)
        create_role("spec-reader", scope="user", role_md="private-instructions", activation={
            "mode": "suggest", "when": "OpenAPI", "keywords": ["Doc_Index"],
            "file_globs": ["*.dat", "*.spec"],
        }, **self.roots)
        create_role("manual", scope="user", **self.roots)
        create_team("framework", scope="user", members=["manual"], kind="squad",
                    activation={"mode": "suggest", "keywords": ["跨版本"]}, **self.roots)

    def run_route(self, intent, query="OpenAPI", **fields):
        return route_interaction(**{**self.session, "query": query, "auto_activate": False,
                                   "tags": ["route:" + intent], **fields})

    def history(self, **roots):
        return read_history(self.state, **{**self.roots, **roots})["entries"]

    def test_original_negated_quoted_and_unrelated_messages_do_not_surface_candidates(self):
        for query, intent, paths in (
            ("不需要 OpenAPI，按日期列出变更", "excluded", []),
            ("把标题里的 OpenAPI 改成斜体", "mention", []),
            ("整理气象站数据", "none", ["data/weather.dat"]),
            ("专家列表中的第二项指谁？", "uncertain", []),
            ("查询插件版本", "none", []),
        ):
            with self.subTest(intent=intent):
                out = self.run_route(intent, query, paths=paths)
                self.assertEqual(out["decision"], intent)
                self.assertIsNone(out["recommended"])
                self.assertEqual(out["route_summary"], "路由已调用｜无推荐｜未激活")
                self.assertNotIn("spec-reader", json.dumps(out))
                self.assertNotIn("candidates", out)
                self.assertFalse(out["activated"] or out["active"] or out["auto_activation_enabled"])
        self.assertEqual([e["first"] for e in self.history()],
                         [None, None, "role:spec-reader", "role:spec-reader", "role:spec-reader"])
        self.assertFalse((self.state / "sessions").exists())

    def test_target_must_be_local_and_unambiguous_and_have_evidence(self):
        for tag, query in (("role:spec-reader", "插件版本"), ("team:spec-reader", "OpenAPI"),
                           ("role:manual", "OpenAPI"), ("role:spec-reader", "")):
            out = self.run_route(tag, query)
            self.assertIsNone(out["recommended"])
            self.assertEqual(out["decision"], "mismatch")
        update_role("manual", scope="user", activation={
            "mode": "suggest", "workspaces": [str(self.roots["project_root"])],
            "workspace_trigger": True,
        }, **self.roots)
        self.assertEqual(self.run_route("role:manual", "你好")["decision"], "workspace_only")
        update_role("manual", scope="user", activation={"mode": "suggest", "when": "OpenAPI"},
                    **self.roots)
        self.assertEqual(self.run_route("role:spec-reader")["decision"], "tie")
        for tags in (["route:none", "route:role:spec-reader"], ["route:role:../x"], ["route:"],
                     ["route:unknown"]):
            with self.assertRaises(RolesError):
                self.run_route("", tags=tags)
        self.assertEqual(len(self.history()), 6)

    def test_visible_target_named_in_original_request(self):
        create_team("dsl-framework-squad", scope="user", members=["manual"], kind="squad",
                    **self.roots)
        tag = "team:dsl-framework-squad"
        for spelling in ("dsl-framework-squad", "DSL framework squad", "dsl_framework_squad",
                         "dsl framwork squard"):
            with self.subTest(spelling=spelling):
                out = self.run_route(tag, f"请{spelling} 审阅分支", paths=[])
                self.assertEqual(out["decision"], "recommend")
                self.assertEqual(out["recommended"], {
                    "target_type": "team", "name": "dsl-framework-squad", "scope": "user",
                })
                self.assertIn("点名", out["route_summary"])
                self.assertFalse(out["activated"] or out["active"])
        self.assertFalse((self.state / "sessions").exists())
        self.assertIsNone(self.history()[0]["first"])  # Keep rule ranking independent.
        self.assertEqual(self.history()[0]["target"], tag)
        for query in ("请查看分支", "squad", "dsl framework", "dsl framework squadron",
                      "my-dsl-framework-squad", "api framework squad"):
            self.assertEqual(self.run_route(tag, query)["decision"], "mismatch")
        for intent in ("mention", "excluded", "uncertain", "none"):
            self.assertEqual(self.run_route(intent, "dsl framework squad")["decision"], intent)
        self.assertEqual(self.run_route("team:missing", "请 missing")["decision"], "mismatch")
        self.assertEqual(self.run_route("role:manual", "请 manual")["decision"], "recommend")
        update_role("spec-reader", scope="user", activation={
            "mode": "suggest", "file_globs": ["docs/Framework/**"],
            "workspaces": [str(self.roots["project_root"])],
        }, **self.roots)
        self.assertEqual(self.run_route("role:spec-reader", "请 spec reader")["decision"],
                         "recommend")
        self.assertEqual(self.run_route("role:spec-reader", "请 spec reader",
                                        project_root=self.state)["decision"], "mismatch")
        create_team("dsl-framework-squad", members=["manual"], **self.roots)
        self.assertEqual(self.run_route(tag, "dsl framework squad")["recommended"]["scope"],
                         "project")
        activate_session("role", "manual", **self.session)
        self.assertEqual(self.run_route(tag, "dsl framework squad")["decision"], "sticky")
        deactivate_session(**{k: v for k, v in self.session.items() if k != "user_root"})
        self.assertEqual(self.run_route("role:manual", "manual")["decision"], "suppressed")

    def test_legacy_rule_match_is_not_presented_as_host_advice(self):
        out = self.run_route("", query="不需要 OpenAPI", tags=["ordinary"])
        self.assertEqual(out["recommended"]["name"], "spec-reader")
        self.assertNotIn("spec-reader", out["route_summary"])
        self.assertIn("未推荐", out["route_summary"])
        self.assertEqual(self.history()[0]["decision"], "rules_only")

    def test_role_and_squad_reasons_and_no_silent_switch_or_reentry(self):
        first = self.run_route("role:spec-reader", "Doc_Index 字段说明", paths=["a.spec"])
        self.assertEqual(first["recommended"]["name"], "spec-reader")
        self.assertIn("领域词、任务文件", first["route_summary"])
        self.assertNotRegex(first["route_summary"], "是否|[?？]")
        second = self.run_route("team:framework", "跨版本 Doc_Index", paths=["a.spec"])
        self.assertIn("推荐编队 framework", second["route_summary"])
        self.assertEqual(self.history()[0]["first"], "role:spec-reader")
        self.assertEqual(self.history()[0]["target"], "team:framework")
        activate_session("team", "framework", **self.session)
        sticky = self.run_route("role:spec-reader")
        self.assertTrue(sticky["active_sticky"])
        self.assertIsNone(sticky["recommended"])
        self.assertIn("沿用 framework", sticky["route_summary"])
        self.assertNotIn("session_handle", sticky["active_session"])
        self.assertEqual(self.history()[0]["target"], "team:framework")
        deactivate_session(**{k: v for k, v in self.session.items() if k != "user_root"})
        out = self.run_route("team:framework", "跨版本 Doc_Index", paths=["a.spec"])
        self.assertTrue(out["suppressed"])
        self.assertIsNone(out["recommended"])
        self.assertEqual(self.history()[0]["decision"], "suppressed")
        self.assertEqual(self.run_route("role:spec-reader")["decision"], "recommend")

    def test_metadata_only_and_isolation(self):
        self.assertFalse(self.history())
        self.assertFalse(self.state.exists())
        self.run_route("role:spec-reader", "private-question OpenAPI", paths=["private-file.dat"])
        self.run_route("none", client_id="antigravity")
        self.run_route("none", client_id="private-custom")
        rows = self.history()
        self.assertEqual([row["client"] for row in rows], ["other", "antigravity", "codex"])
        self.assertEqual(len({row["chat"] for row in rows}), 3)
        self.assertEqual(self.history(project_root=self.state / "another"), [])
        self.assertEqual(self.history(user_root=self.state / "another"), [])
        path, = self.state.glob("routing/*.json")
        self.assertNotRegex(path.read_text(encoding="utf-8"), "private|OpenAPI|[.]dat")
        with self.assertRaises(RolesError):
            self.run_route("role:spec-reader", extra_patterns=["spec-reader"])
        self.assertEqual(self.history(), rows)

    def test_history_failure_does_not_disable_routing_or_overwrite_invalid_data(self):
        self.run_route("role:spec-reader")
        path, = self.state.glob("routing/*.json")
        invalid = self.history()
        invalid[0]["query"] = "private"
        bad_time = self.history()
        bad_time[0]["time"] = "2026-17-49T99:99:99Z"
        for text in ("{", json.dumps(invalid), json.dumps(bad_time), '[{"unknown": 1}]', " " * 131073):
            path.write_text(text, encoding="utf8")
            out = self.run_route("role:spec-reader")
            self.assertFalse(out["history_recorded"])
            self.assertEqual(out["decision"], "recommend")
            self.assertEqual(path.read_text(encoding="utf8"), text)
            with self.assertRaisesRegex(RolesError, "Invalid routing history"):
                self.history()
        path.write_text("[]", encoding="utf8")
        with patch("agent_workshop.roles.route_history.atomic_write_text", side_effect=PermissionError):
            self.assertIn("历史未写入", self.run_route("none")["route_summary"])

    def test_concurrent_writes_and_rotation(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda n: self.run_route("none", session_handle=str(n)), range(8)))
        self.assertFalse(any("history_recorded" in row for row in results))
        self.assertEqual(len({e["chat"] for e in self.history()}), 8)
        with patch("agent_workshop.roles.route_history.HISTORY_LIMIT", 8):
            self.run_route("mention")
            self.assertEqual(len(self.history()), 8)
            self.assertEqual(self.history()[0]["decision"], "mention")
