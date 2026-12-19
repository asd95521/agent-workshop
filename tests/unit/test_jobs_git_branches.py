from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core.locking import FileLock
from agent_workshop.jobs import JobsError, inspect_git_branches, merge_selected_branches
from agent_workshop.jobs import git_branches as branches
from agent_workshop.jobs.pair_coverage import analyze_pairs


def _git(cwd: Path, *args: str, author: str = "Seed Bot", email: str = "seed") -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL=f"{email}@example.invalid",
        GIT_COMMITTER_NAME="Seed Bot", GIT_COMMITTER_EMAIL="seed@example.invalid",
        GIT_LITERAL_PATHSPECS="1",
    )
    result = subprocess.run(
        ["git", "-C", str(cwd), "-c", "core.autocrlf=false", *args],
        env=env, capture_output=True, encoding="utf-8", check=True,
    )
    return result.stdout.strip()


def _record(
    repo: Path, branch: str, parent: str | None, files: dict[str, bytes],
    author: str = "Seed Bot", email: str = "seed", subject: str = "work",
) -> str:
    """Build a fixture from a specific parent without checkout, commit or push."""
    if parent:
        _git(repo, "read-tree", parent)
    for name, data in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    _git(repo, "add", "--", *files)
    tree = _git(repo, "write-tree")
    parents = ["-p", parent] if parent else []
    oid = _git(repo, "commit-tree", tree, *parents, "-m", subject, author=author, email=email)
    _git(repo, "update-ref", f"refs/heads/{branch}", oid)
    return oid


def _snapshot(*roots: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file()}


class GitBranchesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="branch test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.seed = self.root / "seed"
        _git(self.root, "init", "-b", "main", str(self.seed))
        _git(self.seed, "config", "core.autocrlf", "false")
        self.initial = _record(self.seed, "main", None, {
            "shared dir/app.txt": b"line1\r\nline2\r\n", "base.txt": b"base=1\n",
        })

    def test_zero_pollution_fetch_linked_worktree_pairwise_and_transactional_merge(self):
        work, linked = self.root / "work", self.root / "linked wt"
        _git(self.root, "clone", str(self.seed), str(work))
        _git(work, "config", "core.autocrlf", "false")
        _git(work, "worktree", "add", "--detach", str(linked), "HEAD")
        alice = _record(self.seed, "alice/clean", self.initial, {
            "alice.txt": b"ok\n", "shared dir/app.txt": b"alice\r\nline2\r\n",
        }, "Alice", "alice")
        carol = _record(self.seed, "carol/overlap", self.initial, {
            "shared dir/app.txt": b"carol\r\nline2\r\n",
        }, "Carol", "carol")
        _record(self.seed, "bob/conflict", self.initial, {"base.txt": b"bob\n"}, "Bob", "bob")
        base = _record(self.seed, "main", self.initial, {"base.txt": b"main-v2\n"})
        remote = self.root / "remote.git"
        _git(self.root, "clone", "--bare", str(self.seed), str(remote))
        _git(work, "remote", "set-url", "origin", str(remote))
        dirty = work / "dirty.txt"
        dirty.write_bytes(b"untracked\n")
        before = _snapshot(work, linked)
        report = inspect_git_branches(repo=linked, max_pair_checks=1)
        self.assertEqual(_snapshot(work, linked), before)
        self.assertEqual(report["base_oid"], base)
        by_name = {b["branch"]: b for b in report["branches"]}
        self.assertEqual(by_name["alice/clean"]["merge_status"], "clean")
        self.assertEqual(by_name["alice/clean"]["merge_base"], self.initial)
        self.assertEqual(by_name["alice/clean"]["ahead"], 1)
        self.assertEqual(by_name["alice/clean"]["behind"], 1)
        self.assertEqual(by_name["bob/conflict"]["merge_status"], "conflict")
        self.assertIn("base.txt", by_name["bob/conflict"]["conflict_paths"])
        self.assertEqual(by_name["carol/overlap"]["merge_status"], "clean")
        # Only Alice and Carol can use the single check, even though Alice/Bob comes first.
        pairs = {
            (p["left"], p["right"]): (p["status"], p["conflict_paths"])
            for p in report["pair_conflicts"]
        }
        self.assertEqual(pairs, {
            ("alice/clean", "bob/conflict"): ("skipped_base_conflict", []),
            ("alice/clean", "carol/overlap"): ("conflict", ["shared dir/app.txt"]),
            ("bob/conflict", "carol/overlap"): ("skipped_base_conflict", []),
        })
        options = dict(repo=work, expected_base_oid=base, state_dir=self.state)
        single = {"alice/clean": alice}
        apply = dict(dry_run=False, confirm_merge=True)
        with self.assertRaisesRegex(JobsError, "clean"):
            merge_selected_branches(**options, branch_oids=single, **apply)
        dirty.unlink()
        before = _snapshot(work, linked)
        with self.assertRaisesRegex(JobsError, "conflict"):
            batch = {**single, "carol/overlap": carol}
            merge_selected_branches(**options, branch_oids=batch, **apply)
        with self.assertRaisesRegex(JobsError, "non-bare"):
            merge_selected_branches(repo=remote, state_dir=self.state, expected_base_oid=base,
                                    branch_oids=single)
        self.assertEqual(_snapshot(work, linked), before)
        dry = merge_selected_branches(**options, branch_oids=single)
        self.assertTrue(dry["can_merge"])
        self.assertFalse(dry["merged"])
        self.assertIn("target_oid", dry)
        self.assertEqual(_snapshot(work, linked), before)
        self.assertFalse((work / ".git" / "FETCH_HEAD").exists())
        result = merge_selected_branches(**options, branch_oids=single, **apply)
        self.assertTrue(result["merged"])
        self.assertEqual(_git(work, "rev-parse", "HEAD"), result["new_head_oid"])
        self.assertEqual(_git(work, "show", "-s", "--format=%P", "HEAD"), f"{base} {alice}")
        self.assertEqual((work / "alice.txt").read_bytes(), b"ok\n")
        self.assertEqual((work / "base.txt").read_bytes(), b"main-v2\n")
        self.assertEqual((work / "shared dir/app.txt").read_bytes(), b"alice\r\nline2\r\n")
        self.assertEqual(_git(work, "status", "--porcelain"), "")
        self.assertEqual(_git(work, "rev-parse", "origin/main"), self.initial)
        self.assertFalse((work / ".git" / "FETCH_HEAD").exists())
        self.assertEqual(
            _git(work, "for-each-ref", "--format=%(refname)").splitlines(),
            ["refs/heads/main", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        )

    def test_rejects_git_env_poisoning_and_unsafe_remote_urls(self):
        bad_url = "https://" + "user:pass" + "@example.invalid/repo.git"
        for url in (bad_url, "ext::invalid", "git://example.invalid/repo", str(self.root)):
            with self.subTest(url_type=url.split(":")[0]):
                _git(self.seed, "config", "remote.origin.url", url)
                with self.assertRaisesRegex(JobsError, "remote") as raised:
                    inspect_git_branches(repo=self.seed)
                self.assertNotIn(url, str(raised.exception))
                self.assertNotIn("user:pass", str(raised.exception))
        with patch.dict(os.environ, {
            "GIT_DIR": str(self.root / "missing"), "GIT_CONFIG_COUNT": "broken",
            "GIT_OBJECT_DIRECTORY": str(self.root), "GIT_INDEX_FILE": str(self.root / "index"),
        }):
            report = inspect_git_branches(repo=self.seed, fetch=False)
        self.assertEqual(report["base_oid"], self.initial)
        self.assertFalse((self.root / "index").exists())
        with self.assertRaisesRegex(JobsError, r"^Isolated git rev-parse failed\.$"):
            branches._run_isolated_git(self.seed, "rev-parse", "--verify", bad_url)


    def test_offline_tracking_refs_author_filters_and_pair_budget(self):
        alice = _record(self.seed, "team/a", self.initial, {"a": b"A\n"}, "Alice A", "dev-a")
        bob = _record(self.seed, "team/b", self.initial, {"b": b"B\n"}, "Bob B", "dev-b")
        _git(self.seed, "update-ref", "refs/remotes/origin/team/a", bob)
        _git(self.seed, "update-ref", "refs/remotes/origin/elsewhere", alice)
        _git(self.seed, "config", "remote.origin.url", "ext::invalid")
        filters = dict(repo=self.seed, fetch=False, watch_branches=["team/*"])
        with patch.object(branches, "_run_isolated_git", wraps=branches._run_isolated_git) as git:
            both = inspect_git_branches(**filters, authors=["dev-a"])
            self.assertFalse(any(call.args[1] == "fetch" for call in git.call_args_list))
        self.assertEqual(both["next_cursor"]["branches"], {"team/a": alice})
        self.assertEqual(both["branches"][0]["authors"], ["Alice A"])
        either = inspect_git_branches(
            **filters, authors=["Alice A"], match_mode="or", max_pair_checks=0,
        )
        self.assertEqual(either["next_cursor"]["branches"], {
            "elsewhere": alice, "team/a": alice, "team/b": bob,
        })
        self.assertEqual([b["merge_status"] for b in either["branches"]], ["clean"] * 3)
        self.assertEqual([p["status"] for p in either["pair_conflicts"]], ["skipped_budget"] * 3)
        limited = inspect_git_branches(
            **filters, max_branches=1, previous_cursor=either["next_cursor"],
        )
        self.assertEqual(len(limited["branches"]), 1)
        self.assertEqual(limited["deleted_branches"], [])

    def test_cursor_tracks_rewrites_deletions_and_prioritizes_changed_pairs(self):
        for name in ("a", "b", "c", "d", "e"):
            _record(self.seed, name, self.initial, {name: b"x\n"})
        a = _git(self.seed, "rev-parse", "a")
        b = _git(self.seed, "rev-parse", "b")
        base = _record(self.seed, "main", self.initial, {"m": b"main\n"})
        cursor = {
            "base_oid": self.initial,
            "branches": {"a": a, "b": b, "c": self.initial, "d": a, "deleted": b},
        }
        report = inspect_git_branches(
            repo=self.seed, fetch=False, previous_cursor=cursor, max_pair_checks=1,
        )
        self.assertEqual(report["base_oid"], base)
        self.assertTrue(report["base_advanced"])
        self.assertEqual(report["deleted_branches"], ["deleted"])
        self.assertEqual({b["branch"]: b["delta_status"] for b in report["branches"]}, {
            "a": "base_advanced", "b": "base_advanced", "c": "updated", "d": "force_pushed",
            "e": "new",
        })
        checked = [p for p in report["pair_conflicts"] if p["status"] != "skipped_budget"]
        self.assertEqual([(p["left"], p["right"]) for p in checked], [("c", "d")])
        again = inspect_git_branches(
            repo=self.seed, fetch=False, previous_cursor=report["next_cursor"], max_pair_checks=0,
        )
        self.assertFalse(again["base_advanced"])
        self.assertTrue(all(
            b["delta_status"] == "unchanged" and b["previous_oid"] == b["head_oid"]
            for b in again["branches"]
        ))

    def test_patch_limits_literal_paths_and_secret_guard_before_truncation(self):
        files = {f"file-{i:03}.txt": b"ok\n" for i in range(205)}
        files.update({
            ".env": b"blocked-marker  \n", "private.cfg": b"blocked-marker  \n",
            "00 space.txt": b"trailing  \n" * 25 + b"a" * 400 + b"\n" * 42 + b"hidden-tail\n",
            "01[ab].txt": b"literal\n", "01a.txt": b"different\n",
            "file-004.txt": ("远" * 400 + "\n").encode() * 80,
        })
        _record(self.seed, "wide", self.initial, files)
        _record(self.seed, "main", self.initial, {"main-only": b"bad  \n"})
        options = dict(repo=self.seed, fetch=False, extra_blocked_filenames=["private.*"])
        report = inspect_git_branches(**options, extra_patterns=["blocked-marker"])
        info = report["branches"][0]
        self.assertEqual(len(info["changed_files"]), 200)
        self.assertEqual(info["blocked_files"], [".env", "private.cfg"])
        self.assertNotIn("blocked-marker", str(report))
        self.assertEqual(info["diff_check_locations"], [f"00 space.txt:{n}" for n in range(1, 21)])
        patches = {p["path"]: p["patch"] for p in info["patch_excerpts"]}
        self.assertEqual(len(patches), 8)
        self.assertNotIn("different", patches["01[ab].txt"])
        self.assertNotIn("hidden-tail", patches["00 space.txt"])
        self.assertLessEqual(sum(len(s.encode()) for s in patches.values()), 24 * 1024)
        for text in patches.values():
            self.assertLessEqual(len(text.splitlines()), 60)
            self.assertTrue(all(len(line) <= 300 for line in text.splitlines()))
        for pattern in ("hidden-tail", "file-204", "Seed Bot"):
            with self.assertRaisesRegex(JobsError, "Secret guard") as raised:
                inspect_git_branches(**options, extra_patterns=[pattern])
            self.assertNotIn(pattern, str(raised.exception))

    def test_unrelated_histories_and_exit_code_without_conflict_paths(self):
        _record(self.seed, "orphan", None, {"unrelated": b"other\n"})
        _record(self.seed, "peer", self.initial, {"peer": b"change\n"})
        report = inspect_git_branches(repo=self.seed, fetch=False, max_pair_checks=0)
        info = report["branches"][0]
        self.assertIsNone(info["merge_base"])
        self.assertEqual(info["merge_status"], "no_common_ancestor")
        self.assertTrue(info["merge_warning"])
        self.assertEqual(report["pair_conflicts"], [{
            "left": "orphan", "right": "peer", "status": "skipped_base_conflict",
            "conflict_paths": [],
        }])
        coverage, partners = analyze_pairs(report)
        self.assertEqual((coverage.checked, coverage.skipped_base_conflict), (0, 1))
        self.assertEqual((coverage.skipped_budget, partners), (0, {}))
        store = branches._IsolatedBareStore(self.seed, {})
        with patch.object(branches.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, self.initial + "\0\0")
            self.assertEqual(store.merge_tree(self.initial, self.initial, ()), (None, []))
            run.return_value = subprocess.CompletedProcess([], 2, "", "private diagnostic")
            with self.assertRaisesRegex(JobsError, r"^Isolated git merge-tree failed\.$"):
                store.merge_tree(self.initial, self.initial, ())

    def test_reviewed_tips_confirmation_and_diverged_local_base(self):
        feature = _record(self.seed, "feature", self.initial, {"file": b"ok\n"})
        work = self.root / "work"
        _git(self.root, "clone", str(self.seed), str(work))
        base = _record(self.seed, "main", self.initial, {"remote": b"remote\n"})
        options = dict(repo=work, state_dir=self.state, expected_base_oid=base,
                       branch_oids={"feature": feature}, dry_run=False, confirm_merge=True)
        before = _snapshot(work)
        for change in (
            {"confirm_merge": False}, {"confirm_merge": 1}, {"branch_oids": {}},
            {"expected_base_oid": base[:10]}, {"branch_oids": {"feature": "-invalid"}},
            {"branch_oids": {"feature": self.initial}}, {"expected_base_oid": self.initial},
            {"branch_oids": {"missing": feature}}, {"branch_oids": {"main": base}},
        ):
            with self.subTest(change=change), self.assertRaises(JobsError):
                merge_selected_branches(**(options | change))
        self.assertEqual(_snapshot(work), before)
        _record(work, "main", self.initial, {"local": b"local\n"})
        before = _snapshot(work)
        with self.assertRaisesRegex(JobsError, "unpushed|diverged"):
            merge_selected_branches(**options)
        self.assertEqual(_snapshot(work), before)

    def test_preflight_rejects_pending_operations_occupied_base_and_contended_lock(self):
        work, linked = self.root / "work", self.root / "linked"
        _git(self.root, "clone", str(self.seed), str(work))
        _git(work, "worktree", "add", "--detach", str(linked), "HEAD")
        options = dict(expected_base_oid=self.initial, branch_oids={"feature": self.initial},
                       state_dir=self.state, fetch=False)
        with self.assertRaisesRegex(JobsError, "HEAD"):
            merge_selected_branches(repo=linked, **options)
        for operation in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"):
            pending = work / ".git" / operation
            pending.write_bytes((self.initial + "\n").encode())
            with self.assertRaisesRegex(JobsError, "progress"):
                merge_selected_branches(repo=work, **options)
            pending.unlink()
        _git(linked, "symbolic-ref", "HEAD", "refs/heads/main")
        with self.assertRaisesRegex(JobsError, "another worktree"):
            merge_selected_branches(repo=work, **options)
        key = hashlib.sha256(os.path.normcase(str(work / ".git")).encode()).hexdigest()
        lock = self.state / "locks" / f"repo-{key}.lock"
        self.assertEqual(list(lock.parent.glob("repo-*.lock")), [lock])
        with FileLock(lock), patch.object(branches, "FileLock", lambda p: FileLock(p, timeout=0)):
            with self.assertRaisesRegex(JobsError, "lock"):
                merge_selected_branches(repo=linked, **options)


    def test_offline_sha256_chain_preserves_fetch_head_and_overrides_squash(self):
        repo, work = self.root / "sha256", self.root / "consumer"
        _git(self.root, "init", "--object-format=sha256", "-b", "main", str(repo))
        base = _record(repo, "main", None, {"base": b"base\n"})
        a = _record(repo, "a", base, {"a": b"a\n"}, subject="old subject")
        tree = _git(repo, "rev-parse", f"{a}^{{tree}}")
        for index in range(15):
            a = _git(repo, "commit-tree", tree, "-p", a, "-m", f"change {index}")
        _git(repo, "update-ref", "refs/heads/a", a)
        b = _record(repo, "b", base, {"b": b"b\n"})
        _git(self.root, "clone", str(repo), str(work))
        _git(work, "config", "branch.main.mergeOptions", "--squash")
        fetch_head = work / ".git" / "FETCH_HEAD"
        fetch_head.write_bytes(b"preserve this\n")
        with self.assertRaisesRegex(JobsError, "Secret guard"):
            inspect_git_branches(repo=work, fetch=False, extra_patterns=["old subject"])
        report = inspect_git_branches(repo=work, fetch=False)
        self.assertEqual(len(report["base_oid"]), 64)
        recent = report["branches"][0]["recent_commits"]
        self.assertEqual(len(recent), 15)
        self.assertEqual(recent[0]["subject"], "change 14")
        self.assertEqual(report["pair_conflicts"][0]["status"], "clean")
        with patch.object(branches, "default_state_dir", return_value=self.state):
            result = merge_selected_branches(
                repo=work, branch_oids={"b": b, "a": a}, expected_base_oid=base,
                fetch=False, dry_run=False, confirm_merge=True,
            )
        self.assertEqual(result["branches"], ["b", "a"])
        self.assertEqual(_git(work, "rev-parse", "HEAD"), result["new_head_oid"])
        self.assertEqual(_git(work, "rev-parse", "HEAD^2"), a)
        self.assertEqual(_git(work, "show", "-s", "--format=%P", "HEAD^1"), f"{base} {b}")
        self.assertEqual(_git(work, "status", "--porcelain"), "")
        self.assertEqual(fetch_head.read_bytes(), b"preserve this\n")


    def test_apply_rechecks_worktree_and_cleans_temporary_ref_on_failure(self):
        feature = _record(self.seed, "feature", self.initial, {"file": b"ok\n"})
        work = self.root / "work"
        _git(self.root, "clone", str(self.seed), str(work))
        before = _git(work, "show-ref")
        run = branches._run_isolated_git
        dirty = work / "concurrent edit"

        def edit_after_import(cwd, *args, **kwargs):
            result = run(cwd, *args, **kwargs)
            if cwd == work and args[0] == "fetch":
                dirty.write_bytes(b"preserve\n")
            return result

        with patch.object(branches, "_run_isolated_git", side_effect=edit_after_import):
            with self.assertRaisesRegex(JobsError, "clean"):
                merge_selected_branches(
                    repo=work, branch_oids={"feature": feature}, expected_base_oid=self.initial,
                    fetch=False, state_dir=self.state, dry_run=False, confirm_merge=True,
                )
        self.assertEqual(dirty.read_bytes(), b"preserve\n")
        self.assertEqual(_git(work, "show-ref"), before)
        self.assertFalse((work / ".git" / "FETCH_HEAD").exists())
        self.assertFalse((work / "file").exists())

    def test_apply_rejects_local_url_rewrites_before_import(self):
        feature = _record(self.seed, "feature", self.initial, {"file": b"ok\n"})
        work = self.root / "work"
        _git(self.root, "clone", str(self.seed), str(work))
        prefix = Path(tempfile.gettempdir()).as_posix() + "/"
        _git(work, "config", "url.ext::invalid.insteadOf", prefix)
        before = _snapshot(work)
        with self.assertRaisesRegex(JobsError, "rewritten"):
            merge_selected_branches(
                repo=work, branch_oids={"feature": feature}, expected_base_oid=self.initial,
                fetch=False, state_dir=self.state, dry_run=False, confirm_merge=True,
            )
        self.assertEqual(_snapshot(work), before)

    def test_isolated_process_settings_and_remote_protocols(self):
        def check_settings(cmd, **kwargs):
            env = kwargs["env"]
            self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https:ssh:file:local")
            self.assertIn("-o BatchMode=yes", env["GIT_SSH_COMMAND"])
            for name in ("CONFIG_NOSYSTEM", "ATTR_NOSYSTEM", "NO_REPLACE_OBJECTS",
                         "NO_LAZY_FETCH", "LFS_SKIP_SMUDGE"):
                self.assertEqual(env[f"GIT_{name}"], "1")
            for name in ("OPTIONAL_LOCKS", "TERMINAL_PROMPT"):
                self.assertEqual(env[f"GIT_{name}"], "0")
            hooks = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("core.hooksPath="))
            self.assertEqual(list(Path(hooks).iterdir()), [])
            for setting in ("core.fsmonitor=false", "gc.auto=0", "maintenance.auto=false",
                            "core.quotePath=false", "diff.external=false"):
                self.assertIn(setting, cmd)
            raise subprocess.TimeoutExpired(cmd, 45, stderr=b"private diagnostic")

        with patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": "unsafe", "GIT_SSH_COMMAND": "bad"}):
            with patch.object(branches.subprocess, "run", side_effect=check_settings):
                with self.assertRaisesRegex(JobsError, r"^Isolated git fetch failed\.$"):
                    branches._run_isolated_git(self.seed, "fetch")

        for url in ("ssh://git@host/path", "git@host:owner/repo", "https://host/repo"):
            _git(self.seed, "config", "remote.origin.url", url)
            self.assertEqual(branches._remote_url(self.seed, "origin"), url)
        _git(self.seed, "config", "remote.origin.url", self.seed.as_uri())
        self.assertEqual(Path(branches._remote_url(self.seed, "origin")), self.seed)
        _git(self.seed, "config", "--add", "remote.origin.url", "ext::invalid")
        with self.assertRaisesRegex(JobsError, "remote"):
            branches._remote_url(self.seed, "origin")
