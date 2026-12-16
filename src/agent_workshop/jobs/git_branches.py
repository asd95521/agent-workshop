"""Inspect branches and build approved merge chains in a disposable Git object store."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import combinations
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from agent_workshop.core.config import default_state_dir
from agent_workshop.core.locking import FileLock, FileLockError
from agent_workshop.core.secret_guard import check_blocked_filename
from agent_workshop.jobs import JobsError
from agent_workshop.jobs.registry import SourceSpec, _require_git_name, require_clean_job_text

_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_LFS_SKIP_SMUDGE": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "https:ssh:file:local",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
}
_FETCH = ("fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--no-prune")
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")


def _run_isolated_git(
    cwd: Path, *args: str, ok: tuple[int, ...] = (0,), data: str | None = None, timeout: int = 45,
) -> subprocess.CompletedProcess[str]:
    """Use fixed Git settings and never propagate a command line or Git diagnostic."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(_GIT_ENV)
    try:
        with tempfile.TemporaryDirectory(prefix="empty-hooks-") as hooks:
            cmd = [
                "git", "-C", str(cwd), "-c", f"core.hooksPath={Path(hooks).as_posix()}",
                "-c", "core.fsmonitor=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                "-c", "core.quotePath=false", "-c", "diff.external=false",
                "-c", "user.name=Agent Workshop", "-c", "user.email=agent-workshop@example.invalid",
                *args,
            ]
            result = subprocess.run(
                cmd, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
                timeout=timeout,
            )
            if result.returncode in ok:
                return result
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    subcmd = args[0] if args and re.fullmatch("[a-z][a-z0-9-]*", args[0]) else "command"
    raise JobsError(f"Isolated git {subcmd} failed.")


def _git(repo: Path, *args: str) -> str:
    return _run_isolated_git(repo, *args).stdout.removesuffix("\n")


def _oid(value: str) -> str:
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise JobsError("Expected a full Git commit OID.")
    return value.lower()


def _local_remote(repo: Path, name: str) -> str:
    # Do not let rev-parse discover an enclosing repository for an arbitrary subdirectory.
    if not name or name.startswith(("//", "\\\\")):
        raise JobsError("Invalid local remote.")
    path = (repo / name).resolve(strict=True)
    if not path.is_dir():
        raise JobsError("Invalid local remote.")
    bare = _git(path, "rev-parse", "--is-bare-repository") == "true"
    root = _git(path, "rev-parse", "--absolute-git-dir" if bare else "--show-toplevel")
    if Path(root).resolve() != path:
        raise JobsError("Invalid local remote.")
    return path.as_posix()


def _remote_url(repo: Path, remote: str) -> str:
    """Read the raw local setting once. Never apply source URL rewrites or remote helpers."""
    result = _run_isolated_git(
        repo, "config", "--local", "--null", "--get-all", f"remote.{remote}.url", ok=(0, 1),
    )
    url = result.stdout.removesuffix("\0")
    if not url or not url.isprintable() or url.startswith("-") or url.strip() != url:
        raise JobsError("Missing or invalid git remote URL.")
    try:
        if url.startswith("file://"):
            parts = urlsplit(url)
            if not parts.netloc and not parts.query and not parts.fragment:
                name = url2pathname(parts.path)
                if Path(name).is_absolute():
                    return _local_remote(repo, name)
        elif "://" in url:
            parts = urlsplit(url)
            if (
                parts.scheme in ("https", "ssh") and parts.hostname
                and re.fullmatch(r"[a-zA-Z0-9_.:-]+", parts.hostname)
                and not parts.hostname.startswith("-") and parts.port != 0
                and parts.password is None
                and (parts.username is None or (
                    parts.scheme == "ssh" and re.fullmatch(r"[\w][\w.-]*", parts.username)
                ))
                and not parts.query and not parts.fragment
                and re.fullmatch(r"/[a-zA-Z0-9_./~+-]+", parts.path)
            ):
                return url
        elif ":" not in url or (os.name == "nt" and Path(url).is_absolute()):
            return _local_remote(repo, url)
        elif re.fullmatch(
            r"(?:[\w][\w.-]*@[\w][\w.-]*|[\w][\w.-]*\.[\w-]+):[\w./~+][\w./~+-]*", url,
        ):
            return url  # Unambiguous SCP-style SSH, e.g. git@host:owner/repo.git.
    except (OSError, RuntimeError, ValueError):
        pass
    raise JobsError("Unsafe or invalid git remote URL.")


