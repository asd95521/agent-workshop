"""Run blind reviews, isolated implementation races, and squad actions."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import posixpath
import re
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from agent_workshop.collab.adapters import AdapterError, get_adapter
from agent_workshop.collab.engine import CollabError, _execute_worker, check_task, start_task
from agent_workshop.collab.policy import PolicyError, validate_task_id
from agent_workshop.core.config import AppConfig
from agent_workshop.core.git_ops import GitError, detect_git_context, run_git
from agent_workshop.core.locking import FileLock, FileLockError, atomic_write_text
from agent_workshop.core.paths import PathSecurityError, ensure_within_root, normalize_rel_path
from agent_workshop.core.secret_guard import (
    DEFAULT_SKIP_DIRS,
    check_blocked_filename,
    redact_text,
    scan_path,
)
from agent_workshop.roles import RolesError
from agent_workshop.roles.evolution import _require_clean
from agent_workshop.roles.registry import (
    RoleSpec,
    TeamSpec,
    _definition_lock,
    _managed_path,
    _read_text,
    build_role_context,
    load_role,
    load_team,
)

_FILE_BYTES = 16 * 1024
_TARGET_CHARS = 24 * 1024
_TARGET_FILES = 50
_TARGET_SKIP_DIRS = DEFAULT_SKIP_DIRS | {".agent-workshop"}
_INDEX_FILES = 100
_INDEX_CHARS = 4 * 1024
_STATE_LOCK = ".state.lock"
_JSON_FENCE = re.compile(
    r"^[ \t]*```(?:json)?[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_FINDING_FIELDS = ("severity", "location", "finding", "evidence", "suggestion")
_REVIEW_SCHEMA = (
    'Return only JSON in the form {"findings": [{"severity": "...", "location": "...", '
    '"finding": "...", "evidence": "...", "suggestion": "...", "stance": "..."}]}. '
    "Use file:line or a symbol for location. Stance is optional. "
    "A finding may include lesson_refs, an array of lesson IDs used. "
    "Return an empty findings array when there are no findings."
)
_COLLAB_ERRORS = (
    CollabError, AdapterError, GitError, PolicyError, PathSecurityError, FileLockError, OSError,
)
_STANCES = {
    "accept": "approve", "pass": "approve", "ok": "approve", "no issue": "approve",
    "issue": "reject", "fail": "reject", "block": "reject", "request changes": "reject",
}


@dataclass(frozen=True)
class _WorkerReport:
    stem: str
    prompt: str
    raw: str


def _require_kind(config: AppConfig, team: TeamSpec, kind: str) -> None:
    if not config.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    if team.kind != kind:
        raise RolesError(f"Team {team.name!r} is not a {kind} team.")


def _validate_timeout(timeout_sec: int | None) -> None:
    if timeout_sec is not None and (type(timeout_sec) is not int or timeout_sec <= 0):
        raise RolesError("timeout_sec must be a positive integer.")


def _work_root(root: Path, repo: str | Path | None) -> Path:
    if repo is None:
        return root
    work_root = Path(repo).expanduser().resolve()
    if not work_root.is_dir():
        raise RolesError(f"Target repository/directory does not exist: {work_root}")
    return work_root


def _bounded_utf8(path: Path) -> str | None:
    with path.open("rb") as stream:
        data = stream.read(_FILE_BYTES + 1)
    if b"\0" in data:
        return None
    truncated = len(data) > _FILE_BYTES
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(
            data[:_FILE_BYTES], final=not truncated
        )
    except UnicodeDecodeError:
        return None
    return text + "\n[File truncated]" if truncated else text


def _exclude_project_state(path: Path) -> None:
    if any(part.rstrip(" .").lower() == ".agent-workshop" for part in path.parts):
        raise RolesError("Project state under .agent-workshop cannot be used as a target.")


def _check_target_filename(config: AppConfig, relative: str) -> None:
    rule = check_blocked_filename(
        relative, extra_blocked_filenames=config.secret_guard.extra_blocked_filenames,
    )
    if rule:
        raise RolesError(f"Secret guard blocked {relative}: {rule}.")


def _target_file(config: AppConfig, path: Path, relative: str) -> str | None:
    _check_target_filename(config, relative)
    text = _bounded_utf8(path)
    if text is not None:
        _require_clean(text, relative, config.secret_guard.extra_patterns)
    return text


def _directory_files(root: Path, config: AppConfig) -> Iterator[tuple[Path, str]]:
    """Apply the same path and text checks to inline files and the remaining index."""
    for directory, dirs, files in os.walk(root):
        parent = Path(directory)
        # Equality with the resolved path also excludes junctions on Windows.
        dirs[:] = sorted(
            name for name in dirs
            if name.rstrip(" .").lower() not in _TARGET_SKIP_DIRS
            and not (parent / name).is_symlink()
            and (parent / name).resolve() == parent / name
        )
        for name in sorted(files):
            path = parent / name
            if name.lower() in _TARGET_SKIP_DIRS or path.is_symlink() or not path.is_file():
                continue
            path = ensure_within_root(root, path)
            try:
                text = _target_file(config, path, path.relative_to(root).as_posix())
            except OSError:
                continue
            if text is not None:
                yield path, text


def _directory_context(root: Path, config: AppConfig) -> str:
    parts: list[str] = []
    index: list[str] = []
    remaining = _TARGET_CHARS
    index_remaining = _INDEX_CHARS
    for path, text in _directory_files(root, config):
        relative = path.relative_to(root).as_posix()
        if remaining > 0 and len(parts) < _TARGET_FILES:
            part = f"### {relative}\n\n{text}\n\n"
            if len(part) <= remaining:
                parts.append(part)
                remaining -= len(part)
                continue
            # Index the first file that didn't fit instead of cutting its contents.
            remaining = 0
        try:
            entry = f"- {relative} ({path.stat().st_size} bytes)\n"
        except OSError:
            continue
        if len(entry) > index_remaining:
            break
        index.append(entry)
        index_remaining -= len(entry)
        if len(index) == _INDEX_FILES:
            break

    context = "".join(parts)
    if remaining == 0 or len(parts) == _TARGET_FILES:
        context += "[Directory context truncated]"
        if index:
            context += (
                "\nRemaining readable files (paths relative to the target directory). "
                "Use read_file from the read-only worker cwd as needed.\n" + "".join(index)
            )
    return context or "(No UTF-8 text files found.)"


def _target_context(
    config: AppConfig, root: Path, target: str | None, from_task: str | None
) -> str:
    if target is not None and from_task is not None:
        raise RolesError("Use either --target or --from-task.")
    if from_task is not None:
        if not config.modules.collab:
            raise RolesError("Module 'collab' is disabled in configuration.")
        try:
            checked = check_task(config=config, task_id=from_task, stat_only=False)
        except _COLLAB_ERRORS as exc:
            raise RolesError(f"collab check failed for task {from_task!r}: {exc}") from exc
        if not checked["passed_checks"]:
            raise RolesError(f"collab check did not pass for task {from_task!r}.")
        for name in checked["changed_files"]:
            _exclude_project_state(Path(name))
            _check_target_filename(config, name)
        files = "\n".join(checked["changed_files"])
        context = (
            f"## Checked task {from_task}\n\n"
            f"### Changed files\n{files}\n\n"
            f"### Diff stat\n{checked['diff_stat']}\n\n"
            f"### Patch\n{checked['patch'] or '(empty diff)'}"
        )
        _require_clean(context, "checked task diff", config.secret_guard.extra_patterns)
        return context
    if target is None:
        return ""

    path = root / Path(target).expanduser()
    if path.is_file() or path.is_dir():
        resolved = path.resolve()
        _exclude_project_state(path)
        if resolved != path:
            _exclude_project_state(resolved)
        if resolved.is_dir():
            return f"## Target directory {target}\n\n{_directory_context(resolved, config)}"
        if path.name != resolved.name:
            _check_target_filename(config, path.name)
        relative = resolved.name
        if resolved.is_relative_to(root):
            relative = resolved.relative_to(root).as_posix()
        text = _target_file(config, resolved, relative)
        if text is None:
            raise RolesError(f"Target file is not UTF-8 text: {path}")
        return f"## Target file {path.name}\n\n{text}"
    if target and not target.startswith("-") and detect_git_context(root).is_git_repo:
        diff = run_git(root, [
            "diff", "--no-ext-diff", "--no-textconv", target, "--",
            ":(top,exclude,icase,glob)**/.agent-workshop/**",
        ], check=False)
        if diff.returncode == 0:
            _require_clean(diff.stdout, "Git diff", config.secret_guard.extra_patterns)
            return f"## Git diff {target}\n\n{diff.stdout or '(empty diff)'}"
    raise RolesError(
        f"Target {target!r} is neither a file/directory nor a valid Git diff revision."
    )


def _focus_section(focus: str | None) -> str:
    return f"## Focus\n\n{focus}" if focus else ""


def _redact_worker_text(text: str, config: AppConfig) -> str:
    try:
        return redact_text(text, extra_patterns=config.secret_guard.extra_patterns)
    except ValueError:
        raise RolesError(
            "Secret guard blocked worker output: invalid custom regex configuration."
        ) from None


def _invoke_worker(
    config: AppConfig,
    role: RoleSpec,
    prompt: str,
    stage: str,
    *,
    stem: str,
    cwd: Path,
    runner: Callable[..., str] | None,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
) -> _WorkerReport:
    _validate_timeout(timeout_sec)
    if runner is not None:
        raw = runner(role, prompt, stage)
        if not isinstance(raw, str):
            raise RolesError(f"Worker {role.name!r} must return text.")
        return _WorkerReport(stem, prompt, raw)

    backend = (role.backend or config.collab.default_backend).strip().lower()
    backend_config = config.collab.backends.get(backend) or {}
    if backend == "generic" and backend_config.get("enforces_read_only") is not True:
        raise RolesError(
            "Backend 'generic' cannot guarantee read-only execution unless "
            "[collab.backends.generic].enforces_read_only = true."
        )
    try:
        adapter = get_adapter(backend)
        if "read-only" not in adapter.supported_sandboxes:
            raise RolesError(f"Backend {backend!r} does not support read-only team workers.")
        # Keep backend I/O separate from other workers and from published reports.
        with TemporaryDirectory(prefix="aw-team-", ignore_cleanup_errors=True) as temporary:
            run_dir = Path(temporary) / "run"
            cmd = adapter.build_start_cmd(
                cwd=cwd,
                prompt=prompt,
                sandbox="read-only",
                model=model if model is not None else role.model or config.collab.default_model,
                effort=effort if effort is not None else role.effort or config.collab.default_effort,
                extra_args=config.collab.extra_args,
                is_git_repo=detect_git_context(cwd).is_git_repo,
                last_message_path=run_dir / "last_message.md",
                backend_config=backend_config,
            )
            result = _execute_worker(
                adapter_name=backend,
                cmd=cmd,
                cwd=cwd,
                prompt_text=prompt,
                run_dir=run_dir,
                timeout_sec=timeout_sec if timeout_sec is not None else config.collab.timeout_sec,
                strip_proxy_env=config.collab.strip_proxy_env,
            )
            if result["timed_out"]:
                raise RolesError(f"Worker {role.name!r} timed out during {stage}.")
            if result["exit_code"] != 0:
                raise RolesError(f"Worker {role.name!r} exited with code {result['exit_code']}.")
            message = Path(result["last_message_path"])
            raw = message.read_text(encoding="utf-8", errors="replace") if message.is_file() else ""
            stderr = run_dir / "stderr.log"
            if not raw.strip() and stderr.is_file():
                detail = stderr.read_text(encoding="utf-8", errors="replace")
                excerpt = _redact_worker_text(detail, config).strip()[:1024]
                if excerpt:
                    raise RolesError(
                        f"Worker {role.name!r} produced empty output during {stage}: {excerpt}"
                    )
    except _COLLAB_ERRORS as exc:
        raise RolesError(f"Failed to run worker {role.name!r}: {exc}") from exc
    return _WorkerReport(stem, prompt, raw)


def _save_reports(
    config: AppConfig, run_id: str, reports: Sequence[_WorkerReport]
) -> list[str]:
    run_dir = config.state_dir.expanduser().resolve() / "team_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    paths = []
    for report in reports:
        for suffix, content in (("prompt.md", report.prompt), ("raw.txt", report.raw)):
            path = run_dir / f"{report.stem}.{suffix}"
            atomic_write_text(path, content)
            paths.append(str(path))
    return paths


def _unique_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _response_object(report: _WorkerReport) -> dict[str, Any]:
    fenced = _JSON_FENCE.search(report.raw)
    try:
        obj = json.loads(
            fenced.group(1) if fenced else report.raw, object_pairs_hook=_unique_json_keys
        )
    except (ValueError, RecursionError):
        raise RolesError(f"Worker {report.stem!r} returned invalid JSON.") from None
    if not isinstance(obj, dict):
        raise RolesError(f"Worker {report.stem!r} must return a JSON object.")
    return obj


def _normalize_location(location: str) -> str:
    location = " ".join(location.replace("`", "").replace("\\", "/").split())
    location = re.sub(r"\s*:\s*", ":", location)
    location = re.sub(r"(?::(?:line )?|#L)0*(\d+)(?=$|:)", r":\1", location, flags=re.I)
    return posixpath.normpath(location)


def _findings(report: _WorkerReport, member: str) -> list[dict[str, Any]]:
    items = _response_object(report).get("findings")
    if not isinstance(items, list):
        raise RolesError(f"Worker {report.stem!r} must return a findings array.")
    findings = []
    for item in items:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(field), str) for field in _FINDING_FIELDS
        ) or not item["location"].strip() or not item["finding"].strip():
            raise RolesError(f"Worker {report.stem!r} returned an invalid finding.")
        finding: dict[str, Any] = {field: item[field].strip() for field in _FINDING_FIELDS}
        finding["location"] = _normalize_location(finding["location"])
        finding["severity"] = finding["severity"].casefold()
        for field in ("stance", "verdict"):
            if item.get(field) is not None:
                if not isinstance(item[field], str):
                    raise RolesError(f"Worker {report.stem!r} returned an invalid {field}.")
                finding[field] = item[field].strip().casefold()
        if "lesson_refs" in item:
            refs = item["lesson_refs"]
            if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
                raise RolesError(f"Worker {report.stem!r} returned invalid lesson_refs.")
            finding["lesson_refs"] = refs
        entry = {"member": member, **finding}
        if entry not in findings:
            findings.append(entry)
    return findings


def _stance(finding: dict[str, Any]) -> str:
    verdict = finding.get("stance") or finding.get("verdict") or ""
    return _STANCES.get(verdict, verdict)


def _finding_key(entry: dict[str, Any]) -> str:
    return " ".join(entry["finding"].casefold().split()).rstrip(".")


def _synthesize(
    findings: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    by_location: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        by_location.setdefault(finding["location"], []).append(finding)
    consensus, unique, conflicts = [], [], []
    for location, entries in by_location.items():
        by_finding: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            by_finding.setdefault(_finding_key(entry), []).append(entry)
        singletons = []
        for group in by_finding.values():
            members = list(dict.fromkeys(entry["member"] for entry in group))
            stances = {_stance(entry) for entry in group} - {""}
            if len(members) > 1 and (len({e["severity"] for e in group}) > 1 or len(stances) > 1):
                conflicts.append({"location": location, "findings": group})
                continue
            combined = group[0].copy()
            if len(group) > 1 and any("lesson_refs" in entry for entry in group):
                combined["lesson_refs"] = list(dict.fromkeys(
                    ref for entry in group for ref in entry.get("lesson_refs", ())
                ))
            if len(members) == 1:
                singletons.append(combined)
            else:
                combined.pop("member")
                consensus.append({**combined, "members": members})

        # Opposite verdicts can describe the same issue in different words.
        positions = [e for e in singletons if _stance(e) in ("approve", "reject")]
        if any(
            left["member"] != right["member"] and _stance(left) != _stance(right)
            for left, right in combinations(positions, 2)
        ):
            conflicts.append({"location": location, "findings": positions})
            unique.extend(e for e in singletons if e not in positions)
        else:
            unique.extend(singletons)
    return consensus, unique, conflicts


def run_panel(
    team: TeamSpec,
    *,
    config: AppConfig,
    target: str | None = None,
    from_task: str | None = None,
    focus: str | None = None,
    repo: str | Path | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
    project_root: Path | None = None,
    user_root: Path | None = None,
    runner: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Review independently and crosscheck conflicting locations at most once.

    A custom runner receives the stage name ``blind`` or ``crosscheck``.
    """
    _require_kind(config, team, "panel")
    _validate_timeout(timeout_sec)
    root = Path(project_root or Path.cwd()).expanduser().resolve()
    work_root = _work_root(root, repo)
    context = _target_context(config, work_root, target, from_task)
    if not context:
        raise RolesError("Panel review requires --target or --from-task.")

    members = list(dict.fromkeys(team.members))
    roots = {"project_root": root, "user_root": user_root}
    roles = {member: load_role(member, **roots) for member in members}
    contracts = {
        member: build_role_context(role, query=focus or target or "", state_dir=config.state_dir)
        for member, role in roles.items()
    }
    run_id = uuid4().hex[:16]

    def review(member: str) -> _WorkerReport:
        prompt = "\n\n".join(filter(None, (
            contracts[member]["prompt"], team.team_md, _focus_section(focus), context, _REVIEW_SCHEMA,
        )))
        return _invoke_worker(
            config, roles[member], prompt, "blind", stem=f"member-{member}",
            cwd=work_root, runner=runner, model=model, effort=effort, timeout_sec=timeout_sec,
        )

    with ThreadPoolExecutor(max_workers=len(members)) as executor:
        reports = list(executor.map(review, members))
        consensus, unique, conflicts = _synthesize([
            finding
            for member, report in zip(members, reports)
            for finding in _findings(report, member)
        ])
        rounds = 0
        if conflicts and team.conflict_crosscheck and team.max_rounds == 1:
            rounds = 1
            by_member: dict[str, list[dict[str, Any]]] = {}
            for conflict in conflicts:
                for member in dict.fromkeys(entry["member"] for entry in conflict["findings"]):
                    by_member.setdefault(member, []).append(conflict)

            def crosscheck(member: str) -> _WorkerReport:
                prompt = "\n\n".join((
                    contracts[member]["prompt"], team.team_md,
                    "Revisit only the conflicting locations below. Explain your conclusion. "
                    "Keep the original finding text for multiple conflicts at one location.",
                    json.dumps(by_member[member], ensure_ascii=False), _REVIEW_SCHEMA,
                ))
                return _invoke_worker(
                    config, roles[member], prompt, "crosscheck", stem=f"crosscheck-{member}",
                    cwd=work_root, runner=runner, model=model, effort=effort, timeout_sec=timeout_sec,
                )

            # Complete every crosscheck before adding notes to the shared findings.
            replies = list(executor.map(crosscheck, by_member))
            reports.extend(replies)
            for member, report in zip(by_member, replies):
                locations: dict[str, list[dict[str, Any]]] = {}
                for conflict in by_member[member]:
                    locations.setdefault(conflict["location"], []).append(conflict)
                for finding in _findings(report, member):
                    groups = locations.get(finding["location"], [])
                    for conflict in groups:
                        if len(groups) > 1 and _finding_key(finding) not in {
                            _finding_key(entry) for entry in conflict["findings"]
                        }:
                            continue
                        conflict.setdefault("crosscheck", []).append(finding)

    return {
        "kind": "panel",
        "run_id": run_id,
        "team": team.name,
        "consensus": consensus,
        "unique_findings": unique,
        "conflicts": conflicts,
        "rounds_executed": rounds,
        "members_run": members,
        "lesson_ids": {member: contract["lesson_ids"] for member, contract in contracts.items()},
        "raw_reports_paths": _save_reports(config, run_id, reports),
    }


