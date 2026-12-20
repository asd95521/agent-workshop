"""Structure and sanitization checks for the Antigravity bundle and client guides."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from agent_workshop import __version__
from agent_workshop.core.secret_guard import scan_path
from agent_workshop.mcp_server.schemas import TOOL_DEFINITIONS, TOOL_MODULES


REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "plugins" / "antigravity"
CLIENT_DOCS_DIR = REPO_ROOT / "docs" / "clients"
ROLES_SKILL = REPO_ROOT / "skills" / "custom-roles-teams" / "SKILL.md"
JOBS_SKILL = REPO_ROOT / "skills" / "scheduled-jobs" / "SKILL.md"
ALLOWED_MANIFEST_FIELDS = {
    "name",
    "displayName",
    "description",
    "version",
    "logo",
    "suggestedPrompts",
    "author",
    "homepage",
    "repository",
    "disabled",
}


class AntigravityPluginTests(unittest.TestCase):
    def test_plugin_manifest(self) -> None:
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertIsInstance(manifest, dict)
        self.assertEqual(set(manifest) - ALLOWED_MANIFEST_FIELDS, set())
        self.assertEqual(manifest["name"], "agent-workshop")
        self.assertEqual(manifest["displayName"], "Agent Workshop")
        self.assertEqual(manifest["version"], __version__)
        self.assertIsInstance(manifest["description"], str)
        self.assertTrue(manifest["description"].strip())

        prompts = manifest["suggestedPrompts"]
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertIsInstance(prompt, str)
            self.assertTrue(prompt.strip())

    def test_codex_plugin_manifest(self) -> None:
        path = REPO_ROOT / "plugins/codex/.codex-plugin/plugin.json"
        report = scan_path(path)
        self.assertTrue(report.clean, report.to_dict())
        manifest = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "agent-workshop")
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(manifest["license"], "MIT")
        self.assertEqual(manifest["skills"], "./skills/")
        self.assertEqual(manifest["mcpServers"], "./.mcp.json")
        interface = manifest["interface"]
        self.assertEqual(interface["displayName"], "Agent Workshop")
        self.assertEqual(interface["developerName"], manifest["author"]["name"])
        self.assertEqual(interface["category"], "Productivity")
        self.assertEqual(interface["capabilities"], ["Read", "Write"])
        self.assertTrue(interface["shortDescription"].strip())
        prompts = interface["defaultPrompt"]
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        self.assertTrue(all(isinstance(p, str) and p.strip() for p in prompts))
        self.assertNotIn("先询问", interface["longDescription"])
        for marker in ("路由历史", "不主动询问", "自动激活已关闭"):
            self.assertIn(marker, interface["longDescription"])
        summary = manifest["description"]
        for marker in ("Studio", "评审专员", "推荐理由", "分支检查"):
            self.assertIn(marker, summary)
        details = interface["longDescription"]
        for marker in ("专员", "编队", "试测 [activation]", "不会写入历史",
                       "纠错", "预览", "回滚", "定时检查 Git 分支", "收件箱"):
            self.assertIn(marker, details)
        self.assertIn("只有你确认后才合入所选分支", details)

    def test_stdio_mcp_config(self) -> None:
        config = json.loads((PLUGIN_DIR / "mcp_config.json").read_text(encoding="utf-8"))
        server = config["mcpServers"]["agent-workshop"]
        self.assertEqual(server["command"], "agent-workshop")
        self.assertEqual(server["args"], ["mcp", "serve"])

    def test_rules_have_no_frontmatter_and_cover_safety_gates(self) -> None:
        rules_path = PLUGIN_DIR / "rules" / "AGENTS.md"
        self.assertTrue(rules_path.is_file())
        rules = rules_path.read_text(encoding="utf-8")
        self.assertTrue(rules.strip())
        self.assertFalse(rules.lstrip().startswith("---"))

        for marker in (
            "collab_*",
            "allow_paths",
            "collab_check",
            "collab review",
            "strict_scope=true",
            "collab_apply",
            "dry_run=true",
            "confirm_apply=true",
            "dry_run=false",
            "unstaged",
            "memory_*",
            "memory_route",
            "memory_guard",
            "memory_lint",
            "Token",
            "私钥",
            "role_*",
            "team_*",
            "role_list",
            "role_load",
            "ROLE.md",
            "role_evolve",
            "secret_guard",
            "promote",
            "team_run",
            "squad",
            "用户明确确认",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, rules)

    def test_installation_guides_are_nonempty(self) -> None:
        for path in (
            PLUGIN_DIR / "README.md",
            CLIENT_DOCS_DIR / "antigravity.md",
            CLIENT_DOCS_DIR / "codex.md",
            CLIENT_DOCS_DIR / "dsh.md",
        ):
            with self.subTest(path=path.relative_to(REPO_ROOT)):
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    def test_resident_protocol_in_both_clients(self) -> None:
        for path in (PLUGIN_DIR / "rules" / "AGENTS.md", ROLES_SKILL):
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                for marker in (
                    'role_session(action="activate"', 'action="status"', 'action="deactivate"',
                    "client_id", "session_handle", "普通追问", "压缩恢复", "显式退出", "停止",
                    "include_context=false", "include_context=true", "定义或经验更新", "context_deferred",
                    "直接记录", "明确纠错", "目标角色", 'role_learn(action="record"',
                    "trigger", "rule", "reason", "禁止编造", "回复末尾", "撤销 #", 'action="undo"',
                    "候选审批", "返工", "role_evolve", "promote", "secret_guard",
                    "consolidate_preview", "consolidate_apply", "rollback_lessons",
                    "expected_source_hash", "expected_plan_hash", "confirm_overwrite",
                ):
                    self.assertIn(marker, text)
                self.assertNotRegex(text, r"每轮[^。\n]*status")

    def test_activation_protocol_in_rules_skill_and_client_guides(self) -> None:
        for path in (PLUGIN_DIR / "rules" / "AGENTS.md", ROLES_SKILL,
                     CLIENT_DOCS_DIR / "antigravity.md", CLIENT_DOCS_DIR / "codex.md"):
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(REPO_ROOT)):
                for marker in (
                    'role_session(action="route", auto_activate=false, client_id=..., '
                    "session_handle=..., project_root=..., query=..., paths=..., tags=[...], include_context=false)",
                    "当前项目根目录的绝对路径", "不得用 `.` 或插件目录",
                    "route_summary", "用户原话", "不重复路由", "主模型自行判断", "不额外调用模型",
                    "不主动询问", "route:role:<name>", "route:team:<name>", "route:mention",
                    "route:excluded", "route:none", "route:uncertain",
                    "active_sticky=true", "suppressed=true", "activated=true", "collab_start",
                ):
                    self.assertIn(marker, text)
                self.assertNotIn("auto_activate=true", text)
                self.assertNotIn("`suggest` 先询问", text)
                self.assertRegex(text, r'首轮[^。\n]*role_session\(action="route"')
                self.assertRegex(text, r"第一行[^。\n]*notice_banner")
                self.assertRegex(text, r"Sidecar.*(?:禁止|严禁).*自动切换常驻角色.*team_run.*写经验")

    def test_activation_config_and_shortcuts(self) -> None:
        protocols = (PLUGIN_DIR / "rules" / "AGENTS.md", ROLES_SKILL)
        guides = (PLUGIN_DIR / "README.md", CLIENT_DOCS_DIR / "antigravity.md",
                  CLIENT_DOCS_DIR / "codex.md")
        overviews = (REPO_ROOT / "docs" / "architecture.md", REPO_ROOT / "docs" / "reference" / "operations.md")
        for path in (*protocols, *guides, *overviews):
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(REPO_ROOT)):
                for marker in (
                    "[activation]", "explicit", "suggest", "auto_session",
                    "trusted_auto_activation_projects", 'action="route"', "auto_activate",
                    "agent-workshop role sync-preview", "agent-workshop role sync-shortcuts",
                ):
                    self.assertIn(marker, text)
                if path in protocols:
                    for marker in ("agent-workshop role sync-apply", "--expected-plan-hash", "--confirm-cleanup",
                                   "workspaces", "file_globs", "priority", "0.176.0", "description"):
                        self.assertIn(marker, text)
                    self.assertRegex(text, r"(?:禁止|严禁)自动执行.*team_run.*collab_start")
                else:
                    for marker in ("skills/", "agents/", "~/.codex/skills",
                                   'studio_overview_action(operation="sync_shortcuts", target="all")'):
                        self.assertIn(marker, text)
                if path in overviews:
                    self.assertIn("RolesConfig.trusted_auto_activation_projects", text)
                    self.assertIn("route_session", text)

    def test_codex_bootstrap_and_shortcut_protection(self) -> None:
        guide = (CLIENT_DOCS_DIR / "codex.md").read_text(encoding="utf-8")
        for marker in ("0.176.0", "description", "custom-roles-teams", "用户级规则", ".system",
                       "手写", "sha256", "skipped_unmanaged", "skipped_modified"):
            self.assertIn(marker, guide)

    def test_roles_skill_cli_reference(self) -> None:
        skill = ROLES_SKILL.read_text(encoding="utf-8")
        for command in ("role update", "team update", "team load", "role route",
                        "role sync-shortcuts"):
            with self.subTest(command=command):
                self.assertIn(f"agent-workshop {command}", skill)

    def test_guides_match_manifest_skills_and_tool_inventory(self) -> None:
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        readme = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn(manifest["name"], readme)
        self.assertIn(manifest["version"], readme)
        for skill in (REPO_ROOT / "skills").glob("*/SKILL.md"):
            self.assertIn(f"skills/{skill.parent.name}", readme)
        for path in (PLUGIN_DIR / "README.md", CLIENT_DOCS_DIR / "antigravity.md",
                     REPO_ROOT / "docs" / "reference" / "operations.md", REPO_ROOT / "docs" / "architecture.md"):
            guide = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(REPO_ROOT)):
                for marker in (str(len(TOOL_DEFINITIONS)), "skills/custom-roles-teams",
                               "skills/scheduled-jobs", "[modules].jobs", "job_run",
                               "inbox_manage", "studio_job_manage", "studio_inbox_manage",
                               "role_session", "role_learn", "core_lessons_limit",
                               "knowledge", "consolidate_preview", "consolidate_apply"):
                    self.assertIn(marker, guide)
                if path.name in ("architecture.md", "antigravity.md"):
                    for name in TOOL_MODULES:
                        self.assertIn(f"`{name}`", guide)

    def test_scheduled_jobs_policy_and_skill(self) -> None:
        for path in (JOBS_SKILL, PLUGIN_DIR / "rules" / "AGENTS.md", CLIENT_DOCS_DIR / "codex.md"):
            with self.subTest(path=path.relative_to(REPO_ROOT)):
                self.assertTrue(path.is_file())
                text = path.read_text(encoding="utf-8")
                for marker in ("定时值守", "job run", "isolate-only", "inbox", "人工确认",
                               "merge-preview", "merge-apply", "confirm_merge=true",
                               "防提示词注入", "不可信", "uncertainties"):
                    self.assertIn(marker, text)
                if path == JOBS_SKILL:
                    self.assertTrue(text.startswith("---\nname: scheduled-jobs\n"))
                    for marker in ("~/.agents/jobs/", ".agent-workshop/jobs/", "job_manage", "job_run",
                                   "inbox_manage", "studio_job_manage", "studio_inbox_manage",
                                   "sync-antigravity", "sidecar.json", "user_config.json",
                                   "--apply-merge", "--confirm-merge", "expected_branch_oids"):
                        self.assertIn(marker, text)
                report = scan_path(path)
                self.assertTrue(report.clean, report.to_dict())
                self.assertEqual(report.findings, ())
                self.assertEqual(report.errors, ())

    def test_client_guides_cover_mechanical_check_and_module_switches(self) -> None:
        for filename, check in (
            ("antigravity.md", "collab_check"),
            ("codex.md", "collab check"),
            ("dsh.md", "collab check"),
        ):
            with self.subTest(filename=filename):
                guide = (CLIENT_DOCS_DIR / filename).read_text(encoding="utf-8")
                self.assertIn(check, guide)
                self.assertIn("[modules]", guide)

    def test_plugin_client_docs_and_roles_skill_pass_secret_guard(self) -> None:
        self.assertTrue(ROLES_SKILL.is_file())
        for path in (PLUGIN_DIR, CLIENT_DOCS_DIR, ROLES_SKILL, REPO_ROOT / "README.md",
                     REPO_ROOT / "README.zh-CN.md",
                     REPO_ROOT / "docs" / "reference" / "operations.md", REPO_ROOT / "docs" / "architecture.md"):
            with self.subTest(path=path.relative_to(REPO_ROOT)):
                report = scan_path(path)
                self.assertTrue(report.clean, report.to_dict())
                self.assertEqual(report.findings, ())
                self.assertEqual(report.errors, ())


if __name__ == "__main__":
    unittest.main()
