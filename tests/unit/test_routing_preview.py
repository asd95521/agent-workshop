"""Routing regression cases for a synthetic documentation project."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_workshop.roles import (
    RolesError, activate_session, create_role, create_team, deactivate_session,
    match_activation, parse_activation, route_session, update_role,
)


class RoutingPreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "dsl"
        self.roots = {"user_root": root / "user", "project_root": self.project}
        self.identity = dict(client_id="test", session_handle="first", state_dir=root / "state",
                             project_root=self.project)
        self.session = {**self.identity, **self.roots}
        self.dsl = dict(mode="auto_session", workspaces=[str(self.project)], priority=10)

    def route(self, query="", paths=(), **options):
        # Emulate a legacy client in the temporary test environment only.
        return route_session(**{**self.session, "auto_activate": True, "query": query,
                                "paths": paths, **options})

    def fixtures(self, *, keywords=False):
        create_role("schema", scope="user", **self.roots, activation={
            "mode": "auto_session", "priority": 10,
            "when": "DocIndex、OpenAPI、GraphQL Markdown、AsyncAPI 文档格式、字段默认值、版本差异与官方手册核对",
            "file_globs": ["*.spec", "*.schema", "*.dat", "*.proto"],
            "keywords": ["Doc_Index", "OpenAPI", "GraphQL", "AsyncAPI"] if keywords else [],
        })
        create_role("dsl", scope="user", **self.roots, activation={
            **self.dsl, "when": "SampleLang 仓库发布说明集成、旧版本兼容校验、版本 Tag 与示例语法校验",
            "keywords": ["发布说明", "兼容校验"] if keywords else [],
            "file_globs": ["*.sample", "docs/Framework/**"],
        })
        create_team("framework", kind="squad", members=["schema", "dsl"], scope="user",
                    **self.roots, activation={
                        **self.dsl, "priority": 20, "file_globs": ["docs/Framework/**"],
                        "keywords": ["跨版本", "公开语法"] if keywords else [],
                        "when": "SampleLang Framework 公开语法定义、跨版本口径核对与示例语义审查",
                    })

    def test_legacy_descriptions_and_workspace_do_not_capture_unrelated_requests(self):
        self.fixtures()
        for project in (self.project, self.project / "docs", self.project.with_name("other")):
            for query in ("", "你好", "查询插件版本", "核对插件安装", "VS Code", "查 Git 官方手册",
                          "对比文件差异", "安装包已更新，请确认编辑器插件的版本"):
                with self.subTest(project=project, query=query):
                    result = self.route(query, ["README.md", "pyproject.toml"], project_root=project)
                    self.assertEqual(result["candidates"], [])
                    self.assertEqual(result["route_summary"], "路由已调用｜候选 无｜未激活")
        self.assertEqual(self.route("OpenAPI 字段默认值", ["a.spec"])["recommended"]["name"], "schema")
        self.assertEqual(self.route("核验旧版本兼容校验")["recommended"]["name"], "dsl")
        self.assertEqual(self.route("检查", ["case.sample"])["recommended"]["name"], "dsl")
        self.assertEqual(self.route("公开语法定义", ["docs/Framework/a.md"])["recommended"]["name"],
                         "framework")
        self.assertFalse(self.identity["state_dir"].exists())

    def test_keywords_and_aliases_pause_even_for_old_clients(self):
        self.fixtures(keywords=True)
        for query, winner in (("Doc_Index", "schema"), ("doc-index", "schema"),
                              ("请看DocIndex格式", "schema"), ("发布说明 版本 Tag", "dsl"),
                              ("请核对跨版本口径", "framework")):
            with self.subTest(query=query):
                out = self.route(query)
                lead = out["recommended"]
                self.assertEqual(lead["name"], winner)
                self.assertTrue(lead["matched_keywords"])
                self.assertTrue(lead["eligible_before_pause"])
                self.assertEqual(lead["effective_mode"], "suggest")
                self.assertEqual(lead["downgraded_reason"], "activation_paused")
                self.assertIn("已暂停", out["route_summary"])
                self.assertFalse(out["active"] or out["activated"] or out["notice_banner"])
        for miss in ("VS Code", "doc", "index", "MyDocIndexLib", "OpenAPIExtra"):
            self.assertIsNone(self.route(miss)["recommended"])
        self.assertIsNone(self.route("发布说明", ["a.sample"],
                                    project_root=self.project.with_name("dsl-copy"))["recommended"])
        self.assertFalse(self.identity["state_dir"].exists())

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_future_policy_needs_strong_evidence_and_full_tie_set(self):
        self.fixtures(keywords=True)
        for path in ("data.dat", "x.schema", "model.spec", "docs/Framework/a.md"):
            hit = self.route("你好", [path])
            self.assertEqual(hit["recommended"]["downgraded_reason"], "weak_signal")
            self.assertFalse(hit["activated"])
        self.assertTrue(self.route("OpenAPI")["activated"])
        for kind in ("squad", "panel", "race"):
            with self.subTest(kind=kind):
                rule = {"mode": "auto_session", "keywords": [kind]}
                for name in ("alpha", "bravo"):
                    create_role(name + kind, scope="user", activation=rule, **self.roots)
                create_team("crew" + kind, kind=kind, members=["alpha" + kind],
                            scope="user", activation=rule, **self.roots)
                one = match_activation(**self.roots, limit=1, query=kind)
                self.assertTrue(one["recommended"]["ambiguous_tie"])
                result = self.route(kind, session_handle=kind)
                self.assertEqual(len(result["candidates"]), 3)
                self.assertTrue(all(c["ambiguous_tie"] for c in result["candidates"]))
                self.assertFalse(result["activated"])

    def test_multiple_exits_survive_other_targets_and_manual_reentry(self):
        self.fixtures(keywords=True)
        activate_session("team", "framework", **self.session)
        self.assertIn("沿用 framework", self.route("OpenAPI")["route_summary"])
        deactivate_session(**self.identity)
        activate_session("role", "dsl", **self.session)
        deactivate_session(**self.identity)
        for query in ("发布说明", "公开语法"):
            result = self.route(query)
            self.assertTrue(result["suppressed"])
            self.assertIn("已退出", result["route_summary"])
        activate_session("role", "dsl", **self.session)
        activate_session("role", "schema", **self.session)
        deactivate_session(**self.identity)
        self.assertFalse(self.route("发布说明")["suppressed"])
        self.assertTrue(self.route("公开语法")["suppressed"])
        self.assertTrue(self.route("OpenAPI")["suppressed"])
        self.assertFalse(self.route("OpenAPI", session_handle="other")["suppressed"])
        marker, = (self.identity["state_dir"] / "sessions").glob("*.suppressed")
        self.assertEqual(len(json.loads(marker.read_text(encoding="utf8"))), 2)

    def test_workspace_only_is_opt_in_and_keyword_fields_are_validated(self):
        for invalid in ({"keywords": "abc"}, {"keywords": ["a"]}, {"keywords": ["12"]},
                        {"keywords": ["bad\ntext"]}, {"keywords": [False]},
                        {"keywords": ["word"] * 65}, {"workspace_trigger": True},
                        {"workspace_trigger": "true", "workspaces": ["."]}):
            with self.subTest(invalid=invalid), self.assertRaises(RolesError):
                parse_activation({"mode": "suggest", **invalid}, scope="project")
        create_role("local", scope="user", activation=self.dsl, **self.roots)
        self.assertIsNone(self.route()["recommended"])
        update_role("local", scope="user", **self.roots,
                    activation={**self.dsl, "workspace_trigger": True})
        lead = self.route()["recommended"]
        self.assertEqual(lead["matched_signals"], ["workspace"])
        self.assertTrue(lead["eligible_before_pause"])
