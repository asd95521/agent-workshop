"""End-to-end tests for the `collab` module using temporary Git repos and stub workers."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_workshop.cli import main
from agent_workshop.collab.engine import (
    CollabError,
    apply_task,
    cleanup_task,
    get_task_status,
    list_tasks,
    resume_task,
    review_task,
    start_task,
)
from agent_workshop.core.config import load_config
from agent_workshop.core.git_ops import run_git


def _init_sample_repo(repo_dir: Path) -> str:
    run_git(repo_dir, ["init", "-b", "main"])
    run_git(repo_dir, ["config", "user.name", "E2E User"])
    run_git(repo_dir, ["config", "user.email", "e2e@example.invalid"])
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Sample\n", encoding="utf-8")
    run_git(repo_dir, ["add", "."])
    tree = run_git(repo_dir, ["write-tree"]).stdout.strip()
    base = run_git(repo_dir, ["commit-tree", tree, "-m", "initial fixture"]).stdout.strip()
    run_git(repo_dir, ["update-ref", "HEAD", base])
    return base


def _write_stub_worker(script_path: Path) -> None:
    script = '''\
import json
import os
import subprocess
import sys
from pathlib import Path

prompt = sys.stdin.read()
cwd = Path(sys.argv[1])
mode = os.environ.get("STUB_MODE", "normal")
session_id = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else "stub-session-001"

if mode == "normal":
    (cwd / "src" / "app.py").write_text("VALUE = 2\\n", encoding="utf-8")
    (cwd / "src" / "new_mod.py").write_text("NAME = 'v1'\\n", encoding="utf-8")
    msg = "updated app.py and created new_mod.py"
elif mode == "resume_fix":
    (cwd / "src" / "app.py").write_text("VALUE = 3\\n", encoding="utf-8")
    msg = "applied review fix"
elif mode == "out_of_scope":
    (cwd / "src" / "app.py").write_text("VALUE = 2\\n", encoding="utf-8")
    (cwd / "README.md").write_text("OUT OF SCOPE EDIT\\n", encoding="utf-8")
    msg = "touched README too"
elif mode == "rename":
    (cwd / "README.md").rename(cwd / "src" / "README.md")
    msg = "moved README into src"
elif mode == "tamper":
    with (cwd / ".git").open("ab") as gitfile:
        gitfile.write(b"\\n")
    msg = "modified the worktree gitfile"
elif mode == "auto_commit":
    (cwd / "src" / "app.py").write_text("VALUE = 99\\n", encoding="utf-8")
    def git(*args):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()
    git("add", "src/app.py")
    head = git("commit-tree", git("write-tree"), "-p", "HEAD", "-m", "unauthorized worker commit")
    git("update-ref", "HEAD", head)
    msg = "committed directly"
elif mode == "binary":
    (cwd / "src" / "blob.bin").write_bytes(b"\\x00\\x01\\x02\\xff\\xfe")
    msg = "wrote binary asset"
elif mode == "readonly":
    msg = f"analyzed {cwd.name}: prompt_len={len(prompt)}"
else:
    msg = "noop"

print(json.dumps({"session_id": session_id, "usage": {"total_tokens": 12}, "last_message": msg}))
'''
    script_path.write_text(script, encoding="utf-8")


def _make_config(state_dir: Path, worker_script: Path, stub_mode: str = "normal"):
    return load_config(
        env={},
        overrides={
            "state_dir": str(state_dir),
            "collab": {
                "default_backend": "generic",
                "backends": {
                    "generic": {
                        "command": [sys.executable, str(worker_script), "{cwd}"],
                        "resume_command": [sys.executable, str(worker_script), "{cwd}", "{session_id}"],
                    }
                },
            },
        },
    )


class CollabE2ETests(unittest.TestCase):
    def test_full_six_step_lifecycle_and_cli_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            base_sha = _init_sample_repo(repo)
            state_dir = root / "state"
            worker = root / "stub_worker.py"
            _write_stub_worker(worker)

            cfg_file = root / "agent-workshop.toml"
            cfg_file.write_text(
                f'state_dir = {json.dumps(str(state_dir))}\n'
                "[collab]\n"
                'default_backend = "generic"\n'
                "[collab.backends.generic]\n"
                f'command = [{json.dumps(sys.executable)}, {json.dumps(str(worker))}, "{{cwd}}"]\n'
                f'resume_command = [{json.dumps(sys.executable)}, {json.dumps(str(worker))}, "{{cwd}}", "{{session_id}}"]\n',
                encoding="utf-8",
            )

            # 1. Start via CLI --json
            out = io.StringIO()
            with redirect_stdout(out):
                rc = main(
                    [
                        "collab",
                        "start",
                        "--repo",
                        str(repo),
                        "--name",
                        "feat",
                        "--allow-path",
                        "src/",
                        "--prompt",
                        "Implement VALUE=2",
                        "--config",
                        str(cfg_file),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            start_payload = json.loads(out.getvalue())
            task_id = start_payload["task_id"]
            self.assertEqual(start_payload["mode"], "worktree")
            self.assertEqual(start_payload["session_id"], "stub-session-001")
            # Main working tree remains clean before apply
            self.assertEqual((repo / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

            # 2. Review via CLI --strict-scope --json
            out_rev = io.StringIO()
            with redirect_stdout(out_rev):
                rc_rev = main(
                    [
                        "collab",
                        "review",
                        task_id,
                        "--strict-scope",
                        "--config",
                        str(cfg_file),
                        "--json",
                    ]
                )
            self.assertEqual(rc_rev, 0)
            rev_payload = json.loads(out_rev.getvalue())
            self.assertTrue(rev_payload["passed_checks"])
            self.assertEqual(sorted(rev_payload["changed_files"]), ["src/app.py", "src/new_mod.py"])
            reviewed_hash = hashlib.sha256(rev_payload["patch"].encode("utf-8")).hexdigest()
            self.assertEqual(rev_payload["patch_sha256"], reviewed_hash)

            # 3. Resume in same worktree/session
            cfg = load_config(config_path=cfg_file, env={})
            old_mode = __import__("os").environ.get("STUB_MODE")
            __import__("os").environ["STUB_MODE"] = "resume_fix"
            try:
                resumed = resume_task(config=cfg, task_id=task_id, prompt="Change VALUE to 3")
            finally:
                if old_mode is None:
                    __import__("os").environ.pop("STUB_MODE", None)
                else:
                    __import__("os").environ["STUB_MODE"] = old_mode
            self.assertEqual(resumed["run"]["index"], 2)

            # 4. The pre-resume review is stale, including for a dry run.
            for dry_run in (True, False):
                with self.assertRaisesRegex(CollabError, "SHA-256 mismatch"):
                    apply_task(config=cfg, task_id=task_id, dry_run=dry_run,
                               expected_patch_sha256=reviewed_hash)
            self.assertFalse((state_dir / "tasks" / task_id / "final.patch").exists())
            current = review_task(config=cfg, task_id=task_id, stat_only=True)
            self.assertIsNone(current["patch"])
            self.assertNotEqual(current["patch_sha256"], reviewed_hash)
            dry = apply_task(config=cfg, task_id=task_id, dry_run=True,
                             expected_patch_sha256=current["patch_sha256"])
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["applied"])
            self.assertEqual(dry["patch_sha256"], current["patch_sha256"])
            self.assertEqual(dry["patch_sha256"],
                             hashlib.sha256(Path(dry["patch_path"]).read_bytes()).hexdigest())
            self.assertNotIn("applied_patch_sha256", get_task_status(config=cfg, task_id=task_id))
            self.assertEqual((repo / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

            # 5. Real apply leaves changes unstaged with no new commit
            applied = apply_task(config=cfg, task_id=task_id, dry_run=False,
                                 expected_patch_sha256=dry["patch_sha256"])
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["patch_sha256"], dry["patch_sha256"])
            meta = get_task_status(config=cfg, task_id=task_id)
            self.assertEqual(meta["applied_patch_sha256"], applied["patch_sha256"])
            self.assertEqual((repo / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 3\n")
            self.assertEqual((repo / "src" / "new_mod.py").read_text(encoding="utf-8"), "NAME = 'v1'\n")
            self.assertEqual(run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(), base_sha)
            staged = run_git(repo, ["diff", "--cached", "--name-only"]).stdout.strip()
            self.assertEqual(staged, "")

            # 6. Cleanup & list/status
            cleaned = cleanup_task(config=cfg, task_id=task_id)
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(Path(start_payload["worktree_path"]).exists())
            self.assertEqual(len(list_tasks(config=cfg)), 1)
            self.assertEqual(get_task_status(config=cfg, task_id=task_id)["status"], "cleaned")

            purged = cleanup_task(config=cfg, task_id=task_id, purge=True)
            self.assertTrue(purged["purged"])
            self.assertEqual(list_tasks(config=cfg), [])

    def test_scope_violation_blocks_strict_review_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _init_sample_repo(repo)
            state_dir = root / "state"
            worker = root / "stub_worker.py"
            _write_stub_worker(worker)

            cfg_file = root / "cfg.toml"
            cfg_file.write_text(
                f'state_dir = {json.dumps(str(state_dir))}\n'
                "[collab]\n"
                'default_backend = "generic"\n'
                "[collab.backends.generic]\n"
                f'command = [{json.dumps(sys.executable)}, {json.dumps(str(worker))}, "{{cwd}}"]\n',
                encoding="utf-8",
            )
            cfg = load_config(config_path=cfg_file, env={})

            os_mod = __import__("os")
            prev = os_mod.environ.get("STUB_MODE")
            os_mod.environ["STUB_MODE"] = "out_of_scope"
            try:
                started = start_task(
                    config=cfg,
                    repo=repo,
                    prompt="Edit src/app.py only",
                    allow_paths=["src/"],
                )
            finally:
                if prev is None:
                    os_mod.environ.pop("STUB_MODE", None)
                else:
                    os_mod.environ["STUB_MODE"] = prev

            task_id = started["task_id"]
            out = io.StringIO()
            with redirect_stdout(out):
                rc = main(["collab", "review", task_id, "--strict-scope", "--config", str(cfg_file), "--json"])
            self.assertEqual(rc, 2)
            rev = json.loads(out.getvalue())
            self.assertEqual(rev["scope_violations"], ["README.md"])
            self.assertFalse(rev["passed_checks"])

            with self.assertRaises(CollabError):
                apply_task(config=cfg, task_id=task_id)

            # Unapplied worktree changes cannot be cleaned without --force
            with self.assertRaises(CollabError):
                cleanup_task(config=cfg, task_id=task_id, force=False)
            cleanup_task(config=cfg, task_id=task_id, force=True, purge=True)

    def test_rename_into_scope_cannot_hide_an_out_of_scope_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _init_sample_repo(repo)
            run_git(repo, ["config", "diff.renames", "true"])
            worker = root / "worker.py"
            _write_stub_worker(worker)
            cfg = _make_config(root / "state", worker)
            with patch.dict(os.environ, STUB_MODE="rename"):
                started = start_task(config=cfg, repo=repo, prompt="move", allow_paths=["src/"])
            task = dict(config=cfg, task_id=started["task_id"])
            checked = review_task(**task)
            self.assertCountEqual(checked["changed_files"], ["README.md", "src/README.md"])
            self.assertEqual(checked["scope_violations"], ["README.md"])
            self.assertFalse(checked["passed_checks"])
            self.assertNotIn("rename from", checked["patch"])
            with self.assertRaisesRegex(CollabError, "outside --allow-path"):
                apply_task(**task)
            self.assertTrue((repo / "README.md").is_file())
            self.assertFalse((repo / "src" / "README.md").exists())
            cleanup_task(**task, force=True, purge=True)

    def test_tampered_gitfile_and_foreign_common_dir_block_all_operations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _init_sample_repo(repo)
            worker = root / "worker.py"
            _write_stub_worker(worker)
            cfg = _make_config(root / "state", worker)
            with patch.dict(os.environ, STUB_MODE="tamper"):
                started = start_task(config=cfg, repo=repo, prompt="inspect")
            stderr = Path(started["run"]["stderr_path"]).read_text(encoding="utf-8")
            self.assertEqual(started["status"], "completed", stderr)
            task = dict(config=cfg, task_id=started["task_id"])
            gitfile = Path(started["worktree_path"]) / ".git"
            original = gitfile.read_bytes()[:-1]
            meta = get_task_status(**task)
            self.assertEqual(meta["worktree_git_sha256"], hashlib.sha256(original).hexdigest())

            def assert_blocked(error):
                for operation, options in (
                    (review_task, {}),
                    (apply_task, {}),
                    (cleanup_task, {"force": True, "purge": True}),
                ):
                    with self.subTest(operation=operation.__name__, error=error):
                        with self.assertRaisesRegex(CollabError, error):
                            operation(**task, **options)
                        self.assertTrue(gitfile.is_file())

            assert_blocked(r"\.git file changed")
            # Older metadata has no digest, but still requires the correct common directory.
            del meta["worktree_git_sha256"]
            (gitfile.parent.parent / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            foreign = root / "foreign"
            foreign.mkdir()
            run_git(foreign, ["init", "-b", "main"])

            def replace_gitfile(contents):
                # Git for Windows can mark .git hidden, which prevents opening it with "wb".
                with gitfile.open("r+b") as handle:
                    handle.write(contents)
                    handle.truncate()

            replace_gitfile(f"gitdir: {(foreign / '.git').as_posix()}\n".encode())
            assert_blocked("common directory")
            replace_gitfile(original)
            self.assertEqual(review_task(**task)["patch_sha256"], "")
            self.assertFalse(apply_task(**task, expected_patch_sha256="")["applied"])
            cleanup_task(**task, purge=True)

    def test_worker_auto_commit_triggers_policy_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _init_sample_repo(repo)
            state_dir = root / "state"
            worker = root / "stub_worker.py"
            _write_stub_worker(worker)
            cfg = _make_config(state_dir, worker)

            os_mod = __import__("os")
            prev = os_mod.environ.get("STUB_MODE")
            os_mod.environ["STUB_MODE"] = "auto_commit"
            try:
                started = start_task(config=cfg, repo=repo, prompt="edit", allow_paths=["src/"])
            finally:
                if prev is None:
                    os_mod.environ.pop("STUB_MODE", None)
                else:
                    os_mod.environ["STUB_MODE"] = prev

            rev = review_task(config=cfg, task_id=started["task_id"])
            self.assertFalse(rev["passed_checks"])
            self.assertEqual(len(rev["policy_violations"]), 1)
            self.assertIn("[POLICY VIOLATION]", rev["policy_violations"][0])
            cleanup_task(config=cfg, task_id=started["task_id"], force=True, purge=True)

    def test_binary_file_diff_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _init_sample_repo(repo)
            state_dir = root / "state"
            worker = root / "stub_worker.py"
            _write_stub_worker(worker)
            cfg = _make_config(state_dir, worker)

            os_mod = __import__("os")
            prev = os_mod.environ.get("STUB_MODE")
            os_mod.environ["STUB_MODE"] = "binary"
            try:
                started = start_task(config=cfg, repo=repo, prompt="write bin", allow_paths=["src/"])
            finally:
                if prev is None:
                    os_mod.environ.pop("STUB_MODE", None)
                else:
                    os_mod.environ["STUB_MODE"] = prev

            task = dict(config=cfg, task_id=started["task_id"])
            reviewed = review_task(**task)
            applied = apply_task(**task, expected_patch_sha256=reviewed["patch_sha256"])
            self.assertEqual(applied["patch_sha256"], reviewed["patch_sha256"])
            self.assertEqual((repo / "src" / "blob.bin").read_bytes(), b"\x00\x01\x02\xff\xfe")
            blob = Path(started["worktree_path"]) / "src" / "blob.bin"
            blob.write_bytes(b"\x00new work")
            with self.assertRaisesRegex(CollabError, "changed after apply.*--force"):
                cleanup_task(**task, purge=True)
            self.assertEqual(blob.read_bytes(), b"\x00new work")
            self.assertEqual(get_task_status(**task)["status"], "applied")
            cleanup_task(**task, force=True, purge=True)
            self.assertFalse(blob.exists())

    def test_non_git_directory_read_only_and_allow_in_place_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain_dir = root / "plain_project"
            plain_dir.mkdir()
            (plain_dir / "note.txt").write_text("hi\n", encoding="utf-8")
            state_dir = root / "state"
            worker = root / "stub_worker.py"
            _write_stub_worker(worker)
            cfg = _make_config(state_dir, worker)

            # Default workspace-write on non-Git dir is blocked without allow_in_place
            with self.assertRaises(CollabError):
                start_task(config=cfg, repo=plain_dir, prompt="edit", sandbox="workspace-write")

            os_mod = __import__("os")
            prev = os_mod.environ.get("STUB_MODE")
            os_mod.environ["STUB_MODE"] = "readonly"
            try:
                ro = start_task(config=cfg, repo=plain_dir, prompt="inspect", sandbox="read-only")
                self.assertEqual(ro["mode"], "read-only-direct")
                self.assertEqual(review_task(config=cfg, task_id=ro["task_id"])["patch_sha256"], "")

                in_place = start_task(
                    config=cfg,
                    repo=plain_dir,
                    prompt="inspect in place",
                    sandbox="workspace-write",
                    allow_in_place=True,
                )
                self.assertEqual(in_place["mode"], "in-place")
                meta = get_task_status(config=cfg, task_id=in_place["task_id"])
                self.assertEqual(meta["repo_root"], str(plain_dir.resolve()))
            finally:
                if prev is None:
                    os_mod.environ.pop("STUB_MODE", None)
                else:
                    os_mod.environ["STUB_MODE"] = prev

            # apply is rejected for non-worktree tasks
            with self.assertRaises(CollabError):
                apply_task(config=cfg, task_id=ro["task_id"])


if __name__ == "__main__":
    unittest.main()
