"""Lossless lesson documents, bounded recall and isolated role state."""

from __future__ import annotations

import hashlib
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from agent_workshop.core.locking import atomic_write_text
from agent_workshop.roles import (
    LessonConflictError,
    LessonEntry,
    RolesError,
    apply_consolidate_lessons,
    build_role_context,
    create_role,
    list_lessons,
    load_role,
    parse_lessons_document,
    preview_consolidate_lessons,
    preview_context,
    recall_lessons,
    record_lesson,
    render_role_prompt,
    rollback_lessons,
    serialize_lessons_document,
    undo_lesson,
    update_role,
)
from agent_workshop.roles.lessons import _allocate_lesson_id
from agent_workshop.roles.registry import _definition_lock


def _block(lesson_id="L001", tier="core", rule="Check mesh", tags="", status="active"):
    return (
        f"<!-- agent-workshop:lessons:v1:start id={lesson_id} tier={tier} status={status} "
        f"scope=general created=2026-01-01T00:00:00Z tags={tags} -->\n"
        f"### {lesson_id} · Review\n"
        "- **Trigger**: Before release\n"
        f"- **Rule**: {rule}\n"
        "- **Reason**: Prevent regressions.\n"
        "<!-- agent-workshop:lessons:v1:end -->\n"
    )


class LessonDocumentTests(unittest.TestCase):
    def test_mixed_handwriting_fences_and_markers_round_trip_byte_for_byte(self):
        text = (
            "# Lessons\r\n\r\n- Old rule <!-- candidate: c1 -->\r\n"
            "````markdown\n```\n<!-- agent-workshop:lessons:v2:start id=FAKE -->\n````\n"
            + _block(tags="docs,API").replace("\n", "\r\n")
            + "\nKeep me here.\n\n\n  ~~~text\n"
            + _block("L999") + "  ~~~~\n"
            + _block("L002", "topic", "Verify input").rstrip()
            + "\n\nTail without a newline.  "
        )
        doc = parse_lessons_document(text)
        self.assertEqual([entry.lesson_id for entry in doc.entries], ["L001", "L002"])
        self.assertEqual(doc.entries[0], LessonEntry(
            "L001", "core", "Before release", "Check mesh", "Prevent regressions.",
            ("docs", "API"), "2026-01-01T00:00:00Z",
        ))
        with self.assertRaises(FrozenInstanceError):
            doc.entries[0].status = "retired"
        self.assertEqual(serialize_lessons_document(doc), text)
        legacy = "# Lessons\r\n\r\n- Old rule <!-- candidate: c1 -->"
        self.assertEqual(serialize_lessons_document(parse_lessons_document(legacy)), legacy)

    def test_fenced_end_and_field_inside_managed_block_are_literal(self):
        example = "```md\n<!-- agent-workshop:lessons:v1:end -->\n- **Rule**: fake\n```"
        text = _block(rule="Inspect example\n" + example)
        doc = parse_lessons_document(text)
        self.assertEqual(doc.entries[0].rule, "Inspect example\n" + example)
        self.assertEqual(serialize_lessons_document(doc), text)

    def test_bom_and_inline_code_do_not_hide_following_blocks(self):
        for prefix in ("\ufeff", "```inline example```\n\n"):
            with self.subTest(prefix=prefix):
                text = prefix + _block()
                doc = parse_lessons_document(text)
                self.assertEqual([entry.lesson_id for entry in doc.entries], ["L001"])
                self.assertEqual(serialize_lessons_document(doc), text)

    def test_serialize_new_entry_and_preserve_surrounding_text_on_edit(self):
        doc = parse_lessons_document("Intro\n\n" + _block() + "\nTail\n")
        doc.entries[0] = replace(doc.entries[0], status="retired")
        doc.entries.append(LessonEntry("L010", "topic", "审查", "复核", "避免遗漏", ("文档",)))
        text = serialize_lessons_document(doc)
        self.assertTrue(text.startswith("Intro\n\n<!-- agent-workshop:lessons:v1:start"))
        self.assertIn("status=retired", text)
        self.assertLess(text.index("Tail"), text.index("id=L010"))
        self.assertEqual(parse_lessons_document(text).entries, doc.entries)
        doc.entries.append(doc.entries[0])
        with self.assertRaises(RolesError):
            serialize_lessons_document(doc)

    def test_damaged_or_unsupported_blocks_fail_closed(self):
        valid = _block()
        for text in (
            valid.replace(":v1:", ":v2:"), valid + valid, valid.splitlines()[0],
            valid.splitlines()[-1], valid.replace(":end -->", ":end --"),
            valid.replace(":start ", ":star "), valid.splitlines()[0] + "\n" + valid,
            valid.replace("id=L001", "id=L001 id=L002"), valid.replace("id=L001", ""),
            valid.replace("tier=core", "tier=other"), valid.replace("active", "obsolete"),
            valid.replace("- **Rule**: Check mesh\n", ""),
        ):
            with self.subTest(text=text), self.assertRaises(RolesError):
                parse_lessons_document(text)


class RoleLessonsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / ".state"
        self.roots = dict(project_root=self.root, user_root=self.root / "user")
        self.text = (
            "# Lessons\n\n- Legacy note <!-- candidate: c1 -->\n"
            + _block("L001", "topic", "Check mesh size")
            + _block("L002", rule="Reject inverted elements")
            + "\nKeep this note.\n"
            + _block("L003", rule="Excess core")
            + _block("L004", "topic", "Run checks", tags="mesh,solver")
            + _block("L005", "topic", "Check units", tags="units")
            + _block("L006", "topic", "Old mesh tip", status="retired")
            + _block("L007", rule="Obsolete", status="retired")
        )
        role = create_role("review", core_lessons_limit=1, role_md="Role", playbook_md="Plan",
                           lessons_md=self.text, **self.roots)
        self.path = Path(role["path"]) / "LESSONS.md"

    def test_core_then_ranked_topics_and_listing(self):
        result = recall_lessons("review", query="MESH", tags=("Solver",), topic_limit=1,
                                **self.roots)
        self.assertEqual([e["lesson_id"] for e in result["entries"]], ["L002", "L004"])
        self.assertTrue(result["core_truncated"])
        self.assertTrue(result["over_core_limit"])
        for options in ({}, {"query": "no_match"}, {"query": "mesh", "topic_limit": 0}):
            result = recall_lessons("review", **options, **self.roots)
            self.assertEqual([e["lesson_id"] for e in result["entries"]], ["L002"])
        result = recall_lessons("review", tags=["units"], **self.roots)
        self.assertEqual([e["lesson_id"] for e in result["entries"]], ["L002", "L005"])
        active = list_lessons("review", state_dir=self.state, **self.roots)
        self.assertEqual([e["lesson_id"] for e in active], [f"L{i:03d}" for i in range(1, 6)])
        self.assertEqual(len(list_lessons("review", include_retired=True, **self.roots)), 7)
        self.assertFalse(self.state.exists())

    def test_topic_tag_in_a_query_without_word_separators(self):
        self.path.write_text(_block("L008", "topic", "检查离散误差", tags="网格"), encoding="utf-8")
        result = recall_lessons("review", query="如何检查网格质量？", **self.roots)
        self.assertEqual([e["lesson_id"] for e in result["entries"]], ["L008"])

    def test_concurrent_reads_create_no_state_and_hits_use_only_a_separate_lock(self):
        self.path.write_bytes(self.text.replace("\n", "\r\n").encode())
        original = self.path.read_bytes()
        modified = self.path.stat().st_mtime_ns

        def read(record):
            return recall_lessons("review", tags=["units"], state_dir=self.state,
                                  **({"record_hits": True} if record else {}), **self.roots)

        with _definition_lock(self.path.parent), ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(read, [False] * 8))
            self.assertTrue(all(result == results[0] for result in results))
            self.assertFalse(self.state.exists())
            list(pool.map(read, [True, False] * 8))
        (hits,) = self.state.glob("roles/*/lesson_hits.json")
        self.assertEqual(json.loads(hits.read_text(encoding="utf-8")), {"L002": 8, "L005": 8})
        self.assertFalse(list(self.state.rglob("lesson_seq.json")))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.path.stat().st_mtime_ns, modified)

    def test_sequence_survives_deletion_and_rollback_and_is_scoped_by_definition(self):
        role = load_role("review", **self.roots)
        with patch.dict(os.environ, {"AGENT_WORKSHOP_STATE_DIR": str(self.state)}):
            self.assertEqual(_allocate_lesson_id(role), "L008")
            recall_lessons("review", record_hits=True, **self.roots)
        (sequence,) = self.state.glob("roles/*/lesson_seq.json")
        self.assertTrue((sequence.parent / "lesson_hits.json").is_file())
        self.path.write_text("", encoding="utf-8")
        empty = load_role("review", **self.roots)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = pool.map(lambda _: _allocate_lesson_id(empty, state_dir=self.state), range(4))
            self.assertCountEqual(ids, ["L009", "L010", "L011", "L012"])
        self.path.write_text(self.text, encoding="utf-8")
        self.assertEqual(_allocate_lesson_id(role, state_dir=self.state), "L013")
        create_role("review", scope="user", **self.roots)
        other = load_role("review", scope="user", **self.roots)
        self.assertEqual(_allocate_lesson_id(other, state_dir=self.state), "L001")
        sequence.write_text("{}", encoding="utf-8")
        with self.assertRaises(RolesError):
            _allocate_lesson_id(role, state_dir=self.state)

    def test_context_only_reports_ids_of_complete_visible_lessons(self):
        opts = dict(query="mesh", tags=("solver",), topic_limit=1, state_dir=self.state)
        ctx = build_role_context("review", **opts, **self.roots)
        prompt = ctx["prompt"]
        self.assertEqual(ctx["lesson_ids"], ["L002", "L004"])
        self.assertEqual(prompt, render_role_prompt("review", **opts, **self.roots))
        for visible in ("Role", "Plan", "Legacy note", "Keep this note.", "L002",
                        "Reject inverted elements", "L004", "Run checks"):
            self.assertIn(visible, prompt)
        for hidden in ("<!--", "Check mesh size", "Excess core", "Old mesh tip", "Obsolete"):
            self.assertNotIn(hidden, prompt)
        limited = build_role_context("review", char_budget=len(prompt) - 5, **opts, **self.roots)
        self.assertLessEqual(len(limited["prompt"]), len(prompt) - 5)
        self.assertEqual(limited["lesson_ids"], ["L002"])
        self.assertNotIn("L004", limited["prompt"])
        self.assertFalse(self.state.exists())

    def test_preview_uses_real_lesson_packing_and_only_names_whole_entries(self):
        options = dict(query="mesh", tags=["solver"], topic_limit=1)
        prompt = build_role_context("review", **options, **self.roots)["prompt"]
        for limit in (0, 8, len(prompt) - 1, len(prompt), 16000):
            actual = build_role_context("review", char_budget=limit, **options, **self.roots)
            preview = preview_context("role", "review", char_budget=limit, scope="project",
                                      **options, **self.roots)
            member, = preview["members"]
            entries = [s for s in member["sections"] if s["kind"] == "lesson"]
            self.assertEqual(member["lesson_ids"], actual["lesson_ids"])
            self.assertEqual([e["lesson_id"] for e in entries if e["status"] == "full"], actual["lesson_ids"])
            if limit == len(prompt) - 1:
                self.assertEqual(member["lesson_ids"], ["L002"])
            if limit == len(prompt):
                self.assertEqual(member["lesson_ids"], ["L002", "L004"])
            reasons = {e["position"]: e.get("reason") for e in entries}
            self.assertEqual([reasons[n] for n in (1, 3, 5, 6, 7)],
                             ["topic_limit", "core_limit", "no_match", "retired", "retired"])
            for entry in entries:
                if entry.get("reason"):
                    self.assertNotIn("lesson_id", entry)
                    self.assertNotIn("excerpt", entry)
                    self.assertNotIn(f"L{entry['position']:03}", json.dumps(preview))
                else:
                    self.assertEqual(entry["excerpt"], actual["prompt"][entry["start"]:entry["end"]])
        zero = preview_context("role", "review", query="mesh", topic_limit=0, scope="project", **self.roots)
        reasons = {e["position"]: e.get("reason") for e in zero["members"][0]["sections"]
                   if e["kind"] == "lesson"}
        self.assertEqual(reasons[1], "topic_limit")
        self.assertEqual(reasons[5], "no_match")
        self.assertFalse(self.state.exists())

    def test_preview_checks_decoded_lesson_metadata_even_when_entry_is_retired(self):
        self.path.write_text(_block("L001", tags="masked%2Dtag", status="retired"), encoding="utf-8")
        with self.assertRaises(RolesError):
            preview_context("role", "review", scope="project", extra_patterns=("masked-tag",), **self.roots)

    def test_invalid_recall_options_do_not_record_hits(self):
        for options in ({"topic_limit": -1}, {"topic_limit": True}, {"tags": "mesh"},
                        {"record_hits": "false"}, {"query": None}):
            with self.subTest(options=options), self.assertRaises(RolesError):
                recall_lessons("review", state_dir=self.state, **options, **self.roots)
        self.assertFalse(self.state.exists())


class LessonLearningTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.roots = dict(project_root=root, user_root=root / "user")
        self.state = root / ".state"
        self.options = dict(state_dir=self.state, **self.roots)
        role = create_role("review", lessons_md="# Lessons\n", **self.roots)
        self.path = Path(role["path"]) / "LESSONS.md"
        self.snapshots = self.path.parent / "snapshots"

    def record(self, name="review", **edits):
        fields = dict(trigger="Loss weight", rule="Normalize residuals", reason="Avoid bias")
        return record_lesson(name, **(fields | edits), **self.options)

    def preview(self):
        return preview_consolidate_lessons("review", **self.options)

    def apply(self, plan, **edits):
        hashes = dict(expected_source_hash=plan["source_hash"],
                      expected_plan_hash=plan["plan_hash"])
        return apply_consolidate_lessons("review", **(hashes | edits), **self.options)

    def digest(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def plan_hash(self, plan, entries):
        data = dict(role=plan["role_name"], scope=plan["scope"],
                    source_hash=plan["source_hash"], proposed_entries=entries)
        encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    def test_record_validates_fields_and_scans_before_persisting(self):
        original = self.path.read_bytes()
        for field in ("trigger", "rule", "reason", "scope", "tier"):
            for invalid in (" \t", None, 4, False):
                with self.subTest(field=field, invalid=invalid), self.assertRaises(RolesError):
                    self.record(**{field: invalid})
        for invalid in (dict(tier="core2"), dict(tags="tag"), dict(tags=[3]),
                        dict(idempotency_key=" "), dict(session_id=[]), dict(message_id=1)):
            with self.subTest(invalid=invalid), self.assertRaises(RolesError):
                self.record(**invalid)
        for field in ("trigger", "rule", "reason", "scope", "tags"):
            value = "禁止 内容"
            with self.subTest(field=field), self.assertRaises(RolesError) as caught:
                data = {field: [value] if field == "tags" else value}
                self.record(extra_patterns=(value,), **data)
            self.assertNotIn(value, str(caught.exception))
        with self.assertRaises(RolesError):
            self.record(reason="ghp_" + "z" * 32)
        for pattern in ("# Lessons", "tier=core status=", "["):
            with self.subTest(pattern=pattern), self.assertRaises(RolesError):
                self.record(extra_patterns=(pattern,))
        with self.assertRaises(RolesError):
            self.record(rule="First\n- **Rule**: disguised second rule")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(list(self.state.rglob("lesson_idempotency.json")))
        self.assertFalse(list(self.state.rglob("lesson_seq.json")))

    def test_concurrent_retry_returns_original_receipt_and_rejects_changed_content(self):
        kwargs = dict(idempotency_key="message-101", session_id="session-a",
                      message_id="event-101", tier="topic", tags=["求解", "ml"], scope="pinn-v1")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.record(**kwargs), range(8)))
        (first,) = [result for result in results if not result["deduplicated"]]
        self.assertEqual(first["lesson_id"], "L001")
        self.assertEqual(first["scope"], "project")
        self.assertEqual(first["role_name"], "review")
        self.assertEqual(first["tier"], "topic")
        self.assertEqual(Path(first["path"]), self.path)
        self.assertEqual(first["file_hash"], self.digest())
        self.assertEqual(first["notice"],
                         "[已记住 · review #L001] Normalize residuals（回复“撤销 #L001”可回退）")
        self.assertTrue(all(r == first | {"deduplicated": r["deduplicated"]} for r in results))
        (entry,) = list_lessons("review", **self.options)
        self.assertEqual(entry["scope"], "pinn-v1")
        self.assertEqual(entry["tags"], kwargs["tags"])
        self.assertTrue(entry["created_at"])
        (index,) = self.state.glob("roles/*/lesson_idempotency.json")
        self.assertNotIn(entry["rule"], index.read_text(encoding="utf-8"))
        second = self.record(trigger="Another", session_id="session-a")
        before = (self.path.read_bytes(), self.path.stat().st_mtime_ns)
        self.assertEqual(self.record(**kwargs), first | {"deduplicated": True})
        for field, value in (("trigger", "two"), ("rule", "two"), ("reason", "two"),
                             ("tags", ["new"]), ("scope", "v2"), ("tier", "core")):
            with self.subTest(field=field), self.assertRaises(RolesError):
                self.record(**(kwargs | {field: value}))
        self.assertEqual(before, (self.path.read_bytes(), self.path.stat().st_mtime_ns))
        undone = undo_lesson("review", session_id="session-a", **self.options)
        self.assertEqual(undone, dict(undone=True, role_name="review",
                                      lesson_id=second["lesson_id"], file_hash=self.digest()))
        self.assertEqual(self.record()["lesson_id"], "L003")

    def test_simultaneous_editors_commit_exactly_one_complete_definition(self):
        gate = Barrier(2, timeout=10)

        def save(label):
            initial = load_role("review", **self.roots)
            gate.wait()
            try:
                return update_role(
                    "review", **self.roots, description=label, role_md=label,
                    playbook_md=label, lessons_md=initial.lessons_md + label,
                    expected_lessons_hash=initial.lessons_hash,
                )
            except LessonConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, ("window-a", "window-b")))
        winner, = (result for result in results if result is not None)
        saved = load_role("review", **self.roots)
        self.assertEqual(winner["lessons_hash"], self.digest())
        self.assertEqual(saved.description, saved.role_md)
        self.assertEqual(saved.description, saved.playbook_md)
        self.assertEqual(saved.lessons_md, "# Lessons\n" + winner["description"])
        self.assertEqual(saved.description, winner["description"])

    def test_stale_edit_cannot_drop_record_or_consolidation_and_retry_uses_new_revision(self):
        before = load_role("review", **self.roots)
        entry = self.record()
        current = self.path.read_bytes()
        with patch("agent_workshop.roles.registry.atomic_write_text") as write:
            with self.assertRaises(LessonConflictError):
                update_role("review", **self.roots, lessons_md=before.lessons_md + "draft",
                            expected_lessons_hash=before.lessons_hash, role_md="rejected")
            write.assert_not_called()
        self.assertEqual(self.path.read_bytes(), current)
        metadata = update_role("review", **self.roots, description="metadata only")
        self.assertEqual(metadata["lessons_hash"], entry["file_hash"])
        self.assertEqual(self.path.read_bytes(), current)
        self.assertEqual(self.preview()["source_hash"], metadata["lessons_hash"])
        plan = self.preview()
        self.apply(plan, curated_entries=[{**plan["proposed_entries"][0], "rule": "New rule"}],
                   confirm_custom=True, expected_plan_hash=None)
        with self.assertRaises(LessonConflictError):
            update_role("review", **self.roots, lessons_md=metadata["lessons_md"] + "draft",
                        expected_lessons_hash=metadata["lessons_hash"])
        latest = load_role("review", **self.roots)
        merged = update_role("review", **self.roots, lessons_md=latest.lessons_md + "\ndraft",
                             expected_lessons_hash=latest.lessons_hash)
        self.assertEqual(merged["lessons_hash"], self.digest())
        self.assertIn("draft", merged["lessons_md"])
        self.assertIn("New rule", merged["lessons_md"])
        self.assertEqual([entry["lesson_id"] for entry in list_lessons("review", **self.options)],
                         ["L001"])

    def test_distinct_concurrent_writers_do_not_lose_entries_or_apply_a_stale_plan(self):
        plan = self.preview()
        with ThreadPoolExecutor(max_workers=4) as pool:
            saved = list(pool.map(lambda i: self.record(trigger=f"Trigger {i}"), range(5)))
        self.assertEqual({r["lesson_id"] for r in saved}, {f"L{i:03d}" for i in range(1, 6)})
        with self.assertRaises(RolesError):
            self.apply(plan, expected_plan_hash=None, curated_entries=[], confirm_custom=True)
        self.assertEqual({e["trigger"] for e in list_lessons("review", **self.options)},
                         {f"Trigger {i}" for i in range(5)})
        self.assertFalse(self.snapshots.exists())

    def test_failed_document_replace_preserves_session_and_previous_snapshot(self):
        self.record(session_id="a", idempotency_key="one")
        plan = self.preview()
        saved = self.apply(plan, max_snapshots=1)

        def fail_document(path, text):
            if path == self.path:
                raise OSError("simulated replace failure")
            atomic_write_text(path, text)

        with patch("agent_workshop.roles.lessons.atomic_write_text", side_effect=fail_document):
            with self.assertRaises(OSError):
                self.record(session_id="a", idempotency_key="two", trigger="Another")
            with self.assertRaises(OSError):
                self.apply(plan, max_snapshots=1)
        self.assertEqual(self.digest(), plan["source_hash"])
        self.assertEqual([p.stem for p in self.snapshots.iterdir()], [saved["snapshot_id"]])
        undone = undo_lesson("review", session_id="a", **self.options)
        self.assertEqual(undone["lesson_id"], "L001")

    def test_undo_is_role_scoped_fails_closed_and_never_reuses_ids(self):
        create_role("other", **self.roots)
        kwargs = dict(idempotency_key="same", session_id="a")
        first = self.record(**kwargs)
        other = self.record("other", **kwargs)
        self.assertEqual(first["lesson_id"], other["lesson_id"])
        self.record(session_id="b", rule="Check units")
        before = self.path.read_bytes()
        for opts in ({}, {"session_id": "missing"}, {"lesson_id": "L999"},
                     {"lesson_id": ""}, {"lesson_id": True},
                     {"session_id": "a", "extra_patterns": ["Check units"]}):
            with self.subTest(opts=opts), self.assertRaises(RolesError):
                undo_lesson("review", **opts, **self.options)
        self.assertEqual(self.path.read_bytes(), before)
        undo_lesson("review", "L001", **self.options)
        with self.assertRaises(RolesError):
            undo_lesson("review", session_id="a", **self.options)
        self.assertEqual(undo_lesson("other", session_id="a", **self.options)["lesson_id"], "L001")
        self.assertEqual(list_lessons("other", **self.options), [])
        self.assertEqual(self.record(**kwargs)["lesson_id"], "L003")
        self.path.write_bytes(_block("L020").encode())
        undo_lesson("review", "L020", **self.options)
        self.assertEqual(self.record()["lesson_id"], "L021")

    def test_edited_or_ambiguous_session_record_cannot_delete_another_rule(self):
        kwargs = dict(session_id="a", idempotency_key="evt")
        self.record(**kwargs)
        source = self.path.read_bytes()
        self.path.write_bytes(source.replace(b"Normalize residuals", b"Altered rule"))
        with self.assertRaises(RolesError):
            self.record(**kwargs)
        with self.assertRaises(RolesError):
            undo_lesson("review", session_id="a", **self.options)
        self.path.write_bytes(source)
        (index,) = self.state.glob("roles/*/lesson_idempotency.json")
        valid = index.read_text(encoding="utf-8")
        duplicate = '{"sessions":{},' + valid[1:]
        for bad in ("{", "[]", '{"sessions":{"a":["L001","L002"]}}', duplicate):
            index.write_text(bad, encoding="utf-8")
            with self.assertRaises(RolesError):
                undo_lesson("review", session_id="a", **self.options)
            with self.assertRaises(RolesError):
                self.record(**kwargs)
        self.assertEqual(self.path.read_bytes(), source)

    def test_user_and_project_roles_do_not_share_sessions_or_snapshots(self):
        create_role("review", scope="user", **self.roots)
        opts = dict(user_root=self.roots["user_root"], state_dir=self.state)
        ids = dict(idempotency_key="same", session_id="a")
        project = self.record(**ids)
        user = record_lesson("review", trigger="t", rule="r", reason="why", **opts, **ids)
        self.assertEqual(user["scope"], "user")
        self.assertEqual(project["lesson_id"], user["lesson_id"])
        snapshot_id = self.apply(self.preview())["snapshot_id"]
        user_snapshots = Path(user["path"]).parent / "snapshots"
        user_snapshots.mkdir()
        name = snapshot_id + ".md"
        (user_snapshots / name).write_bytes((self.snapshots / name).read_bytes())
        with self.assertRaises(RolesError):
            rollback_lessons("review", user_root=opts["user_root"], confirm_overwrite=True,
                             expected_current_hash=user["file_hash"])
        undo_lesson("review", session_id="a", **opts)
        self.assertEqual(list_lessons("review", **opts), [])
        self.assertEqual(self.digest(), project["file_hash"])

    def test_preview_is_read_only_keeps_conflicts_and_merges_only_within_scope(self):
        source = (
            "\ufeff# Old notes\r\n" + _block(tags="old,x") + "Middle\r\n"
            + _block("L002", rule="CHECK   mesh", tags="x,new")
            .replace("Before release", "before   RELEASE").replace("general", "GENERAL")
            .replace("Prevent regressions.", "Avoid very expensive late regressions.")
            + _block("L003", tags="mesh").replace("general", "v2")
            + _block("L004", rule="Skip mesh").replace("general", "v2")
            + _block("L005").replace("general", "v2")
            + _block("L006", rule="Other", status="retired")
            + _block("L007").replace("general", "v3") + "Tail without newline"
        ).encode()
        self.path.write_bytes(source)
        with _definition_lock(self.path.parent):
            plan = self.preview()
            self.assertEqual(self.preview(), plan)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.snapshots.exists())
        self.assertEqual(self.path.read_bytes(), source)
        self.assertEqual(plan["source_hash"], self.digest())
        self.assertNotEqual(plan["source_hash"], plan["plan_hash"])
        self.assertEqual((plan["before_count"], plan["after_count"]), (7, 6))
        self.assertEqual(plan["retire_ids"], ["L001"])
        self.assertEqual(plan["keep_ids"], [f"L{i:03d}" for i in range(2, 8)])
        self.assertEqual(len(plan["merge_candidates"]), 1)
        (conflict,) = plan["conflict_groups"]
        self.assertEqual(conflict["lesson_ids"], ["L003", "L004", "L005"])
        self.assertEqual(conflict["status"], "pending")
        entries = plan["proposed_entries"]
        self.assertEqual(plan["plan_hash"], self.plan_hash(plan, entries))
        self.assertEqual(entries[0]["tags"], ["old", "x", "new"])
        self.assertEqual(entries[-2]["status"], "retired")
        self.assertEqual([e["lesson_id"] for e in entries], plan["keep_ids"])
        applied = self.apply(plan, curated_entries=json.loads(json.dumps(entries)))
        self.assertEqual(applied["before_hash"], plan["source_hash"])
        self.assertEqual(applied["after_hash"], self.digest())
        self.assertEqual((applied["before_count"], applied["after_count"]), (7, 6))
        self.assertEqual(Path(applied["path"]), self.path)
        self.assertTrue(applied["applied"])
        self.assertEqual(list_lessons("review", include_retired=True, **self.options), entries)
        self.assertIn(b"Middle\r\n", self.path.read_bytes())
        restored = rollback_lessons("review", **self.roots)
        self.assertEqual(restored, dict(restored=True, role_name="review",
                                        snapshot_id=applied["snapshot_id"], entry_count=7,
                                        file_hash=plan["source_hash"]))
        self.assertEqual(self.path.read_bytes(), source)

    def test_hit_counts_only_affect_stale_hints_and_plan_is_role_bound(self):
        self.record()
        self.record(tier="topic", trigger="Temperature")
        plan = self.preview()
        self.assertEqual([e["lesson_id"] for e in plan["stale_candidates"]], ["L001", "L002"])
        recall_lessons("review", record_hits=True, **self.options)
        (hits,) = self.state.glob("roles/*/lesson_hits.json")
        modified = hits.stat().st_mtime_ns
        with patch.dict(os.environ, {"AGENT_WORKSHOP_STATE_DIR": str(self.state)}):
            updated = preview_consolidate_lessons("review", **self.roots)
        self.assertEqual(hits.stat().st_mtime_ns, modified)
        self.assertEqual([e["lesson_id"] for e in updated["stale_candidates"]], ["L002"])
        self.assertEqual(plan["plan_hash"], updated["plan_hash"])
        self.assertEqual(plan["retire_ids"], [])
        for name, scope in (("other", "project"), ("review", "user")):
            role = create_role(name, scope=scope, **self.roots)
            (Path(role["path"]) / "LESSONS.md").write_bytes(self.path.read_bytes())
            opts = dict(user_root=self.roots["user_root"], state_dir=self.state)
            if scope == "project":
                opts = self.options
            other = preview_consolidate_lessons(name, **opts)
            self.assertEqual(plan["source_hash"], other["source_hash"])
            self.assertNotEqual(plan["plan_hash"], other["plan_hash"])
        hits.write_text('{"L001":true}', encoding="utf-8")
        with self.assertRaises(RolesError):
            self.preview()

    def test_apply_checks_both_hashes_custom_confirmation_and_entry_schema(self):
        self.record()
        plan = self.preview()
        (entry,) = plan["proposed_entries"]
        custom = [entry | {"rule": "Updated rule"}]
        for edits in ({"expected_source_hash": "bad"}, {"expected_plan_hash": "bad"},
                      {"expected_plan_hash": None}, {"curated_entries": custom},
                      {"curated_entries": custom, "expected_plan_hash": None},
                      {"curated_entries": custom, "confirm_custom": True,
                       "expected_plan_hash": "bad"},
                      {"curated_entries": custom, "confirm_custom": True},
                      {"curated_entries": custom, "expected_plan_hash": self.plan_hash(plan, custom)},
                      {"confirm_custom": 1}, {"max_snapshots": True}, {"max_snapshots": 0},
                      {"max_snapshots": -1}, {"max_snapshots": 1.5}):
            with self.subTest(edits=edits), self.assertRaises(RolesError):
                self.apply(plan, **edits)
        for invalid in ("bad", [None], [entry, entry], [entry | {"tier": "invalid"}],
                        [entry | {"tags": [False]}], [entry | {"status": "unknown"}],
                        [entry | {"lesson_id": "../L001"}], [entry | {"reason": " "}],
                        [entry | {"extra": 1}], [entry | {"created_at": 3}]):
            with self.subTest(invalid=invalid), self.assertRaises(RolesError):
                self.apply(plan, expected_plan_hash=None, curated_entries=invalid,
                           confirm_custom=True)
        self.assertFalse(self.snapshots.exists())
        self.assertEqual(self.digest(), plan["source_hash"])
        self.apply(plan, curated_entries=custom, expected_plan_hash=None, confirm_custom=True)
        self.assertEqual(list_lessons("review", **self.options), custom)
        with self.assertRaises(RolesError):
            self.apply(plan)
        updated = self.preview()
        self.apply(updated, curated_entries=[], expected_plan_hash=self.plan_hash(updated, []),
                   confirm_custom=True)
        self.assertEqual(list_lessons("review", **self.options), [])

    def test_encoded_metadata_cannot_bypass_new_guard_patterns(self):
        self.record(tags=["禁止 内容"])
        plan = self.preview()
        patterns = ["禁止 内容"]
        with self.assertRaises(RolesError):
            self.apply(plan, extra_patterns=patterns)
        self.assertFalse(self.snapshots.exists())
        self.apply(plan, curated_entries=[], expected_plan_hash=None, confirm_custom=True)
        with self.assertRaises(RolesError):
            rollback_lessons("review", extra_patterns=patterns, **self.roots)
        self.assertEqual(list_lessons("review", **self.options), [])

    def test_apply_guards_snapshot_source_result_and_decoded_fields(self):
        self.record()
        plan = self.preview()
        (entry,) = plan["proposed_entries"]
        for edits, pattern in (({}, "Normalize residuals"), ({"rule": "updated"}, "Rule.*updated"),
                               ({"tags": ["不落盘"]}, "不落盘"), ({"scope": "不落盘"}, "不落盘")):
            with self.subTest(edits=edits), self.assertRaises(RolesError):
                self.apply(plan, curated_entries=[] if not edits else [entry | edits],
                           confirm_custom=True, expected_plan_hash=None, extra_patterns=[pattern])
        self.assertFalse(self.snapshots.exists())
        self.assertEqual(self.digest(), plan["source_hash"])

    def test_rollback_requires_current_hash_and_explicit_confirmation_after_new_record(self):
        self.record()
        self.record(reason="More specific explanation")
        plan = self.preview()
        self.assertEqual(plan["after_count"], 1)
        applied = self.apply(plan)
        third = self.record(trigger="Extra")
        current = third["file_hash"]
        snapshot_id = applied["snapshot_id"]
        for opts in ({}, dict(expected_current_hash=current), dict(confirm_overwrite=True),
                     dict(expected_current_hash="wrong", confirm_overwrite=True),
                     dict(expected_current_hash=current, confirm_overwrite=1)):
            with self.subTest(opts=opts), self.assertRaises(RolesError):
                rollback_lessons("review", snapshot_id=snapshot_id, **opts, **self.roots)
            self.assertEqual(self.digest(), current)
        with self.assertRaises(RolesError) as caught:
            rollback_lessons("review", **self.roots)
        self.assertIn(current[:12], str(caught.exception))
        restored = rollback_lessons("review", snapshot_id=snapshot_id,
                                    expected_current_hash=current, confirm_overwrite=True,
                                    **self.roots)
        self.assertEqual(restored["file_hash"], plan["source_hash"])
        self.assertEqual(self.record()["lesson_id"], "L004")

    def test_snapshot_retention_latest_selection_and_tampering(self):
        with self.assertRaises(RolesError):
            rollback_lessons("review", **self.roots)
        self.snapshots.mkdir()
        foreign = self.snapshots / "snap-manual.md"
        foreign.write_bytes(b"untouched")
        lookalike = self.snapshots / ("snap-20240101T000000Z-" + "0" * 22 + ".md")
        lookalike.write_bytes(b"unmanaged")
        self.record()
        plan = self.preview()
        ids = [self.apply(plan, max_snapshots=2)["snapshot_id"] for _ in range(4)]
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(foreign.read_bytes(), b"untouched")
        self.assertEqual(lookalike.read_bytes(), b"unmanaged")
        files = set(self.snapshots.iterdir()) - {foreign, lookalike}
        self.assertEqual({p.stem for p in files}, set(ids[-2:]))
        self.assertEqual(rollback_lessons("review", **self.roots)["snapshot_id"], ids[-1])
        for invalid in (ids[0], "../LESSONS", "snap-manual", ids[-1] + ".md", 4, ""):
            with self.subTest(invalid=invalid), self.assertRaises(RolesError):
                rollback_lessons("review", snapshot_id=invalid, **self.roots)
        with self.assertRaises(RolesError):
            rollback_lessons("review", extra_patterns=("Normalize residuals",), **self.roots)
        snapshot = self.snapshots / (ids[-1] + ".md")
        raw = snapshot.read_bytes()
        header, body = raw.split(b"\n", 1)
        meta = json.loads(header[header.index(b"{"):header.rindex(b"}") + 1])
        self.assertEqual((meta["role_name"], meta["scope"], meta["version"]),
                         ("review", "project", "v1"))
        self.assertEqual(meta["before_hash"], hashlib.sha256(body).hexdigest())
        self.assertEqual(meta["body_sha256"], meta["before_hash"])
        self.assertEqual(meta["after_hash"], self.digest())
        self.assertTrue(meta["created_at"])
        changed_hash = raw.replace(b'"after_hash":"' + self.digest().encode(),
                                   b'"after_hash":"' + b"0" * 64)
        for bad in (b"broken", raw + b"!", raw.replace(b"review", b"other"),
                    raw.replace(b'"v1"', b'"v2"'), changed_hash):
            self.assertNotEqual(bad, raw)
            snapshot.write_bytes(bad)
            with self.assertRaises(RolesError):
                rollback_lessons("review", confirm_overwrite=True,
                                 expected_current_hash=self.digest(), **self.roots)
            self.assertEqual(self.digest(), plan["source_hash"])

    def test_snapshot_directory_and_file_links_are_rejected(self):
        self.record()
        plan = self.preview()
        outside = self.state / "elsewhere"
        outside.mkdir()
        try:
            self.snapshots.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            # Windows also supports redirecting a directory without symlink privileges.
            import _winapi
            _winapi.CreateJunction(str(outside), str(self.snapshots))
        with self.assertRaises(RolesError):
            self.apply(plan)
        with self.assertRaises(RolesError):
            rollback_lessons("review", **self.roots)
        self.assertEqual(list(outside.iterdir()), [])
        if self.snapshots.is_symlink():
            self.snapshots.unlink()
        else:
            self.snapshots.rmdir()
        snapshot_id = self.apply(plan)["snapshot_id"]
        snapshot = self.snapshots / (snapshot_id + ".md")
        target = snapshot.rename(outside / snapshot.name)
        try:
            snapshot.symlink_to(target)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            snapshot.hardlink_to(target)
        with self.assertRaises(RolesError):
            rollback_lessons("review", snapshot_id=snapshot_id, **self.roots)
        with self.assertRaises(RolesError):
            self.apply(plan, max_snapshots=1)
        self.assertTrue(target.exists())
