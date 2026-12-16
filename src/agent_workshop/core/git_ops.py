"""Cross-platform Git operations and temporary-index full diff capture."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


class GitError(RuntimeError):
    """Raised when a Git invocation fails."""


@dataclass(frozen=True)
class GitContext:
    is_git_repo: bool
    has_valid_head: bool
    repo_root: Path | None
    head_commit: str | None


@dataclass(frozen=True)
class CompleteDiff:
    changed_files: tuple[str, ...]
    diff_stat: str
    patch_bytes: bytes
    extra_commits: tuple[str, ...]


def run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    text: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[Any]:
    """Run Git without inherited Git overrides, user config, or repository hooks."""
    run_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    if env:
        run_env.update(env)
    run_env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ATTR_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )

    kwargs: dict[str, Any] = {
        "env": run_env,
        "capture_output": True,
        "check": False,
    }
    if text:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    else:
        kwargs["text"] = False

    with tempfile.TemporaryDirectory(prefix="aw-hooks-") as hooks_dir:
        cmd = [
            "git", "-C", str(cwd),
            "-c", f"core.hooksPath={hooks_dir}",
            "-c", "core.fsmonitor=false",
            "-c", "diff.external=false",
            "-c", "gc.auto=0",
            "-c", "maintenance.auto=false",
            "-c", "core.quotePath=false",
            *args,
        ]
        proc = subprocess.run(cmd, **kwargs)
    if check and proc.returncode != 0:
        if isinstance(proc.stderr, bytes):
            err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        else:
            err_msg = (proc.stderr or "").strip()
        raise GitError(
            f"Git command failed ({proc.returncode}): {' '.join(cmd)}"
            + (f"\n{err_msg}" if err_msg else "")
        )
    return proc


def detect_git_context(target_dir: Path) -> GitContext:
    """Inspect whether *target_dir* belongs to a Git repository with a valid HEAD."""
    top = run_git(target_dir, ["rev-parse", "--show-toplevel"], check=False)
    if top.returncode != 0:
        return GitContext(
            is_git_repo=False,
            has_valid_head=False,
            repo_root=None,
            head_commit=None,
        )

    repo_root = Path(top.stdout.strip()).resolve()
    head = run_git(repo_root, ["rev-parse", "--verify", "HEAD"], check=False)
    if head.returncode != 0:
        return GitContext(
            is_git_repo=True,
            has_valid_head=False,
            repo_root=repo_root,
            head_commit=None,
        )

    return GitContext(
        is_git_repo=True,
        has_valid_head=True,
        repo_root=repo_root,
        head_commit=head.stdout.strip(),
    )


def resolve_ref(repo_root: Path, ref: str) -> str:
    """Resolve a Git ref to its commit SHA or raise ``GitError``."""
    proc = run_git(repo_root, ["rev-parse", "--verify", ref], check=True)
    return proc.stdout.strip()


def has_uncommitted_changes(repo_root: Path) -> bool:
    """Return True if *repo_root* has tracked or untracked uncommitted changes."""
    proc = run_git(repo_root, ["status", "--porcelain"], check=True)
    return bool(proc.stdout.strip())


def add_worktree(
    repo_root: Path,
    worktree_path: Path,
    branch: str,
    base_commit: str,
) -> None:
    """Create a new isolated git worktree on *branch* starting at *base_commit*."""
    run_git(
        repo_root,
        ["worktree", "add", "-b", branch, str(worktree_path), base_commit],
        check=True,
    )


def build_complete_diff(worktree: Path, base_commit: str) -> CompleteDiff:
    """Capture tracked, untracked, and binary changes vs *base_commit* using a temp index."""
    rev_res = run_git(
        worktree,
        ["rev-list", "--oneline", f"{base_commit}..HEAD"],
        check=False,
    )
    if rev_res.returncode != 0:
        raise GitError(f"git rev-list failed: {rev_res.stderr.strip()}")
    extra_commits = tuple(line for line in rev_res.stdout.splitlines() if line.strip())

    with tempfile.TemporaryDirectory(prefix="aw-idx-") as tmpdir:
        env = {"GIT_INDEX_FILE": os.path.join(tmpdir, "index")}

        run_git(worktree, ["read-tree", base_commit], env=env, check=True)
        run_git(worktree, ["add", "-A"], env=env, check=True)

        # Report both sides of moves, including any deletion outside the allowed scope.
        diff_args = ["diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames"]
        names_res = run_git(
            worktree,
            [*diff_args, "--name-only", "-z", base_commit],
            env=env,
            text=False,
            check=True,
        )
        changed_files = tuple(
            part.decode("utf-8", errors="replace")
            for part in names_res.stdout.split(b"\x00")
            if part
        )

        stat_res = run_git(
            worktree,
            [*diff_args, "--stat", base_commit],
            env=env,
            text=True,
            check=True,
        )
        patch_res = run_git(
            worktree,
            [*diff_args, "--binary", base_commit],
            env=env,
            text=False,
            check=True,
        )

    return CompleteDiff(
        changed_files=changed_files,
        diff_stat=stat_res.stdout.rstrip("\n"),
        patch_bytes=patch_res.stdout,
        extra_commits=extra_commits,
    )


def check_patch(repo_root: Path, patch_path: Path) -> tuple[bool, str]:
    """Validate a patch file with ``git apply --check`` without touching files."""
    proc = run_git(repo_root, ["apply", "--check", str(patch_path)], check=False)
    if proc.returncode == 0:
        return True, ""
    return False, proc.stderr.strip()


def apply_patch(repo_root: Path, patch_path: Path) -> None:
    """Apply a patch to *repo_root* leaving all changes unstaged."""
    run_git(repo_root, ["apply", str(patch_path)], check=True)


def remove_worktree_and_branch(
    repo_root: Path,
    worktree_path: Path,
    branch: str | None,
    *,
    expected_worktree_path: Path | None = None,
    retries: int = 3,
    retry_delay: float = 0.2,
) -> list[str]:
    """Remove a worktree with Windows retry tolerance, prune, and delete *branch*."""
    warnings: list[str] = []

    if worktree_path.exists():
        removed = False
        last_err = ""
        for attempt in range(max(1, retries)):
            res = run_git(
                repo_root,
                ["worktree", "remove", "--force", str(worktree_path)],
                check=False,
            )
            if res.returncode == 0 or not worktree_path.exists():
                removed = True
                break
            last_err = res.stderr.strip()
            if attempt + 1 < retries:
                time.sleep(retry_delay)

        if not removed and worktree_path.exists():
            resolved = worktree_path.resolve()
            if (
                worktree_path.is_symlink()
                or resolved == repo_root.resolve()
                or (
                    expected_worktree_path is not None
                    and resolved != expected_worktree_path.resolve()
                )
            ):
                warnings.append(
                    f"Refused to delete unverified worktree path {worktree_path}: {last_err}"
                )
            else:
                shutil.rmtree(worktree_path, ignore_errors=True)
                if worktree_path.exists():
                    warnings.append(
                        f"Failed to remove worktree directory {worktree_path}: "
                        f"{last_err or 'directory still present'}"
                    )

    prune_res = run_git(repo_root, ["worktree", "prune"], check=False)
    if prune_res.returncode != 0:
        warnings.append(f"git worktree prune failed: {prune_res.stderr.strip()}")

    if branch:
        has_branch = run_git(
            repo_root,
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            check=False,
        )
        if has_branch.returncode == 0:
            br_res = run_git(repo_root, ["branch", "-D", branch], check=False)
            if br_res.returncode != 0:
                warnings.append(
                    f"Failed to delete branch {branch}: {br_res.stderr.strip()}"
                )

    return warnings