def _heads(repo: Path, *prefixes: str) -> dict[str, str]:
    output = _git(repo, "for-each-ref", "--format=%(objectname) %(refname) %(symref)", *prefixes)
    refs = {}
    for line in output.splitlines():
        oid, ref, symbolic = line.split(" ", 2)
        if not symbolic:
            refs[ref] = _oid(oid)
    # Put tracking refs first so local branches win on name collisions.
    return {
        ref[len(prefix):]: oid
        for prefix in prefixes for ref, oid in refs.items() if ref.startswith(prefix)
    }


@dataclass
class _IsolatedBareStore:
    path: Path
    heads: dict[str, str]

    @classmethod
    @contextmanager
    def open(
        cls, repo: Path, source: SourceSpec, patterns: Sequence[str] = (),
    ) -> Iterator[_IsolatedBareStore]:
        version = re.search(r"\b(\d+)\.(\d+)", _git(repo, "version"))
        if not version or tuple(map(int, version.groups())) < (2, 38):
            raise JobsError("Git >= 2.38 with merge-tree --write-tree is required.")
        objects, _, fmt = _git(
            repo, "rev-parse", "--path-format=absolute", "--git-path", "objects",
            "--show-object-format",
        ).rpartition("\n")
        if fmt not in ("sha1", "sha256") or "\n" in objects or not Path(objects).is_absolute():
            raise JobsError("Invalid Git object store.")
        with tempfile.TemporaryDirectory(prefix="git-branches-") as tmp:
            path = Path(tmp)
            _git(path, "init", "--bare", "--template=", f"--object-format={fmt}")
            # One-way alternate. Even merge-tree's conflict blobs stay in the disposable store.
            info = path / "objects" / "info"
            info.mkdir(exist_ok=True)
            (info / "alternates").write_bytes((objects + "\n").encode("utf-8"))
            if source.fetch:
                url = _remote_url(repo, source.remote)
                require_clean_job_text(url, "remote URL", patterns)
                _git(path, *_FETCH, "--", url, "+refs/heads/*:refs/watch/*")
                heads = _heads(path, "refs/watch/")
            else:
                heads = _heads(repo, f"refs/remotes/{source.remote}/", "refs/heads/")
                commands = "".join(
                    f"create refs/watch/{name}\0{oid}\0" for name, oid in heads.items()
                )
                if commands:
                    _run_isolated_git(path, "update-ref", "--stdin", "-z", data=commands)
            if source.base_branch not in heads:
                raise JobsError("Missing base branch.")
            # Check the actual plumbing even when the filters select no branches.
            base = heads[source.base_branch]
            _git(path, "merge-tree", "--write-tree", "--name-only", "-z", base, base)
            yield cls(path, heads)

    def is_ancestor(self, old: str, new: str) -> bool:
        return _run_isolated_git(
            self.path, "merge-base", "--is-ancestor", old, new, ok=(0, 1),
        ).returncode == 0

    def merge_tree(
        self, left: str, right: str, patterns: Sequence[str],
    ) -> tuple[str | None, list[str]]:
        result = _run_isolated_git(
            self.path, "merge-tree", "--write-tree", "--name-only", "-z", left, right, ok=(0, 1),
        )
        tree, _, rest = result.stdout.partition("\0")
        if result.returncode == 0:
            return _oid(tree), []
        paths = []
        # The first empty field terminates the path list, before any diagnostic messages.
        for path in rest.split("\0"):
            if not path:
                break
            require_clean_job_text(path, "conflict path", patterns)
            paths.append(path)
        return None, paths

    def commit_tree(self, tree: str, left: str, right: str) -> str:
        return _oid(_git(
            self.path, "commit-tree", tree, "-p", left, "-p", right, "-m", "Merge reviewed branch",
        ))


def _history(
    path: Path, base: str, head: str, patterns: Sequence[str],
) -> tuple[list[str], set[str], list[dict[str, str]]]:
    log = _git(path, "log", "-z", "--format=%H%x00%an%x00%ae%x00%s", f"{base}..{head}")
    names, identities, recent = set(), set(), []
    fields = iter(log.removesuffix("\0").split("\0"))
    for oid, author, email, subject in zip(fields, fields, fields, fields):
        local = email.partition("@")[0]
        for value in (oid, author, email, local, subject):
            require_clean_job_text(value, "commit metadata", patterns)
        names.add(author)
        identities.update((author.casefold(), local.casefold()))
        if len(recent) < 15:
            recent.append({"oid": oid, "author": author, "subject": subject})
    return sorted(names), identities, recent