def _race_task_id(run_id: str, member: str) -> str:
    task_id = f"{run_id}-{member}"
    if len(task_id) > 64:
        # A dot cannot occur in an unshortened role name.
        suffix = hashlib.sha256(member.encode("utf-8")).hexdigest()[:12]
        task_id = f"{task_id[:64 - len(suffix) - 1]}.{suffix}"
    return validate_task_id(task_id)


def run_race(
    team: TeamSpec,
    *,
    config: AppConfig,
    target: str | None = None,
    from_task: str | None = None,
    focus: str | None = None,
    repo: str | Path | None = None,
    allow_paths: Sequence[str] = (),
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
    project_root: Path | None = None,
    user_root: Path | None = None,
) -> dict[str, Any]:
    """Start isolated contestants and compare their mechanical checks."""
    _require_kind(config, team, "race")
    _validate_timeout(timeout_sec)
    if not config.modules.collab:
        raise RolesError("Module 'collab' is disabled in configuration.")
    if team.sandbox != "workspace-write":
        raise RolesError("Race teams require the workspace-write sandbox for isolated worktrees.")
    root = Path(repo or project_root or Path.cwd()).expanduser().resolve()
    context = _target_context(config, root, target, from_task)
    brief = (focus or "").strip()
    if from_task is not None:
        prompt = "\n\n".join(filter(None, (brief, context)))
    else:
        prompt = brief or context
    if not prompt:
        raise RolesError("Race requires a task description in --focus or --target.")

    run_id = uuid4().hex[:16]
    members = list(dict.fromkeys(team.members))
    try:
        roles = {
            member: load_role(member, project_root=project_root or root, user_root=user_root)
            for member in members
        }
        task_ids = {member: _race_task_id(run_id, member) for member in members}

        def start(member: str) -> dict[str, Any]:
            role = roles[member]
            return start_task(
                config=config, repo=root, prompt=prompt, role=member, allow_paths=allow_paths,
                sandbox=team.sandbox, task_id=task_ids[member], user_root=user_root,
                backend=role.backend, model=model if model is not None else role.model,
                effort=effort if effort is not None else role.effort, timeout_sec=timeout_sec,
            )

        with ThreadPoolExecutor(max_workers=len(members)) as executor:
            started = list(executor.map(start, members))
        contestants = []
        for member, run in zip(members, started):
            checked = check_task(config=config, task_id=run["task_id"], stat_only=True)
            contestants.append({
                "member": member,
                "task_id": run["task_id"],
                "status": run["status"],
                "worktree_path": run["worktree_path"],
                "branch": run["branch"],
                "passed_checks": checked["passed_checks"],
                "changed_files": checked["changed_files"],
                "scope_violations": checked["scope_violations"],
                "policy_violations": checked["policy_violations"],
                "diff_stat": checked["diff_stat"],
            })
    except _COLLAB_ERRORS as exc:
        raise RolesError(f"Race {team.name!r} failed: {exc}") from exc
    return {"kind": "race", "run_id": run_id, "team": team.name, "contestants": contestants}


