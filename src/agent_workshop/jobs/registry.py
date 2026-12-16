"""Validate and persist user- and project-scoped scheduled jobs."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import available_timezones

from agent_workshop.core.config import tomllib
from agent_workshop.core.locking import FileLock, FileLockError, atomic_write_text
from agent_workshop.core.secret_guard import scan_text
from agent_workshop.jobs import JobsError
from agent_workshop.roles import (
    RolesError,
    is_valid_definition_name,
    resolve_managed_path,
    resolve_scope_root,
)

_CRON_FIELDS = (
    ("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7),
)
_CRON_ITEM = re.compile(r"(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?")
_IANA_AREAS = {
    "Africa", "America", "Antarctica", "Arctic", "Asia", "Atlantic",
    "Australia", "Europe", "Indian", "Pacific", "Etc",
}


def _valid_cron_item(item: str, low: int, high: int) -> bool:
    match = _CRON_ITEM.fullmatch(item)
    if not match:
        return False
    base, step = match.groups()
    try:
        if step and (int(step) <= 0 or (base != "*" and "-" not in base)):
            return False
        if base == "*":
            return True
        start, _, end = base.partition("-")
        return low <= int(start) <= int(end or start) <= high
    except ValueError:  # Integer string conversion limit.
        return False


def parse_cron_expression(expr: str) -> tuple[str, ...]:
    """Validate five numeric cron fields without accepting assignments or extra lines."""
    if not isinstance(expr, str):
        raise JobsError("schedule.cron must be a string.")
    parts = tuple(re.split(r"[ \t]+", expr.strip(" \t")))
    if len(parts) != len(_CRON_FIELDS):
        raise JobsError("schedule.cron must contain exactly five fields.")
    for part, (name, low, high) in zip(parts, _CRON_FIELDS):
        if not all(_valid_cron_item(item, low, high) for item in part.split(",")):
            raise JobsError(f"Invalid cron {name} field (expected {low}-{high}).")
    return parts


def validate_iana_timezone(tz: str) -> str:
    """Use canonical area syntax when the host has no time zone database."""
    if not isinstance(tz, str) or not tz.isprintable():
        raise JobsError("schedule.timezone must be a printable IANA time zone.")
    if tz in ("UTC", "Etc/UTC"):
        return tz
    area, *segments = tz.split("/")
    if area not in _IANA_AREAS or not segments or any(
        not re.fullmatch(r"[A-Za-z0-9_+-]+", part) for part in segments
    ):
        raise JobsError("Invalid IANA time zone in schedule.timezone.")
    available = available_timezones()
    if available and tz not in available:
        raise JobsError("Unknown IANA time zone in schedule.timezone.")
    return tz


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _require_bool(value: Any, label: str) -> None:
    if not isinstance(value, bool):
        raise JobsError(f"{label} must be a boolean.")


def _require_git_name(value: str, label: str) -> None:
    if (
        not _nonempty(value) or value.startswith("-") or not value.isprintable()
        or any(c.isspace() or c in "~^:?*[\\" for c in value)
        or ".." in value or "@{" in value or value == "@" or value.endswith(".")
        or any(not part or part.startswith(".") or part.endswith(".lock")
               for part in value.split("/"))
    ):
        raise JobsError(f"Invalid git name in source.{label}.")


@dataclass(frozen=True)
class ScheduleSpec:
    cron: str
    timezone: str = "UTC"
    enabled: bool = True
    reuse_conversation: bool = False
    model: str | None = None

    def __post_init__(self) -> None:
        parse_cron_expression(self.cron)
        validate_iana_timezone(self.timezone)
        _require_bool(self.enabled, "schedule.enabled")
        _require_bool(self.reuse_conversation, "schedule.reuse_conversation")
        if self.model is not None and not _nonempty(self.model):
            raise JobsError("schedule.model must be a non-empty string.")


@dataclass(frozen=True)
class SourceSpec:
    kind: str = "git-branches"
    repo: str = "."
    base_branch: str = "main"
    remote: str = "origin"
    watch_branches: tuple[str, ...] = ()
    authors: tuple[str, ...] = ()
    match_mode: str = "and"
    fetch: bool = True
    max_branches: int = 25

    def __post_init__(self) -> None:
        if self.kind != "git-branches":
            raise JobsError("source.kind must be git-branches.")
        if not _nonempty(self.repo) or self.repo.lstrip().startswith("-") or "\x00" in self.repo:
            raise JobsError("Invalid source.repo.")
        _require_git_name(self.base_branch, "base_branch")
        _require_git_name(self.remote, "remote")
        if self.match_mode not in ("and", "or"):
            raise JobsError("source.match_mode must be 'and' or 'or'.")
        _require_bool(self.fetch, "source.fetch")
        if type(self.max_branches) is not int or not 1 <= self.max_branches <= 100:
            raise JobsError("source.max_branches must be an integer from 1 to 100.")
        for key in ("watch_branches", "authors"):
            values = getattr(self, key)
            if not isinstance(values, (list, tuple)) or not all(map(_nonempty, values)):
                raise JobsError(f"source.{key} must be a list of non-empty strings.")
            object.__setattr__(self, key, tuple(values))


@dataclass(frozen=True)
class AssigneeSpec:
    target_type: str = "role"
    name: str = ""
    scope: str | None = None

    def __post_init__(self) -> None:
        if self.target_type not in ("role", "team"):
            raise JobsError("assignee.target_type must be role or team.")
        if not is_valid_definition_name(self.name):
            raise JobsError("Invalid assignee.name.")
        if self.scope not in ("project", "user", None):
            raise JobsError("Invalid assignee.scope.")


@dataclass(frozen=True)
class PolicySpec:
    merge_mode: str = "isolate-only"
    require_clean_base: bool = True

    def __post_init__(self) -> None:
        if self.merge_mode != "isolate-only":
            raise JobsError("policy.merge_mode must be isolate-only.")
        if self.require_clean_base is not True:
            raise JobsError("policy.require_clean_base must be true.")


@dataclass(frozen=True)
class NotifySpec:
    antigravity_conversation: bool = True
    inbox: bool = True
    desktop_alert: bool = False

    def __post_init__(self) -> None:
        _require_bool(self.antigravity_conversation, "notify.antigravity_conversation")
        _require_bool(self.inbox, "notify.inbox")
        _require_bool(self.desktop_alert, "notify.desktop_alert")


_SECTIONS = {
    "schedule": ScheduleSpec,
    "source": SourceSpec,
    "assignee": AssigneeSpec,
    "policy": PolicySpec,
    "notify": NotifySpec,
}

# Preserve positional construction while allowing keyword callers to omit name/description.
_REQUIRED: Any = object()


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    name: str = ""
    description: str = ""
    scope: str = _REQUIRED
    path: Path = _REQUIRED
    schedule: ScheduleSpec = _REQUIRED
    source: SourceSpec = _REQUIRED
    assignee: AssigneeSpec = _REQUIRED
    policy: PolicySpec = field(default_factory=PolicySpec)
    notify: NotifySpec = field(default_factory=NotifySpec)

    def __post_init__(self) -> None:
        if not is_valid_definition_name(self.job_id):
            raise JobsError("Invalid job_id.")
        if not isinstance(self.name, str) or not isinstance(self.description, str):
            raise JobsError("Job name and description must be strings.")
        if not self.name.strip():
            object.__setattr__(self, "name", self.job_id)
        if self.scope not in ("project", "user") or not isinstance(self.path, Path):
            raise JobsError("Invalid job scope or path.")
        for key, spec in _SECTIONS.items():
            if not isinstance(getattr(self, key), spec):
                raise JobsError(f"Invalid job section '{key}'.")


def require_clean_job_text(text: str, source: str, extra_patterns: Sequence[str] = ()) -> None:
    """Fail closed without including matched values in the error."""
    if not isinstance(text, str):
        raise JobsError("Secret guard requires text.")
    try:
        report = scan_text(text, source_name=source, extra_patterns=extra_patterns)
    except (TypeError, OverflowError) as exc:
        raise JobsError("Secret guard received invalid custom patterns.") from exc
    if not report.clean:
        reasons = [f"{hit.rule} (line {hit.line})" for hit in report.findings]
        if report.errors:
            reasons.append("invalid custom regex configuration")
        raise JobsError(f"Secret guard blocked {source}: {', '.join(reasons)}.")


def _scan_fields(data: Mapping[str, Any], extra_patterns: Sequence[str]) -> None:
    # Scan decoded values too. TOML quoting can hide a credential assignment.
    for key, value in data.items():
        if isinstance(value, Mapping):
            _scan_fields(value, extra_patterns)
        elif isinstance(value, (list, tuple)):
            for item in value:
                require_clean_job_text(item, key, extra_patterns)
        elif isinstance(value, str):
            require_clean_job_text(value, key, extra_patterns)


def _job_spec(data: Mapping[str, Any], scope: str, path: Path) -> JobSpec:
    if data.keys() - {"job_id", "name", "description", *_SECTIONS}:
        raise JobsError("Unknown job definition field.")
    if data.get("job_id", path.stem) != path.stem:
        raise JobsError("job_id must match the manifest filename.")
    sections = {}
    for key, spec in _SECTIONS.items():
        values = data.get(key, {})
        if not isinstance(values, Mapping):
            raise JobsError(f"Job section '{key}' must be a table.")
        try:
            sections[key] = spec(**values)
        except TypeError as exc:
            raise JobsError(f"Unknown or missing field in job section '{key}'.") from exc
    return JobSpec(
        job_id=path.stem, name=data.get("name", ""), description=data.get("description", ""),
        scope=scope, path=path, **sections,
    )


def _manifest_data(job: JobSpec) -> dict[str, Any]:
    data: dict[str, Any] = {
        "job_id": job.job_id, "name": job.name, "description": job.description,
    }
    data.update({key: asdict(getattr(job, key)) for key in _SECTIONS})
    data["source"]["watch_branches"] = list(job.source.watch_branches)
    data["source"]["authors"] = list(job.source.authors)
    return data


def job_to_dict(job: JobSpec) -> dict[str, Any]:
    """Include resolved runtime metadata only in the public representation."""
    if not isinstance(job, JobSpec):
        raise JobsError("Expected a JobSpec.")
    return {**_manifest_data(job), "scope": job.scope, "path": str(job.path)}


def _toml_text(data: dict[str, Any]) -> str:
    def encode(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False).replace(chr(127), r"\u007f")

    lines = [f"{key} = {encode(data[key])}" for key in ("job_id", "name", "description")]
    for key in _SECTIONS:
        lines.extend(("", f"[{key}]"))
        # TOML has no null. Omit optional fields that default to None.
        lines.extend(f"{k} = {encode(v)}" for k, v in data[key].items() if v is not None)
    return "\n".join(lines) + "\n"


def _parse_toml(text: str, extra_patterns: Sequence[str] = ()) -> dict[str, Any]:
    require_clean_job_text(text, "job manifest", extra_patterns)
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError) as exc:
        raise JobsError("Invalid TOML in job manifest.") from exc


def _read_job(path: Path, scope: str) -> JobSpec:
    try:
        if not path.is_file():
            raise JobsError(f"Expected a regular job manifest at {path}.")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise JobsError(f"Failed to read job manifest {path}.") from exc
    data = _parse_toml(text)
    job = _job_spec(data, scope, path)
    _scan_fields(data, ())
    return job


def _write_job(job: JobSpec, extra_patterns: Sequence[str]) -> dict[str, Any]:
    data = _manifest_data(job)
    _scan_fields(data, extra_patterns)
    text = _toml_text(data)
    parsed = _parse_toml(text, extra_patterns)
    if _job_spec(parsed, job.scope, job.path) != job:
        raise JobsError("Job manifest did not round-trip through TOML.")
    atomic_write_text(job.path, text)
    return job_to_dict(job)


def _scopes(scope: str | None, project_root: Path | None) -> tuple[str, ...]:
    if scope is not None:
        return (scope,)
    return ("project", "user") if project_root is not None else ("user",)


def _root(scope: str, project_root: Path | None, user_root: Path | None) -> Path:
    try:
        return resolve_scope_root(scope, project_root, user_root)
    except RolesError as exc:
        raise JobsError(str(exc)) from exc
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise JobsError("Invalid job scope root.") from exc


def _managed(root: Path, path: Path) -> Path:
    try:
        return resolve_managed_path(root, path)
    except (RolesError, OSError) as exc:
        raise JobsError(str(exc)) from exc


def _job_path(root: Path, job_id: str, extra_patterns: Sequence[str] = ()) -> Path:
    if not is_valid_definition_name(job_id):
        raise JobsError("Invalid job_id. Expected [a-z0-9][a-z0-9_-]{0,63}.")
    # The lock file also contains the job ID, so check it before creating any files.
    require_clean_job_text(job_id, "job_id", extra_patterns)
    directory = _managed(root, root / "jobs")
    return _managed(root, directory / f"{job_id}.toml")


def _locate(
    job_id: str, scope: str | None, project_root: Path | None, user_root: Path | None,
) -> tuple[str, Path]:
    for current in _scopes(scope, project_root):
        path = _job_path(_root(current, project_root, user_root), job_id)
        if path.exists():
            return current, path
    raise JobsError(f"Unknown job {job_id!r}.")


@contextmanager
def _locked_job(
    job_id: str, scope: str, project_root: Path | None, user_root: Path | None,
    extra_patterns: Sequence[str] = (),
) -> Iterator[Path]:
    root = _root(scope, project_root, user_root)
    path = _job_path(root, job_id, extra_patterns)
    lock = _managed(root, path.with_name(f".{path.name}.lock"))
    try:
        with FileLock(lock):
            # Recheck the whole path after waiting, before reading or mutating the file.
            if _root(scope, project_root, user_root) != root:
                raise JobsError("Job scope root changed while acquiring the lock.")
            yield _job_path(root, job_id)
    except (OSError, FileLockError, UnicodeError) as exc:
        raise JobsError(f"Failed to modify job manifest {path}.") from exc


def list_jobs(
    project_root: Path | None = None, user_root: Path | None = None, scope: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """List both scopes, collecting individual errors without hiding healthy definitions."""
    jobs, errors = [], []
    seen = set()
    for current in _scopes(scope, project_root):
        root = _root(current, project_root, user_root)
        directory = root / "jobs"
        try:
            _managed(root, directory)
            if not directory.exists():
                continue
            entries = sorted(p for p in directory.iterdir() if p.suffix == ".toml")
        except (JobsError, OSError) as exc:
            errors.append({"kind": "job", "job_id": "", "scope": current,
                           "path": str(directory), "error": str(exc)})
            continue
        for path in entries:
            try:
                job = _read_job(_job_path(root, path.stem), current)
            except (JobsError, OSError) as exc:
                errors.append({"kind": "job", "job_id": path.stem, "scope": current,
                               "path": str(path), "error": str(exc)})
                continue
            jobs.append({**job_to_dict(job), "shadowed": job.job_id in seen})
            seen.add(job.job_id)
    jobs.sort(key=lambda item: item["job_id"])
    return {"jobs": jobs, "definition_errors": errors}


def load_job(
    job_id: str, *, scope: str | None = None, project_root: Path | None = None,
    user_root: Path | None = None,
) -> JobSpec:
    """Load an exact scope or prefer a project definition over the user's definition."""
    current, path = _locate(job_id, scope, project_root, user_root)
    return _read_job(path, current)


