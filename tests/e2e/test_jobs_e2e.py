"""端到端验证分支巡检、专员纠错、收件箱评审和人工确认合并。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from agent_workshop.jobs import (
    DEFAULT_SERVER_NAME,
    JobsError,
    append_review,
    create_job,
    get_inbox_item,
    inbox_summary,
    load_job,
    merge_selected_branches,
    run_job,
    sync_antigravity_job,
)
from agent_workshop.roles import create_role, record_lesson
from tests.unit.test_jobs_git_branches import _git, _record, _snapshot


class JobsE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.project = root / "project"
        self.user = root / "user"
        self.state = root / "state"
        self.config = root / "antigravity"
        self.remote = root / "remote.git"
        self.work = self.project / "work"
        for directory in (self.project, self.user, self.config):
            directory.mkdir()
        self.roots = dict(project_root=self.project, user_root=self.user)
        self.options = dict(**self.roots, state_dir=self.state)

        home = str(self.user)
        stack.enter_context(patch.dict(
            os.environ, HOME=home, USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home,
            XDG_CONFIG_HOME=home, XDG_STATE_HOME=home, AGENT_WORKSHOP_USER_AGENTS_DIR=home,
            TMPDIR=str(root), TMP=str(root), TEMP=str(root),
        ))
        # tempfile 会缓存首次解析的目录，巡检的裸仓和 hooks 也应在本次测试目录内。
        stack.enter_context(patch.object(tempfile, "tempdir", str(root)))

        seed = root / "seed"
        _git(root, "init", "-b", "main", str(seed))
        self.initial = _record(seed, "main", None, {"shared.txt": b"initial\n"})
        _git(root, "clone", "--bare", str(seed), str(self.remote))
        _git(root, "clone", str(self.remote), str(self.work))

        # 由裸仓拉取全部分支，让主工作区和 origin/main 都停留在初始提交。
        self.tips = {
            "alice/clean": _record(seed, "alice/clean", self.initial, {"alice.txt": b"ok\n"}),
            "bob/conflict": _record(seed, "bob/conflict", self.initial, {"shared.txt": b"bob\n"}),
        }
        self.base = _record(seed, "main", self.initial, {"shared.txt": b"main v2\n"})
        _git(self.remote, "fetch", "origin", "refs/heads/*:refs/heads/*")

        docs = self.project / "docs"
        docs.mkdir()
        (docs / "review.md").write_text("按分支记录冲突路径。\n", encoding="utf-8")
        self.knowledge = {
            "name": "review-guide", "path": "docs", "index_file": "review.md",
            "summary": "分支评审规范",
        }
        role = create_role(
            "code-reviewer", scope="project", sandbox="read-only", **self.roots,
            role_md="只读审查分支，禁止修改工作区。", skills=["branch-review"],
            knowledge=[self.knowledge],
        )
        self.assertEqual(role["default_sandbox"], "read-only")
        self.role_file = Path(role["path"]) / "ROLE.md"
        self.original_role = self.role_file.read_bytes()
        stack.callback(self.role_file.chmod, self.role_file.stat().st_mode)
        self.role_file.chmod(0o444)
        lesson = record_lesson(
            "code-reviewer", trigger="巡检特性分支", rule="逐分支核对基线。",
            reason="主线可能已经前进。", **self.options,
        )
        self.assertEqual(lesson["lesson_id"], "L001")
        create_job(
            "daily", name="每日分支巡检", scope="project", **self.roots,
            schedule={"cron": "0 9 * * *", "timezone": "UTC"},
            source={"kind": "git-branches", "repo": str(self.work), "fetch": True},
            assignee={"target_type": "role", "name": "code-reviewer", "scope": "project"},
        )

    def _work_snapshot(self) -> dict:
        return {
            "head": _git(self.work, "rev-parse", "HEAD"),
            "status": _git(self.work, "--no-optional-locks", "status", "--porcelain"),
            "refs": _git(self.work, "for-each-ref", "--format=%(refname) %(objectname) %(symref)"),
            "files": _snapshot(self.work),  # 也覆盖索引、对象库和 FETCH_HEAD。
        }

    def _inspect(self, *, force_review: bool, unread: int) -> dict:
        run = run_job("daily", dry_run=False, force_review=force_review, **self.options)
        self.assertEqual(self._work_snapshot(), self.before)
        self.assertEqual(inbox_summary(state_dir=self.state)["unread"], unread)
        item = get_inbox_item(run["inbox_item_id"], state_dir=self.state)
        self.assertEqual(item["run_id"], run["run_id"])
        self.assertEqual(item["status"], "unread")
        report = item["report"]
        self.assertEqual(report["base_oid"], self.base)
        branches = {b["branch"]: b for b in report["branches"]}
        self.assertEqual({k: b["head_oid"] for k, b in branches.items()}, self.tips)
        self.assertEqual(branches["alice/clean"]["merge_status"], "clean")
        self.assertEqual(branches["alice/clean"]["conflict_paths"], [])
        self.assertEqual(branches["bob/conflict"]["merge_status"], "conflict")
        self.assertEqual(branches["bob/conflict"]["conflict_paths"], ["shared.txt"])
        self.assertEqual(report["pair_coverage"]["skipped_base_conflict"], 1)
        self.assertIn("配对检查 0/1", run["summary"])
        self.assertIn("1 组因基线问题跳过。", report["uncertainties"])
        self.assertIn("尚未判定", item["conversation_prompt"])
        return item

    def _sync_and_check_sidecar(self) -> None:
        sentinels = {
            self.config / "config.json": b'{"sidecars": {}}\r\n',
            self.config / "user_config.json": b'{ "user": "unchanged" }\n',
        }
        for path, data in sentinels.items():
            path.write_bytes(data)
        job = load_job("daily", scope="project", **self.roots)
        sync = sync_antigravity_job(job, config_dir=self.config, project_root=self.project)
        for path, data in sentinels.items():
            self.assertEqual(path.read_bytes(), data)
        path = Path(sync["sidecar_path"])
        self.assertEqual(path, self.config / "sidecars" / sync["sidecar_id"] / "sidecar.json")
        sidecar = json.loads(path.read_bytes())
        self.assertEqual(sidecar["display_name"], "每日分支巡检")
        self.assertEqual(sidecar["builtin"], "schedule")
        self.assertEqual(sidecar["args"][:-1], [
            "CRON_TZ=UTC 0 9 * * *", "agentapi", "new-conversation", "--",
        ])
        prompt = sidecar["args"][-1]
        for field in (
            "job_run(job_id=daily, scope=project", str(self.project), "role:code-reviewer",
            "isolate-only", "inbox_manage(append_review)", "expected_branch_oids",
        ):
            self.assertIn(field, prompt)
        # 精确核对授权以排除 job_manage（合并）和 role_learn，提示词中的禁令不属于授权。
        self.assertEqual(sidecar["agent_permissions"], {
            "workspace_uris": [self.work.as_uri()],
            "access_grants": [
                f"mcp({DEFAULT_SERVER_NAME}/{tool})"
                for tool in ("job_run", "inbox_manage", "role_session")
            ],
        })

    def test_inspect_learn_review_and_merge_only_approved_branch(self) -> None:
        self.before = self._work_snapshot()
        self.assertEqual(self.before["head"], self.initial)
        self.assertEqual(self.before["status"], "")
        self.assertEqual(_git(self.work, "rev-parse", "origin/main"), self.initial)
        first = self._inspect(force_review=False, unread=1)
        context = first["report"]["assignee_context"]
        self.assertEqual(context["name"], "code-reviewer")
        self.assertEqual(context["scope"], "project")
        self.assertEqual(context["skills"], ["branch-review"])
        self.assertEqual(context["knowledge_sources"], [self.knowledge])
        self.assertEqual(context["recalled_lesson_ids"], ["L001"])
        prompt = context["members_context"][0]["prompt"]
        self.assertIn("只读审查分支", prompt)
        self.assertIn("逐分支核对基线。", prompt)

        self._sync_and_check_sidecar()
        skipped = run_job("daily", dry_run=False, **self.options)
        self.assertFalse(skipped["has_changes"])
        self.assertIsNone(skipped["inbox_item_id"])
        self.assertEqual(inbox_summary(state_dir=self.state)["unread"], 1)

        correction = record_lesson(
            "code-reviewer", trigger="shared.txt 与主线冲突", rule="列出冲突路径并隔离该分支。",
            reason="避免覆盖主线上的修改。", **self.options,
        )
        self.assertEqual(correction["lesson_id"], "L002")
        latest = self._inspect(force_review=True, unread=2)
        self.assertNotEqual(latest["run_id"], first["run_id"])
        self.assertNotEqual(latest["item_id"], first["item_id"])
        report = latest["report"]
        context = report["assignee_context"]
        self.assertEqual(context["recalled_lesson_ids"], ["L001", "L002"])
        self.assertIn("列出冲突路径并隔离该分支。", context["members_context"][0]["prompt"])
        self.assertEqual(self.role_file.read_bytes(), self.original_role)

        tips = {b["branch"]: b["head_oid"] for b in report["branches"]}
        reviews = [
            {"branch": "alice/clean", "opinion": "approve", "reason": "新增文件与主线无冲突。",
             "cited_lesson_ids": ["L001"]},
            {"branch": "bob/conflict", "opinion": "hold", "reason": "shared.txt 冲突，继续隔离。",
             "cited_lesson_ids": ["L002"]},
        ]
        append_review(
            latest["item_id"], run_id=latest["run_id"], expected_branch_oids=tips,
            branch_reviews=reviews, state_dir=self.state,
        )
        reviewed = get_inbox_item(latest["item_id"], state_dir=self.state)
        self.assertEqual(reviewed["review_stage"], "reviewed")
        self.assertEqual(reviewed["branch_reviews"], reviews)
        self.assertEqual(reviewed["cited_lesson_ids"], ["L001", "L002"])
        self.assertEqual(get_inbox_item(first["item_id"], state_dir=self.state), first)

        selection = dict(
            repo=self.work, state_dir=self.state, expected_base_oid=report["base_oid"],
            branch_oids={"alice/clean": tips["alice/clean"]},
        )
        preview = merge_selected_branches(dry_run=True, **selection)
        self.assertTrue(preview["can_merge"])
        self.assertFalse(preview["merged"])
        self.assertEqual(preview["branches"], ["alice/clean"])
        self.assertEqual(self._work_snapshot(), self.before)
        with self.assertRaisesRegex(JobsError, "confirm_merge"):
            merge_selected_branches(dry_run=False, **selection)
        self.assertEqual(self._work_snapshot(), self.before)

        merged = merge_selected_branches(dry_run=False, confirm_merge=True, **selection)
        self.assertTrue(merged["merged"])
        self.assertEqual(_git(self.work, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(_git(self.work, "rev-parse", "HEAD"), merged["new_head_oid"])
        parents = _git(self.work, "show", "-s", "--format=%P", "HEAD").split()
        self.assertEqual(parents, [self.base, self.tips["alice/clean"]])
        self.assertEqual((self.work / "alice.txt").read_bytes(), b"ok\n")
        self.assertEqual((self.work / "shared.txt").read_bytes(), b"main v2\n")
        self.assertEqual(_git(self.work, "status", "--porcelain"), "")
        bob = self.tips["bob/conflict"]
        self.assertNotIn(bob, _git(self.work, "rev-list", "HEAD").splitlines())
        self.assertEqual(_git(self.remote, "rev-parse", "refs/heads/bob/conflict"), bob)
        self.assertEqual(_git(self.remote, "rev-parse", "refs/heads/main"), self.base)
