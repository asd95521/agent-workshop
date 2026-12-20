"""Exercise the MCP CLI over real stdio pipes with a temporary Git repository."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path

from agent_workshop import __version__
from agent_workshop.core.git_ops import run_git
from agent_workshop.core.locking import FileLock
from agent_workshop.memory.init_cmd import init_memory_store


# Run the real module entrypoint. _client rejects stderr, including any dispatch
# attempt that fails before it can leave a task or team run on disk.
_OBSERVE_DISPATCH = """
import runpy, sys, threading

def observe(frame, event, arg):
    if event == "call" and frame.f_code.co_name in {"_team_run", "_collab_start", "run_team", "start_task"}:
        if frame.f_globals.get("__name__", "").startswith("agent_workshop."):
            print("Unexpected dispatch:", frame.f_code.co_name, file=sys.stderr)

threading.setprofile(observe)
sys.setprofile(observe)
runpy.run_module("agent_workshop", run_name="__main__", alter_sys=True)
"""


def _init_repo(repo: Path) -> str:
    repo.mkdir()
    run_git(repo, ["init", "-b", "main"])
    run_git(repo, ["config", "user.name", "MCP Test"])
    run_git(repo, ["config", "user.email", "mcp@example.invalid"])
    run_git(repo, ["config", "core.autocrlf", "false"])
    (repo / "app.txt").write_bytes(b"VALUE = 1\n")
    run_git(repo, ["add", "app.txt"])
    tree = run_git(repo, ["write-tree"]).stdout.strip()
    base = run_git(repo, ["commit-tree", tree, "-m", "Initial fixture"]).stdout.strip()
    run_git(repo, ["update-ref", "HEAD", base])
    return base


def _write_config(root: Path) -> Path:
    worker = root / "worker.py"
    worker.write_text(
        """import json
import sys
from pathlib import Path

