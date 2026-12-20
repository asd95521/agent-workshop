"""Synthetic inputs only. No installed roles, real sessions, model calls or profiles."""

import copy
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import assess_roles as exam  # noqa: E402


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.role = ROOT / "examples/roles/api-reviewer"
        self.bank = exam.load(ROOT / "examples/assessment.json")
        self.out = self.work / "exam"

    def test_only_whitelisted_questions_reach_either_copy(self):
        summary = exam.prepare(self.bank, self.role, self.out)
        self.assertEqual(summary["isolation"], "unverified")
        self.assertEqual(summary["cases"], 3)
        records = exam.load(self.out / "records.json")
        self.assertEqual(records["role"], "api-reviewer")
        for side in exam.SIDES:
            files = sorted((self.out / side).iterdir())
            self.assertEqual([exam.load(file) for file in files], self.bank["cases"])
            for file in files:
                task = exam.load(file)
                entry = records["cases"][task["id"]]
                self.assertEqual(entry[side]["task_hash"], exam.fingerprint(task))
                self.assertFalse(entry["isolated"])
                self.assertFalse(entry["unseen"])
        (self.out / "plain/question-01.json").write_bytes(b"changed")
        self.assertEqual(exam.load(self.out / "specialist/question-01.json"), self.bank["cases"][0])
        with self.assertRaises(FileExistsError):
            exam.prepare(self.bank, self.role, self.out)

    def test_reject_extra_fields_duplicates_and_paths_before_writing(self):
        for edit in ({"rubric": "private"}, {"answer": "private"}, {"id": "../bad"},
                     {"materials": {"doc": {"path": "private"}}}, {"version": True}):
            bank = copy.deepcopy(self.bank)
            bank["cases"][0].update(edit)
            with self.assertRaises(exam.Invalid):
                exam.prepare(bank, self.role, self.out)
            self.assertFalse(self.out.exists())
        self.bank["cases"].append(self.bank["cases"][0])
        with self.assertRaises(exam.Invalid):
            exam.questions(self.bank)

    def test_duplicate_json_keys_and_linked_inputs(self):
        path = self.work / "bank.json"
        path.write_bytes(b'{"cases": [], "cases": []}')
        with self.assertRaises(exam.Invalid):
            exam.load(path)
        (self.work / "linked.json").hardlink_to(path)
        with self.assertRaises(ValueError):
            exam.load(path)

    def test_packet_hash_covers_source_and_version(self):
        case = self.bank["cases"][0]
        before = exam.fingerprint(case)
        self.assertEqual(before, exam.fingerprint(dict(reversed(list(case.items())))))
        self.assertNotEqual(before, exam.fingerprint({**case, "version": 2}))
        self.assertNotEqual(before, exam.fingerprint({**case, "materials": {"source": "changed"}}))

    def complete(self):
        exam.prepare(self.bank, self.role, self.out)
        records = exam.load(self.out / "records.json")
        for task in self.bank["cases"]:
            key = task["id"]
            pair = records["cases"][key]
            pair.update(isolated=True, unseen=True)
            for n, side in enumerate(exam.SIDES):
                pair[side].update(
                    session=f"private-{side}-{key}", model="fixture-v1", reasoning="fixed",
                    budget=2000, tools="none", answer=f"response-{n}",
                    lessons=["lesson-private"] if n else [],
                    citations=[next(iter(task["materials"]))], limits="synthetic",
                )
        return records

    def grade(self, records, specialist=3):
        sheet = copy.deepcopy(exam.review_sheet(self.bank, records))
        for entry in sheet["cases"].values():
            entry.update(reviewed=True, reason="checked against the supplied material")
            for label, answer in entry["answers"].items():
                value = specialist if answer["answer"] == "response-1" else 2
                entry["grades"][label] = dict.fromkeys(exam.RUBRIC, value)
        return sheet

    def test_blind_review_and_valid_denominator(self):
        records = self.complete()
        records["cases"]["retry-policy"]["unseen"] = False
        records["cases"]["optional-field"]["specialist"]["answer"] = ""
        sheet = self.grade(records)
        self.assertEqual(list(sheet["cases"]), ["field-change"])
        for marker in ("api-reviewer", "specialist", "private", "fixture-v1", "budget"):
            self.assertNotIn(marker, json.dumps(sheet))
        report = exam.score(self.bank, records, sheet)
        self.assertEqual(report["valid"], 1)
        self.assertEqual(report["mean_points"], {"plain": 50, "specialist": 75})
        self.assertEqual(report["mean_delta"], 25)
        self.assertEqual(report["cases"]["retry-policy"]["status"], "restricted")
        self.assertEqual(report["cases"]["optional-field"]["status"], "not_assessed")
        self.assertNotIn("response-", json.dumps(report))

    def test_empty_or_unreviewed_has_no_scores(self):
        ready = self.complete()
        for records in (ready, exam.load(self.out / "records.json")):
            report = exam.score(self.bank, records)
            self.assertIsNone(report["mean_delta"])
            self.assertEqual(report["valid"], 0)
            self.assertEqual({x["status"] for x in report["cases"].values()}, {"not_assessed"})

    def test_incomparable_or_contaminated_answers(self):
        ready = self.complete()
        for field, value in (("model", "different"), ("reasoning", "other"), ("tools", "web"),
                             ("budget", 1500), ("citations", ["missing"]), ("task_hash", "other"),
                             ("lessons", ["not-plain"]), ("session", "private-specialist-field-change")):
            with self.subTest(field=field):
                records = copy.deepcopy(ready)
                records["cases"]["field-change"]["plain"][field] = value
                report = exam.score(self.bank, records, self.grade(records))
                self.assertEqual(report["valid"], 2)
                self.assertEqual(report["cases"]["field-change"]["status"], "restricted")
        ready["cases"]["retry-policy"]["isolated"] = False
        self.assertNotIn("retry-policy", self.grade(ready)["cases"])

    def test_changed_evidence_or_stale_review_is_blocked(self):
        records = self.complete()
        for change in ({"reason": ""}, {"reviewed": 1}, {"answers": {}}, {"question": {}}):
            sheet = self.grade(records)
            sheet["cases"]["field-change"].update(change)
            with self.assertRaises(exam.Invalid):
                exam.score(self.bank, records, sheet)
        sheet = self.grade(records)
        records["cases"]["field-change"]["plain"]["answer"] = "rewritten"
        with self.assertRaises(exam.Invalid):
            exam.score(self.bank, records, sheet)

    def test_bad_grades_and_identical_answers(self):
        records = self.complete()
        for bad in (-1, 5, True, "3", None):
            sheet = self.grade(records)
            sheet["cases"]["field-change"]["grades"]["A"]["risk"] = bad
            with self.assertRaises(exam.Invalid):
                exam.score(self.bank, records, sheet)
        records["cases"]["field-change"]["specialist"]["answer"] = "response-0"
        sheet = self.grade(records)
        sheet["cases"]["field-change"]["grades"]["B"]["risk"] = 1
        with self.assertRaises(exam.Invalid):
            exam.score(self.bank, records, sheet)

    def versions(self):
        first = self.complete()
        second = copy.deepcopy(first)
        second["definition"] = "a" * 64
        for pair in second["cases"].values():
            for side in exam.SIDES:
                pair[side]["session"] += "-second"
        return first, second

    def test_compare_tracks_dimension_losses_even_if_points_rise(self):
        first, second = self.versions()
        sheet = self.grade(second, 4)
        task = sheet["cases"]["field-change"]
        for label, answer in task["answers"].items():
            if answer["answer"] == "response-1":
                task["grades"][label]["risk"] = 2
        result = exam.compare((self.bank, first, self.grade(first)), (self.bank, second, sheet))
        self.assertEqual(result["valid"], 3)
        self.assertEqual(result["regressed_cases"], ["field-change"])
        self.assertEqual(result["cases"]["field-change"]["regressions"], ["risk"])
        self.assertEqual(result["cases"]["field-change"]["point_change"], 15)
        self.assertEqual(result["mean_lift_change"], 21.67)

    def test_do_not_compare_different_sessions_conditions_or_roles(self):
        first, second = self.versions()
        for side in exam.SIDES:
            second["cases"]["retry-policy"][side]["tools"] = "other"
        second["cases"]["optional-field"]["plain"]["session"] = "private-plain-field-change"
        a = self.bank, first, self.grade(first)
        result = exam.compare(a, (self.bank, second, self.grade(second)))
        self.assertEqual(result["valid"], 0)
        self.assertIsNone(result["mean_point_change"])
        self.assertIn("conditions_differ", result["cases"]["retry-policy"]["reasons"])
        self.assertIn("reused_session", result["cases"]["field-change"]["reasons"])
        second["role"] = "different"
        with self.assertRaises(exam.Invalid):
            exam.compare(a, (self.bank, second, self.grade(second)))

    def test_match_by_content_and_id_not_order_or_membership(self):
        first, second = self.versions()
        baseline = copy.deepcopy(self.bank), first, self.grade(first)
        self.bank["cases"].reverse()
        removed = self.bank["cases"].pop()
        del second["cases"][removed["id"]]
        changed = self.bank["cases"][0]
        changed["version"] += 1
        for side in exam.SIDES:
            second["cases"][changed["id"]][side]["task_hash"] = exam.fingerprint(changed)
        result = exam.compare(baseline, (self.bank, second, self.grade(second, 2)))
        self.assertEqual(result["valid"], 1)
        self.assertEqual(result["mean_point_change"], -25)
        self.assertEqual(result["cases"][changed["id"]]["reasons"], ["different_materials"])
        self.assertEqual(result["cases"][removed["id"]]["reasons"], ["candidate_missing"])