def _diff_report(
    path: Path, base: str | None, head: str, blocked_names: Sequence[str], patterns: Sequence[str],
) -> dict[str, Any]:
    changed, blocked, safe = [], [], []
    if base:
        names = _git(path, *_DIFF, "--name-only", "-z", base, head, "--")
        for name in names.split("\0"):
            if not name:
                continue
            require_clean_job_text(name, "changed path", patterns)
            changed.append(name)
            if check_blocked_filename(name, extra_blocked_filenames=blocked_names):
                blocked.append(name)
            else:
                safe.append(name)

    locations, excerpts = [], []
    if base and safe:
        # Disable renames so a blocked source cannot leak via a rename to an allowed target.
        exclude = [f":(exclude,literal){name}" for name in blocked]
        check = _run_isolated_git(
            path, *_DIFF, "--check", base, head, "--", *exclude, ok=(0, 2),
        ).stdout
        require_clean_job_text(check, "diff check", patterns)
        allowed = set(safe)
        for match in re.finditer(r"^(.+):([0-9]+): ", check, re.MULTILINE):
            if match[1] in allowed:
                location = f"{match[1]}:{match[2]}"
                require_clean_job_text(location, "diff check location", patterns)
                locations.append(location)

        remaining = 24 * 1024
        for name in safe[:8]:
            if remaining == 0:
                break
            patch = _run_isolated_git(
                path, *_DIFF, "--patch", base, head, "--", f":(literal){name}", *exclude,
            ).stdout
            require_clean_job_text(patch, "branch patch", patterns)
            lines = patch.splitlines()[:60]
            bounded = "\n".join(line[:300] for line in lines).encode("utf-8")
            text = bounded[:remaining].decode("utf-8", errors="ignore")
            remaining -= len(text.encode("utf-8"))
            if text:
                excerpts.append({"path": name, "patch": text})
    return {
        "changed_files": changed[:200],
        "blocked_files": blocked,
        "diff_check_locations": locations[:20],
        "patch_excerpts": excerpts,
    }


def _delta(
    store: _IsolatedBareStore, previous: str | None, head: str, advanced: bool,
) -> str:
    if previous is None:
        return "new"
    if previous == head:
        return "base_advanced" if advanced else "unchanged"
    # A rewritten remote tip may be unreachable in this fresh object store.
    old = _run_isolated_git(
        store.path, "rev-parse", "--verify", "--quiet", f"{previous}^{{commit}}", ok=(0, 1),
    )
    if old.returncode == 0 and store.is_ancestor(previous, head):
        return "updated"
    return "force_pushed"


def _compare(
    store: _IsolatedBareStore, base: str, head: str, patterns: Sequence[str],
) -> tuple[dict[str, Any], str | None]:
    common = _run_isolated_git(store.path, "merge-base", base, head, ok=(0, 1))
    counts = _git(store.path, "rev-list", "--left-right", "--count", f"{base}...{head}")
    behind, ahead = map(int, counts.split())
    if common.returncode == 1:
        return {
            "merge_base": None, "ahead": ahead, "behind": behind,
            "merge_status": "no_common_ancestor", "conflict_paths": [],
            "merge_warning": "No common ancestor with the base branch.",
        }, None
    merge_base = _oid(common.stdout.strip())
    require_clean_job_text(merge_base, "merge base", patterns)
    tree, paths = store.merge_tree(base, head, patterns)
    return {
        "merge_base": merge_base, "ahead": ahead, "behind": behind,
        "merge_status": "clean" if tree else "conflict", "conflict_paths": paths,
        "merge_warning": None if tree else "Merge conflict with the base branch.",
    }, tree


def _pairs(
    store: _IsolatedBareStore, base: str, reports: list[dict[str, Any]], trees: dict[str, str],
    budget: int, patterns: Sequence[str],
) -> list[dict[str, Any]]:
    priority = {"updated": 3, "force_pushed": 3, "new": 1}
    pairs = sorted(
        combinations(reports, 2),
        key=lambda pair: sum(priority.get(b["delta_status"], 0) for b in pair), reverse=True,
    )
    results, merged = [], {}
    checked = 0
    for left, right in pairs:
        name = left["branch"]
        if name not in trees or right["branch"] not in trees:
            status, paths = "skipped_base_conflict", []
        elif checked >= budget:
            status, paths = "skipped_budget", []
        else:
            checked += 1
            if name not in merged:
                merged[name] = store.commit_tree(trees[name], base, left["head_oid"])
            tree, paths = store.merge_tree(merged[name], right["head_oid"], patterns)
            status = "clean" if tree else "conflict"
        results.append({
            "left": name, "right": right["branch"], "status": status, "conflict_paths": paths,
        })
    return results


