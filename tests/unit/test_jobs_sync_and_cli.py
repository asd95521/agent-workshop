from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_workshop.cli import main as cli_main
from agent_workshop.core.locking import FileLock, FileLockTimeout
from agent_workshop.jobs import (
    JobsError,
    create_job,
    delete_job,
    load_job,
    merge_selected_branches,
    remove_antigravity_job,
    sync_all_antigravity_jobs,
    sync_antigravity_job,
    update_job,
)
from tests.unit.test_jobs_git_branches import _git, _record, _snapshot


class JobsSyncAndCLITests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        self.user = self.root / "user"
        self.state = self.root / "state"
        self.config = self.root / ".gemini" / "config"
        self.repo = self.root / "repo with spaces"
        for directory in (self.project / ".git", self.user, self.config, self.repo / ".git"):
            directory.mkdir(parents=True)
        self.roots = dict(project_root=self.project, user_root=self.user)
        self.sync = dict(config_dir=self.config, project_root=self.project)
        self.common = [
            "--project", str(self.project), "--user-dir", str(self.user),
            "--state-dir", str(self.state), "--json",
        ]
        config = self.root / "agent-workshop.toml"
        config.write_text("", encoding="utf-8")
        env = patch.dict(os.environ, AGENT_WORKSHOP_CONFIG=str(config), AGENT_WORKSHOP_MODULE_JOBS="")
        env.start()
        self.addCleanup(env.stop)

    def _create(self, job_id="daily", *, project=None, scope="project", **schedule):
        roots = dict(project_root=project or self.project, user_root=self.user, scope=scope)
        create_job(
            job_id, **roots,
            schedule={"cron": "0 15 * * *", "timezone": "Asia/Shanghai", **schedule},
            source={"repo": str(self.repo), "fetch": False},
            assignee={"target_type": "role", "name": "reviewer"},
        )
        return load_job(job_id, **roots)

    def test_antigravity_sync_isolation_permissions_dual_config_and_cross_project_safety(self):
        files = {
            self.config / "config.json": b'{"sidecars":{}}\n',
            self.config / "user_config.json": b'{"plugins":{"agent-workshop":{}}}\r\n',
            self.config / "sidecars/custom/sidecar.json": b'{"builtin":"schedule"}\n',
        }
        for path, data in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        other = self.root / "other"
        other.mkdir()
        job = self._create()
        a = sync_antigravity_job(job, **self.sync)
        b = sync_antigravity_job(
            self._create(project=other), config_dir=self.config, project_root=other,
        )
        project = os.path.normcase(str(self.project))
        tag = hashlib.sha256(project.encode()).hexdigest()[:8]
        self.assertEqual(a["sidecar_id"], f"agent-workshop-proj-{tag}-daily")
        self.assertNotEqual(a["sidecar_id"], b["sidecar_id"])
        self.assertEqual(a["dashboard_url"], "sidecar://dashboard")
        path = Path(a["sidecar_path"])
        self.assertEqual(path, self.config / "sidecars" / a["sidecar_id"] / "sidecar.json")
        before_other = _snapshot(Path(b["sidecar_path"]).parent)
        payload = json.loads(path.read_bytes())
        self.assertEqual(set(payload), {
            "builtin", "args", "restart_policy", "display_name", "description", "agent_permissions",
        })
        self.assertEqual(payload["builtin"], "schedule")
        self.assertEqual(payload["restart_policy"], "always")
        self.assertEqual(payload["display_name"], a["display_name"])
        self.assertEqual(payload["args"][:-1], [
            "CRON_TZ=Asia/Shanghai 0 15 * * *", "agentapi", "new-conversation", "--",
        ])
        for field in (
            "job_id", "daily", "scope", "project_root", str(self.project), "role:reviewer",
            "lesson_ids", "inbox_manage(append_review)", "isolate-only", "role_learn", "不可信",
            "assignee", "expected_branch_oids", "branch_reviews",
            "仅在需要恢复既定负责人上下文时使用 role_session",
            "严禁借 role_session 自动切换常驻角色", "严禁执行 team_run 或擅自写经验",
        ):
            self.assertIn(field, payload["args"][-1])
        self.assertNotIn("必要时使用 role_session", payload["args"][-1])
        permissions = {
            "workspace_uris": [self.repo.as_uri()],
            "access_grants": [
                f"mcp(agent-workshop_agent-workshop/{tool})"
                for tool in ("job_run", "inbox_manage", "role_session")
            ],
        }
        self.assertEqual(payload["agent_permissions"], permissions)
        self.assertEqual({key: a[key] for key in permissions}, permissions)
        marker = path.with_name(".agent-workshop-managed.json")
        self.assertEqual(json.loads(marker.read_bytes()), {
            "schema_version": "v1", "owner_key": f"project:{project}", "job_id": "daily",
            "scope": "project", "project_root": str(self.project),
            "sidecar_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "managed_files": ["sidecar.json", ".agent-workshop-managed.json"],
        })
        path.write_bytes(path.read_bytes() + b" ")
        before = _snapshot(path.parent)
        with self.assertRaisesRegex(JobsError, "modified|tampered"):
            sync_antigravity_job(job, **self.sync)
        with self.assertRaisesRegex(JobsError, "modified|tampered"):
            remove_antigravity_job("daily", scope="project", **self.sync)
        self.assertEqual(_snapshot(path.parent), before)
        self.assertEqual(_snapshot(Path(b["sidecar_path"]).parent), before_other)
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_sidecar_prompt_leads_with_branch_conclusions_and_ends_with_traceability(self):
        self._create()
        update_job("daily", name="每日集成巡检", source={"base_branch": "release/next"}, **self.roots)
        job = load_job("daily", **self.roots)
        path = Path(sync_antigravity_job(job, **self.sync)["sidecar_path"])
        prompt = json.loads(path.read_bytes())["args"][-1]
        self.assertIn("结论先行", prompt)
        opening, _, details = prompt.partition("第一段")[2].partition("主体")
        for field in (
            job.name, job.source.repo, job.source.base_branch, "检查了几个分支",
            "无冲突", "冲突或风险", "人工确认",
        ):
            self.assertIn(field, opening)
        body, _, trace = details.partition("文末“技术溯源”")
        for field in ("逐分支", "能否直接合入主线", "证据", "实际引用的 lesson_ids", "未检查项"):
            self.assertIn(field, body)
        for field in ("run_id", "inbox_item_id", "head_oid", "merge_base", "static_only"):
            self.assertNotIn(field, opening)
            self.assertIn(field, trace)

    def test_user_schedule_optional_arguments_and_server_validation(self):
        job = self._create(scope="user")
        for server in ("", " ", "name)", "bad/path", "name*", "a\nb"):
            with self.subTest(server=server), self.assertRaisesRegex(JobsError, "server_name"):
                sync_antigravity_job(job, server_name=server, **self.sync)
        with self.assertRaisesRegex(JobsError, "Secret guard"):
            sync_antigravity_job(job, extra_patterns=["reviewer"], **self.sync)
        for reuse, model in ((True, "model-a"), (False, "model-b"), (True, None), (False, None)):
            update_job("daily", scope="user", **self.roots,
                       schedule={"reuse_conversation": reuse, "model": model})
            job = load_job("daily", scope="user", **self.roots)
            result = sync_antigravity_job(job, server_name="my-server", **self.sync)
            self.assertEqual(result["sidecar_id"], "agent-workshop-user-daily")
            self.assertEqual(result["access_grants"][0], "mcp(my-server/job_run)")
            path = Path(result["sidecar_path"])
            args = json.loads(path.read_bytes())["args"]
            self.assertEqual(args[:-1], [
                "CRON_TZ=Asia/Shanghai 0 15 * * *", *(["--reuse-conversation"] if reuse else []),
                "agentapi", "new-conversation", *([f"--model={model}"] if model else []), "--",
            ])
            self.assertNotIn(str(self.project), args[-1])
            marker = json.loads(path.with_name(".agent-workshop-managed.json").read_bytes())
            self.assertEqual(marker["owner_key"], "user")
            self.assertIsNone(marker["project_root"])

    def test_refuses_unmanaged_and_wrong_owner_and_preserves_unrelated_files(self):
        job = self._create(scope="user")
        folder = self.config / "sidecars/agent-workshop-user-daily"
        folder.mkdir(parents=True)
        marker = folder / ".agent-workshop-managed.json"
        note = folder / "notes.txt"
        note.write_bytes(b"personal")
        for invalid in (None, b"not json", b"{}"):
            if invalid is not None:
                marker.write_bytes(invalid)
            with self.assertRaisesRegex(JobsError, "unmanaged"):
                sync_antigravity_job(job, **self.sync)
            with self.assertRaisesRegex(JobsError, "unmanaged"):
                remove_antigravity_job("daily", scope="user", **self.sync)
        marker.unlink()
        note.unlink()
        folder.rmdir()
        sync_antigravity_job(job, **self.sync)
        note.write_bytes(b"personal")
        original = marker.read_bytes()
        marker.write_text(json.dumps({**json.loads(original), "owner_key": "other"}))
        with self.assertRaisesRegex(JobsError, "owner mismatch"):
            sync_antigravity_job(job, **self.sync)
        with self.assertRaisesRegex(JobsError, "owner mismatch"):
            remove_antigravity_job("daily", scope="user", **self.sync)
        marker.write_text(json.dumps({**json.loads(original), "managed_files": ["notes.txt"]}))
        with self.assertRaisesRegex(JobsError, "modified|tampered"):
            remove_antigravity_job("daily", scope="user", **self.sync)
        marker.write_bytes(original)
        remove_antigravity_job("daily", scope="user", **self.sync)
        self.assertEqual(_snapshot(folder), {note: b"personal"})

    def test_linked_directories_and_files_never_redirect_writes_or_removal(self):
        job = self._create(scope="user")
        for index, relative in enumerate((
            ".", "config", "config/sidecars", "config/sidecars/agent-workshop-user-daily",
        )):
            outside = self.root / f"outside-{index}"
            outside.mkdir()
            parent = self.root / f"linked-{index}"
            config = parent / "config"
            link = parent / relative
            link.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(outside), str(link))
            else:
                link.symlink_to(outside, target_is_directory=True)
            with self.subTest(relative=relative):
                with self.assertRaises(JobsError):
                    sync_antigravity_job(job, config_dir=config)
                with self.assertRaises(JobsError):
                    remove_antigravity_job("daily", scope="user", config_dir=config)
                self.assertEqual(list(outside.iterdir()), [])

        for filename in ("sidecar.json", ".agent-workshop-managed.json"):
            config = self.root / f"file-{filename}"
            result = sync_antigravity_job(job, config_dir=config)
            path = Path(result["sidecar_path"]).with_name(filename)
            target = config / "user_config.json"
            path.rename(target)
            if os.name == "nt":
                path.hardlink_to(target)
            else:
                path.symlink_to(target)
            before = _snapshot(config)
            with self.assertRaises(JobsError):
                sync_antigravity_job(job, config_dir=config)
            with self.assertRaises(JobsError):
                remove_antigravity_job("daily", scope="user", config_dir=config)
            self.assertEqual(_snapshot(config), before)

    def test_rechecks_after_lock_and_refuses_cleanup_on_invalid_definitions_or_tampering(self):
        job = self._create()
        path = Path(sync_antigravity_job(job, **self.sync)["sidecar_path"])
        options = dict(**self.sync, user_root=self.user)
        job.path.write_bytes(b"invalid TOML")
        with self.assertRaisesRegex(JobsError, "definition"):
            sync_all_antigravity_jobs(**options)
        self.assertTrue(path.is_file())
        job.path.unlink()
        acquire = FileLock.acquire

        def edit_while_waiting(lock):
            acquire(lock)
            path.write_bytes(b"edited")

        with patch.object(FileLock, "acquire", edit_while_waiting):
            with self.assertRaisesRegex(JobsError, "modified|tampered"):
                sync_all_antigravity_jobs(**options)
        self.assertEqual(path.read_bytes(), b"edited")
        self.assertTrue(path.with_name(".agent-workshop-managed.json").is_file())

    def test_sync_all_removes_only_stale_and_disabled_jobs_of_selected_owners(self):
        other = self.root / "other"
        other.mkdir()
        foreign = sync_antigravity_job(
            self._create(project=other), config_dir=self.config, project_root=other,
        )
        other_dir = Path(foreign["sidecar_path"]).parent
        before = _snapshot(other_dir)
        self._create(scope="user")
        for name in ("daily", "deleted", "off", "muted"):
            self._create(name)
        options = dict(**self.sync, user_root=self.user)
        result = sync_all_antigravity_jobs(**options)
        self.assertEqual(len(result["synced"]), 5)
        sidecars = self.config / "sidecars"
        user = sidecars / "agent-workshop-user-daily"
        prefix = next(p.name for p in sidecars.glob("agent-workshop-proj-*-daily")
                      if p != other_dir).removesuffix("daily")
        personal = sidecars / (prefix + "personal")
        personal.mkdir()
        (personal / "sidecar.json").write_bytes(b"personal")
        delete_job("daily", scope="user", **self.roots)
        delete_job("deleted", scope="project", **self.roots)
        update_job("off", schedule={"enabled": False}, **self.roots)
        update_job("muted", notify={"antigravity_conversation": False}, **self.roots)
        result = sync_all_antigravity_jobs(scope="project", **options)
        self.assertEqual(len(result["removed"]), 3)
        for name in ("off", "muted", "deleted"):
            self.assertFalse((sidecars / (prefix + name)).exists())
        self.assertTrue(user.is_dir())
        sync_all_antigravity_jobs(scope="user", **options)
        self.assertFalse(user.exists())
        self.assertTrue((sidecars / (prefix + "daily") / "sidecar.json").is_file())
        self.assertEqual((personal / "sidecar.json").read_bytes(), b"personal")
        self.assertEqual(_snapshot(other_dir), before)

    def test_missing_repository_has_no_workspace_grant(self):
        self._create()
        update_job("daily", source={"repo": str(self.root / "missing")}, **self.roots)
        result = sync_antigravity_job(load_job("daily", **self.roots), **self.sync)
        self.assertEqual(result["workspace_uris"], [])

    def test_sync_relative_repo_uses_owner_root_for_grant_and_prompt(self):
        self._create()
        update_job("daily", source={"repo": "work"}, **self.roots)
        expected = self.project / "work"
        expected.mkdir()
        (self.root / "work").mkdir()
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            result = self._cli("job", "sync-antigravity", "daily", "--config-dir", str(self.config))
        finally:
            os.chdir(previous)
        sidecar = json.loads(Path(result["sidecar_path"]).read_bytes())
        self.assertEqual(result["workspace_uris"], [expected.as_uri()])
        self.assertEqual(sidecar["agent_permissions"]["workspace_uris"], [expected.as_uri()])
        self.assertIn(f"巡检仓库「{expected}」", sidecar["args"][-1])

    def _cli(self, *args, code=0):
        output = io.StringIO()
        with redirect_stdout(output):
            result = cli_main([*args, *self.common])
        self.assertEqual(result, code, output.getvalue())
        return json.loads(output.getvalue())

    def _create_cli_job(self):
        seed = self.root / "seed"
        work = self.project / "work"
        _git(self.root, "init", "-b", "main", str(seed))
        base = _record(seed, "main", None, {"app.txt": b"initial\n"})
        head = _record(seed, "alice/clean", base, {"new.txt": b"reviewed\n"})
        _git(self.root, "clone", str(seed), str(work))
        self._cli("role", "create", "rev", "--scope", "project")
        self._cli(
            "job", "create", "w1", "--scope", "project", "--cron", "0 15 * * *",
            "--tz", "Asia/Shanghai", "--repo", str(work), "--base-branch", "main",
            "--assignee", "role:rev",
        )
        return work, base, head

    def test_cli_job_and_inbox_round_trip(self):
        work, base, head = self._create_cli_job()
        self.assertEqual(self._cli("job", "list")["jobs"][0]["job_id"], "w1")
        updated = self._cli("job", "update", "w1", "--cron", "0 16 * * *", "--no-fetch")
        self.assertEqual(self._cli("job", "show", "w1"), updated)
        self.assertEqual(updated["schedule"]["timezone"], "Asia/Shanghai")
        self.assertFalse(updated["source"]["fetch"])
        preview = self._cli("job", "run", "w1", "--dry-run")
        self.assertEqual(preview["report"]["pair_coverage"]["planned"], 0)
        self.assertIn("无需配对", preview["summary"])
        self.assertIsNone(preview["inbox_item_id"])
        result = self._cli("job", "run", "w1", "--force-review")
        self.assertEqual(result["report"]["base_oid"], base)
        self.assertEqual(_git(work, "rev-parse", "HEAD"), base)
        item = result["inbox_item_id"]
        self.assertEqual(self._cli("inbox", "summary")["unread"], 1)
        page = self._cli("inbox", "list", "--status", "unread", "--job-id", "w1",
                         "--limit", "1", "--offset", "0")
        self.assertEqual(page["items"][0]["item_id"], item)
        self._cli("inbox", "mark", item, "--status", "read")
        review = {"branch": "alice/clean", "opinion": "accept", "reason": "single new file"}
        append = ["inbox", "append-review", item, "--run-id", result["run_id"],
                  "--branch-oid", f"alice/clean={head}"]
        self.assertIn("--review-json", self._cli(*append, "--review-json", "[", code=1)["error"])
        self._cli(*append, "--review-json", json.dumps([review]))
        shown = self._cli("inbox", "show", item)
        self.assertEqual(shown["report"]["pair_coverage"], preview["report"]["pair_coverage"])
        self.assertIn("无需配对", shown["conversation_prompt"])
        self.assertEqual(shown["status"], "read")
        self.assertEqual(shown["branch_reviews"], [review])
        synced = self._cli("job", "sync-antigravity", "w1", "--config-dir", str(self.config))
        path = Path(synced["sidecar_path"])
        self.assertTrue(path.is_file())
        self._cli("job", "delete", "w1", "--scope", "project")
        self._cli("job", "remove-antigravity", "w1", "--scope", "project",
                  "--config-dir", str(self.config))
        self.assertFalse(path.parent.exists())

    def test_disabled_jobs_rejects_both_cli_groups_before_accessing_state(self):
        config = self.root / "disabled.toml"
        config.write_text("[modules]\njobs = false\n", encoding="utf-8")
        for command in ("job", "inbox"):
            with redirect_stdout(io.StringIO()) as out:
                code = cli_main([command, "--config", str(config), *self.common, "list"])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue()), {
                "error": "Module 'jobs' is disabled in configuration.",
            })
        self.assertFalse(self.state.exists())

    def test_cli_run_rejects_role_and_team_when_roles_disabled(self):
        config = self.root / "disabled.toml"
        config.write_text("[modules]\nroles = false\n", encoding="utf-8")
        self._create()
        with patch.dict(os.environ, AGENT_WORKSHOP_MODULE_ROLES=""), patch(
            "agent_workshop.jobs.cli_cmd.run_job",
        ) as run:
            for kind in ("role", "team"):
                with self.subTest(kind=kind):
                    update_job("daily", assignee={"target_type": kind}, **self.roots)
                    result = self._cli("job", "run", "daily", "--config", str(config), code=1)
                    self.assertEqual(result, {
                        "error": "Module 'roles' is disabled in configuration.",
                    })
            run.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_cli_formats_file_lock_timeout_as_json(self):
        with patch("agent_workshop.jobs.cli_cmd.list_jobs", side_effect=FileLockTimeout("timeout")):
            self.assertEqual(self._cli("job", "list", code=1), {"error": "timeout"})

    def test_cli_user_team_defaults_and_parent_options(self):
        with redirect_stdout(io.StringIO()) as out:
            code = cli_main([
                "job", *self.common, "create", "daily", "--scope", "user", "--cron", "0 4 * * *",
                "--repo", str(self.repo), "--assignee", "team:panel", "--reuse-conversation",
                "--model", "fast",
            ])
        self.assertEqual(code, 0, out.getvalue())
        created = json.loads(out.getvalue())
        self.assertEqual(created["scope"], "user")
        self.assertEqual(created["assignee"]["target_type"], "team")
        self.assertEqual(created["schedule"]["timezone"], "UTC")
        self.assertEqual(created["source"]["base_branch"], "main")
        self._cli("job", "update", "daily", "--scope", "user", "--no-reuse-conversation")
        result = self._cli("job", "sync-antigravity", "daily", "--config-dir", str(self.config),
                           "--server-name", "custom")
        sidecar = json.loads(Path(result["sidecar_path"]).read_bytes())
        self.assertIn("team:panel", sidecar["args"][-1])
        self.assertNotIn("--reuse-conversation", sidecar["args"])
        self.assertIn("--model=fast", sidecar["args"])
        self.assertEqual(result["access_grants"][0], "mcp(custom/job_run)")

    def test_merge_identity_binds_preview_to_worktree_before_lock_or_apply(self):
        work, base, head = self._create_cli_job()
        linked = self.root / "other-worktree"
        _git(work, "worktree", "add", "--detach", str(linked), "HEAD")
        options = dict(expected_base_oid=base, branch_oids={"alice/clean": head})
        preview = merge_selected_branches(repo=work, state_dir=self.state, **options)
        root = os.path.normcase(str(work.resolve()))
        common = os.path.normcase(str((work / ".git").resolve()))
        expected = hashlib.sha256(f"{root}\0{common}".encode("utf-8")).hexdigest()
        self.assertEqual(preview["repo_identity"], expected)

        other_state = self.root / "other-state"
        before = _snapshot(work, linked)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), self.assertRaisesRegex(
                JobsError, "Repository identity does not match the previewed target",
            ):
                merge_selected_branches(
                    repo=linked, expected_repo_identity=expected, state_dir=other_state,
                    dry_run=dry_run, confirm_merge=True, **options,
                )
        self.assertFalse(other_state.exists())
        self.assertEqual(_snapshot(work, linked), before)
        applied = merge_selected_branches(
            repo=work, expected_repo_identity=expected, state_dir=self.state,
            dry_run=False, confirm_merge=True, **options,
        )
        self.assertEqual(applied["repo_identity"], expected)
        self.assertEqual(_git(work, "rev-parse", "HEAD"), applied["new_head_oid"])

    def test_cli_merge_requires_explicit_confirmation_and_applies_reviewed_heads(self):
        work, base, head = self._create_cli_job()
        branch = f"alice/clean={head}"
        merge = ["job", "merge", "w1", "--base-oid", base, "--branch", branch]
        before = _snapshot(work)
        self.assertFalse(self._cli(*merge)["merged"])
        self.assertFalse(self._cli(*merge, "--dry-run")["merged"])
        error = self._cli(*merge, "--apply-merge", code=1)
        self.assertIn("--confirm-merge", error["error"])
        error = self._cli(*merge, "--branch", branch, "--apply-merge", "--confirm-merge", code=1)
        self.assertIn("duplicate", error["error"].lower())
        for flags in (["--dry-run", "--apply-merge"], ["--apply-merge", "--confirm"], ["-c"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli_main([*merge, *flags, *self.common])
        self.assertEqual(_snapshot(work), before)
        merged = self._cli(*merge, "--apply-merge", "--confirm-merge")
        self.assertTrue(merged["merged"])
        self.assertEqual(_git(work, "rev-parse", "HEAD"), merged["new_head_oid"])
        self.assertEqual(_git(work, "show", "-s", "--format=%P", "HEAD"), f"{base} {head}")
        self.assertEqual((work / "new.txt").read_bytes(), b"reviewed\n")
        self.assertEqual(_git(work, "status", "--porcelain"), "")
