"""Synthetic route regression fixtures. No project conversations or model access."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.roles import (
    RolesError, create_role, create_team, match_activation, run_route_regression,
)
from agent_workshop.roles import session
from agent_workshop.roles.route_history import read_history, route_interaction


class RouteRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "private-project"
        self.user = self.root / "private-user"
        self.state = self.root / "local-state"
        self.roots = dict(project_root=self.project, user_root=self.user)
        self.cases = [
            {"id": "mesh", "query": "TET10 的 Jacobian 为什么为负", "intent": "route:role:mesh",
             "expected": {"first": "role:user:mesh", "decision": "recommend", "target": "role:user:mesh"}},
            {"id": "spectra", "query": "比较完整 PSD 和四谱矩", "intent": "route:role:validator",
             "expected": {"candidate": "role:user:validator", "decision": "recommend"}},
            {"id": "format", "query": "整理误差分析表格的字体", "intent": "route:mention",
             "expected": {"first": "role:user:numerics", "decision": "mention", "target": None}},
            {"id": "no-intent", "query": "PSD", "paths": ["models/a.inp"]},
        ]
        for name, keywords in (("mesh", ["TET10", "Jacobian"]), ("validator", ["PSD", "四谱矩"]),
                               ("numerics", ["误差分析"])):
            create_role(name, scope="user", activation={"mode": "suggest", "keywords": keywords},
                        role_md="must not be loaded", **self.roots)

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def run_batch(self, cases=None, **params):
        return run_route_regression(self.cases if cases is None else cases, **self.roots, **params)

    def test_fixed_snapshot_explains_new_hits_misses_and_unscored_rows_without_io(self):
        edits = [
            {"target": "role:user:mesh", "activation": {"keywords": ["PSD"], "priority": 10}},
            {"target": "role:user:numerics", "activation": {"keywords": ["unrelated"]}},
        ]
        before = self.snapshot()
        load = session._routing_spec
        captured = []

        def read(scope, path, manifest):
            captured.append(manifest)
            return load(scope, path, manifest)

        with patch.object(session, "_routing_spec", read), \
                patch.object(session, "_session_file", side_effect=AssertionError("session lookup")), \
                patch.object(session, "_resolve_target", side_effect=AssertionError("live context")), \
                patch.object(session, "route_session", side_effect=AssertionError("real routing")), \
                patch("agent_workshop.roles.route_history._record", side_effect=AssertionError("history")):
            result = self.run_batch(overrides=edits)
        self.assertEqual(len(captured), 3)
        self.assertEqual(len(set(captured)), 3)
        self.assertEqual(before, self.snapshot())
        self.assertNotEqual(result["saved_revision"], result["draft_revision"])
        self.assertEqual((result["total"], result["scored"], result["unscored"]), (4, 3, 1))
        self.assertEqual((result["passed_before"], result["passed_after"]), (3, 1))
        rows = {row["id"]: row for row in result["cases"]}
        self.assertEqual(rows["mesh"]["before"]["candidates"][0]["keywords"], ["jacobian", "tet10"])
        self.assertEqual(rows["mesh"]["before"]["reason"], "intent_and_rule")
        self.assertEqual(rows["mesh"]["after"]["decision"], "mismatch")
        self.assertIn({"field": "target", "reason": "missed"}, rows["mesh"]["after"]["issues"])
        self.assertEqual(rows["format"]["before"]["target"], None)
        self.assertEqual(rows["format"]["before"]["decision"], "mention")
        unscored = rows["no-intent"]
        self.assertIsNone(unscored["before"]["passed"])
        self.assertIsNone(unscored["after"]["target"])
        self.assertEqual(unscored["after"]["decision"], "rules_only")
        self.assertIn({"target": "role:user:mesh", "before": None, "after": 1}, unscored["changes"]["ranks"])
        self.assertIn({"target": "role:user:validator", "before": 1, "after": 2}, unscored["changes"]["ranks"])
        self.assertFalse(self.state.exists())
        for hidden in ("private-project", "must not be loaded", self.cases[0]["query"]):
            self.assertNotIn(hidden, json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.run_batch()["saved_revision"], result["saved_revision"])

    def test_real_rule_preview_interaction_and_history_agree(self):
        create_team("board", members=["mesh"], activation={
            "mode": "suggest", "file_globs": ["src/**/*.py"], "when": "audit",
            "workspaces": ["src"], "priority": 4,
        }, **self.roots)
        cases = list(self.cases)
        for index, tag in enumerate(("route:none", "route:excluded", "route:uncertain",
                                     "route:role:other", "route:team:board", "route:role:mesh")):
            cases.append({"id": f"test-{index}", "query": "audit Jacobian", "intent": tag,
                          "paths": ["src/tool.py"]})
        result = self.run_batch(cases)
        self.assertFalse(self.state.exists())
        for item, row in zip(cases, result["cases"], strict=True):
            args = dict(query=item["query"], paths=item.get("paths", []), **self.roots)
            out = row["before"]
            ordinary = match_activation(**args)
            self.assertEqual([x["name"] for x in ordinary["candidates"]],
                             [x["target"].split(":")[-1] for x in out["candidates"]])
            actual = route_interaction(state_dir=self.state, session_handle="fake", client_id="codex",
                                       tags=[item["intent"]] if "intent" in item else [], **args)
            history = read_history(self.state, self.project, self.user)["entries"][0]
            self.assertEqual(history["decision"], out["decision"])
            self.assertFalse(actual["activated"])
            if "intent" in item:
                self.assertEqual(out["decision"], actual["decision"])
                self.assertEqual(out["target"] and out["target"].split(":")[-1],
                                 actual["recommended"] and actual["recommended"]["name"])
            else:
                self.assertIsNotNone(actual["recommended"])  # Legacy diagnostic field only.
                self.assertIsNone(out["target"])
        self.assertEqual(out["candidates"][1]["files"], ["src/tool.py"])
        self.assertEqual(out["candidates"][1]["terms"], ["audit"])
        self.assertTrue(out["candidates"][1]["workspace"])
        self.assertEqual(out["candidates"][1]["priority"], 4)
        before = self.snapshot()
        self.run_batch(cases)
        self.assertEqual(before, self.snapshot())

    def test_project_shadow_sticky_and_suppression_use_exact_identity(self):
        create_role("mesh", activation={"mode": "auto_session", "keywords": ["Jacobian"]}, **self.roots)
        create_team("mesh", members=["mesh"], **self.roots)
        case = self.cases[0]
        cases = [
            case,
            {**case, "id": "other-scope", "suppressed": ["role:user:mesh", "team:project:mesh"]},
            {**case, "id": "exit", "suppressed": ["role:user:mesh", "role:project:mesh"]},
            {**case, "id": "sticky", "sticky": "team:project:mesh", "suppressed": ["role:project:mesh"]},
        ]
        result = self.run_batch(cases)
        rows = [row["before"] for row in result["cases"]]
        self.assertEqual([r["decision"] for r in rows], ["recommend", "recommend", "suppressed", "sticky"])
        self.assertEqual(rows[0]["target"], "role:project:mesh")
        self.assertIn({"field": "target", "reason": "target_mismatch"}, rows[0]["issues"])
        self.assertEqual(rows[0]["candidates"][0]["downgraded_reason"], "untrusted_project")
        self.assertIsNone(rows[2]["target"])
        self.assertEqual(rows[3]["target"], "team:project:mesh")
        trusted = self.run_batch(cases, trusted_projects=[str(self.project)])
        self.assertTrue(trusted["project_trusted"])
        self.assertEqual(trusted["cases"][0]["before"]["candidates"][0]["downgraded_reason"],
                         "activation_paused")
        with self.assertRaises(RolesError):
            self.run_batch(overrides=[{"target": "role:user:mesh", "activation": {"priority": 1}}])

    def test_candidate_cap_and_ties_do_not_invent_rank_or_substitute_target(self):
        for i in range(6):
            create_role(f"example-{i}", activation={"mode": "suggest", "keywords": ["signal"]}, **self.roots)
        cases = [
            {"id": "tie", "query": "signal", "intent": "route:role:example-0"},
            {"id": "cut", "query": "signal", "intent": "route:role:example-5",
             "expected": {"candidate": "role:project:example-5", "decision": "recommend"}},
            {"id": "extra", "query": "signal", "intent": "route:role:example-5",
             "expected": {"first": None, "decision": "mismatch", "target": None}},
        ]
        result = self.run_batch(cases, overrides=[
            {"target": "role:project:example-5", "activation": {"priority": 1}},
        ])
        tie, cut, extra = result["cases"]
        self.assertEqual(tie["before"]["decision"], "tie")
        self.assertEqual(len(tie["before"]["candidates"]), 5)
        self.assertTrue(all(c["tie"] for c in tie["before"]["candidates"]))
        self.assertEqual(cut["before"]["reason"], "not_top_five")
        self.assertEqual(cut["before"]["outside_top_five"], ["role:project:example-5"])
        self.assertFalse(cut["before"]["passed"])
        self.assertTrue(cut["after"]["passed"])
        self.assertIn({"target": "role:project:example-5", "before": None, "after": 1,
                       "outside_top_five": "before"}, cut["changes"]["ranks"])
        self.assertIn({"field": "target", "reason": "false_positive"}, extra["after"]["issues"])
        self.assertEqual(cut["after"]["target"], "role:project:example-5")
        self.assertIn("reason", cut["changes"]["changed"])

    def test_workspace_activation_only_and_explicit_follow_current_host_policy(self):
        create_role("repo", scope="user", activation={"mode": "suggest",
                    "workspaces": [str(self.project)], "workspace_trigger": True}, **self.roots)
        create_role("analysis-volume-reader", scope="user", **self.roots)
        cases = [
            {"id": "weak", "query": "你好", "intent": "route:role:repo"},
            {"id": "named", "query": "请找 analysis volumee reader", "intent": "route:role:analysis-volume-reader"},
            {"id": "prefix", "query": "请找 analytics volumee reader", "intent": "route:role:analysis-volume-reader"},
        ]
        result = self.run_batch(cases, overrides=[
            {"target": "role:user:repo", "activation": {"workspaces": ["other"]}},
        ])
        weak, named, prefix = result["cases"]
        self.assertEqual(weak["before"]["decision"], "workspace_only")
        self.assertEqual(weak["after"]["reason"], "outside_workspace")
        self.assertEqual(prefix["before"]["decision"], "mismatch")
        actual = session.route_session(**self.roots, state_dir=self.state, query=cases[1]["query"],
                                       tags=[cases[1]["intent"]], client_id="test", session_handle="test")
        self.assertEqual(named["before"]["decision"], actual["decision"])
        self.assertEqual(named["before"]["decision"], "recommend")
        self.assertEqual(named["before"]["reason"], "name")
        # Explicit naming changes the recommendation, not the rule ranking.
        self.assertEqual(named["before"]["first"], "role:user:repo")
        self.assertIsNone(named["after"]["first"])
        self.assertEqual(named["after"]["target"], "role:user:analysis-volume-reader")
        self.assertEqual(named["before"]["target"], "role:user:analysis-volume-reader")
        self.assertFalse(actual["activated"])
        self.assertNotIn(self.project.name, json.dumps(result))

    def test_input_limits_sanitization_and_no_partial_runs(self):
        valid = self.cases[0]
        bad = [
            [], self.cases + [valid], [{"id": str(i), "query": "q"} for i in range(101)],
            [{"id": str(i), "query": "大" * 2000} for i in range(50)],
            [{**valid, "query": "x" * 8193}], [{**valid, "id": "../unsafe"}],
            [{**valid, "query": "local /private/doc"}], [{**valid, "paths": ["~/docs"]}],
            [{**valid, "intent": ["route:mention", "route:excluded"]}],
            [{**valid, "intent": "route:none,route:role:mesh"}], [{**valid, "tags": []}],
            [{**valid, "expected": {"target": "role:mesh"}}], [{**valid, "auto_activate": True}],
            [{**valid, "suppressed": ["team:other:a"]}], [{**valid, "query": "protected-input"}],
        ]
        for path in ("../a", r"C:\private", "//server/share", "/etc/example", "a/../b", "a:stream"):
            bad.append([{**valid, "paths": [path]}])
        before = self.snapshot()
        with patch.object(session, "_routing_spec", side_effect=AssertionError("late validation")):
            for i, cases in enumerate(bad):
                with self.subTest(index=i), self.assertRaises(RolesError):
                    self.run_batch(cases, extra_patterns=["protected-input"])
        edit = {"target": "role:user:mesh", "activation": {"priority": 2}}
        for overrides in ([edit, edit], [dict(edit, activation={"workspaces": [str(self.project)]})],
                          [dict(edit, activation={"keywords": ["protected-input"]})],
                          [dict(edit, name="spoof")], [dict(edit, activation={"unknown": 1})]):
            with self.assertRaises(RolesError):
                self.run_batch(overrides=overrides, extra_patterns=["protected-input"])
        self.assertEqual(self.snapshot(), before)
