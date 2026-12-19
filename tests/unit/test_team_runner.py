"""Team review, input resolution, and squad state gates."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from agent_workshop.collab import engine
from agent_workshop.core.config import AppConfig, ModulesConfig, SecretGuardConfig
from agent_workshop.core.git_ops import CompleteDiff, GitContext
from agent_workshop.core.locking import FileLock, FileLockTimeout, atomic_write_text
from agent_workshop.roles import (
    RolesError,
    create_role,
    create_team,
    inspect_team_state,
    load_role,
    load_team,
    register_team_subcommands,
    run_panel,
    run_race,
    run_team,
    update_role,
    update_team,
)


def _finding(location: str, finding: str, **extra: str) -> dict[str, str]:
    return {
        "severity": "high",
        "location": location,
        "finding": finding,
        "evidence": "The value is read before validation.",
        "suggestion": "Validate the value first.",
        **extra,
    }


def _review(*findings: dict[str, str], fenced: bool = False) -> str:
    response = json.dumps({"findings": findings})
    return f"```json\n{response}\n```" if fenced else response


def _squad(updates: dict[str, str], summary: str = "Assigned the task.") -> str:
    return json.dumps({"summary": summary, "state_updates": updates})


class TeamRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.user = self.root / "user"
        self.config = AppConfig(state_dir=self.root / "runtime")
        self.roots = {"project_root": self.project, "user_root": self.user}

    def _panel(self, **kwargs) -> Path:
        for name in ("alpha", "beta"):
            role = create_role(name, **self.roots)
            (Path(role["path"]) / "ROLE.md").write_text(f"Role contract for {name}\n",
                                                       encoding="utf-8")
        team = create_team("panel", members=["alpha", "beta"], **kwargs, **self.roots)
        (self.project / "notes.md").write_text("Context for review.\n", encoding="utf-8")
        return Path(team["path"])

    def _delivery_squad(self) -> Path:
        for name in ("dispatcher", "merger"):
            create_role(name, **self.roots)
        team = create_team("delivery-squad", from_template="delivery-squad", **self.roots)
        return Path(team["path"]) / "state"

    def _run_panel(self, runner, **kwargs) -> dict:
        return run_team(
            config=self.config, team_name="panel", runner=runner, **self.roots, **kwargs,
        )

    def _dispatch(self, runner, *, config: AppConfig | None = None) -> dict:
        return run_team(
            config=config or self.config, team_name="delivery-squad", action="dispatch",
            runner=runner, **self.roots,
        )

    def test_panel_runs_blind_in_parallel_and_groups_member_findings(self) -> None:
        self._panel()
        barrier = Barrier(2, timeout=5)
        calls = {}

        def runner(role, prompt, stage):
            self.assertEqual(stage, "blind")
            calls[role.name] = prompt
            barrier.wait()
            if role.name == "alpha":
                return _review(
                    _finding(r"./src\main.py:07", "Missing input check"),
                    _finding("src/main.py:9", "ALPHA-UNIQUE"),
                    _finding("src/main.py:9", "ALPHA-UNIQUE"),
                )
            return _review(
                _finding("`src/main.py: 7`", "Missing input check."),
                _finding("src/main.py:11", "BETA-UNIQUE"),
                fenced=True,
            )

        result = self._run_panel(runner, target="notes.md", focus="Check error paths")
        self.assertEqual(result["kind"], "panel")
        self.assertEqual(result["members_run"], ["alpha", "beta"])
        self.assertEqual(result["rounds_executed"], 0)
        self.assertEqual(result["conflicts"], [])
        for member, other in (("alpha", "beta"), ("beta", "alpha")):
            self.assertIn(f"Role contract for {member}", calls[member])
            self.assertNotIn(f"Role contract for {other}", calls[member])
            self.assertNotIn(f"{other.upper()}-UNIQUE", calls[member])
            self.assertIn("Context for review.", calls[member])
            self.assertIn("Check error paths", calls[member])
        (consensus,) = result["consensus"]
        self.assertEqual(consensus["members"], ["alpha", "beta"])
        self.assertEqual(consensus["location"], "src/main.py:7")
        self.assertEqual(consensus["finding"], "Missing input check")
        self.assertEqual(
            [(row["member"], row["finding"]) for row in result["unique_findings"]],
            [("alpha", "ALPHA-UNIQUE"), ("beta", "BETA-UNIQUE")],
        )
        reports = [Path(path) for path in result["raw_reports_paths"]]
        self.assertEqual(len(reports), 4)
        self.assertTrue(all(path.is_file() for path in reports))
        self.assertEqual({path.parent for path in reports},
                         {self.config.state_dir / "team_runs" / result["run_id"]})

    def test_panel_uses_focus_for_topics_and_keeps_optional_lesson_refs(self) -> None:
        self._panel()
        text = (
            "<!-- agent-workshop:lessons:v1:start id=L003 tier=topic tags=validation -->\n"
            "- **Trigger**: Review\n- **Rule**: Check input\n- **Reason**: Avoid crashes\n"
            "<!-- agent-workshop:lessons:v1:end -->\n"
        )
        update_role("alpha", lessons_md=text, **self.roots,
                    expected_lessons_hash=load_role("alpha", **self.roots).lessons_hash)

        def runner(role, prompt, stage):
            if role.name == "alpha":
                self.assertIn("Check input", prompt)
                self.assertNotIn("agent-workshop:lessons", prompt)
                return _review({**_finding("file:1", "Unsafe"), "lesson_refs": ["L003"]})
            self.assertNotIn("Check input", prompt)
            return _review()

        result = self._run_panel(runner, target="notes.md", focus="Review validation")
        self.assertEqual(result["lesson_ids"], {"alpha": ["L003"], "beta": []})
        self.assertEqual(result["unique_findings"][0]["lesson_refs"], ["L003"])
        self.assertFalse(list(self.config.state_dir.rglob("lesson_hits.json")))

    def test_panel_validates_refs_and_preserves_them_in_consensus(self) -> None:
        self._panel()

        def runner(role, prompt, stage):
            refs = ["L001"] if role.name == "alpha" else ["L002"]
            return _review({**_finding("file:2", "Same"), "lesson_refs": refs})

        result = self._run_panel(runner, target="notes.md")
        self.assertEqual(result["consensus"][0]["lesson_refs"], ["L001", "L002"])
        for invalid in ("L001", [1], [None]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RolesError, "lesson_refs"):
                self._run_panel(lambda *_: _review({**_finding("a", "b"), "lesson_refs": invalid}),
                                target="notes.md")

    def test_panel_keeps_distinct_findings_with_different_severities_at_one_location(self) -> None:
        self._panel()

        def runner(role, prompt, stage):
            self.assertEqual(stage, "blind")
            if role.name == "alpha":
                return _review(_finding("main.py:7", "Missing input check"))
            return _review(_finding("main.py:7", "Unclear error message", severity="low"))

        result = self._run_panel(runner, target="notes.md")
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["consensus"], [])
        self.assertEqual(
            [(row["member"], row["finding"], row["severity"]) for row in result["unique_findings"]],
            [("alpha", "Missing input check", "high"), ("beta", "Unclear error message", "low")],
        )

    def test_panel_keeps_consensus_and_a_unique_finding_at_one_location(self) -> None:
        self._panel()

        def runner(role, prompt, stage):
            self.assertEqual(stage, "blind")
            if role.name == "alpha":
                return _review(
                    _finding("main.py:7", "Missing input check"),
                    _finding("main.py:7", "Unclear error message", severity="low"),
                )
            return _review(_finding("main.py:7", "missing  INPUT check."))

        result = self._run_panel(runner, target="notes.md")
        self.assertEqual(result["conflicts"], [])
        (shared,) = result["consensus"]
        self.assertEqual(shared["members"], ["alpha", "beta"])
        self.assertEqual(shared["finding"], "Missing input check")
        (unique,) = result["unique_findings"]
        self.assertEqual((unique["member"], unique["finding"]), ("alpha", "Unclear error message"))

    def test_crosscheck_receives_only_conflicting_positions_and_stops_at_one_round(self) -> None:
        self._panel()
        calls = []

        def runner(role, prompt, stage):
            calls.append((role.name, stage, prompt))
            side = "approve" if role.name == "alpha" else "issue"
            location = "src/main.py#L4" if role.name == "alpha" else r"src\main.py:4"
            conflict = _finding(location, f"Position from {role.name}", stance=side)
            if stage == "blind":
                return _review(conflict, _finding(f"{role.name}.py:2", "Unrelated finding"))
            self.assertIn("Position from alpha", prompt)
            self.assertIn("Position from beta", prompt)
            self.assertNotIn("Unrelated finding", prompt)
            self.assertNotIn("Context for review.", prompt)
            return _review(conflict)

        result = self._run_panel(runner, target="notes.md")
        self.assertEqual(result["rounds_executed"], 1)
        self.assertCountEqual(
            [(member, stage) for member, stage, _ in calls],
            [(role, stage) for role in ("alpha", "beta") for stage in ("blind", "crosscheck")],
        )
        (conflict,) = result["conflicts"]
        self.assertEqual(conflict["location"], "src/main.py:4")
        self.assertEqual([side["stance"] for side in conflict["findings"]], ["approve", "issue"])
        self.assertEqual(len(conflict["crosscheck"]), 2)
        self.assertEqual(len(result["unique_findings"]), 2)
        self.assertTrue(any(Path(path).name == "crosscheck-alpha.raw.txt"
                            for path in result["raw_reports_paths"]))

    def test_crosscheck_keeps_separate_severity_conflicts_at_one_location(self) -> None:
        self._panel()

        def runner(role, prompt, stage):
            severity = "high" if role.name == "alpha" else "low"
            names = ["Missing input check", "Invalid default"]
            if stage == "crosscheck":
                self.assertNotIn("Unrelated finding", prompt)
                names = [name.upper() + "." for name in reversed(names)]
            elif role.name == "alpha":
                names.append("Unrelated finding")
            return _review(*(_finding("main.py:7", name, severity=severity) for name in names))

        result = self._run_panel(runner, target="notes.md")
        self.assertEqual(len(result["conflicts"]), 2)
        (unique,) = result["unique_findings"]
        self.assertEqual(unique["finding"], "Unrelated finding")
        for conflict in result["conflicts"]:
            expected = conflict["findings"][0]["finding"].upper() + "."
            self.assertEqual([note["finding"] for note in conflict["crosscheck"]],
                             [expected, expected])

    def test_opposite_stances_do_not_pull_unrelated_findings_into_crosscheck(self) -> None:
        self._panel()

        def runner(role, prompt, stage):
            alpha = role.name == "alpha"
            finding = _finding("a.py:2", "Safe" if alpha else "Broken",
                               stance="approve" if alpha else "reject")
            if stage == "crosscheck":
                self.assertNotIn("Typo", prompt)
                self.assertNotIn("Needs context", prompt)
                return _review(finding)
            return _review(finding, _finding("a.py:2", "Typo" if alpha else "Needs context",
                                             stance="minor" if alpha else "uncertain"))

        result = self._run_panel(runner, target="notes.md")
        (conflict,) = result["conflicts"]
        self.assertEqual([e["finding"] for e in conflict["findings"]], ["Safe", "Broken"])
        self.assertEqual([e["finding"] for e in result["unique_findings"]], ["Typo", "Needs context"])

    def test_crosscheck_respects_both_switches_and_reports_severity_conflicts(self) -> None:
        self._panel()
        spec = load_team("panel", **self.roots)
        for settings in ({"max_rounds": 0}, {"conflict_crosscheck": False}, {"max_rounds": 2}):
            with self.subTest(settings=settings):
                def runner(role, prompt, stage):
                    self.assertEqual(stage, "blind")
                    severity = "high" if role.name == "alpha" else "low"
                    return _review(_finding("main.py:1", "Same finding", severity=severity))

                result = run_panel(
                    replace(spec, **settings), config=self.config, target="notes.md",
                    runner=runner, **self.roots,
                )
                self.assertEqual(result["rounds_executed"], 0)
                self.assertEqual(len(result["conflicts"]), 1)
                self.assertEqual(result["consensus"], [])

    def test_directory_input_uses_bounded_text_and_skips_binary_and_internal_files(self) -> None:
        self._panel()
        directory = self.project / "input"
        directory.mkdir()
        for name in (".git", "__pycache__", ".agent-workshop"):
            (directory / name).mkdir()
            (directory / name / "hidden.txt").write_text("IGNORED MARKER", encoding="utf-8")
        (directory / "blob").write_bytes(b"binary\x00not text")
        (directory / "illegal").write_bytes(b"non UTF-8 data\xff")
        (directory / "note.txt").write_text("VISIBLE MARKER\n", encoding="utf-8")
        (directory / "z-large.txt").write_text("a" * 65550 + "PAST BOUND", encoding="utf-8")
        runner = Mock(return_value=_review())
        self._run_panel(runner, target="input")
        for call in runner.call_args_list:
            prompt = call.args[1]
            self.assertIn("VISIBLE MARKER", prompt)
            self.assertIn("[File truncated]", prompt)
            for excluded in ("PAST BOUND", "IGNORED MARKER", "binary", "non UTF-8 data"):
                self.assertNotIn(excluded, prompt)
        with self.assertRaisesRegex(RolesError, "valid Git diff revision"):
            self._run_panel(runner, target="definitely-missing")

    def test_project_target_excludes_state_and_refuses_direct_state_targets(self) -> None:
        self._panel()
        state = self._delivery_squad()
        private = state / "private.md"
        private.write_text("UNDECLARED DOCUMENT", encoding="utf-8")
        jobs = self.project / "nested" / ".agent-workshop" / "jobs"
        jobs.mkdir(parents=True)
        (jobs / "job.md").write_text("INTERNAL JOB", encoding="utf-8")
        runner = Mock(return_value=_squad({}))
        run_team(config=self.config, team_name="delivery-squad", action="dispatch",
                 target=".", runner=runner, **self.roots)
        prompt = runner.call_args.args[1]
        self.assertIn("Context for review.", prompt)
        for hidden in ("UNDECLARED DOCUMENT", "INTERNAL JOB", ".agent-workshop/", "private.md"):
            self.assertNotIn(hidden, prompt)
        runner.reset_mock()
        for path in (private, state, jobs):
            with self.subTest(path=path), self.assertRaisesRegex(RolesError, "agent-workshop"):
                self._run_panel(runner, target=path.relative_to(self.project).as_posix())
        with self.assertRaisesRegex(RolesError, "agent-workshop"):
            self._run_panel(runner, repo=state, target=private.name)
        runner.assert_not_called()

    def test_secret_guard_checks_single_files_directory_contents_and_index(self) -> None:
        self._panel()
        self.config = replace(self.config, secret_guard=SecretGuardConfig(
            extra_patterns=(r"fixture-\d+",), extra_blocked_filenames=("*.private",),
        ))
        runner = Mock()
        for name, content, rule in (
            (".env", "plain", "blocked_env_file"),
            ("data.private", "plain", "blocked_custom_filename"),
            ("note.md", "fixture-432", "custom_pattern_0"),
            ("index.md", "_".join(("ghp", "R9tf" * 8)), "github_token"),
        ):
            folder = self.project / f"input-{name}"
            folder.mkdir()
            if name == "index.md":
                (folder / "a.md").write_bytes(b"a" * 16000)
                (folder / "b.md").write_bytes(b"b" * 16000)
            (folder / name).write_text(content, encoding="utf-8")
            for target in (f"{folder.name}/{name}", folder.name):
                with self.subTest(target=target):
                    with self.assertRaisesRegex(RolesError, rule) as blocked:
                        self._run_panel(runner, target=target)
                    self.assertNotIn(content, str(blocked.exception))
        runner.assert_not_called()

    def test_directory_character_limit_indexes_only_readable_remaining_files(self) -> None:
        self._panel()
        directory = self.project / "input"
        (directory / "nested").mkdir(parents=True)
        (directory / ".git").mkdir()
        (directory / ".git" / "hidden").write_bytes(b"hidden")
        (directory / "a.txt").write_bytes(b"a" * 17000)
        (directory / "b.txt").write_bytes(b"b" * 16000)
        (directory / "binary.dat").write_bytes(b"binary\x00")
        (directory / "illegal.txt").write_bytes(b"\xff")
        (directory / "nested" / "last.md").write_bytes(b"only indexed")
        runner = Mock(return_value=_review())
        self._run_panel(runner, target="input")
        prompt = runner.call_args.args[1]
        body, index = prompt.split("[Directory context truncated]")
        self.assertIn("a" * (16 * 1024) + "\n[File truncated]", body)
        self.assertIn("read_file", index)
        self.assertIn("b.txt (16000 bytes)", index)
        self.assertIn("nested/last.md (12 bytes)", index)
        self.assertNotIn("a.txt", index)
        for excluded in ("hidden", "binary.dat", "illegal.txt", "only indexed"):
            self.assertNotIn(excluded, prompt)

    def test_directory_file_count_and_index_are_bounded(self) -> None:
        self._panel()
        directory = self.project / "input"
        directory.mkdir()
        for i in range(151):
            (directory / f"{i:03d}.txt").write_bytes(b"x")
        runner = Mock(return_value=_review())
        self._run_panel(runner, target="input")
        body, index = runner.call_args.args[1].split("[Directory context truncated]")
        self.assertIn("### 049.txt", body)
        self.assertNotIn("050.txt", body)
        self.assertIn("050.txt", index)
        self.assertIn("149.txt", index)
        self.assertNotIn("150.txt", index)

    def test_invalid_repo_and_timeout_are_rejected_before_workers(self) -> None:
        self._panel()
        self._delivery_squad()
        runner = Mock()
        missing = self.root / "missing"
        for team, action in (("panel", None), ("delivery-squad", "dispatch")):
            with self.subTest(team=team), self.assertRaises(RolesError) as failure:
                run_team(config=self.config, team_name=team, action=action, repo=missing,
                         target="notes.md", runner=runner, **self.roots)
            self.assertEqual(str(failure.exception),
                             f"Target repository/directory does not exist: {missing.resolve()}")
        for timeout in (True, False, -1, 0, 1.5, "30"):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(
                RolesError, "timeout_sec must be a positive integer",
            ):
                self._run_panel(runner, target="notes.md", timeout_sec=timeout)
        runner.assert_not_called()

    def test_from_task_checks_before_workers_and_injects_only_clean_diff(self) -> None:
        self._panel()
        runner = Mock(return_value=_review())
        dirty = {"passed_checks": False, "scope_violations": ["blocked.md"]}
        clean = {
            "passed_checks": True,
            "changed_files": ["src/main.py", "docs/reference.md"],
            "diff_stat": "2 files changed",
            "patch": "+ checked patch line",
            "last_message": "INTERNAL WORKER MESSAGE",
        }
        with patch("agent_workshop.roles.team_runner.check_task", side_effect=[dirty, clean]) as check:
            with self.assertRaisesRegex(RolesError, "collab check did not pass"):
                self._run_panel(runner, from_task="dirty")
            runner.assert_not_called()
            check.assert_called_once_with(config=self.config, task_id="dirty", stat_only=False)
            result = self._run_panel(runner, from_task="clean")
            check.assert_called_with(config=self.config, task_id="clean", stat_only=False)
        self.assertEqual(result["members_run"], ["alpha", "beta"])
        for call in runner.call_args_list:
            prompt = call.args[1]
            for evidence in (
                "src/main.py", "docs/reference.md", "2 files changed", "+ checked patch",
            ):
                self.assertIn(evidence, prompt)
            self.assertNotIn("INTERNAL WORKER MESSAGE", prompt)

    def test_from_task_requires_collab_for_panel_and_squad_before_checking(self) -> None:
        self._panel()
        self._delivery_squad()
        config = replace(self.config, modules=ModulesConfig(collab=False))
        runner = Mock()
        with patch("agent_workshop.roles.team_runner.check_task") as check:
            for team, action in (("panel", None), ("delivery-squad", "dispatch")):
                with self.subTest(team=team), self.assertRaisesRegex(
                    RolesError, "Module 'collab' is disabled in configuration",
                ):
                    run_team(config=config, team_name=team, action=action, from_task="input",
                             runner=runner, **self.roots)
            check.assert_not_called()
        runner.assert_not_called()

    def test_checked_task_still_requires_clean_paths_and_patch(self) -> None:
        self._panel()
        self.config = replace(self.config, secret_guard=SecretGuardConfig(
            extra_patterns=("fixture-432",),
        ))
        runner = Mock()
        for name, diff, rule in (
            ("src/main.py", "+ fixture-432", "custom_pattern_0"),
            ("config/.env", "+ plain", "blocked_env_file"),
            (".agent-workshop/jobs/internal.md", "+ plain", "Project state"),
        ):
            checked = dict(passed_checks=True, changed_files=[name], diff_stat="", patch=diff)
            with (
                self.subTest(name=name),
                patch("agent_workshop.roles.team_runner.check_task", return_value=checked),
                self.assertRaisesRegex(RolesError, rule) as blocked,
            ):
                self._run_panel(runner, from_task="checked")
            self.assertNotIn("fixture-432", str(blocked.exception))
        runner.assert_not_called()

    def test_user_dir_alias_and_module_switches(self) -> None:
        create_role("auditor", scope="user", **self.roots)
        create_team("user-panel", members=["auditor"], scope="user", **self.roots)
        note = self.root / "note.txt"
        note.write_text("Review this", encoding="utf-8")
        result = run_team(
            config=self.config, team_name="user-panel", project_root=self.project,
            user_dir=self.user, target=str(note), runner=Mock(return_value=_review()),
        )
        self.assertEqual(result["members_run"], ["auditor"])
        with self.assertRaisesRegex(RolesError, "Module 'roles' is disabled"):
            run_team(config=replace(self.config, modules=ModulesConfig(roles=False)),
                     team_name="missing", **self.roots)
        create_team("race", kind="race", members=["auditor"], **self.roots)
        with self.assertRaisesRegex(RolesError, "Module 'collab' is disabled"):
            run_team(config=replace(self.config, modules=ModulesConfig(collab=False)),
                     team_name="race", **self.roots)

    def test_squad_dispatch_reads_declared_files_and_normalizes_updates(self) -> None:
        state = self._delivery_squad()
        update_role("dispatcher", lessons_md=(
            "<!-- agent-workshop:lessons:v1:start id=L002 tier=topic tags=dispatch -->\n"
            "- **Trigger**: Assignment\n- **Rule**: Verify owner\n- **Reason**: Accountability\n"
            "<!-- agent-workshop:lessons:v1:end -->\n"
        ), expected_lessons_hash=load_role("dispatcher", **self.roots).lessons_hash, **self.roots)
        (state / "private.md").write_text("UNDECLARED DOCUMENT", encoding="utf-8")
        (state / "roster.md").write_text("Dispatcher is on duty.", encoding="utf-8")
        board_before = (state / "board.md").read_text(encoding="utf-8")

        def runner(role, prompt, stage):
            self.assertEqual((role.name, stage), ("dispatcher", "squad"))
            self.assertIn("Verify owner", prompt)
            self.assertNotIn("agent-workshop:lessons", prompt)
            self.assertIn("Dispatcher is on duty.", prompt)
            self.assertIn("board.md", prompt)
            self.assertNotIn("UNDECLARED DOCUMENT", prompt)
            self.assertNotIn("private.md", prompt)
            return _squad({r".\board.md": "# New board\n"})

        result = self._dispatch(runner)
        self.assertEqual(result["action_executed"], "dispatch")
        self.assertEqual(result["owner_role"], "dispatcher")
        self.assertEqual(result["executed_roles"], ["dispatcher"])
        self.assertEqual(result["lesson_ids"], {"dispatcher": ["L002"]})
        self.assertEqual(result["updated_state_files"], ["board.md"])
        self.assertEqual(result["summary"], "Assigned the task.")
        self.assertNotEqual(board_before, "# New board\n")
        self.assertEqual((state / "board.md").read_text(encoding="utf-8"), "# New board\n")
        report = inspect_team_state("delivery-squad", **self.roots)
        self.assertTrue(report["clean"])
        self.assertCountEqual(report["declared_files"], ["board.md", "roster.md"])
        self.assertEqual(report["existing_files"], ["board.md", "private.md", "roster.md"])

    def test_squad_rejects_the_full_batch_when_any_path_is_unauthorized(self) -> None:
        state = self._delivery_squad()
        before = {path.name: path.read_bytes() for path in state.iterdir()}
        invalid = (("roster.md", "writes permissions"), ("../escape.md", "Parent traversal"))
        for name, error in invalid:
            with self.subTest(name=name):
                response = _squad({"board.md": "new board", name: "bad"})
                with self.assertRaisesRegex(RolesError, error):
                    self._dispatch(Mock(return_value=response))
                self.assertEqual({path.name: path.read_bytes() for path in state.iterdir()}, before)
                self.assertFalse((state.parent / "escape.md").exists())
                self.assertFalse((self.config.state_dir / "team_runs").exists())

    def test_squad_secret_gate_and_inspection_do_not_echo_matched_values(self) -> None:
        state = self._delivery_squad()
        fake = "_".join(("ghp", "A2bc" * 8))
        before = (state / "board.md").read_bytes()
        with self.assertRaisesRegex(RolesError, r"board.md.*github_token") as blocked:
            self._dispatch(Mock(return_value=_squad({"board.md": fake})))
        self.assertNotIn(fake, str(blocked.exception))
        self.assertEqual((state / "board.md").read_bytes(), before)
        self.assertFalse((state / ".state.lock").exists())
        self.assertFalse((self.config.state_dir / "team_runs").exists())
        (run_dir,) = (self.config.state_dir / "teams").iterdir()
        self.assertCountEqual([path.name for path in run_dir.iterdir()],
                              ["checkpoint.json", "step-01-dispatcher.raw.md"])
        raw = (run_dir / "step-01-dispatcher.raw.md").read_text(encoding="utf-8")
        self.assertIn("[REDACTED:github_token]", raw)
        self.assertNotIn(fake, raw)
        rejected = (run_dir / "checkpoint.json").read_text(encoding="utf-8")
        self.assertNotIn(fake, rejected)
        self.assertEqual(json.loads(rejected)["staged_updates"], {})

        (state / "board.md").write_text(fake, encoding="utf-8")
        report = inspect_team_state("delivery-squad", **self.roots)
        self.assertFalse(report["clean"])
        self.assertEqual(report["findings"][0]["path"], "board.md")
        self.assertEqual(report["findings"][0]["rule"], "github_token")
        self.assertNotIn(fake, json.dumps(report))
        unchecked = inspect_team_state("delivery-squad", check_secrets=False, **self.roots)
        self.assertTrue(unchecked["clean"])

    def test_invalid_json_keeps_only_redacted_diagnostics_and_failed_checkpoint(self) -> None:
        self._delivery_squad()
        config = replace(self.config, secret_guard=SecretGuardConfig(
            extra_patterns=(r"fixture-\d+",),
        ))
        with self.assertRaisesRegex(RolesError, "invalid JSON"):
            self._dispatch(Mock(return_value="malformed fixture-432"), config=config)
        (run,) = (config.state_dir / "teams").iterdir()
        self.assertEqual((run / "step-01-dispatcher.raw.md").read_text("utf-8"),
                         "malformed [REDACTED:custom_pattern_0]")
        self.assertFalse((run / "step-01-dispatcher.md").exists())
        checkpoint = (run / "checkpoint.json").read_text("utf-8")
        self.assertNotIn("fixture-432", checkpoint)
        self.assertEqual(json.loads(checkpoint)["status"], "failed")

    def test_squad_empty_worker_output_reports_only_redacted_stderr(self) -> None:
        self._delivery_squad()
        config = replace(self.config, secret_guard=SecretGuardConfig(
            extra_patterns=(r"fixture-\d+",),
        ))
        fake = "_".join(("ghp", "A2bc" * 8))

        def execute(*, run_dir, **kwargs):
            run_dir.mkdir()
            message = run_dir / "last_message.md"
            if output is not None:
                message.write_text(output, encoding="utf-8")
            (run_dir / "stderr.log").write_text(
                f"Permission denied {fake} fixture-432 " + "x" * 2000 + "END", encoding="utf-8",
            )
            return {"exit_code": 0, "timed_out": False, "last_message_path": str(message)}

        with patch("agent_workshop.roles.team_runner._execute_worker", side_effect=execute):
            for output in (None, "  \n"):
                with self.subTest(output=output), self.assertRaisesRegex(
                    RolesError, "'dispatcher' produced empty output during squad: Permission",
                ) as failure:
                    self._dispatch(None, config=config)
                self.assertNotIn(fake, str(failure.exception))
                self.assertNotIn("fixture-432", str(failure.exception))
            output = _squad({})
            self.assertEqual(self._dispatch(None, config=config)["summary"], "Assigned the task.")

        checkpoints = [json.loads(p.read_text("utf-8"))
                       for p in (config.state_dir / "teams").glob("*/checkpoint.json")]
        errors = [entry["error"] for entry in checkpoints if entry["status"] == "failed"]
        self.assertEqual(len(errors), 2)
        for error in errors:
            self.assertIn("[REDACTED:github_token] [REDACTED:custom_pattern_0]", error)
            for hidden in (fake, "fixture-432", "END"):
                self.assertNotIn(hidden, error)

    def test_squad_fails_closed_when_scanner_reports_an_error(self) -> None:
        state = self._delivery_squad()
        before = (state / "board.md").read_bytes()
        config = replace(self.config, secret_guard=SecretGuardConfig(
            fail_closed=False, extra_patterns=("[",),
        ))
        with self.assertRaisesRegex(RolesError, "invalid custom regex configuration"):
            self._dispatch(Mock(return_value=_squad({"board.md": "clean text"})), config=config)
        self.assertEqual((state / "board.md").read_bytes(), before)

    def _handoff_squad(self) -> Path:
        state = self._delivery_squad()
        manifest = state.parent / "team.toml"
        with manifest.open("a", encoding="utf-8") as handle:
            handle.write(
                '\n[actions.handoff]\ndescription = "Two steps."\n'
                'steps = ["dispatcher", "merger"]\nreads = ["board.md"]\n'
                'writes = ["board.md", "roster.md"]\n'
            )
        return state

    def test_squad_steps_stage_updates_and_pass_the_previous_summary(self) -> None:
        state = self._handoff_squad()
        before = (state / "board.md").read_bytes()
        calls = []
        staged = {"board.md": "STAGED BOARD", "roster.md": "STAFF CHANGE"}
        first = _squad(staged, "HANDOFF")
        runs = self.config.state_dir / "teams"

        def runner(role, prompt, stage):
            calls.append(role.name)
            self.assertEqual((state / "board.md").read_bytes(), before)
            if role.name == "dispatcher":
                return first
            self.assertIn("STAGED BOARD", prompt)
            self.assertIn("HANDOFF", prompt)
            self.assertNotIn("STAFF CHANGE", prompt)
            if len(calls) == 2:
                (path,) = runs.glob("*/checkpoint.json")
                progress = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(progress["status"], "in_progress")
                self.assertEqual(progress["staged_updates"], staged)
                self.assertEqual((path.parent / "step-01-dispatcher.md").read_text("utf-8"), first)
                return _squad({"../escape.md": "invalid"}, "UNVALIDATED")
            return _squad({"board.md": "MERGED BOARD"}, "Complete")

        options = dict(
            config=self.config, team_name="delivery-squad", action="handoff",
            runner=runner, **self.roots,
        )
        roster_before = (state / "roster.md").read_bytes()
        with self.assertRaisesRegex(RolesError, "Parent traversal") as failure:
            run_team(**options)
        self.assertEqual((state / "board.md").read_bytes(), before)
        self.assertEqual((state / "roster.md").read_bytes(), roster_before)
        (path,) = runs.glob("*/checkpoint.json")
        failed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(failed, {
            "run_id": path.parent.name, "team": "delivery-squad", "action": "handoff",
            "status": "failed", "failed_role": "merger", "error": str(failure.exception.__cause__),
            "completed_roles": ["dispatcher"], "last_summary": "HANDOFF",
            "staged_updates_keys": sorted(staged), "staged_updates": staged,
        })
        self.assertEqual((path.parent / "step-01-dispatcher.md").read_text("utf-8"), first)
        self.assertFalse((path.parent / "step-02-merger.md").exists())
        self.assertIn("../escape.md", (path.parent / "step-02-merger.raw.md").read_text("utf-8"))
        for detail in (f"run_id={failed['run_id']}", "completed_roles=['dispatcher']",
                       f"checkpoint_path={path}"):
            self.assertIn(detail, str(failure.exception))

        result = run_team(**options)
        completed_path = runs / result["run_id"] / "checkpoint.json"
        self.assertEqual(result["checkpoint_path"], str(completed_path))
        completed = json.loads(completed_path.read_text(encoding="utf-8"))
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["completed_roles"], ["dispatcher", "merger"])
        self.assertEqual(completed["last_summary"], "Complete")
        self.assertEqual(completed["staged_updates"], {**staged, "board.md": "MERGED BOARD"})
        self.assertTrue((completed_path.parent / "step-02-merger.md").is_file())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), failed)
        self.assertEqual(result["executed_roles"], ["dispatcher", "merger"])
        self.assertEqual(result["owner_role"], "merger")
        self.assertEqual(result["summary"], "Complete")
        self.assertEqual(result["updated_state_files"], ["board.md", "roster.md"])
        self.assertEqual((state / "board.md").read_text(encoding="utf-8"), "MERGED BOARD")
        self.assertEqual((state / "roster.md").read_text(encoding="utf-8"), "STAFF CHANGE")

    def test_squad_worker_and_json_failures_keep_the_last_good_checkpoint(self) -> None:
        state = self._handoff_squad()
        before = {path.name: path.read_bytes() for path in state.iterdir()}
        first = _squad({"board.md": "draft"})
        for reply, error in ((RuntimeError("worker stopped"), "worker stopped"),
                             ("malformed", "invalid JSON")):
            with self.subTest(error=error), self.assertRaisesRegex(RolesError, error) as failure:
                run_team(config=self.config, team_name="delivery-squad", action="handoff",
                         runner=Mock(side_effect=[first, reply]), **self.roots)
            paths = (self.config.state_dir / "teams").glob("*/checkpoint.json")
            (path,) = [p for p in paths if str(p) in str(failure.exception)]
            failed = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((failed["status"], failed["failed_role"]), ("failed", "merger"))
            self.assertIn(error, failed["error"])
            self.assertEqual(failed["staged_updates"], {"board.md": "draft"})
            self.assertEqual({path.name: path.read_bytes() for path in state.iterdir()}, before)

    def test_squad_rechecks_definition_and_permissions_before_publishing(self) -> None:
        files = ["notes.md", "status.md"]
        for member in ("alpha", "beta"):
            create_role(member, **self.roots)
        create_team("crew", kind="squad", members=["alpha", "beta"], shared_state_files=files,
                    team_md="Initial charter", **self.roots)
        state = load_team("crew", **self.roots).state_dir
        before = {name: (state / name).read_bytes() for name in files}
        spec = dict(description="Plan", owner="alpha", reads=files, writes=files)
        for change in ({"writes": []}, {"writes": files[:1]}, {"reads": files[:1]},
                       {"owner": "beta"}, None):
            with self.subTest(change=change):
                update_team("crew", actions={"plan": spec}, **self.roots)

                def runner(role, prompt, stage):
                    actions = {} if change is None else {"plan": {**spec, **change}}
                    update_team("crew", actions=actions, **self.roots)
                    return _squad({name: "delayed update" for name in files})

                with self.assertRaisesRegex(RolesError, "changed during execution"):
                    run_team(config=self.config, team_name="crew", action="plan",
                             runner=runner, **self.roots)
                self.assertEqual({name: (state / name).read_bytes() for name in files}, before)
                self.assertFalse((self.config.state_dir / "team_runs").exists())

    def test_publish_failure_rolls_back_all_writes_and_reports_restore_errors(self) -> None:
        state = self._delivery_squad()
        names = ["added.md", "board.md", "roster.md"]
        spec = dict(description="Publish", owner="dispatcher", reads=[], writes=names)
        update_team("delivery-squad", shared_state_files=names, actions={"dispatch": spec},
                    **self.roots)
        original = b"\xfforiginal\r\n"
        (state / "added.md").unlink()
        (state / "board.md").write_bytes(original)
        roster = (state / "roster.md").read_bytes()
        reply = _squad(dict.fromkeys(names, "new"))

        def fail_publish(path, text, **options):
            if path == state / "roster.md":
                raise OSError("publish interrupted")
            if fail_restore and path == state / "board.md" and text != "new":
                raise OSError("restore interrupted")
            atomic_write_text(path, text, **options)

        for fail_restore, outcome in (
            (False, "rollback succeeded"),
            (True, "rollback failed for board.md: restore interrupted"),
        ):
            with (
                self.subTest(fail_restore=fail_restore),
                patch("agent_workshop.roles.team_runner.atomic_write_text", side_effect=fail_publish),
                self.assertRaisesRegex(RolesError, f"publish interrupted.*{outcome}") as failure,
            ):
                self._dispatch(Mock(return_value=reply))
            self.assertFalse((state / "added.md").exists())
            expected = b"new" if fail_restore else original
            self.assertEqual((state / "board.md").read_bytes(), expected)
            self.assertEqual((state / "roster.md").read_bytes(), roster)
            paths = (self.config.state_dir / "teams").glob("*/checkpoint.json")
            (path,) = [p for p in paths if str(p) in str(failure.exception)]
            checkpoint = json.loads(path.read_text("utf-8"))
            self.assertEqual(checkpoint["status"], "failed")
            self.assertIn(outcome, checkpoint["error"])

    def test_completion_checkpoint_error_distinguishes_published_state(self) -> None:
        state = self._delivery_squad()

        def fail_completion(path, text, **options):
            if path.name == "checkpoint.json" and json.loads(text)["status"] == "completed":
                raise OSError("completion interrupted")
            atomic_write_text(path, text, **options)

        with patch("agent_workshop.roles.team_runner.atomic_write_text", side_effect=fail_completion):
            with self.assertRaisesRegex(RolesError, "already published.*completion interrupted"):
                self._dispatch(Mock(return_value=_squad({"board.md": "published"})))
        self.assertEqual((state / "board.md").read_text("utf-8"), "published")
        (path,) = (self.config.state_dir / "teams").glob("*/checkpoint.json")
        checkpoint = json.loads(path.read_text("utf-8"))
        self.assertEqual(checkpoint["status"], "published_checkpoint_failed")
        self.assertIn("already published", checkpoint["error"])

    def test_persistent_checkpoint_failure_reports_whether_state_was_published(self) -> None:
        state = self._delivery_squad()

        def fail_final_checkpoints(path, text, **options):
            if path.name == "checkpoint.json" and json.loads(text)["status"] != "in_progress":
                raise OSError("disk full")
            atomic_write_text(path, text, **options)

        with patch("agent_workshop.roles.team_runner.atomic_write_text", fail_final_checkpoints):
            with self.assertRaisesRegex(RolesError, "No state updates were needed") as empty:
                self._dispatch(Mock(return_value=_squad({})))
            self.assertNotIn("published", str(empty.exception))
            with self.assertRaisesRegex(
                RolesError, "already published.*Failed to record published_checkpoint_failed",
            ):
                self._dispatch(Mock(return_value=_squad({"board.md": "published"})))
        self.assertEqual((state / "board.md").read_text("utf-8"), "published")

    def test_concurrent_squad_actions_do_not_replace_a_newer_board(self) -> None:
        state = self._delivery_squad()
        barrier = Barrier(2, timeout=5)

        def dispatch(content):
            def runner(role, prompt, stage):
                barrier.wait()
                return _squad({"board.md": content}, content)

            return self._dispatch(runner)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(dispatch, text) for text in ("First task", "Second task")]
            succeeded, refused = [], []
            for future in futures:
                try:
                    succeeded.append(future.result()["summary"])
                except RolesError as exc:
                    refused.append(str(exc))
        self.assertEqual(len(succeeded), 1)
        self.assertEqual(len(refused), 1)
        self.assertIn("changed during execution", refused[0])
        self.assertEqual((state / "board.md").read_text(encoding="utf-8"), succeeded[0])

    def test_team_cli_repo_and_overrides_reach_read_only_panel_and_squad_workers(self) -> None:
        self._panel()
        state = self._delivery_squad()
        for name in ("alpha", "beta", "dispatcher"):
            update_role(name, model="role-model", effort="low", **self.roots)
        repo = self.root / "other"
        repo.mkdir()
        (repo / "notes.md").write_text("External target", encoding="utf-8")
        config = self.root / "config.toml"
        config.write_text(
            '[collab]\ndefault_backend = "codex"\ndefault_model = "config-model"\n'
            'default_effort = "medium"\ntimeout_sec = 80\n', encoding="utf-8",
        )
        parser = argparse.ArgumentParser()
        register_team_subcommands(parser.add_subparsers())

        def invoke(*args, status=0):
            ns = parser.parse_args([
                "team", "run", *args, "--target", "notes.md", "--repo", str(repo),
                "--config", str(config), "--project", str(self.project), "--user-dir", str(self.user),
                "--state-dir", str(self.config.state_dir), "--json",
            ])
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(ns.handler(ns), status, out.getvalue())
            return json.loads(out.getvalue())

        def execute(*, cmd, cwd, prompt_text, timeout_sec, run_dir, **kwargs):
            argv = cmd.argv
            self.assertEqual(cwd, repo.resolve())
            self.assertEqual(argv[argv.index("-C") + 1], str(cwd))
            self.assertEqual(argv[argv.index("-s") + 1], "read-only")
            self.assertEqual(argv[argv.index("-m") + 1], "custom-model")
            self.assertIn('model_reasoning_effort="high"', argv)
            self.assertEqual(timeout_sec, 42)
            if "Revisit only" not in prompt_text:
                self.assertIn("External target", prompt_text)
                self.assertNotIn("Context for review.", prompt_text)
            if "## Action dispatch" in prompt_text:
                reply = _squad({"board.md": "updated in project"})
            else:
                severity = "high" if "Role contract for alpha" in prompt_text else "low"
                reply = _review(_finding("notes.md:1", "Conflict", severity=severity))
            run_dir.mkdir()
            message = run_dir / "last_message.md"
            message.write_text(reply, encoding="utf-8")
            return {"exit_code": 0, "timed_out": False, "last_message_path": str(message)}

        overrides = ("--timeout", "42", "--effort", "high")
        with patch("agent_workshop.roles.team_runner._execute_worker", side_effect=execute) as worker:
            invalid = invoke("panel", "--timeout", "0", status=1)
            self.assertEqual(invalid["error"], "timeout_sec must be a positive integer.")
            worker.assert_not_called()
            panel = invoke("panel", "-m", "custom-model", *overrides)
            self.assertEqual(panel["rounds_executed"], 1)
            self.assertEqual(worker.call_count, 4)
            invoke("delivery-squad", "--action", "dispatch", "--model", "custom-model", *overrides)
            self.assertEqual(worker.call_count, 5)
        self.assertEqual((state / "board.md").read_text("utf-8"), "updated in project")
        self.assertEqual(list(repo.iterdir()), [repo / "notes.md"])

    def test_generic_role_requires_boolean_read_only_guarantee_before_launch(self) -> None:
        self._delivery_squad()
        update_role("dispatcher", backend="generic", **self.roots)
        with patch("agent_workshop.roles.team_runner._execute_worker") as worker:
            for value in (False, "true", 1, None):
                config = replace(self.config, collab=replace(self.config.collab, backends={
                    "generic": {"command": ["mock"], "enforces_read_only": value},
                }))
                with self.subTest(value=value), self.assertRaisesRegex(
                    RolesError, "Backend 'generic' cannot guarantee read-only execution",
                ):
                    self._dispatch(None, config=config)
            worker.assert_not_called()

    def test_squad_without_repo_runs_a_read_only_subprocess_in_the_project(self) -> None:
        self._delivery_squad()
        update_role("dispatcher", model="role-model", **self.roots)
        (self.project / "src").mkdir()
        (self.project / "src/app.py").write_text("visible from cwd", encoding="utf-8")
        command = [
            sys.executable, "-B", "-c",
            "import json, sys\n"
            "from pathlib import Path\n"
            "summary = ' '.join([*sys.argv[1:], Path('src/app.py').read_text()])\n"
            "reply = json.dumps(dict(summary=summary, state_updates=dict()))\n"
            "print(json.dumps(dict(last_message=reply)))",
            "{sandbox}", "{model}", "{effort}",
        ]
        config = replace(self.config, collab=replace(
            self.config.collab, default_backend="generic",
            backends={"generic": {"command": command, "enforces_read_only": True}},
            default_model="config-model", default_effort="medium",
        ))
        result = self._dispatch(None, config=config)
        self.assertEqual(result["summary"], "read-only role-model medium visible from cwd")

    def test_team_cli_create_list_and_module_switch(self) -> None:
        parser = argparse.ArgumentParser()
        register_team_subcommands(parser.add_subparsers())
        config = self.root / "config.toml"
        config.write_text("[modules]\nroles = true\n", encoding="utf-8")

        def invoke(*args: str, status: int = 0):
            parsed = parser.parse_args([
                "team", "--user-dir", str(self.user), "--json", "--config", str(config),
                *args, "--project", str(self.project),
            ])
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(parsed.handler(parsed), status)
            return json.loads(stdout.getvalue())

        created = invoke("create", "custom", "--kind", "race", "--members", "alpha, beta",
                         "--desc", "A user team", "--scope", "user")
        self.assertEqual(created["kind"], "race")
        self.assertEqual(created["members"], ["alpha", "beta"])
        self.assertEqual(invoke("list"), [created])
        config.write_text("[modules]\nroles = false\n", encoding="utf-8")
        self.assertEqual(invoke("list", status=1)["error"],
                         "Module 'roles' is disabled in configuration.")


class WorkerTimeoutTests(unittest.TestCase):
    def test_posix_timeout_kills_new_process_group_before_reaping_worker(self) -> None:
        calls = Mock()
        with (
            TemporaryDirectory() as tmp,
            patch.object(engine, "os", SimpleNamespace(name="posix", killpg=calls.killpg)),
            patch.object(engine, "signal", SimpleNamespace(SIGKILL=9)),
            patch.object(subprocess, "Popen") as popen,
        ):
            proc = popen.return_value
            proc.pid = 1234
            proc.stdin = None
            proc.communicate.side_effect = subprocess.TimeoutExpired("worker", 5)
            calls.attach_mock(proc, "worker")
            result = engine._execute_worker(
                adapter_name="generic", cmd=engine.AdapterCommand(("worker",)), cwd=Path(tmp),
                prompt_text="inspect", run_dir=Path(tmp) / "run", timeout_sec=5,
                strip_proxy_env=False,
            )
            self.assertIs(popen.call_args.kwargs["start_new_session"], True)
            self.assertTrue(result["timed_out"])
            self.assertEqual(calls.mock_calls, [
                call.worker.communicate(input=None, timeout=5),
                call.killpg(1234, 9),
                call.worker.kill(),
                call.worker.wait(timeout=10),
            ])


class RaceTaskTests(unittest.TestCase):
    """Exercise race tasks with real metadata and locks, without launching Git or workers."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.user = root / "user"
        self.config = AppConfig(state_dir=root / "runtime")
        self.task = dict(config=self.config, task_id="contestant")
        self.task_dir = self.config.state_dir / "tasks" / "contestant"
        self.worker = Mock(return_value={
            "exit_code": 0, "timed_out": False, "session_id": "initial",
            "last_message_path": str(root / "message.md"),
        })

        def add_worktree(repo, path, branch, base):
            path.mkdir()
            (path / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")

        stubs = patch.multiple(
            engine,
            detect_git_context=Mock(return_value=GitContext(True, True, self.project, "base")),
            resolve_ref=Mock(return_value="base"),
            has_uncommitted_changes=Mock(return_value=False),
            add_worktree=add_worktree,
            run_git=Mock(return_value=Mock(stdout=str(self.project / ".git"))),
            build_complete_diff=Mock(return_value=CompleteDiff((), "", b"", ())),
            remove_worktree_and_branch=Mock(return_value=[]),
            _execute_worker=self.worker,
        )
        stubs.start()
        self.addCleanup(stubs.stop)

    def test_race_passes_run_overrides_to_each_task(self) -> None:
        roots = dict(project_root=self.project, user_root=self.user)
        for name in ("alpha", "beta"):
            create_role(name, model="role-model", effort="low", **roots)
        create_team("race", kind="race", members=["alpha", "beta"], **roots)
        run_team(config=self.config, team_name="race", focus="Implement", model="custom-model",
                 effort="high", timeout_sec=45, **roots)
        self.assertEqual(self.worker.call_count, 2)
        for call in self.worker.call_args_list:
            self.assertEqual(call.kwargs["timeout_sec"], 45)
            self.assertIn("custom-model", call.kwargs["cmd"].argv)
            self.assertIn('model_reasoning_effort="high"', call.kwargs["cmd"].argv)

    def test_race_inherits_role_settings_and_bounds_ids_for_similar_long_names(self) -> None:
        roots = dict(project_root=self.project, user_root=self.user)
        first, second = ("a" * 63 + suffix for suffix in ("x", "y"))
        create_role(first, backend="dsh", model="worker-model", effort="low", **roots)
        create_role(second, backend="codex", model="other-model", effort="high", **roots)
        create_team("race", kind="race", members=[first, second], **roots)
        team = load_team("race", **roots)
        result = run_race(team, config=self.config, repo=self.project, user_root=self.user,
                          focus="Implement")
        ids = [row["task_id"] for row in result["contestants"]]
        self.assertEqual(len(set(ids)), 2)
        for task_id in ids:
            self.assertLessEqual(len(task_id), 64)
            self.assertTrue(task_id.startswith(result["run_id"] + "-"))
        commands = {call.kwargs["adapter_name"]: call.kwargs["cmd"]
                    for call in self.worker.call_args_list}
        self.assertEqual(commands["dsh"].env_overrides["DSH_MODEL"], "worker-model")
        self.assertEqual(commands["dsh"].env_overrides["DSH_EFFORT"], "low")
        self.assertIn("other-model", commands["codex"].argv)
        self.assertIn('model_reasoning_effort="high"', commands["codex"].argv)

    def test_race_uses_project_role_settings_when_repo_is_a_subdirectory(self) -> None:
        repo = self.project / "src"
        repo.mkdir()
        roots = dict(project_root=self.project, user_root=self.user)
        create_role("member", backend="dsh", model="role-model", effort="low", **roots)
        create_team("race", kind="race", members=["member"], **roots)
        run_team(config=self.config, team_name="race", repo=repo, focus="Implement",
                 effort="high", **roots)
        self.worker.assert_called_once()
        cmd = self.worker.call_args.kwargs["cmd"]
        self.assertEqual(cmd.env_overrides["DSH_MODEL"], "role-model")
        self.assertEqual(cmd.env_overrides["DSH_EFFORT"], "high")

    def test_race_and_start_task_render_user_only_roles(self) -> None:
        roots = dict(project_root=self.project, user_root=self.user)
        members = ["alpha", "beta"]
        for member in members:
            create_role(member, scope="user", role_md=f"User contract for {member}", **roots)
        create_team("race", kind="race", members=members, scope="user", **roots)
        team = load_team("race", **roots)
        options = dict(config=self.config, focus="Fix the issue", **roots)
        for run, args in (
            (run_team, {"team_name": "race"}), (run_race, {"team": team}),
            (run_team, {"team_name": "race", "user_root": None, "user_dir": self.user}),
        ):
            self.worker.reset_mock()
            result = run(**{**options, **args})
            prompts = {
                call.kwargs["cwd"]: call.kwargs["prompt_text"]
                for call in self.worker.call_args_list
            }
            self.assertEqual([row["member"] for row in result["contestants"]], members)
            for row in result["contestants"]:
                self.assertEqual(row["status"], "completed")
                prompt = prompts[Path(row["worktree_path"])]
                self.assertIn(f"User contract for {row['member']}", prompt)
                self.assertIn("Fix the issue", prompt)

        engine.start_task(
            repo=self.project, prompt="Inspect", role="beta", user_root=self.user, **self.task
        )
        self.assertIn("User contract for beta", self.worker.call_args.kwargs["prompt_text"])

    def test_competing_starts_cannot_both_claim_the_same_task(self) -> None:
        barrier = Barrier(2, timeout=5)

        def detect(target):
            barrier.wait()
            return GitContext(False, False, None, None)

        with patch.object(engine, "detect_git_context", side_effect=detect), ThreadPoolExecutor(2) as pool:
            starts = [pool.submit(engine.start_task, repo=self.project, prompt="Inspect",
                                  sandbox="read-only", **self.task) for _ in range(2)]
        (failure,) = [future.exception() for future in starts if future.exception()]
        self.assertIsInstance(failure, engine.CollabError)
        self.assertIn("already exists", str(failure))
        self.worker.assert_called_once()
        self.assertEqual(engine.get_task_status(**self.task)["status"], "completed")

    def _assert_locked(self, name: str) -> None:
        with self.assertRaises(FileLockTimeout), FileLock(self.task_dir / name, timeout=0):
            pass

    def test_apply_and_cleanup_keep_meta_locked_and_release_it_before_purge(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", allow_paths=["app.py"], **self.task)
        meta = self.task_dir / "meta.json"
        before = meta.read_bytes()

        def locked(result):
            def operation(*args, **kwargs):
                self._assert_locked("meta.lock")
                self._assert_locked("run.lock")
                return result
            return operation

        diff = CompleteDiff(("app.py",), "1 file", b"patch", ())
        with patch.multiple(
            engine, build_complete_diff=locked(diff), check_patch=locked((True, "")),
            apply_patch=locked(None), remove_worktree_and_branch=locked([]),
        ):
            with self.assertRaisesRegex(engine.CollabError, "unapplied changes"):
                engine.cleanup_task(**self.task)
            self.assertFalse(engine.apply_task(dry_run=True, **self.task)["applied"])
            self.assertEqual(meta.read_bytes(), before)
            self.assertTrue(engine.apply_task(**self.task)["applied"])
            self.assertEqual(engine.get_task_status(**self.task)["status"], "applied")
            engine.cleanup_task(**self.task)
            self.assertEqual(engine.get_task_status(**self.task)["status"], "cleaned")
        engine.cleanup_task(purge=True, force=True, **self.task)
        self.assertFalse(self.task_dir.exists())

    def test_resume_locks_runs_but_keeps_status_live_and_merges_latest_metadata(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", **self.task)

        def worker(**kwargs):
            self._assert_locked("run.lock")
            meta = engine.get_task_status(**self.task)
            self.assertEqual(len(meta["runs"]), 1)
            engine._save_meta(self.task_dir, {**meta, "reviewed": True})
            return {**self.worker.return_value, "session_id": "resumed"}

        self.worker.side_effect = worker
        engine.resume_task(prompt="Revise", model="new", effort="high", **self.task)
        meta = engine.get_task_status(**self.task)
        self.assertTrue(meta["reviewed"])
        self.assertEqual([run["index"] for run in meta["runs"]], [1, 2])
        self.assertEqual((meta["session_id"], meta["model"], meta["effort"]),
                         ("resumed", "new", "high"))

    def test_apply_and_purge_refuse_an_active_resume_before_touching_files(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", **self.task)

        def worker(**kwargs):
            before = (self.task_dir / "meta.json").read_bytes()
            with self.assertRaisesRegex(engine.CollabError, "Cannot apply"):
                engine.apply_task(**self.task)
            engine.build_complete_diff.assert_not_called()
            with self.assertRaisesRegex(engine.CollabError, "Cannot purge"):
                engine.cleanup_task(purge=True, **self.task)
            self.assertEqual((self.task_dir / "meta.json").read_bytes(), before)
            self.assertTrue(kwargs["cwd"].is_dir())
            return self.worker.return_value

        self.worker.side_effect = worker
        engine.resume_task(prompt="Revise", **self.task)
        engine.cleanup_task(purge=True, **self.task)
        with self.assertRaises(engine.TaskNotFoundError):
            engine.get_task_status(**self.task)
        self.assertFalse(self.task_dir.exists())

    def test_resume_does_not_append_a_run_after_worker_directory_disappears(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", **self.task)
        before = (self.task_dir / "meta.json").read_bytes()

        def worker(**kwargs):
            (kwargs["cwd"] / ".git").unlink()
            kwargs["cwd"].rmdir()
            return self.worker.return_value

        self.worker.side_effect = worker
        with self.assertRaisesRegex(engine.CollabError, "worker_cwd no longer exists"):
            engine.resume_task(prompt="Revise", **self.task)
        self.assertEqual((self.task_dir / "meta.json").read_bytes(), before)

    def test_cleanup_refuses_active_resume_even_without_purge(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", **self.task)

        def worker(**kwargs):
            before = (self.task_dir / "meta.json").read_bytes()
            for force in (False, True):
                with self.assertRaisesRegex(engine.CollabError, "Cannot cleanup.*running"):
                    engine.cleanup_task(force=force, purge=False, **self.task)
            engine.build_complete_diff.assert_not_called()
            engine.remove_worktree_and_branch.assert_not_called()
            self.assertEqual((self.task_dir / "meta.json").read_bytes(), before)
            return self.worker.return_value

        self.worker.side_effect = worker
        engine.resume_task(prompt="Revise", **self.task)
        meta = engine.get_task_status(**self.task)
        self.assertEqual(meta["status"], "completed")
        self.assertEqual(len(meta["runs"]), 2)
        engine.cleanup_task(**self.task)
        engine.remove_worktree_and_branch.assert_called_once_with(
            self.project, self.task_dir / "worktree", meta["branch"],
            expected_worktree_path=(self.task_dir / "worktree").resolve(),
        )

    def test_corrupted_meta_raises_collab_error_before_review(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", **self.task)
        meta = engine.get_task_status(**self.task)
        meta_path = self.task_dir / "meta.json"
        for field, values in (
            ("mode", ["", "unknown", None, []]),
            ("repo_root", [None, 42, []]),
            ("worktree_path", [str(self.project), None]),
            ("runs", [None, {}, [None], ["bad"]]),
            ("last_message_path", [None, 42, "", []]),
        ):
            for value in values:
                with self.subTest(field=field, value=value):
                    change = {field: value}
                    if field == "last_message_path":
                        change = {"runs": [change]}
                    meta_path.write_text(json.dumps({**meta, **change}), encoding="utf-8")
                    with self.assertRaisesRegex(engine.CollabError, field):
                        engine.check_task(**self.task)
        meta_path.write_text(json.dumps({**meta, "runs": [{}]}), encoding="utf-8")
        with self.assertRaisesRegex(engine.CollabError, "last_message_path"):
            engine.check_task(**self.task)
        engine.build_complete_diff.assert_not_called()

    def test_symlink_gitfile_is_rejected_before_git_even_with_force(self) -> None:
        engine.start_task(repo=self.project, prompt="Fix", **self.task)
        git_file = self.task_dir / "worktree" / ".git"
        with patch.object(Path, "is_symlink", lambda path: path == git_file):
            with self.assertRaisesRegex(engine.CollabError, r"\.git"):
                engine.cleanup_task(force=True, **self.task)
        engine.run_git.assert_not_called()
        engine.remove_worktree_and_branch.assert_not_called()
