"""Bounded, in-memory comparisons of local routing rules. No live session or history access."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Sequence

from . import RolesError
from .registry import check_role_content, is_valid_definition_name, parse_activation
from .session import (
    _RoutingRules, _fold_path, _match_rules, _matches_workspace, _resolve_match, _routing_paths, _target,
)

MAX_BATCH_BYTES = 256 * 1024
MAX_CASES = 100
MAX_CASE_BYTES = 8192
_DECISIONS = {
    "rules_only", "recommend", "none", "excluded", "mention", "uncertain",
    "workspace_only", "mismatch", "tie", "sticky", "suppressed",
}
_CASE_FIELDS = {"id", "query", "paths", "intent", "sticky", "suppressed", "expected"}


def _encode(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise RolesError("Expected finite JSON data in the regression batch.") from None


def _identity(key: str) -> dict[str, str]:
    fields = key.split(":") if isinstance(key, str) else []
    if (len(fields) != 3 or fields[0] not in ("role", "team") or fields[1] not in ("user", "project")
            or not is_valid_definition_name(fields[2])):
        raise RolesError("Expected a scoped identifier such as role:user:reader or team:project:review.")
    return dict(target_type=fields[0], scope=fields[1], name=fields[2])


def _key(item: dict[str, Any] | None) -> str | None:
    return f"{item['target_type']}:{item['scope']}:{item['name']}" if item else None


def _validate_case(case: Any) -> None:
    if not isinstance(case, dict) or case.keys() - _CASE_FIELDS or len(_encode(case)) > MAX_CASE_BYTES:
        raise RolesError("Unexpected case fields or case larger than 8192 bytes.")
    if not isinstance(case.get("id"), str) or not re.fullmatch(r"[\w-][\w.-]{0,63}", case["id"]):
        raise RolesError("Expected a stable case id of 1–64 letters, digits, underscores, dots or hyphens.")
    if not isinstance(case.get("query"), str) or "\x00" in case["query"]:
        raise RolesError("Expected a query string.")
    paths = case.get("paths", [])
    if not isinstance(paths, list) or len(paths) > 32:
        raise RolesError("Expected at most 32 relative paths.")
    relative = _routing_paths(paths)
    if any(p.startswith("~/") for p in relative) or re.search(
        r"(?i)(?:(?<![a-z0-9])[a-z]:[\\/]|\.\.[\\/]|(?<![a-z0-9_./:])~?[\\/]\S|(?<=:)/(?!/))", case["query"],
    ):
        raise RolesError("Remove absolute paths and parent traversal from regression input.")
    if "intent" in case and (not isinstance(case["intent"], str) or not re.fullmatch(
            r"route:(?:mention|excluded|none|uncertain|(?:role|team):[a-z0-9][a-z0-9_-]{0,63})", case["intent"])):
        raise RolesError("Supply at most one route intent.")
    if "sticky" in case:
        _identity(case["sticky"])
    suppressed = case.get("suppressed", [])
    if not isinstance(suppressed, list) or len(suppressed) > 32:
        raise RolesError("Expected a list of at most 32 suppressed targets.")
    for value in suppressed:
        _identity(value)
    expected = case.get("expected", {})
    if not isinstance(expected, dict) or expected.keys() - {"first", "candidate", "decision", "target"}:
        raise RolesError("Expected first, candidate, decision or target.")
    for field in ("first", "candidate", "target"):
        if expected.get(field) is not None:
            _identity(expected[field])
    if "decision" in expected and (not isinstance(expected["decision"], str)
                                   or expected["decision"] not in _DECISIONS):
        raise RolesError("Invalid expected decision.")
    if "intent" not in case and ("sticky" in case or suppressed or "target" in expected
                                 or expected.get("decision", "rules_only") != "rules_only"):
        raise RolesError("A simulated decision or session state requires one route intent.")


def _revision(rules: _RoutingRules) -> str:
    entries = [
        (kind, spec.scope, name, asdict(spec.activation), getattr(spec, "members", ()))
        for kind, specs in (("role", rules.roles), ("team", rules.teams))
        for name, spec in sorted(specs.items())
    ]
    return hashlib.sha256(_encode([str(rules.project), rules.trusted, sorted(rules.user_workspaces), entries])).hexdigest()


def _draft(saved: _RoutingRules, overrides: list[dict[str, Any]]) -> _RoutingRules:
    draft = replace(saved, roles=saved.roles.copy(), teams=saved.teams.copy())
    changed = set()
    for patch in overrides:
        if not isinstance(patch, dict) or patch.keys() != {"target", "activation"}:
            raise RolesError("Each override requires only target and activation.")
        target = _identity(patch["target"])
        specs = draft.roles if target["target_type"] == "role" else draft.teams
        spec = specs.get(target["name"])
        if spec is None or spec.scope != target["scope"] or patch["target"] in changed:
            raise RolesError("Each override must identify one distinct visible definition.")
        changed.add(patch["target"])
        fields = patch["activation"]
        if not isinstance(fields, dict) or not fields:
            raise RolesError("Expected a non-empty activation edit.")
        # A draft cannot introduce filesystem lookups outside the selected roots.
        selectors = fields.get("workspaces", [])
        if not isinstance(selectors, list) or any(
            not isinstance(w, str) or w.strip().startswith(("/", "\\", "~")) or ":" in w
            for w in selectors
        ):
            raise RolesError("Use project-relative selectors or user workspace names in drafts.")
        data = {} if fields.get("mode") == "explicit" else asdict(spec.activation)
        rule = parse_activation({**data, **fields}, scope=spec.scope)
        specs[spec.name] = replace(spec, activation=rule)
        if spec.scope == "user" and selectors:
            matches = {w for w in rule.workspaces if _matches_workspace(w, "user", saved.project, ())}
            draft = replace(draft, user_workspaces=draft.user_workspaces | matches)
    return draft


def _issues(expected: dict[str, Any], result: dict[str, Any]) -> list[dict[str, str]]:
    issues = []
    for field, want in expected.items():
        if field == "candidate":
            keys = [c["target"] for c in result["candidates"]]
            if (want is None and not keys) or want in keys:
                continue
            code = "false_positive" if want is None else "missed"
        else:
            actual = result[field]
            if want == actual:
                continue
            if field == "decision":
                code = ("missed" if want == "recommend" else
                        "false_positive" if actual == "recommend" else "decision_mismatch")
            else:
                code = "false_positive" if want is None else "missed" if actual is None else "target_mismatch"
        issues.append({"field": field, "reason": code})
    return issues


def _decision_reason(
    rules: _RoutingRules, case: dict[str, Any], result: dict[str, Any], beyond: set[str],
) -> str:
    if result["decision"] == "recommend":
        return "name" if "name" in result["recommended"]["matched_signals"] else "intent_and_rule"
    if result["decision"] != "mismatch":
        return result["decision"]
    if not case["query"].strip():
        return "empty_query"
    _, kind, name = case["intent"].split(":")
    spec = (rules.roles if kind == "role" else rules.teams).get(name)
    if not spec:
        return "not_visible"
    if f"{kind}:{spec.scope}:{name}" in beyond:
        return "not_top_five"
    if spec.activation.mode == "explicit":
        return "explicit_only"
    files = [_fold_path(p) for p in _routing_paths(case.get("paths", []))]
    if spec.activation.workspaces and not rules.matching_workspaces(spec, files):
        return "outside_workspace"
    return "no_signal"


def _evaluate(
    rules: _RoutingRules, case: dict[str, Any], patterns: Sequence[str],
) -> tuple[dict[str, Any], set[str]]:
    omitted = set()
    intent = case["intent"][6:] if "intent" in case else None
    match = _match_rules(rules, query=case["query"], paths=case.get("paths", []),
                         intent=intent, beyond_limit=omitted)
    check_role_content(match, patterns)
    first = next(iter(match["candidates"]), None)
    candidates = []
    for rank, item in enumerate(match["candidates"], 1):
        candidates.append({
            "target": _key(item), "rank": rank, "priority": item["priority"],
            "signals": item["matched_signals"], "keywords": item["matched_keywords"],
            "terms": item["matched_terms"], "files": item["matched_files"],
            "workspace": bool(item["matched_workspaces"]), "tie": item["ambiguous_tie"],
            "downgraded_reason": item["downgraded_reason"],
        })
    beyond = {f"{kind}:{scope}:{name}" for kind, name, scope in omitted}
    expected = case.get("expected", {})
    result = {
        "first": _key(first), "candidates": candidates, "decision": "rules_only",
        "reason": "rules_only", "target": None,
        "outside_top_five": sorted(beyond.intersection(expected.values())),
    }
    if intent is not None:
        sticky = _identity(case["sticky"]) if "sticky" in case else None
        suppressed = {_target(_identity(key))
                      for key in case.get("suppressed", [])}
        receipt = _resolve_match({**match, "activated": False}, sticky, suppressed)
        result.update(decision=receipt["decision"], target=_key(sticky or receipt["recommended"]),
                      reason=_decision_reason(rules, case, receipt, beyond))
    issues = _issues(expected, result)
    result.update(issues=issues, passed=not issues if expected else None)
    return result, beyond


def _changes(
    before: dict[str, Any], after: dict[str, Any], old_cut: set[str], new_cut: set[str],
) -> dict[str, Any]:
    old = {c["target"]: c for c in before["candidates"]}
    new = {c["target"]: c for c in after["candidates"]}
    positions = []
    evidence = []
    for target in dict.fromkeys([*old, *new]):
        previous, current = old.get(target, {}), new.get(target, {})
        if previous.get("rank") != current.get("rank"):
            change = {"target": target, "before": previous.get("rank"), "after": current.get("rank")}
            if target in old_cut or target in new_cut:
                change["outside_top_five"] = "before" if target in old_cut else "after"
            positions.append(change)
        if previous and current and {**previous, "rank": current["rank"]} != current:
            evidence.append(target)
    return {
        "ranks": positions, "evidence": evidence,
        "changed": [k for k in ("first", "decision", "target", "reason") if before[k] != after[k]],
    }


def run_route_regression(
    cases: list[dict[str, Any]], *, overrides: list[dict[str, Any]] | None = None,
    project_root: Path | None = None, user_root: Path | None = None,
    trusted_projects: Sequence[str] = (), extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Check explicit examples only. Never resolve a session id, read history or run a model."""
    if overrides is None:
        overrides = []
    if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES:
        raise RolesError("Expected 1–100 route cases.")
    if not isinstance(overrides, list) or len(overrides) > 32:
        raise RolesError("Expected at most 32 activation overrides.")
    if len(_encode({"cases": cases, "overrides": overrides})) > MAX_BATCH_BYTES:
        raise RolesError("Regression input exceeds 256 KiB.")
    seen = set()
    for n, case in enumerate(cases, 1):
        try:
            _validate_case(case)
        except RolesError as exc:
            raise RolesError(f"Case {n}: {exc}") from None
        if case["id"] in seen:
            raise RolesError(f"Duplicate case id at row {n}.")
        seen.add(case["id"])
    check_role_content((cases, overrides), extra_patterns)
    try:
        saved = _RoutingRules.load(project_root, user_root, trusted_projects)
    except (RolesError, OSError, ValueError, RuntimeError):
        raise RolesError("Unable to load routing rules. Check definition health.") from None
    draft = _draft(saved, overrides) if overrides else None
    rows = []
    for case in cases:
        baseline, old_cut = _evaluate(saved, case, extra_patterns)
        edited = changes = None
        if draft:
            edited, new_cut = _evaluate(draft, case, extra_patterns)
            changes = _changes(baseline, edited, old_cut, new_cut)
        rows.append({"id": case["id"], "before": baseline, "after": edited, "changes": changes})
    scored = sum(row["before"]["passed"] is not None for row in rows)
    result = {
        "total": len(rows), "scored": scored, "unscored": len(rows) - scored,
        "passed_before": sum(row["before"]["passed"] is True for row in rows),
        "passed_after": sum(row["after"]["passed"] is True for row in rows) if draft else None,
        "saved_revision": _revision(saved), "draft_revision": _revision(draft) if draft else None,
        "project_trusted": saved.trusted, "cases": rows,
    }
    check_role_content(result, extra_patterns)
    return result
