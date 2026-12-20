"""Resident role sessions must survive restarts without caching prompt text."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import DEFAULT, Mock, patch

from agent_workshop import roles
from agent_workshop.core import locking
from agent_workshop.core.paths import PathSecurityError
from agent_workshop.roles import session as role_session
from agent_workshop.cli import main as cli_main
from agent_workshop.roles import (
    RolesError,
    create_role,
    create_team,
    delete_role,
    delete_team,
    match_activation,
    record_lesson,
    route_session,
    update_role,
)
from agent_workshop.roles.session import activate_session, deactivate_session, get_active_session


class RoleSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = root / "project"
        self.state = root / "state"
        self.roots = {"project_root": self.project, "user_root": root / "user"}
        self.identity = {
            "client_id": "codex", "session_handle": "conv-01",
            "project_root": self.project, "state_dir": self.state,
        }
        create_role("review", role_md="Private role instructions", **self.roots)
        self.trusted = [str(self.project)]
        self.sessions = self.state / "sessions"

    def _route(self, **options):
        return route_session(**{
            **self.identity, **self.roots, "auto_activate": True,
            "trusted_projects": self.trusted, **options,
        })

    def test_user_workspace_boundaries_and_mandatory_gate(self) -> None:
        repo = self.project.parent / "repo"
        absolute = repo.as_posix()
        if os.name == "nt":
            absolute = absolute.upper()
        rule = {"mode": "auto_session", "when": "analysis", "file_globs": ["*.spec"]}
        for name, item in (("absolute", absolute), ("basename", "repo")):
            create_role(name, scope="user", activation={**rule, "workspaces": [item]}, **self.roots)
        for root, expected in (
            (None, []), (repo.with_name("repo2"), []), (repo, ["absolute", "basename"]),
            (repo / "child", ["absolute"]), (self.project / "repo", ["basename"]),
            (repo.with_name("REPO"), ["absolute", "basename"] if os.name == "nt" else []),
        ):
            with self.subTest(root=root):
                result = match_activation(
                    project_root=root, user_root=self.roots["user_root"],
                    paths=[r"cases\demo.spec"], query="ANALYSIS",
                )
                self.assertEqual([c["name"] for c in result["candidates"]], expected)
                for item in result["candidates"]:
                    self.assertEqual(item["matched_signals"], ["workspace", "file_glob", "when"])

    def test_project_subdirectory_and_root_workspace(self) -> None:
        rule = {"mode": "suggest", "workspaces": [r"sub\dir"], "when": "check",
                "workspace_trigger": True,
                "file_globs": ["*.md"]}
        update_role("review", activation=rule, **self.roots)
        for path in ("sub/dir", "sub/dir/file.md", r".\sub\dir\file.md"):
            hit = match_activation(paths=[path], **self.roots)["recommended"]
            self.assertEqual(hit["matched_workspaces"], ["sub/dir"])
        for path in ("sub", "sub/dir2/file.md", "other/sub/dir/file.md"):
            self.assertIsNone(match_activation(
                paths=[path], query="check", **self.roots,
            )["recommended"])
        create_team("all", members=["review"], **self.roots,
                    activation={"mode": "suggest", "workspaces": ["."], "workspace_trigger": True})
        result = match_activation(**self.roots)["recommended"]
        self.assertEqual((result["name"], result["matched_workspaces"]), ("all", ["."]))

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_project_root_auto_activation_requires_trust_and_loads_live_context(self) -> None:
        rule = {"mode": "auto_session", "workspaces": ["."], "workspace_trigger": True}
        create_role("local", role_md="Project instructions", activation=rule, **self.roots)
        preview = self._route(trusted_projects=[])
        self.assertFalse(preview["activated"])
        self.assertEqual(preview["recommended"]["downgraded_reason"], "untrusted_project")
        active = self._route()
        self.assertTrue(active["activated"])
        self.assertTrue(active["notice_banner"])
        self.assertEqual(active["name"], "local")
        self.assertIn("Project instructions", active["members_context"][0]["prompt"])
        self.assertEqual(self._route()["active_session"]["name"], "local")
        create_team("crew", members=["local"], activation=rule, **self.roots)
        team = self._route(session_handle="conv-02")
        self.assertTrue(team["activated"])
        self.assertEqual(team["name"], "crew")

    def test_globs_match_normalized_basenames_and_whole_relative_paths(self) -> None:
        rule = {"mode": "auto_session", "file_globs": [
            "*.spec", "Makefile", "docs/Framework/**", "src/**/test_*.py", "lib/*/unit?.[ch]",
        ]}
        update_role("review", activation=rule, **self.roots)
        hits = ["cases/demo.spec", "build/Makefile", "docs/Framework/a/b.md",
                "src/test_a.py", "src/a/b/test_b.py", "lib/mod/unit1.h"]
        misses = ["cases/demo.spec/foo", "prefix/docs/Framework/a.md", "lib/mod/more/unit1.c",
                  "src/test_a/file.py", "Makefile.txt"]
        case = "DOCS/framework/guide.md"
        (hits if os.name == "nt" else misses).append(case)
        paths = [path.replace("/", "\\") for path in hits + misses]
        candidate = match_activation(paths=paths, **self.roots)["recommended"]
        self.assertEqual(candidate["matched_files"], hits)
        self.assertEqual(candidate["matched_signals"], ["file_glob"])
        self.assertIsNone(match_activation(paths=misses, **self.roots)["recommended"])

    def test_invalid_route_paths_and_limit_are_rejected_before_discovery(self) -> None:
        for limit in (0, -1, 1.5, "5", True):
            with self.subTest(limit=limit), self.assertRaises(RolesError):
                match_activation(limit=limit, **self.roots)
        for item in ("", ".", "/root", r"C:\repo", "C:repo", "dir/a:b", "x/../y", r"..\x",
                     "\0", "//host/a", r"\\host\share", None):
            with self.subTest(item=item), self.assertRaises(RolesError):
                match_activation(paths=["safe", item], **self.roots)
        self.assertFalse(self.sessions.exists())

    def test_query_token_sets_and_priority_require_a_signal(self) -> None:
        create_role("priority", activation={"mode": "auto_session", "priority": 1000}, **self.roots)
        rule = {"mode": "auto_session", "when": "网格质量 Review Ab12 x"}
        update_role("review", activation=rule, **self.roots)
        for query in ("", "  ", "x", "reviews", "无关", "检查网格"):
            self.assertEqual(match_activation(query=query, **self.roots),
                             {"recommended": None, "candidates": []})
        for query, score in (("检查网格质量", 1), ("网格质量", 1), ("REVIEW review ab12", 2)):
            hit = match_activation(query=query, **self.roots)["recommended"]
            self.assertEqual(hit["score"]["query_score"], score)
            self.assertEqual(hit["matched_signals"], ["when"])
        self.assertEqual(self._route(), {
            "active": False, "active_sticky": False, "activated": False, "suppressed": False,
            "notice_banner": "", "recommended": None, "candidates": [],
            "route_summary": "路由已调用｜候选 无｜未激活", "auto_activation_enabled": False,
        })
        self.assertFalse(list(self.sessions.glob("*.json")))

    def test_project_explicit_shadows_user_for_roles_and_teams_separately(self) -> None:
        rule = {"mode": "auto_session", "when": "review"}
        create_role("review", scope="user", activation=rule, **self.roots)
        create_team("review", members=["review"], scope="user", activation=rule, **self.roots)
        result = match_activation(query="review", **self.roots)
        self.assertEqual([c["target_type"] for c in result["candidates"]], ["team"])
        create_team("review", members=["review"], **self.roots)
        self.assertEqual(self._route(query="review")["candidates"], [])

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_exact_trust_for_project_and_shadowed_user_team_members(self) -> None:
        rule = {"mode": "auto_session", "keywords": ["check"]}
        create_role("review", scope="user", **self.roots)
        update_role("review", activation=rule, **self.roots)
        create_team("panel", members=["review"], scope="user", activation=rule, **self.roots)
        create_team("local", members=["review"], activation={**rule, "priority": -1}, **self.roots)
        for trusted in ([], [str(self.project.parent)], [str(self.project / "child")]):
            result = self._route(query="check", trusted_projects=trusted)
            self.assertFalse(result["active"])
            self.assertEqual([c["downgraded_reason"] for c in result["candidates"]], [
                "untrusted_project_member", "untrusted_project", "untrusted_project",
            ])
            for candidate in result["candidates"]:
                self.assertEqual(candidate["configured_mode"], "auto_session")
                self.assertEqual(candidate["effective_mode"], "suggest")
        self.assertFalse(list(self.sessions.glob("*.json")))
        trusted = self.project.as_posix()
        if os.name == "nt":
            trusted = trusted.upper()
        result = self._route(query="check", trusted_projects=[trusted])
        self.assertTrue(result["activated"])
        self.assertFalse(result["recommended"]["ambiguous_tie"])
        self.assertEqual(result["notice_banner"], "[已自动激活：编队 panel｜回复“退出该小队”可关闭]")
        self.assertEqual(result["members_context"][0]["scope"], "project")
        self.assertTrue(all(c["effective_mode"] == "auto_session" for c in result["candidates"]))

    def test_unrelated_ties_precede_limit_and_block_auto_activation(self) -> None:
        rule = {"mode": "auto_session", "when": "inspect"}
        for name in ("bravo", "alpha"):
            create_role(name, scope="user", activation=rule, **self.roots)
        single = match_activation(limit=1, query="inspect", **self.roots)
        self.assertEqual(len(single["candidates"]), 1)
        self.assertEqual(single["recommended"]["name"], "alpha")
        self.assertTrue(single["recommended"]["ambiguous_tie"])
        self.assertEqual(single["recommended"]["effective_mode"], "suggest")
        self.assertFalse(self._route(query="inspect")["activated"])
        create_team("other", members=["review"], activation=rule, **self.roots)
        result = self._route(query="inspect")
        self.assertEqual(result["recommended"]["name"], "other")
        self.assertTrue(result["recommended"]["ambiguous_tie"])
        self.assertFalse(result["active"])
        self.assertFalse(list(self.sessions.glob("*.json")))

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_first_suggestion_never_falls_through_to_a_lower_auto_match(self) -> None:
        create_role("workspace", activation={"mode": "suggest", "workspaces": ["docs"],
                                             "keywords": ["inspect", "docs"],
                                             "priority": -100}, **self.roots)
        rule = {"mode": "auto_session", "keywords": ["inspect"]}
        create_role("query", activation={**rule, "priority": 1000}, **self.roots)
        create_role("file", activation={**rule, "file_globs": ["*.md"]}, **self.roots)
        result = self._route(paths=["docs/page.md"], query="inspect docs")
        self.assertEqual([c["name"] for c in result["candidates"]], ["workspace", "file", "query"])
        self.assertEqual(result["recommended"]["effective_mode"], "suggest")
        self.assertEqual(result["candidates"][1]["effective_mode"], "auto_session")
        self.assertFalse(result["active"])
        self.assertFalse(list(self.sessions.glob("*.json")))

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_query_score_precedes_team_rank_and_only_literal_true_activates(self) -> None:
        rule = {"mode": "auto_session", "when": "check", "keywords": ["check"]}
        for name, when in (("alpha", "check docs"), ("beta", "check docs files")):
            create_role(name, scope="user", activation={**rule, "when": when}, **self.roots)
        create_team("crew", members=["alpha"], scope="user", activation=rule, **self.roots)
        options = {"query": "check docs files", "trusted_projects": []}
        ranked = self._route(auto_activate=1, **options)
        self.assertEqual([c["name"] for c in ranked["candidates"]], ["beta", "alpha", "crew"])
        self.assertFalse(ranked["activated"])
        self.assertFalse(ranked["recommended"]["ambiguous_tie"])
        self.assertTrue(self._route(**options)["activated"])

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_project_member_appearing_after_matching_cannot_inherit_user_team_trust(self) -> None:
        create_role("writer", scope="user", **self.roots)
        create_team("crew", members=["writer"], scope="user", **self.roots,
                    activation={"mode": "auto_session", "keywords": ["write"]})

        def publish_project_member(*args, **kwargs):
            roles.check_session_activation(*args, **kwargs)
            create_role("writer", **self.roots)

        with patch("agent_workshop.roles.session.check_session_activation", publish_project_member):
            with self.assertRaisesRegex(RolesError, "member scope changed"):
                self._route(query="write", trusted_projects=[], include_context=False)
        self.assertFalse(list(self.sessions.glob("*.json")))

    def test_invalid_identity_or_target_never_selects_a_default_session(self) -> None:
        for field in ("client_id", "session_handle"):
            for value in (None, "", "  ", "a\n", "\tb", "a\0b", "a\x7f", "a\x85", "../x", r"..\x"):
                with self.subTest(field=field, value=value):
                    identity = {**self.identity, field: value}
                    with self.assertRaises(RolesError):
                        activate_session("role", "review", **identity)
                    with self.assertRaises(RolesError):
                        get_active_session(**identity)
                    with self.assertRaises(RolesError):
                        deactivate_session(**identity)
                    with self.assertRaises(RolesError):
                        route_session(**identity)
        with self.assertRaises(RolesError):
            activate_session("unknown", "review", **self.identity)
        self.assertFalse(list(self.state.glob("sessions/*.json")))

    def test_each_identity_dimension_is_isolated_and_deactivation_is_idempotent(self) -> None:
        other = self.project.parent / "other"
        create_role("review", project_root=other)
        variants = [
            {**self.identity, "client_id": "antigravity"},
            {**self.identity, "session_handle": "conv-02"},
            {**self.identity, "project_root": other},
        ]
        active = activate_session("role", "review", **self.identity)
        canonical = os.path.normcase(str(self.project.resolve()))
        key = hashlib.sha256(f"codex\0{canonical}\0conv-01".encode()).hexdigest()[:24]
        self.assertEqual(active["session_key"], key)
        self.assertEqual(active["members"], ["review"])
        alias = {**self.identity, "project_root": other / ".." / "project"}
        self.assertEqual(get_active_session(**alias)["session_key"], key)
        for identity in variants:
            self.assertIsNone(get_active_session(**identity))
            activate_session("role", "review", **identity)
        self.assertEqual(len(list(self.state.glob("sessions/*.json"))), 4)
        self.assertEqual(deactivate_session(**alias), {
            "active": False, "deactivated": True, "session_key": key,
        })
        self.assertFalse(deactivate_session(**self.identity)["deactivated"])
        self.assertIsNone(get_active_session(**self.identity))
        for identity in variants:
            self.assertTrue(get_active_session(**identity)["active"])

    def test_team_stores_only_references_and_rebuilds_context_after_learning(self) -> None:
        create_role("writer", **self.roots)
        create_team("panel", members=["writer", "review"], team_md="Team notes", **self.roots)
        lesson = {**self.roots, "state_dir": self.state}
        record_lesson("review", trigger="Drawings", rule="Check scale", reason="Accuracy",
                      tier="topic", tags=["draft"], **lesson)
        result = activate_session("team", "panel", **self.identity, tags=["draft"])
        self.assertTrue(result["active"])
        self.assertEqual(result["team_md"], "Team notes")
        self.assertEqual(result["members"], ["writer", "review"])
        self.assertEqual(result["members_context"][1]["lesson_ids"], ["L001"])
        path = self.state / "sessions" / f"{result['session_key']}.json"
        raw = path.read_text(encoding="utf-8")
        saved = json.loads(raw)
        self.assertEqual(set(saved), {
            "session_key", "client_id", "project_root", "session_handle", "target_type",
            "name", "scope", "members", "activated_at", "updated_at",
        })
        self.assertEqual(Path(saved["project_root"]), self.project.resolve())
        self.assertEqual(saved["members"], result["members"])
        self.assertEqual((saved["target_type"], saved["name"], saved["scope"]),
                         ("team", "panel", "project"))
        for content in ("Private role instructions", "Team notes", "Check scale", "prompt"):
            self.assertNotIn(content, raw)
        self.assertEqual(get_active_session(include_context=False, **self.identity),
                         {"active": True, **saved})

        record_lesson("review", trigger="Units", rule="Use MPa", reason="Consistency", **lesson)
        refreshed = get_active_session(**self.identity)
        self.assertEqual(refreshed["members_context"][1]["lesson_ids"], ["L002"])
        self.assertIn("Use MPa", refreshed["members_context"][1]["prompt"])
        queried = get_active_session(query="Drawings", **self.identity)
        self.assertEqual(queried["members_context"][1]["lesson_ids"], ["L002", "L001"])
        self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_exit_retries_when_a_windows_reference_reader_holds_the_file(self) -> None:
        active = activate_session("role", "review", **self.identity)
        path = self.sessions / (active["session_key"] + ".json")
        busy = PermissionError("sharing violation")
        busy.winerror = 32

        def simulate_windows_reader(remove):
            # Keep file locking native to the test platform.
            with patch.object(locking, "os", wraps=os) as win_os:
                win_os.name = "nt"
                operation = Mock(wraps=remove, side_effect=[busy, DEFAULT])
                locking.retry_windows_sharing_error(operation)
                self.assertEqual(operation.call_count, 2)

        with (
            patch("agent_workshop.roles.session.retry_windows_sharing_error", simulate_windows_reader),
            patch.object(locking.time, "sleep") as sleep,
        ):
            self.assertTrue(deactivate_session(**self.identity)["deactivated"])
            sleep.assert_called_once_with(0.05)
        self.assertFalse(path.exists())
        self.assertIsNone(get_active_session(include_context=False, **self.identity))
        self.assertTrue(path.with_suffix(".suppressed").is_file())

    def test_metadata_snapshot_skips_writer_lock_and_definition_reads(self) -> None:
        create_team("panel", members=["review"], **self.roots)
        active = activate_session("team", "panel", **self.identity)
        path = self.sessions / (active["session_key"] + ".json")
        original = path.read_bytes()
        with patch("agent_workshop.roles.session.FileLock", side_effect=AssertionError("lock")), \
             patch("agent_workshop.roles.session._resolve_target", side_effect=AssertionError("load")):
            status = get_active_session(include_context=False, query="unused", **self.identity)
        self.assertEqual(status, {"active": True, **json.loads(original)})
        self.assertEqual(path.read_bytes(), original)
        path.write_text(json.dumps({**json.loads(original), "client_id": "other"}), encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "mismatched"):
            get_active_session(include_context=False, **self.identity)
        path.unlink()
        self.assertIsNone(get_active_session(include_context=False, **self.identity))

    def test_windows_snapshot_discards_transient_resolution_and_revalidates(self) -> None:
        active = activate_session("role", "review", **self.identity)
        paths = role_session._session_paths(self.state, active["session_key"])
        transient = RolesError("pending delete")
        transient.__cause__ = PathSecurityError("path changed during resolution")
        with (
            patch.object(role_session, "os", wraps=os) as platform,
            patch.object(role_session, "_session_paths") as resolve,
            patch.object(role_session, "_resolve_target", side_effect=AssertionError("definition read")),
        ):
            platform.name = "nt"
            resolve.side_effect = [transient, paths]
            ref = get_active_session(include_context=False, **self.identity)
            self.assertEqual(ref, {"active": True, **json.loads(paths[0].read_bytes())})
            self.assertEqual(resolve.call_count, 2)
            resolve.side_effect = transient
            with self.assertRaises(RolesError):
                get_active_session(include_context=False, **self.identity)

    def test_reference_is_not_a_cached_prompt_or_a_fallback_for_a_missing_definition(self) -> None:
        create_role("writer", role_md="Original", **self.roots)
        create_team("panel", members=["review"], team_md="First charter", **self.roots)
        receipt = activate_session("team", "panel", **self.identity)
        roles.update_team("panel", members=["writer", "review"], team_md="Revised charter", **self.roots)
        update_role("writer", role_md="Current", **self.roots)
        reference = get_active_session(include_context=False, **self.identity)
        self.assertEqual(reference["members"], receipt["members"])
        self.assertNotIn("team_md", reference)
        self.assertNotIn("members_context", reference)
        full = get_active_session(**self.identity)
        self.assertEqual(full["members"], ["writer", "review"])
        self.assertEqual(full["team_md"], "Revised charter")
        self.assertIn("Current", full["members_context"][0]["prompt"])
        self.assertIsNone(get_active_session(**{**self.identity, "client_id": "antigravity"},
                                              include_context=False))
        delete_team("panel", scope="project", **self.roots)
        self.assertEqual(get_active_session(include_context=False, **self.identity), reference)
        with self.assertRaises(RolesError):
            get_active_session(include_context=True, **self.identity)
        deactivate_session(**self.identity)
        self.assertIsNone(get_active_session(include_context=False, **self.identity))

    def test_restart_uses_project_config_and_public_session_exports(self) -> None:
        (self.project / ".agent-workshop.toml").write_text(
            f"state_dir = {json.dumps(str(self.state))}\n", encoding="utf-8",
        )
        identity = {key: value for key, value in self.identity.items() if key != "state_dir"}
        with patch.dict(os.environ, {"AGENT_WORKSHOP_STATE_DIR": ""}):
            active = roles.activate_session("role", "review", **identity)
            self.assertTrue((self.state / "sessions" / f"{active['session_key']}.json").is_file())
            result = subprocess.run(
                [sys.executable, "-B", "-m", "agent_workshop", "role", "active", "--json",
                 "--project", str(self.project), "--client", "codex", "--session", "conv-01"],
                capture_output=True, encoding="utf-8", timeout=15,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), active)
            self.assertTrue(roles.deactivate_session(**identity)["deactivated"])
            self.assertIsNone(roles.get_active_session(**identity))

    def test_deleted_target_cannot_fall_back_to_a_shadowed_definition(self) -> None:
        create_role("review", scope="user", **self.roots)
        identity = {**self.identity, "user_root": self.roots["user_root"]}
        activate_session("role", "review", **identity)
        delete_role("review", scope="project", **self.roots)
        with self.assertRaisesRegex(RolesError, "Unknown role"):
            get_active_session(**identity)
        create_team("panel", members=["review"], **self.roots)
        activate_session("team", "panel", **identity)
        delete_team("panel", scope="project", **self.roots)
        with self.assertRaisesRegex(RolesError, "Unknown team"):
            get_active_session(**identity)

    def test_failed_replacement_and_corrupt_state_do_not_return_another_session(self) -> None:
        active = activate_session("role", "review", **self.identity)
        create_team("broken", members=["missing"], **self.roots)
        with self.assertRaises(RolesError):
            activate_session("team", "broken", **self.identity, user_root=self.roots["user_root"])
        self.assertEqual(get_active_session(**self.identity), active)
        path = self.state / "sessions" / f"{active['session_key']}.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        for content in ("{", "[]", json.dumps({**saved, "client_id": "other"})):
            path.write_text(content, encoding="utf-8")
            with self.assertRaises(RolesError):
                get_active_session(**self.identity)

    def test_linked_state_sessions_lock_and_json_are_rejected(self) -> None:
        external = self.project.parent / "external"
        external.mkdir()
        key = deactivate_session(**self.identity)["session_key"]
        paths = ("", "sessions", f"sessions/{key}.lock", f"sessions/{key}.json",
                 f"sessions/{key}.suppressed")
        for index, name in enumerate(paths):
            state = self.state / f"case-{index}"
            link = state / name
            with self.subTest(link=link):
                link.parent.mkdir(parents=True, exist_ok=True)
                try:
                    link.symlink_to(external, target_is_directory=True)
                except OSError as exc:
                    if os.name != "nt" or exc.winerror != 1314:
                        raise
                    import _winapi
                    _winapi.CreateJunction(str(external), str(link))
                identity = {**self.identity, "state_dir": state}
                with self.assertRaises(RolesError):
                    activate_session("role", "review", **identity)
                with self.assertRaises(RolesError):
                    get_active_session(**identity)
                with self.assertRaises(RolesError):
                    get_active_session(**identity, include_context=False)
                with self.assertRaises(RolesError):
                    deactivate_session(**identity)
                with self.assertRaises(RolesError):
                    route_session(**identity, auto_activate=True)
                self.assertEqual(list(external.iterdir()), [])

    def test_sticky_route_refreshes_but_never_replaces_or_repairs_an_active_target(self) -> None:
        rule = {"mode": "auto_session", "when": "write"}
        create_role("writer", activation=rule, **self.roots)
        create_role("review", scope="user", **self.roots)
        active = activate_session("role", "review", **self.identity)
        path = self.sessions / f"{active['session_key']}.json"
        before = path.read_bytes()
        update_role("review", role_md="Refreshed instructions", **self.roots)
        result = self._route(query="write")
        self.assertTrue(result["active"] and result["active_sticky"])
        self.assertFalse(result["activated"] or result["suppressed"])
        self.assertEqual(result["notice_banner"], "")
        self.assertEqual(result["recommended"]["name"], "writer")
        self.assertEqual(result["active_session"]["name"], "review")
        prompt = result["active_session"]["members_context"][0]["prompt"]
        self.assertIn("Refreshed instructions", prompt)
        self.assertNotIn("members_context", self._route(include_context=False)["active_session"])
        with self.assertRaisesRegex(RolesError, "custom_pattern_0"):
            self._route(extra_patterns=["Refreshed"])
        self.assertEqual(path.read_bytes(), before)
        path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "Invalid session"):
            self._route(query="write")
        path.write_bytes(before)
        manifest = self.project / ".agent-workshop/roles/review/role.toml"
        original = manifest.read_bytes()
        manifest.write_text("invalid =", encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "Invalid TOML"):
            self._route(query="write")
        manifest.write_bytes(original)
        delete_role("review", scope="project", **self.roots)
        with self.assertRaisesRegex(RolesError, "Unknown role"):
            self._route(query="write")
        self.assertEqual(path.read_bytes(), before)

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_concurrent_routes_activate_exactly_once_and_persist_only_the_winner(self) -> None:
        for name in ("alpha", "beta"):
            create_role(name, activation={"mode": "auto_session", "keywords": [name]}, **self.roots)
        ready = Barrier(2, timeout=5)

        def route(query):
            ready.wait()
            return self._route(query=query)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(route, name) for name in ("alpha", "beta")]
            results = [future.result(timeout=5) for future in futures]
        winner, sticky = sorted(results, key=lambda item: item["active_sticky"])
        self.assertEqual([winner["activated"], sticky["activated"]], [True, False])
        self.assertEqual([winner["active_sticky"], sticky["active_sticky"]], [False, True])
        self.assertEqual(sticky["active_session"]["name"], winner["name"])
        self.assertNotEqual(sticky["recommended"]["name"], winner["name"])
        self.assertEqual(winner["notice_banner"], f"[已自动激活：专员 {winner['name']}｜回复“退出专员”可关闭]")
        (path,) = self.sessions.glob("*.json")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(saved), {
            "session_key", "client_id", "project_root", "session_handle", "target_type",
            "name", "scope", "members", "activated_at", "updated_at",
        })
        self.assertEqual(saved["name"], winner["name"])
        self.assertEqual(sticky["active_session"], {
            "active": True, **saved, "members_context": winner["members_context"],
        })

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_suppression_is_scoped_idempotent_and_cleared_by_activation(self) -> None:
        key = deactivate_session(**self.identity)["session_key"]
        self.assertFalse(self.sessions.exists())
        rule = {"mode": "auto_session", "keywords": ["check"]}
        create_role("checker", scope="user", activation=rule, **self.roots)
        self.assertTrue(self._route(query="check", trusted_projects=[])["activated"])
        marker = self.sessions / f"{key}.suppressed"
        for explicit in (True, False):
            self.assertTrue(deactivate_session(**self.identity)["deactivated"])
            self.assertFalse(deactivate_session(**self.identity)["deactivated"])
            saved = json.loads(marker.read_text(encoding="utf-8"))
            self.assertTrue(saved.pop("deactivated_at"))
            self.assertEqual(saved, {"target_type": "role", "name": "checker", "scope": "user"})
            result = self._route(query="check")
            self.assertTrue(result["suppressed"])
            self.assertFalse(result["active"] or result["activated"] or result["active_sticky"])
            self.assertEqual(result["notice_banner"], "")
            self.assertEqual(result["recommended"]["name"], "checker")
            self.assertFalse(list(self.sessions.glob("*.json")))
            if explicit:
                activate_session(
                    "role", "checker", user_root=self.roots["user_root"], **self.identity,
                )
            else:
                # The newly visible project definition has a different scope.
                create_role("checker", activation=rule, **self.roots)
                self.assertTrue(self._route(query="check")["activated"])
            self.assertEqual(marker.exists(), not explicit)

    def test_corrupt_session_can_be_removed_and_invalid_suppression_fails_closed(self) -> None:
        active = activate_session("role", "review", **self.identity)
        path = self.sessions / f"{active['session_key']}.json"
        path.write_text("{", encoding="utf-8")
        self.assertTrue(deactivate_session(**self.identity)["deactivated"])
        self.assertFalse(path.exists())
        marker = path.with_suffix(".suppressed")
        self.assertFalse(marker.exists())
        update_role("review", activation={"mode": "auto_session", "when": "check"}, **self.roots)
        for raw in ("{", "[]", "{}"):
            marker.write_text(raw, encoding="utf-8")
            with self.assertRaisesRegex(RolesError, "Invalid suppression"):
                self._route(query="check")
            self.assertFalse(path.exists())

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_secret_guard_and_invalid_team_block_before_write_even_without_context(self) -> None:
        rule = {"mode": "auto_session", "file_globs": ["*.spec"],
                "workspaces": ["."], "workspace_trigger": True}
        update_role("review", activation=rule, **self.roots)
        for pattern in ("Private role", "sensitive-[0-9]+", "已自动激活", r"^codex$"):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(
                RolesError, "custom_pattern_0",
            ):
                self._route(paths=["sensitive-123.spec"], include_context=False,
                            extra_patterns=[pattern])
            self.assertFalse(list(self.sessions.glob("*.json")))
        create_team("broken", members=["missing"], activation={**rule, "priority": 1}, **self.roots)
        with self.assertRaisesRegex(RolesError, "Unknown role"):
            self._route(paths=["test.spec"], include_context=False)
        self.assertFalse(list(self.sessions.glob("*.json")))

    @patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True)
    def test_context_changed_after_precheck_is_scanned_again_before_persisting(self) -> None:
        update_role("review", activation={"mode": "auto_session", "keywords": ["check"]}, **self.roots)

        def change_context(*args, **kwargs):
            roles.check_session_activation(*args, **kwargs)
            update_role("review", role_md="blocked-485", **self.roots)

        with patch("agent_workshop.roles.session.check_session_activation", change_context):
            with self.assertRaisesRegex(RolesError, "custom_pattern_0"):
                self._route(query="check", extra_patterns=["blocked-[0-9]+"], include_context=False)
        self.assertFalse(list(self.sessions.glob("*.json")))

    def test_route_cli_json_preview_activation_and_failures(self) -> None:
        rule = {"mode": "auto_session", "file_globs": ["*.spec"], "when": "check",
                "keywords": ["check"]}
        update_role("review", activation=rule, **self.roots)
        config = self.project.parent / "user.toml"
        config.write_text(
            f"[roles]\ntrusted_auto_activation_projects = {json.dumps(self.trusted)}\n",
            encoding="utf-8",
        )

        def run(*options, error=False):
            args = [
                "role", "route", "--json", "--project", str(self.project), "--config", str(config),
                "--user-dir", str(self.roots["user_root"]), "--state-dir", str(self.state),
                "--client", "codex", "--session", "conv-01", "--tag", "first", "--tag", "second",
                "--query", "check", "--path", "other.txt", "--path", "cases/demo.spec", *options,
            ]
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = cli_main(args)
            self.assertEqual(code, int(error), stdout.getvalue())
            return json.loads(stdout.getvalue())

        preview = run()
        self.assertFalse(preview["activated"])
        self.assertEqual(preview["recommended"]["matched_signals"], ["file_glob", "when", "keywords"])
        self.assertFalse(run("--auto-activate")["activated"])
        self.assertIn("Invalid path", run("--path", "../x", error=True)["error"])
        project_config = self.project / ".agent-workshop.toml"
        project_config.write_text('[secret_guard]\nextra_patterns = ["Private role"]\n',
                                  encoding="utf-8")
        with patch("agent_workshop.roles.session.AUTO_ACTIVATION_ENABLED", True):
            self.assertIn("custom_pattern_0", run("--auto-activate", error=True)["error"])
            self.assertFalse(list(self.sessions.glob("*.json")))
            project_config.write_text("", encoding="utf-8")
            active = run("--auto-activate", "--no-context")
        self.assertTrue(active["activated"])
        self.assertNotIn("members_context", active)
        self.assertIn("members_context", run()["active_session"])
