"""Run isolated inspections and advance the per-owner cursor after delivery."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from agent_workshop.core.locking import FileLock, FileLockError, atomic_write_text
from agent_workshop.roles import (
    RoleSpec,
    RolesError,
    TeamSpec,
    build_role_context,
    load_role,
    load_team,
)

from . import JobsError
from .git_branches import inspect_git_branches
from .inbox import _checked_json, _insert_item, _state_root, notify_desktop
from .pair_coverage import analyze_pairs
from .registry import JobSpec, SourceSpec, _managed, load_job, require_clean_job_text


def _run_git_branches_source(*, source: SourceSpec, **options: Any) -> dict[str, Any]:
    settings = asdict(source)
    del settings["kind"]
    return inspect_git_branches(**settings, **options)


SOURCE_RUNNERS: dict[str, Callable[..., dict[str, Any]]] = {
    "git-branches": _run_git_branches_source,
}


def _read_cursor_unlocked(
    path: Path, job_id: str, owner_key: str, extra_patterns: Sequence[str],
) -> dict[str, Any]:
    try:
        cursor = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise JobsError("Invalid job cursor JSON.") from exc
    if (
        not isinstance(cursor, dict) or cursor.get("version") != "v1"
        or cursor.get("job_id") != job_id or cursor.get("owner_key") != owner_key
        or not isinstance(cursor.get("branches"), dict)
        or not isinstance(cursor.get("base_oid"), str)
        or not isinstance(cursor.get("source_fingerprint"), str)
    ):
        raise JobsError("Invalid or mismatched job cursor.")
    _checked_json(cursor, "job cursor", extra_patterns)
    return cursor


def _assignee_context(
    target: RoleSpec | TeamSpec, branches: list[dict[str, Any]], *, state_dir: Path,
    project_root: Path | None, user_root: Path | None,
) -> dict[str, Any]:
    paths = dict.fromkeys(path for b in branches for path in b["changed_files"])
    query = "\n".join(paths)[:16000]
    tags = list(dict.fromkeys(Path(path).stem for path in paths if path))[:128]
    # As in roles.session, keep a directly assigned role's exact scope. Team members
    # are names and follow the normal project-before-user lookup.
    sources: Sequence[str | RoleSpec]
    if isinstance(target, RoleSpec):
        sources = [target]
        identity = {"target_type": "role", "members": [target.name]}
    else:
        sources = target.members
        identity = {"target_type": "team", "members": list(target.members),
                    "team_md": target.team_md[:16000]}
    contexts = [
        build_role_context(
            member, query=query, tags=tags, state_dir=state_dir,
            project_root=project_root, user_root=user_root,
        )
        for member in sources
    ]
    knowledge = []
    for member in contexts:
        for entry in member["knowledge_sources"]:
            if entry not in knowledge:
                knowledge.append(entry)
    return {
        **identity, "name": target.name, "scope": target.scope, "members_context": contexts,
        "skills": list(dict.fromkeys(s for member in contexts for s in member["skills"])),
        "knowledge_sources": knowledge,
        "recalled_lesson_ids": list(dict.fromkeys(
            lesson for member in contexts for lesson in member["lesson_ids"]
        )),
    }


def _branch_report(branch: dict[str, Any], collisions: list[str]) -> dict[str, Any]:
    findings = list(branch.get("findings", ()))
    uncertainties = list(branch.get("uncertainties", ()))
    if branch["merge_status"] != "clean":
        findings.append(branch.get("merge_warning") or "与基线的合并检查未通过。")
    if collisions:
        findings.append(f"与 {'、'.join(collisions)} 的配对检查未通过。")
    if branch["blocked_files"]:
        findings.append(f"发现 {len(branch['blocked_files'])} 个受限文件。")
        uncertainties.append("未检查受限文件内容。")
    if branch["diff_check_locations"]:
        findings.append(f"diff --check 报告了 {len(branch['diff_check_locations'])} 处问题。")
    if len(branch["patch_excerpts"]) < len(branch["changed_files"]) - len(branch["blocked_files"]):
        uncertainties.append("补丁节选未覆盖所有可检查文件。")
    return {**branch, "findings": findings, "uncertainties": uncertainties}


def _report_fields(
    job: JobSpec, owner_key: str, inspection: dict[str, Any], context: dict[str, Any],
    *, has_changes: bool, idempotency_key: str, extra_patterns: Sequence[str],
) -> dict[str, Any]:
    coverage, partners = analyze_pairs(inspection)
    pair_summary = coverage.summary()
    branches = [
        _branch_report(b, partners.get(b["branch"], [])) for b in inspection["branches"]
    ]
    conflicts = [b["branch"] for b in branches if b["merge_status"] == "conflict"]
    unrelated = [b["branch"] for b in branches if b["merge_status"] == "no_common_ancestor"]
    clean = [b["branch"] for b in branches if b["merge_status"] == "clean"]
    base_summary = f"{len(conflicts)} 个与基线冲突。"
    if unrelated:
        base_summary += f"{len(unrelated)} 个与基线无共同祖先。"
    blocked = sum(len(b["blocked_files"]) for b in branches)
    locations = sum(len(b["diff_check_locations"]) for b in branches)
    # Preserve the original severity even for contradictory or legacy conflict rows.
    pair_alert = coverage.conflict or any(
        isinstance(row, dict) and row.get("status") in ("conflict", "no_common_ancestor")
        for row in inspection.get("pair_conflicts") or ()
    )
    if len(clean) != len(branches) or pair_alert or blocked or locations:
        severity = "action_required"
    else:
        severity = "attention" if has_changes else "clean"

    report = {
        **inspection, "branches": branches, "assignee_context": context,
        "idempotency_key": idempotency_key,
        "recalled_lesson_ids": context["recalled_lesson_ids"],
        "knowledge_sources": context["knowledge_sources"],
        "pair_coverage": asdict(coverage),
        "uncertainties": [*inspection.get("uncertainties", ()), *coverage.uncertainties()],
    }
    _checked_json(report, "job report", extra_patterns)
    summary = (
        f"基线 {inspection['base_branch']}，检查 {len(branches)} 个分支，"
        f"{base_summary}{pair_summary}"
        f"{len(inspection['deleted_branches'])} 个分支已删除。"
        f"发现 {blocked} 个受限文件，diff --check 报告 {locations} 处问题。"
    )
    pair_note = f"配对检查未通过的分支有 {'、'.join(partners)}。" if partners else ""
    prompt = (
        f"请与 {job.assignee.name} 复核任务 {job.job_id} 的静态报告。"
        f"与基线冲突的分支为 {'、'.join(conflicts) or '无'}。"
        f"与基线无共同祖先的分支为 {'、'.join(unrelated) or '无'}。"
        f"与基线无冲突的分支为 {'、'.join(clean) or '无'}。{pair_summary}{pair_note}"
        "请结合配对检查和经验说明依据与不确定项。未经人工批准，请保持 isolate-only。"
    )
    fields = {
        "job_id": job.job_id, "job_name": job.name, "scope": job.scope, "owner_key": owner_key,
        "run_id": f"run-{uuid.uuid4().hex}", "severity": severity, "review_stage": "static_only",
        "title": f"{job.name} · 分支巡检", "summary": summary,
        "conversation_prompt": prompt, "recalled_lesson_ids": context["recalled_lesson_ids"],
        "recommended_actions": ["核对冲突路径、受限文件和 diff --check 结果。"]
        if severity == "action_required" else ["复核变更范围与测试证据。"],
    }
    _checked_json(fields, "job summary and conversation prompt", extra_patterns)
    return {**fields, "report": report}


def run_job(
    job_id: str, *, scope: str | None = None, project_root: Path | None = None,
    user_root: Path | None = None, state_dir: Path | None = None, dry_run: bool = False,
    force_review: bool = False, write_inbox: bool = True, max_pair_checks: int = 50,
    extra_blocked_filenames: Sequence[str] = (), extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Inspect one definition. Only a successful, changed live run advances its cursor."""
    if not all(isinstance(v, bool) for v in (dry_run, force_review, write_inbox)):
        raise JobsError("dry_run, force_review and write_inbox must be booleans.")
    roots = {"project_root": project_root, "user_root": user_root}
    job = load_job(job_id, scope=scope, **roots)
    runner = SOURCE_RUNNERS.get(job.source.kind)
    if runner is None:
        raise JobsError("Unsupported job source.")
    root = _state_root(state_dir)
    project = Path(project_root or Path.cwd()).expanduser().resolve()
    owner = "user" if job.scope == "user" else f"project:{os.path.normcase(str(project))}"
    key = hashlib.sha256(f"{owner}\0{job_id}".encode()).hexdigest()[:32]
    jobs = _managed(root, root / "jobs")
    directory = _managed(root, jobs / key)
    run_lock = _managed(root, directory / "run.lock")
    cursor_path = _managed(root, directory / "cursor.json")
    source = replace(job.source, repo=str((project / Path(job.source.repo).expanduser()).resolve()))
    config = {"source": asdict(source), "max_pair_checks": max_pair_checks,
              "extra_blocked_filenames": list(extra_blocked_filenames)}
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    require_clean_job_text(job_id, "job_id", extra_patterns)

    # A first dry run has no shared state to read and should leave no lock files.
    empty_preview = dry_run and not cursor_path.exists()
    try:
        with nullcontext() if empty_preview else FileLock(run_lock):
            _managed(root.parent, root)
            _managed(root, directory)
            cursor_lock = _managed(root, directory / "cursor.lock")
            previous = {}
            if not empty_preview and _managed(root, cursor_path).exists():
                with FileLock(cursor_lock):
                    previous = _read_cursor_unlocked(
                        _managed(root, cursor_path), job_id, owner, extra_patterns,
                    )
            # Never compare branch names across different repositories or filters.
            changed_source = bool(previous and previous["source_fingerprint"] != fingerprint)
            loader = load_role if job.assignee.target_type == "role" else load_team
            target = loader(job.assignee.name, scope=job.assignee.scope, **roots)
            inspection = runner(
                source=source, previous_cursor=None if changed_source else previous,
                max_pair_checks=max_pair_checks, extra_blocked_filenames=extra_blocked_filenames,
                extra_patterns=extra_patterns,
            )
            inspection = {k: v for k, v in inspection.items() if k != "next_cursor"}
            branches = inspection["branches"]
            context = _assignee_context(target, branches, state_dir=root, **roots)
            has_changes = bool(
                force_review or changed_source or inspection["base_advanced"]
                or inspection["deleted_branches"]
                or any(b["delta_status"] != "unchanged" for b in branches)
            )
            cursor = {
                "version": "v1", "job_id": job_id, "owner_key": owner,
                "base_oid": inspection["base_oid"], "source_fingerprint": fingerprint,
                "branches": {b["branch"]: b["head_oid"] for b in branches},
            }
            text = _checked_json(cursor, "job cursor", extra_patterns)
            fields = _report_fields(
                job, owner, inspection, context, has_changes=has_changes,
                idempotency_key=hashlib.sha256(text.encode()).hexdigest(),
                extra_patterns=extra_patterns,
            )
            result = {
                **fields, "assignee_context": context,
                "dry_run": dry_run, "has_changes": has_changes, "inbox_item_id": None,
            }
            if dry_run or not has_changes:
                return result

            # The read lock was released before entering the inbox. Keep run.lock throughout;
            # release inbox.lock before notification and the final cursor.lock acquisition.
            if write_inbox and job.notify.inbox:
                item = _insert_item(root, fields, extra_patterns)
                result["inbox_item_id"] = item["item_id"]
            try:
                notify_desktop(result["title"], result["summary"], enabled=job.notify.desktop_alert)
            except Exception:
                pass  # Optional notification delivery must not invalidate a saved inspection.
            with FileLock(_managed(root, cursor_lock)):
                atomic_write_text(_managed(root, cursor_path), text)
            return result
    except RolesError as exc:
        raise JobsError("Could not load the job assignee or a team member.") from exc
    except (OSError, FileLockError) as exc:
        raise JobsError("Could not lock or access job state.") from exc
