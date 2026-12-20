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