def inspect_git_branches(
    *,
    repo: str | Path,
    base_branch: str = "main",
    remote: str = "origin",
    watch_branches: Sequence[str] = (),
    authors: Sequence[str] = (),
    match_mode: str = "and",
    fetch: bool = True,
    max_branches: int = 25,
    max_pair_checks: int = 50,
    previous_cursor: Mapping[str, Any] | None = None,
    extra_blocked_filenames: Sequence[str] = (),
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Review branch deltas and sequential collisions without updating the source repository."""
    source = SourceSpec(
        repo=str(repo), base_branch=base_branch, remote=remote, fetch=fetch,
        watch_branches=watch_branches, authors=authors, match_mode=match_mode,
        max_branches=max_branches,
    )
    if type(max_pair_checks) is not int or max_pair_checks < 0:
        raise JobsError("max_pair_checks must be a non-negative integer.")
    cursor = {} if previous_cursor is None else previous_cursor
    if not isinstance(cursor, Mapping) or not isinstance(cursor.get("branches", {}), Mapping):
        raise JobsError("Invalid previous cursor.")
    previous = {}
    for name, oid in cursor.get("branches", {}).items():
        _require_git_name(name, "branch")
        require_clean_job_text(name, "previous branch", extra_patterns)
        require_clean_job_text(oid, "previous OID", extra_patterns)
        previous[name] = _oid(oid)
    old_base = cursor.get("base_oid")
    if old_base is not None:
        old_base = _oid(old_base)
    root = Path(repo).resolve()
    require_clean_job_text(str(root), "repository", extra_patterns)
    wanted = {name.casefold() for name in source.authors}
    with _IsolatedBareStore.open(root, source, extra_patterns) as store:
        base = store.heads[base_branch]
        advanced = old_base is not None and old_base != base
        reports, trees, selected = [], {}, {}
        for name, head in sorted(store.heads.items()):
            require_clean_job_text(name, "branch", extra_patterns)
            require_clean_job_text(head, "branch OID", extra_patterns)
            if name == base_branch or len(reports) == max_branches:
                continue
            watched = any(name == p or fnmatchcase(name, p) for p in source.watch_branches)
            if source.watch_branches and not watched and (match_mode == "and" or not wanted):
                continue
            names, identities, recent = _history(store.path, base, head, extra_patterns)
            if wanted and wanted.isdisjoint(identities) and not (match_mode == "or" and watched):
                continue
            comparison, tree = _compare(store, base, head, extra_patterns)
            if tree:
                trees[name] = tree
            old = previous.get(name)
            reports.append({
                "branch": name, "head_oid": head, "authors": names, "recent_commits": recent,
                **comparison,
                **_diff_report(
                    store.path, comparison["merge_base"], head,
                    extra_blocked_filenames, extra_patterns,
                ),
                "delta_status": _delta(store, old, head, advanced), "previous_oid": old,
            })
            selected[name] = head
        return {
            "repo": str(root), "base_branch": base_branch, "base_oid": base,
            "base_advanced": advanced, "branches": reports,
            "deleted_branches": sorted(previous.keys() - store.heads.keys()),
            "pair_conflicts": _pairs(store, base, reports, trees, max_pair_checks, extra_patterns),
            "next_cursor": {"base_oid": base, "branches": selected},
        }


def _check_worktree(repo: Path, git_dir: Path, base_branch: str) -> str:
    pending = (
        "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
        "rebase-apply", "rebase-merge", "sequencer",
    )
    if any((git_dir / name).exists() for name in pending):
        raise JobsError("A Git operation is already in progress.")
    expected_ref = f"refs/heads/{base_branch}"
    symbolic = _run_isolated_git(repo, "symbolic-ref", "--quiet", "HEAD", ok=(0, 1))
    if symbolic.stdout.strip() != expected_ref:
        raise JobsError("HEAD must be checked out on the base branch.")
    worktrees = _git(repo, "worktree", "list", "--porcelain", "-z").split("\0")
    if worktrees.count(f"branch {expected_ref}") != 1:
        raise JobsError("Base branch is checked out in another worktree.")
    status = _git(
        repo, "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
    )
    if status:
        raise JobsError("Merge requires a clean working tree and index.")
    return _oid(_git(repo, "rev-parse", "--verify", "HEAD"))


def _apply_chain(
    repo: Path, git_dir: Path, base_branch: str, local: str, store: _IsolatedBareStore, target: str,
) -> None:
    # --get-url expands local insteadOf rules without opening a transport.
    url = store.path.as_posix()
    if _git(repo, "ls-remote", "--get-url", "--", url) != url:
        raise JobsError("Refusing a rewritten internal remote URL.")
    ref = f"refs/agent-workshop/merge/{uuid.uuid4().hex}"
    try:
        _git(repo, *_FETCH, "--refmap=", "--", url, f"{target}:{ref}")
        # A non-cooperating Git client can still edit the worktree while the job holds its lock.
        if _check_worktree(repo, git_dir, base_branch) != local:
            raise JobsError("Local base branch changed during merge.")
        if _git(repo, "rev-parse", "--verify", ref) != target:
            raise JobsError("Unexpected imported merge target.")
        # A branch's configured --squash otherwise reports success without moving HEAD.
        _git(
            repo, "merge", "--ff-only", "--no-squash", "--no-edit", "--no-autostash",
            "--no-overwrite-ignore", ref,
        )
        if _git(repo, "rev-parse", "--verify", "HEAD") != target:
            raise JobsError("Fast-forward did not reach the reviewed merge target.")
    finally:
        _git(repo, "update-ref", "-d", ref)


def merge_selected_branches(
    *,
    repo: str | Path,
    base_branch: str = "main",
    remote: str = "origin",
    branch_oids: Mapping[str, str],
    expected_base_oid: str,
    expected_repo_identity: str | None = None,
    fetch: bool = True,
    dry_run: bool = True,
    confirm_merge: bool = False,
    state_dir: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate every reviewed tip and simulate the entire batch before one fast-forward."""
    source = SourceSpec(repo=str(repo), base_branch=base_branch, remote=remote, fetch=fetch)
    if type(dry_run) is not bool or (dry_run is False and confirm_merge is not True):
        raise JobsError("Applying a merge requires explicit confirm_merge=True.")
    if not isinstance(branch_oids, Mapping) or not branch_oids:
        raise JobsError("Select at least one branch to merge.")
    base = _oid(expected_base_oid)
    require_clean_job_text(base_branch, "base branch", extra_patterns)
    require_clean_job_text(base, "base OID", extra_patterns)
    selected = {}
    for name, oid in branch_oids.items():
        _require_git_name(name, "branch")
        if name == base_branch:
            raise JobsError("Cannot merge the base branch into itself.")
        selected[name] = _oid(oid)
        require_clean_job_text(name, "selected branch", extra_patterns)
        require_clean_job_text(selected[name], "selected OID", extra_patterns)

    root = Path(repo).resolve()
    bare, common, git_dir = _git(
        root, "rev-parse", "--is-bare-repository", "--path-format=absolute",
        "--git-common-dir", "--absolute-git-dir",
    ).splitlines()
    if bare != "false":
        raise JobsError("Merge requires a non-bare repository.")
    identity = os.path.normcase(str(Path(common).resolve()))
    repo_identity = hashlib.sha256(
        f"{os.path.normcase(str(root))}\0{identity}".encode("utf-8")
    ).hexdigest()
    if expected_repo_identity is not None and repo_identity != expected_repo_identity:
        raise JobsError("Repository identity does not match the previewed target.")
    # All linked worktrees of one repository must contend for the same lock.
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    state = default_state_dir() if state_dir is None else state_dir
    try:
        with FileLock(state / "locks" / f"repo-{key}.lock"):
            local = _check_worktree(root, Path(git_dir), base_branch)
            with _IsolatedBareStore.open(root, source, extra_patterns) as store:
                if store.heads[base_branch] != base:
                    raise JobsError("Base branch changed since review.")
                if any(store.heads.get(name) != oid for name, oid in selected.items()):
                    raise JobsError("Selected branch changed or disappeared since review.")
                if local != base and (not fetch or not store.is_ancestor(local, base)):
                    raise JobsError("Local base has unpushed or diverged commits.")
                target = base
                for head in selected.values():
                    tree, _ = store.merge_tree(target, head, extra_patterns)
                    if tree is None:
                        raise JobsError("Merge conflict in selected batch.")
                    target = store.commit_tree(tree, target, head)
                require_clean_job_text(target, "merge target", extra_patterns)
                if not dry_run:
                    _apply_chain(root, Path(git_dir), base_branch, local, store, target)
                return {
                    "can_merge": True, "merged": not dry_run, "base_oid": base,
                    "repo_identity": repo_identity,
                    "target_oid" if dry_run else "new_head_oid": target,
                    "branches": list(selected),
                }
    except (FileLockError, OSError):
        raise JobsError("Could not lock or access the merge repository.") from None
