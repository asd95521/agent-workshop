"""Team subcommand tests with real Git worktrees and generic subprocess workers."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_workshop.cli import main
from agent_workshop.core.git_ops import run_git
from agent_workshop.roles import create_role, create_team, register_team_subcommands

_WORKER = r"""
import json
import sys
import time
from pathlib import Path

sys.stdin.reconfigure(encoding="utf-8")
prompt = sys.stdin.read()
sandbox = sys.argv[1]
is_reviewer = "# Code Reviewer" in prompt
is_auditor = "# Document Auditor" in prompt

if sandbox == "workspace-write":
    if "race implementation" in prompt:
        role = "reviewer" if is_reviewer else "auditor"
        if is_reviewer == is_auditor:
            raise RuntimeError("Expected exactly one role contract")
        # Both processes must enter the race before either finishes.
        rendezvous = Path(__file__).parent
        (rendezvous / (role + ".ready")).touch()
        deadline = time.monotonic() + 10
        while not all((rendezvous / (name + ".ready")).is_file()
                      for name in ("reviewer", "auditor")):
            if time.monotonic() >= deadline:
                raise RuntimeError("Contestants did not run in parallel")
            time.sleep(0.02)
        content = "VALUE = " + ("21" if is_reviewer else "22") + "\n"
    else:
        content = "VALUE = 2\n"
    Path("src/app.py").write_text(content, encoding="utf-8")
    reply = "implementation finished"
elif sandbox == "read-only" and "## Action dispatch" in prompt:
    assert "## Readable state" in prompt and "roster.md" in prompt
    assert Path("src/app.py").is_file()
    updates = {"board.md": f"# Board\n\nAssigned to QA.\n\nWorkspace: {Path.cwd()}\n"}
    if "reject-write" in prompt:
        updates["roster.md"] = "Unauthorized change"
    elif "secret-write" in prompt:
        updates["board.md"] = "_".join(("ghp", "R9tf" * 8))
    reply = json.dumps({"summary": "Dispatched.", "state_updates": updates})
elif sandbox == "read-only":
    assert is_reviewer != is_auditor
    finding = {
        "severity": "high", "location": "src/app.py:1", "finding": "Use a named default",
        "evidence": "The default is a literal.", "suggestion": "Name it explicitly.",
    }
    unique = {
        **finding, "location": "src/app.py:2" if is_reviewer else "README.md:1",
        "finding": "Implementation note" if is_reviewer else "Documentation note",
    }
    reply = json.dumps({"findings": [finding, unique]})
else:
    raise RuntimeError("Unexpected worker sandbox")

