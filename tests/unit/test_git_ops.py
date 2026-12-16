"""Unit tests for agent_workshop.core.git_ops."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core.git_ops import (
    GitError,
    add_worktree,
    apply_patch,
    build_complete_diff,
    check_patch,
    detect_git_context,
    remove_worktree_and_branch,
    run_git,
)


def _record_tree(repo: Path, message: str, *parents: str) -> str:
    tree = run_git(repo, ["write-tree"]).stdout.strip()
    sha = run_git(repo, ["commit-tree", tree, *parents, "-m", message]).stdout.strip()
    run_git(repo, ["update-ref", "HEAD", sha])
    return sha


def _init_repo(repo_dir: Path) -> str:
    run_git(repo_dir, ["init", "-b", "main"])
    run_git(repo_dir, ["config", "user.name", "Test User"])
    run_git(repo_dir, ["config", "user.email", "test@example.invalid"])
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    run_git(repo_dir, ["add", "README.md"])
    return _record_tree(repo_dir, "init")


class GitOpsTests(unittest.TestCase):
    def test_run_git_isolates_inherited_git_settings_and_uses_empty_hooks_dir(self) -> None:
        def inspect(cmd, *, env, **kwargs):
            self.assertEqual(cmd[:3], ["git", "-C", "."])
            self.assertEqual(cmd[-2:], ["status", "--short"])
            self.assertEqual(cmd[3:-2:2], ["-c"] * 6)
            hooks, *settings = cmd[4:-2:2]
            self.assertTrue(hooks.startswith("core.hooksPath="))
            hooks_dir = Path(hooks.partition("=")[2])
            self.assertEqual(list(hooks_dir.iterdir()), [])
            self.assertCountEqual(settings, [
                "core.fsmonitor=false", "diff.external=false", "gc.auto=0",
                "maintenance.auto=false", "core.quotePath=false",
            ])
            self.assertEqual({k: v for k, v in env.items() if k.startswith("GIT_")}, {
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                "GIT_INDEX_FILE": "explicit",
            })
            self.assertEqual(env["AW_TEST"], "inherited")
            return subprocess.CompletedProcess(cmd, 0, stdout=str(hooks_dir))

        with (
            patch.dict(os.environ, GIT_DIR="wrong", GIT_WORK_TREE="wrong", GIT_CONFIG_COUNT="2",
                       GIT_INDEX_FILE="wrong", GIT_CONFIG_GLOBAL="wrong", AW_TEST="inherited"),
            patch("agent_workshop.core.git_ops.subprocess.run", side_effect=inspect),
        ):
            result = run_git(Path("."), ["status", "--short"], env={"GIT_INDEX_FILE": "explicit"})
            self.assertFalse(Path(result.stdout).exists())
            self.assertEqual(os.environ["GIT_INDEX_FILE"], "wrong")

    def test_rev_list_failure_stops_diff_capture(self) -> None:
        failed = subprocess.CompletedProcess([], 128, stdout="", stderr="bad revision range")
        with patch("agent_workshop.core.git_ops.run_git", return_value=failed) as git:
            with self.assertRaisesRegex(GitError, "bad revision range"):
                build_complete_diff(Path("."), "base")
        git.assert_called_once()
        self.assertEqual(git.call_args.args[1][0], "rev-list")

    def test_fallback_refuses_repo_root_unexpected_path_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            other = Path(tmp) / "other"
            repo.mkdir()
            other.mkdir()
            failed = subprocess.CompletedProcess([], 1, stderr="busy")
            pruned = subprocess.CompletedProcess([], 0)
            for path, expected, symlink in (
                (repo, None, False), (other, repo / "worktree", False), (other, other, True),
            ):
                with (
                    self.subTest(path=path, symlink=symlink),
                    patch.object(Path, "is_symlink", return_value=symlink),
                    patch("agent_workshop.core.git_ops.run_git", side_effect=[failed, failed, pruned]),
                    patch("agent_workshop.core.git_ops.shutil.rmtree") as remove,
                ):
                    warnings = remove_worktree_and_branch(
                        repo, path, None, retries=2, retry_delay=0, expected_worktree_path=expected,
                    )
                    remove.assert_not_called()
                    self.assertIn("unverified", warnings[0])
                    self.assertIn(str(path), warnings[0])

    def test_fallback_removes_only_verified_worktree_after_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            wt = root / "worktree"
            repo.mkdir()
            wt.mkdir()
            failed = subprocess.CompletedProcess([], 1, stderr="busy")
            pruned = subprocess.CompletedProcess([], 0)
            with patch("agent_workshop.core.git_ops.run_git", side_effect=[failed, failed, pruned]):
                warnings = remove_worktree_and_branch(
                    repo, wt, None, retries=2, retry_delay=0, expected_worktree_path=wt,
                )
            self.assertEqual(warnings, [])
            self.assertFalse(wt.exists())
            self.assertTrue(repo.is_dir())

    def test_detect_git_context_non_git_and_empty_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            ctx_plain = detect_git_context(plain)
            self.assertFalse(ctx_plain.is_git_repo)
            self.assertFalse(ctx_plain.has_valid_head)

            empty_repo = Path(tmp) / "empty_repo"
            empty_repo.mkdir()
            run_git(empty_repo, ["init", "-b", "main"])
            ctx_empty = detect_git_context(empty_repo)
            self.assertTrue(ctx_empty.is_git_repo)
            self.assertFalse(ctx_empty.has_valid_head)

    def test_complete_diff_captures_untracked_binary_and_extra_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            base_sha = _init_repo(repo)

            wt = root / "wt"
            add_worktree(repo, wt, "collab/test-1", base_sha)
            (wt / "README.md").write_text("hello world\n", encoding="utf-8")
            (wt / "new_file.txt").write_text("untracked\n", encoding="utf-8")
            (wt / "data.bin").write_bytes(b"\x00\x01\xff\xfe")

            with (
                patch.dict(os.environ, GIT_DIR=str(root / "missing"), GIT_WORK_TREE=str(repo)),
                patch("agent_workshop.core.git_ops.run_git", wraps=run_git) as git,
            ):
                diff = build_complete_diff(wt, base_sha)
            diffs = [c.args[1] for c in git.call_args_list if c.args[1][0] == "diff"]
            self.assertEqual(len(diffs), 3)
            for args in diffs:
                required = {"--cached", "--no-ext-diff", "--no-textconv", "--no-renames"}
                self.assertTrue(required.issubset(args))
            self.assertEqual(
                sorted(diff.changed_files),
                ["README.md", "data.bin", "new_file.txt"],
            )
            self.assertEqual(diff.extra_commits, ())

            # Simulate worker committing inside worktree
            run_git(wt, ["add", "new_file.txt"])
            _record_tree(wt, "worker commit", "-p", base_sha)
            diff2 = build_complete_diff(wt, base_sha)
            self.assertEqual(len(diff2.extra_commits), 1)
            self.assertEqual(
                sorted(diff2.changed_files),
                ["README.md", "data.bin", "new_file.txt"],
            )

            patch_file = root / "out.patch"
            patch_file.write_bytes(diff2.patch_bytes)
            ok, err = check_patch(repo, patch_file)
            self.assertTrue(ok, msg=err)
            apply_patch(repo, patch_file)
            self.assertEqual((repo / "data.bin").read_bytes(), b"\x00\x01\xff\xfe")
            self.assertEqual(run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(), base_sha)

            warnings = remove_worktree_and_branch(repo, wt, "collab/test-1")
            self.assertEqual(warnings, [])
            self.assertFalse(wt.exists())


if __name__ == "__main__":
    unittest.main()