def create_job(
    job_id: str, *, scope: str = "project", project_root: Path | None = None,
    user_root: Path | None = None, extra_patterns: Sequence[str] = (), **settings: Any,
) -> dict[str, Any]:
    """Create a manifest from metadata and schedule, source, assignee, policy and notify tables."""
    with _locked_job(job_id, scope, project_root, user_root, extra_patterns) as path:
        if path.exists():
            raise JobsError(f"Job {job_id!r} already exists in {scope} scope.")
        return _write_job(_job_spec(settings, scope, path), extra_patterns)


def update_job(
    job_id: str, *, scope: str | None = None, project_root: Path | None = None,
    user_root: Path | None = None, extra_patterns: Sequence[str] = (), **changes: Any,
) -> dict[str, Any]:
    """Apply only supplied fields, holding the job lock across the read-modify-write."""
    current, _ = _locate(job_id, scope, project_root, user_root)
    with _locked_job(job_id, current, project_root, user_root, extra_patterns) as path:
        data = _manifest_data(_read_job(path, current))
        for key, value in changes.items():
            if key in _SECTIONS and isinstance(value, Mapping):
                data[key].update(value)
            else:
                data[key] = value
        return _write_job(_job_spec(data, current, path), extra_patterns)


def delete_job(
    job_id: str, *, scope: str, project_root: Path | None = None, user_root: Path | None = None,
) -> dict[str, Any]:
    """Delete only the explicitly scoped manifest."""
    with _locked_job(job_id, scope, project_root, user_root) as path:
        if not path.is_file():
            raise JobsError(f"Unknown job {job_id!r} in {scope} scope.")
        path.unlink()
    return {"deleted": True, "job_id": job_id, "scope": scope, "path": str(path)}
