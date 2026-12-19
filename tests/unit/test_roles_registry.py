"""Tests for role and team discovery, schemas, templates, and CLI registration."""

import argparse
import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_workshop import roles
from agent_workshop.core.config import tomllib
from agent_workshop.core.locking import atomic_write_text
from agent_workshop.roles import (
    ALLOWED_ACTIVATION_MODES,
    ActivationSpec,
    RolesError,
    create_role,
    create_team,
    delete_role,
    delete_team,
    list_role_templates,
    list_team_templates,
    list_roles,
    list_teams,
    load_role,
    load_team,
    parse_activation,
    registry,
    render_role_prompt,
    update_role,
    update_team,
)
from agent_workshop.roles.cli_cmd import register_role_subcommands, register_team_subcommands


class RolesRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.user = self.root / "user"
        self.project = self.root / "project"
        self.roots = {"user_root": self.user, "project_root": self.project}

    def test_public_definition_helpers(self) -> None:
        self.assertLessEqual({
            "LessonEntry", "build_role_context", "list_lessons", "parse_lessons_document",
            "recall_lessons", "serialize_lessons_document",
        }, set(roles.__all__))
        self.assertLessEqual({
            "is_valid_definition_name", "resolve_managed_path", "resolve_scope_root",
            "role_to_dict", "team_to_dict", "require_clean_text",
            "ALLOWED_ACTIVATION_MODES", "ActivationSpec", "parse_activation",
        }, set(roles.__all__))
        self.assertTrue(roles.is_valid_definition_name("example-role_2"))
        for name in (None, 3, "", "Uppercase", "../outside", "a" * 65):
            with self.subTest(name=name):
                self.assertFalse(roles.is_valid_definition_name(name))
        root = roles.resolve_scope_root("project", project_root=self.project)
        self.assertEqual(root, self.project.resolve() / ".agent-workshop")
        self.assertEqual(roles.resolve_scope_root("user", user_root=self.user), self.user.resolve())
        self.assertEqual(roles.resolve_managed_path(root, root / "roles"), root / "roles")
        with self.assertRaises(RolesError):
            roles.resolve_managed_path(root, self.user)

        create_role("editor", **self.roots)
        create_team("crew", members=["editor"], **self.roots)
        role = load_role("editor", **self.roots)
        team = load_team("crew", **self.roots)
        self.assertEqual(roles.role_to_dict(role)["role_md"], role.role_md)
        self.assertEqual(roles.team_to_dict(team)["members"], ["editor"])

        roles.require_clean_text("Ordinary text", "example")
        with self.assertRaisesRegex(RolesError, "custom_pattern_0") as caught:
            roles.require_clean_text("fixture-436", "example", (r"fixture-[0-9]+",))
        self.assertNotIn("fixture-436", str(caught.exception))

    def test_activation_defaults_valid_paths_globs_and_boundaries(self) -> None:
        self.assertEqual(ALLOWED_ACTIVATION_MODES, {"auto_session", "suggest", "explicit"})
        for value in ({}, {"mode": "explicit"}, ActivationSpec(),
                      {"mode": "explicit", "when": "  ", "workspaces": [],
                       "file_globs": [], "priority": 0}):
            self.assertEqual(parse_activation(value, scope="project"), ActivationSpec())
        project = parse_activation({
            "mode": "auto_session", "when": "  " + "查" * 300 + "  ", "priority": 1000,
            "workspaces": [" docs ", r".\src\lib"],
            "file_globs": [r".\src\**\file-?[a-z][!0-9].py", "docs/[[]name[]].*"],
        }, scope="project")
        self.assertEqual(project, ActivationSpec(
            "auto_session", "查" * 300, ("docs", "src/lib"),
            ("src/**/file-?[a-z][!0-9].py", "docs/[[]name[]].*"), 1000,
        ))
        self.assertEqual(parse_activation(project, scope="project"), project)
        user = ActivationSpec("suggest", workspaces=("my repo", str(self.project)), priority=-1000)
        self.assertEqual(parse_activation(user, scope="user"), user)
        with self.assertRaises(RolesError):
            parse_activation(user, scope="project")

    def test_activation_rejects_invalid_fields_and_explicit_conditions(self) -> None:
        for value in (
            None, True, [], "auto_session", {"unknown": True}, {"mode": "always"},
            {"mode": []}, {"mode": None}, {"mode": " suggest "},
            {"mode": "suggest", "workspaces": "docs"}, {"mode": "suggest", "file_globs": {}},
            {"mode": "suggest", "workspaces": None}, {"mode": "suggest", "file_globs": [3]},
            {"mode": "explicit", "when": "test"}, {"mode": "explicit", "workspaces": ["src"]},
            {"mode": "explicit", "file_globs": ["*"]}, {"mode": "explicit", "priority": -1},
            {"when": "implicit"}, ActivationSpec("suggest", priority=True),
            ActivationSpec("explicit", when="retained"),
        ):
            with self.subTest(value=value), self.assertRaises(RolesError):
                parse_activation(value, scope="project")
        for priority in (True, False, 0.0, "1", None, -1001, 1001):
            with self.subTest(priority=priority), self.assertRaisesRegex(RolesError, "priority"):
                parse_activation({"mode": "suggest", "priority": priority}, scope="user")
        for when in (None, 0, "x" * 301, "a\rb", "a\n", "\tfoo", "\x00", "\x1f", "\x7f",
                     "x<!--", "-->x", "text---more"):
            with self.subTest(when=when), self.assertRaisesRegex(RolesError, "when"):
                parse_activation({"mode": "suggest", "when": when}, scope="project")
        with self.assertRaises(RolesError):
            parse_activation({}, scope="other")

    def test_activation_rejects_unsafe_workspaces_and_invalid_globs(self) -> None:
        unsafe = (
            "", "   ", None, "nul\x00", "..", r".\..", "../x", r"src\..\x", "C:", "C:foo",
            r"\\server\share\repo", "//host/share/repo", r"\\?\C:\repo", r"\\.\C:\repo",
            str(self.root) + "/../repo",
        )
        absolute = (str(self.project), r"C:\repo", "C:/repo", "/repo", r"\root", "x:y")
        for scope, field, cases in (
            ("user", "workspaces", unsafe + (".", "parent/child", r"parent\child", "a:b")),
            ("project", "workspaces", unsafe + absolute),
            ("project", "file_globs", unsafe + absolute + (".", "[", "x[ab", "[]", "[!]", "[z-a]")),
            ("user", "file_globs", unsafe + absolute + (".", "*.py[", "src/[a/b]", "foo:bar")),
        ):
            for item in cases:
                with self.subTest(scope=scope, field=field, item=item), self.assertRaises(
                    RolesError
                ):
                    parse_activation({"mode": "suggest", field: [item]}, scope=scope)

    def test_project_root_workspace_round_trip(self) -> None:
        rule = {"mode": "auto_session", "workspaces": ["."]}
        create_role("reader", activation=rule, **self.roots)
        create_team("crew", members=["reader"], **self.roots)
        self.assertEqual(load_role("reader", **self.roots).activation.workspaces, (".",))
        for update, load, name in ((update_role, load_role, "reader"), (update_team, load_team, "crew")):
            update(name, activation={**rule, "workspaces": [" . "]}, **self.roots)
            for item in ("..", r".\..", str(self.project)):
                with self.subTest(item=item, name=name), self.assertRaises(RolesError):
                    update(name, activation={**rule, "workspaces": [item]}, **self.roots)
            self.assertEqual(load(name, **self.roots).activation, ActivationSpec("auto_session", workspaces=(".",)))

    def test_activation_round_trip_clean_reset_and_lightweight_indexes(self) -> None:
        rule = {
            "mode": "auto_session", "when": "Check docs", "priority": -2,
            "workspaces": ["docs"], "file_globs": ["**/*.md"],
        }
        default = {
            "mode": "explicit", "when": "", "workspaces": [], "file_globs": [], "priority": 0,
        }
        role = create_role("writer", knowledge=[{"name": "doc", "path": "docs", "summary": "Docs"}],
                           activation=rule, **self.roots)
        team = create_team("crew", from_template="delivery-squad",
                           activation=parse_activation(rule, scope="project"), **self.roots)
        self.assertEqual(set(role), {"name", "description", "default_sandbox", "scope", "path"})
        self.assertEqual(set(team), {"name", "description", "kind", "members", "scope", "path"})
        for entry, kind, listing, load, update, serialize, edits in (
            (role, "role", list_roles, load_role, update_role, roles.role_to_dict,
             {"model": "new"}),
            (team, "team", list_teams, load_team, update_team, roles.team_to_dict,
             {"sandbox": "read-only"}),
        ):
            with self.subTest(kind=kind):
                name = entry["name"]
                manifest = Path(entry["path"]) / f"{kind}.toml"
                self.assertEqual(listing(**self.roots), [entry])
                settings = listing(include_shadowed=True, **self.roots)[0]
                self.assertEqual(settings["activation"], rule)
                self.assertEqual(serialize(load(name, **self.roots))["activation"], rule)
                updated = update(name, **edits, **self.roots)
                self.assertEqual(updated["activation"], rule)
                parsed = tomllib.loads(manifest.read_text(encoding="utf-8"))
                self.assertEqual(parsed["activation"], rule)
                self.assertLessEqual(edits.items(), parsed.items())
                for clear in ({"mode": "explicit"}, None, ActivationSpec()):
                    changed = update(name, activation={"mode": "suggest"}, **self.roots)
                    self.assertEqual(changed["activation"], {**default, "mode": "suggest"})
                    self.assertEqual(load(name, **self.roots).activation, ActivationSpec("suggest"))
                    cleared = update(name, activation=clear, **self.roots)
                    self.assertEqual(cleared["activation"], default)
                    self.assertEqual(load(name, **self.roots).activation, ActivationSpec())
                    parsed = tomllib.loads(manifest.read_text(encoding="utf-8"))
                    self.assertNotIn("activation", parsed)
                with manifest.open("a", encoding="utf-8") as stream:
                    stream.write('\n[activation]\nmode = "suggest"\nwrong = true\n')
                with self.assertRaisesRegex(RolesError, "activation"):
                    load(name, **self.roots)

    def test_activation_secret_and_validation_failures_precede_writes(self) -> None:
        patterns = [r"^guarded-\d+$"]
        rule = {"mode": "suggest", "when": "guarded-234"}
        for kind, create, update, options, doc in (
            ("role", create_role, update_role, {}, "PLAYBOOK.md"),
            ("team", create_team, update_team, {"members": ["reader"]}, "TEAM.md"),
        ):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(RolesError, "custom_pattern_0"):
                    create("blocked", activation=rule, extra_patterns=patterns,
                           **options, **self.roots)
                path = Path(create("reader", **options, **self.roots)["path"])
                self.assertFalse((path.parent / "blocked").exists())
                manifest = path / f"{kind}.toml"
                before = manifest.read_bytes()
                with self.assertRaisesRegex(RolesError, "custom_pattern_0"):
                    update("reader", description="guarded-123", activation={"mode": "suggest"},
                           extra_patterns=patterns, **self.roots)
                self.assertEqual(manifest.read_bytes(), before)
                for value in (rule, {"mode": "explicit", "priority": 7}, {"mode": "bad"}):
                    with self.assertRaises(RolesError):
                        update("reader", description="Edited", activation=value,
                               extra_patterns=patterns, **self.roots)
                    self.assertEqual(manifest.read_bytes(), before)
                (path / doc).write_text("guarded-777", encoding="utf-8")
                with self.assertRaisesRegex(RolesError, "custom_pattern_0"):
                    update("reader", activation={"mode": "suggest"},
                           extra_patterns=patterns, **self.roots)
                self.assertEqual(manifest.read_bytes(), before)

    def test_templates_shadowed_indexes_and_exact_lookup(self) -> None:
        self.assertEqual(list_role_templates(), ["blank-role", "code-reviewer", "doc-auditor"])
        self.assertEqual(list_team_templates(), ["delivery-squad", "review-panel"])
        for scope in ("project", "user"):
            create_role("editor", description=scope, scope=scope, **self.roots)
            create_team("editors", from_template="delivery-squad", scope=scope, **self.roots)
        update_role("editor", scope="user", backend="generic", effort="high", model="fixture",
                    max_lessons=8, allow_paths=["docs"], **self.roots)
        project, user = list_roles(include_shadowed=True, **self.roots)
        self.assertEqual((project["scope"], project["shadowed"]), ("project", False))
        self.assertEqual((user["scope"], user["shadowed"]), ("user", True))
        self.assertEqual([user[key] for key in ("backend", "model", "effort", "max_lessons", "allow_paths")],
                         ["generic", "fixture", "high", 8, ["docs"]])
        self.assertEqual(load_role("editor", scope="user", **self.roots).description, "user")
        self.assertEqual(load_role("editor", **self.roots).description, "project")
        project, user = list_teams(include_shadowed=True, **self.roots)
        self.assertFalse(project["shadowed"])
        self.assertTrue(user["shadowed"])
        self.assertEqual(user["sandbox"], "workspace-write")
        self.assertEqual(user["max_rounds"], 0)
        self.assertTrue(user["conflict_crosscheck"])
        self.assertIn("board.md", user["shared_state_files"])
        self.assertIn("merge", user["actions"])
        self.assertEqual(load_team("editors", scope="user", **self.roots).path, Path(user["path"]))
        delete_team("editors", scope="project", **self.roots)
        self.assertFalse(list_teams(include_shadowed=True, **self.roots)[0]["shadowed"])
        with self.assertRaisesRegex(RolesError, "project"):
            load_team("editors", scope="project", **self.roots)

    def test_edit_and_delete_exact_role(self) -> None:
        original = create_role("bot", scope="user", **self.roots)
        create_role("bot", **self.roots)
        result = update_role(
            "bot", scope="user", description="Edited", default_sandbox="workspace-write",
            role_md="Rules", playbook_md="Playbook", lessons_md="", allow_paths=["docs"],
            expected_lessons_hash=load_role("bot", scope="user", **self.roots).lessons_hash,
            backend="generic", model="fixture", effort="high", max_lessons=3, **self.roots,
        )
        self.assertEqual(json.loads(json.dumps(result)), result)
        for key, expected in (("role_md", "Rules"), ("playbook_md", "Playbook"), ("lessons_md", ""),
                              ("allow_paths", ["docs"]), ("path", original["path"])):
            self.assertEqual(result[key], expected)
        result = update_role("bot", scope="user", backend=None, **self.roots)
        self.assertIsNone(result["backend"])
        self.assertEqual(result["model"], "fixture")
        manifest = Path(result["path"]) / "role.toml"
        self.assertNotIn("backend =", manifest.read_text("utf-8"))
        self.assertEqual(load_role("bot", scope="user", **self.roots).description, "Edited")
        self.assertNotEqual(load_role("bot", **self.roots).role_md, "Rules")
        with self.assertRaises(RolesError):
            delete_role("bot", scope="other", **self.roots)
        deleted = delete_role("bot", scope="user", **self.roots)
        self.assertEqual(deleted, {"name": "bot", "scope": "user", "path": result["path"], "deleted": True})
        self.assertFalse(manifest.parent.exists())
        with self.assertRaisesRegex(RolesError, "Unknown role"):
            load_role("bot", scope="user", **self.roots)
        with self.assertRaisesRegex(RolesError, "Unknown role"):
            delete_role("bot", scope="user", **self.roots)
        self.assertEqual(load_role("bot", **self.roots).scope, "project")

    def test_update_team_kind_actions_and_persistent_state(self) -> None:
        create_team("editors", members=["editor"], **self.roots)
        actions = {"review": {"description": "Review notes", "owner": None, "steps": ["editor"],
                              "reads": [], "writes": ["notes/board.md"]}}
        result = update_team(
            "editors", kind="squad", shared_state_files=["notes/board.md"], actions=actions,
            description="Review team", sandbox="workspace-write", conflict_crosscheck=False,
            max_rounds=0, team_md="Review instructions", **self.roots,
        )
        self.assertEqual(json.loads(json.dumps(result)), result)
        self.assertEqual(result["actions"], actions)
        self.assertEqual(result["team_md"], "Review instructions")
        state = Path(result["state_dir"])
        board = state / "notes/board.md"
        self.assertTrue(board.is_file())
        board.write_text("Existing notes", encoding="utf-8")
        update_team("editors", shared_state_files=["notes/board.md", "agenda.md"], **self.roots)
        self.assertTrue((state / "agenda.md").is_file())
        self.assertEqual(load_team("editors", **self.roots).actions["review"].steps, ("editor",))
        result = update_team("editors", kind="race", members=["guest"], **self.roots)
        self.assertEqual(result["kind"], "race")
        self.assertEqual(result["members"], ["guest"])
        self.assertEqual(result["actions"], {})
        self.assertIsNone(result["state_dir"])
        self.assertNotIn("[shared_state]", (state.parent / "team.toml").read_text("utf-8"))
        update_team("editors", kind="squad", shared_state_files=["notes/board.md"], **self.roots)
        self.assertEqual(board.read_text("utf-8"), "Existing notes")
        deleted = delete_team("editors", scope="project", **self.roots)
        self.assertEqual(deleted["path"], str(state.parent))
        self.assertTrue(deleted["deleted"])
        self.assertFalse(state.parent.exists())

    def test_rejected_edits_leave_manifests_markdown_and_state_intact(self) -> None:
        role = Path(create_role("editor", **self.roots)["path"])
        team = Path(create_team("editors", members=["editor"], **self.roots)["path"])
        def saved():
            return {p: p.read_bytes() for root in (role, team) for p in root.rglob("*") if p.is_file()}
        original = saved()
        marker = "restricted-example"
        for update, name, edits in (
            (update_role, "editor", {"description": marker, "role_md": "Safe"}),
            (update_role, "editor", {
                "role_md": "Safe", "lessons_md": marker,
                "expected_lessons_hash": load_role("editor", **self.roots).lessons_hash,
            }),
            (update_team, "editors", {"description": marker, "team_md": "Safe"}),
            (update_team, "editors", {"kind": "squad", "shared_state_files": ["new.md"], "team_md": marker}),
        ):
            with self.subTest(edits=edits), self.assertRaisesRegex(RolesError, "custom_pattern_0") as blocked:
                update(name, **edits, extra_patterns=[marker], **self.roots)
            self.assertNotIn(marker, str(blocked.exception))
            self.assertEqual(saved(), original)
        with self.assertRaisesRegex(RolesError, "invalid custom regex"):
            update_role("editor", role_md="Changed", extra_patterns=["["], **self.roots)
        with self.assertRaisesRegex(RolesError, "max_lessons"):
            update_role("editor", role_md="Changed", max_lessons=0, **self.roots)
        with self.assertRaisesRegex(RolesError, "members"):
            update_team("editors", members=[], team_md="Changed", **self.roots)
        self.assertEqual(saved(), original)
        self.assertFalse((team / "state").exists())

    def _link_directory(self, link: Path, destination: Path) -> None:
        try:
            link.symlink_to(destination, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            # Directory junctions also redirect traversal and need no symlink privilege.
            import _winapi
            _winapi.CreateJunction(str(destination), str(link))

    def test_delete_rejects_nested_links_before_removing_files(self) -> None:
        destination = self.root / "outside"
        destination.mkdir()
        outside = destination / "marker.md"
        outside.write_text("Keep", encoding="utf-8")
        for kind, create, delete in (("role", create_role, delete_role), ("team", create_team, delete_team)):
            with self.subTest(kind=kind):
                options = {"members": ["editor"]} if kind == "team" else {}
                definition = Path(create(kind, **options, **self.roots)["path"])
                directory = definition / "nested"
                directory.mkdir()
                link = directory / "link"
                self._link_directory(link, destination)
                with self.assertRaises(RolesError):
                    delete(kind, scope="project", **self.roots)
                self.assertTrue((definition / f"{kind}.toml").is_file())
                self.assertEqual(outside.read_text("utf-8"), "Keep")

    def test_update_rolls_back_earlier_writes_if_manifest_write_fails(self) -> None:
        role = Path(create_role("editor", **self.roots)["path"])
        docs = [role / filename for filename in ("ROLE.md", "PLAYBOOK.md", "LESSONS.md", "role.toml")]
        docs[2].write_bytes("原有经验\r\n".encode())
        docs[0].write_bytes(b"original\r\n")
        before = [doc.read_bytes() for doc in docs]

        def fail_manifest(path, text, **options):
            if path.name == "role.toml":
                raise OSError("Write failed")
            atomic_write_text(path, text, **options)

        with patch("agent_workshop.roles.registry.atomic_write_text", side_effect=fail_manifest):
            with self.assertRaisesRegex(OSError, "Write failed"):
                update_role("editor", role_md="edited", playbook_md="edited", lessons_md="edited",
                            expected_lessons_hash=load_role("editor", **self.roots).lessons_hash,
                            **self.roots)
        self.assertEqual([doc.read_bytes() for doc in docs], before)

    def test_list_is_lazy_and_project_overrides_user(self) -> None:
        user_role = create_role("reviewer", scope="user", description="User role", **self.roots)
        project_role = create_role("reviewer", description="Project role", **self.roots)
        create_role("other", scope="user", **self.roots)
        user_team = create_team("review", members=["other"], scope="user", **self.roots)
        project_team = create_team("review", members=["reviewer"], **self.roots)
        create_team("user-team", members=["other"], scope="user", **self.roots)

        self.assertEqual(load_role("reviewer", **self.roots).description, "Project role")
        self.assertEqual(load_team("review", **self.roots).members, ("reviewer",))
        self.assertEqual(
            load_role("reviewer", user_root=self.user).description, "User role"
        )
        self.assertEqual(load_team("review", user_root=self.user).members, ("other",))

        for filename in ("ROLE.md", "PLAYBOOK.md", "LESSONS.md"):
            (Path(project_role["path"]) / filename).write_bytes(b"\xff")
        (Path(project_team["path"]) / "TEAM.md").unlink()
        (Path(user_role["path"]) / "role.toml").write_text("[", encoding="utf-8")
        (Path(user_team["path"]) / "team.toml").write_text("[", encoding="utf-8")

        roles = list_roles(**self.roots)
        self.assertEqual([role["name"] for role in roles], ["other", "reviewer"])
        self.assertEqual(roles[1], project_role)
        self.assertEqual(set(roles[1]), {"name", "description", "default_sandbox", "scope", "path"})
        teams = list_teams(**self.roots)
        self.assertEqual([team["name"] for team in teams], ["review", "user-team"])
        self.assertEqual(teams[0], project_team)
        self.assertEqual(set(teams[0]), {"name", "description", "kind", "members", "scope", "path"})

    def test_user_root_precedence(self) -> None:
        home = self.root / "home"
        env_root = self.root / "environment"
        with patch.object(Path, "home", return_value=home), patch.dict(
            os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": ""}
        ):
            default = create_role("home-role", scope="user")
            self.assertEqual(Path(default["path"]).parent.parent, home / ".agents")
            with patch.dict(os.environ, {"AGENT_WORKSHOP_USER_AGENTS_DIR": str(env_root)}):
                env_role = create_role("env-role", scope="user")
                self.assertEqual(Path(env_role["path"]).parent.parent, env_root)
                create_role("explicit-role", scope="user", user_root=self.user)
                self.assertEqual([role["name"] for role in list_roles()], ["env-role"])
                self.assertEqual(
                    [role["name"] for role in list_roles(user_root=self.user)], ["explicit-role"]
                )
            self.assertEqual([role["name"] for role in list_roles()], ["home-role"])

    def test_create_all_role_templates_and_render_prompt(self) -> None:
        for template, heading in (
            ("blank-role", "# Role"),
            ("code-reviewer", "# Code Reviewer"),
            ("doc-auditor", "# Document Auditor"),
        ):
            with self.subTest(template=template):
                created = create_role(
                    f"my-{template}", description='Custom "role"\nfor café work',
                    from_template=template, **self.roots,
                )
                role = load_role(f"my-{template}", **self.roots)
                self.assertEqual(
                    {path.name for path in Path(created["path"]).iterdir()},
                    {"role.toml", "ROLE.md", "PLAYBOOK.md", "LESSONS.md", "candidates"},
                )
                self.assertEqual(role.description, 'Custom "role"\nfor café work')
                self.assertEqual(role.default_sandbox, "read-only")
                self.assertEqual(role.max_lessons, 30)
                self.assertTrue(role.candidates_dir.is_dir())
                self.assertTrue(role.role_md.startswith(heading + "\n"))
                self.assertEqual(
                    render_role_prompt(role.name, **self.roots),
                    "\n\n".join((role.role_md.strip(), role.playbook_md.strip(),
                                 role.lessons_md.strip())) + "\n",
                )

    def test_context_budgets_the_whole_legacy_prompt_and_preserves_relative_sources(self) -> None:
        source = {"name": "guide", "path": "docs", "summary": "Usage", "index_file": "index.md"}
        create_role("helper", role_md="Role", playbook_md="Playbook", skills=["lookup"],
                    knowledge=[source], lessons_md="Handwritten guidance. " * 1000, **self.roots)
        ctx = roles.build_role_context("helper", **self.roots)
        self.assertEqual(ctx["role_name"], "helper")
        self.assertEqual(ctx["scope"], "project")
        self.assertEqual(ctx["skills"], ["lookup"])
        self.assertEqual(ctx["knowledge_sources"], [source])
        self.assertEqual(ctx["lesson_ids"], [])
        self.assertIn("Handwritten guidance.", ctx["prompt"])
        self.assertEqual(len(ctx["prompt"]), 16000)
        for budget in (0, 5, 200):
            self.assertEqual(render_role_prompt("helper", char_budget=budget, **self.roots),
                             ctx["prompt"][:budget])
        for budget in (-1, True):
            with self.assertRaises(RolesError):
                roles.build_role_context("helper", char_budget=budget, **self.roots)

    def test_lessons_revision_is_derived_from_the_same_raw_read_and_preserves_crlf(self) -> None:
        path = Path(create_role("editor", **self.roots)["path"]) / "LESSONS.md"
        original = "\ufeff# 经验\r\n甲\r\n".encode()
        path.write_bytes(original)
        read = Path.read_bytes

        def replace_after_read(target):
            raw = read(target)
            if target == path:
                target.write_bytes(b"changed\n")
            return raw

        with patch.object(Path, "read_bytes", replace_after_read):
            role = load_role("editor", **self.roots)
        self.assertEqual(role.lessons_md, "\ufeff# 经验\n甲\n")
        self.assertEqual(role.lessons_hash, hashlib.sha256(original).hexdigest())
        self.assertEqual(path.read_bytes(), b"changed\n")
        self.assertNotIn("lessons_hash", list_roles(**self.roots)[0])
        with self.assertRaises(roles.LessonConflictError):
            update_role("editor", **self.roots, lessons_md="draft",
                        expected_lessons_hash=role.lessons_hash)
        path.write_bytes(original)
        echoed = update_role("editor", **self.roots, model="unchanged-text",
                             lessons_md=role.lessons_md)
        self.assertEqual(echoed["lessons_hash"], role.lessons_hash)
        self.assertEqual(path.read_bytes(), original)
        path.write_bytes(role.lessons_md.encode())
        with self.assertRaises(roles.LessonConflictError):
            update_role("editor", **self.roots, lessons_md="stale",
                        expected_lessons_hash=role.lessons_hash)
        current = load_role("editor", **self.roots)
        updated = update_role("editor", **self.roots, lessons_md="合并后的经验\r\n",
                              expected_lessons_hash=current.lessons_hash)
        self.assertEqual(path.read_bytes(), "合并后的经验\r\n".encode())
        self.assertEqual(updated["lessons_hash"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(updated, roles.role_to_dict(load_role("editor", **self.roots)))

    def test_missing_invalid_and_orphan_lesson_hashes_fail_before_any_write(self) -> None:
        folder = Path(create_role("editor", **self.roots)["path"])
        before = {p: p.read_bytes() for p in folder.glob("*") if p.is_file()}
        for args in (
            {"lessons_md": "unversioned"}, {"expected_lessons_hash": "a" * 64},
            *({"lessons_md": "draft", "expected_lessons_hash": value}
              for value in ("", 3, False, "z" * 64, "x", "0" * 64)),
        ):
            with self.subTest(args=args), self.assertRaises(RolesError):
                update_role("editor", description="reject", role_md="reject", **args, **self.roots)
            self.assertEqual(before, {p: p.read_bytes() for p in folder.glob("*") if p.is_file()})

    def test_role_edits_refuse_damaged_lessons_before_replacing_any_document(self) -> None:
        folder = Path(create_role("helper", **self.roots)["path"])
        path = folder / "LESSONS.md"
        original = path.read_bytes()
        constitution = (folder / "ROLE.md").read_bytes()
        damaged = "<!-- agent-workshop:lessons:v1:start id=L001 tier=core -->\n"
        with self.assertRaises(RolesError):
            update_role("helper", lessons_md=damaged, role_md="New", **self.roots,
                        expected_lessons_hash=hashlib.sha256(original).hexdigest())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual((folder / "ROLE.md").read_bytes(), constitution)
        unknown = damaged.replace("v1", "v2").encode()
        path.write_bytes(unknown)
        with self.assertRaises(RolesError):
            update_role("helper", lessons_md="Replacement", **self.roots,
                        expected_lessons_hash=hashlib.sha256(unknown).hexdigest())
        with self.assertRaises(RolesError):
            create_role("helper", force=True, **self.roots)
        self.assertEqual(path.read_bytes(), unknown)

    def test_role_metadata_defaults_and_optional_fields(self) -> None:
        result = create_role("custom", sandbox="workspace-write", **self.roots)
        manifest = Path(result["path"]) / "role.toml"
        raw = manifest.read_text(encoding="utf-8").replace("max_lessons = 30\n", "")
        manifest.write_text(
            raw + 'backend = "codex"\nmodel = ""\neffort = "high"\n'
            "allow_paths = ['src\\module.py', './docs']\n",
            encoding="utf-8",
        )
        role = load_role("custom", **self.roots)
        self.assertEqual(role.allow_paths, ("src/module.py", "docs"))
        self.assertEqual((role.backend, role.model, role.effort), ("codex", None, "high"))
        self.assertEqual(role.max_lessons, 30)
        self.assertEqual(role.default_sandbox, "workspace-write")

        for field in ("max_lessons = true", "max_lessons = 0", "allow_paths = ['../out']"):
            with self.subTest(field=field):
                manifest.write_text(raw + field + "\n", encoding="utf-8")
                with self.assertRaises(RolesError):
                    load_role("custom", **self.roots)

    def test_role_layer_defaults_preserve_legacy_positional_arguments(self) -> None:
        role = roles.RoleSpec(
            "editor", "Editor", "read-only", "project", self.project, self.project / "candidates",
            "generic", "fixture", "high", ("docs",), 8, "Rules", "Playbook", "Lessons",
        )
        self.assertEqual((role.max_lessons, role.role_md, role.playbook_md, role.lessons_md),
                         (8, "Rules", "Playbook", "Lessons"))
        self.assertEqual((role.skills, role.knowledge, role.core_lessons_limit), ((), (), 20))
        with self.assertRaisesRegex(RolesError, "core_lessons_limit"):
            replace(role, core_lessons_limit=True)
        self.assertIn("KnowledgeSourceSpec", roles.__all__)
        self.assertIsNone(roles.KnowledgeSourceSpec("ref", "docs", "Reference").index_file)
        create_role("legacy", **self.roots)
        loaded = load_role("legacy", **self.roots)
        self.assertEqual((loaded.skills, loaded.knowledge, loaded.core_lessons_limit), ((), (), 20))

    def test_role_layers_round_trip_and_keep_lightweight_index(self) -> None:
        sources = [
            {"name": "reference", "path": r".\docs\ref", "summary": "Command reference",
             "index_file": r"topics\INDEX.md"},
            {"name": "notes", "path": "notes", "summary": "Technical notes"},
        ]
        created = create_role("editor", skills=("review",), knowledge=sources, **self.roots)
        self.assertEqual(list_roles(**self.roots), [created])
        self.assertEqual(set(created), {"name", "description", "default_sandbox", "scope", "path"})
        role = load_role("editor", **self.roots)
        self.assertEqual(role.skills, ("review",))
        self.assertEqual(role.knowledge[0], roles.KnowledgeSourceSpec(
            "reference", "docs/ref", "Command reference", "topics/INDEX.md",
        ))
        self.assertIsNone(role.knowledge[1].index_file)
        details = roles.role_to_dict(role)
        settings = list_roles(include_shadowed=True, **self.roots)[0]
        for key in ("skills", "knowledge", "core_lessons_limit"):
            self.assertEqual(settings[key], details[key])
        self.assertEqual(details["knowledge"][0]["path"], "docs/ref")
        self.assertEqual(json.loads(json.dumps(details)), details)
        prompt = render_role_prompt("editor", **self.roots)
        for hint in ("## Bound Skills", "review", "## Knowledge Index", "reference",
                     "docs/ref", "topics/INDEX.md", "Command reference", "Technical notes"):
            self.assertIn(hint, prompt)

        # These keys are added after the last knowledge table in the parsed mapping.
        updated = update_role("editor", model="fixture", allow_paths=["docs"], core_lessons_limit=7,
                              **self.roots)
        manifest = role.path / "role.toml"
        text = manifest.read_text(encoding="utf-8")
        self.assertEqual(text.count("[[knowledge]]"), 2)
        parsed = tomllib.loads(text)
        self.assertEqual((parsed["model"], parsed["allow_paths"], parsed["core_lessons_limit"]),
                         ("fixture", ["docs"], 7))
        self.assertNotIn("model", parsed["knowledge"][-1])
        self.assertEqual(updated, roles.role_to_dict(load_role("editor", **self.roots)))
        for empty in ((), []):
            with self.subTest(empty=empty):
                cleared = update_role("editor", skills=empty, knowledge=empty, **self.roots)
                self.assertEqual((cleared["skills"], cleared["knowledge"]), ([], []))
                self.assertEqual(cleared, roles.role_to_dict(load_role("editor", **self.roots)))
                update_role("editor", skills=role.skills, knowledge=role.knowledge, **self.roots)
                self.assertEqual(load_role("editor", **self.roots).knowledge, role.knowledge)

    def test_toml_groups_scalars_before_tables_and_table_arrays(self) -> None:
        data = {"knowledge": [{"name": "first"}, {"name": "second"}],
                "settings": {"mode": "safe"}, "skills": [], "core_lessons_limit": 5}
        text = registry._toml_text(data)
        self.assertLess(text.index("skills = []"), text.index("[settings]"))
        self.assertLess(text.index("core_lessons_limit ="), text.index("[settings]"))
        self.assertLess(text.index("[settings]"), text.index("[[knowledge]]"))
        self.assertEqual(tomllib.loads(text), data)

    def test_user_knowledge_prompt_never_opens_manuals_or_exposes_absolute_path(self) -> None:
        manuals = self.root / "private-manuals"
        manuals.mkdir()
        (manuals / "INDEX.md").write_text("PRIVATE_INDEX", encoding="utf-8")
        (manuals / "body.txt").write_text("PRIVATE_BODY", encoding="utf-8")
        source = {"name": "manual", "path": str(manuals), "summary": "API reference",
                  "index_file": "INDEX.md"}
        original_open = Path.open

        def check_open(path, *args, **kwargs):
            self.assertFalse(path.is_relative_to(manuals), path)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", check_open):
            create_role("helper", scope="user", user_root=self.user, skills=["lookup"],
                        knowledge=[source], core_lessons_limit=15)
            role = load_role("helper", user_root=self.user)
            self.assertEqual(role.core_lessons_limit, 15)
            self.assertEqual(roles.role_to_dict(role)["knowledge"], [source])
            prompt = render_role_prompt("helper", user_root=self.user)
            ctx = roles.build_role_context("helper", user_root=self.user)
        self.assertEqual(ctx["scope"], "user")
        self.assertEqual(ctx["prompt"], prompt)
        self.assertEqual(ctx["knowledge_sources"][0]["index_file"], "INDEX.md")
        for hint in ("manual", "API reference", "INDEX.md", "lookup"):
            self.assertIn(hint, prompt)
        for private in (str(self.root), manuals.name, "PRIVATE_INDEX", "PRIVATE_BODY"):
            self.assertNotIn(private, prompt)
            self.assertNotIn(private, json.dumps(ctx))
        updated = update_role("helper", knowledge=[dict(source, path="local/manuals")], **self.roots)
        self.assertEqual(updated["knowledge"][0]["path"], "local/manuals")

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 paths")
    def test_windows_short_knowledge_path_allows_directories_but_rejects_links(self) -> None:
        import ctypes

        manuals = self.root / "Reference manuals"
        manuals.mkdir()
        (manuals / "INDEX.md").write_text("Local index", encoding="utf-8")
        short_name = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        short_name.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint)
        short_name.restype = ctypes.c_uint
        buffer = ctypes.create_unicode_buffer(32768)
        size = short_name(str(manuals), buffer, len(buffer))
        if not size:
            raise ctypes.WinError(ctypes.get_last_error())
        self.assertLess(size, len(buffer))
        short = Path(buffer.value)
        if short == manuals:
            self.skipTest("Volume does not provide 8.3 names")
        self.assertTrue(short.samefile(manuals))
        source = {"name": "ref", "path": str(short), "summary": "Local reference",
                  "index_file": "INDEX.md"}
        create_role("reader", scope="user", user_root=self.user, knowledge=[source])
        role = load_role("reader", user_root=self.user)
        self.assertEqual(roles.role_to_dict(role)["knowledge"], [source])

        item, = roles.inspect_definitions(project_root=None, user_root=self.user)
        self.assertIn({"check": "index", "status": "ok", "position": 1}, item.checks)

        outside = self.root / "outside"
        outside.mkdir()
        self._link_directory(manuals / "alias", outside)
        with self.assertRaisesRegex(RolesError, "Linked knowledge"):
            update_role("reader", scope="user", user_root=self.user,
                        knowledge=[dict(source, path=str(short / "alias"))])

    def test_knowledge_rejects_absolute_project_paths_traversal_and_network_locations(self) -> None:
        source = {"name": "ref", "path": "docs", "summary": "Reference"}
        network = (r"\\server\share", "//server/share", "file:///docs", "smb://host/share",
                   "https://host/docs", r"\\?\UNC\host\share")
        relative_only = (str(self.project / "docs"), str(self.root), "/docs", r"C:\docs",
                         "../other", r"docs\..\other", "C:relative")
        for scope in ("project", "user"):
            for path in network + (relative_only if scope == "project" else ()):
                with self.subTest(scope=scope, path=path), self.assertRaises(RolesError):
                    create_role("bad", scope=scope, knowledge=[dict(source, path=path)], **self.roots)
            for index in network + relative_only:
                with self.subTest(scope=scope, index=index), self.assertRaises(RolesError):
                    create_role("bad", scope=scope, knowledge=[dict(source, index_file=index)],
                                **self.roots)
        self.assertEqual(list_roles(**self.roots), [])

    def test_user_knowledge_rejects_a_drive_resolving_to_a_network_share(self) -> None:
        source = {"name": "manual", "path": str(self.root), "summary": "Reference"}

        def mapped_drive(path):
            return Path("//server/share") / path.relative_to(path.anchor)

        # Simulate a mapped drive without accessing a real network share.
        with patch.object(Path, "resolve", mapped_drive), self.assertRaises(RolesError):
            registry._knowledge_sources([source], scope="user", project_root=self.user)

    def test_knowledge_rechecks_linked_roots_and_index_components_on_load(self) -> None:
        external = self.root / "outside"
        external.mkdir()
        for scope, root in (("project", self.project), ("user", self.user)):
            docs = root / "docs"
            docs.mkdir(parents=True)
            source = {"name": "manual", "path": "docs", "summary": "Reference",
                      "index_file": "topics/INDEX.md"}
            create_role("helper", scope=scope, knowledge=[source], **self.roots)
            self._link_directory(docs / "topics", external)
            with self.subTest(scope=scope), self.assertRaises(RolesError):
                load_role("helper", scope=scope, **self.roots)
            self._link_directory(root / "alias", docs)
            paths = ["alias", "alias/subdir"]
            if scope == "user":
                paths.append(str(root / "alias" / "subdir"))
            for path in paths:
                linked = dict(source, path=path, index_file="INDEX.md")
                with self.subTest(scope=scope, path=path), self.assertRaises(RolesError):
                    update_role("helper", scope=scope, knowledge=[linked], **self.roots)

    def test_role_rejects_malformed_layers_and_non_positive_or_boolean_limits(self) -> None:
        created = create_role("helper", **self.roots)
        manifest = Path(created["path"]) / "role.toml"
        original = manifest.read_text(encoding="utf-8")
        for value in (True, False, 0, -1, 1.5, "5", None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RolesError, "core_lessons_limit"):
                    create_role("bad", core_lessons_limit=value, **self.roots)
                with self.assertRaisesRegex(RolesError, "core_lessons_limit"):
                    update_role("helper", core_lessons_limit=value, **self.roots)
        for edits in ({"skills": "one"}, {"skills": [1]}, {"knowledge": "docs"},
                      {"knowledge": ["docs"]}, {"knowledge": [{"name": "ref", "path": "docs"}]}):
            with self.subTest(edits=edits), self.assertRaises(RolesError):
                update_role("helper", **edits, **self.roots)
        self.assertEqual(manifest.read_text(encoding="utf-8"), original)
        updated_toml = (
            original.replace("core_lessons_limit = 20", "core_lessons_limit = true", 1)
            if "core_lessons_limit =" in original
            else original + "core_lessons_limit = true\n"
        )
        manifest.write_text(updated_toml, encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "core_lessons_limit"):
            load_role("helper", **self.roots)

    def test_create_role_scans_documents_and_manifest_without_extra_patterns(self) -> None:
        marker = "sk-" + "test-" + "1234567890abcdef1234567890"
        for field in ("role_md", "description"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(RolesError, "openai_like_key") as caught:
                    create_role(field, **{field: marker}, **self.roots)
                self.assertNotIn(marker, str(caught.exception))
        self.assertEqual(list_roles(**self.roots), [])

    def test_create_team_scans_manifest_and_markdown_by_default_and_template_state(self) -> None:
        marker = "sk-" + "test-" + "1234567890abcdef1234567890"
        for field in ("team_md", "description"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(RolesError, "openai_like_key") as caught:
                    create_team(field, members=["editor"], **{field: marker}, **self.roots)
                self.assertNotIn(marker, str(caught.exception))
        with self.assertRaisesRegex(RolesError, "state/board.md.*custom_pattern_0"):
            create_team("crew", from_template="delivery-squad", extra_patterns=["^# Board$"],
                        **self.roots)
        self.assertEqual(list_teams(**self.roots), [])

    def test_update_role_scans_unchanged_documents_with_new_patterns_before_writing(self) -> None:
        for field in ("role_md", "playbook_md", "lessons_md", "description"):
            with self.subTest(field=field):
                marker = "legacy-374"
                role = create_role(field, **{field: marker}, **self.roots)
                manifest = Path(role["path"]) / "role.toml"
                before = manifest.read_bytes()
                with self.assertRaisesRegex(RolesError, "custom_pattern_0") as blocked:
                    update_role(field, model="edited", extra_patterns=[r"legacy-\d+"], **self.roots)
                self.assertNotIn(marker, str(blocked.exception))
                self.assertEqual(manifest.read_bytes(), before)
                edits = {field: "clean"}
                if field == "lessons_md":
                    edits["expected_lessons_hash"] = load_role(field, **self.roots).lessons_hash
                result = update_role(field, extra_patterns=[r"legacy-\d+"], **edits, **self.roots)
                self.assertEqual(result[field], "clean")

    def test_create_and_update_parse_rendered_manifest_before_writing(self) -> None:
        created = create_role("existing", **self.roots)
        manifest = Path(created["path"]) / "role.toml"
        original = manifest.read_bytes()
        with patch.object(registry, "_toml_text", return_value="[invalid"):
            with self.assertRaisesRegex(RolesError, "Invalid TOML"):
                create_role("broken", **self.roots)
            with self.assertRaisesRegex(RolesError, "Invalid TOML"):
                update_role("existing", description="New", **self.roots)
        self.assertFalse((manifest.parent.parent / "broken").exists())
        self.assertEqual(manifest.read_bytes(), original)

    def test_create_both_team_templates(self) -> None:
        create_team("my-panel", from_template="review-panel", **self.roots)
        panel = load_team("my-panel", **self.roots)
        self.assertEqual(panel.kind, "panel")
        self.assertEqual(panel.members, ("code-reviewer", "doc-auditor"))
        self.assertEqual((panel.sandbox, panel.max_rounds), ("read-only", 1))
        self.assertTrue(panel.conflict_crosscheck)
        self.assertTrue(panel.team_md.startswith("# Review Panel"))
        self.assertIsNone(panel.state_dir)

        create_team("my-squad", from_template="delivery-squad", **self.roots)
        squad = load_team("my-squad", **self.roots)
        self.assertEqual(squad.kind, "squad")
        self.assertEqual(squad.members, ("dispatcher", "merger"))
        self.assertEqual(squad.shared_state_files, ("roster.md", "board.md"))
        self.assertEqual(squad.state_dir, squad.path / "state")
        for filename, heading in (("roster.md", "# Roster"), ("board.md", "# Board")):
            self.assertTrue((squad.state_dir / filename).read_text(encoding="utf-8").startswith(heading))
        self.assertEqual(set(squad.actions), {"dispatch", "update_roster", "merge"})
        self.assertEqual(squad.actions["dispatch"].owner, "dispatcher")
        self.assertEqual(squad.actions["dispatch"].reads, ("roster.md", "board.md"))
        self.assertEqual(squad.actions["dispatch"].writes, ("board.md",))
        self.assertEqual(squad.actions["update_roster"].writes, ("roster.md",))
        self.assertEqual(squad.actions["merge"].owner, "merger")

    def test_generic_team_defaults_and_empty_squad_state(self) -> None:
        create_team("panel", members=["reviewer"], **self.roots)
        create_team("race", kind="race", members=["reviewer"], **self.roots)
        create_team("squad", kind="squad", members=["reviewer"], **self.roots)
        self.assertEqual(load_team("panel", **self.roots).sandbox, "read-only")
        self.assertEqual(load_team("race", **self.roots).sandbox, "workspace-write")
        squad = load_team("squad", **self.roots)
        self.assertTrue(squad.state_dir.is_dir())
        self.assertEqual(squad.shared_state_files, ())
        self.assertEqual(squad.actions, {})
        with self.assertRaisesRegex(RolesError, "members"):
            create_team("missing-members", **self.roots)

    def test_force_preserves_candidates_and_shared_state(self) -> None:
        created = create_role("reviewer", **self.roots)
        candidate = Path(created["path"]) / "candidates" / "existing.md"
        candidate.write_text("Existing candidate", encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "already exists"):
            create_role("reviewer", **self.roots)
        create_role("reviewer", force=True, description="New description", **self.roots)
        self.assertTrue(candidate.is_file())
        self.assertEqual(load_role("reviewer", **self.roots).description, "New description")

        created = create_team("squad", from_template="delivery-squad", **self.roots)
        board = Path(created["path"]) / "state" / "board.md"
        board.write_text("Existing board", encoding="utf-8")
        create_team("squad", from_template="delivery-squad", force=True, **self.roots)
        self.assertEqual(board.read_text(encoding="utf-8"), "Existing board")

    def test_invalid_names_and_sandboxes(self) -> None:
        for name in ("../evil", "has space", "a/b", "a\\b", "Capital", "a..b", "x" * 65):
            with self.subTest(name=name), self.assertRaises(RolesError):
                load_role(name, **self.roots)
            with self.subTest(name=name), self.assertRaises(RolesError):
                create_team(name, members=["role"], **self.roots)
        with self.assertRaisesRegex(RolesError, "sandbox"):
            create_role("reviewer", sandbox="danger-full-access", **self.roots)
        with self.assertRaisesRegex(RolesError, "template name"):
            create_role("reviewer", from_template="../evil", **self.roots)
        with self.assertRaisesRegex(RolesError, "member role name"):
            create_team("invalid", members=["../evil"], **self.roots)

        created = create_role("reviewer", **self.roots)
        role_manifest = Path(created["path"]) / "role.toml"
        raw = role_manifest.read_text(encoding="utf-8").replace("read-only", "danger-full-access")
        role_manifest.write_text(raw, encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "default_sandbox"):
            load_role("reviewer", **self.roots)

        created = create_team("panel", members=["reviewer"], **self.roots)
        team_manifest = Path(created["path"]) / "team.toml"
        with team_manifest.open("a", encoding="utf-8") as handle:
            handle.write('sandbox = "danger-full-access"\n')
        with self.assertRaisesRegex(RolesError, "sandbox"):
            list_teams(**self.roots)

    def test_panel_rejects_out_of_range_or_non_integer_rounds(self) -> None:
        team = create_team("panel", members=["reviewer"], **self.roots)
        manifest = Path(team["path"]) / "team.toml"
        raw = manifest.read_text(encoding="utf-8")
        for invalid in ("2", "-1", "true", '"1"'):
            with self.subTest(max_rounds=invalid):
                manifest.write_text(raw + f"max_rounds = {invalid}\n", encoding="utf-8")
                with self.assertRaisesRegex(RolesError, "max_rounds"):
                    load_team("panel", **self.roots)
        manifest.write_text(raw + "max_rounds = 0\n", encoding="utf-8")
        self.assertEqual(load_team("panel", **self.roots).max_rounds, 0)

    def _squad_manifest(self) -> Path:
        result = create_team("handoff", kind="squad", members=["first", "second"], **self.roots)
        return Path(result["path"]) / "team.toml"

    def test_squad_validates_normalized_paths_and_ordered_steps(self) -> None:
        manifest = self._squad_manifest()
        raw = manifest.read_text(encoding="utf-8")
        manifest.write_text(
            raw.replace("files = []", "files = ['notes\\board.md']") +
            "\n[actions.deliver]\n"
            'description = "Hand off work."\n'
            'steps = ["first", "second"]\n'
            'reads = ["roster.md"]\n'
            'writes = ["./notes/board.md"]\n',
            encoding="utf-8",
        )
        squad = load_team("handoff", **self.roots)
        self.assertEqual(squad.shared_state_files, ("notes/board.md",))
        self.assertEqual(squad.actions["deliver"].writes, ("notes/board.md",))
        self.assertEqual(squad.actions["deliver"].steps, ("first", "second"))
        self.assertIsNone(squad.actions["deliver"].owner)

    def test_squad_rejects_escapes_and_invalid_action_schemas(self) -> None:
        manifest = self._squad_manifest()
        valid = manifest.read_text(encoding="utf-8").replace("files = []", 'files = ["board.md"]')
        valid += (
            '\n[actions.deliver]\ndescription = "Hand off work."\n'
            'owner = "first"\nreads = []\nwrites = ["board.md"]\n'
        )
        cases = (
            ('files = ["board.md"]', 'files = ["../outside.md"]', "shared_state.files"),
            ("reads = []", 'reads = ["sub/../other.md"]', "reads"),
            ("reads = []", 'reads = ["C:/other.md"]', "reads"),
            ('writes = ["board.md"]', "writes = ['..\\outside.md']", "writes"),
            ('writes = ["board.md"]', 'writes = ["undeclared.md"]', "shared_state.files"),
            ('owner = "first"', "steps = []", "non-empty steps"),
            ('owner = "first"', 'owner = "first"\nsteps = ["second"]', "either"),
            ('owner = "first"', 'owner = "outsider"', "declared team members"),
            ('description = "Hand off work."', "description = 123", "description"),
            ("reads = []", "reads = 'board.md'", "reads"),
            ('writes = ["board.md"]', "", "writes"),
        )
        for original, replacement, error in cases:
            with self.subTest(replacement=replacement):
                manifest.write_text(valid.replace(original, replacement), encoding="utf-8")
                with self.assertRaisesRegex(RolesError, error):
                    load_team("handoff", **self.roots)

        for field in ("files", "reads", "writes"):
            original = "reads = []" if field == "reads" else f'{field} = ["board.md"]'
            for path in (".state.lock", ".STATE.LOCK.", "sub/.State.Lock . /file.md"):
                with self.subTest(field=field, path=path):
                    invalid = valid.replace(original, f'{field} = ["{path}"]')
                    manifest.write_text(invalid, encoding="utf-8")
                    with self.assertRaisesRegex(RolesError, "The state lock is reserved"):
                        load_team("handoff", **self.roots)

    def test_squad_rejects_symlink_outside_state(self) -> None:
        result = create_team("squad", from_template="delivery-squad", **self.roots)
        board = Path(result["path"]) / "state" / "board.md"
        outside = self.root / "outside.md"
        outside.write_text("Outside", encoding="utf-8")
        board.unlink()
        try:
            board.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"File symlinks unavailable: {exc}")
        with self.assertRaises(RolesError):
            load_team("squad", **self.roots)
        self.assertEqual(outside.read_text(encoding="utf-8"), "Outside")

    def _cli(self, *args: str, error: bool = False, plain: bool = False):
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(dest="command")
        register_role_subcommands(commands)
        register_team_subcommands(commands)
        config = self.root / "user.toml"
        config.touch()
        options = [
            "--project", str(self.project), "--user-dir", str(self.user),
            "--config", str(config), "--state-dir", str(self.root / "state"),
        ]
        if not plain:
            options.append("--json")
        parsed = parser.parse_args([*args, *options])
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = parsed.handler(parsed)
        self.assertEqual(code, 1 if error else 0, stdout.getvalue() + stderr.getvalue())
        if error and plain:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue()
        self.assertEqual(stderr.getvalue(), "")
        return stdout.getvalue() if plain else json.loads(stdout.getvalue())

    def test_route_regression_cli_accepts_only_a_bounded_explicit_json_suite(self) -> None:
        create_role("doc", scope="user", activation={"mode": "suggest", "keywords": ["docs"]}, **self.roots)
        create_role("doc", **self.roots)
        source = self.root / "cases.json"
        suite = {
            "cases": [{"id": "one", "query": "docs", "intent": "route:role:doc",
                       "expected": {"target": "role:user:doc"}}],
            "overrides": [{"target": "role:user:doc", "activation": {"keywords": ["review"]}}],
        }
        source.write_text(json.dumps(suite), encoding="utf-8-sig")
        args = ("role", "route-regression", "--input", str(source), "--user-only")
        report = self._cli(*args)
        self.assertEqual((report["passed_before"], report["passed_after"]), (1, 0))
        self.assertIn("missed", self._cli(*args, plain=True))
        self.assertFalse((self.root / "state").exists())
        self.assertIn("visible", self._cli(*args[:-1], error=True)["error"])
        for raw in ('{"cases":[],"cases":[]}', '{"cases":[],"project_root":"other"}', "{", " " * 262145):
            source.write_text(raw, encoding="utf-8")
            self.assertTrue(self._cli(*args, error=True)["error"])
        (self.root / "user.toml").write_text("[modules]\nroles=false\n", encoding="utf-8")
        self.assertIn("disabled", self._cli(*args, error=True)["error"])

    def test_context_preview_cli_pins_definition_scope_and_limits_member_resolution(self) -> None:
        for scope in ("project", "user"):
            create_role("shared", scope=scope, role_md=scope, **self.roots)
        create_team("group", scope="user", members=["shared"], team_md="公约", **self.roots)
        args = ("--scope", "user", "--query", "check", "--tag", "one", "--tag", "two",
                "--topic-limit", "0", "--char-budget", "3")
        direct = self._cli("role", "preview", "shared", *args)
        team = self._cli("team", "preview", "group", *args)
        only = self._cli("team", "preview", "group", *args, "--user-only")
        self.assertEqual([r["members"][0]["sections"][0]["excerpt"] for r in (direct, team, only)],
                         ["use", "pro", "use"])
        self.assertEqual(team["charter"]["excerpt"], "公约")
        self.assertIn("MCP delivery unverified", self._cli("team", "preview", "group", *args, plain=True))
        invalid = self._cli("role", "preview", "shared", "--scope", "project", "--user-only", error=True)
        self.assertIn("--scope user", invalid["error"])
        self.assertFalse((self.root / "state").exists())
        (self.root / "user.toml").write_text("[modules]\nroles = false\n", encoding="utf-8")
        self.assertIn("disabled", self._cli("role", "preview", "shared", *args, error=True)["error"])

    def test_role_health_cli_checks_scopes_and_does_not_follow_linked_references(self) -> None:
        source = dict(name="manual", summary="local", path="docs", index_file="ref/index.md")
        create_role("reader", skills=["lookup"], knowledge=[source], **self.roots)
        create_role("account", scope="user", **self.roots)
        docs = self.project / "docs"
        docs.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "index.md").write_text("private", encoding="utf-8")
        (outside / "SKILL.md").write_text("private", encoding="utf-8")
        self._link_directory(docs / "ref", outside)
        skills = self.root / "skills"
        skills.mkdir()
        self._link_directory(skills / "lookup", outside)
        args = ("role", "health", "--plugin-dir", str(self.root / "missing"), "--codex-skills-dir", str(skills))
        report = self._cli(*args)
        self.assertEqual(set(report["clients"]), {"codex", "antigravity"})
        row = next(i for i in report["items"] if i["name"] == "reader")
        self.assertIn({"check": "index", "status": "linked", "position": 1}, row["checks"])
        self.assertEqual([c["status"] for c in row["checks"] if c.get("client") == "codex"
                          and c["check"] == "skill"], ["unsafe"])
        selected = self._cli(*args, "--user-only", "--target", "codex")
        self.assertEqual(set(selected["clients"]), {"codex"})
        self.assertEqual([item["name"] for item in selected["items"]], ["account"])
        self.assertIn("index 1: linked", self._cli(*args, plain=True))
        self.assertFalse((self.root / "state/locks").exists())
        (self.root / "user.toml").write_text("[modules]\nroles = false\n", encoding="utf-8")
        self.assertIn("disabled", self._cli(*args, error=True)["error"])

    def test_selective_sync_cli_binds_preview_and_requires_both_cleanup_confirmations(self) -> None:
        plugin, skills = self.root / "plugin", self.root / "skills"
        plugin.mkdir()
        (plugin / "plugin.json").write_bytes(b"{}")
        create_role("one", scope="user", **self.roots)
        create_role("other", **self.roots)
        roots = ("--plugin-dir", str(plugin), "--codex-skills-dir", str(skills))
        opts = (*roots, "--select", "role:user:one")
        plan = self._cli("role", "sync-preview", *opts)
        self.assertEqual(plan["target"], "all")
        self.assertEqual(plan["planned"], 3)
        self.assertFalse(skills.exists())
        self.assertFalse((plugin / "skills").exists())
        self.assertIn(plan["plan_hash"], self._cli("role", "sync-preview", *opts, plain=True))
        apply = ("role", "sync-apply", *opts, "--expected-plan-hash", plan["plan_hash"])
        self.assertIn("confirm", self._cli(*apply, error=True)["error"])
        result = self._cli(*apply, "--confirm")
        self.assertEqual(len(result["written_files"]), 3)
        self.assertTrue((skills / "one/SKILL.md").is_file())
        self.assertFalse(list(skills.glob("proj-*/SKILL.md")))
        self.assertEqual(self._cli(*apply, "--confirm", error=True)["status"], "stale")
        delete_role("one", scope="user", **self.roots)
        cleanup = (*roots, "--mode", "cleanup")
        report = self._cli("role", "sync-preview", *cleanup)
        prune = ("role", "sync-apply", *cleanup, "--expected-plan-hash", report["plan_hash"], "--confirm")
        self.assertIn("confirmation", self._cli(*prune, error=True)["error"])
        self.assertTrue((skills / "one/SKILL.md").is_file())
        self.assertEqual(len(self._cli(*prune, "--confirm-cleanup")["removed_files"]), 3)
        self.assertFalse((skills / "one/SKILL.md").exists())
        (self.root / "user.toml").write_text("[modules]\nroles=false\n", encoding="utf-8")
        self.assertIn("disabled", self._cli("role", "sync-preview", *opts, error=True)["error"])

    def test_cli_sync_shortcuts_defaults_to_all_and_obeys_roles_gate(self) -> None:
        plugin = self.root / "plugin"
        plugin.mkdir()
        (plugin / "plugin.json").write_text("{}", encoding="utf-8")
        skills = self.root / "skills"
        create_role("shared", scope="user", **self.roots)
        create_role("local", **self.roots)
        args = ("role", "sync-shortcuts", "--plugin-dir", str(plugin),
                "--codex-skills-dir", str(skills))
        report = self._cli(*args, "--user-only")
        self.assertEqual(report["target"], "all")
        self.assertEqual(report["synced_roles"], ["shared"])
        self.assertTrue((skills / "shared/SKILL.md").is_file())
        self.assertTrue((plugin / "agents/shared.md").is_file())
        agent = plugin / "agents/shared.md"
        modified = agent.read_bytes() + b"local change\n"
        agent.write_bytes(modified)
        repeat = self._cli(*args, "--user-only")
        self.assertEqual(repeat["written_files"], [])
        self.assertEqual(repeat["clients"]["antigravity"]["skipped_modified"], ["agents/shared.md"])
        self.assertEqual(repeat["clients"]["antigravity"]["synced_roles"], [])
        self.assertEqual(repeat["clients"]["codex"]["synced_roles"], ["shared"])
        self.assertEqual(agent.read_bytes(), modified)
        codex = self._cli(*args, "--target", "codex")
        self.assertCountEqual(codex["synced_roles"], ["shared", "local"])
        self.assertFalse(list((plugin / "agents").glob("proj-*.md")))
        (self.root / "user.toml").write_text("[modules]\nroles = false\n", encoding="utf-8")
        self.assertIn("disabled", self._cli(*args, error=True)["error"])

    def test_cli_create_partial_update_and_clear_activation(self) -> None:
        for kind in ("role", "team"):
            with self.subTest(kind=kind):
                create_options = ["--members", "a,b"] if kind == "team" else []
                created = self._cli(
                    kind, "create", "editor", *create_options, "--activation-mode", "auto_session",
                    "--activation-when", "Check changes", "--activation-priority", "-3",
                    "--activation-workspace", "docs", "--activation-workspace", "src",
                    "--activation-glob", "*.md", "--activation-glob", "src/**/*.py",
                )
                rule = {
                    "mode": "auto_session", "when": "Check changes", "priority": -3,
                    "workspaces": ["docs", "src"], "file_globs": ["*.md", "src/**/*.py"],
                }
                self.assertEqual(self._cli(kind, "load", "editor")["activation"], rule)
                edits = ["--members", "c, d", "--kind", "race"] if kind == "team" else []
                changed = self._cli(kind, "update", "editor", "--desc", "New", *edits,
                                    "--scope", "project", "--sandbox", "workspace-write")
                self.assertEqual(changed["description"], "New")
                self.assertEqual(changed["activation"], rule)
                if kind == "team":
                    self.assertEqual(changed["kind"], "race")
                    self.assertEqual(changed["sandbox"], "workspace-write")
                    self.assertEqual(changed["members"], ["c", "d"])
                    self.assertEqual(self._cli("team", "load", "editor", "--scope", "project",
                                               plain=True), changed["team_md"])
                else:
                    self.assertEqual(changed["default_sandbox"], "workspace-write")
                partial = self._cli(kind, "update", "editor", "--activation-priority", "0",
                                    "--activation-glob", "*.txt")
                expected = {**rule, "priority": 0, "file_globs": ["*.txt"]}
                self.assertEqual(partial["activation"], expected)
                manifest = Path(created["path"]) / f"{kind}.toml"
                before = manifest.read_bytes()
                for conflict in (("--clear-activation", "--activation-priority", "0"),
                                 ("--activation-mode", "explicit", "--activation-when", "bad")):
                    self._cli(kind, "update", "editor", *conflict, error=True)
                    self.assertEqual(manifest.read_bytes(), before)
                for clear in (("--clear-activation",), ("--activation-mode", "explicit")):
                    self._cli(kind, "update", "editor", "--activation-mode", "suggest")
                    reset = self._cli(kind, "update", "editor", *clear)
                    self.assertEqual(reset["activation"]["mode"], "explicit")
                    self.assertNotIn("[activation]", manifest.read_text(encoding="utf-8"))

    def test_cli_scoped_updates_do_not_modify_shadowing_definitions(self) -> None:
        for scope in ("user", "project"):
            create_role("writer", scope=scope, **self.roots)
            create_team("crew", members=["writer"], scope=scope, **self.roots)
        for kind, name, load in (("role", "writer", load_role), ("team", "crew", load_team)):
            self._cli(kind, "update", name, "--scope", "user", "--activation-mode", "suggest",
                      "--activation-workspace", str(self.project))
            self.assertEqual(load(name, scope="project", **self.roots).activation, ActivationSpec())
            self.assertEqual(load(name, scope="user", **self.roots).activation.workspaces,
                             (str(self.project),))
        team = self._cli("team", "load", "crew", "--scope", "user")
        self.assertEqual(team, roles.team_to_dict(load_team("crew", scope="user", **self.roots)))

    def test_cli_guard_checks_reads_and_blocks_session_replacement(self) -> None:
        marker = "hidden-345"
        create_role("safe", **self.roots)
        create_role("reader", description=marker, role_md=marker, **self.roots)
        create_team("crew", members=["safe"], description=marker, team_md=marker, **self.roots)
        session = ("--client", "desktop", "--session", "conversation")
        active = self._cli("role", "activate", "safe", *session)
        path = self.root / "state" / "sessions" / (active["session_key"] + ".json")
        before = path.read_bytes()
        (self.root / "user.toml").write_text(
            '[secret_guard]\nextra_patterns = ["hidden-[0-9]+"]\n', encoding="utf-8",
        )
        (self.project / ".agent-workshop.toml").write_text(
            "[secret_guard]\nextra_patterns = []\n", encoding="utf-8",
        )
        for command in (
            ("role", "list"), ("team", "list"), ("role", "load", "reader"),
            ("team", "load", "crew"), ("role", "activate", "reader", *session),
            ("role", "activate", "crew", "--team", *session),
        ):
            for plain in (True, False):
                with self.subTest(command=command, plain=plain):
                    output = str(self._cli(*command, error=True, plain=plain))
                    self.assertIn("custom_pattern_0", output)
                    self.assertNotIn(marker, output)
        self.assertEqual(path.read_bytes(), before)
        update_role("safe", playbook_md=marker, **self.roots)
        error = self._cli("role", "active", *session, error=True)["error"]
        self.assertIn("custom_pattern_0", error)
        self.assertNotIn(marker, error)

    def test_cli_unknown_team_command_never_runs_a_team(self) -> None:
        parser = argparse.ArgumentParser()
        register_team_subcommands(parser.add_subparsers(dest="command"))
        parsed = parser.parse_args(["team", "list", "--project", str(self.project), "--json"])
        parsed.team_command = "unexpected"
        output = io.StringIO()
        with patch("agent_workshop.roles.cli_cmd.run_team") as run, redirect_stdout(output):
            self.assertEqual(parsed.handler(parsed), 1)
            run.assert_not_called()
        self.assertIn("Unknown team command", json.loads(output.getvalue())["error"])

    def test_cli_registration_for_create_list_and_load(self) -> None:
        parser = argparse.ArgumentParser()
        register_role_subcommands(parser.add_subparsers(dest="command"))
        project = ["--project", str(self.project)]
        user = ["--user-dir", str(self.user)]

        def invoke(*args: str, expected_code: int = 0) -> str:
            parsed = parser.parse_args(args)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(parsed.handler(parsed), expected_code)
            return output.getvalue()

        created = json.loads(invoke(
            "role", *project, "create", "check", *user, "--json",
            "--from-template", "code-reviewer", "--desc", "A custom reviewer",
        ))
        self.assertEqual(created["name"], "check")
        self.assertEqual(created["scope"], "project")
        self.assertEqual(json.loads(invoke("role", "--json", "list", *project, *user)), [created])
        role = json.loads(invoke("role", "load", "check", *project, *user, "--json"))
        self.assertEqual(role["description"], "A custom reviewer")
        self.assertTrue(role["role_md"].startswith("# Code Reviewer"))
        self.assertIn("# Playbook", invoke("role", *project, *user, "load", "check"))
        error = json.loads(invoke(
            "role", "load", "absent", *project, *user, "--json", expected_code=1
        ))
        self.assertIn("Unknown role", error["error"])

    def test_cli_role_and_team_commands_enforce_configured_patterns(self) -> None:
        create_role("editor", **self.roots)
        content = "fixture-426"
        candidate = roles.propose_candidate(
            "editor", trigger="Review", mistake="Missing check", rule=content,
            evidence="A check failed.", **self.roots,
        )
        role = load_role("editor", **self.roots)
        lessons_path = role.path / "LESSONS.md"
        lessons = f"# Lessons\n\n- {content}\n- {content}\n"
        lessons_path.write_text(lessons, encoding="utf-8")
        config = self.project / ".agent-workshop.toml"
        config.write_text('[secret_guard]\nextra_patterns = ["fixture-[0-9]+"]\n', encoding="utf-8")
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(dest="command")
        register_role_subcommands(commands)
        register_team_subcommands(commands)

        for args in (
            ("role", "create", "draft", "--desc", content),
            ("role", "promote", "editor", candidate["candidate_id"]),
            ("role", "distill", "editor", "--apply"),
            ("team", "create", "draft", "--members", "editor", "--desc", content),
        ):
            with self.subTest(command=args[:2]):
                parsed = parser.parse_args([
                    *args, "--project", str(self.project), "--user-dir", str(self.user), "--json",
                ])
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(parsed.handler(parsed), 1)
                self.assertIn("custom_pattern_0", json.loads(output.getvalue())["error"])
                self.assertNotIn(content, output.getvalue())

        self.assertTrue((role.candidates_dir / f"{candidate['candidate_id']}.md").is_file())
        self.assertEqual(lessons_path.read_text(encoding="utf-8"), lessons)
        self.assertFalse((role.path.parent / "draft").exists())
        self.assertFalse((role.path.parent.parent / "teams" / "draft").exists())

    def test_listing_collects_corrupt_definitions_without_shadowing_healthy_ones(self) -> None:
        for kind, create, list_items in (
            ("role", create_role, list_roles), ("team", create_team, list_teams),
        ):
            with self.subTest(kind=kind):
                options = {"members": ["shared"]} if kind == "team" else {}
                create("shared", scope="user", **self.roots, **options)
                project_item = create("shared", scope="project", **self.roots, **options)
                broken = Path(project_item["path"])
                filename = f"{kind}.toml"
                (broken / filename).write_text("[", encoding="utf-8")

                with self.assertRaisesRegex(RolesError, "Invalid TOML"):
                    list_items(**self.roots, errors=None)

                for name, contents in (
                    ("Bad-Name", b""),
                    ("invalid-utf8", b"\xff"),
                    ("invalid-schema", b'name = "invalid-schema"'),
                ):
                    path = broken.parent / name
                    path.mkdir()
                    (path / filename).write_bytes(contents)

                for include_shadowed in (False, True):
                    errors = []
                    items = list_items(**self.roots, include_shadowed=include_shadowed, errors=errors)
                    self.assertEqual([(item["name"], item["scope"]) for item in items], [("shared", "user")])
                    if include_shadowed:
                        self.assertFalse(items[0]["shadowed"])
                    self.assertEqual(len(errors), 4)
                    self.assertEqual({
                        error["name"]: (error["kind"], error["scope"], error["path"])
                        for error in errors
                    }, {
                        name: (kind, "project", str(broken.parent / name))
                        for name in ("shared", "Bad-Name", "invalid-utf8", "invalid-schema")
                    })
                    self.assertTrue(all(error["error"] for error in errors))

    def test_listing_reports_scope_directory_enumeration_error(self) -> None:
        create_role("healthy", scope="user", **self.roots)
        parent = self.project.resolve() / ".agent-workshop" / "roles"
        parent.mkdir(parents=True)
        iterdir = Path.iterdir

        def unreadable(path):
            if path == parent:
                raise PermissionError("Cannot enumerate definitions")
            yield from iterdir(path)

        errors = []
        with patch.object(Path, "iterdir", unreadable):
            self.assertEqual([role["name"] for role in list_roles(errors=errors, **self.roots)], ["healthy"])
            with self.assertRaisesRegex(PermissionError, "Cannot enumerate definitions"):
                list_roles(**self.roots)
        self.assertEqual(errors, [{
            "kind": "role", "name": "", "scope": "project", "path": str(parent),
            "error": "Cannot enumerate definitions",
        }])