def _state_dir(team: TeamSpec) -> Path:
    if team.kind != "squad" or team.state_dir is None:
        raise RolesError(f"Team {team.name!r} does not have squad state.")
    state = _managed_path(team.path, team.state_dir)
    if not state.is_dir():
        raise RolesError(f"Squad state directory does not exist: {state}")
    return state


def inspect_team_state(
    team_name: str,
    *,
    check_secrets: bool = True,
    project_root: Path | None = None,
    user_root: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """List the declared and actual squad state files and optionally scan them."""
    team = load_team(team_name, project_root=project_root or Path.cwd(), user_root=user_root)
    state = _state_dir(team)
    existing = []
    errors = []
    for directory, dirs, files in os.walk(state, onerror=lambda exc: errors.append(str(exc))):
        parent = Path(directory)
        for name in (*dirs, *files):
            _managed_path(state, parent / name)
        for name in files:
            path = parent / name
            if path.is_file() and path != state / _STATE_LOCK:
                existing.append(path.relative_to(state).as_posix())

    findings = []
    if check_secrets:
        report = scan_path(
            state, extra_patterns=extra_patterns, ignore_paths=(_STATE_LOCK,), skip_dirs=(),
        )
        findings = report.to_dict()["findings"]
        errors.extend(report.errors)
    return {
        "team": team.name,
        "state_dir": str(state),
        "declared_files": list(team.shared_state_files),
        "existing_files": sorted(existing),
        "clean": not findings and not errors,
        "findings": findings,
        "errors": errors,
    }


def _read_state(state: Path, reads: Sequence[str]) -> dict[str, str | None]:
    contents = {}
    for name in reads:
        path = _managed_path(state, state / name)
        if path.exists() and not path.is_file():
            raise RolesError(f"Squad state path is not a file: {name}")
        contents[name] = _read_text(path) if path.is_file() else None
    return contents


def _state_updates(
    response: dict[str, Any],
    state: Path,
    writes: Sequence[str],
    extra_patterns: Sequence[str],
) -> dict[str, str]:
    proposed = response.get("state_updates")
    if not isinstance(proposed, dict):
        raise RolesError("Squad workers must return a state_updates object.")
    updates = {}
    for name, content in proposed.items():
        try:
            relative = normalize_rel_path(name)
        except PathSecurityError as exc:
            raise RolesError(f"Invalid path in state_updates: {exc}") from exc
        if relative not in writes or relative.split("/", 1)[0].rstrip(" .").lower() == _STATE_LOCK:
            raise RolesError(f"Action cannot write {relative!r}; check its writes permissions.")
        _managed_path(state, state / relative)
        if relative in updates or not isinstance(content, str):
            raise RolesError(f"Duplicate path or non-text update for {relative!r}.")
        try:
            content.encode("utf-8")
        except UnicodeError:
            raise RolesError(f"State update for {relative!r} is not valid UTF-8.") from None
        updates[relative] = content
    for name, content in updates.items():
        _require_clean(content, name, extra_patterns)
    return updates


def run_squad_action(
    team: TeamSpec,
    *,
    config: AppConfig,
    action: str | None = None,
    target: str | None = None,
    from_task: str | None = None,
    focus: str | None = None,
    repo: str | Path | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
    project_root: Path | None = None,
    user_root: Path | None = None,
    runner: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Route a squad action and validate every step before writing state.

    A custom runner receives the stage name ``squad``.
    """
    _require_kind(config, team, "squad")
    _validate_timeout(timeout_sec)
    state = _state_dir(team)
    if action is None or action not in team.actions:
        raise RolesError(f"Select a valid action for {team.name!r}: {', '.join(team.actions)}.")
    spec = team.actions[action]
    members = (spec.owner,) if spec.owner is not None else spec.steps
    root = Path(project_root or Path.cwd()).expanduser().resolve()
    roots = {"project_root": root, "user_root": user_root}
    work_root = _work_root(root, repo)
    context = _target_context(config, work_root, target, from_task)
    state_before = _read_state(state, spec.reads)
    run_id = uuid4().hex[:16]
    runtime = config.state_dir.expanduser().resolve()
    run_dir = _managed_path(runtime, runtime / "teams" / run_id)
    run_dir.mkdir(parents=True, exist_ok=False)
    checkpoint_path = run_dir / "checkpoint.json"
    updates: dict[str, str] = {}
    reports: list[_WorkerReport] = []
    lesson_ids: dict[str, list[str]] = {}
    completed_roles: list[str] = []
    summary = ""

    def checkpoint(status: str, **details: str) -> None:
        payload = {
            "run_id": run_id, "team": team.name, "action": action, "status": status,
            "completed_roles": completed_roles, "last_summary": summary,
            "staged_updates_keys": sorted(updates), "staged_updates": updates,
            **details,
        }
        atomic_write_text(checkpoint_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    try:
        for index, member in enumerate(members, start=1):
            role = load_role(member, **roots)
            contract = build_role_context(
                role, query=" ".join(filter(None, (action, focus, spec.description))),
                state_dir=config.state_dir,
            )
            lesson_ids[member] = contract["lesson_ids"]
            # A later step can read a staged update only for a declared read path.
            readable = {name: updates.get(name, value) for name, value in state_before.items()}
            prompt = "\n\n".join(filter(None, (
                contract["prompt"], team.team_md,
                f"## Action {action}\n{spec.description}",
                _focus_section(focus), context,
                f"## Readable state\n{json.dumps(readable, ensure_ascii=False, indent=2)}",
                f"## Prior step summary\n{summary}" if index > 1 else "",
                f"Writable state paths: {json.dumps(spec.writes)}. "
                'Return only JSON as {"summary": "...", "state_updates": {"<path>": "<new content>"}}.',
            )))
            report = _invoke_worker(
                config, role, prompt, "squad", stem=f"step-{index:02d}-{member}",
                cwd=work_root, runner=runner, model=model, effort=effort, timeout_sec=timeout_sec,
            )
            atomic_write_text(
                run_dir / f"{report.stem}.raw.md", _redact_worker_text(report.raw, config),
            )
            response = _response_object(report)
            step_summary = response.get("summary")
            if not isinstance(step_summary, str):
                raise RolesError(f"Worker {member!r} must return a text summary.")
            step_updates = _state_updates(
                response, state, spec.writes, config.secret_guard.extra_patterns,
            )
            # Only validated output may replace the last recoverable step.
            atomic_write_text(run_dir / f"{report.stem}.md", report.raw)
            updates.update(step_updates)
            summary = step_summary
            reports.append(report)
            completed_roles.append(member)
            checkpoint("in_progress")

        if updates:
            _publish_squad_state(team, action, state, state_before, updates, roots)
    except Exception as exc:
        failure = {"error": str(exc)}
        if len(completed_roles) < len(members):
            failure["failed_role"] = members[len(completed_roles)]
        message = (
            f"{exc} (run_id={run_id}, completed_roles={completed_roles}, "
            f"checkpoint_path={checkpoint_path})"
        )
        try:
            checkpoint("failed", **failure)
        except (OSError, UnicodeError) as write_error:
            message += f" Failed to write checkpoint: {write_error}"
        raise RolesError(message) from exc

    try:
        checkpoint("completed")
    except Exception as exc:
        status = "published_checkpoint_failed" if updates else "failed"
        outcome = "Squad state was already published" if updates else "No state updates were needed"
        message = (
            f"{outcome}, but the completion checkpoint failed: {exc} "
            f"(run_id={run_id}, checkpoint_path={checkpoint_path})"
        )
        try:
            checkpoint(status, error=message)
        except Exception as write_error:
            message += f" Failed to record {status}: {write_error}"
        raise RolesError(message) from exc
    return {
        "kind": "squad",
        "run_id": run_id,
        "team": team.name,
        "action_executed": action,
        "owner_role": members[-1],
        "executed_roles": list(members),
        "lesson_ids": lesson_ids,
        "updated_state_files": sorted(updates),
        "summary": summary,
        "checkpoint_path": str(checkpoint_path),
        "raw_reports_paths": _save_reports(config, run_id, reports),
    }


def _publish_squad_state(
    team: TeamSpec,
    action: str,
    state: Path,
    state_before: dict[str, str | None],
    updates: dict[str, str],
    roots: dict[str, Path | None],
) -> None:
    # Match registry lock order so neither edits nor deletion can race publication.
    with (
        _definition_lock(team.path),
        FileLock(_managed_path(_state_dir(team), state / _STATE_LOCK)),
    ):
        latest = load_team(team.name, scope=team.scope, **roots)
        latest_spec = latest.actions.get(action)
        if latest_spec is None or not set(updates).issubset(latest_spec.writes):
            raise RolesError(f"Permissions for action {action!r} changed during execution.")
        if latest != team:
            raise RolesError(f"Squad definition for {team.name!r} changed during execution.")
        if _read_state(state, team.actions[action].reads) != state_before:
            raise RolesError(
                f"State read by action {action!r} changed during execution. Retry it."
            )
        targets = {_managed_path(state, state / name): name for name in sorted(updates)}
        if len(targets) != len(updates):
            raise RolesError("State updates refer to the same file through different paths.")
        for path, name in targets.items():
            if (path.exists() and not path.is_file()) or any(
                parent in targets or parent.is_file()
                for parent in path.parents if parent.is_relative_to(state) and parent != state
            ):
                raise RolesError(f"Squad state update requires a file path: {name}")
        previous = {path: path.read_bytes() if path.exists() else None for path in targets}
        written: list[Path] = []
        try:
            for path, name in targets.items():
                atomic_write_text(path, updates[name])
                written.append(path)
        except Exception as exc:
            rollback_errors = []
            for saved in reversed(written):
                try:
                    original = previous[saved]
                    if original is None:
                        saved.unlink(missing_ok=True)
                    else:
                        # Match registry rollback, including CRLF and non-UTF-8 bytes.
                        atomic_write_text(saved, original.decode("latin-1"), encoding="latin-1")
                except Exception as rollback_error:
                    rollback_errors.append(f"{targets[saved]}: {rollback_error}")
            outcome = "rollback succeeded"
            if rollback_errors:
                outcome = "rollback failed for " + ", ".join(rollback_errors)
            raise RolesError(f"Failed to publish squad state {name!r}: {exc}. {outcome}.") from exc


def run_team(
    *,
    config: AppConfig,
    team_name: str,
    action: str | None = None,
    target: str | None = None,
    from_task: str | None = None,
    focus: str | None = None,
    repo: str | Path | None = None,
    allow_paths: Sequence[str] = (),
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
    project_root: Path | None = None,
    user_root: Path | None = None,
    user_dir: Path | None = None,
    runner: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Load a team and dispatch its configured mode."""
    if not config.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    _validate_timeout(timeout_sec)
    root = Path(project_root or Path.cwd()).expanduser().resolve()
    resolved_user_root = user_root or user_dir
    team = load_team(team_name, project_root=root, user_root=resolved_user_root)
    inputs = dict(
        config=config, target=target, from_task=from_task, focus=focus, repo=repo,
        model=model, effort=effort, timeout_sec=timeout_sec,
        project_root=root, user_root=resolved_user_root,
    )
    if team.kind == "race":
        return run_race(team, allow_paths=allow_paths, **inputs)
    if team.kind == "panel":
        return run_panel(team, runner=runner, **inputs)
    return run_squad_action(team, action=action, runner=runner, **inputs)
