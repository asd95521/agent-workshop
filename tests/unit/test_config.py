"""Unit tests for agent_workshop.core.config."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.collab.policy import PolicyError, validate_extra_args
from agent_workshop.core.config import (
    AppConfig,
    ConfigError,
    ModulesConfig,
    RolesConfig,
    default_state_dir,
    default_user_config_path,
    load_config,
)


class ConfigTests(unittest.TestCase):
    def test_platform_default_paths(self) -> None:
        win_env = {"APPDATA": r"C:\Users\demo\AppData\Roaming", "LOCALAPPDATA": r"C:\Users\demo\AppData\Local"}
        self.assertEqual(
            default_user_config_path(win_env, platform_name="nt"),
            Path(r"C:\Users\demo\AppData\Roaming") / "agent-workshop" / "config.toml",
        )
        self.assertEqual(
            default_state_dir(win_env, platform_name="nt"),
            Path(r"C:\Users\demo\AppData\Local") / "agent-workshop",
        )

        posix_env = {"XDG_CONFIG_HOME": "/tmp/xdg_cfg", "XDG_STATE_HOME": "/tmp/xdg_state"}
        self.assertEqual(
            default_user_config_path(posix_env, platform_name="posix"),
            Path("/tmp/xdg_cfg") / "agent-workshop" / "config.toml",
        )
        self.assertEqual(
            default_state_dir(posix_env, platform_name="posix"),
            Path("/tmp/xdg_state") / "agent-workshop",
        )

    def test_precedence_user_project_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_cfg = root / "user.toml"
            user_cfg.write_text(
                'state_dir = "/tmp/from-user"\n'
                "[collab]\n"
                'default_backend = "codex"\n'
                'default_sandbox = "read-only"\n'
                "timeout_sec = 100\n"
                "[modules]\n"
                "collab = false\n"
                "memory = false\n",
                encoding="utf-8",
            )
            project_dir = root / "repo"
            project_dir.mkdir()
            (project_dir / ".agent-workshop.toml").write_text(
                "[collab]\n"
                'default_backend = "gemini"\n'
                "timeout_sec = 200\n"
                "[memory]\n"
                "max_index_lines = 45\n"
                "[modules]\n"
                "collab = true\n"
                "roles = false\n",
                encoding="utf-8",
            )

            env = {
                "AGENT_WORKSHOP_CONFIG": str(user_cfg),
                "AGENT_WORKSHOP_DEFAULT_BACKEND": "generic",
                "AGENT_WORKSHOP_TIMEOUT_SEC": "300",
                "AGENT_WORKSHOP_MODULE_COLLAB": "no",
            }
            cfg = load_config(
                project_root=project_dir,
                env=env,
                overrides={"collab": {"timeout_sec": 450}, "modules": {"roles": True}},
            )

            # A rooted Windows path inherits the declaring file's drive, not the checkout's.
            self.assertEqual(cfg.state_dir, (user_cfg.parent / "/tmp/from-user").resolve())
            self.assertEqual(cfg.collab.default_backend, "generic")
            self.assertEqual(cfg.collab.default_sandbox, "read-only")
            self.assertEqual(cfg.collab.timeout_sec, 450)
            self.assertEqual(cfg.memory.max_index_lines, 45)
            self.assertEqual(cfg.modules, ModulesConfig(collab=False, memory=False, roles=True))
            self.assertEqual(len(cfg.loaded_files), 2)

    def test_state_dir_uses_the_declaring_file_or_cwd_for_runtime_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            user = root / "user.toml"
            user.write_text('state_dir = "cache/../user-state"\n', encoding="utf-8")
            repo = root / "project"
            repo.mkdir()
            project = repo / ".agent-workshop.toml"
            project.write_text("[modules]\njobs = false\n", encoding="utf-8")
            options = dict(project_root=repo, config_path=user)
            self.assertEqual(load_config(env={}, **options).state_dir, root / "user-state")
            project.write_text('state_dir = "./project-state"\n', encoding="utf-8")
            self.assertEqual(load_config(env={}, **options).state_dir, repo / "project-state")
            env = {"AGENT_WORKSHOP_STATE_DIR": "env-state"}
            self.assertEqual(load_config(env=env, **options).state_dir, Path("env-state").resolve())
            cfg = load_config(env=env, overrides={"state_dir": "cli-state"}, **options)
            self.assertEqual(cfg.state_dir, Path("cli-state").resolve())

    def test_project_cannot_define_sensitive_keys_even_if_empty_or_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = root / "user.toml"
            project = root / ".agent-workshop.toml"
            user.write_text(
                'collab.extra_args = ["--json"]\nsecret_guard.ignore_paths = ["vendor/"]\n',
                encoding="utf-8",
            )
            for key, contents in (
                ("collab.backends", '[collab.backends.generic]\ncommand = ["worker"]'),
                ("collab.backends", "collab.backends = {}"),
                ("collab.extra_args", "[collab]\nextra_args = []"),
                ("secret_guard.ignore_paths", 'secret_guard.ignore_paths = ["*"]'),
                ("roles.trusted_auto_activation_projects",
                 "[roles]\ntrusted_auto_activation_projects = []"),
                ("roles.trusted_auto_activation_projects",
                 f"roles.trusted_auto_activation_projects = [{json.dumps(str(root))}]"),
            ):
                with self.subTest(key=key, contents=contents):
                    project.write_text(contents, encoding="utf-8")
                    with self.assertRaises(ConfigError) as error:
                        load_config(project_root=root, config_path=user, env={},
                                    overrides={"collab": {"extra_args": []}})
                    self.assertIn(key, str(error.exception))
                    self.assertIn("project config", str(error.exception))
            cfg = load_config(config_path=user, env={})
            self.assertEqual(cfg.collab.extra_args, ("--json",))
            self.assertEqual(cfg.secret_guard.ignore_paths, ("vendor/",))

    def test_trusted_projects_are_canonical_ordered_local_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = root / "user.toml"
            paths = [str(root), root.as_posix() + "/.", str(root / "next")]
            user.write_text(
                f"[roles]\ntrusted_auto_activation_projects = {json.dumps(paths)}\n",
                encoding="utf-8",
            )
            cfg = load_config(config_path=user, project_root=root, env={})
            expected = (str(root.resolve()), str(root.resolve() / "next"))
            self.assertEqual(cfg.roles, RolesConfig(expected))
            legacy = AppConfig(root, cfg.collab, cfg.memory, cfg.secret_guard, (user,), cfg.modules)
            self.assertEqual(legacy.roles.trusted_auto_activation_projects, ())
            with patch.object(Path, "resolve", return_value=Path("//host/share/repo")):
                with self.assertRaisesRegex(ConfigError, "trusted_auto_activation_projects"):
                    load_config(config_path=user, env={})

    def test_trusted_projects_reject_unsafe_inputs(self) -> None:
        root = str(Path.cwd())
        for value in (
            root, None, [1], [""], ["  "], ["relative"], ["~/repo"], ["C:foo"], ["C:"],
            ["//host/share"], [r"\\host\share"], [r"\\?\C:\project"], [r"\\.\C:\project"],
            [root + "\x00"], [root + "/../elsewhere"], [root + r"\..\elsewhere"],
        ):
            with self.subTest(value=value), self.assertRaisesRegex(
                ConfigError, "roles.trusted_auto_activation_projects"
            ):
                rules = {"trusted_auto_activation_projects": value}
                load_config(env={}, overrides={"roles": rules})

    def test_secret_rules_accumulate_without_weakening_user_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = root / "user.toml"
            project = root / ".agent-workshop.toml"
            user.write_text(
                '[secret_guard]\nextra_patterns = ["first", "shared"]\n'
                'extra_blocked_filenames = ["one.key", "shared.key"]\n', encoding="utf-8",
            )
            project.write_text(
                '[secret_guard]\nextra_patterns = ["shared", "second", "second"]\n'
                'extra_blocked_filenames = ["two.key", "shared.key"]\n', encoding="utf-8",
            )
            options = dict(config_path=user, project_root=root, env={})
            guard = load_config(**options, overrides={"secret_guard": {
                "extra_patterns": ["third", "first"], "extra_blocked_filenames": [],
            }}).secret_guard
            self.assertEqual(guard.extra_patterns, ("first", "shared", "second", "third"))
            self.assertEqual(guard.extra_blocked_filenames, ("one.key", "shared.key", "two.key"))
            project.write_text(
                "[secret_guard]\nextra_patterns = []\nextra_blocked_filenames = []\n",
                encoding="utf-8",
            )
            self.assertEqual(load_config(**options).secret_guard,
                             load_config(config_path=user, env={}).secret_guard)
            for key in ("extra_patterns", "extra_blocked_filenames"):
                project.write_text(f"[secret_guard]\n{key} = false\n", encoding="utf-8")
                with self.subTest(key=key), self.assertRaisesRegex(ConfigError, key):
                    load_config(**options)

    def test_only_trusted_layers_can_reenable_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = root / "user.toml"
            user.write_text("[modules]\ncollab=false\nmemory=false\nroles=true\n", encoding="utf-8")
            (root / ".agent-workshop.toml").write_text(
                "[modules]\ncollab=true\nmemory=true\nroles=false\njobs=false\n", encoding="utf-8",
            )
            options = dict(project_root=root, config_path=user)
            self.assertEqual(load_config(env={}, **options).modules,
                             ModulesConfig(False, False, False, False))
            cfg = load_config(
                **options, env={"AGENT_WORKSHOP_MODULE_COLLAB": "on", "AGENT_WORKSHOP_MODULE_JOBS": "1"},
                overrides={"modules": {"memory": True, "roles": True}},
            )
            self.assertEqual(cfg.modules, ModulesConfig())

    def test_extra_args_cannot_expand_write_or_network_access(self) -> None:
        for args in (
            ("--add-dir", "."),
            ("--add-dir=../other",),
            ("-c", 'sandbox_workspace_write.writable_roots=["/tmp"]'),
            ('-c"writable_roots"=[]',),
            ("--config", "network_access=true"),
            ("--config=sandbox_workspace_write.network_access=true",),
        ):
            with self.subTest(args=args), self.assertRaises(PolicyError):
                validate_extra_args(args)
        safe = ("-c", 'model_reasoning_effort="high"')
        self.assertEqual(validate_extra_args(safe), safe)

    def test_modules_default_to_enabled(self) -> None:
        self.assertEqual(AppConfig(state_dir=Path("state")).modules, ModulesConfig(True, True, True))
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            cfg_file.write_text("", encoding="utf-8")
            self.assertEqual(load_config(config_path=cfg_file, env={}).modules, ModulesConfig())

    def test_modules_toml_overrides_and_boolean_env_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            cfg_file.write_text("[modules]\ncollab = false\nmemory = false\n", encoding="utf-8")
            default = ModulesConfig(collab=False, memory=False)
            self.assertEqual(load_config(config_path=cfg_file, env={}).modules, default)
            for name in ("collab", "memory", "roles", "jobs"):
                key = f"AGENT_WORKSHOP_MODULE_{name.upper()}"
                for value, expected in (
                    ("1", True), ("TrUe", True), (" YeS ", True), ("ON", True),
                    ("0", False), (" FaLsE ", False), ("nO", False), ("OFF", False),
                    ("", getattr(default, name)), (" \t", getattr(default, name)),
                ):
                    with self.subTest(key=key, value=value):
                        cfg = load_config(config_path=cfg_file, env={key: value})
                        self.assertIs(getattr(cfg.modules, name), expected)
                with self.subTest(key=key, value="maybe"), self.assertRaisesRegex(ConfigError, key):
                    load_config(config_path=cfg_file, env={key: "maybe"})

    def test_modules_reject_non_booleans_unknown_keys_and_non_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            for contents, field in (
                ('[modules]\ncollab = "false"\n', r"modules\.collab"),
                ("[modules]\nmemory = 1\n", r"modules\.memory"),
                ("[modules]\nroles = []\n", r"modules\.roles"),
                ("[modules]\njobs = 0\n", r"modules\.jobs"),
                ("[modules]\nunknown = true\n", r"modules\.unknown"),
                ("modules = false\n", r"\[modules\]"),
            ):
                with self.subTest(contents=contents), self.assertRaisesRegex(ConfigError, field):
                    cfg_file.write_text(contents, encoding="utf-8")
                    load_config(config_path=cfg_file, env={"AGENT_WORKSHOP_MODULE_COLLAB": "on"})

    def test_modules_jobs_defaults_true_with_toml_env_and_type_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            env = {"APPDATA": str(root / "appdata"), "XDG_CONFIG_HOME": str(root / "xdg")}
            cfg_file = project / ".agent-workshop.toml"

            self.assertIs(load_config(project_root=project, env=env).modules.jobs, True)
            legacy = "[modules]\ncollab = true\nmemory = true\nroles = false\n"
            cfg_file.write_text(legacy, encoding="utf-8")
            modules = load_config(project_root=project, env=env).modules
            self.assertEqual(modules, ModulesConfig(True, True, False))
            self.assertIs(modules.jobs, True)

            cfg_file.write_text(legacy + "jobs = false\n", encoding="utf-8")
            self.assertIs(load_config(project_root=project, env=env).modules.jobs, False)
            cfg = load_config(project_root=project, env={**env, "AGENT_WORKSHOP_MODULE_JOBS": "true"})
            self.assertIs(cfg.modules.jobs, True)

            with self.assertRaisesRegex(ConfigError, "AGENT_WORKSHOP_MODULE_JOBS"):
                load_config(project_root=project, env={**env, "AGENT_WORKSHOP_MODULE_JOBS": "maybe"})

            cfg_file.write_text('[modules]\njobs = "yes"\n', encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, r"modules\.jobs.*must be a boolean"):
                load_config(project_root=project, env=env)

    def test_missing_explicit_config_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.toml"
            with self.assertRaises(ConfigError):
                load_config(config_path=missing, env={})
            with self.assertRaises(ConfigError):
                load_config(env={"AGENT_WORKSHOP_CONFIG": str(missing)})

    def test_rejects_disallowed_sandbox_and_bad_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "bad_sandbox.toml"
            cfg_file.write_text(
                '[collab]\ndefault_sandbox = "danger-full-access"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(config_path=cfg_file, env={})

            broken_file = Path(tmp) / "broken.toml"
            broken_file.write_text("[collab\nbad = ", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=broken_file, env={})

    def test_collab_backends_table_loading_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "backends.toml"
            cfg_file.write_text(
                '[collab.backends.dsh]\n'
                'profile = "headless"\n'
                'patches = ["custom.yml"]\n'
                '[collab.backends.generic]\n'
                'command = ["python", "worker.py", "{cwd}"]\n',
                encoding="utf-8",
            )
            cfg = load_config(config_path=cfg_file, env={})
            self.assertEqual(cfg.collab.backends["dsh"]["profile"], "headless")
            self.assertEqual(cfg.collab.backends["dsh"]["patches"], ["custom.yml"])
            self.assertEqual(
                cfg.collab.backends["generic"]["command"],
                ["python", "worker.py", "{cwd}"],
            )

            bad_backends = Path(tmp) / "bad_backends.toml"
            bad_backends.write_text('[collab]\nbackends = "invalid"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=bad_backends, env={})


if __name__ == "__main__":
    unittest.main()