assert not sys.stdin.read(), 'Worker inherited the MCP input stream'
assert 'réviser' in sys.argv[2], 'Worker did not receive the prompt'
value = sys.argv[1]
Path('app.txt').write_bytes(f'VALUE = {value}\\n'.encode('utf-8'))
session_id = sys.argv[3] if len(sys.argv) > 3 else 'mcp-worker'
print(json.dumps({'session_id': session_id, 'last_message': f'Révision {value}'}))
print('worker diagnostic', file=sys.stderr)
""",
        encoding="utf-8",
    )
    memory = root / "memory"
    init_memory_store(root=memory)
    (memory / "50-projects" / "sample.md").write_text(
        "# Résumé\n\nDisplays telemetry.\n", encoding="utf-8"
    )
    command = json.dumps([sys.executable, str(worker), "2", "{prompt}"], ensure_ascii=False)
    resume = json.dumps(
        [sys.executable, str(worker), "3", "{prompt}", "{session_id}"], ensure_ascii=False
    )
    config = root / "config.toml"
    config.write_text(
        '[collab]\ndefault_backend = "generic"\ndefault_sandbox = "workspace-write"\n'
        '[collab.backends.generic]\npass_prompt_via_stdin = false\n'
        f'command = {command}\nresume_command = {resume}\n'
        f'[memory]\nroot = {json.dumps(str(memory), ensure_ascii=False)}\n'
        '[modules]\nroles = false\njobs = false\n',
        encoding="utf-8",
    )
    return config


class MCPStdioE2ETests(unittest.TestCase):
    def test_route_stays_lightweight_and_syncs_both_clients_over_stdio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project, user, state = root / "project", root / "user", root / "state"
            project.mkdir()
            plugin, skills = root / "plugin", root / "codex" / "skills"
            plugin.mkdir()
            (plugin / "plugin.json").write_text("{}", encoding="utf-8")
            skills.parent.mkdir()
            config = root / "config.toml"
            config.write_text("[modules]\nroles = true\ncollab = true\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKSHOP_")}
            env.update(
                PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
                PYTHONDONTWRITEBYTECODE="1", HOME=tmp, USERPROFILE=tmp, CODEX_HOME=tmp,
                AGENT_WORKSHOP_USER_AGENTS_DIR=str(user),
                AGENT_WORKSHOP_ANTIGRAVITY_PLUGIN_DIR=str(plugin),
                AGENT_WORKSHOP_CODEX_SKILLS_DIR=str(skills),
            )
            args = [sys.executable, "-c", _OBSERVE_DISPATCH, "mcp", "serve",
                    "--config", str(config), "--state-dir", str(state)]
            with subprocess.Popen(
                args, cwd=root, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as proc, self._client(proc) as (request, tool, send, _):
                request("initialize", {"protocolVersion": "2025-03-26"})
                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                roots = {"project_root": str(project), "user_root": str(user)}
                create = {**roots, "scope": "user", "operation": "create"}
                for name, glob, when in (("reader", "*.spec", "review solver"),
                                         ("writer", "*.md", "review docs")):
                    tool("studio_role_manage", {
                        **create, "name": name, "activation": {
                            "mode": "auto_session", "workspaces": [str(project)],
                            "file_globs": [glob], "when": when, "keywords": [when],
                        },
                    })
                team = tool("studio_team_manage", {
                    **create, "name": "solver-race", "kind": "race",
                    "description": "solver-race review solver", "members": ["reader", "writer"],
                    "activation": {"mode": "explicit"},
                })
                self.assertEqual(team["activation"]["mode"], "explicit")
                session = {**roots, "client_id": "desktop", "session_handle": "review"}
                route = {**session, "action": "route", "query": team["description"],
                         "paths": ["cases/test.spec"], "auto_activate": True}
                # Match the heavy team's name and description without either role's workspace.
                explicit = tool("role_session", {**route, "project_root": str(root)})
                self.assertEqual(explicit["candidates"], [])
                self.assertFalse(explicit["active"])
                self.assertFalse(explicit["activated"])
                first = tool("role_session", route)
                self.assertFalse(first["active"])
                self.assertFalse(first["activated"])
                self.assertFalse(first["active_sticky"])
                self.assertIn("已暂停", first["route_summary"])
                self.assertFalse(first["notice_banner"])
                self.assertFalse(list(state.glob("sessions/*.json")))
                self.assertEqual(first["recommended"]["matched_signals"],
                                 ["workspace", "file_glob", "when", "keywords"])
                self.assertTrue(all(c["target_type"] == "role" for c in first["candidates"]))
                tested = tool("studio_overview_action", {
                    **roots, "operation": "route_preview", "query": route["query"], "paths": route["paths"],
                })
                self.assertEqual(tested["candidates"], first["candidates"])
                history_args = {**roots, "operation": "route_history"}
                log = tool("studio_overview_action", history_args)
                self.assertEqual([r["decision"] for r in log["entries"]], ["rules_only"])
                for client, tag, expected in (("codex", "route:mention", "mention"),
                                              ("antigravity", "route:role:reader", "recommend")):
                    receipt = tool("role_session", {**route, "client_id": client,
                                                    "tags": [tag], "auto_activate": False})
                    self.assertEqual(receipt["decision"], expected)
                    self.assertEqual(bool(receipt["recommended"]), expected == "recommend")
                    self.assertNotIn("candidates", receipt)
                    self.assertFalse(receipt["activated"] or receipt["auto_activation_enabled"])
                log = tool("studio_overview_action", history_args)
                self.assertEqual([r["client"] for r in log["entries"]], ["antigravity", "codex", "other"])
                self.assertNotIn("cases/test.spec", json.dumps(log))
                self.assertFalse(list(state.glob("sessions/*.json")))
                first = tool("role_session", {**session, "action": "activate",
                                              "target_type": "role", "name": "reader"})
                path = state / "sessions" / (first["session_key"] + ".json")
                original = path.read_bytes()
                # Read the last committed reference even while a different process
                # holds the writer lock. The server must still accept the next frame.
                with FileLock(path.with_suffix(".lock")):
                    snapshot = tool("role_session", {
                        **session, "action": "status", "include_context": False,
                    })
                self.assertEqual(snapshot, {"active": True, **json.loads(original)})
                for query, paths, recommended in (
                    (route["query"], route["paths"], "reader"), ("review docs", ["doc.md"], "writer"),
                ):
                    again = tool("role_session", {**route, "query": query, "paths": paths})
                    self.assertEqual(again["recommended"]["name"], recommended)
                    self.assertTrue(again["active_sticky"])
                    self.assertFalse(again["activated"])
                    self.assertEqual(again["notice_banner"], "")
                    self.assertEqual(again["active_session"]["name"], "reader")
                    self.assertEqual(again["active_session"]["session_key"], first["session_key"])
                    self.assertEqual(path.read_bytes(), original)
                self.assertTrue(tool("role_session", {**session, "action": "deactivate"})["deactivated"])
                suppressed = tool("role_session", route)
                self.assertTrue(suppressed["suppressed"])
                self.assertFalse(suppressed["activated"])
                self.assertFalse(suppressed["active"])
                self.assertEqual(suppressed["notice_banner"], "")
                self.assertFalse(list(state.glob("sessions/*.json")))
                self.assertEqual(tool("collab_status")["tasks"], [])
                for directory in ("tasks", "team_runs"):
                    self.assertFalse((state / directory).exists())

                report = tool("studio_overview_action", {
                    **roots, "operation": "sync_shortcuts", "target": "all",
                })
                self.assertFalse(report["partial_failure"])
                self.assertCountEqual(report["synced_roles"], ["reader", "writer"])
                self.assertEqual(report["synced_teams"], ["solver-race"])
                for client, key, dest in (("antigravity", "plugin_dir", plugin),
                                          ("codex", "skills_dir", skills)):
                    result = report["clients"][client]
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(Path(result[key]), dest)
                    for relative in result["written_files"]:
                        self.assertTrue((dest / relative).resolve().is_relative_to(dest))
                        self.assertTrue((dest / relative).is_file())
                changed = (plugin / "agents/writer.md", skills / "reader/SKILL.md")
                manual = {file: file.read_bytes() + b"local edit\n" for file in changed}
                for file, data in manual.items():
                    file.write_bytes(data)
                repeat = tool("studio_overview_action", {
                    **roots, "operation": "sync_shortcuts", "target": "all",
                })
                self.assertEqual(repeat["written_files"], [])
                self.assertCountEqual(repeat["skipped_modified"], ["agents/writer.md", "reader/SKILL.md"])
                self.assertEqual(repeat["clients"]["antigravity"]["synced_roles"], ["reader"])
                self.assertEqual(repeat["clients"]["codex"]["synced_roles"], ["writer"])
                self.assertEqual({file: file.read_bytes() for file in manual}, manual)
                health = tool("studio_overview_action", {**roots, "operation": "role_health", "target": "all"})
                self.assertEqual(health["attention"], 2)
                self.assertCountEqual([(i["name"], c["client"]) for i in health["items"]
                                       for c in i["checks"] if c["status"] == "modified"],
                                      [("reader", "codex"), ("writer", "antigravity")])
                self.assertEqual({file: file.read_bytes() for file in manual}, manual)

                def snapshot():
                    return {p: (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
                            for p in root.rglob("*")}

                before = snapshot()
                regression = tool("studio_overview_action", {
                    **roots, "operation": "route_regression",
                    "cases": [{"id": "one", "query": "review solver", "intent": "route:role:reader",
                               "expected": {"target": "role:user:reader"}}],
                    "overrides": [{"target": "role:user:reader", "activation": {"mode": "explicit"}}],
                })
                self.assertEqual((regression["passed_before"], regression["passed_after"]), (1, 0))
                self.assertNotIn(str(project), str(regression))
                for kind, name, count in (("role", "reader", 1), ("team", "solver-race", 2)):
                    evidence = tool(f"studio_{kind}_manage", {
                        **roots, "operation": "context_preview", "scope": "user",
                        "name": name, "query": "预览", "tags": ["demo"], "char_budget": 0,
                    })
                    self.assertEqual(len(evidence["members"]), count)
                    self.assertTrue(all(m["prompt_chars"] == 0 for m in evidence["members"]))
                    self.assertEqual(evidence["transport"]["status"], "unverified")
                self.assertEqual(snapshot(), before)
                tool("studio_role_manage", {**create, "name": "selected"})
                request_plan = {**roots, "operation": "sync_preview", "target": "all",
                                "selection": ["role:user:selected"]}
                frozen = snapshot()
                plan = tool("studio_overview_action", request_plan)
                self.assertEqual(snapshot(), frozen)
                self.assertEqual(plan["planned"], 3)
                selected = tool("studio_overview_action", {
                    **request_plan, "operation": "sync_apply", "confirm": True,
                    "expected_plan_hash": plan["plan_hash"],
                })
                self.assertEqual(selected["status"], "applied")
                self.assertEqual(len(selected["written_files"]), 3)
                self.assertEqual(tool("studio_overview_action", request_plan)["planned"], 0)
                self.assertEqual({file: file.read_bytes() for file in manual}, manual)
                for directory in (plugin / "skills", skills):
                    text = (directory / "reader" / "SKILL.md").read_text(encoding="utf-8")
                    for marker in ('role_session(action="route", auto_activate=false,',
                                   "不得绕过路由", "route_summary", "自动激活已暂停",
                                   "严禁自动执行 `team_run` 或 `collab_start`"):
                        self.assertIn(marker, text)
                    self.assertNotIn(str(project), text)
                    heavy = (directory / "solver-race" / "SKILL.md").read_text(encoding="utf-8")
                    self.assertNotIn("auto_activate=true", heavy)
                    self.assertIn("仅在用户要求运行编队时", heavy)
                    self.assertIn("route:team:solver-race", heavy)
                    self.assertNotRegex(heavy, r"每轮[^。\n]*status")
                named = tool("role_session", {
                    **session, "action": "route", "query": "请 solver race 核对",
                    "paths": [], "tags": ["route:team:solver-race"], "auto_activate": False,
                    "include_context": False,
                })
                self.assertEqual(named["decision"], "recommend")
                self.assertFalse(named["activated"])
                self.assertEqual(named["recommended"]["name"], "solver-race")

    def test_resident_role_learns_over_stdio_with_jobs_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "config.toml"
            config.write_text(
                "[modules]\ncollab = true\nmemory = true\nroles = true\njobs = false\n",
                encoding="utf-8",
            )
            env = {key: val for key, val in os.environ.items()
                   if not key.startswith("AGENT_WORKSHOP_")}
            env.update(PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
                       PYTHONDONTWRITEBYTECODE="1", AGENT_WORKSHOP_USER_AGENTS_DIR=str(root / "user"))
            state = root / "state"
            session = {"client_id": "desktop", "session_handle": "chat"}
            rule = "先检查变更范围。"
            calls = [
                ("role_create", {"name": "editor", "skills": ["review"]}),
                ("role_session", {**session, "action": "activate", "target_type": "role",
                                  "name": "editor"}),
                ("role_learn", {"role_name": "editor", "action": "record", "trigger": "Review",
                                "rule": rule, "reason": "Avoid unrelated edits."}),
                ("role_session", {**session, "action": "status"}),
                ("role_session", {**session, "action": "deactivate"}),
            ]
            messages = [
                {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/list"},
                *({"id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}
                  for i, (name, args) in enumerate(calls, 3)),
            ]
            frames = "".join(json.dumps({"jsonrpc": "2.0", **msg}, ensure_ascii=False) + "\n"
                             for msg in messages)
            proc = subprocess.run(
                [sys.executable, "-m", "agent_workshop", "mcp", "serve",
                 "--config", str(config), "--state-dir", str(state)],
                input=frames, capture_output=True, encoding="utf-8", cwd=root, env=env, timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            replies = [json.loads(line) for line in proc.stdout.splitlines()]
            self.assertEqual([reply["id"] for reply in replies], list(range(1, 8)))
            for reply in replies:
                self.assertEqual(reply["jsonrpc"], "2.0")
                self.assertIn("result", reply, reply)
            tools = replies[1]["result"]["tools"]
            self.assertEqual(len(tools), 21)
            self.assertEqual({t["name"] for t in tools if t["name"].startswith(
                ("role_", "team_", "studio_role_", "studio_team_")
            )}, {"role_list", "role_load", "role_create", "role_evolve", "role_session",
                 "role_learn", "team_run", "studio_role_manage", "studio_team_manage"})
            payloads = []
            for reply in replies[2:]:
                result = reply["result"]
                self.assertIs(result["isError"], False, result)
                payload = result["structuredContent"]
                text = result["content"][0]["text"]
                self.assertEqual(json.loads(text), payload)
                self.assertEqual(text, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
                payloads.append(payload)
            role, active, receipt, status, ended = payloads
            self.assertEqual(role["name"], "editor")
            self.assertTrue(active["active"])
            self.assertEqual(active["members_context"][0]["lesson_ids"], [])
            self.assertEqual(status["session_key"], active["session_key"])
            self.assertEqual(status["members_context"][0]["lesson_ids"], [receipt["lesson_id"]])
            self.assertIn(rule, status["members_context"][0]["prompt"])
            self.assertTrue(ended["deactivated"])
            self.assertFalse(ended["active"])
            self.assertFalse(list((state / "sessions").glob("*.json")))

    def test_two_studio_servers_protect_a_correction_during_a_manual_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "config.toml"
            config.write_text("", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKSHOP_")}
            env.update(PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
                       PYTHONDONTWRITEBYTECODE="1", AGENT_WORKSHOP_USER_AGENTS_DIR=str(root / "user"))
            args = [sys.executable, "-m", "agent_workshop", "mcp", "serve",
                    "--config", str(config), "--state-dir", str(root / "state")]
            pipes = dict(cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
            with (subprocess.Popen(args, **pipes) as first, self._client(first) as a,
                  subprocess.Popen(args, **pipes) as second, self._client(second) as b):
                for request, _, send, _ in (a, b):
                    request("initialize", {"protocolVersion": "2025-03-26"})
                    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                studio = "studio_role_manage"
                target = {"project_root": str(root), "name": "editor", "scope": "project"}
                a[1](studio, {**target, "operation": "create", "lessons_md": "原文\r\n"})
                opened = a[1](studio, {**target, "operation": "load"})
                recorded = b[1]("role_learn", {
                    "project_root": str(root), "role_name": "editor", "action": "record",
                    "trigger": "提交前", "rule": "检查新增文件", "reason": "避免遗漏",
                })
                stale = {**target, "operation": "update", "lessons_md": "旧稿",
                         "expected_lessons_hash": opened["lessons_hash"], "role_md": "未保存"}
                self.assertEqual(a[1](studio, stale, error=True)["code"], "lessons_conflict")
                fresh = a[1](studio, {**target, "operation": "load"})
                self.assertEqual(fresh["role_md"], opened["role_md"])
                self.assertEqual(fresh["lessons_hash"], recorded["file_hash"])
                merged = a[1](studio, {
                    **target, "operation": "update", "lessons_md": fresh["lessons_md"] + "合并稿\n",
                    "expected_lessons_hash": fresh["lessons_hash"],
                })
                self.assertIn("检查新增文件", merged["lessons_md"])
                self.assertEqual(b[1](studio, {**target, "operation": "load"}), merged)
                self.assertFalse((root / "state" / "sessions").exists())

    def test_jobs_over_stdio_inspect_review_sync_and_apply_exact_tips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            base = _init_repo(repo)
            app = repo / "app.txt"
            original = app.read_bytes()
            app.write_bytes(b"VALUE = 2\n")
            run_git(repo, ["add", "app.txt"])
            tree = run_git(repo, ["write-tree"]).stdout.strip()
            head = run_git(repo, ["commit-tree", tree, "-p", base, "-m", "Feature"]).stdout.strip()
            run_git(repo, ["update-ref", "refs/heads/feature", head])
            app.write_bytes(original)
            run_git(repo, ["add", "app.txt"])

            config = root / "config.toml"
            config.write_text("[modules]\njobs = true\nroles = true\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKSHOP_")}
            env.update(PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
                       PYTHONDONTWRITEBYTECODE="1", AGENT_WORKSHOP_USER_AGENTS_DIR=str(root / "user"))
            state = root / "state"
            args = [sys.executable, "-m", "agent_workshop", "mcp", "serve",
                    "--config", str(config), "--state-dir", str(state)]
            with subprocess.Popen(
                args, cwd=root, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as proc, self._client(proc) as (request, tool, send, _):
                request("initialize", {"protocolVersion": "2025-03-26"})
                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                tools = request("tools/list")["tools"]
                self.assertEqual(len(tools), 26)
                tool("role_create", {"name": "bot"})
                job = {"job_id": "daily", "scope": "project", "project_root": str(root)}
                tool("job_manage", {
                    **job, "action": "create", "schedule": {"cron": "0 8 * * *"},
                    "source": {"repo": "repo", "fetch": False}, "assignee": {"name": "bot"},
                })
                run = tool("job_run", job)
                report = run["report"]
                self.assertEqual(report["pair_coverage"]["planned"], 0)
                self.assertIn("无需配对", run["summary"])
                self.assertEqual(report["base_oid"], base)
                tips = {b["branch"]: b["head_oid"] for b in report["branches"]}
                self.assertEqual(tips, {"feature": head})
                self.assertEqual(run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(), base)
                self.assertEqual(app.read_bytes(), original)
                ref = {"item_id": run["inbox_item_id"]}
                (row,) = tool("inbox_manage", {"action": "list", "status": "unread"})["items"]
                self.assertEqual(row["item_id"], ref["item_id"])
                self.assertNotIn("report", row)
                item = tool("inbox_manage", {"action": "show", **ref})
                self.assertEqual(item["report"], report)
                review = {"branch": "feature", "opinion": "approve", "reason": "Checked app.txt"}
                updated = tool("inbox_manage", {
                    "action": "append_review", **ref, "run_id": run["run_id"],
                    "expected_branch_oids": tips, "branch_reviews": [review],
                })
                self.assertEqual(updated["branch_reviews"], [review])
                self.assertEqual(updated["status"], "unread")
                marked = tool("inbox_manage", {"action": "mark", **ref, "status": "read"})
                self.assertEqual(marked["status"], "read")
                self.assertEqual(tool("inbox_manage", {"action": "summary"})["unread"], 0)
                sync = tool("job_manage", {
                    **job, "action": "sync_antigravity", "config_dir": str(root / "config"),
                })
                sidecar = json.loads(Path(sync["sidecar_path"]).read_text(encoding="utf-8"))
                self.assertEqual(sidecar["agent_permissions"]["access_grants"], [
                    f"mcp(agent-workshop_agent-workshop/{name})"
                    for name in ("job_run", "inbox_manage", "role_session")
                ])
                merge = {**job, "branch_oids": tips, "expected_base_oid": report["base_oid"]}
                preview = tool("job_manage", {**merge, "action": "merge_preview"})
                self.assertFalse(preview["merged"])
                self.assertEqual(run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(), base)
                result = tool("job_manage", {
                    **merge, "action": "merge_apply", "confirm_merge": True,
                })
                self.assertTrue(result["merged"])
                self.assertEqual(run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(),
                                 result["new_head_oid"])
                self.assertEqual(run_git(repo, ["rev-parse", "HEAD^2"]).stdout.strip(), head)
                self.assertEqual(app.read_bytes(), b"VALUE = 2\n")
                self.assertEqual(run_git(repo, ["status", "--porcelain"]).stdout, "")

    def test_full_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            base = _init_repo(repo)
            config = _write_config(root)
            state_dir = root / "state"
            env = {key: val for key, val in os.environ.items()
                   if not key.startswith("AGENT_WORKSHOP_")}
            env.update(
                PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONIOENCODING="ascii:strict",
                AGENT_WORKSHOP_STATE_DIR=str(root / "env-state"),
                AGENT_WORKSHOP_USER_AGENTS_DIR=str(root / "user"),
                AGENT_WORKSHOP_ANTIGRAVITY_PLUGIN_DIR=str(root / "plugin"),
                AGENT_WORKSHOP_CODEX_SKILLS_DIR=str(root / "codex" / "skills"),
            )
            args = [
                sys.executable, "-m", "agent_workshop", "mcp", "serve",
                "--config", str(config), "--state-dir", str(state_dir),
            ]
            with subprocess.Popen(
                args, cwd=root, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as proc:
                self._run_conversation(proc, repo, base, state_dir, config, env)

    @contextmanager
    def _client(self, proc: subprocess.Popen[bytes]):
        stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
        assert stdin is not None and stdout is not None and stderr is not None
        lines: queue.Queue[bytes | None] = queue.Queue()

        def read_stdout() -> None:
            for line in stdout:
                lines.put(line)
            lines.put(None)

        def receive():
            try:
                return lines.get(timeout=20)
            except queue.Empty:
                self.fail("Timed out waiting for an MCP stdout frame")

        def send(message) -> None:
            stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            stdin.flush()

        request_id = 0

        def request(method, params=None, *, error=False):
            nonlocal request_id
            request_id += 1
            message = {"jsonrpc": "2.0", "method": method, "id": request_id}
            if params is not None:
                message["params"] = params
            send(message)
            line = receive()
            if line is None:
                proc.wait(timeout=10)
                self.fail(f"MCP stdout closed before replying to {method}: {stderr.read()!r}")
            reply = json.loads(line)
            self.assertEqual(reply["jsonrpc"], "2.0")
            self.assertEqual(reply["id"], request_id)
            key = "error" if error else "result"
            self.assertIn(key, reply, reply)
            return reply[key]

        def tool(name, arguments=None, *, error=False):
            params = {"name": name}
            if arguments is not None:
                params["arguments"] = arguments
            result = request("tools/call", params)
            self.assertIs(result["isError"], error, result)
            (content,) = result["content"]
            self.assertEqual(content["type"], "text")
            payload = result["structuredContent"]
            self.assertEqual(json.loads(content["text"]), payload)
            return payload

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()
        try:
            yield request, tool, send, receive
            stdin.close()
            exit_code = proc.wait(timeout=20)
            diagnostics = stderr.read().decode("utf-8", errors="replace")
            self.assertEqual(exit_code, 0, diagnostics)
            self.assertIsNone(receive())
            self.assertEqual(diagnostics, "")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            reader.join(timeout=10)

    def _run_conversation(
        self, proc: subprocess.Popen[bytes], repo: Path, base: str, state_dir: Path,
        config: Path, env: dict[str, str],
    ) -> None:
        stdin = proc.stdin
        assert stdin is not None
        app = repo / "app.txt"

        def cli(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "agent_workshop", *args,
                 "--config", str(config), "--state-dir", str(state_dir), "--json"],
                cwd=repo.parent, env={**env, "PYTHONIOENCODING": "utf-8"},
                capture_output=True, encoding="utf-8", timeout=20,
            )

        with self._client(proc) as (request, tool, send, receive):
            init = request("initialize", {"protocolVersion": "2025-03-26"})
            self.assertEqual(init["protocolVersion"], "2025-03-26")
            self.assertEqual(init["serverInfo"], {"name": "agent-workshop", "version": __version__})
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            tool_names = {tool["name"] for tool in request("tools/list")["tools"]}
            self.assertEqual(len(tool_names), 12)
            self.assertEqual(init["capabilities"]["resources"], {"listChanged": False})
            self.assertEqual(init["capabilities"]["prompts"], {"listChanged": False})
            (resource,) = request("resources/list")["resources"]
            self.assertEqual(request("prompts/list")["prompts"], [])
            self.assertEqual(resource["uri"], "ui://agent-workshop/studio.html")
            (page,) = request("resources/read", {"uri": resource["uri"]})["contents"]
            self.assertEqual(page["mimeType"], "text/html;profile=mcp-app")
            self.assertIn("Agent Workshop Studio", page["text"])
            snapshot = tool("studio_open", {})
            self.assertIsNone(snapshot["project_root"])
            self.assertEqual(snapshot["tab"], "bots")
            self.assertEqual(snapshot["roles"], [])
            self.assertEqual(tool("studio_snapshot", {"tab": "teams"})["tab"], "teams")
            self.assertIn("collab_check", tool_names)
            self.assertNotIn("collab_review", tool_names)

            task = {"task_id": "mcp-e2e"}
            start_args = {
                **task, "repo": str(repo), "prompt": "réviser app.txt", "allow_paths": ["app.txt"],
                "timeout_sec": 10,
            }
            worktrees = run_git(repo, ["worktree", "list", "--porcelain"]).stdout
            role_error = {"error": "Module 'roles' is disabled in configuration."}
            self.assertEqual(request("tools/call", {
                "name": "role_session", "arguments": {
                    "action": "route", "client_id": "desktop", "session_handle": "chat",
                    "auto_activate": True,
                },
            }, error=True), {
                "code": -32602,
                "message": "Tool 'role_session' is disabled because module 'roles' is disabled.",
            })
            self.assertEqual(tool("studio_overview_action", {
                "operation": "sync_shortcuts", "target": "all",
            }, error=True), role_error)
            self.assertEqual(tool("collab_start", {**start_args, "role": "sample"}, error=True), role_error)
            cli_start = cli(
                "collab", "start", "--role", "sample", "--task-id", task["task_id"],
                "--repo", str(repo), "--prompt", "réviser app.txt", "--allow-path", "app.txt",
            )
            self.assertEqual(cli_start.returncode, 1, cli_start.stderr)
            self.assertEqual(json.loads(cli_start.stdout), role_error)
            self.assertFalse(state_dir.exists())
            self.assertEqual(run_git(repo, ["worktree", "list", "--porcelain"]).stdout, worktrees)
            self.assertEqual(run_git(repo, ["branch", "--list", f"collab/{task['task_id']}"]).stdout, "")

            started = tool("collab_start", start_args)
            self.assertEqual(started["mode"], "worktree")
            self.assertIsNone(started["role"])
            self.assertEqual(started["status"], "completed", started)
            self.assertEqual(started["run"]["exit_code"], 0)
            worker_stderr = Path(started["run"]["stderr_path"]).read_text(encoding="utf-8")
            self.assertEqual(worker_stderr.strip(), "worker diagnostic")
            worktree = Path(started["worktree_path"])
            self.assertEqual(worktree, state_dir / "tasks" / task["task_id"] / "worktree")
            self.assertEqual((worktree / "app.txt").read_bytes(), b"VALUE = 2\n")
            status = tool("collab_status", task)
            self.assertEqual(tool("studio_overview_action", {"operation": "task_detail", **task}), status)
            self.assertEqual(status["session_id"], "mcp-worker")
            self.assertIsNone(status["role"])
            self.assertEqual(tool("collab_status")["tasks"], [status])

            resumed = tool("collab_resume", {**task, "prompt": "réviser encore", "timeout_sec": 10})
            self.assertEqual(resumed["session_id"], status["session_id"])
            self.assertEqual(resumed["run"]["exit_code"], 0)
            checked = tool("collab_check", task)
            self.assertEqual(tool("studio_overview_action", {"operation": "task_check", **task}), checked)
            self.assertIs(checked["passed_checks"], True)
            self.assertEqual(checked["changed_files"], ["app.txt"])
            self.assertIn("+VALUE = 3", checked["patch"])
            self.assertEqual(checked["last_message"], "Révision 3")
            self.assertEqual(tool("collab_review", task), checked)

            outside = worktree / "outside.txt"
            outside.write_text("Outside the task scope\n", encoding="utf-8")
            try:
                violation = tool("collab_check", task, error=True)
                self.assertEqual(violation["scope_violations"], ["outside.txt"])
                for name in ("check", "review"):
                    for flags, code in (((), 0), (("--strict-scope",), 2)):
                        with self.subTest(name=name, flags=flags):
                            result = cli("collab", name, task["task_id"], *flags)
                            self.assertEqual(result.returncode, code, result.stderr)
                            self.assertEqual(json.loads(result.stdout), violation)
            finally:
                outside.unlink()

            blocked = tool("collab_apply", {**task, "dry_run": False}, error=True)
            self.assertIs(blocked["applied"], False)
            self.assertIn("confirm_apply=true", blocked["error"])
            self.assertEqual(app.read_bytes(), b"VALUE = 1\n")
            dry_run = tool("collab_apply", {**task, "dry_run": True})
            self.assertIs(dry_run["dry_run"], True)
            self.assertIs(dry_run["applied"], False)
            self.assertEqual(dry_run["changed_files"], ["app.txt"])
            self.assertEqual(app.read_bytes(), b"VALUE = 1\n")

            live = {**task, "dry_run": False, "confirm_apply": True}
            app.write_bytes(b"VALUE = conflict\n")
            failed_apply = tool("collab_apply", live, error=True)
            self.assertIn("git apply --check failed", failed_apply["error"])
            self.assertEqual(app.read_bytes(), b"VALUE = conflict\n")
            app.write_bytes(b"VALUE = 1\n")
            applied = tool("collab_apply", live)
            self.assertIs(applied["applied"], True)
            self.assertIs(applied["dry_run"], False)
            self.assertEqual(app.read_bytes(), b"VALUE = 3\n")
            self.assertEqual(run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(), base)
            self.assertEqual(run_git(repo, ["diff", "--cached", "--name-only"]).stdout, "")

            cleaned = tool("collab_cleanup", task)
            self.assertIs(cleaned["cleaned"], True)
            self.assertFalse(worktree.exists())
            self.assertEqual(run_git(repo, ["branch", "--list", started["branch"]]).stdout, "")
            self.assertEqual(tool("collab_status", task)["status"], "cleaned")

            route = tool("memory_route", {"query": "telemetry"})
            self.assertEqual([card["title"] for card in route["matched_cards"]], ["Résumé"])
            self.assertIs(tool("memory_lint", {"strict": True})["clean"], True)
            self.assertTrue(tool("studio_overview_action", {"operation": "memory_lint", "strict": True})["clean"])
            token = "sk-" + "X9a7" * 7
            target = repo.parent / "scan.txt"
            target.write_text(token, encoding="utf-8")
            guard = tool("memory_guard", {"target_path": str(target)}, error=True)
            self.assertIs(guard["clean"], False)
            self.assertEqual(guard["findings"][0]["rule"], "openai_like_key")
            self.assertNotIn(token, json.dumps(guard))
            self.assertEqual(tool("studio_overview_action", {
                "operation": "guard_scan", "target_path": str(target), "strict": True,
            }, error=True), guard)

            project_config = repo.parent / ".agent-workshop.toml"
            for module, name, arguments in (
                ("collab", "collab_status", {}),
                ("memory", "memory_guard", {"target_path": str(target)}),
            ):
                with self.subTest(module=module):
                    project_config.write_text(f"[modules]\n{module} = false\n", encoding="utf-8")
                    tools = request("tools/list")["tools"]
                    expected = {name for name in tool_names if not name.startswith(f"{module}_")}
                    self.assertEqual({tool["name"] for tool in tools}, expected)
                    self.assertEqual(request("tools/call", {"name": name, "arguments": arguments}, error=True), {
                        "code": -32602,
                        "message": f"Tool {name!r} is disabled because module {module!r} is disabled.",
                    })

            config.write_text("[modules]\nroles = true\n", encoding="utf-8")
            self._exercise_studio_crud(tool, repo)

            stdin.write(b'{"jsonrpc":"2.0","method":"ping","id":"invalid-\xff"}\n')
            stdin.flush()
            self.assertEqual(json.loads(receive()), {
                "jsonrpc": "2.0", "id": "invalid-\ufffd", "result": {},
            })

    def _exercise_studio_crud(self, tool, repo: Path) -> None:
        roots = {"project_root": str(repo), "user_root": str(repo.parent / "user")}

        def manage(tool_name, name, operation, **fields):
            return tool(tool_name, {"operation": operation, "name": name, "scope": "project", **roots, **fields})

        bot = "studio_role_manage"
        team = "studio_team_manage"
        role = manage(bot, "editor", "create", backend="generic")
        manage(bot, "editor", "update", backend=None, role_md="Review the proposed changes.")
        loaded = manage(bot, "editor", "load")
        self.assertIsNone(loaded["backend"])
        self.assertEqual((Path(role["path"]) / "ROLE.md").read_text("utf-8"), loaded["role_md"])
        crew = manage(team, "review", "create", members=["editor"])
        manage(team, "review", "update", kind="squad", shared_state_files=["notes.md"])
        self.assertEqual(manage(team, "review", "inspect_state")["existing_files"], ["notes.md"])
        self.assertEqual(manage(team, "review", "load")["state_previews"], {"notes.md": ""})
        snapshot = tool("studio_snapshot", {"tab": "teams", **roots})
        self.assertEqual([item["name"] for item in snapshot["roles"]], ["editor"])
        self.assertEqual([item["kind"] for item in snapshot["teams"]], ["squad"])
        self.assertTrue(manage(team, "review", "delete")["deleted"])
        self.assertTrue(manage(bot, "editor", "delete")["deleted"])
        for result in (role, crew):
            self.assertFalse(Path(result["path"]).exists())


if __name__ == "__main__":
    unittest.main()