print(json.dumps({"session_id": "team-e2e", "last_message": reply}))
"""


class RoleRoutingE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.toml"
        self.config.write_text("[modules]\nroles = true\njobs = true\n", encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKSHOP_")}
        self.env.update(
            PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
            PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8",
            HOME=tmp.name, USERPROFILE=tmp.name,
        )
        self._cli("role", "create", "reader", "--scope", "user",
                  "--activation-mode", "auto_session", "--activation-priority", "12",
                  "--activation-workspace", str(self.project), "--activation-glob", "*.spec",
                  "--activation-when", "review solver", "--activation-keyword", "solver")

    def _cli(self, *args: str) -> dict:
        result = subprocess.run(
            [sys.executable, "-m", "agent_workshop", *args, "--json",
             "--project", str(self.project), "--user-dir", str(self.root / "user"),
             "--config", str(self.config), "--state-dir", str(self.state)],
            cwd=self.project, env=self.env, capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def test_cli_role_route_preview_activate_sticky_and_suppress(self) -> None:
        self._cli("team", "create", "solver-review", "--members", "reader",
                  "--desc", "review solver", "--activation-mode", "explicit")
        identity = ["--client", "cli", "--session", "review"]
        route = ["role", "route", *identity, "--query", "review solver", "--path", "cases/a.spec"]
        preview = self._cli(*route)
        self.assertFalse(preview["active"])
        self.assertFalse(preview["activated"])
        self.assertEqual(preview["notice_banner"], "")
        self.assertFalse(list(self.state.glob("sessions/*.json")))
        (candidate,) = preview["candidates"]
        self.assertEqual(candidate, preview["recommended"])
        self.assertEqual((candidate["target_type"], candidate["name"]), ("role", "reader"))
        self.assertEqual(candidate["effective_mode"], "suggest")
        self.assertEqual(candidate["downgraded_reason"], "activation_paused")
        self.assertEqual(candidate["priority"], 12)
        self.assertEqual(candidate["matched_signals"], ["workspace", "file_glob", "when", "keywords"])
        blocked = self._cli(*route, "--auto-activate")
        self.assertEqual(blocked["recommended"], candidate)
        self.assertFalse(blocked["activated"])
        self.assertIn("已暂停", blocked["route_summary"])
        self.assertFalse(list(self.state.glob("sessions/*.json")))
        active = self._cli("role", "activate", "reader", *identity)
        self.assertTrue(active["active"])
        self.assertEqual(active["members"], ["reader"])
        sticky = self._cli(*route, "--auto-activate", "--no-context")
        self.assertTrue(sticky["active_sticky"])
        self.assertFalse(sticky["activated"])
        self.assertEqual(sticky["notice_banner"], "")
        self.assertNotIn("members_context", sticky["active_session"])
        for key in ("session_key", "name", "activated_at"):
            self.assertEqual(sticky["active_session"][key], active[key])
        self.assertTrue(self._cli("role", "deactivate", *identity)["deactivated"])
        suppressed = self._cli(*route, "--auto-activate")
        self.assertTrue(suppressed["suppressed"])
        self.assertFalse(suppressed["active"])
        self.assertFalse(suppressed["activated"])
        self.assertFalse(list(self.state.glob("sessions/*.json")))
        for directory in ("tasks", "team_runs"):
            self.assertFalse((self.state / directory).exists())

    def test_scheduled_sidecar_does_not_request_auto_switch_dispatch_or_learning(self) -> None:
        (self.project / "repo").mkdir()
        job = ["daily", "--scope", "project"]
        self._cli("job", "create", *job, "--cron", "0 8 * * *", "--repo", "repo",
                  "--no-fetch", "--assignee", "role:reader")
        directory = self.root / "antigravity"
        result = self._cli("job", "sync-antigravity", *job, "--config-dir", str(directory))
        path = Path(result["sidecar_path"])
        self.assertTrue(path.resolve().is_relative_to(directory))
        sidecar = json.loads(path.read_bytes())
        self.assertEqual(sidecar["builtin"], "schedule")
        self.assertEqual(sidecar["args"][1:-1], ["agentapi", "new-conversation", "--"])
        prompt = sidecar["args"][-1]
        for marker in ("job_run(job_id=daily", "assignee=role:reader", "assignee_context",
                       "遵守 isolate-only", "不得据此触发合并或自动调用 role_learn 修改经验",
                       "合并和经验变更须另行人工确认"):
            self.assertIn(marker, prompt)
        # Check directives separately so explicit prohibitions may name the forbidden tools.
        for clause in re.split(r"[。，；\n]", prompt):
            if clause.strip().startswith(("不得", "禁止", "严禁")):
                continue
            self.assertNotRegex(clause, r"auto_activate|自动(?:切换|激活)|team_run|collab_start")
            self.assertNotRegex(clause, r"role_(?:learn|evolve)|merge_apply")
            if "role_session" in clause:
                self.assertNotRegex(clause, r"route|activate|切换|激活|退出")
        self.assertEqual(sidecar["agent_permissions"]["access_grants"], [
            f"mcp(agent-workshop_agent-workshop/{tool})"
            for tool in ("job_run", "inbox_manage", "role_session")
        ])
        for directory_name in ("sessions", "tasks", "team_runs"):
            self.assertFalse((self.state / directory_name).exists())


@unittest.skipUnless(shutil.which("git"), "Git is required for the team E2E tests")
class RolesTeamsE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory(prefix="agent-workshop-teams-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.user_dir = root / "user"
        self.runtime = root / "runtime"
        worker = root / "mock_worker.py"
        worker.write_text(_WORKER, encoding="utf-8")
        self.config = root / "config.toml"
        command = [sys.executable, "-B", str(worker), "{sandbox}"]
        self.config.write_text(
            f"state_dir = {json.dumps(str(self.runtime), ensure_ascii=False)}\n"
            "[collab]\n"
            'default_backend = "generic"\n'
            "timeout_sec = 30\n"
            "[collab.backends.generic]\n"
            "enforces_read_only = true\n"
            f"command = {json.dumps(command, ensure_ascii=False)}\n",
            encoding="utf-8",
        )
        self.parser = argparse.ArgumentParser()
        register_team_subcommands(self.parser.add_subparsers())

        (self.repo / "src").mkdir()
        self.source = self.repo / "src" / "app.py"
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# Example\n", encoding="utf-8")
        for role, template in (
            ("code-reviewer", "code-reviewer"), ("doc-auditor", "doc-auditor"),
            ("dispatcher", "blank-role"), ("merger", "blank-role"),
        ):
            create_role(role, from_template=template, project_root=self.repo)
        self._team("create", "review-panel", "--from-template", "review-panel")
        self._team("create", "implementation-race", "--kind", "race",
                   "--members", "code-reviewer,doc-auditor")
        # Keep published squad state outside the read-only project repository.
        squad = self._team("create", "delivery-squad", "--from-template", "delivery-squad",
                           "--scope", "user")
        self.state = Path(squad["path"]) / "state"

        run_git(self.repo, ["init", "-b", "main"])
        run_git(self.repo, ["add", "."])
        tree = run_git(self.repo, ["write-tree"]).stdout.strip()
        self.head = run_git(
            self.repo,
            ["-c", "user.name=Team Tests", "-c", "user.email=teams@example.invalid",
             "commit-tree", tree, "-m", "Team test fixture"],
        ).stdout.strip()
        run_git(self.repo, ["update-ref", "HEAD", self.head])

    def _team(self, *args: str, status: int = 0) -> dict:
        ns = self.parser.parse_args([
            "team", *args, "--project", str(self.repo), "--user-dir", str(self.user_dir),
            "--config", str(self.config), "--json",
        ])
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            actual = ns.handler(ns)
        self.assertEqual(actual, status, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def _collab(self, *args: str) -> dict:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = main(["collab", *args, "--config", str(self.config), "--json"])
        self.assertEqual(status, 0, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def _assert_panel(self, result: dict, *, expected_context: str) -> list[Path]:
        self.assertEqual(result["kind"], "panel")
        self.assertEqual(result["rounds_executed"], 0)
        self.assertEqual(result["conflicts"], [])
        (consensus,) = result["consensus"]
        self.assertEqual(consensus["members"], ["code-reviewer", "doc-auditor"])
        self.assertEqual(consensus["location"], "src/app.py:1")
        self.assertEqual(
            [item["finding"] for item in result["unique_findings"]],
            ["Implementation note", "Documentation note"],
        )
        paths = [Path(path) for path in result["raw_reports_paths"]]
        self.assertEqual(len(paths), 4)
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertEqual({path.parent for path in paths},
                         {self.runtime / "team_runs" / result["run_id"]})
        prompts = [path for path in paths if path.name.endswith(".prompt.md")]
        for prompt in prompts:
            text = prompt.read_text(encoding="utf-8")
            self.assertIn(expected_context, text)
            self.assertNotIn("Implementation note", text)
            self.assertNotIn("Documentation note", text)
        return prompts

    def test_panel_review_runs_real_workers_for_file_and_git_diff_targets(self) -> None:
        result = self._team("run", "review-panel", "--target", "src/app.py")
        self._assert_panel(result, expected_context="VALUE = 1")
        self.source.write_text("VALUE = 12\n", encoding="utf-8")
        private = self.repo / ".agent-workshop" / "roles" / "merger" / "ROLE.md"
        private.write_text("INTERNAL ROLE NOTE\n", encoding="utf-8")
        result = self._team("run", "review-panel", "--target", "HEAD")
        for prompt in self._assert_panel(result, expected_context="+VALUE = 12"):
            self.assertNotIn("INTERNAL ROLE NOTE", prompt.read_text(encoding="utf-8"))

        with self.config.open("a", encoding="utf-8") as config:
            config.write('[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n')
        self.source.write_text("# fixture-432\n", encoding="utf-8")
        rejected = self._team("run", "review-panel", "--target", "HEAD", status=1)
        self.assertIn("custom_pattern_0", rejected["error"])
        self.assertNotIn("fixture-432", rejected["error"])
        self.assertEqual(len(list((self.runtime / "team_runs").iterdir())), 2)

    def test_generic_without_read_only_guarantee_is_refused_for_panel_and_squad(self) -> None:
        settings = self.config.read_text(encoding="utf-8")
        self.config.write_text(
            settings.replace("enforces_read_only = true\n", ""), encoding="utf-8",
        )
        before = (self.state / "board.md").read_bytes()
        for args in (("review-panel", "--target", "src/app.py"),
                     ("delivery-squad", "--action", "dispatch")):
            with self.subTest(team=args[0]):
                refused = self._team("run", *args, status=1)
                self.assertIn(
                    "[collab.backends.generic].enforces_read_only = true.", refused["error"],
                )
        self.assertEqual((self.state / "board.md").read_bytes(), before)
        self.assertFalse((self.runtime / "team_runs").exists())

    def test_antigravity_empty_result_reports_redacted_permission_denial(self) -> None:
        script = (
            "import sys\n"
            "sys.stdin.read()\n"
            "print('Permission denied fixture-432', file=sys.stderr)\n"
            """print('{"event":"result","result":{"response":""}}')"""
        )
        command = [sys.executable, "-B", "-c", script]
        settings = self.config.read_text(encoding="utf-8").replace(
            'default_backend = "generic"', 'default_backend = "antigravity"',
        )
        self.config.write_text(
            settings + "[collab.backends.antigravity]\n"
            f"executable = {json.dumps(command)}\n"
            '[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n', encoding="utf-8",
        )
        refused = self._team("run", "delivery-squad", "--action", "dispatch", status=1)
        self.assertIn("empty output during squad: Permission denied [REDACTED:custom_pattern_0]",
                      refused["error"])
        self.assertNotIn("fixture-432", refused["error"])
        self.assertNotIn("invalid JSON", refused["error"])

    def test_panel_consumes_a_real_collab_check_and_refuses_scope_violations(self) -> None:
        started = self._collab(
            "start", "--repo", str(self.repo), "--allow-path", "src/app.py",
            "--prompt", "Change the value",
        )
        checked = self._collab("check", started["task_id"])
        self.assertTrue(checked["passed_checks"])
        self.assertEqual(checked["changed_files"], ["src/app.py"])
        result = self._team("run", "review-panel", "--from-task", started["task_id"])
        prompts = self._assert_panel(result, expected_context="+VALUE = 2")
        for prompt in prompts:
            text = prompt.read_text(encoding="utf-8")
            self.assertIn("### Changed files\nsrc/app.py", text)
            self.assertIn(checked["diff_stat"], text)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 1\n")

        dirty = self._collab(
            "start", "--repo", str(self.repo), "--allow-path", "README.md",
            "--prompt", "Change the value",
        )
        self.assertFalse(self._collab("check", dirty["task_id"])["passed_checks"])
        refused = self._team("run", "review-panel", "--from-task", dirty["task_id"], status=1)
        self.assertIn("collab check did not pass", refused["error"])
        self.assertEqual(len(list((self.runtime / "team_runs").iterdir())), 1)

    def test_race_uses_separate_parallel_worktrees_and_leaves_main_untouched(self) -> None:
        result = self._team(
            "run", "implementation-race", "--repo", str(self.repo),
            "--focus", "race implementation",
            "--allow-path", "src/app.py", "--allow-path", "docs/",
        )
        self.assertEqual(result["kind"], "race")
        contestants = result["contestants"]
        self.assertEqual([row["member"] for row in contestants], ["code-reviewer", "doc-auditor"])
        self.assertEqual(len({row["worktree_path"] for row in contestants}), 2)
        self.assertEqual(len({row["branch"] for row in contestants}), 2)
        for contestant, value in zip(contestants, (21, 22)):
            worktree = Path(contestant["worktree_path"])
            self.assertEqual(contestant["task_id"], f"{result['run_id']}-{contestant['member']}")
            self.assertEqual(contestant["status"], "completed")
            self.assertTrue(contestant["passed_checks"])
            self.assertEqual(contestant["changed_files"], ["src/app.py"])
            self.assertEqual(contestant["scope_violations"], [])
            self.assertEqual(contestant["policy_violations"], [])
            self.assertIn("src/app.py", contestant["diff_stat"])
            self.assertEqual((worktree / "src" / "app.py").read_text(encoding="utf-8"),
                             f"VALUE = {value}\n")
            self.assertEqual(run_git(worktree, ["branch", "--show-current"]).stdout.strip(),
                             contestant["branch"])
            self.assertEqual(run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip(), self.head)
        self.assertEqual(run_git(self.repo, ["rev-parse", "HEAD"]).stdout.strip(), self.head)
        self.assertEqual(run_git(self.repo, ["status", "--porcelain"]).stdout.strip(), "")
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_squad_dispatch_publishes_clean_state_and_rejects_invalid_output(self) -> None:
        result = self._team("run", "delivery-squad", "--action", "dispatch")
        self.assertEqual(result["owner_role"], "dispatcher")
        self.assertEqual(result["updated_state_files"], ["board.md"])
        self.assertEqual(result["summary"], "Dispatched.")
        self.assertTrue(all(Path(path).is_file() for path in result["raw_reports_paths"]))
        board = (self.state / "board.md").read_text(encoding="utf-8")
        self.assertIn("Assigned to QA.", board)
        self.assertIn(f"Workspace: {self.repo}\n", board)
        self.assertEqual(run_git(self.repo, ["status", "--porcelain"]).stdout.strip(), "")
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 1\n")
        state_report = self._team("state", "delivery-squad")
        self.assertEqual(state_report["existing_files"], ["board.md", "roster.md"])
        self.assertTrue(state_report["clean"])

        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        fake = "_".join(("ghp", "R9tf" * 8))
        for focus, error in (("reject-write", "roster.md"), ("secret-write", "github_token")):
            with self.subTest(focus=focus):
                rejected = self._team("run", "delivery-squad", "--action", "dispatch",
                                      "--focus", focus, status=1)
                self.assertIn(error, rejected["error"])
                self.assertNotIn(fake, rejected["error"])
                self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()},
                                 before)
                self.assertEqual(len(list((self.runtime / "team_runs").iterdir())), 1)

        other_repo = self.repo.with_name("other-repo")
        other_source = other_repo / "src" / "app.py"
        other_source.parent.mkdir(parents=True)
        other_source.write_text("VALUE = 99\n", encoding="utf-8")
        result = self._team("run", "delivery-squad", "--action", "dispatch",
                            "--repo", str(other_repo), "--target", "src/app.py")
        board = (self.state / "board.md").read_text(encoding="utf-8")
        self.assertIn(f"Workspace: {other_repo}\n", board)
        (prompt,) = [Path(p) for p in result["raw_reports_paths"] if p.endswith(".prompt.md")]
        text = prompt.read_text(encoding="utf-8")
        self.assertIn("VALUE = 99\n", text)
        self.assertNotIn("VALUE = 1\n", text)
        self.assertEqual(set(other_repo.rglob("*")), {other_source.parent, other_source})
        self.assertEqual(other_source.read_text(encoding="utf-8"), "VALUE = 99\n")
        self.assertEqual(run_git(self.repo, ["status", "--porcelain"]).stdout.strip(), "")
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 1\n")

        (self.state / "board.md").write_text(fake, encoding="utf-8")
        report = self._team("state", "delivery-squad")
        self.assertFalse(report["clean"])
        self.assertEqual(report["findings"][0]["rule"], "github_token")
        self.assertNotIn(fake, json.dumps(report))
        self.assertTrue(self._team("state", "delivery-squad", "--no-check")["clean"])
