"""Unit coverage for MCP framing, tool contracts, and worker resolution."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from itertools import product
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from agent_workshop import __version__
from agent_workshop.cli import main as cli_main
from agent_workshop.collab import engine
from agent_workshop.collab.adapters import AdapterCommand, AdapterError
from agent_workshop.collab.policy import PolicyError
from agent_workshop.core.config import AppConfig, ConfigError
from agent_workshop.core.git_ops import GitContext, GitError
from agent_workshop.core.locking import FileLockError, FileLockTimeout
from agent_workshop.core.paths import PathSecurityError
from agent_workshop.jobs import JobsError, create_inbox_item, create_job, get_inbox_item
from agent_workshop.mcp_server import AgentWorkshopMCPServer, studio
from agent_workshop.mcp_server.schemas import InvalidParamsError, validate_arguments
from agent_workshop.mcp_server.server import _activation_receipt, _tool_result
from agent_workshop.mcp_server.studio import (
    MCP_APP_MIME_TYPE, STUDIO_APP_URI, build_studio_snapshot, serialize_team,
)
from agent_workshop.memory import MemoryError
from agent_workshop.memory.init_cmd import init_memory_store
from agent_workshop.roles import create_role, create_team, delete_role, delete_team, load_team


_SERVER = "agent_workshop.mcp_server.server"
_ROLE_TOOLS = ("role_list", "role_load", "role_create", "role_evolve", "role_session",
               "role_learn", "team_run",
               "studio_role_manage", "studio_team_manage")
_CORE_TOOLS = ("studio_open", "studio_snapshot", "studio_overview_action")
_JOB_TOOLS = ("job_manage", "job_run", "inbox_manage", "studio_job_manage", "studio_inbox_manage")
_TEAM_RUNNER = "agent_workshop.roles.team_runner"


class MCPProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = AgentWorkshopMCPServer()
        config = patch.object(self.server, "_load_config", return_value=AppConfig(Path("state")))
        config.start()
        self.addCleanup(config.stop)

    def request(self, method, **fields):
        return self.server.handle_message({"jsonrpc": "2.0", "method": method, "id": 7, **fields})

    def test_initialize_negotiates_supported_versions(self) -> None:
        for client_version, expected in (
            ("2024-11-05", "2024-11-05"),
            ("2025-03-26", "2025-03-26"),
            ("unsupported", "2024-11-05"),
            (None, "2024-11-05"),
        ):
            with self.subTest(client_version=client_version):
                response = self.request("initialize", params={"protocolVersion": client_version})
                self.assertEqual(
                    response,
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "result": {
                            "protocolVersion": expected,
                            "capabilities": {
                                "tools": {"listChanged": False},
                                "resources": {"listChanged": False},
                                "prompts": {"listChanged": False},
                            },
                            "serverInfo": {"name": "agent-workshop", "version": __version__},
                        },
                    },
                )

    def test_compact_tool_text_preserves_unicode_whitespace_and_errors(self) -> None:
        for payload, failed in (
            ({"members_context": [{"prompt": "中文 🔍\r\n  缩进\t\"x\"\\end"}],
              "tags": [True, None, 1.5]}, False),
            ({"error": "目录不存在", "details": ["文档", "αβ", "a, b: c"]}, True),
            ({"route_summary": "路由已调用｜无推荐｜未激活"}, False),
        ):
            with self.subTest(failed=failed, fields=list(payload)):
                result = _tool_result(payload, failed)
                self.assertIs(result["isError"], failed)
                self.assertEqual(result["structuredContent"], payload)
                body = result["content"][0]["text"]
                self.assertEqual(body, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
                self.assertEqual(json.loads(body), payload)
                self.assertLess(len(body.encode()), len(json.dumps(payload).encode()))
        for invalid in (float("inf"), float("-inf"), float("nan")):
            with self.assertRaises(ValueError):
                _tool_result({"value": invalid}, False)

    def test_tool_text_escapes_only_unpaired_surrogates(self) -> None:
        payload = {"filename": "项目-\udc80.md"}
        body = _tool_result(payload, False)["content"][0]["text"]
        self.assertIn("项目-", body)
        self.assertEqual(json.loads(body.encode("utf-8")), payload)

    def test_tools_list_has_exact_schemas(self) -> None:
        required = {
            "collab_start": {"repo", "prompt", "allow_paths"},
            "collab_status": set(),
            "collab_check": {"task_id"},
            "collab_resume": {"task_id", "prompt"},
            "collab_apply": {"task_id"},
            "collab_cleanup": {"task_id"},
            "memory_route": set(),
            "memory_lint": set(),
            "memory_guard": {"target_path"},
            "role_list": set(),
            "role_load": {"name"},
            "role_create": {"name"},
            "role_evolve": {"role_name", "action"},
            "role_session": {"action", "client_id", "session_handle"},
            "role_learn": {"role_name", "action"},
            "team_run": {"team_name"},
            "job_manage": {"action"},
            "job_run": {"job_id"},
            "inbox_manage": {"action"},
            "studio_open": set(),
            "studio_snapshot": set(),
            "studio_role_manage": {"operation", "name"},
            "studio_team_manage": {"operation", "name"},
            "studio_job_manage": {"operation"},
            "studio_inbox_manage": {"operation"},
            "studio_overview_action": {"operation"},
        }
        response = self.request("tools/list")
        tools = json.loads(json.dumps(response))["result"]["tools"]
        self.assertEqual(len(tools), 26)
        self.assertEqual(len(_ROLE_TOOLS), 9)
        self.assertCountEqual([item["name"] for item in tools], required.keys())
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["description"])
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertIsInstance(schema["properties"], dict)
                self.assertIs(schema["additionalProperties"], False)
                self.assertCountEqual(schema["required"], required[tool["name"]])
                self.assertLessEqual(required[tool["name"]], schema["properties"].keys())
                if tool["name"] == "collab_start":
                    self.assertEqual(schema["properties"]["role"], {"type": "string"})
                if tool["name"] == "collab_apply":
                    self.assertEqual(schema["properties"]["expected_patch_sha256"], {"type": "string"})
                if tool["name"] == "role_session":
                    fields = schema["properties"]
                    self.assertEqual(fields["action"]["enum"],
                                     ["activate", "status", "deactivate", "route"])
                    self.assertEqual(fields["paths"]["type"], "array")
                    self.assertEqual(fields["paths"]["items"], {"type": "string"})
                    self.assertEqual(fields["auto_activate"]["type"], "boolean")
                    self.assertIn("Leave false", fields["auto_activate"]["description"])
                if tool["name"] == "team_run":
                    for field in ("model", "effort"):
                        self.assertEqual(schema["properties"][field], {"type": "string"})
                    self.assertEqual(schema["properties"]["timeout_sec"], {"type": "integer"})
                if tool["name"].startswith("studio_"):
                    self.assertEqual(schema["properties"]["user_only"], {"type": "boolean", "default": False})
                for name, field in schema["properties"].items():
                    types = field["type"]
                    if isinstance(types, list):
                        self.assertEqual(types, ["string", "null"])
                    else:
                        self.assertIn(types, {"array", "boolean", "integer", "object", "string"})
                        if name in ("knowledge", "curated_entries", "branch_reviews", "cases", "overrides"):
                            self.assertEqual(types, "array")
                            item = field["items"]
                            self.assertEqual(item["type"], "object")
                            self.assertIs(item["additionalProperties"], False)
                            expected = {
                                "knowledge": {"name", "path", "summary"},
                                "curated_entries": {
                                    "lesson_id", "tier", "trigger", "rule", "reason",
                                },
                                "branch_reviews": {"branch", "opinion", "reason"},
                                "cases": {"id", "query"},
                                "overrides": {"target", "activation"},
                            }[name]
                            self.assertCountEqual(item["required"], expected)
                        elif types == "array":
                            self.assertEqual(field["items"], {"type": "string"})

    def test_job_operations_reject_malformed_or_unrelated_arguments_before_dispatch(self) -> None:
        tools = self.request("tools/list")["result"]["tools"]
        schemas = {t["name"]: t["inputSchema"] for t in tools}
        run = schemas["job_run"]
        self.assertEqual(run["properties"]["action"]["enum"], ["run"])
        self.assertEqual(validate_arguments(run, {"job_id": "watch"}), {
            "action": "run", "job_id": "watch", "dry_run": False, "force_review": False,
            "write_inbox": True,
        })
        self.assertTrue({"merge", "confirm_merge", "branch_oids"}.isdisjoint(run["properties"]))
        job = {"job_id": "watch"}
        create = {**job, "schedule": {"cron": "0 8 * * *"}, "source": {"repo": "."},
                  "assignee": {"name": "bot"}}
        merge = {**job, "expected_base_oid": "a" * 40, "branch_oids": {"feature": "b" * 40}}
        review = {"branch": "feature", "opinion": "ok", "reason": "checked"}
        append = {"item_id": "item", "run_id": "run", "expected_branch_oids": merge["branch_oids"],
                  "branch_reviews": [review]}

        def invalid(tool, **args):
            with self.subTest(tool=tool, args=args):
                response = self.request("tools/call", params={"name": tool, "arguments": args})
                self.assertEqual(response["error"]["code"], -32602, response)

        for fields in ({"merge": False}, {"confirm_merge": True}, {"action": "merge_preview"},
                       {"action": "merge_apply"}, {"fetch": False}, {"max_pair_checks": True}):
            invalid("job_run", **job, **fields)
        invalid("job_manage", action="run_now", **job)
        invalid("studio_job_manage", operation="run_now", **job, confirm_merge=True)
        for tool, inbox, selector in (
            ("job_manage", "inbox_manage", "action"),
            ("studio_job_manage", "studio_inbox_manage", "operation"),
        ):
            self.assertEqual(schemas[tool]["properties"]["expected_repo_identity"], {"type": "string"})
            for field in ("schedule", "source", "assignee", "policy", "notify"):
                self.assertIs(schemas[tool]["properties"][field]["additionalProperties"], False)
                invalid(tool, **{selector: "update", **job, field: {"unexpected": True}})
            for operation, fields in (
                ("list", job), ("load", {}), ("delete", job), ("create", job),
                ("create", {**create, "schedule": {}}), ("create", {**create, "assignee": {}}),
                ("update", {**job, "source": {"fetch": 1}}),
                ("sync_antigravity", {**job, "dry_run": False}),
                ("remove_antigravity", job), ("merge_preview", job),
                ("merge_preview", {**merge, "confirm_merge": True}),
                ("merge_preview", {**merge, "expected_repo_identity": "old"}),
                ("merge_apply", {**merge, "confirm_merge": True, "expected_repo_identity": 1}),
                ("merge_apply", {**merge, "expected_base_oid": "bad", "confirm_merge": True}),
            ):
                invalid(tool, **{selector: operation, **fields})
            for operation, fields in (
                ("list", {"item_id": "item"}), ("summary", {"offset": 1}),
                ("show", {}), ("mark", {"item_id": "item"}),
                ("append_review", {"item_id": "item"}),
                ("append_review", {**append, "branch_reviews": [{"branch": "feature"}]}),
                ("append_review", {**append, "branch_reviews": [{**review, "extra": True}]}),
            ):
                invalid(inbox, **{selector: operation, **fields})
            for bad in ({}, [], {"": "b" * 40}, {"x": 42}, {"x": "g" * 40}, {"x": "0" * 41}):
                invalid(tool, **{selector: "merge_preview", **merge, "branch_oids": bad})
                invalid(inbox, **{selector: "append_review", **append, "expected_branch_oids": bad})

    def test_recursive_validation_injects_independent_defaults(self) -> None:
        schema = {
            "type": "object", "required": ["groups"], "additionalProperties": False,
            "properties": {"groups": {"type": "array", "items": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string"}, "default": []},
                    "tier": {"type": "string", "enum": ["core", "topic"], "default": "core"},
                },
            }}}},
        }
        original = {"groups": [[{}, {"tier": "topic"}]]}
        first, second = validate_arguments(schema, original)["groups"][0]
        self.assertEqual(first, {"tier": "core", "tags": []})
        first["tags"].append("a")
        self.assertEqual(second, {"tier": "topic", "tags": []})
        self.assertEqual(original, {"groups": [[{}, {"tier": "topic"}]]})
        self.assertEqual(validate_arguments(schema, original)["groups"][0][0]["tags"], [])
        for item in ({"tags": [1]}, {"tier": "unknown"}, {"other": None}, False):
            with self.subTest(item=item), self.assertRaises(InvalidParamsError):
                validate_arguments(schema, {"groups": [[item]]})

    def test_invalid_nested_role_arguments_are_protocol_errors(self) -> None:
        source = {"name": "guide", "path": "docs"}
        lesson = {"lesson_id": "L001", "tier": "core", "trigger": "t", "rule": "r", "reason": "why"}
        for tool, base, field, invalid_items in (
            ("role_create", {"name": "sample"}, "knowledge", [
                source, {**source, "summary": "ok", "body": "unknown"},
                {**source, "summary": "ok", "index_file": False},
            ]),
            ("studio_role_manage", {"operation": "update", "name": "sample"}, "knowledge",
             [{**source, "summary": []}]),
            ("role_learn", {"role_name": "sample", "action": "consolidate_apply",
                            "expected_source_hash": "hash"}, "curated_entries", [
                {**lesson, "tags": ["a", 1]}, {**lesson, "tier": "other"},
                {**lesson, "status": "other"}, {**lesson, "unknown": True},
            ]),
            ("studio_role_manage", {"operation": "consolidate_apply", "name": "sample",
                                    "expected_source_hash": "hash"}, "curated_entries",
             [{**lesson, "rule": False}, {**lesson, "tags": [["a"]]}]),
        ):
            for item in invalid_items:
                with self.subTest(tool=tool, item=item):
                    response = self.request("tools/call", params={
                        "name": tool, "arguments": {**base, field: [item]},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn(f"{field}[0]", response["error"]["message"])

    def test_activation_schema_is_strict_and_optional_on_all_three_tools(self) -> None:
        listing = self.request("tools/list")["result"]["tools"]
        tools = {tool["name"]: tool["inputSchema"] for tool in listing}
        for name in ("role_create", "studio_role_manage", "studio_team_manage"):
            schema = tools[name]
            activation = schema["properties"]["activation"]
            self.assertNotIn("activation", schema["required"])
            self.assertEqual(activation["type"], "object")
            self.assertIs(activation["additionalProperties"], False)
            self.assertEqual(set(activation["properties"]),
                             {"mode", "when", "workspaces", "file_globs", "priority",
                              "keywords", "workspace_trigger"})
            self.assertCountEqual(activation["properties"]["mode"]["enum"],
                                  ["explicit", "auto_session", "suggest"])
            base = {"name": "draft"}
            if name != "role_create":
                base["operation"] = "update"
            self.assertNotIn("activation", validate_arguments(schema, base))
            for item in (
                None, [], {"unknown": "field"}, {"mode": "auto"}, {"when": 42},
                {"workspaces": "src"}, {"workspaces": [False]}, {"file_globs": [1]},
                {"priority": True}, {"priority": "0"}, {"priority": 3.5},
            ):
                with self.subTest(tool=name, item=item):
                    response = self.request("tools/call", params={
                        "name": name, "arguments": {**base, "activation": item},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn("activation", response["error"]["message"])
            if name.startswith("studio_"):
                response = self.request("tools/call", params={
                    "name": name, "arguments": {**base, "operation": "load", "activation": {}},
                })
                self.assertEqual(response["error"]["code"], -32602)

    def test_role_actions_reject_missing_and_unrelated_fields_before_dispatch(self) -> None:
        session = {"client_id": "client", "session_handle": "chat"}
        learn = {"role_name": "sample"}
        for tool, common, cases in (
            ("role_session", session, (
                ("activate", {"name": "sample"}, "target_type"),
                ("activate", {"target_type": "role"}, "name"),
                ("status", {"name": "sample"}, "name"),
                ("status", {"state_dir": "elsewhere"}, "state_dir"),
                ("deactivate", {"include_context": True}, "include_context"),
                ("deactivate", {"tags": []}, "tags"),
                ("route", {"target_type": "role"}, "target_type"),
                ("route", {"name": "bot"}, "name"),
                ("route", {"trusted_projects": []}, "trusted_projects"),
                ("route", {"extra_patterns": []}, "extra_patterns"),
                ("route", {"state_dir": "elsewhere"}, "state_dir"),
            )),
            ("role_learn", learn, (
                ("record", {"rule": "r", "reason": "why"}, "trigger"),
                ("record", {"trigger": "t", "reason": "why"}, "rule"),
                ("record", {"trigger": "t", "rule": "r"}, "reason"),
                ("undo", {}, "lesson_id"),
                ("undo", {"lesson_id": "L001", "tier": "core"}, "tier"),
                ("recall", {"record_hits": False, "rule": "r"}, "rule"),
                ("consolidate_preview", {"confirm_custom": False}, "confirm_custom"),
                ("consolidate_apply", {"expected_plan_hash": "p"}, "expected_source_hash"),
                ("consolidate_apply", {"expected_source_hash": "s"}, "expected_plan_hash"),
                ("rollback", {"record_hits": False}, "record_hits"),
                ("rollback", {"confirm_overwrite": True}, "expected_current_hash"),
            )),
        ):
            for action, fields, invalid in cases:
                with self.subTest(tool=tool, action=action, fields=fields):
                    response = self.request("tools/call", params={
                        "name": tool, "arguments": {**common, "action": action, **fields},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn(repr(invalid), response["error"]["message"])

    def test_role_session_advertises_only_applicable_action_fields(self) -> None:
        listing = self.request("tools/list")["result"]["tools"]
        tool = next(t for t in listing if t["name"] == "role_session")
        schema = tool["inputSchema"]
        props = schema["properties"]
        self.assertIn("omit include_context and auto_activate", tool["description"])
        fields = {
            "activate": {"target_type", "name", "query", "tags"},
            "status": {"query", "tags", "include_context"},
            "deactivate": set(),
            "route": {"query", "tags", "paths", "include_context", "auto_activate"},
        }
        values = dict(target_type="role", name="editor", query="review", tags=[],
                      paths=[], include_context=True, auto_activate=False)
        for field in values:
            self.assertNotIn("default", props[field])
            for action in fields:
                self.assertEqual(action in props[field]["description"], field in fields[action],
                                 (field, action))
        for required in ("name", "target_type"):
            self.assertIn("required", props[required]["description"])
        # Simulate a client that applies every advertised default before dispatch.
        defaults = {k: v["default"] for k, v in props.items() if "default" in v}
        handler = Mock(return_value=({"ok": True}, False))
        with patch.dict(self.server._tools, {"role_session": handler}):
            for action, allowed in fields.items():
                minimal = dict(defaults, action=action, client_id="example", session_handle="one")
                if action == "activate":
                    minimal.update(target_type="role", name="editor")
                for key in (None, *values):
                    with self.subTest(action=action, key=key):
                        args = dict(minimal)
                        if key is not None:
                            args[key] = values[key]
                        handler.reset_mock()
                        res = self.request("tools/call", params={"name": "role_session",
                                                                  "arguments": args})
                        if key is None or key in allowed:
                            self.assertEqual(res["result"]["structuredContent"], {"ok": True})
                            handler.assert_called_once()
                        else:
                            self.assertEqual(res["error"]["code"], -32602)
                            self.assertIn(repr(key), res["error"]["message"])
                            handler.assert_not_called()

    def test_route_fields_are_typed_and_exclusive_to_route(self) -> None:
        session = {"client_id": "client", "session_handle": "chat"}
        for action in ("activate", "status", "deactivate", "route"):
            args = {**session, "action": action}
            if action == "activate":
                args.update(target_type="role", name="bot")
            values = {"paths": [1], "auto_activate": 1} if action == "route" else {
                "paths": [], "auto_activate": False,
            }
            for key, value in values.items():
                with self.subTest(action=action, key=key):
                    response = self.request("tools/call", params={
                        "name": "role_session", "arguments": {**args, key: value},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn(key, response["error"]["message"])

    def test_studio_resource_and_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            Path, "cwd", return_value=Path(tmp).resolve()
        ), patch.dict(os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": str(Path(tmp) / "user")}):
            (resource,) = self.request("resources/list")["result"]["resources"]
            self.assertEqual(resource["uri"], STUDIO_APP_URI)
            self.assertEqual(resource["mimeType"], MCP_APP_MIME_TYPE)
            self.assertEqual(resource["_meta"], {"ui": {"prefersBorder": False}})
            tools = {tool["name"]: tool for tool in self.request("tools/list")["result"]["tools"]}
            opening = tools["studio_open"]
            self.assertEqual(opening["title"], "Agent Workshop Studio")
            self.assertEqual(opening["_meta"]["ui"], {"resourceUri": resource["uri"], "visibility": ["model", "app"]})
            self.assertEqual(opening["_meta"]["ui/resourceUri"], resource["uri"])
            self.assertEqual(opening["_meta"]["openai/ui"], {"entrypoints": [{"type": "global"}]})
            self.assertEqual([name for name, tool in tools.items() if "openai/ui" in tool.get("_meta", {})],
                             ["studio_open"])
            self.assertEqual(opening["_meta"]["com.google.antigravity/ui"]["entrypoints"], [
                {"type": "aux_pane", "title": "Agent Workshop"}, {"type": "global", "title": "Agent Workshop"},
            ])
            for name in ("studio_snapshot", "studio_role_manage", "studio_team_manage",
                         "studio_job_manage", "studio_inbox_manage", "studio_overview_action"):
                self.assertEqual(tools[name]["_meta"], {"ui": {"visibility": ["app"]}})
            for params in ({}, {"uri": "ui://agent-workshop/unknown"}, {"uri": None}):
                self.assertEqual(self.request("resources/read", params=params)["error"]["code"], -32602)
            with patch.dict(os.environ, {"AGENT_WORKSHOP_STUDIO_HTML": ""}):
                (page,) = self.request("resources/read", params={"uri": resource["uri"]})["result"]["contents"]
            self.assertIn("<!doctype html>", page["text"].lower())
            self.assertEqual({k: page[k] for k in ("_meta", "mimeType", "uri")},
                             {k: resource[k] for k in ("_meta", "mimeType", "uri")})

    def test_studio_html_override_bounds_and_encoding(self) -> None:
        def read():
            return self.request("resources/read", params={"uri": STUDIO_APP_URI})

        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "studio.html"
            with patch.dict(os.environ, {"AGENT_WORKSHOP_STUDIO_HTML": str(page)}):
                self.assertEqual(read()["error"]["code"], -32603)
                for value in (b"", b" ", b"\xff", b"x" * (10 * 1024 * 1024 + 1)):
                    page.write_bytes(value)
                    self.assertEqual(read()["error"]["code"], -32603)
                html = "<html>Studio \u2713</html>"
                page.write_bytes(html.encode("utf-8"))
                self.assertEqual(read()["result"]["contents"][0]["text"], html)

    def test_stdio_emits_only_responses_and_flushes_every_line(self) -> None:
        stdin = io.StringIO(
            '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            '{"jsonrpc":"2.0","method":"notifications/cancelled"}\n'
            '{not-json}\n'
            '{"jsonrpc":"2.0","method":"ping","id":NaN}\n'
            '42\n'
            '{"jsonrpc":"2.0","method":"ping","id":"last"}\n'
        )
        stdout = io.StringIO()
        with patch.object(stdout, "flush", wraps=stdout.flush) as flush:
            self.server.serve_stdio(stdin, stdout)
        responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(flush.call_count, 4)
        self.assertEqual(
            [response["error"]["code"] for response in responses[:-1]], [-32700, -32700, -32600]
        )
        self.assertTrue(all(response["id"] is None for response in responses[:-1]))
        self.assertEqual(responses[-1], {"jsonrpc": "2.0", "id": "last", "result": {}})

    def test_stdio_flushes_each_response_before_the_next_readline(self) -> None:
        stdin = Mock(spec=["readline"])
        stdout = io.StringIO()

        def requests():
            yield '{"jsonrpc":"2.0","method":"ping","id":1}\n'
            self.assertEqual(flush.call_count, 1)
            self.assertEqual(json.loads(stdout.getvalue())["id"], 1)
            yield "\n"
            self.assertEqual(flush.call_count, 2)
            error = json.loads(stdout.getvalue().splitlines()[-1])["error"]
            self.assertEqual(error["code"], -32700)
            yield '{"jsonrpc":"2.0","method":"ping","id":2}\n'
            self.assertEqual(flush.call_count, 3)
            self.assertEqual(json.loads(stdout.getvalue().splitlines()[-1])["id"], 2)
            yield ""

        stdin.readline.side_effect = requests()
        with patch.object(stdout, "flush", wraps=stdout.flush) as flush:
            self.server.serve_stdio(stdin, stdout)
        self.assertEqual(stdin.readline.call_count, 4)

    def test_stdio_reconfigures_text_wrappers_for_utf8_and_write_through(self) -> None:
        request = '{"jsonrpc":"2.0","method":"ping","id":"测试"}\n'.encode("utf-8")
        output = io.BytesIO()
        with (
            io.TextIOWrapper(io.BytesIO(request), encoding="ascii") as stdin,
            io.TextIOWrapper(output, encoding="ascii") as stdout,
        ):
            self.server.serve_stdio(stdin, stdout)
            self.assertFalse(stdin.write_through)
            self.assertTrue(stdout.write_through)
            self.assertEqual(json.loads(output.getvalue())["id"], "测试")
            self.assertNotIn(b"\r", output.getvalue())

    def test_request_validation(self) -> None:
        for invalid in (
            None,
            [],
            {},
            {"jsonrpc": "1.0", "method": "ping", "id": 1},
            {"jsonrpc": "2.0", "method": 2},
            {"jsonrpc": "2.0", "method": "ping", "id": True},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.server.handle_message(invalid)["error"]["code"], -32600)
        self.assertIsNone(self.server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/initialized",
        }))
        self.assertEqual(self.request("unknown")["error"]["code"], -32601)
        response = self.request("ping", id=None)
        self.assertEqual(response, {"jsonrpc": "2.0", "id": None, "result": {}})

    def test_invalid_tool_params(self) -> None:
        for params in (
            None, [], {}, {"name": 1}, {"name": "unknown"},
            {"name": "collab_status", "arguments": None},
            {"name": "collab_status", "arguments": []},
            {"name": "collab_status", "arguments": {"task_id": True}},
            {"name": "collab_start", "arguments": {"repo": ".", "prompt": "Review"}},
            {"name": "collab_start", "arguments": {
                "repo": ".", "prompt": "Review", "allow_paths": [1],
            }},
            {"name": "collab_start", "arguments": {
                "repo": ".", "prompt": "Review", "allow_paths": [], "sandbox": "unsupported",
            }},
            {"name": "collab_start", "arguments": {
                "repo": ".", "prompt": "Review", "allow_paths": [], "role": True,
            }},
            {"name": "collab_review", "arguments": {"task_id": "task", "stat_only": "true"}},
            {"name": "collab_apply", "arguments": {
                "task_id": "task", "dry_run": False, "confirm_apply": 1,
            }},
            {"name": "collab_resume", "arguments": {"task_id": "task", "prompt": "x", "extra": 1}},
            {"name": "memory_route", "arguments": {"max_cards": True}},
            {"name": "memory_route", "arguments": {"max_cards": 1.5}},
            {"name": "role_create", "arguments": {"name": "sample", "scope": "global"}},
            {"name": "role_create", "arguments": {"name": "sample", "sandbox": "invalid"}},
            {"name": "role_evolve", "arguments": {"role_name": "sample", "action": "unknown"}},
            {"name": "role_evolve", "arguments": {
                "role_name": "sample", "action": "distill", "merged_entries": [False],
            }},
        ):
            with self.subTest(params=params):
                response = self.request("tools/call", params=params)
                self.assertEqual(response["id"], 7)
                self.assertEqual(response["error"]["code"], -32602)

    def test_studio_uses_public_roles_exports(self) -> None:
        source = Path(studio.__file__).read_text(encoding="utf-8")
        imports = [
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ImportFrom) and node.module
            and (node.module == "agent_workshop.roles" or node.module.startswith("agent_workshop.roles."))
        ]
        self.assertEqual({node.module for node in imports}, {"agent_workshop.roles"})
        names = {alias.name for node in imports for alias in node.names}
        self.assertFalse(any(name.startswith("_") for name in names))
        self.assertLessEqual({
            "is_valid_definition_name", "resolve_managed_path", "resolve_scope_root",
            "role_to_dict", "team_to_dict", "require_clean_text",
        }, names)

    def test_studio_manage_rejects_unexpected_operation_fields(self) -> None:
        for tool, operation, field, value in (
            ("role", "load", "force", False),
            ("role", "delete", "target", "lessons"),
            ("role", "create", "apply", False),
            ("role", "update", "from_template", None),
            ("role", "update", "force", False),
            ("role", "create", "expected_lessons_hash", "a" * 64),
            ("role", "load", "expected_lessons_hash", "a" * 64),
            ("role", "rollback_lessons", "expected_lessons_hash", "a" * 64),
            ("role", "consolidate_apply", "expected_lessons_hash", "a" * 64),
            ("role", "list_candidates", "candidate_id", "review"),
            ("role", "propose", "target", "lessons"),
            ("role", "promote", "merged_entries", []),
            ("role", "discard", "target", "lessons"),
            ("role", "distill", "trigger", "Review"),
            ("role", "consolidate_preview", "apply", False),
            ("role", "consolidate_apply", "merged_entries", []),
            ("role", "rollback_lessons", "confirm_custom", False),
            ("team", "load", "members", []),
            ("team", "delete", "force", False),
            ("team", "inspect_state", "kind", "squad"),
            ("team", "create", "role_md", "Role content"),
            ("team", "update", "force", False),
            ("team", "update", "from_template", None),
        ):
            with self.subTest(tool=tool, operation=operation, field=field):
                response = self.request("tools/call", params={
                    "name": f"studio_{tool}_manage",
                    "arguments": {"operation": operation, "name": "sample", field: value},
                })
                self.assertEqual(response["error"]["code"], -32602)
                self.assertIn("Unexpected arguments", response["error"]["message"])
                self.assertIn(repr(field), response["error"]["message"])

    def test_studio_role_manage_requires_operation_fields(self) -> None:
        for bad in ({"expected_lessons_hash": "a" * 64},
                    {"expected_lessons_hash": False, "lessons_md": "draft"}):
            response = self.request("tools/call", params={
                "name": "studio_role_manage",
                "arguments": {"operation": "update", "name": "sample", **bad},
            })
            self.assertEqual(response["error"]["code"], -32602)
            self.assertIn("expected_lessons_hash", response["error"]["message"])
        for operation, fields in (
            ("propose", {"trigger": "Review", "mistake": "Missed a check",
                         "rule": "Verify boundaries", "evidence": "A check failed"}),
            ("promote", {"candidate_id": "review"}),
            ("discard", {"candidate_id": "review"}),
            ("consolidate_apply", {"expected_source_hash": "s", "expected_plan_hash": "p"}),
        ):
            for missing in fields:
                with self.subTest(operation=operation, missing=missing):
                    response = self.request("tools/call", params={
                        "name": "studio_role_manage",
                        "arguments": {"operation": operation, "name": "absent",
                                      **{key: value for key, value in fields.items() if key != missing}},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn(repr(missing), response["error"]["message"])

    def test_role_evolve_requires_action_specific_arguments(self) -> None:
        required = {
            "propose": {
                "trigger": "Review", "mistake": "Missed a check",
                "rule": "Verify boundary cases.", "evidence": "A boundary case failed.",
            },
            "promote": {"candidate_id": "review"},
            "discard": {"candidate_id": "review"},
        }
        for action, fields in required.items():
            for missing in fields:
                with self.subTest(action=action, missing=missing):
                    arguments = {key: value for key, value in fields.items() if key != missing}
                    response = self.request("tools/call", params={
                        "name": "role_evolve",
                        "arguments": {"role_name": "sample", "action": action, **arguments},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn(repr(missing), response["error"]["message"])


class MCPToolTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = self.root / "config.toml"
        self.config.write_text("", encoding="utf-8")
        self.state_dir = self.root / "state"
        self.server = AgentWorkshopMCPServer(config_path=self.config, state_dir=self.state_dir)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("AGENT_WORKSHOP_")}
        env_patch = patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def request(self, method, **fields):
        return self.server.handle_message({"jsonrpc": "2.0", "method": method, "id": 1, **fields})

    def call_tool(self, name, arguments=None, *, is_error=False):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        response = self.request("tools/call", params=params)
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertIs(result["isError"], is_error, result)
        (content,) = result["content"]
        self.assertEqual(content["type"], "text")
        self.assertEqual(json.loads(content["text"]), result["structuredContent"])
        return result

    def assert_tool_disabled(self, module, name, arguments=None):
        response = self.request("tools/call", params={"name": name, "arguments": arguments or {}})
        self.assertEqual(response["error"], {
            "code": -32602,
            "message": f"Tool {name!r} is disabled because module {module!r} is disabled.",
        })

    def test_studio_global_and_project_roots(self) -> None:
        user = self.root / "user"
        with patch.object(Path, "cwd", return_value=self.root), patch.dict(
            os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": str(user)}
        ):
            snapshot = self.call_tool("studio_open", {})["structuredContent"]
            self.assertEqual(snapshot, {
                "tab": "bots",
                "modules": {"roles": True, "collab": True, "memory": True, "jobs": True},
                "default_backend": "codex", "available_backends": ["antigravity", "codex", "dsh", "gemini", "generic"],
                "project_root": None, "user_root": str(user), "memory_root": None,
                "templates": {"roles": ["blank-role", "code-reviewer", "doc-auditor"],
                              "teams": ["delivery-squad", "review-panel"]},
                "roles": [], "teams": [], "definition_errors": [], "tasks": [],
                "jobs": [], "inbox_items": [],
                "inbox_summary": {"total": 0, "unread": 0, "read": 0, "resolved": 0,
                                  "archived": 0, "action_required": 0},
            })
            for value in (None, ""):
                result = self.call_tool("studio_role_manage", {
                    "name": "bot", "operation": "create", "scope": "project", "project_root": value,
                }, is_error=True)
                self.assertEqual(result["structuredContent"]["error"],
                                 "Select or enter a project_root path for project scope.")

            (self.root / ".agent-workshop.toml").write_text("[modules]\nroles = false\n", "utf-8")
            self.assertEqual(studio.detect_studio_project(), self.root)
            names = {tool["name"] for tool in self.request("tools/list")["result"]["tools"]}
            self.assertTrue(names.isdisjoint(_ROLE_TOOLS))
            result = self.call_tool("studio_snapshot", {"tab": "overview", "project_root": None})["structuredContent"]
            self.assertEqual(result["project_root"], str(self.root))
            self.assertEqual(result["tab"], "overview")
            self.assertFalse(result["modules"]["roles"])

            args = {"name": "bot", "operation": "create", "scope": "user"}
            self.assert_tool_disabled("roles", "studio_role_manage", args)
            with patch.object(studio, "detect_studio_project", side_effect=AssertionError("Project autodetected")):
                self.call_tool("studio_role_manage", {**args, "user_only": True})
                result = self.call_tool("studio_snapshot", {"user_only": True})["structuredContent"]
                self.assertTrue(result["modules"]["roles"])
                self.assertIsNone(result["project_root"])
                self.assertEqual([item["scope"] for item in result["roles"]], ["user"])
                result = self.call_tool("studio_role_manage", {
                    **args, "scope": "project", "user_only": True,
                }, is_error=True)
                self.assertEqual(result["structuredContent"]["error"],
                                 "Select or enter a project_root path for project scope.")
            self.assertFalse((self.root / ".agent-workshop").exists())
            self.assertEqual(self.request("prompts/list")["result"]["prompts"], [])
            self.assertEqual([entry["uri"] for entry in self.request("resources/list")["result"]["resources"]],
                             [STUDIO_APP_URI])

            other = self.root / "other-project"
            result = self.call_tool("studio_role_manage", {
                **args, "name": "other-bot", "scope": "project", "project_root": str(other),
            })["structuredContent"]
            self.assertEqual(result["scope"], "project")
            result = self.call_tool("studio_snapshot", {"project_root": str(other)})["structuredContent"]
            self.assertEqual(result["project_root"], str(other))
            self.assertCountEqual([item["name"] for item in result["roles"]], ["other-bot", "bot"])
            result = self.call_tool("studio_open", {"user_only": True, "project_root": ""})["structuredContent"]
            self.assertEqual([item["name"] for item in result["roles"]], ["bot"])
        with self.assertRaisesRegex(ValueError, "tab"):
            build_studio_snapshot(AppConfig(self.state_dir), project_root=None, user_root=user, tab="bad")

    def test_sidebar_open_and_refresh_only_return_tasks_from_the_selected_project(self) -> None:
        project = self.root / "project"
        other = self.root / "other"
        for folder in (project, other):
            folder.mkdir()
            (folder / ".agent-workshop.toml").write_text("", encoding="utf-8")
        for task_id, repo, target in (
            ("local", str(project), str(project / "src")),
            ("direct", None, str(project)),
            ("foreign", str(other), str(project)),
            ("unknown", None, None),
            ("malformed", ["not-a-path"], str(project)),
        ):
            directory = self.state_dir / "tasks" / task_id
            directory.mkdir(parents=True)
            (directory / "meta.json").write_text(json.dumps({
                "task_id": task_id, "repo_root": repo, "target_dir": target,
            }), encoding="utf-8")

        def task_ids(name, **args):
            data = self.call_tool(name, args)["structuredContent"]
            return [task["task_id"] for task in data["tasks"]]

        with patch.dict(os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": str(self.root / "user")}):
            with patch.object(Path, "cwd", return_value=project):
                self.assertCountEqual(task_ids("studio_open"), ["local", "direct"])
                self.assertEqual(task_ids("studio_snapshot", project_root=str(other)), ["foreign"])
            with patch.object(Path, "cwd", return_value=self.root), patch.object(
                studio, "list_tasks", side_effect=AssertionError("unexpected global task scan"),
            ):
                self.assertEqual(task_ids("studio_open"), [])
                self.assertEqual(task_ids("studio_snapshot", user_only=True), [])
                (project / ".agent-workshop.toml").write_text("[modules]\ncollab=false\n", encoding="utf-8")
                self.assertEqual(task_ids("studio_open", project_root=str(project)), [])

    def test_studio_user_only_conflicts_with_explicit_project_root(self) -> None:
        for tool, fields in (
            ("studio_open", {}),
            ("studio_snapshot", {}),
            ("studio_role_manage", {"operation": "load", "name": "bot"}),
            ("studio_team_manage", {"operation": "load", "name": "crew"}),
            ("studio_job_manage", {"operation": "list"}),
            ("studio_inbox_manage", {"operation": "list"}),
            ("studio_overview_action", {"operation": "sync_shortcuts"}),
        ):
            with self.subTest(tool=tool), patch.object(self.server, "_load_config") as load_config:
                response = self.request("tools/call", params={"name": tool, "arguments": {
                    **fields, "user_only": True, "project_root": str(self.root),
                }})
                self.assertEqual(response["error"], {
                    "code": -32602, "message": "Cannot specify project_root when user_only is true.",
                })
                load_config.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Cannot specify project_root"):
            studio.resolve_studio_roots(self.root, self.root / "user", user_only=True)

    def test_studio_catalog_and_discovery_survive_corrupt_definitions(self) -> None:
        user = self.root / "user"
        with patch.object(Path, "cwd", return_value=self.root), patch.dict(
            os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": str(user)}
        ):
            self.call_tool("studio_role_manage", {
                "operation": "create", "name": "reviewer", "scope": "user",
            })
            self.call_tool("studio_team_manage", {
                "operation": "create", "name": "reviewers", "scope": "user", "members": ["reviewer"],
            })
            for kind in ("role", "team"):
                broken = user / f"{kind}s" / "broken"
                broken.mkdir()
                (broken / f"{kind}.toml").write_text("[", encoding="utf-8")

            for tool in ("studio_open", "studio_snapshot"):
                with self.subTest(tool=tool):
                    snapshot = self.call_tool(tool)["structuredContent"]
                    self.assertEqual([role["name"] for role in snapshot["roles"]], ["reviewer"])
                    self.assertEqual([team["name"] for team in snapshot["teams"]], ["reviewers"])
                    errors = snapshot["definition_errors"]
                    self.assertEqual(len(errors), 2)
                    for kind, error in zip(("role", "team"), errors):
                        self.assertEqual({key: error[key] for key in ("kind", "name", "scope", "path")}, {
                            "kind": kind, "name": "broken", "scope": "user",
                            "path": str(user / f"{kind}s" / "broken"),
                        })
                        self.assertIn(f"Invalid TOML in {error['path']}", error["error"])

            resources = self.request("resources/list")
            self.assertIn("result", resources, resources)
            self.assertEqual({item["uri"] for item in resources["result"]["resources"]}, {
                STUDIO_APP_URI, "agent-workshop://role/reviewer", "agent-workshop://team/reviewers",
            })
            prompts = self.request("prompts/list")
            self.assertIn("result", prompts, prompts)
            self.assertEqual({item["name"] for item in prompts["result"]["prompts"]}, {
                "role-reviewer", "team-reviewers",
            })

    def test_studio_role_crud_and_scoped_evolution(self) -> None:
        def bot(operation, scope="user", **fields):
            return self.call_tool("studio_role_manage", {
                "name": "bot", "operation": operation, "scope": scope,
                "project_root": str(self.root), "user_root": str(self.root / "user"), **fields,
            })["structuredContent"]

        user = bot("create", from_template="code-reviewer", backend="generic", default_sandbox="workspace-write")
        self.assertEqual(user["default_sandbox"], "workspace-write")
        self.assertIn("Code Reviewer", user["role_md"])
        project = bot("create", scope="project", from_template=None)
        self.assertEqual(bot("load"), user)
        self.assertNotEqual(project["path"], user["path"])
        edits = bot("update", backend=None, role_md="User bot", effort="high")
        self.assertIsNone(edits["backend"])
        self.assertEqual(bot("load"), edits)
        self.assertEqual(bot("load", scope="project"), project)
        proposal = {"trigger": "Review", "mistake": "Missing check", "rule": "Inspect diffs.",
                    "evidence": "A diff was missed."}
        first = bot("propose", **proposal)
        self.assertEqual(bot("list_candidates"), {"candidates": [first]})
        self.assertEqual(bot("list_candidates", scope="project"), {"candidates": []})
        self.assertEqual(bot("promote", candidate_id=first["candidate_id"])["target"], "lessons")
        self.assertIn(proposal["rule"], bot("load")["lessons_md"])
        self.assertFalse(bot("distill")["applied"])
        second = bot("propose", **proposal)
        self.assertTrue(bot("discard", candidate_id=second["candidate_id"])["discarded"])
        self.assertTrue(bot("delete")["deleted"])
        self.assertEqual(bot("load", scope="project"), project)

    def test_studio_lesson_update_conflicts_do_not_persist_sibling_edits_or_leak_content(self):
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}

        def bot(op, *, scope="project", error=False, **fields):
            return self.call_tool("studio_role_manage", {
                **roots, "name": "bot", "scope": scope, "operation": op, **fields,
            }, is_error=error)["structuredContent"]

        user = bot("create", scope="user", lessons_md="user notes")
        base = bot("create", lessons_md="first\r\n")
        version = base["lessons_hash"]
        self.assertEqual(version, hashlib.sha256(b"first\r\n").hexdigest())
        self.assertEqual(version, bot("load")["lessons_hash"])
        self.assertEqual(version, bot("consolidate_preview")["source_hash"])
        self.assertIn("expected_lessons_hash", bot("update", error=True, lessons_md="draft")["error"])
        self.assertEqual(bot("load"), base)
        self.assertEqual(bot("update", lessons_md=base["lessons_md"]), base)

        self.call_tool("role_learn", {
            **roots, "role_name": "bot", "action": "record",
            "trigger": "Review", "rule": "server-side note", "reason": "New evidence",
        })
        current = bot("load")
        self.assertNotEqual(current["lessons_hash"], version)
        stale = dict(lessons_md="draft text", role_md="not saved", description="not saved",
                     expected_lessons_hash=version)
        error = bot("update", error=True, **stale)
        self.assertEqual(error["code"], "lessons_conflict")
        for text in ("server-side note", "draft text", current["lessons_hash"]):
            self.assertNotIn(text, json.dumps(error))
        self.assertEqual(bot("load"), current)
        self.assertEqual(bot("load", scope="user"), user)
        wrong_scope = bot("update", scope="user", error=True, **stale)
        self.assertEqual(wrong_scope["code"], "lessons_conflict")
        self.assertEqual(bot("load", scope="user"), user)
        other = bot("update", description="metadata")
        self.assertEqual(other["lessons_hash"], current["lessons_hash"])
        merged = bot("update", expected_lessons_hash=current["lessons_hash"],
                     lessons_md=current["lessons_md"] + "\nuser draft\n")
        self.assertEqual(bot("load"), merged)
        self.assertIn("server-side note", merged["lessons_md"])
        self.assertIn("user draft", merged["lessons_md"])
        self.assertEqual(bot("load", scope="user"), user)
        self.assertEqual(bot("update", error=True, **stale)["code"], "lessons_conflict")

    def test_studio_lesson_merge_respects_current_guard_and_missing_files(self):
        roots = {"project_root": str(self.root), "scope": "project", "name": "guarded"}
        role = self.call_tool("studio_role_manage", {
            **roots, "operation": "create", "lessons_md": "before",
        })["structuredContent"]
        path = Path(role["path"]) / "LESSONS.md"
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["blocked-[0-9]+"]\n', encoding="utf-8",
        )
        update = {**roots, "operation": "update", "expected_lessons_hash": role["lessons_hash"]}
        result = self.call_tool("studio_role_manage", {
            **update, "lessons_md": "blocked-47",
        }, is_error=True)
        self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
        self.assertNotIn("blocked-47", json.dumps(result))
        self.assertEqual(path.read_bytes(), b"before")
        path.unlink()
        missing = self.call_tool("studio_role_manage", {
            **update, "lessons_md": "draft",
        }, is_error=True)["structuredContent"]
        self.assertEqual(missing["code"], "lessons_conflict")
        self.assertFalse(path.exists())

    def test_studio_consolidation_uses_the_selected_definition_and_never_distills(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}

        def bot(operation, scope="user", **fields):
            return self.call_tool("studio_role_manage", {
                **roots, "operation": operation, "scope": scope, "name": "bot", **fields,
            })["structuredContent"]

        source = {"name": "Guide", "path": "docs", "summary": "Reference"}
        user = bot("create", skills=["review"], knowledge=[source], core_lessons_limit=2)
        self.assertEqual(user["skills"], ["review"])
        updated = bot("update", skills=["check"], knowledge=user["knowledge"], core_lessons_limit=1)
        self.assertEqual(updated["core_lessons_limit"], 1)
        self.assertEqual(updated["knowledge"][0]["summary"], source["summary"])
        self.assertEqual(updated["skills"], ["check"])
        self.call_tool("role_learn", {
            **roots, "role_name": "bot", "action": "record", "trigger": "Review",
            "rule": "Original rule", "reason": "Check the scope",
        })
        original = bot("load")
        project = bot("create", scope="project")
        with (
            patch.object(self.server, "_role_evolve") as evolve,
            patch(f"{_SERVER}.distill_lessons") as distill,
        ):
            preview = bot("consolidate_preview")
            self.assertEqual(preview["scope"], "user")
            self.assertEqual(bot("consolidate_preview", scope="project")["scope"], "project")
            (entry,) = preview["proposed_entries"]
            applied = bot("consolidate_apply", expected_source_hash=preview["source_hash"],
                          curated_entries=[{**entry, "rule": "Updated rule", "tags": ["new"]}],
                          confirm_custom=True, max_snapshots=2)
            self.assertTrue(applied["applied"])
            self.assertIn("Updated rule", bot("load")["lessons_md"])
            self.assertEqual(bot("load", scope="project"), project)
            restored = bot("rollback_lessons", snapshot_id=applied["snapshot_id"],
                           expected_current_hash=applied["after_hash"])
            self.assertTrue(restored["restored"])
            self.assertEqual(bot("load"), original)
            self.assertEqual(bot("load", scope="project"), project)
            # Studio extracts the current hash from this error only after a guarded rollback fails.
            bot("update", lessons_md=original["lessons_md"] + "\nNew correction\n",
                expected_lessons_hash=original["lessons_hash"])
            current = bot("consolidate_preview")["source_hash"]
            conflict = self.call_tool("studio_role_manage", {
                **roots, "operation": "rollback_lessons", "name": "bot", "scope": "user",
            }, is_error=True)["structuredContent"]
            self.assertIn(
                f"LESSONS.md has subsequent changes (after={applied['after_hash']}, current={current})",
                conflict["error"],
            )
            self.assertIn("New correction", bot("load")["lessons_md"])
            self.assertTrue(bot("rollback_lessons", expected_current_hash=current, confirm_overwrite=True)["restored"])
            self.assertEqual(bot("load"), original)
            response = self.request("tools/call", params={
                "name": "studio_role_manage", "arguments": {
                    **roots, "operation": "unknown", "name": "bot",
                },
            })
            self.assertEqual(response["error"]["code"], -32602)
            evolve.assert_not_called()
            distill.assert_not_called()

    def test_studio_team_crud_state_previews_and_inspection(self) -> None:
        def team(operation, scope="user", **fields):
            return self.call_tool("studio_team_manage", {
                "name": "crew", "operation": operation, "scope": scope,
                "project_root": str(self.root), "user_root": str(self.root / "user"), **fields,
            })["structuredContent"]

        result = team("create", from_template="delivery-squad")
        state = Path(result["state_dir"])
        self.assertEqual(set(result["state_previews"]), {"board.md", "roster.md"})
        team("create", scope="project", members=["reviewer"])
        updated = team("update", actions={}, shared_state_files=["nested/notes.md"], team_md="Current crew")
        self.assertEqual(updated["actions"], {})
        self.assertEqual(updated["team_md"], "Current crew")
        line = "A" * 1023
        prefix = (line + "\n") * 63 + line
        (state / "nested/notes.md").write_bytes((prefix + "\u2603" + "more").encode("utf-8"))
        (state / ".state.lock").touch()
        loaded = team("load")
        self.assertEqual(loaded["state_previews"], {"nested/notes.md": prefix})
        self.assertEqual(loaded["state_previews_redacted"], [])
        spec = load_team("crew", scope="user", project_root=self.root, user_root=self.root / "user")
        self.assertNotIn("state_previews", serialize_team(spec, include_state_previews=False))
        report = team("inspect_state")
        self.assertTrue(report["clean"])
        self.assertEqual(report["existing_files"], ["board.md", "nested/notes.md", "roster.md"])
        self.assertEqual(report["declared_files"], ["nested/notes.md"])
        self.assertTrue(team("delete")["deleted"])
        self.assertFalse(state.exists())
        self.assertEqual(team("load", scope="project")["kind"], "panel")

    def test_studio_team_previews_redact_configured_findings_and_scan_errors(self) -> None:
        config = self.root / ".agent-workshop.toml"
        config.write_text(
            '[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n'
            'extra_blocked_filenames = ["restricted-note.txt"]\n', encoding="utf-8",
        )
        create_team(
            "crew", kind="squad", members=["reviewer"], team_md="Charter",
            shared_state_files=("note.txt", "restricted-note.txt", "clean.txt", "missing.txt"),
            project_root=self.root,
        )
        state = load_team("crew", scope="project", project_root=self.root).state_dir
        assert state is not None
        values = {
            "note.txt": "fixture-742", "restricted-note.txt": "blocked sample text",
            "clean.txt": "ordinary progress", "undeclared.txt": "private draft sample",
        }
        for filename, content in values.items():
            (state / filename).write_text(content, encoding="utf-8")
        (state / "missing.txt").unlink()
        arguments = {"name": "crew", "project_root": str(self.root), "user_root": str(self.root / "user")}
        marker = (
            "[REDACTED by Secret Guard: potential secret or scan error detected — run inspect_state for details]"
        )

        result = self.call_tool("studio_team_manage", {"operation": "load", **arguments})
        payload = result["structuredContent"]
        self.assertEqual(payload["state_previews"], {
            "note.txt": marker, "restricted-note.txt": marker, "clean.txt": values["clean.txt"],
        })
        self.assertEqual(payload["state_previews_redacted"], ["note.txt", "restricted-note.txt"])
        for filename in ("note.txt", "restricted-note.txt", "undeclared.txt"):
            self.assertNotIn(values[filename], json.dumps(result))

        report = self.call_tool("studio_team_manage", {"operation": "inspect_state", **arguments},
                                is_error=True)["structuredContent"]
        self.assertIn("undeclared.txt", report["existing_files"])

        with patch.object(studio, "scan_text", side_effect=RuntimeError(values["clean.txt"])):
            result = self.call_tool("studio_team_manage", {"operation": "load", **arguments})
        self.assertIn("clean.txt", result["structuredContent"]["state_previews_redacted"])
        for value in values.values():
            self.assertNotIn(value, json.dumps(result))

        config.write_text('[secret_guard]\nextra_patterns = ["["]\n', encoding="utf-8")
        result = self.call_tool("studio_team_manage", {"operation": "load", **arguments}, is_error=True)
        self.assertIn("invalid custom regex", result["structuredContent"]["error"])
        # A failed metadata scan blocks the tool. The preview serializer also fails closed.
        payload = serialize_team(load_team("crew", project_root=self.root), extra_patterns=("[",))
        self.assertEqual(payload["state_previews"], {name: marker for name in (
            "note.txt", "restricted-note.txt", "clean.txt",
        )})
        self.assertEqual(payload["state_previews_redacted"], ["note.txt", "restricted-note.txt", "clean.txt"])
        for value in values.values():
            self.assertNotIn(value, json.dumps(result))

    def test_team_read_paths_guard_metadata_charters_and_actions(self) -> None:
        user = self.root / "user"
        roots = {"project_root": str(self.root), "user_root": str(user)}
        create_team("crew", members=["bot"], project_root=self.root, description="private-41")
        create_team("charter", members=["bot"], project_root=self.root, team_md="private-42")
        create_team("squad", members=["bot"], project_root=self.root, kind="squad", actions={
            "audit": {"owner": "bot", "description": "private-43", "reads": [], "writes": []},
        })
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["private-[0-9]+"]\n', encoding="utf-8",
        )
        for tool, fields in (
            ("role_list", {}), ("studio_snapshot", {"tab": "teams"}),
            ("studio_team_manage", {"operation": "load", "name": "crew"}),
            ("studio_team_manage", {"operation": "load", "name": "charter"}),
            ("studio_team_manage", {"operation": "load", "name": "squad"}),
            ("studio_team_manage", {"operation": "inspect_state", "name": "squad"}),
        ):
            with self.subTest(tool=tool, fields=fields):
                result = self.call_tool(tool, {**roots, **fields}, is_error=True)
                self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
                self.assertNotIn("private-", json.dumps(result))

        with patch.object(Path, "cwd", return_value=self.root), patch.dict(
            os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": str(user)}
        ):
            for method, params in (
                ("resources/list", {}), ("prompts/list", {}),
                ("resources/read", {"uri": "agent-workshop://team/charter"}),
                ("prompts/get", {"name": "team-squad"}),
            ):
                with self.subTest(method=method):
                    response = self.request(method, params=params)
                    self.assertIn("custom_pattern_0", response["error"]["message"])
                    self.assertNotIn("private-", json.dumps(response))

    def test_studio_rejected_create_leaves_no_definition(self) -> None:
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["restricted-example"]\n', encoding="utf-8",
        )
        for tool, fields in (("studio_role_manage", {"playbook_md": "restricted-example"}),
                             ("studio_team_manage", {"description": "restricted-example", "members": ["bot"]})):
            result = self.call_tool(tool, {"operation": "create", "name": "draft", "scope": "project",
                                          "project_root": str(self.root), **fields}, is_error=True)
            self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
            self.assertNotIn("restricted-example", result["structuredContent"]["error"])
        self.assertFalse((self.root / ".agent-workshop").exists())

    def test_studio_overview_module_gates_and_reports(self) -> None:
        def overview(operation, *, error=False, **fields):
            return self.call_tool("studio_overview_action", {
                "operation": operation, "project_root": str(self.root), **fields,
            }, is_error=error)["structuredContent"]

        memory = self.root / "memory"
        init_memory_store(root=memory)
        self.assertTrue(overview("memory_lint", memory_root=str(memory))["clean"])
        self.config.write_text(
            "[modules]\ncollab = false\nmemory = false\nroles = false\njobs = false\n", "utf-8",
        )
        for action, module in (
            ("task_check", "collab"), ("task_detail", "collab"), ("memory_lint", "memory"),
            ("sync_shortcuts", "roles"), ("role_health", "roles"),
        ):
            result = overview(action, error=True)
            self.assertIn(f"Module {module!r} is disabled", result["error"])
        self.assertTrue(overview("guard_scan", target_path=str(self.config))["clean"])
        self.assertCountEqual([t["name"] for t in self.request("tools/list")["result"]["tools"]], _CORE_TOOLS)

    def test_studio_guard_scan_loads_target_config_when_target_root_is_cwd(self) -> None:
        project = self.root / "selected-project"
        project.mkdir()
        (project / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["other-[0-9]+"]\n', encoding="utf-8",
        )
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["target-[0-9]+"]\n', encoding="utf-8",
        )
        target = self.root / "notes.txt"
        content = "target-326"
        target.write_text(content, encoding="utf-8")

        with patch.object(Path, "cwd", return_value=self.root):
            for path in (target, self.root):
                with self.subTest(path=path):
                    result = self.call_tool("studio_overview_action", {
                        "operation": "guard_scan", "project_root": str(project),
                        "target_path": str(path), "strict": True,
                    }, is_error=True)
                    findings = result["structuredContent"]["findings"]
                    self.assertEqual([finding["rule"] for finding in findings], ["custom_pattern_0"])
                    self.assertNotIn(content, json.dumps(result))

            # A global-only scan must not reintroduce cwd's project configuration.
            (self.root / ".agent-workshop.toml").write_text("broken = [", encoding="utf-8")
            result = self.call_tool("studio_overview_action", {
                "operation": "guard_scan", "user_only": True, "target_path": str(target),
            })
            self.assertTrue(result["structuredContent"]["clean"])

    def test_guard_scan_keeps_project_patterns_for_nested_files_until_overridden(self) -> None:
        child = self.root / "nested"
        child.mkdir()
        target = child / "note.txt"
        target.write_text("outer-123\ninner-456", encoding="utf-8")
        for folder, label, line in ((self.root, "outer", 1), (child, "inner", 2)):
            (folder / ".agent-workshop.toml").write_text(
                f'[secret_guard]\nextra_patterns = ["{label}-[0-9]+"]\n', encoding="utf-8",
            )
            result = self.call_tool("studio_overview_action", {
                "operation": "guard_scan", "project_root": str(self.root),
                "target_path": "nested/note.txt", "strict": True,
            }, is_error=True)
            (finding,) = result["structuredContent"]["findings"]
            self.assertEqual((finding["rule"], finding["line"]), ("custom_pattern_0", line))

    def test_dynamic_role_team_resources_prompts_and_shortcut_sync(self) -> None:
        user_dir = self.root / "user"
        plugin_dir = self.root / "plugin"
        (plugin_dir / "skills" / "custom-skill").mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text("{}", encoding="utf-8")
        unmanaged = plugin_dir / "skills" / "custom-skill" / "SKILL.md"
        unmanaged.write_text("---\nname: custom-skill\ndescription: Hand written\n---\nKeep me.\n", encoding="utf-8")

        with patch.object(Path, "cwd", return_value=self.root), patch.dict(
            os.environ, {
                "AGENT_WORKSHOP_USER_AGENTS_DIR": str(user_dir),
                "AGENT_WORKSHOP_ANTIGRAVITY_PLUGIN_DIR": str(plugin_dir),
            }
        ):
            self.call_tool("studio_role_manage", {
                "operation": "create", "name": "reviewer-a", "scope": "user",
                "user_root": str(user_dir), "description": "Focuses on architecture.",
            })
            self.call_tool("studio_team_manage", {
                "operation": "create", "name": "review-crew", "scope": "user",
                "user_root": str(user_dir), "from_template": "review-panel",
                "members": ["reviewer-a"], "description": "Cross-check crew.",
            })

            resources = self.request("resources/list")["result"]["resources"]
            uris = {r["uri"] for r in resources}
            self.assertIn(STUDIO_APP_URI, uris)
            self.assertIn("agent-workshop://role/reviewer-a", uris)
            self.assertIn("agent-workshop://team/review-crew", uris)

            role_res = self.request("resources/read", params={"uri": "agent-workshop://role/reviewer-a"})["result"]["contents"][0]
            self.assertEqual(role_res["mimeType"], "text/markdown")
            self.assertIn("Focuses on architecture.", role_res["text"])

            team_res = self.request("resources/read", params={"uri": "agent-workshop://team/review-crew"})["result"]["contents"][0]
            self.assertIn("Cross-check crew.", team_res["text"])
            self.assertIn("reviewer-a", team_res["text"])

            prompts = {p["name"]: p for p in self.request("prompts/list")["result"]["prompts"]}
            self.assertIn("role-reviewer-a", prompts)
            self.assertIn("team-review-crew", prompts)
            rendered = self.request("prompts/get", params={
                "name": "team-review-crew", "arguments": {"target": "src/", "focus": "locks"},
            })["result"]
            self.assertIn("src/", rendered["messages"][0]["content"]["text"])
            self.assertEqual(self.request("prompts/get", params={"name": "missing"})["error"]["code"], -32602)

            sync_report = self.call_tool("studio_overview_action", {
                "operation": "sync_shortcuts", "project_root": str(self.root), "user_root": str(user_dir),
            })["structuredContent"]
            self.assertEqual(sync_report["synced_roles"], ["reviewer-a"])
            self.assertEqual(sync_report["synced_teams"], ["review-crew"])
            self.assertTrue((plugin_dir / "skills" / "reviewer-a" / "SKILL.md").is_file())
            self.assertTrue((plugin_dir / "agents" / "reviewer-a.md").is_file())
            self.assertTrue((plugin_dir / "skills" / "review-crew" / "SKILL.md").is_file())
            self.assertTrue((plugin_dir / "agents" / "review-crew.md").is_file())
            self.assertEqual(unmanaged.read_text(encoding="utf-8"), "---\nname: custom-skill\ndescription: Hand written\n---\nKeep me.\n")

            for kind, name in (("role", "reviewer-a"), ("team", "review-crew")):
                prompt = self.request("prompts/get", params={"name": f"{kind}-{name}"})["result"]
                for surface, text in (
                    ("prompt", prompt["messages"][0]["content"]["text"]),
                    ("skill", (plugin_dir / "skills" / name / "SKILL.md").read_text(encoding="utf-8")),
                    ("agent", (plugin_dir / "agents" / f"{name}.md").read_text(encoding="utf-8")),
                ):
                    with self.subTest(kind=kind, surface=surface):
                        for marker in (
                            'role_session(action="activate"', f'target_type="{kind}"', f'name="{name}"',
                            "client_id", "session_handle", "常驻", "普通追问", 'action="status"',
                            "include_context=false", "include_context=true", "压缩恢复", "定义或经验更新",
                            "context_deferred",
                            "显式退出", 'action="deactivate"', 'role_learn(action="record"',
                            "trigger", "rule", "reason", "role_evolve", "撤销",
                            "role_load", "collab_start" if kind == "role" else "team_run",
                        ):
                            self.assertIn(marker, text)

            # Deleting the team prunes its managed shortcuts without touching unmanaged files.
            self.call_tool("studio_team_manage", {
                "operation": "delete", "name": "review-crew", "scope": "user", "user_root": str(user_dir),
            })
            prune_report = self.call_tool("studio_overview_action", {
                "operation": "sync_shortcuts", "project_root": str(self.root), "user_root": str(user_dir),
            })["structuredContent"]
            self.assertIn("skills/review-crew/SKILL.md", prune_report["removed_files"])
            self.assertIn("agents/review-crew.md", prune_report["removed_files"])
            self.assertFalse((plugin_dir / "skills" / "review-crew").exists())
            self.assertTrue(unmanaged.is_file())

    def test_route_regression_mcp_rejects_state_and_wrong_operation_fields(self) -> None:
        root = self.root / "user"
        create_role("reader", scope="user", user_root=root,
                    activation={"mode": "suggest", "keywords": ["Jacobian"]})
        tool = "studio_overview_action"
        case = {"id": "one", "query": "TET10 Jacobian", "intent": "route:role:reader",
                "expected": {"first": "role:user:reader", "decision": "recommend"}}
        args = {"operation": "route_regression", "user_only": True, "user_root": str(root), "cases": [case]}
        result = self.call_tool(tool, args)["structuredContent"]
        self.assertEqual(result["passed_before"], 1)
        self.assertNotIn(self.root.name, str(result))
        self.assertNotIn(case["query"], str(result))
        self.assertFalse(self.state_dir.exists())
        for extra in ({"query": ""}, {"paths": []}, {"target": "all"}, {"plugin_dir": None},
                      {"strict": False}, {"session_handle": "live"}, {"operation": "route_history"},
                      {"cases": [dict(case, auto_activate=True)]}, {"cases": [dict(case, intent=[])]},
                      {"overrides": [{"target": "role:user:reader", "activation": {"priority": True}}]}):
            res = self.request("tools/call", params={"name": tool, "arguments": {**args, **extra}})
            self.assertEqual(res["error"]["code"], -32602)
        self.config.write_text('[secret_guard]\nextra_patterns = ["TET10"]\n', encoding="utf-8")
        denial = self.call_tool(tool, args, is_error=True)["structuredContent"]
        self.assertNotIn("TET10", str(denial))
        self.config.write_text("[modules]\nroles=false\n", encoding="utf-8")
        self.assertIn("disabled", self.call_tool(tool, args, is_error=True)["structuredContent"]["error"])

    def test_studio_context_preview_requires_exact_scope_and_accepts_only_read_inputs(self) -> None:
        roots = {"user_root": self.root / "user", "project_root": self.root / "project"}
        for scope in ("user", "project"):
            create_role("shared", scope=scope, role_md=f"{scope} 中文", **roots)
        create_team("board", scope="user", members=["shared"], **roots)
        args = {k: str(v) for k, v in roots.items()}
        for kind, name in (("role", "shared"), ("team", "board")):
            tool = f"studio_{kind}_manage"
            base = {**args, "operation": "context_preview", "name": name}
            for extra in ({}, {"scope": "user", "force": False}, {"scope": "user", "record_hits": True},
                          {"scope": "user", "char_budget": True}, {"scope": "user", "tags": ["x", 1]},
                          {"scope": "user", "role_md": "change"}, {"scope": "user", "apply": False},
                          {"scope": "user", "operation": "load", "query": "x"}):
                res = self.request("tools/call", params={"name": tool, "arguments": {**base, **extra}})
                self.assertEqual(res["error"]["code"], -32602)
            ok = {**base, "scope": "user", "query": "demo", "tags": ["案例"], "topic_limit": 0}
            result = self.call_tool(tool, {**ok, "char_budget": 3})["structuredContent"]
            self.assertEqual(result["scope"], "user")
            self.assertEqual(result["target_type"], kind)
            self.assertEqual(result["members"][0]["sections"][0]["excerpt"], "use" if kind == "role" else "pro")
            self.assertNotIn(self.root.name, str(result))
            self.call_tool(tool, {**ok, "char_budget": -1}, is_error=True)
            self.assertFalse(self.state_dir.exists())
            self.config.write_text('[secret_guard]\nextra_patterns = ["hidden-42"]\n', encoding="utf-8")
            protected = self.call_tool(tool, {**ok, "query": "hidden-42"}, is_error=True)
            self.assertNotIn("hidden-42", str(protected))
            self.assertNotIn(self.root.name, str(protected))
            self.config.write_text("", encoding="utf-8")

    def test_studio_health_only_accepts_client_selection_and_roots(self) -> None:
        user, project = self.root / "user", self.root / "project"
        create_role("reader", scope="user", user_root=user)
        create_role("writer", project_root=project, user_root=user)
        args = {"operation": "role_health", "target": "all", "user_only": True, "user_root": str(user)}
        tool = "studio_overview_action"
        with patch.dict(os.environ, {studio.CODEX_SKILLS_DIR_ENV: str(self.root / "no-codex/skills"),
                                     studio.PLUGIN_DIR_ENV: str(self.root / "no-plugin")}):
            result = self.call_tool(tool, args)["structuredContent"]
            self.assertEqual([item["name"] for item in result["items"]], ["reader"])
            self.assertEqual(result["clients"]["antigravity"]["status"], "missing")
            self.assertNotIn(self.root.name, json.dumps(result))
            self.assertFalse((self.root / "no-codex").exists())
        for extra in ({"query": ""}, {"paths": []}, {"plugin_dir": str(project)}, {"strict": False},
                      {"target_path": str(project)}, {"codex_skills_dir": str(project)}, {"target": "bad"}):
            response = self.request("tools/call", params={"name": tool, "arguments": {**args, **extra}})
            self.assertEqual(response["error"]["code"], -32602)

    def test_selective_sync_mcp_refuses_caller_paths_unrelated_fields_and_stale_plans(self) -> None:
        user = self.root / "user"
        skills = self.root / "skills"
        plugin = self.root / "plugin"
        plugin.mkdir()
        (plugin / "plugin.json").write_bytes(b"{}")
        create_role("reader", scope="user", user_root=user)
        args = {"user_root": str(user), "user_only": True, "operation": "sync_preview",
                "selection": ["role:user:reader"], "target": "all"}
        tool = "studio_overview_action"
        with patch.dict(os.environ, {studio.CODEX_SKILLS_DIR_ENV: str(skills),
                                     studio.PLUGIN_DIR_ENV: str(plugin)}):
            for extra in ({"plugin_dir": str(plugin)}, {"codex_skills_dir": str(skills)},
                          {"target_path": str(skills)}, {"query": ""}, {"paths": []}, {"confirm": True},
                          {"expected_plan_hash": "a" * 64}, {"mode": "replace"}, {"selection": [1]},
                          {"operation": "sync_shortcuts"}, {"operation": "route_preview"},
                          {"operation": "sync_apply"}, {"operation": "sync_apply", "confirm": True}):
                response = self.request("tools/call", params={"name": tool, "arguments": {**args, **extra}})
                self.assertEqual(response["error"]["code"], -32602, extra)
            for keys in ([], ["role:project:reader"], ["role:user:../unsafe"], ["unknown:user:x"]):
                self.call_tool(tool, {**args, "selection": keys}, is_error=True)
            plan = self.call_tool(tool, args)["structuredContent"]
            self.assertEqual(plan["planned"], 3)
            self.assertNotIn(self.root.name, str(plan))
            self.assertFalse(skills.exists())
            self.assertFalse(self.state_dir.exists())
            apply = {**args, "operation": "sync_apply", "expected_plan_hash": plan["plan_hash"], "confirm": True}
            self.call_tool(tool, {**apply, "confirm": False}, is_error=True)
            self.call_tool(tool, {**apply, "confirm_cleanup": True}, is_error=True)
            self.assertFalse(skills.exists())
            result = self.call_tool(tool, apply)["structuredContent"]
            self.assertEqual(result["status"], "applied")
            self.assertEqual(len(result["written_files"]), 3)
            self.assertEqual(self.call_tool(tool, apply)["structuredContent"]["status"], "stale")
            self.config.write_text("[modules]\nroles=false\n", encoding="utf-8")
            for request in (args, apply):
                self.assertIn("disabled", self.call_tool(tool, request, is_error=True)["structuredContent"]["error"])

    def test_shortcut_targets_use_server_controlled_codex_directory(self) -> None:
        tools = self.request("tools/list")["result"]["tools"]
        self.assertEqual(len(tools), 26)
        schema = next(t for t in tools if t["name"] == "studio_overview_action")["inputSchema"]
        self.assertEqual(schema["properties"]["target"], {
            "type": "string", "enum": ["antigravity", "codex", "all"], "default": "antigravity",
        })
        self.assertNotIn("codex_skills_dir", schema["properties"])
        user = self.root / "user"
        create_role("reader", scope="user", user_root=user)
        skills = self.root / "skills"
        plugin = self.root / "plugin"
        plugin.mkdir()
        (plugin / "mcp_config.json").write_text("{}", encoding="utf-8")
        args = {"operation": "sync_shortcuts", "user_root": str(user), "user_only": True}
        with patch.dict(os.environ, {studio.CODEX_SKILLS_DIR_ENV: str(skills)}):
            for target in ("codex", "all"):
                result = self.call_tool("studio_overview_action", {
                    **args, "target": target, "plugin_dir": str(plugin),
                })["structuredContent"]
                self.assertEqual(result["target"], target)
                self.assertEqual(result["synced_roles"], ["reader"])
                self.assertEqual((plugin / "agents/reader.md").exists(), target == "all")
                self.assertTrue((skills / "reader/SKILL.md").is_file())
            for extra in ({"codex_skills_dir": str(self.root)}, {"target": "other"},
                          {"operation": "guard_scan", "target": "all"}):
                response = self.request("tools/call", params={
                    "name": "studio_overview_action", "arguments": {**args, **extra},
                })
                self.assertEqual(response["error"]["code"], -32602)

    def test_shortcut_sync_requires_a_plugin_marker_file(self) -> None:
        plugin = self.root / "plugin"
        (plugin / "plugin.json").mkdir(parents=True)
        result = self.call_tool("studio_overview_action", {
            "operation": "sync_shortcuts", "plugin_dir": str(plugin), "user_only": True,
        }, is_error=True)["structuredContent"]
        self.assertIn("no plugin.json or mcp_config.json", result["error"])
        self.assertEqual({path.name for path in plugin.iterdir()}, {"plugin.json"})

    def test_shortcut_sync_rejects_slug_collisions_before_writing(self) -> None:
        user = self.root / "user"
        plugin = self.root / "plugin"
        plugin.mkdir()
        (plugin / "plugin.json").write_text("{}", encoding="utf-8")
        for name in ("foo", "team-foo"):
            create_role(name, scope="user", user_root=user)
        create_team("foo", scope="user", user_root=user, members=["foo"])
        result = self.call_tool("studio_overview_action", {
            "operation": "sync_shortcuts", "plugin_dir": str(plugin), "user_root": str(user),
            "user_only": True,
        }, is_error=True)["structuredContent"]
        self.assertIn("shortcut slug collision: 'team-foo'", result["error"])
        self.assertEqual({path.name for path in plugin.iterdir()}, {"plugin.json"})

    def test_shortcut_sync_isolates_user_and_project_owners(self) -> None:
        user = self.root / "user"
        plugin = self.root / "plugin"
        plugin.mkdir()
        (plugin / "mcp_config.json").write_text("{}", encoding="utf-8")
        first = self.root / "first-project"
        second = self.root / "second-project"
        for project, label in ((None, "Global"), (first, "First"), (second, "Second")):
            roots = {"scope": "project" if project else "user", "project_root": project, "user_root": user}
            create_role("shared", description=f"{label} role", **roots)
            create_team("shared", description=f"{label} team", members=["shared"], **roots)

        def sync(project=None):
            with patch.object(Path, "cwd", return_value=first):
                return self.call_tool("studio_overview_action", {
                    "operation": "sync_shortcuts", "plugin_dir": str(plugin), "user_root": str(user),
                    "project_root": str(project) if project else None, "user_only": project is None,
                })["structuredContent"]

        def files(slug):
            return (f"skills/{slug}/SKILL.md", f"agents/{slug}.md")

        reports = [(None, "Global", sync()), (first, "First", sync(first)), (second, "Second", sync(second))]
        paths_by_owner = {}
        for project, label, report in reports:
            owner, prefix = "user", ""
            if project:
                key = hashlib.sha256(project.as_posix().encode("utf-8")).hexdigest()[:12]
                owner, prefix = f"project:{key}", f"proj-{key[:8]}-"
            paths = files(f"{prefix}shared") + files(f"{prefix}team-shared")
            paths_by_owner[project] = paths
            self.assertEqual(report["synced_roles"], ["shared"] * (2 if project else 1))
            self.assertEqual(report["synced_teams"], ["shared"] * (2 if project else 1))
            self.assertEqual(report["removed_files"], [])
            self.assertEqual(set(report["written_files"]), set(paths))
            for index, path in enumerate(paths):
                content = (plugin / path).read_text(encoding="utf-8")
                self.assertIn(f"<!-- agent-workshop-sync-owner: {owner} -->", content)
                self.assertIn(f"{label} {'role' if index < 2 else 'team'}", content)

        second_paths = paths_by_owner[second]
        second_contents = {path: (plugin / path).read_bytes() for path in second_paths}
        for project in (first, second):
            roots = {"scope": "project", "project_root": project, "user_root": user}
            delete_team("shared", **roots)
            delete_role("shared", **roots)

        # A user role can have the same slug as an inactive project's shortcut.
        create_role(Path(second_paths[1]).stem, scope="user", user_root=user)
        report = sync()
        self.assertEqual(report["synced_roles"], ["shared"])
        self.assertCountEqual(report["skipped_unmanaged"], second_paths[:2])
        self.assertEqual(report["removed_files"], [])
        self.assertTrue(all((plugin / path).is_file() for path in paths_by_owner[first]))

        self.assertCountEqual(sync(first)["removed_files"], paths_by_owner[first])
        self.assertEqual({path: (plugin / path).read_bytes() for path in second_paths}, second_contents)
        self.assertTrue(all((plugin / path).is_file() for path in paths_by_owner[None]))

    def test_shortcut_sync_skips_unmanaged_and_non_utf8_files_without_counting_them(self) -> None:
        user = self.root / "user"
        plugin = self.root / "plugin"
        for name in ("blocked-role", "partial"):
            create_role(name, scope="user", user_root=user)
        create_team("blocked-team", scope="user", user_root=user, members=["blocked-role"])
        invalid = studio.SHORTCUT_MARKER.encode() + b"\n\xff"
        legacy = studio.SHORTCUT_MARKER.encode() + b"\nOld shortcut\n"
        conflicts = {
            "skills/blocked-role/SKILL.md": b"Hand-written skill",
            "agents/blocked-role.md": invalid,
            "skills/blocked-team/SKILL.md": invalid,
            "agents/blocked-team.md": b"Hand-written agent",
            "skills/partial/SKILL.md": b"Hand-written skill",
        }
        unreadable_stale = {"skills/stale/SKILL.md": invalid, "agents/stale.md": invalid}
        legacy_paths = ("skills/legacy/SKILL.md", "agents/legacy.md")
        for path, content in {**conflicts, **unreadable_stale, **dict.fromkeys(legacy_paths, legacy)}.items():
            target = plugin / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (plugin / "plugin.json").write_text("{}", encoding="utf-8")

        report = self.call_tool("studio_overview_action", {
            "operation": "sync_shortcuts", "plugin_dir": str(plugin), "user_root": str(user), "user_only": True,
        })["structuredContent"]
        self.assertEqual(report["synced_roles"], [])
        self.assertEqual(report["synced_teams"], [])
        self.assertEqual(report["written_files"], ["agents/partial.md"])
        protected = {**conflicts, **unreadable_stale, **dict.fromkeys(legacy_paths, legacy)}
        self.assertCountEqual(report["skipped_unmanaged"], protected)
        self.assertEqual(report["removed_files"], [])
        for path, content in protected.items():
            self.assertEqual((plugin / path).read_bytes(), content)

    def test_shortcut_cleanup_checks_the_skill_file_before_reading_it(self) -> None:
        plugin = self.root / "plugin"
        skill = plugin / "skills" / "stale" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(studio.SHORTCUT_MARKER, encoding="utf-8")
        (plugin / "plugin.json").write_text("{}", encoding="utf-8")

        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == skill):
            result = self.call_tool("studio_overview_action", {
                "operation": "sync_shortcuts", "user_only": True,
                "plugin_dir": str(plugin), "user_root": str(self.root / "user"),
            }, is_error=True)
        self.assertIn("Linked managed path", result["structuredContent"]["error"])
        self.assertTrue(skill.is_file())

    def test_all_module_combinations_list_exactly_the_enabled_tools(self) -> None:
        groups = {
            "collab": ("collab_start", "collab_status", "collab_check",
                       "collab_resume", "collab_apply", "collab_cleanup"),
            "memory": ("memory_route", "memory_lint", "memory_guard"),
            "roles": _ROLE_TOOLS,
            "jobs": _JOB_TOOLS,
        }
        for flags in product((True, False), repeat=4):
            switches = dict(zip(groups, flags))
            with self.subTest(**switches):
                self.config.write_text("[modules]\n" + "".join(
                    f"{name} = {str(value).lower()}\n" for name, value in switches.items()
                ), encoding="utf-8")
                expected = list(_CORE_TOOLS)
                for module, enabled in switches.items():
                    if enabled:
                        expected.extend(groups[module])
                tools = self.request("tools/list")["result"]["tools"]
                self.assertCountEqual([tool["name"] for tool in tools], expected)

    def test_tools_follow_explicit_module_switches(self) -> None:
        self.config.write_text("[modules]\ncollab = false\n", encoding="utf-8")
        self.assert_tool_disabled("collab", "collab_status")
        self.assert_tool_disabled("collab", "collab_review", {"task_id": "task"})

        self.config.write_text("[modules]\nmemory = false\n", encoding="utf-8")
        self.assert_tool_disabled("memory", "memory_guard", {"target_path": str(self.root)})

    def test_roles_module_switch_hides_and_disables_role_tools(self) -> None:
        self.config.write_text("[modules]\nroles = false\n", encoding="utf-8")
        for op in ("route_history", "route_preview"):
            self.call_tool("studio_overview_action", {"operation": op}, is_error=True)
        self.assert_tool_disabled("roles", "role_list")
        self.assert_tool_disabled("roles", "role_session", {
            "action": "status", "client_id": "client", "session_handle": "chat",
        })
        self.assert_tool_disabled("roles", "role_session", {
            "action": "route", "client_id": "client", "session_handle": "chat",
            "paths": ["cases/demo.spec"], "auto_activate": True,
        })
        self.assert_tool_disabled("roles", "role_learn", {"action": "recall", "role_name": "bot"})
        self.assert_tool_disabled("roles", "studio_role_manage", {"operation": "load", "name": "bot"})
        self.assert_tool_disabled("roles", "studio_team_manage", {"operation": "load", "name": "crew"})
        self.assert_tool_disabled("roles", "team_run", {"team_name": "review-panel"})
        self.call_tool("collab_status")
        self.call_tool("memory_guard", {"target_path": str(self.config)})

    def test_explicit_target_uses_its_own_module_switches_with_user_limits(self) -> None:
        target = self.root / "target"
        init_memory_store(root=target)
        disabled = "[modules]\ncollab=false\nmemory=false\nroles=false\njobs=false\n"
        enabled = disabled.replace("false", "true")
        (self.root / ".agent-workshop.toml").write_text(disabled, encoding="utf-8")
        (target / ".agent-workshop.toml").write_text(enabled, encoding="utf-8")
        self.config.write_text(enabled, encoding="utf-8")
        roots = {"project_root": str(target), "user_root": str(self.root / "user")}
        cases = (
            ("collab", "collab_start", {"repo": str(target), "prompt": "Read", "allow_paths": []}),
            ("memory", "memory_lint", {"memory_root": str(target)}),
            ("memory", "memory_route", {"memory_root": str(target)}),
            ("memory", "memory_guard", {"target_path": str(target / "00-index.md")}),
            ("roles", "role_list", roots),
            ("roles", "team_run", {"team_name": "crew", "target": "docs", "repo": str(target)}),
            ("roles", "team_run", {**roots, "team_name": "crew", "target": "docs",
                                   "repo": str(self.root)}),
            ("jobs", "job_manage", {**roots, "action": "list"}),
            ("jobs", "inbox_manage", {**roots, "action": "summary"}),
        )
        with (
            patch.object(Path, "cwd", return_value=self.root),
            patch(f"{_SERVER}.start_task", return_value={}) as start,
            patch(f"{_TEAM_RUNNER}.run_team", return_value={}) as run,
        ):
            self.assert_tool_disabled("collab", "collab_status")
            for _, name, arguments in cases:
                with self.subTest(tool=name, target=target):
                    self.call_tool(name, arguments)
            self.config.write_text(disabled, encoding="utf-8")
            for module, name, arguments in cases:
                with self.subTest(tool=name, user_disabled=True):
                    self.assert_tool_disabled(module, name, arguments)
            start.assert_called_once()
            self.assertEqual(run.call_count, 2)
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["project_root"], target)

    def test_bad_arguments_are_rejected_before_loading_target_configuration(self) -> None:
        with patch.object(self.server, "_load_config") as load:
            for name, arguments in (
                ("collab_status", []), ("collab_start", {"repo": 1, "prompt": "x", "allow_paths": []}),
                ("job_manage", {"action": "list", "job_id": "unexpected"}),
            ):
                response = self.request("tools/call", params={"name": name, "arguments": arguments})
                self.assertEqual(response["error"]["code"], -32602)
            load.assert_not_called()

    def test_target_configuration_can_disable_tools(self) -> None:
        (self.root / ".agent-workshop.toml").write_text(
            "[modules]\ncollab = false\nmemory = false\nroles = false\njobs = false\n",
            encoding="utf-8",
        )
        self.assert_tool_disabled("collab", "collab_start", {
            "repo": str(self.root), "prompt": "Inspect", "allow_paths": [],
        })
        self.assert_tool_disabled("memory", "memory_guard", {"target_path": str(self.root)})
        self.assert_tool_disabled("memory", "memory_route", {"memory_root": str(self.root)})
        self.assert_tool_disabled("memory", "memory_lint", {"memory_root": str(self.root)})
        for name, arguments in (
            ("job_manage", {"action": "list"}),
            ("job_run", {"job_id": "watch"}),
            ("inbox_manage", {"action": "list"}),
            ("studio_job_manage", {"operation": "list"}),
            ("studio_inbox_manage", {"operation": "summary"}),
        ):
            with self.subTest(name=name):
                self.assert_tool_disabled("jobs", name, {
                    "project_root": str(self.root), **arguments,
                })
        for name, arguments in (
            ("role_list", {}),
            ("role_load", {"name": "sample"}),
            ("role_create", {"name": "sample"}),
            ("role_evolve", {"role_name": "sample", "action": "list_candidates"}),
            ("role_session", {"action": "status", "client_id": "client", "session_handle": "chat"}),
            ("role_learn", {"role_name": "sample", "action": "recall"}),
            ("team_run", {"team_name": "review-panel"}),
            ("studio_role_manage", {"operation": "load", "name": "sample"}),
            ("studio_team_manage", {"operation": "load", "name": "sample"}),
        ):
            with self.subTest(name=name):
                self.assert_tool_disabled("roles", name, {
                    "project_root": str(self.root), **arguments,
                })
        self.assertFalse(self.state_dir.exists())
        self.assertFalse((self.root / ".agent-workshop").exists())

    def test_job_crud_and_scoped_sidecar_preserve_partial_updates(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        job = {**roots, "job_id": "watch", "scope": "project"}
        created = self.call_tool("job_manage", {
            **job, "action": "create", "name": "Daily", "description": "Review changes",
            "schedule": {"cron": "0 8 * * *", "enabled": False, "model": "sample"},
            "source": {"repo": ".", "base_branch": "trunk", "fetch": False},
            "assignee": {"target_type": "team", "name": "crew"},
            "notify": {"inbox": False},
        })["structuredContent"]
        edited = self.call_tool("studio_job_manage", {
            **job, "operation": "update", "schedule": {"enabled": True},
            "source": {"max_branches": 8}, "assignee": {"name": "team2"},
        })["structuredContent"]
        self.assertEqual(edited, {
            **created, "schedule": {**created["schedule"], "enabled": True},
            "source": {**created["source"], "max_branches": 8},
            "assignee": {**created["assignee"], "name": "team2"},
        })
        self.assertEqual(self.call_tool("job_manage", {
            **job, "action": "load",
        })["structuredContent"], edited)
        self.assertEqual(self.call_tool("studio_job_manage", {
            **roots, "operation": "list",
        })["structuredContent"]["jobs"], [{**edited, "shadowed": False}])
        sidecar = {**job, "config_dir": str(self.root / "config")}
        synced = self.call_tool("studio_job_manage", {
            **sidecar, "operation": "sync_antigravity", "server_name": "fixture",
        })["structuredContent"]
        self.assertEqual(synced["workspace_uris"], [self.root.as_uri()])
        self.assertIn("mcp(fixture/job_run)", synced["access_grants"])
        self.assertTrue(self.call_tool("job_manage", {
            **job, "action": "delete",
        })["structuredContent"]["deleted"])
        self.assertTrue(self.call_tool("job_manage", {
            **sidecar, "action": "remove_antigravity",
        })["structuredContent"]["removed"])
        self.assertFalse(Path(synced["sidecar_path"]).exists())

    def test_job_metadata_is_guarded_before_sync_and_snapshot_delivery(self) -> None:
        job = {"project_root": str(self.root), "user_root": str(self.root / "user"),
               "job_id": "watch"}
        create_job("watch", name="private-42", project_root=self.root,
                   schedule={"cron": "0 8 * * *"}, assignee={"name": "bot"})
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["private-[0-9]+"]\n', encoding="utf-8",
        )
        sidecars = self.root / "config"
        for tool, fields in (
            ("job_manage", {**job, "action": "load"}),
            ("job_manage", {**job, "action": "sync_antigravity", "config_dir": str(sidecars)}),
            ("studio_open", {"project_root": str(self.root), "tab": "jobs"}),
        ):
            with self.subTest(tool=tool):
                result = self.call_tool(tool, fields, is_error=True)
                self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
                self.assertNotIn("private-42", json.dumps(result))
        self.assertFalse(list(sidecars.rglob("sidecar.json")))
        result = self.call_tool("job_manage", {
            **job, "action": "load", "job_id": "private-71",
        }, is_error=True)
        self.assertNotIn("private-71", json.dumps(result))

    def test_snapshot_and_inbox_use_target_state_and_scan_only_requested_content(self) -> None:
        state = self.root / "configured-state"
        self.server = AgentWorkshopMCPServer(config_path=self.config)
        (self.root / ".agent-workshop.toml").write_text(
            f"state_dir = {json.dumps(str(state))}\n"
            '[secret_guard]\nextra_patterns = ["restricted-[0-9]+"]\n', encoding="utf-8",
        )
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        metadata = {"job_id": "watch", "job_name": "Watch", "scope": "project",
                    "owner_key": f"project:{os.path.normcase(str(self.root.resolve()))}",
                    "severity": "attention", "state_dir": state}
        item = create_inbox_item(**metadata, run_id="r1", title="Review", summary="Check",
                                 report={"body": "restricted-12"})
        for tool, tab in (("studio_open", "jobs"), ("studio_snapshot", "inbox")):
            response = self.call_tool(tool, {**roots, "tab": tab})
            snapshot = response["structuredContent"]
            self.assertEqual(snapshot["tab"], tab)
            self.assertEqual(snapshot["inbox_summary"]["unread"], 1)
            self.assertEqual(snapshot["inbox_items"][0]["item_id"], item["item_id"])
            self.assertNotIn("restricted-12", json.dumps(response))
        blocked = self.call_tool("studio_inbox_manage", {
            **roots, "operation": "show", "item_id": item["item_id"],
        }, is_error=True)
        self.assertNotIn("restricted-12", json.dumps(blocked))
        create_inbox_item(**metadata, run_id="r2", title="Review", summary="restricted-13",
                          report={})
        for tool, fields in (
            ("studio_snapshot", {"tab": "inbox"}),
            ("inbox_manage", {"action": "list", "limit": 1, "offset": 0}),
            ("inbox_manage", {"action": "summary"}),
        ):
            result = self.call_tool(tool, {**roots, **fields}, is_error=True)
            self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
            self.assertNotIn("restricted-13", json.dumps(result))

    def test_inbox_isolates_other_projects_before_scanning_paging_and_editing(self) -> None:
        other = self.root / "other"
        other.mkdir()
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["foreign-[0-9]+"]\n', encoding="utf-8",
        )
        oid = "a" * 40

        def deliver(project, summary):
            return create_inbox_item(
                job_id="watch", job_name="Watch", run_id="run", title="Review", summary=summary,
                scope="project" if project else "user", severity="attention",
                owner_key=f"project:{os.path.normcase(str(project.resolve()))}" if project else "user",
                report={"branches": [{"branch": "feature", "head_oid": oid}]},
                state_dir=self.state_dir,
            )

        shared = deliver(None, "Global")
        local = deliver(self.root, "Local")
        foreign = deliver(other, "foreign-42")
        visible = [shared["item_id"], local["item_id"]]
        snapshot = self.call_tool("studio_snapshot", {**roots, "tab": "inbox"})["structuredContent"]
        self.assertEqual(snapshot["inbox_summary"]["total"], 2)
        self.assertCountEqual([i["item_id"] for i in snapshot["inbox_items"]], visible)
        self.assertNotIn("foreign-42", json.dumps(snapshot))
        for tool, key in (("inbox_manage", "action"), ("studio_inbox_manage", "operation")):
            with self.subTest(tool=tool):
                page = self.call_tool(tool, {**roots, key: "list", "limit": 1})["structuredContent"]
                self.assertEqual(page["total"], 2)
                self.assertIn(page["items"][0]["item_id"], visible)
                counts = self.call_tool(tool, {**roots, key: "summary"})["structuredContent"]
                self.assertEqual(counts, snapshot["inbox_summary"])
                for item_id in visible:
                    self.call_tool(tool, {**roots, key: "show", "item_id": item_id})
                for operation, fields in (
                    ("show", {}), ("mark", {"status": "resolved"}),
                    ("append_review", {"run_id": "run", "expected_branch_oids": {"feature": oid},
                                       "branch_reviews": [{"branch": "feature", "opinion": "ok",
                                                           "reason": "Checked"}]}),
                ):
                    result = self.call_tool(tool, {
                        **roots, key: operation, "item_id": foreign["item_id"], **fields,
                    }, is_error=True)
                    self.assertEqual(result["structuredContent"], {"error": "Inbox item not found."})
                    self.assertNotIn("foreign-42", json.dumps(result))
        original = self.call_tool("inbox_manage", {
            "project_root": str(other), "action": "show", "item_id": foreign["item_id"],
        })["structuredContent"]
        self.assertEqual(original, foreign)
        # A foreign report with no pattern match must be equally inaccessible.
        rejected = self.call_tool("inbox_manage", {
            "project_root": str(other), "action": "show", "item_id": local["item_id"],
        }, is_error=True)
        self.assertEqual(rejected["structuredContent"], {"error": "Inbox item not found."})

    def test_inbox_rechecks_the_owner_of_the_guarded_read(self) -> None:
        local = {"owner_key": "user", "scope": "user"}
        replaced = {"owner_key": "project:other", "scope": "project", "summary": "unrelated"}
        with patch(f"{_SERVER}.get_inbox_item", side_effect=[local, replaced]):
            result = self.call_tool("studio_inbox_manage", {
                "user_only": True, "operation": "show", "item_id": "example",
                "extra_patterns": ["protected"],
            }, is_error=True)
        self.assertEqual(result["structuredContent"], {"error": "Inbox item not found."})

    def test_job_run_uses_target_roles_switch_and_passes_both_guard_options(self) -> None:
        project_config = self.root / ".agent-workshop.toml"
        for kind in ("role", "team"):
            create_job(kind, project_root=self.root, schedule={"cron": "0 8 * * *"},
                       assignee={"name": "reviewer", "target_type": kind})
        for tool, fields in (("job_run", {}), ("studio_job_manage", {"operation": "run_now"})):
            with self.subTest(tool=tool), patch(f"{_SERVER}.run_job", return_value={}) as run:
                args = {**fields, "project_root": str(self.root),
                        "extra_patterns": ["request-only"]}
                project_config.write_text("[modules]\nroles = false\n", encoding="utf-8")
                for kind in ("role", "team"):
                    error = self.call_tool(tool, {**args, "job_id": kind}, is_error=True)
                    self.assertIn("roles", error["structuredContent"]["error"])
                run.assert_not_called()
                self.assertFalse(self.state_dir.exists())
                project_config.write_text(
                    '[secret_guard]\nextra_patterns = ["project-only"]\n'
                    'extra_blocked_filenames = ["hidden.txt"]\n', encoding="utf-8",
                )
                self.call_tool(tool, {**args, "job_id": "team", "max_pair_checks": 2})
                kwargs = run.call_args.kwargs
                self.assertEqual(kwargs["state_dir"], self.state_dir)
                self.assertEqual(kwargs["max_pair_checks"], 2)
                self.assertEqual(tuple(kwargs["extra_patterns"]), ("project-only", "request-only"))
                self.assertIn("hidden.txt", kwargs["extra_blocked_filenames"])
                run.return_value = {"report": {"title": "request-only"}}
                error = self.call_tool(tool, {**args, "job_id": "role"}, is_error=True)
                self.assertNotIn("request-only", json.dumps(error))

    def test_job_merge_is_separate_and_requires_explicit_confirmation(self) -> None:
        create_job("watch", project_root=self.root, schedule={"cron": "0 8 * * *"},
                   source={"repo": "src", "fetch": False}, assignee={"name": "bot"})
        args = {"project_root": str(self.root), "job_id": "watch", "expected_base_oid": "A" * 64,
                "branch_oids": {"feature": "b" * 64}}
        for tool, key in (("job_manage", "action"), ("studio_job_manage", "operation")):
            with self.subTest(tool=tool), patch(f"{_SERVER}.merge_selected_branches") as merge:
                apply = {**args, key: "merge_apply"}
                for flags in ({}, {"confirm_merge": False}):
                    response = self.request("tools/call", params={
                        "name": tool, "arguments": {**apply, **flags},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn("confirm_merge", response["error"]["message"])
                merge.assert_not_called()
                identity = "c" * 64
                merge.return_value = {"can_merge": True, "merged": False, "repo_identity": identity}
                plan = self.call_tool(tool, {**args, key: "merge_preview"})["structuredContent"]
                preview = merge.call_args.kwargs
                self.assertTrue(preview["dry_run"])
                self.assertFalse(preview["confirm_merge"])
                self.assertFalse(preview["fetch"])
                self.assertEqual(Path(preview["repo"]), self.root / "src")
                self.assertEqual(preview["state_dir"], self.state_dir)
                merge.return_value = {"merged": True}
                live = {**apply, "confirm_merge": True, "fetch": True}
                self.assertTrue(self.call_tool(tool, live)["structuredContent"]["merged"])
                self.assertIsNone(merge.call_args.kwargs.get("expected_repo_identity"))
                live["expected_repo_identity"] = plan["repo_identity"]
                self.assertTrue(self.call_tool(tool, live)["structuredContent"]["merged"])
                self.assertEqual(merge.call_args.kwargs, {
                    **preview, "dry_run": False, "confirm_merge": True, "fetch": True,
                    "expected_repo_identity": identity,
                })
                merge.side_effect = JobsError("Base branch changed since review.")
                error = self.call_tool(tool, live, is_error=True)
                self.assertIn("changed", error["structuredContent"]["error"])

    def test_inbox_operations_guard_reviews_and_isolate_user_only_item_access(self) -> None:
        oid = "a" * 40
        item = create_inbox_item(
            job_id="watch", job_name="Watch", scope="project",
            owner_key=f"project:{os.path.normcase(str(self.root.resolve()))}",
            run_id="r1", title="Review", summary="Check", severity="attention",
            report={"branches": [{"branch": "feature", "head_oid": oid}]}, state_dir=self.state_dir,
        )
        root = {"project_root": str(self.root)}
        ref = {"item_id": item["item_id"]}
        review = {"branch": "feature", "opinion": "ok", "reason": "Tests passed",
                  "cited_lesson_ids": ["L001"], "uncertainties": []}
        append = {**ref, "run_id": "r1", "expected_branch_oids": {"feature": oid},
                  "branch_reviews": [review], "summary_note": "Reviewed"}
        for operation, fields in (("show", ref), ("mark", {**ref, "status": "read"}),
                                  ("append_review", append)):
            error = self.call_tool("studio_inbox_manage", {
                **fields, "operation": operation, "user_only": True,
            }, is_error=True)
            self.assertNotIn("Tests passed", json.dumps(error))
        self.assertEqual(get_inbox_item(**ref, state_dir=self.state_dir), item)
        for op, key, empty in (("list", "items", []), ("summary", "total", 0)):
            self.assertEqual(self.call_tool("studio_inbox_manage", {
                "user_only": True, "operation": op,
            })["structuredContent"][key], empty)
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["private-[0-9]+"]\n', encoding="utf-8",
        )
        for fields in (
            {"summary_note": "private-42"}, {"expected_branch_oids": {"feature": "b" * 40}},
            {"run_id": "stale"},
        ):
            result = self.call_tool("inbox_manage", {
                **root, "action": "append_review", **append, **fields,
            }, is_error=True)
            self.assertNotIn("private-42", json.dumps(result))
        self.assertEqual(self.call_tool("studio_inbox_manage", {
            **root, "operation": "show", **ref,
        })["structuredContent"], item)
        reviewed = self.call_tool("inbox_manage", {
            **root, "action": "append_review", **append,
        })["structuredContent"]
        self.assertEqual(reviewed["branch_reviews"], [review])
        self.assertEqual(reviewed["review_stage"], "reviewed")
        self.assertEqual(reviewed["status"], "unread")
        self.assertTrue(reviewed["summary"].endswith("Reviewed"))
        self.assertEqual(self.call_tool("studio_inbox_manage", {
            **root, "operation": "mark", **ref, "status": "resolved",
        })["structuredContent"]["status"], "resolved")
        counts = self.call_tool("inbox_manage", {**root, "action": "summary"})["structuredContent"]
        self.assertEqual((counts["unread"], counts["resolved"]), (0, 1))

    def test_tools_list_reports_configuration_error(self) -> None:
        self.config.write_text("[modules]\ncollab = 1\n", encoding="utf-8")
        error = self.request("tools/list")["error"]
        self.assertEqual(error["code"], -32603)
        self.assertIn("modules.collab", error["message"])

    def test_start_accepts_empty_allowlist_and_uses_state_override(self) -> None:
        (self.root / ".agent-workshop.toml").write_text(
            '[collab]\ndefault_backend = "generic"\n', encoding="utf-8"
        )
        with patch(f"{_SERVER}.start_task", return_value={"task_id": "task"}) as start:
            result = self.call_tool("collab_start", {
                "repo": str(self.root), "prompt": "Inspect", "allow_paths": [],
                "sandbox": "read-only",
            })
        self.assertEqual(result["structuredContent"], {"task_id": "task"})
        args = start.call_args.kwargs
        self.assertEqual(args["repo"], self.root)
        self.assertEqual(args["config"].state_dir, self.state_dir)
        self.assertEqual(args["config"].collab.default_backend, "generic")
        self.assertEqual(args["allow_paths"], [])
        self.assertEqual(args["base_ref"], "HEAD")
        self.assertIs(args["allow_in_place"], False)
        self.assertIs(args["keep_all_proxy"], False)

    def test_start_injects_role_contract_and_records_normalized_role(self) -> None:
        render = Mock(return_value="Sample role contract")
        registry = SimpleNamespace(render_role_prompt=render)
        target = self.root / "subdir"
        target.mkdir()
        git_ctx = GitContext(True, True, self.root, "fixture")
        run = {"timed_out": False, "exit_code": 0, "session_id": None}
        with (
            patch.dict(sys.modules, {"agent_workshop.roles.registry": registry}),
            patch.object(engine, "detect_git_context", return_value=git_ctx),
            patch.object(engine, "_execute_worker", return_value=run) as execute,
        ):
            result = self.call_tool("collab_start", {
                "task_id": "role-test", "repo": str(target), "prompt": "Inspect", "allow_paths": [],
                "sandbox": "read-only", "role": " sample ",
            })
        render.assert_called_once_with("sample", project_root=self.root, user_root=None)
        self.assertIn(
            "[TASK]\nSample role contract\n\n## Task\n\nInspect",
            execute.call_args.kwargs["prompt_text"],
        )
        self.assertEqual(result["structuredContent"]["role"], "sample")
        status = self.call_tool("collab_status", {"task_id": "role-test"})
        self.assertEqual(status["structuredContent"]["role"], "sample")

    def test_collab_start_loads_a_role_from_the_requested_user_root(self) -> None:
        user = self.root / "alternate-user"
        create_role("localbot", scope="user", user_root=user, role_md="Custom user instructions")
        run = {"timed_out": False, "exit_code": 0, "session_id": None}
        with patch.object(engine, "_execute_worker", return_value=run) as execute:
            self.call_tool("collab_start", {
                "repo": str(self.root), "prompt": "Inspect", "allow_paths": [],
                "sandbox": "read-only", "role": "localbot", "user_root": str(user),
            })
        self.assertIn("Custom user instructions", execute.call_args.kwargs["prompt_text"])

    def test_start_reports_missing_registry_and_render_failure_without_creating_state(self) -> None:
        failing_registry = SimpleNamespace(render_role_prompt=Mock(side_effect=RuntimeError("bad contract")))
        for registry, message in (
            (None, "Role 'sample' requested, but the roles module is not available yet."),
            (failing_registry, "Failed to render role 'sample': bad contract"),
        ):
            with (
                self.subTest(message=message),
                patch.dict(sys.modules, {"agent_workshop.roles.registry": registry}),
                patch.object(engine, "_execute_worker") as execute,
            ):
                result = self.call_tool("collab_start", {
                    "repo": str(self.root), "prompt": "Inspect", "allow_paths": [], "role": "sample",
                }, is_error=True)
                self.assertEqual(result["structuredContent"], {"error": message})
                self.assertFalse(self.state_dir.exists())
                execute.assert_not_called()

    def test_status_lists_when_task_id_is_omitted_null_or_empty(self) -> None:
        for arguments in (None, {"task_id": None}, {"task_id": ""}):
            with self.subTest(arguments=arguments):
                result = self.call_tool("collab_status", arguments)
                self.assertEqual(result["structuredContent"], {"tasks": []})
        missing = self.call_tool("collab_status", {"task_id": "missing"}, is_error=True)
        self.assertIn("not found", missing["structuredContent"]["error"])

    def test_check_and_review_alias_preserve_results_and_strict_scope(self) -> None:
        report = {"passed_checks": False, "scope_violations": ["README.md"], "patch": "patch"}
        with patch(f"{_SERVER}.check_task", return_value=report) as check_task:
            for name in ("collab_check", "collab_review"):
                with self.subTest(name=name):
                    strict = self.call_tool(name, {"task_id": "task"}, is_error=True)
                    self.assertEqual(strict["structuredContent"], report)
                    self.assertIs(check_task.call_args.kwargs["stat_only"], False)
                    advisory = self.call_tool(name, {
                        "task_id": "task", "strict_scope": False, "stat_only": True,
                    })
                    self.assertEqual(advisory["structuredContent"], report)
                    self.assertIs(check_task.call_args.kwargs["stat_only"], True)
            self.assertEqual(check_task.call_count, 4)

    def test_cli_gates_module_commands_but_keeps_core_guard(self) -> None:
        self.config.write_text("[modules]\ncollab = false\nmemory = false\n", encoding="utf-8")
        path = str(self.root / "notes.txt")
        Path(path).write_text("Plain text\n", encoding="utf-8")
        config_args = ["--config", str(self.config)]
        commands = {
            "collab": [
                ["start", "--repo", str(self.root)], ["resume", "task"], ["check", "task"],
                ["review", "task"], ["apply", "task"], ["cleanup", "task"], ["list"], ["status", "task"],
            ],
            "memory": [
                ["init"], ["route"], ["lint"], ["guard", path], ["collect", "--source", path],
                ["sync", "--source", path, "--target", path, "--verify-only"],
            ],
        }
        for module, cases in commands.items():
            for command in cases:
                stdout = io.StringIO()
                with self.subTest(module=module, command=command), redirect_stdout(stdout):
                    self.assertEqual(cli_main([module, *command, *config_args, "--json"]), 1)
                    self.assertEqual(json.loads(stdout.getvalue()), {
                        "error": f"Module {module!r} is disabled in configuration.",
                    })
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(cli_main(["collab", "list", *config_args]), 1)
        self.assertIn("Module 'collab' is disabled in configuration.", stderr.getvalue())

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(cli_main(["guard", path, *config_args, "--json"]), 0)
        self.assertIs(json.loads(stdout.getvalue())["clean"], True)

    def test_collab_cli_formats_lock_and_io_failures(self) -> None:
        for exc in (FileLockTimeout("lock timeout"), OSError("read failure")):
            stdout = io.StringIO()
            with self.subTest(error=exc), redirect_stdout(stdout), patch(
                "agent_workshop.cli.list_tasks", side_effect=exc,
            ):
                self.assertEqual(cli_main(["collab", "list", "--config", str(self.config), "--json"]), 1)
                self.assertEqual(json.loads(stdout.getvalue()), {"error": str(exc)})

    def test_stdio_survives_unexpected_metadata_errors_without_disclosing_details(self) -> None:
        path = self.state_dir / "tasks" / "broken" / "meta.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"mode": "worktree", "runs": [null]}', encoding="utf-8")
        call = {"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": {
            "name": "collab_check", "arguments": {"task_id": "broken"},
        }}
        ping = {"jsonrpc": "2.0", "method": "ping", "id": 2}
        frames = json.dumps(call) + "\n" + json.dumps(ping) + "\n"
        stdout = io.StringIO()
        self.server.serve_stdio(io.StringIO(frames), stdout)
        failed, pong = map(json.loads, stdout.getvalue().splitlines())
        self.assertTrue(failed["result"]["isError"])
        self.assertIn("invalid runs", failed["result"]["structuredContent"]["error"])
        self.assertEqual(pong, {"jsonrpc": "2.0", "id": 2, "result": {}})

        for error in (KeyError, AttributeError):
            stdin = io.StringIO(frames)
            stdout = io.StringIO()
            # Model an unexpected failure below the engine's normal metadata validation.
            with self.subTest(error=error), patch.object(
                engine, "_read_meta_unlocked", side_effect=error(f"private detail in {path}"),
            ):
                self.server.serve_stdio(stdin, stdout)
                failed, pong = map(json.loads, stdout.getvalue().splitlines())
                self.assertEqual(failed["id"], 1)
                self.assertTrue(failed["result"]["isError"])
                self.assertEqual(failed["result"]["structuredContent"], {
                    "error": f"Internal error: {error.__name__}",
                })
                self.assertNotIn("private detail", stdout.getvalue())
                self.assertNotIn("meta.json", stdout.getvalue())
                self.assertEqual(pong, {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_apply_confirmation_gate(self) -> None:
        task = {"task_id": "task"}
        with patch(f"{_SERVER}.apply_task") as apply_task:
            apply_task.return_value = {"applied": False, "dry_run": True}
            for arguments in (task, {**task, "confirm_apply": True}):
                self.call_tool("collab_apply", arguments)
                self.assertIs(apply_task.call_args.kwargs["dry_run"], True)
                self.assertIs(apply_task.call_args.kwargs["force_out_of_scope"], False)
                self.assertIsNone(apply_task.call_args.kwargs.get("expected_patch_sha256"))

            apply_task.reset_mock()
            for flags in ({}, {"confirm_apply": False, "force_out_of_scope": True}):
                blocked = self.call_tool(
                    "collab_apply", {**task, **flags, "dry_run": False}, is_error=True
                )
                self.assertEqual(
                    blocked["structuredContent"],
                    {
                        **task, "applied": False, "dry_run": False,
                        "error": (
                            "Refusing live apply: set confirm_apply=true after inspecting "
                            "dry_run=true."
                        ),
                    },
                )
            response = self.server.handle_message({
                "jsonrpc": "2.0", "method": "tools/call", "id": 1,
                "params": {"name": "collab_apply", "arguments": {
                    **task, "dry_run": False, "confirm_apply": "true",
                }},
            })
            self.assertEqual(response["error"]["code"], -32602)
            apply_task.assert_not_called()

            apply_task.return_value = {"applied": True, "dry_run": False}
            digest = hashlib.sha256(b"reviewed patch").hexdigest()
            live = self.call_tool("collab_apply", {
                **task, "dry_run": False, "confirm_apply": True, "force_out_of_scope": True,
                "expected_patch_sha256": digest,
            })
            self.assertEqual(live["structuredContent"], apply_task.return_value)
            apply_task.assert_called_once_with(
                config=apply_task.call_args.kwargs["config"], task_id="task", dry_run=False,
                force_out_of_scope=True, expected_patch_sha256=digest,
            )

    def test_tool_exceptions_return_tool_errors(self) -> None:
        failures = (
            engine.CollabError, engine.TaskNotFoundError, PolicyError, AdapterError, GitError,
            PathSecurityError, ConfigError, MemoryError, FileLockError, OSError, ValueError,
            TypeError,
        )
        for exception in failures:
            with self.subTest(exception=exception), patch(
                f"{_SERVER}.list_tasks", side_effect=exception("sample failure"),
            ):
                result = self.call_tool("collab_status", is_error=True)
                self.assertEqual(result["structuredContent"], {"error": "sample failure"})

    def test_memory_route_root_resolution_and_lint(self) -> None:
        for name in ("memory_route", "memory_lint"):
            missing = self.call_tool(name, is_error=True)
            self.assertIn("memory.root", missing["structuredContent"]["error"])

        memory = self.root / "memory"
        init_memory_store(root=memory)
        self.config.write_text(
            f"[memory]\nroot = {json.dumps(str(memory), ensure_ascii=False)}\n", encoding="utf-8"
        )
        for name in ("alpha", "beta"):
            (memory / "50-projects" / f"{name}.md").write_text(
                f"# {name}\n\nDisplays telemetry.\n", encoding="utf-8"
            )
        route = self.call_tool("memory_route", {"query": "telemetry", "max_cards": 1})
        cards = route["structuredContent"]["matched_cards"]
        self.assertEqual([card["rel_path"] for card in cards], ["50-projects/alpha.md"])

        alternate = self.root / "alternate"
        init_memory_store(root=alternate)
        explicit = self.call_tool("memory_route", {"memory_root": str(alternate)})
        self.assertEqual(explicit["structuredContent"]["memory_root"], str(alternate))

        clean = self.call_tool("memory_lint", {"strict": True})
        self.assertIs(clean["structuredContent"]["clean"], True)
        (memory / "00-index.md").write_text("# Index\n\n[Missing](missing.md)\n", encoding="utf-8")
        dirty = self.call_tool("memory_lint", {"memory_root": str(memory)}, is_error=True)
        self.assertIs(dirty["structuredContent"]["clean"], False)
        self.assertEqual(dirty["structuredContent"]["broken_links"][0]["code"], "broken_link")

    def test_memory_guard_merges_rules_and_never_echoes_matched_values(self) -> None:
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["local-[0-9]+"]\n', encoding="utf-8"
        )
        target = self.root / "notes.txt"
        values = ("-".join(("sk", "Q8m4" * 8)), "local-" + str(731), "request-" + str(942))
        target.write_text("\n".join(values), encoding="utf-8")
        args = {"target_path": str(target), "extra_patterns": ["request-[0-9]+"]}
        for flags, error in (({}, True), ({"fail_on_match": False}, False)):
            with self.subTest(flags=flags):
                result = self.call_tool("memory_guard", {**args, **flags}, is_error=error)
                payload = result["structuredContent"]
                self.assertIs(payload["clean"], False)
                self.assertEqual([item["rule"] for item in payload["findings"]], [
                    "openai_like_key", "custom_pattern_0", "custom_pattern_1",
                ])
                for value in values:
                    self.assertNotIn(value, json.dumps(result))

    def test_role_create_list_and_load(self) -> None:
        user_root = self.root / "user-agents"
        with patch.object(Path, "cwd", return_value=self.root):
            project_role = self.call_tool("role_create", {
                "name": "audit", "user_root": str(user_root),
            })["structuredContent"]
        project_dir = self.root / ".agent-workshop" / "roles" / "audit"
        self.assertEqual(project_role["path"], str(project_dir))
        self.assertEqual(project_role["scope"], "project")
        self.assertEqual(project_role["default_sandbox"], "read-only")

        user_role = self.call_tool("role_create", {
            "name": "reviewer", "scope": "user", "project_root": str(self.root),
            "user_root": str(user_root), "description": "Review a change.",
            "sandbox": "workspace-write", "from_template": "code-reviewer",
        })["structuredContent"]
        self.assertEqual(user_role["path"], str(user_root / "roles" / "reviewer"))
        self.assertEqual(user_role["scope"], "user")
        self.assertEqual(user_role["description"], "Review a change.")
        self.assertEqual(user_role["default_sandbox"], "workspace-write")

        team = create_team("review-panel", members=["audit"], project_root=self.root)
        with patch.object(Path, "cwd", return_value=self.root):
            index = self.call_tool("role_list", {"user_root": str(user_root)})["structuredContent"]
            loaded = self.call_tool("role_load", {
                "name": "audit", "user_root": str(user_root),
            })["structuredContent"]
        self.assertEqual(index, {"roles": [project_role, user_role], "teams": [team]})
        self.assertEqual(loaded["path"], str(project_dir))
        self.assertEqual(loaded["candidates_dir"], str(project_dir / "candidates"))
        self.assertEqual(loaded["allow_paths"], [])
        for field, filename in (
            ("role_md", "ROLE.md"), ("playbook_md", "PLAYBOOK.md"), ("lessons_md", "LESSONS.md"),
        ):
            self.assertEqual(loaded[field], (project_dir / filename).read_text(encoding="utf-8"))

    def test_activation_creation_studio_update_and_clear_round_trip(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        rule = {"mode": "auto_session", "when": "Check docs", "workspaces": ["docs"],
                "file_globs": ["**/*.md"], "priority": 12, "keywords": ["doc review"],
                "workspace_trigger": True}
        self.call_tool("role_create", {"name": "author", **roots, "activation": rule})
        loaded = self.call_tool("role_load", {"name": "author", **roots})["structuredContent"]
        self.assertEqual(loaded["activation"], rule)
        for kind, fields in (("role", {}), ("team", {"members": ["author"]})):
            with self.subTest(kind=kind):
                tool = f"studio_{kind}_manage"
                base = {"name": "editors", "scope": "project", **roots}
                created = self.call_tool(tool, {
                    **base, **fields, "operation": "create", "activation": rule,
                })["structuredContent"]
                self.assertEqual(created["activation"], rule)
                manifest = Path(created["path"]) / f"{kind}.toml"
                changed = {**rule, "mode": "suggest", "priority": -5}
                edited = self.call_tool(tool, {
                    **base, "operation": "update", "activation": changed,
                })["structuredContent"]
                self.assertEqual(edited["activation"], changed)
                self.call_tool(tool, {**base, "operation": "update", "description": "New"})
                result = self.call_tool(tool, {**base, "operation": "load"})["structuredContent"]
                self.assertEqual(result["activation"], changed)
                self.assertIn("[activation]", manifest.read_text(encoding="utf-8"))
                cleared = self.call_tool(tool, {
                    **base, "operation": "update", "activation": {"mode": "explicit"},
                })["structuredContent"]
                self.assertEqual(cleared["activation"], {
                    "mode": "explicit", "when": "", "workspaces": [],
                    "file_globs": [], "priority": 0,
                })
                self.assertNotIn("[activation]", manifest.read_text(encoding="utf-8"))
                result = self.call_tool(tool, {**base, "operation": "load"})["structuredContent"]
                self.assertEqual(result["activation"], cleared["activation"])

    def test_activation_semantic_errors_and_secrets_never_publish_definitions(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        self.config.write_text(
            '[secret_guard]\nextra_patterns = ["blocked-[0-9]+"]\n', encoding="utf-8",
        )
        for name, fields in (
            ("role_create", {}), ("studio_role_manage", {"operation": "create"}),
            ("studio_team_manage", {"operation": "create", "members": ["editor"]}),
        ):
            for invalid in (
                {"priority": 1001}, {"when": "bad\ntext"}, {"workspaces": ["../src"]},
                {"file_globs": ["[abc"]}, {"mode": "explicit", "when": "stale"},
                {"when": "blocked-445"},
            ):
                with self.subTest(tool=name, invalid=invalid):
                    result = self.call_tool(name, {
                        **roots, **fields, "name": "draft",
                        "activation": {"mode": "suggest", **invalid},
                    }, is_error=True)
                    self.assertNotIn("blocked-445", json.dumps(result))
                    self.assertFalse(list((self.root / ".agent-workshop").glob("*/draft")))

        with patch(f"{_SERVER}.update_role", return_value={"activation": {"when": "blocked-621"}}):
            result = self.call_tool("studio_role_manage", {
                **roots, "operation": "update", "name": "draft", "description": "Safe",
            }, is_error=True)
            self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
            self.assertNotIn("blocked-621", json.dumps(result))

    def test_role_session_refreshes_context_and_isolates_clients_in_server_state(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        source = {"name": "Notes", "path": "docs", "summary": "Guide", "index_file": "index.md"}
        self.call_tool("role_create", {
            **roots, "name": "bot", "skills": ["review"], "knowledge": [source],
            "core_lessons_limit": 1,
        })
        loaded = self.call_tool("role_load", {**roots, "name": "bot"})["structuredContent"]
        self.assertEqual(loaded["knowledge"], [source])
        self.assertEqual(loaded["core_lessons_limit"], 1)

        def session(action, client_id="desktop", **fields):
            return self.call_tool("role_session", {
                **roots, "client_id": client_id, "session_handle": "chat",
                "action": action, **fields,
            })["structuredContent"]

        active = session("activate", name="bot", target_type="role", query="docs", tags=["guide"])
        self.assertTrue(active["active"])
        self.assertEqual(active["members_context"][0]["skills"], ["review"])
        path = self.state_dir / "sessions" / (active["session_key"] + ".json")
        self.assertTrue(path.is_file())
        self.assertEqual(session("status", client_id="other"), {"active": False})
        self.assertNotIn("members_context", session("status", include_context=False))
        self.assertEqual(session("status")["members_context"], active["members_context"])
        create_team("crew", members=["bot"], project_root=self.root)
        team = session("activate", name="crew", target_type="team")
        self.assertEqual(team["members"], ["bot"])
        self.assertIn("team_md", session("status", query="check", tags=["guide"]))
        self.assertTrue(session("deactivate")["deactivated"])
        self.assertFalse(path.exists())
        self.assertEqual(session("status"), {"active": False})

    def test_activation_boundary_counts_pretty_utf8_without_changing_wire_format(self) -> None:
        for kind in ("role", "team"):
            for size in (8192, 8193):
                with self.subTest(kind=kind, size=size):
                    item = {"target_type": kind, "name": "reviewer", "members": ["reviewer"],
                            "members_context": [{"prompt": "中文 🔍"}]}
                    if kind == "team":
                        item["team_md"] = "公约"
                    n = len(json.dumps(item, ensure_ascii=False, indent=2).encode())
                    item["members_context"][0]["prompt"] += "x" * (size - n)
                    full = _tool_result(item, False)["content"][0]["text"]
                    self.assertLess(len(full.encode()), 8192)
                    receipt = _activation_receipt(item)
                    if size == 8192:
                        self.assertEqual(receipt, json.loads(full))
                    else:
                        self.assertTrue(receipt["context_deferred"])
                        self.assertNotIn("members_context", receipt)
                        self.assertNotIn("team_md", receipt)
                    self.assertEqual(item, json.loads(full))

    def test_large_activation_defers_prompt_without_losing_live_context(self) -> None:
        prompt = "专业审阅" * 2400
        create_role("reviewer", role_md=prompt, project_root=self.root)
        create_team("panel", members=["reviewer"], team_md="审阅公约", project_root=self.root)
        session = {"client_id": "antigravity", "session_handle": "one",
                   "project_root": str(self.root)}
        for kind, name in (("role", "reviewer"), ("team", "panel")):
            with self.subTest(kind=kind):
                result = self.call_tool("role_session", {
                    **session, "action": "activate", "name": name, "target_type": kind,
                })
                receipt = result["structuredContent"]
                body = result["content"][0]["text"]
                self.assertLess(len(body.encode("utf-8")), 8192)
                self.assertNotIn("\n", body)
                self.assertEqual(json.loads(body), receipt)
                self.assertTrue(receipt["context_deferred"])
                self.assertIn("include_context", receipt["context_hint"])
                self.assertNotIn("members_context", receipt)
                self.assertEqual(receipt["members"], ["reviewer"])
                status = self.call_tool("role_session", {
                    **session, "action": "status", "include_context": False,
                })["structuredContent"]
                self.assertEqual(status["session_key"], receipt["session_key"])
                self.assertNotIn("context_deferred", status)
                full = self.call_tool("role_session", {
                    **session, "action": "status", "include_context": True,
                })
                self.assertIn(prompt, full["content"][0]["text"])
                self.assertEqual(full["structuredContent"]["session_key"], receipt["session_key"])
                if kind == "team":
                    self.assertEqual(full["structuredContent"]["team_md"], "审阅公约")

    def test_route_history_requires_project_and_rechecks_secret_policy(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        history = {"operation": "route_history"}
        self.call_tool("studio_overview_action", {**history, "user_only": True}, is_error=True)
        create_role("fixture-391", project_root=self.root, activation={"mode": "suggest", "when": "review"})
        query = "  review\n  原话不能替换  "
        from agent_workshop.roles import route_history
        with patch.object(route_history, "route_session", wraps=route_history.route_session) as route:
            result = self.call_tool("role_session", {
                "action": "route", **roots, "client_id": "codex", "session_handle": "abc",
                "query": query, "tags": ["route:role:fixture-391"],
            })
            route.assert_called_once()
            self.assertEqual(route.call_args.kwargs["query"], query)
        self.assertIn("推荐专员", result["content"][0]["text"])
        self.assertNotIn("原话", result["content"][0]["text"])
        self.config.write_text('[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n', encoding="utf-8")
        blocked = self.call_tool("studio_overview_action", {**history, **roots}, is_error=True)
        self.assertIn("custom_pattern_0", blocked["structuredContent"]["error"])
        self.assertNotIn("fixture-391", str(blocked))

    def test_role_route_uses_configured_trust_guard_and_conversation_state(self) -> None:
        create_role("bot", project_root=self.root, role_md="fixture-391", activation={
            "mode": "auto_session", "when": "check", "file_globs": ["*.spec"],
            "keywords": ["check"],
        })
        session = {
            "client_id": "desktop", "session_handle": "chat", "project_root": str(self.root),
            "user_root": str(self.root / "user"),
        }
        args = {**session, "action": "route", "query": "check", "tags": ["guide"],
                "paths": ["cases/demo.spec"], "include_context": False}

        def route(*, error=False, **options):
            return self.call_tool("role_session", {**args, **options},
                                  is_error=error)["structuredContent"]

        untrusted = route(auto_activate=True)
        self.assertFalse(untrusted["active"])
        self.assertEqual(untrusted["recommended"]["downgraded_reason"], "untrusted_project")
        trusted = f"[roles]\ntrusted_auto_activation_projects = [{json.dumps(str(self.root))}]\n"
        self.config.write_text(trusted, encoding="utf-8")
        preview = route()
        self.assertFalse(preview["active"])
        self.assertEqual(preview["recommended"]["effective_mode"], "suggest")
        self.assertEqual(preview["recommended"]["downgraded_reason"], "activation_paused")
        self.assertEqual(preview["recommended"]["matched_signals"], ["file_glob", "when", "keywords"])
        self.assertIn("已暂停", route(auto_activate=True)["route_summary"])
        self.assertFalse(list(self.state_dir.glob("sessions/*.json")))
        self.assertIn("Invalid path", route(paths=["../escape"], error=True)["error"])

        project_config = self.root / ".agent-workshop.toml"
        project_config.write_text('[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n',
                                  encoding="utf-8")
        with patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True):
            blocked = route(error=True, auto_activate=True)
        self.assertIn("custom_pattern_0", blocked["error"])
        self.assertNotIn("fixture-391", json.dumps(blocked))
        self.assertFalse(list(self.state_dir.glob("sessions/*.json")))
        project_config.write_text("", encoding="utf-8")
        with patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True):
            active = route(auto_activate=True)
        self.assertTrue(active["activated"])
        self.assertNotIn("members_context", active)
        path = self.state_dir / "sessions" / (active["session_key"] + ".json")
        self.assertTrue(path.is_file())
        sticky = route(include_context=True)
        self.assertTrue(sticky["active_sticky"])
        self.assertIn("fixture-391", sticky["active_session"]["members_context"][0]["prompt"])
        self.call_tool("role_session", {**session, "action": "deactivate"})
        self.assertTrue(route(auto_activate=True)["suppressed"])
        self.assertFalse(path.exists())

    def test_role_learn_round_trip_uses_server_state_and_structured_lessons(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        self.call_tool("role_create", {**roots, "name": "bot"})

        def learn(action, **fields):
            return self.call_tool("role_learn", {
                **roots, "role_name": "bot", "action": action, **fields,
            })["structuredContent"]

        correction = {"trigger": "Review", "rule": "Check the diff.", "reason": "Avoid omissions.",
                      "scope": "code", "session_id": "chat", "message_id": "msg"}
        first = learn("record", **correction, idempotency_key="once")
        self.assertEqual(first["tier"], "core")
        self.assertTrue(learn("record", **correction, idempotency_key="once")["deduplicated"])
        second = learn("record", **correction, tier="topic", tags=["diff"])
        self.assertEqual(len(learn("recall")["entries"]), 1)
        self.assertFalse(list(self.state_dir.rglob("lesson_hits.json")))
        recalled = learn("recall", query="review", tags=["diff"], topic_limit=1, record_hits=True)
        ids = [first["lesson_id"], second["lesson_id"]]
        self.assertEqual([e["lesson_id"] for e in recalled["entries"]], ids)
        self.assertEqual(recalled["entries"][0]["scope"], "code")
        (hits,) = self.state_dir.rglob("lesson_hits.json")
        self.assertEqual(json.loads(hits.read_text("utf-8")), dict.fromkeys(ids, 1))
        preview = learn("consolidate_preview")
        self.assertEqual(preview["stale_candidates"], [])
        self.assertEqual(preview["after_count"], 1)
        applied = learn(
            "consolidate_apply", expected_source_hash=preview["source_hash"],
            expected_plan_hash=preview["plan_hash"], curated_entries=preview["proposed_entries"],
        )
        self.assertTrue(applied["applied"])
        restored = learn("rollback", snapshot_id=applied["snapshot_id"],
                         expected_current_hash=applied["after_hash"], confirm_overwrite=True)
        self.assertEqual(restored["file_hash"], preview["source_hash"])
        self.assertEqual(learn("undo", session_id="chat")["lesson_id"], ids[1])
        self.assertTrue(learn("undo", lesson_id=ids[0])["undone"])
        self.assertEqual(learn("recall")["entries"], [])

    def test_role_learning_and_studio_apply_configured_patterns_on_reads_and_writes(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        self.call_tool("role_create", {**roots, "name": "bot"})
        record = {**roots, "role_name": "bot", "action": "record", "trigger": "Review",
                  "reason": "Check", "rule": "fixture-823"}
        self.call_tool("role_learn", record)
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n', encoding="utf-8",
        )
        for tool, arguments in (
            ("role_learn", record),
            ("role_learn", {"role_name": "bot", "action": "recall"}),
            ("role_learn", {"role_name": "bot", "action": "consolidate_preview"}),
            ("studio_role_manage", {"name": "bot", "operation": "consolidate_preview"}),
            ("role_session", {"client_id": "desktop", "session_handle": "chat",
                              "action": "activate", "name": "bot", "target_type": "role"}),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                result = self.call_tool(tool, {**roots, **arguments}, is_error=True)
                self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
                self.assertNotIn(record["rule"], json.dumps(result))
        result = self.call_tool("role_learn", {
            **record, "rule": "request-924", "extra_patterns": ["request-[0-9]+"],
        }, is_error=True)
        self.assertIn("custom_pattern_1", result["structuredContent"]["error"])

    def test_blocked_context_does_not_replace_session_or_count_hits(self) -> None:
        state = self.root / "configured-state"
        self.config.write_text(f"state_dir = {json.dumps(str(state))}\n", encoding="utf-8")
        self.server = AgentWorkshopMCPServer(config_path=self.config)
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user")}
        for name in ("original", "blocked"):
            self.call_tool("role_create", {"name": name, **roots})
        create_team("crew", members=["blocked"], project_root=self.root)
        session = {"client_id": "desktop", "session_handle": "chat", **roots}
        active = self.call_tool("role_session", {
            **session, "action": "activate", "target_type": "role", "name": "original",
        })["structuredContent"]
        path = state / "sessions" / (active["session_key"] + ".json")
        before = path.read_bytes()
        self.call_tool("role_learn", {
            **roots, "role_name": "blocked", "action": "record", "trigger": "Check",
            "rule": "sensitive-123", "reason": "Test",
        })
        self.assertTrue(list((state / "roles").glob("*/lesson_seq.json")))
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["sensitive-[0-9]+"]\n', encoding="utf-8",
        )
        for kind, name in (("role", "blocked"), ("team", "crew")):
            with self.subTest(kind=kind):
                self.call_tool("role_session", {
                    **session, "action": "activate", "target_type": kind, "name": name,
                }, is_error=True)
                self.assertEqual(path.read_bytes(), before)
        self.call_tool("role_learn", {
            **roots, "role_name": "blocked", "action": "recall", "record_hits": True,
        }, is_error=True)
        self.assertFalse(list(state.rglob("lesson_hits.json")))

    def test_role_create_blocks_project_custom_pattern(self) -> None:
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n', encoding="utf-8",
        )
        content = "fixture-643"
        result = self.call_tool("role_create", {
            "name": "draft", "description": content, "project_root": str(self.root),
        }, is_error=True)
        self.assertIn("custom_pattern_0", result["structuredContent"]["error"])
        self.assertNotIn(content, json.dumps(result))
        self.assertFalse((self.root / ".agent-workshop" / "roles" / "draft").exists())

    def test_role_evolve_candidate_lifecycle_and_distill(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user-agents")}
        role = self.call_tool("role_create", {"name": "audit", **roots})["structuredContent"]
        role_dir = Path(role["path"])
        constitution = (role_dir / "ROLE.md").read_text(encoding="utf-8")
        proposal = {
            "trigger": "Review", "mistake": "Missed a check",
            "rule": "Verify boundary cases.", "evidence": "A boundary case failed.",
        }

        def evolve(action, **arguments):
            return self.call_tool("role_evolve", {
                "role_name": "audit", "action": action, **roots, **arguments,
            })["structuredContent"]

        candidate = evolve("propose", **proposal, slug="boundary review")
        self.assertEqual(candidate["title"], "boundary review")
        self.assertTrue(Path(candidate["path"]).is_file())
        self.assertEqual(evolve("list_candidates"), {"candidates": [candidate]})

        promoted = evolve("promote", candidate_id=candidate["candidate_id"])
        self.assertEqual(promoted["target"], "lessons")
        lessons = role_dir / "LESSONS.md"
        self.assertEqual(promoted["path"], str(lessons))
        self.assertFalse(Path(candidate["path"]).exists())
        before = lessons.read_text(encoding="utf-8")
        self.assertIn(proposal["rule"], before)

        discarded_candidate = evolve("propose", **proposal)
        discarded = evolve("discard", candidate_id=discarded_candidate["candidate_id"])
        self.assertIs(discarded["discarded"], True)
        self.assertEqual(evolve("list_candidates"), {"candidates": []})

        preview = evolve("distill")
        self.assertIs(preview["applied"], False)
        self.assertEqual(lessons.read_text(encoding="utf-8"), before)
        distilled = evolve("distill", apply=True, merged_entries=["Check boundary conditions."])
        self.assertIs(distilled["applied"], True)
        self.assertIn("Check boundary conditions.", lessons.read_text(encoding="utf-8"))
        self.assertEqual((role_dir / "ROLE.md").read_text(encoding="utf-8"), constitution)

    def test_role_evolve_blocks_secrets_without_echoing_or_saving_them(self) -> None:
        roots = {"project_root": str(self.root), "user_root": str(self.root / "user-agents")}
        (self.root / ".agent-workshop.toml").write_text(
            '[secret_guard]\nextra_patterns = ["local-[0-9]+"]\n', encoding="utf-8"
        )
        role = self.call_tool("role_create", {"name": "audit", **roots})["structuredContent"]
        fake_values = (
            ("openai_like_key", "-".join(("sk", "Q8m4" * 8))),
            ("custom_pattern_0", "local-" + str(731)),
            ("custom_pattern_1", "request-" + str(942)),
        )
        for rule, value in fake_values:
            with self.subTest(rule=rule):
                result = self.call_tool("role_evolve", {
                    "role_name": "audit", "action": "propose", "trigger": "Review",
                    "mistake": "Missed a check", "rule": "Review example data.", "evidence": value,
                    "extra_patterns": ["request-[0-9]+"], **roots,
                }, is_error=True)
                self.assertIn(rule, result["structuredContent"]["error"])
                self.assertFalse(value in json.dumps(result), "Tool error echoed the submitted value")
        self.assertEqual(list((Path(role["path"]) / "candidates").iterdir()), [])

    def test_team_run_validates_and_delegates_arguments(self) -> None:
        (self.root / ".agent-workshop.toml").write_text(
            '[collab]\ndefault_backend = "generic"\n', encoding="utf-8"
        )
        module = ModuleType(_TEAM_RUNNER)
        run_team = module.run_team = Mock(return_value={"summary": "Review complete."})
        with patch.dict(sys.modules, {_TEAM_RUNNER: module}):
            for arguments in (
                {},
                {"team_name": False},
                {"team_name": "review-panel", "action": 1},
                {"team_name": "review-panel", "allow_paths": [1]},
                {"team_name": "review-panel", "model": 1},
                {"team_name": "review-panel", "effort": False},
                {"team_name": "review-panel", "timeout_sec": True},
                {"team_name": "review-panel", "timeout_sec": "90"},
                {"team_name": "review-panel", "unexpected": "field"},
            ):
                with self.subTest(arguments=arguments):
                    response = self.request("tools/call", params={
                        "name": "team_run", "arguments": arguments,
                    })
                    self.assertEqual(response["error"]["code"], -32602)
            run_team.assert_not_called()

            user_root = self.root / "user-agents"
            team_args = {
                "team_name": "review-panel", "action": "review",
                "focus": "Readability", "repo": str(self.root),
                "allow_paths": ["docs/guide.md"],
                "model": "review-model", "effort": "high", "timeout_sec": 90,
            }
            for source in ({"target": "docs/guide.md"}, {"from_task": "sample-task"}):
                with self.subTest(source=source):
                    run_team.reset_mock()
                    result = self.call_tool("team_run", {
                        **team_args, **source, "project_root": str(self.root), "user_root": str(user_root),
                    })
                    self.assertEqual(result["structuredContent"], run_team.return_value)
                    cfg = run_team.call_args.kwargs["config"]
                    self.assertEqual(cfg.collab.default_backend, "generic")
                    self.assertEqual(cfg.state_dir, self.state_dir)
                    run_team.assert_called_once_with(
                        config=cfg, project_root=self.root, user_root=user_root, **team_args,
                        target=source.get("target"), from_task=source.get("from_task"),
                    )

            run_team.reset_mock()
            self.call_tool("team_run", {
                "team_name": "review-panel", "target": "docs/guide.md", "allow_paths": [],
            })
            run_team.assert_called_once_with(
                config=run_team.call_args.kwargs["config"], team_name="review-panel",
                action=None, target="docs/guide.md", from_task=None, focus=None, repo=None,
                allow_paths=(),
                model=None, effort=None, timeout_sec=None,
                project_root=Path.cwd(), user_root=None,
            )

    def test_team_run_reports_unavailable_runner(self) -> None:
        with patch.dict(sys.modules, {_TEAM_RUNNER: None}):
            result = self.call_tool("team_run", {"team_name": "review-panel"}, is_error=True)
        self.assertEqual(result["structuredContent"], {"error": "team_runner is not available yet."})


class WorkerResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def execute(self, command: AdapterCommand):
        return engine._execute_worker(
            adapter_name="generic", cmd=command, cwd=self.root, prompt_text="Inspect",
            run_dir=self.root / "run", timeout_sec=10, strip_proxy_env=False,
        )

    def test_windows_resolves_executable_with_worker_path(self) -> None:
        wrapper = str(self.root / "agent-workshop-worker.cmd")
        command = AdapterCommand(
            ("agent-workshop-worker", "argument"), env_overrides={"PATH": str(self.root)}
        )
        with (
            patch.object(engine, "os", SimpleNamespace(name="nt")),
            patch.object(engine.shutil, "which", return_value=wrapper) as which,
            patch.object(engine.subprocess, "Popen") as popen,
        ):
            popen.return_value.returncode = 0
            self.assertEqual(self.execute(command)["exit_code"], 0)
        which.assert_called_once_with("agent-workshop-worker", path=str(self.root))
        self.assertEqual(popen.call_args.args[0], [wrapper, "argument"])
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        popen.return_value.communicate.assert_called_once_with(input=None, timeout=10)

    def test_windows_preserves_execution_errors_when_resolution_fails(self) -> None:
        command = AdapterCommand(("missing-worker",))
        for exception, message in ((FileNotFoundError, "not found on PATH"),
                                   (OSError, "Failed to execute backend")):
            with (
                self.subTest(exception=exception),
                patch.object(engine, "os", SimpleNamespace(name="nt")),
                patch.object(engine.shutil, "which", return_value=None),
                patch.object(engine.subprocess, "Popen", side_effect=exception) as popen,
            ):
                with self.assertRaisesRegex(engine.CollabError, message):
                    self.execute(command)
                self.assertEqual(popen.call_args.args[0], list(command.argv))

    @unittest.skipUnless(os.name == "nt", "Windows batch files require Windows")
    def test_windows_executes_cmd_and_bat_wrappers_found_on_path(self) -> None:
        for extension in (".cmd", ".bat"):
            with self.subTest(extension=extension):
                command = "agent-workshop-worker-" + extension[1:]
                wrapper = self.root / (command + extension)
                wrapper.write_bytes(b"@echo off\r\necho worker ready\r\n")
                with patch.dict(os.environ, {"PATHEXT": ".COM;.EXE;.BAT;.CMD"}):
                    result = self.execute(
                        AdapterCommand((command,), env_overrides={"PATH": str(self.root)})
                    )
                self.assertEqual(result["exit_code"], 0)
                output = Path(result["events_path"]).read_text(encoding="utf-8")
                self.assertEqual(output.strip(), "worker ready")


if __name__ == "__main__":
    unittest.main()
