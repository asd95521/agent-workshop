"""Tests for guarded candidate writes, promotion, discard, and lesson distillation."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_workshop.roles import (
    RolesError,
    create_role,
    discard_candidate,
    distill_lessons,
    list_candidates,
    promote_candidate,
    propose_candidate,
)
from agent_workshop.roles.registry import _definition_lock


class RolesEvolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.roots = {"project_root": root / "project", "user_root": root / "user"}
        created = create_role("reviewer", **self.roots)
        self.role = Path(created["path"])
        self.candidates = self.role / "candidates"
        self.lessons = self.role / "LESSONS.md"
        self.playbook = self.role / "PLAYBOOK.md"
        self.constitution = self.role / "ROLE.md"

    def _propose(self, **overrides):
        fields = {
            "trigger": "A review missed a boundary case.",
            "mistake": "The change was checked only with typical inputs.",
            "rule": "Check empty inputs before reporting results.",
            "evidence": "The empty-input check produced an error.",
        }
        fields.update(overrides)
        return propose_candidate("reviewer", **fields, **self.roots)

    def _set_max_lessons(self, count: int) -> None:
        manifest = self.role / "role.toml"
        raw = manifest.read_text(encoding="utf-8")
        manifest.write_text(raw.replace("max_lessons = 30", f"max_lessons = {count}"),
                            encoding="utf-8")

    def test_propose_and_list_structured_candidate(self) -> None:
        result = self._propose(slug="Check empty inputs")
        candidate = Path(result["path"])
        self.assertEqual(candidate.parent, self.candidates)
        self.assertRegex(candidate.name, r"^\d{8}-\d{6}-check-empty-inputs\.md$")
        self.assertEqual(result["title"], "Check empty inputs")
        content = candidate.read_text(encoding="utf-8")
        self.assertEqual(result["content"], content)
        for heading in ("Trigger", "Mistake", "Rule", "Evidence"):
            self.assertIn(f"## {heading}\n\n", content)
        self.assertIn(f"Created: {result['created_at']}", content)
        self.assertEqual(datetime.fromisoformat(result["created_at"]).tzinfo, timezone.utc)
        self.assertEqual(list_candidates("reviewer", **self.roots), [result])

    def test_propose_does_not_recreate_candidates_after_role_removal(self) -> None:
        def remove_before_lock(path):
            (path / "role.toml").unlink()
            self.candidates.rmdir()
            return _definition_lock(path)

        with patch("agent_workshop.roles.evolution._definition_lock", side_effect=remove_before_lock):
            with self.assertRaisesRegex(RolesError, "Unknown role 'reviewer'"):
                self._propose()
        self.assertFalse(self.candidates.exists())

    def test_concurrent_proposals_avoid_filename_collisions(self) -> None:
        with patch("agent_workshop.roles.evolution.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [
                    executor.submit(self._propose, slug="collision", evidence=f"Case {index}")
                    for index in range(4)
                ]
                results = [future.result() for future in futures]
        candidate_ids = sorted(result["candidate_id"] for result in results)
        self.assertEqual(len(set(candidate_ids)), 4)
        self.assertIn("20250102-030405-collision", candidate_ids)
        listed = list_candidates("reviewer", **self.roots)
        self.assertEqual([candidate["candidate_id"] for candidate in listed], candidate_ids)
        self.assertCountEqual(
            [candidate["content"] for candidate in listed],
            [candidate["content"] for candidate in results],
        )

    def test_propose_blocks_secret_without_echoing_value(self) -> None:
        fake_secret = "-".join(("sk", "Z8ryP2aw" * 4))
        for field in ("evidence", "slug"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(RolesError, r"openai_like_key \(line \d+\)") as error:
                    self._propose(**{field: fake_secret})
                self.assertNotIn(fake_secret, str(error.exception))
        self.assertEqual(list(self.candidates.iterdir()), [])

    def test_propose_blocks_invalid_custom_regex(self) -> None:
        with self.assertRaisesRegex(RolesError, "invalid custom regex"):
            self._propose(extra_patterns=("[",))
        self.assertEqual(list(self.candidates.iterdir()), [])

    def test_promote_to_lessons_and_playbook_and_report_entry_threshold(self) -> None:
        self._set_max_lessons(1)
        original_constitution = self.constitution.read_bytes()
        result = self._propose(
            mistake="The output included this example:\n## Rule\nA quoted heading."
        )
        promoted = promote_candidate("reviewer", result["candidate_id"], **self.roots)
        self.assertEqual(promoted["target"], "lessons")
        self.assertEqual(promoted["entry_count"], 1)
        self.assertTrue(promoted["needs_distill"])
        self.assertFalse(Path(result["path"]).exists())

        lessons = self.lessons.read_text(encoding="utf-8")
        self.assertIn("- Check empty inputs before reporting results.", lessons)
        self.assertNotIn("A quoted heading", lessons)
        self.assertNotIn("The empty-input check", lessons)
        result = self._propose(rule="Document the expected behavior.")
        promoted = promote_candidate(
            "reviewer", Path(result["path"]).name, target="playbook", **self.roots
        )
        self.assertEqual(promoted["target"], "playbook")
        self.assertTrue(promoted["needs_distill"])
        self.assertIn("- Document the expected behavior.", self.playbook.read_text(encoding="utf-8"))
        self.assertEqual(self.lessons.read_text(encoding="utf-8"), lessons)
        self.assertEqual(self.constitution.read_bytes(), original_constitution)
        self.assertEqual(list_candidates("reviewer", **self.roots), [])

    def test_promotion_reports_exact_line_threshold(self) -> None:
        self.lessons.write_text("# Lessons\n" + "Background.\n" * 117, encoding="utf-8")
        candidate = self._propose()["candidate_id"]
        promoted = promote_candidate("reviewer", candidate, **self.roots)
        self.assertEqual(promoted["line_count"], 120)
        self.assertTrue(promoted["needs_distill"])

    def test_retry_after_candidate_removal_failure_does_not_append_again(self) -> None:
        created = self._propose()
        candidate_id = created["candidate_id"]
        with patch.object(Path, "unlink", side_effect=PermissionError("locked candidate")):
            with self.assertRaises(PermissionError):
                promote_candidate("reviewer", candidate_id, **self.roots)
        written = self.lessons.read_text(encoding="utf-8")
        self.assertIn("Check empty inputs before reporting results.", written)
        self.assertTrue(Path(created["path"]).is_file())

        promote_candidate("reviewer", candidate_id, **self.roots)
        self.assertEqual(self.lessons.read_text(encoding="utf-8"), written)
        self.assertFalse(Path(created["path"]).exists())

    def test_promote_rejects_constitution_targets(self) -> None:
        candidate = self._propose()
        original = self.constitution.read_bytes()
        for target in ("role", "ROLE.md", "../ROLE.md"):
            with self.subTest(target=target), self.assertRaisesRegex(RolesError, "target"):
                promote_candidate("reviewer", candidate["candidate_id"], target=target, **self.roots)
        self.assertEqual(self.constitution.read_bytes(), original)
        self.assertTrue(Path(candidate["path"]).is_file())

    def test_promote_rescans_candidate_without_echoing_secret(self) -> None:
        candidate = self._propose()
        fake_secret = "_".join(("ghp", "Q9ruT5va" * 4))
        path = Path(candidate["path"])
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n{fake_secret}\n")
        lessons_before = self.lessons.read_bytes()
        with self.assertRaisesRegex(RolesError, r"github_token \(line \d+\)") as error:
            promote_candidate("reviewer", candidate["candidate_id"], **self.roots)
        self.assertNotIn(fake_secret, str(error.exception))
        self.assertEqual(self.lessons.read_bytes(), lessons_before)
        self.assertTrue(path.is_file())

    def test_discard_candidate_and_reject_unsafe_ids(self) -> None:
        result = self._propose()
        original = self.constitution.read_bytes()
        for unsafe in ("../ROLE.md", "..\\ROLE.md", str(self.constitution), "sub/file.md", ".."):
            with self.subTest(candidate_id=unsafe), self.assertRaises(RolesError):
                discard_candidate("reviewer", unsafe, **self.roots)
        self.assertEqual(self.constitution.read_bytes(), original)

        discarded = discard_candidate("reviewer", result["candidate_id"], **self.roots)
        self.assertTrue(discarded["discarded"])
        self.assertFalse(Path(result["path"]).exists())
        self.assertEqual(list_candidates("reviewer", **self.roots), [])

    def test_evolution_rejects_lessons_linked_to_constitution(self) -> None:
        result = self._propose()
        original = self.constitution.read_bytes()
        self.lessons.unlink()
        try:
            self.lessons.symlink_to(self.constitution)
        except OSError as exc:
            self.skipTest(f"File symlinks unavailable: {exc}")
        with self.assertRaises(RolesError):
            promote_candidate("reviewer", result["candidate_id"], **self.roots)
        with self.assertRaises(RolesError):
            distill_lessons("reviewer", apply=True, **self.roots)
        self.assertTrue(Path(result["path"]).is_file())
        self.assertEqual(self.constitution.read_bytes(), original)

    def test_structured_preview_counts_whole_blocks_and_rejects_legacy_rewrites(self) -> None:
        self._set_max_lessons(3)
        block = (
            "<!-- agent-workshop:lessons:v1:start id=L001 tier=core -->\n"
            "### L001 · Input\n- **Trigger**: Validation\n"
            "- **Rule**: Check empty input\n- **Reason**: Prevent a crash\n"
            "<!-- agent-workshop:lessons:v1:end -->\n"
        )
        text = "# Lessons\n\n" + block + "- Legacy <!-- candidate: c1 -->\n\n"
        text += block.replace("L001", "L002")
        original = text.replace("\n", "\r\n").encode()
        self.lessons.write_bytes(original)
        preview = distill_lessons("reviewer", **self.roots)
        self.assertEqual(preview["entry_count"], 3)
        self.assertEqual(preview["duplicate_count"], 1)
        self.assertEqual(preview["line_count"], len(text.splitlines()))
        self.assertTrue(preview["over_limit"])
        for merged in (None, ["Overwrite"]):
            with self.assertRaises(RolesError) as error:
                distill_lessons("reviewer", apply=True, merged_entries=merged, **self.roots)
            self.assertEqual(str(error.exception),
                             "Structured v1 LESSONS.md must use consolidate instead of legacy distill.")
            self.assertEqual(self.lessons.read_bytes(), original)

    def test_promotion_preserves_original_bytes_in_mixed_document(self) -> None:
        original = (
            "# Lessons\r\n\r\n<!-- agent-workshop:lessons:v1:start id=L001 tier=core -->\r\n"
            "- **Trigger**: Validation\r\n- **Rule**: Check input\r\n- **Reason**: Safety\r\n"
            "<!-- agent-workshop:lessons:v1:end -->\r\nHandwritten note.  \r\n\r\n\r\n"
        ).encode()
        self.lessons.write_bytes(original)
        candidate = self._propose()
        promoted = promote_candidate("reviewer", candidate["candidate_id"], **self.roots)
        self.assertEqual(promoted["entry_count"], 2)
        self.assertTrue(self.lessons.read_bytes().startswith(original))
        self.assertIn(candidate["candidate_id"].encode(), self.lessons.read_bytes())

    def test_invalid_lessons_cannot_be_rewritten_or_consume_a_candidate(self) -> None:
        invalid = b"<!-- agent-workshop:lessons:v2:start id=L001 tier=core -->\n"
        self.lessons.write_bytes(invalid)
        candidate = self._propose()
        with self.assertRaises(RolesError):
            promote_candidate("reviewer", candidate["candidate_id"], **self.roots)
        self.assertTrue(Path(candidate["path"]).is_file())
        with self.assertRaises(RolesError):
            distill_lessons("reviewer", apply=True, **self.roots)
        self.assertEqual(self.lessons.read_bytes(), invalid)

    def test_distill_dry_run_applying_deduplication_and_preserving_entries(self) -> None:
        self._set_max_lessons(4)
        text = (
            "# Lessons\n\nReview guidelines.\n\n"
            "- Check empty inputs.\n"
            "* check   empty inputs.\n"
            "## Verify errors\nExplain what failed.\n"
            "## Verify errors\nExplain what failed.\n"
            "## Keep examples\n\n```text\n- Example bullet\n```\n"
        )
        self.lessons.write_text(text, encoding="utf-8")
        dry_run = distill_lessons("reviewer", **self.roots)
        self.assertFalse(dry_run["applied"])
        self.assertEqual(dry_run["entry_count"], 5)
        self.assertEqual(dry_run["duplicate_count"], 2)
        self.assertEqual(dry_run["max_lessons"], 4)
        self.assertEqual(dry_run["line_count"], len(text.splitlines()))
        self.assertTrue(dry_run["over_limit"])
        self.assertEqual(self.lessons.read_text(encoding="utf-8"), text)

        applied = distill_lessons("reviewer", apply=True, **self.roots)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["entry_count"], 3)
        self.assertEqual(applied["duplicate_count"], 0)
        self.assertFalse(applied["over_limit"])
        saved = self.lessons.read_text(encoding="utf-8")
        self.assertIn("Review guidelines.", saved)
        self.assertIn("- Check empty inputs.", saved)
        self.assertIn("```text\n- Example bullet\n```", saved)
        self.assertEqual(saved.count("## Verify errors"), 1)
        self.assertNotIn("* check", saved)

    def test_distill_apply_uses_merged_entries_and_scans_final_text(self) -> None:
        original = "# Lessons\n\n- First entry.\n- Second entry.\n"
        self.lessons.write_text(original, encoding="utf-8")
        fake_secret = "-".join(("sk", "Z8ryP2aw" * 4))
        with self.assertRaisesRegex(RolesError, "openai_like_key") as error:
            distill_lessons("reviewer", apply=True, merged_entries=[fake_secret], **self.roots)
        self.assertNotIn(fake_secret, str(error.exception))
        dirty = f"{original}- Remove {fake_secret}.\n"
        self.lessons.write_text(dirty, encoding="utf-8")
        with self.assertRaisesRegex(RolesError, "openai_like_key"):
            distill_lessons("reviewer", apply=True, **self.roots)
        self.assertEqual(self.lessons.read_text(encoding="utf-8"), dirty)
        with self.assertRaisesRegex(RolesError, "invalid custom regex"):
            distill_lessons(
                "reviewer", apply=True, merged_entries=["Combined."], extra_patterns=("(",),
                **self.roots,
            )
        self.assertEqual(self.lessons.read_text(encoding="utf-8"), dirty)

        result = distill_lessons("reviewer", apply=True, merged_entries=["Combined."], **self.roots)
        self.assertEqual(result["entry_count"], 1)
        self.assertEqual(self.lessons.read_text(encoding="utf-8"), "# Lessons\n\n- Combined.\n")
