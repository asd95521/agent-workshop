from __future__ import annotations

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
from pathlib import Path
from unittest.mock import patch

from agent_workshop.jobs import (
    SOURCE_RUNNERS,
    JobsError,
    append_review,
    create_inbox_item,
    create_job,
    get_inbox_item,
    inbox_summary,
    list_inbox_items,
    mark_inbox_item,
    notify_desktop,
    run_job,
    update_job,
)
from agent_workshop.jobs.pair_coverage import analyze_pairs
from agent_workshop.roles import (
    RolesError,
    create_role,
    create_team,
    record_lesson,
    resolve_managed_path,
)
from tests.unit.test_jobs_git_branches import _git, _record, _snapshot


class JobsRunnerAndInboxTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        self.user = self.root / "user"
        self.state = self.root / "state"
        self.inbox = self.state / "inbox"
        self.project.mkdir()
        self.user.mkdir()
        self.roots = dict(project_root=self.project, user_root=self.user)
        self.options = dict(**self.roots, state_dir=self.state)
        create_role("reviewer", **self.roots, skills=["review"])
        create_job(
            "watch", **self.roots, schedule={"cron": "0 15 * * *"},
            source={"repo": "work", "fetch": True},
            assignee={"target_type": "role", "name": "reviewer", "scope": "project"},
        )

    def cursors(self):
        return list(self.state.glob("jobs/*/cursor.json"))

    def test_dry_run_live_skip_and_force_refresh_lessons(self) -> None:
        seed, work = self.root / "seed", self.project / "work"
        _git(self.root, "init", "-b", "main", str(seed))
        initial = _record(seed, "main", None, {"app.txt": b"initial\n", "base": b"1\n"})
        _git(self.root, "clone", str(seed), str(work))
        alice = _record(seed, "alice/clean", initial, {"app.txt": b"change\n"})
        bob = _record(seed, "bob/conflict", initial, {"base": b"2\n"})
        base = _record(seed, "main", initial, {"base": b"3\n"})
        lesson = record_lesson(
            "reviewer", trigger="app.txt", rule="Check tests", reason="Shared file",
            tier="topic", tags=["app"], scope="review", idempotency_key="first", **self.options,
        )
        before = _snapshot(work, self.state)
        dry = run_job("watch", dry_run=True, **self.options)
        self.assertEqual(dry["review_stage"], "static_only")
        self.assertEqual(dry["recalled_lesson_ids"], [lesson["lesson_id"]])
        self.assertFalse(self.inbox.exists())
        self.assertEqual(self.cursors(), [])
        self.assertEqual(_snapshot(work, self.state), before)

        live = run_job("watch", **self.options)
        self.assertEqual(live["severity"], "action_required")
        self.assertEqual(live["report"]["base_oid"], base)
        self.assertNotEqual(dry["run_id"], live["run_id"])
        self.assertEqual(dry["report"]["idempotency_key"], live["report"]["idempotency_key"])
        item_id = live["inbox_item_id"]
        self.assertRegex(item_id, r"^inbox-\d{8}T\d{12}Z-[0-9a-f]{8}$")
        item = get_inbox_item(item_id, state_dir=self.state)
        self.assertEqual(item["report"], live["report"])
        self.assertEqual(item["status"], "unread")
        self.assertEqual(item["cited_lesson_ids"], [])
        for name in ("watch", "reviewer", "alice/clean", "bob/conflict", "isolate-only"):
            self.assertIn(name, item["conversation_prompt"])
        self.assertTrue(item["report"]["branches"][1]["findings"])
        (cursor,) = self.cursors()
        saved = json.loads(cursor.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], "v1")
        self.assertEqual(saved["owner_key"], item["owner_key"])
        self.assertEqual(saved["base_oid"], base)
        self.assertEqual(saved["branches"], {"alice/clean": alice, "bob/conflict": bob})
        self.assertTrue(saved["source_fingerprint"])

        before = _snapshot(self.state)
        skipped = run_job("watch", **self.options)
        self.assertFalse(skipped["has_changes"])
        self.assertIsNone(skipped["inbox_item_id"])
        self.assertEqual(_snapshot(self.state), before)
        new = record_lesson(
            "reviewer", trigger="base", rule="Keep version", reason="Protect the baseline",
            scope="review", idempotency_key="second", **self.options,
        )
        forced = run_job("watch", force_review=True, **self.options)
        self.assertIn(new["lesson_id"], forced["recalled_lesson_ids"])
        self.assertEqual(inbox_summary(state_dir=self.state)["unread"], 2)
        mark_inbox_item(item_id, status="resolved", state_dir=self.state)
        counts = inbox_summary(state_dir=self.state)
        self.assertEqual((counts["unread"], counts["resolved"]), (1, 1))

    def make_item(self, **overrides):
        fields = dict(
            job_id="watch", job_name="Watch", scope="user", owner_key="user", run_id="run-1",
            severity="attention", title="Review", summary="One branch", state_dir=self.state,
            report={"branches": [{"branch": "topic", "head_oid": "a" * 40}]},
            recalled_lesson_ids=["known", "unused"],
        )
        return create_inbox_item(**(fields | overrides))

    def test_repair_index_from_items_and_filter_lightweight_page(self) -> None:
        first = self.make_item()
        second = self.make_item(scope="project", owner_key="project:other", run_id="run-2")
        index = self.inbox / "index.json"
        original = index.read_bytes()
        for damaged in (None, b"{broken", original.replace(b"unread", b"archived"), b"{}"):
            with self.subTest(damaged=damaged is None):
                if damaged is None:
                    index.unlink()
                else:
                    index.write_bytes(damaged)
                page = list_inbox_items(status="unread", limit=1, state_dir=self.state)
                self.assertEqual(page["total"], 2)
                self.assertEqual(page["items"][0]["item_id"], second["item_id"])
                self.assertNotIn("report", page["items"][0])
                self.assertEqual(index.read_bytes(), original)
        page = list_inbox_items(job_id="watch", offset=1, state_dir=self.state)
        self.assertEqual([i["item_id"] for i in page["items"]], [first["item_id"]])
        self.assertEqual(inbox_summary(scope="user", state_dir=self.state)["total"], 1)
        self.assertEqual(list_inbox_items(owner_key="user", state_dir=self.state)["total"], 1)
        path = self.inbox / "items" / (first["item_id"] + ".json")
        path.write_text(json.dumps(first | {"status": "read"}), encoding="utf-8")
        self.assertEqual(inbox_summary(state_dir=self.state)["read"], 1)

    def test_owner_keys_filter_before_pagination_and_summary(self) -> None:
        project = f"project:{os.path.normcase(str(self.project))}"
        user = self.make_item()
        own = self.make_item(scope="project", owner_key=project, severity="action_required")
        self.make_item(scope="project", owner_key="project:other")
        options = dict(state_dir=self.state, owner_keys=("user", project))
        page = list_inbox_items(limit=1, **options)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["items"][0]["item_id"], own["item_id"])
        second = list_inbox_items(offset=1, **options)
        self.assertEqual(second["items"][0]["item_id"], user["item_id"])
        counts = inbox_summary(**options)
        self.assertEqual((counts["total"], counts["unread"], counts["action_required"]), (2, 2, 1))
        self.assertEqual(inbox_summary(scope="project", **options)["total"], 1)
        self.assertEqual(inbox_summary(owner_key="project:other", **options)["total"], 0)
        for read in (list_inbox_items, inbox_summary):
            self.assertEqual(read(state_dir=self.state, owner_keys=())["total"], 0)
            with self.assertRaises(JobsError):
                read(state_dir=self.state, owner_keys="user")

    def test_corrupt_items_do_not_block_rebuild_delivery_or_healthy_updates(self) -> None:
        healthy = self.make_item()
        damaged = [self.make_item() for _ in range(4)]
        items = self.inbox / "items"
        bodies = (
            b"{private-content", b"\xff", b"{}",
            json.dumps(damaged[-1] | {"summary": "\ud800"}).encode(),
        )
        for item, body in zip(damaged, bodies):
            (items / f"{item['item_id']}.json").write_bytes(body)
        (items / "private-filename.json").write_bytes(b"{}")
        index = self.inbox / "index.json"
        index.write_bytes(b"broken")
        options = dict(state_dir=self.state)
        with self.assertLogs("agent_workshop.jobs.inbox", level="WARNING") as warnings:
            page = list_inbox_items(**options)
            self.assertEqual([row["item_id"] for row in page["items"]], [healthy["item_id"]])
            self.assertEqual(json.loads(index.read_bytes())["items"], page["items"])
            mark_inbox_item(healthy["item_id"], status="read", **options)
            self.make_item()
            with patch.dict(SOURCE_RUNNERS, {"git-branches": self.source}):
                run = run_job("watch", **self.options)
            self.assertTrue(run["inbox_item_id"])
            self.assertEqual(inbox_summary(**options)["total"], 3)
            self.assertEqual(inbox_summary(**options)["read"], 1)
        log = "\n".join(warnings.output)
        self.assertNotIn("private-", log)
        self.assertNotIn(str(self.root), log)
        for item, body in zip(damaged, bodies):
            item_id = item["item_id"]
            self.assertIn(f"{item_id}.json", log)
            with self.subTest(item_id=item_id):
                with self.assertRaises(JobsError):
                    get_inbox_item(item_id, **options)
                with self.assertRaises(JobsError):
                    mark_inbox_item(item_id, status="archived", **options)
                with self.assertRaises(JobsError):
                    append_review(
                        item_id, run_id="run-1", expected_branch_oids={}, branch_reviews=[],
                        review_stage="review_failed", **options,
                    )
                self.assertEqual((items / f"{item_id}.json").read_bytes(), body)

    def test_custom_patterns_only_scan_selected_metadata_and_current_item(self) -> None:
        other = self.make_item(scope="project", owner_key="project:test", summary="restricted-13")
        guard = dict(extra_patterns=[r"restricted-[0-9]+"])
        options = dict(state_dir=self.state, **guard)
        own = self.make_item(scope="project", owner_key="project:own", **guard)
        self.make_item(report={"body": "restricted-12"})
        mark_inbox_item(own["item_id"], status="read", **options)
        append_review(
            own["item_id"], run_id="run-1", expected_branch_oids={"topic": "a" * 40},
            branch_reviews=[{"branch": "topic", "opinion": "ok", "reason": "checked"}],
            **options,
        )
        index = self.inbox / "index.json"
        index.write_bytes(b"broken")
        for read in (list_inbox_items, inbox_summary):
            with self.assertRaisesRegex(JobsError, "custom_pattern_0") as blocked:
                read(owner_key="project:test", **options)
            self.assertNotIn("restricted-13", str(blocked.exception))
            self.assertEqual(index.read_bytes(), b"broken")
        selected = ("user", "project:own")
        page = list_inbox_items(owner_keys=selected, **options)
        self.assertCountEqual([row["owner_key"] for row in page["items"]], selected)
        self.assertEqual(len(json.loads(index.read_bytes())["items"]), 3)
        self.assertEqual(inbox_summary(owner_keys=selected, **options)["read"], 1)
        self.assertEqual(list_inbox_items(scope="user", **options)["total"], 1)
        self.assertEqual(inbox_summary(owner_key="project:own", **options)["total"], 1)
        before = _snapshot(self.inbox)
        with self.assertRaisesRegex(JobsError, "custom_pattern_0"):
            list_inbox_items(owner_keys=("project:test",), offset=1, **options)
        with self.assertRaisesRegex(JobsError, "custom_pattern_0"):
            get_inbox_item(other["item_id"], **options)
        with self.assertRaisesRegex(JobsError, "custom_pattern_0"):
            mark_inbox_item(other["item_id"], status="read", **options)
        with self.assertRaisesRegex(JobsError, "custom_pattern_0"):
            self.make_item(extra_patterns=["^items$"])
        self.assertEqual(_snapshot(self.inbox), before)

    def test_review_binds_run_and_tip_and_keeps_citations_separate(self) -> None:
        item_id = self.make_item()["item_id"]
        entry = dict(branch="topic", opinion="hold", reason="Check this change",
                     cited_lesson_ids=["known", "known"], uncertainties=["Test coverage"])
        args = dict(run_id="run-1", expected_branch_oids={"topic": "a" * 40},
                    branch_reviews=[entry], state_dir=self.state)
        before = _snapshot(self.inbox)
        for changes in (
            {"run_id": "another"}, {"expected_branch_oids": {"topic": "b" * 40}},
            {"expected_branch_oids": {}}, {"branch_reviews": [entry | {"branch": "other"}]},
            {"branch_reviews": [entry | {"opinion": ""}]}, {"review_stage": "static_only"},
            {"branch_reviews": [entry | {"uncertainties": "bad"}]},
            {"branch_reviews": [entry | {"cited_lesson_ids": [1]}]},
            {"extra_patterns": ["Check this change"]},
        ):
            with self.subTest(changes=changes), self.assertRaises(JobsError):
                append_review(item_id, **(args | changes))
        self.assertEqual(_snapshot(self.inbox), before)
        reviewed = append_review(item_id, summary_note="Pending tests", **args)
        self.assertEqual(reviewed["review_stage"], "reviewed")
        self.assertEqual(reviewed["cited_lesson_ids"], ["known"])
        self.assertEqual(reviewed["recalled_lesson_ids"], ["known", "unused"])
        self.assertIn("Pending tests", reviewed["summary"])
        self.assertEqual(get_inbox_item(item_id, state_dir=self.state), reviewed)
        self.assertEqual(inbox_summary(state_dir=self.state)["unread"], 1)
        failed = append_review(item_id, **(args | {
            "branch_reviews": [], "review_stage": "review_failed", "summary_note": "Timed out",
        }))
        self.assertEqual(failed["review_stage"], "review_failed")
        self.assertEqual(failed["branch_reviews"], reviewed["branch_reviews"])

    @staticmethod
    def source(*, previous_cursor, **options):
        old = previous_cursor or {}
        branch = {
            "branch": "topic", "head_oid": "a" * 40, "merge_status": "clean",
            "delta_status": "unchanged" if old.get("branches") else "new",
            "conflict_paths": [], "authors": ["Alice"], "recent_commits": [],
            "changed_files": ["app.txt"], "blocked_files": [], "diff_check_locations": [],
            "patch_excerpts": [{"path": "app.txt", "patch": "first line\n+review this"}],
        }
        return {
            "base_branch": "main", "base_oid": "b" * 40, "base_advanced": False,
            "branches": [branch], "deleted_branches": [], "pair_conflicts": [],
        }

    def test_guard_covers_generated_text_and_decoded_nested_values_before_writes(self) -> None:
        with patch.dict(SOURCE_RUNNERS, {"git-branches": self.source}):
            for pattern in (
                "review this", "isolate-only", "个分支", "source_fingerprint", "unread", "^items$",
            ):
                with self.subTest(pattern=pattern):
                    with self.assertRaisesRegex(JobsError, "Secret guard"):
                        run_job("watch", extra_patterns=[pattern], **self.options)
                    self.assertFalse(self.inbox.exists())
                    self.assertEqual(self.cursors(), [])
            run_job("watch", **self.options)
            (self.inbox / "index.json").write_bytes(b"{bad")
            before = _snapshot(self.state)
            run_job("watch", dry_run=True, force_review=True, **self.options)
            self.assertEqual(_snapshot(self.state), before)
            report = self.source(previous_cursor=None)
            secret = "password" + ' = "notforstorage"'
            report["branches"][0]["findings"] = [secret]
            with patch.dict(SOURCE_RUNNERS, {"git-branches": lambda **kw: report}):
                with self.assertRaisesRegex(JobsError, "Secret guard") as caught:
                    run_job("watch", force_review=True, **self.options)
                self.assertNotIn(secret, str(caught.exception))
            self.assertEqual(_snapshot(self.state), before)

    def test_inbox_scans_before_recovery_and_rejects_bad_paths(self) -> None:
        item_id = self.make_item()["item_id"]
        (self.inbox / "index.json").write_bytes(b"broken")
        before = _snapshot(self.inbox)
        with self.assertRaises(JobsError):
            self.make_item(extra_patterns=["One branch"])
        with self.assertRaises(JobsError):
            get_inbox_item(item_id, extra_patterns=["unused"], state_dir=self.state)
        with self.assertRaises(JobsError):
            mark_inbox_item(item_id, status="read", extra_patterns=["unused"], state_dir=self.state)
        with self.assertRaises(JobsError):
            get_inbox_item("../index", state_dir=self.state)
        with self.assertRaises(JobsError):
            list_inbox_items(limit=-1, state_dir=self.state)
        self.assertEqual(_snapshot(self.inbox), before)

    def test_managed_path_rejection_and_default_state_root(self) -> None:
        with patch("agent_workshop.jobs.inbox.default_state_dir", return_value=self.state):
            item = self.make_item(state_dir=None)
            self.assertEqual(get_inbox_item(item["item_id"]), item)
        before = _snapshot(self.inbox)
        for leaf in ("inbox.lock", "index.json", item["item_id"] + ".json",
                     "run.lock", "cursor.lock", "cursor.json"):
            def reject_link(root, path):
                if path.name == leaf:
                    raise RolesError("Linked managed path")
                return resolve_managed_path(root, path)

            with self.subTest(leaf=leaf), patch(
                "agent_workshop.jobs.registry.resolve_managed_path", side_effect=reject_link,
            ), patch.dict(SOURCE_RUNNERS, {"git-branches": self.source}):
                with self.assertRaisesRegex(JobsError, "Linked managed path"):
                    run_job("watch", **self.options)
                self.assertEqual(self.cursors(), [])
                self.assertEqual(_snapshot(self.inbox), before)

    def test_pair_coverage_in_summary_prompt_and_uncertainties(self) -> None:
        for size, base_bad, checked, collisions, budget in (
            (0, 0, 0, 0, 0), (1, 0, 0, 0, 0),
            (5, 5, 0, 0, 0), (5, 4, 0, 0, 0),
            (5, 0, 4, 0, 6), (5, 1, 4, 1, 2), (5, 0, 10, 0, 0),
        ):
            with self.subTest(size=size, base=base_bad, checked=checked):
                source = self.source(previous_cursor=None)
                branches = source["branches"] = [
                    source["branches"][0] | {
                        "branch": f"topic-{i}", "merge_status": "conflict" if i < base_bad else "clean",
                    } for i in range(size)
                ]
                source["deleted_branches"] = ["deleted"]
                source["uncertainties"] = ["Existing uncertainty"]
                planned = size * (size - 1) // 2
                skipped = planned - checked - budget
                statuses = (
                    ["skipped_base_conflict"] * skipped + ["conflict"] * collisions
                    + ["clean"] * (checked - collisions) + ["skipped_budget"] * budget
                )
                source["pair_conflicts"] = [
                    {"left": a["branch"], "right": b["branch"], "status": status}
                    for (a, b), status in zip(combinations(branches, 2), statuses, strict=True)
                ]
                with patch.dict(SOURCE_RUNNERS, {"git-branches": lambda **kw: source}):
                    result = run_job("watch", dry_run=True, **self.options)
                report = result["report"]
                self.assertEqual(report["pair_coverage"], {
                    "planned": planned, "checked": checked, "conflict": collisions,
                    "clean": checked - collisions, "skipped_base_conflict": skipped,
                    "skipped_budget": budget, "unknown": 0, "invalid_rows": 0,
                })
                self.assertIn("Existing uncertainty", report["uncertainties"])
                self.assertEqual(result["severity"], "action_required" if base_bad else "attention")
                self.assertIn(f"{base_bad} 个与基线冲突", result["summary"])
                for text in (result["summary"], result["conversation_prompt"]):
                    self.assertIn(
                        f"配对检查 {checked}/{planned}" if planned else "无需配对", text,
                    )
                    if planned and not checked:
                        self.assertIn("尚未判定", text)
                        self.assertNotIn("0 组配对冲突", text)
                    if collisions:
                        self.assertIn("1/4 组冲突", text)
                    if budget and not collisions:
                        self.assertIn("已查 4 组无冲突", text)
                    self.assertEqual("未发现配对冲突" in text, planned == checked > 0)
                    for n, reason in ((skipped, "基线问题"), (budget, "检查次数限制")):
                        if n:
                            note = f"{n} 组因{reason}跳过。"
                            self.assertIn(note, text)
                            self.assertIn(note, report["uncertainties"])
                self.assertEqual(report["pair_conflicts"], source["pair_conflicts"])
        self.assertFalse(self.state.exists())

    def test_unrelated_base_is_not_a_pair_collision(self) -> None:
        source = self.source(previous_cursor=None)
        source["branches"].append(source["branches"][0] | {
            "branch": "orphan", "merge_status": "no_common_ancestor",
        })
        source["pair_conflicts"] = [
            {"left": "topic", "right": "orphan", "status": "skipped_base_conflict"},
        ]
        with patch.dict(SOURCE_RUNNERS, {"git-branches": lambda **kw: source}):
            result = run_job("watch", dry_run=True, **self.options)
        self.assertEqual(result["severity"], "action_required")
        self.assertIn("1 个与基线无共同祖先", result["summary"])
        self.assertIn("0 个与基线冲突", result["summary"])
        self.assertIn("0/1", result["summary"])
        self.assertEqual(result["report"]["pair_coverage"]["conflict"], 0)
        self.assertEqual(result["report"]["branches"][0]["findings"], [])

    def test_legacy_pair_view_preserves_original_review_and_index(self) -> None:
        summary = "基线 main，检查 3 个分支，2 个无法直接合入，0 组配对冲突，0 个分支已删除。"
        branch = self.source(previous_cursor=None)["branches"][0]
        raw = {
            "base_branch": "main", "branches": [branch | {"branch": n} for n in "abc"],
            "pair_conflicts": [
                {"left": a, "right": b, "status": "skipped_base_conflict"}
                for a, b in combinations("abc", 2)
            ],
            "uncertainties": ["Check evidence"],
        }
        item = self.make_item(report=raw, summary=summary + "\nManual review")
        before = _snapshot(self.inbox)
        options = {"state_dir": self.state}
        (row,) = list_inbox_items(**options)["items"]
        self.assertIn("旧版配对摘要待核对", row["summary"])
        self.assertNotIn("0 组配对冲突", row["summary"])
        self.assertNotIn("report", row)
        with self.assertRaises(JobsError):
            list_inbox_items(**options, extra_patterns=["旧版配对摘要待核对"])
        view = get_inbox_item(item["item_id"], **options)
        self.assertEqual(view["original_summary"], item["summary"])
        self.assertIn("0/3", view["summary"])
        self.assertIn("尚未判定", view["conversation_prompt"])
        self.assertEqual(view["report"]["pair_coverage"]["skipped_base_conflict"], 3)
        self.assertIn("Check evidence", view["report"]["uncertainties"])
        with self.assertRaises(JobsError):
            get_inbox_item(item["item_id"], extra_patterns=["按历史明细复核"], **options)
        self.assertEqual(_snapshot(self.inbox), before)
        marked = mark_inbox_item(item["item_id"], status="read", **options)
        self.assertEqual(marked["summary"], view["summary"])
        path = self.inbox / "items" / (item["item_id"] + ".json")
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["summary"], item["summary"])
        self.assertEqual(saved["report"], raw)
        self.assertNotIn("original_summary", saved)

    def test_pair_rows_are_unordered_distinct_and_unknown_when_evidence_is_missing(self) -> None:
        branch = self.source(previous_cursor=None)["branches"][0]
        report = {
            "base_branch": "main", "branches": [branch | {"branch": n} for n in "abcd"],
            "pair_conflicts": [
                {"left": "b", "right": "a", "status": "conflict"},
                {"left": "a", "right": "b", "status": "conflict"},
                {"left": "b", "right": "c", "status": "clean"},
                {"left": "c", "right": "b", "status": "conflict"},
                {"left": "b", "right": "c", "status": "clean"},
                {"left": "c", "right": "d", "status": "no_common_ancestor"},
                {"left": "d", "right": "a", "status": None},
                {"left": "a", "right": "a", "status": "clean"},
                {"left": "a", "right": "foreign", "status": "conflict"},
                None, {"left": [], "right": "b"},
            ],
        }
        coverage, partners = analyze_pairs(report)
        self.assertEqual(coverage.planned, 6)
        self.assertEqual(coverage.checked, 1)
        self.assertEqual(coverage.conflict, 1)
        self.assertEqual(coverage.unknown, 5)
        self.assertEqual(coverage.invalid_rows, 4)
        self.assertEqual(partners, {"a": ["b"], "b": ["a"]})
        missing = self.make_item(report={"branches": report["branches"]})
        derived = get_inbox_item(missing["item_id"], state_dir=self.state)
        self.assertEqual(derived["report"]["pair_coverage"]["unknown"], 6)
        self.assertIn("5 组配对结果未知", coverage.summary())
        for changes, expected in (
            ({"pair_conflicts": None}, 6), ({"pair_conflicts": []}, 6),
            ({"pair_conflicts": [], "pair_coverage": {"planned": 6, "checked": 6}}, 6),
            ({"branches": None}, None), ({"branches": [{}]}, None),
        ):
            bad = self.make_item(report=report | changes)
            view = get_inbox_item(bad["item_id"], state_dir=self.state)
            self.assertEqual(view["report"]["pair_coverage"]["unknown"], expected)
            self.assertIn("未知", view["summary"])
            self.assertNotIn("未发现配对冲突", view["summary"])

    def test_severity_distinguishes_pair_outcomes_and_skipped_checks(self) -> None:
        for status, expected in (
            ("conflict", "action_required"), ("no_common_ancestor", "action_required"),
            ("skipped_budget", "attention"),
            ("clean", "attention"),
        ):
            report = self.source(previous_cursor=None)
            report["branches"].append(report["branches"][0] | {"branch": "other"})
            report["pair_conflicts"] = [{"left": "topic", "right": "other", "status": status}]
            with self.subTest(status=status), patch.dict(
                SOURCE_RUNNERS, {"git-branches": lambda **kw: report},
            ):
                result = run_job("watch", dry_run=True, **self.options)
                self.assertEqual(result["severity"], expected)
                checked = result["report"]
                self.assertEqual(bool(checked["uncertainties"]),
                                 status in ("skipped_budget", "no_common_ancestor"))
                self.assertEqual(bool(checked["branches"][0]["findings"]), status == "conflict")
        for field in ("diff_check_locations", "blocked_files"):
            report = self.source(previous_cursor=None)
            report["branches"][0][field] = ["app.txt"]
            with self.subTest(field=field), patch.dict(
                SOURCE_RUNNERS, {"git-branches": lambda **kw: report},
            ):
                result = run_job("watch", dry_run=True, **self.options)
                self.assertEqual(result["severity"], "action_required")

    def test_team_and_direct_role_scope_and_owner_isolation(self) -> None:
        create_role("reviewer", scope="user", **self.roots, skills=["global"])
        create_role("second", **self.roots, skills=["review", "qa"], knowledge=[
            {"name": "Guide", "path": "docs", "summary": "Test guide"},
        ])
        create_team("panel", scope="user", members=["reviewer", "second"], **self.roots)
        create_team("panel", scope="project", members=["second"], **self.roots)
        update_job("watch", **self.roots,
                   assignee={"target_type": "team", "name": "panel", "scope": "user"})
        create_job("watch", scope="user", **self.roots, schedule={"cron": "0 9 * * *"},
                   assignee={"target_type": "role", "name": "reviewer", "scope": "user"})
        with patch.dict(SOURCE_RUNNERS, {"git-branches": self.source}):
            project = run_job("watch", **self.options)
            user = run_job("watch", scope="user", **self.options)
            self.assertEqual(user["assignee_context"]["skills"], ["global"])
            context = project["assignee_context"]
            self.assertEqual(context["scope"], "user")
            self.assertEqual(context["members"], ["reviewer", "second"])
            self.assertEqual(context["skills"], ["review", "qa"])
            self.assertEqual(context["members_context"][0]["scope"], "project")
            self.assertEqual(project["report"]["knowledge_sources"][0]["name"], "Guide")
            self.assertEqual(len(self.cursors()), 2)
            self.assertIn(os.path.normcase(str(self.project)), project["owner_key"])
            for owner in (project["owner_key"], user["owner_key"]):
                self.assertEqual(inbox_summary(owner_key=owner, state_dir=self.state)["unread"], 1)
            update_job("watch", **self.roots, assignee={"name": "missing"})
            with self.assertRaises(JobsError):
                run_job("watch", force_review=True, **self.options)
            self.assertEqual(inbox_summary(state_dir=self.state)["total"], 2)

    def test_commit_order_notifications_and_delivery_failure(self) -> None:
        self.assertEqual(notify_desktop("a", "b", enabled=False),
                         {"sent": False, "reason": "disabled"})
        with patch("agent_workshop.jobs.inbox.subprocess.run", side_effect=FileNotFoundError):
            self.assertFalse(notify_desktop("a", "b")["sent"])
        update_job("watch", **self.roots, notify={"desktop_alert": True})
        observed = []

        def fail_notification(title, message, *, enabled):
            observed.append((enabled, (self.inbox / "index.json").exists(), self.cursors()))
            raise OSError("not available")

        with patch.dict(SOURCE_RUNNERS, {"git-branches": self.source}), patch(
            "agent_workshop.jobs.runner.notify_desktop", side_effect=fail_notification,
        ):
            with patch("agent_workshop.jobs.inbox.atomic_write_text", side_effect=OSError):
                with self.assertRaises(JobsError):
                    run_job("watch", **self.options)
            self.assertEqual(self.cursors(), [])
            self.assertFalse(observed)
            live = run_job("watch", **self.options)
            self.assertEqual(observed, [(True, True, [])])
            self.assertEqual(live["severity"], "attention")
            self.assertEqual(len(self.cursors()), 1)
            skipped = run_job("watch", **self.options)
            self.assertEqual(skipped["severity"], "clean")
            self.assertEqual(len(observed), 1)

    def test_base_advance_and_deleted_branch_without_new_tips(self) -> None:
        update_job("watch", **self.roots, notify={"inbox": False})
        for advance, removed in ((True, []), (False, ["old"])):
            report = self.source(previous_cursor=None)
            report.update(base_advanced=advance, deleted_branches=removed, branches=[])
            with self.subTest(advance=advance), patch.dict(
                SOURCE_RUNNERS, {"git-branches": lambda **kw: report},
            ):
                result = run_job("watch", **self.options)
                self.assertTrue(result["has_changes"])
                self.assertIsNone(result["inbox_item_id"])
                self.assertFalse(self.inbox.exists())
                self.assertEqual(len(self.cursors()), 1)

    def test_concurrent_runs_serialize_and_source_change_invalidates_cursor(self) -> None:
        with patch.dict(SOURCE_RUNNERS, {"git-branches": self.source}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: run_job("watch", **self.options), range(2)))
            self.assertEqual(sum(r["has_changes"] for r in results), 1)
            self.assertEqual(inbox_summary(state_dir=self.state)["total"], 1)
            update_job("watch", **self.roots, source={"watch_branches": ["top*"]})
            new = run_job("watch", write_inbox=False, **self.options)
            self.assertTrue(new["has_changes"])
            self.assertIsNone(new["inbox_item_id"])
            self.assertFalse(run_job("watch", **self.options)["has_changes"])
            self.assertEqual(inbox_summary(state_dir=self.state)["total"], 1)
