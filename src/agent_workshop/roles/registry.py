"""Discover and scaffold user- and project-scoped definitions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from importlib import resources
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator, TypeVar

from agent_workshop.core.config import ALLOWED_SANDBOXES, is_local_absolute_path, tomllib
from agent_workshop.core.locking import FileLock, atomic_write_text
from agent_workshop.core.paths import (
    PathSecurityError, _normalize_windows_extended_prefix, ensure_within_root, normalize_rel_path,
)
from agent_workshop.roles import LessonConflictError, RolesError

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_TEAM_SANDBOXES = {"panel": "read-only", "race": "workspace-write", "squad": "workspace-write"}
ALLOWED_ACTIVATION_MODES = frozenset({"explicit", "auto_session", "suggest"})
_UNSET: Any = object()
_Definition = TypeVar("_Definition")


@dataclass(frozen=True)
class ActivationSpec:
    mode: str = "explicit"
    when: str = ""
    workspaces: tuple[str, ...] = ()
    file_globs: tuple[str, ...] = ()
    priority: int = 0
    keywords: tuple[str, ...] = ()
    workspace_trigger: bool = False


@dataclass(frozen=True)
class KnowledgeSourceSpec:
    name: str
    path: str
    summary: str
    index_file: str | None = None


@dataclass(frozen=True)
class RoleSpec:
    name: str
    description: str
    default_sandbox: str
    scope: str
    path: Path
    candidates_dir: Path
    backend: str | None = None
    model: str | None = None
    effort: str | None = None
    allow_paths: tuple[str, ...] = ()
    max_lessons: int = 30
    role_md: str = ""
    playbook_md: str = ""
    lessons_md: str = ""
    skills: tuple[str, ...] = ()
    knowledge: tuple[KnowledgeSourceSpec, ...] = ()
    core_lessons_limit: int = 20
    activation: ActivationSpec = field(default_factory=ActivationSpec)
    lessons_hash: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _positive_int(self.core_lessons_limit, "core_lessons_limit")


@dataclass(frozen=True)
class TeamActionSpec:
    name: str
    description: str
    owner: str | None
    steps: tuple[str, ...]
    reads: tuple[str, ...]
    writes: tuple[str, ...]


@dataclass(frozen=True)
class TeamSpec:
    name: str
    description: str
    kind: str
    members: tuple[str, ...]
    sandbox: str
    max_rounds: int
    conflict_crosscheck: bool
    scope: str
    path: Path
    team_md: str = ""
    state_dir: Path | None = None
    shared_state_files: tuple[str, ...] = ()
    actions: dict[str, TeamActionSpec] = field(default_factory=dict)
    activation: ActivationSpec = field(default_factory=ActivationSpec)


def is_valid_definition_name(value: Any) -> bool:
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _name(value: Any, label: str = "name") -> str:
    if not is_valid_definition_name(value):
        raise RolesError(f"Invalid {label} {value!r}. Expected [a-z0-9][a-z0-9_-]{{0,63}}.")
    return value


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RolesError(f"{label} must be a non-empty string.")
    return value.strip()


def _optional_string(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RolesError(f"{label} must be a string.")
    return value.strip() or None


def _strings(value: Any, label: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise RolesError(f"{label} must be a list of strings.")
    if any(not isinstance(item, str) for item in value):
        raise RolesError(f"{label} must be a list of strings.")
    return tuple(value)


def _positive_int(value: Any, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise RolesError(f"{label} must be a positive integer.")
    return value


def _sandbox(value: Any, label: str) -> str:
    if not isinstance(value, str) or value not in ALLOWED_SANDBOXES:
        raise RolesError(f"Invalid {label} {value!r}. Expected read-only or workspace-write.")
    return value


def _team_kind(value: Any) -> str:
    if not isinstance(value, str) or value not in _TEAM_SANDBOXES:
        raise RolesError(f"Invalid team kind {value!r}. Expected panel, race, or squad.")
    return value


def _table(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RolesError(f"{label} must be a TOML table.")
    return value


def _relative_paths(value: Any, label: str) -> tuple[str, ...]:
    try:
        return tuple(normalize_rel_path(item) for item in _strings(value, label))
    except PathSecurityError as exc:
        raise RolesError(f"Invalid path in {label}: {exc}") from exc


def _activation_path(item: str, *, workspace: bool, scope: str) -> str:
    label = "activation.workspaces" if workspace else "activation.file_globs"
    item = _string(item, label)
    if workspace and scope == "project" and item == ".":
        return "."
    if workspace and scope == "user":
        if is_local_absolute_path(item):
            return str(Path(item))
        if item in (".", "..") or any(c in item for c in "/\\:\x00"):
            raise RolesError(f"{label} requires a local absolute path or a directory name.")
        return item
    if ":" in item:
        raise RolesError(f"{label} cannot contain a drive or colon.")
    try:
        path = normalize_rel_path(item)
    except PathSecurityError as exc:
        raise RolesError(f"{label} requires safe relative paths.") from exc
    if not workspace:
        _validate_glob(path)
    return path


def _validate_glob(pattern: str) -> None:
    # fnmatch treats an unclosed '[' as a literal. Require complete character
    # classes, allowing '!' negation and a literal ']' in the first position.
    for part in pattern.split("/"):
        start = part.find("[")
        while start != -1:
            first = start + 1
            if part.startswith("!", first):
                first += 1
            end = part.find("]", first + 1)
            if end == -1:
                raise RolesError("Unclosed character class in activation.file_globs.")
            body = re.escape(part[first:end]).replace(r"\-", "-")
            try:
                re.compile(f"[{body}]")
            except re.error as exc:
                raise RolesError("Invalid range in activation.file_globs.") from exc
            start = part.find("[", end + 1)


def parse_activation(value: Any, *, scope: str) -> ActivationSpec:
    """Validate both caller-supplied specs and untrusted TOML/JSON tables."""
    if scope not in ("project", "user"):
        raise RolesError("Invalid activation scope.")
    data = vars(value) if isinstance(value, ActivationSpec) else _table(value, "activation")
    if data.keys() - set(ActivationSpec.__dataclass_fields__):
        raise RolesError("Unknown field in activation.")
    mode = data.get("mode", "explicit")
    if not isinstance(mode, str) or mode not in ALLOWED_ACTIVATION_MODES:
        raise RolesError("Invalid activation.mode.")
    priority = data.get("priority", 0)
    if type(priority) is not int or not -1000 <= priority <= 1000:
        raise RolesError("activation.priority must be an integer from -1000 to 1000.")
    when = data.get("when", "")
    if (
        not isinstance(when, str) or len(when.strip()) > 300
        or any(ord(c) < 32 or ord(c) == 127 for c in when)
        or any(marker in when for marker in ("<!--", "-->", "---"))
    ):
        raise RolesError("activation.when must be safe single-line text up to 300 characters.")

    def paths(key: str) -> tuple[str, ...]:
        items = data.get(key, [])
        if not isinstance(items, (list, tuple)):
            raise RolesError(f"activation.{key} must be a list of strings.")
        return tuple(_activation_path(item, workspace=key == "workspaces", scope=scope)
                     for item in items)

    keywords = data.get("keywords", ())
    if (not isinstance(keywords, (list, tuple)) or len(keywords) > 64
            or any(not isinstance(term, str) or not 2 <= len(term.strip()) <= 80
                   or not term.isprintable() or not any(c.isalpha() for c in term)
                   or any(marker in term for marker in ("<!--", "-->", "---"))
                   for term in keywords)):
        raise RolesError("activation.keywords requires up to 64 single-line terms of 2–80 characters.")
    trigger = data.get("workspace_trigger", False)
    workspaces = paths("workspaces")
    if type(trigger) is not bool or (trigger and not workspaces):
        raise RolesError("activation.workspace_trigger must be boolean and requires workspaces when true.")
    spec = ActivationSpec(mode, when.strip(), workspaces, paths("file_globs"), priority,
                          tuple(dict.fromkeys(k.strip() for k in keywords)), trigger)
    if mode == "explicit" and spec != ActivationSpec():
        raise RolesError("Explicit activation cannot include conditions or a nonzero priority.")
    return spec


def _activation_dict(spec: ActivationSpec) -> dict[str, Any]:
    return {
        "mode": spec.mode, "when": spec.when, "workspaces": list(spec.workspaces),
        "file_globs": list(spec.file_globs), "priority": spec.priority,
        **({"keywords": list(spec.keywords)} if spec.keywords else {}),
        **({"workspace_trigger": True} if spec.workspace_trigger else {}),
    }


def _edit_activation(
    data: dict[str, Any], scope: str, activation: ActivationSpec | dict[str, Any] | None,
) -> None:
    if activation is _UNSET:
        return
    spec = ActivationSpec() if activation is None else parse_activation(activation, scope=scope)
    if spec == ActivationSpec():
        data.pop("activation", None)
    else:
        data["activation"] = _activation_dict(spec)


def _managed_path(root: Path, target: Path) -> Path:
    """Check a managed path without redirecting reads or writes through links."""
    try:
        resolved = ensure_within_root(root, target)
        # Match ensure_within_root even when another caller just created the directory.
        expected = _normalize_windows_extended_prefix(root.resolve()) / target.relative_to(root)
    except (ValueError, OSError, RuntimeError) as exc:
        raise RolesError(f"Invalid managed path {target}: {exc}") from exc
    if resolved != expected or target.is_symlink():
        raise RolesError(f"Linked managed path is not allowed: {target}")
    return target


class _KnowledgePathError(RolesError):
    """A stable reason for path diagnostics, independent of local error messages."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def _knowledge_path(value: str, *, allow_absolute: bool = False) -> str:
    """Reject network and drive-relative forms before doing any filesystem lookup."""
    path = Path(value)
    if value.replace("\\", "/").startswith("//"):
        raise _KnowledgePathError("network", "Knowledge paths must be local filesystem paths.")
    if ":" in value[len(path.drive):]:
        raise _KnowledgePathError("outside", "Knowledge paths must be local filesystem paths.")
    if allow_absolute and path.is_absolute():
        if ".." in path.parts or "\x00" in value:
            raise _KnowledgePathError("outside", "Invalid absolute knowledge path.")
        return str(path)
    try:
        return normalize_rel_path(value)
    except PathSecurityError as exc:
        raise _KnowledgePathError("outside", f"Invalid relative knowledge path: {exc}") from exc


def _knowledge_entries(value: Any, scope: str) -> Iterator[KnowledgeSourceSpec]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise RolesError("knowledge must be a list of tables.")
    for item in value:
        data = asdict(item) if isinstance(item, KnowledgeSourceSpec) else _table(item, "knowledge")
        path = _string(data.get("path"), "knowledge.path")
        index = _optional_string(data.get("index_file"), "knowledge.index_file")
        yield KnowledgeSourceSpec(
            name=_string(data.get("name"), "knowledge.name"),
            path=_knowledge_path(path, allow_absolute=scope == "user"),
            summary=_string(data.get("summary"), "knowledge.summary"),
            index_file=_knowledge_path(index) if index else None,
        )


def _check_knowledge_path(root: Path, target: Path, *, index: bool = False) -> None:
    current = root
    try:
        # A local-looking drive letter can resolve to a UNC share.
        if root.as_posix().startswith("//") or root.resolve().as_posix().startswith("//"):
            raise _KnowledgePathError("network", "Network knowledge paths are not allowed.")
        # Inspect existing components before resolve() can follow a link or junction.
        for part in target.relative_to(root).parts:
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                break
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise _KnowledgePathError("linked", "Linked knowledge paths are not allowed.")
            if index and current == target:
                if not stat.S_ISREG(info.st_mode):
                    raise _KnowledgePathError("wrong_type", "knowledge.index_file must be a regular file.")
            elif not stat.S_ISDIR(info.st_mode):
                raise _KnowledgePathError("wrong_type", "knowledge.path must be a directory.")
            if os.name == "nt" and "~" in part:
                # resolve() expands 8.3 names. Expand only the checked component
                # under the same parent, without following a link in the suffix.
                expanded = current.with_name(current.resolve(strict=True).name)
                if not os.path.samestat(info, expanded.lstat()):
                    raise RolesError("Knowledge path changed during validation.")
                target = expanded / target.relative_to(current)
                current = expanded
    except (OSError, ValueError) as exc:
        raise RolesError(f"Invalid knowledge path: {exc}") from exc
    _managed_path(root, target)


def _knowledge_sources(
    value: Any, *, scope: str, project_root: Path,
) -> tuple[KnowledgeSourceSpec, ...]:
    sources = tuple(_knowledge_entries(value, scope))
    for source in sources:
        path = Path(source.path)
        root = Path(path.anchor) if path.is_absolute() else project_root
        directory = root / path
        _check_knowledge_path(root, directory)
        if source.index_file:
            _check_knowledge_path(directory, directory / source.index_file, index=True)
    return sources


def _definition_lock(path: Path) -> FileLock:
    lock_path = path.with_name(f".{path.name}.lock")
    return FileLock(_managed_path(path.parent, lock_path))


def resolve_managed_path(root: Path, candidate: Path) -> Path:
    return _managed_path(root, candidate)


def _read_text(path: Path, *, preserve_newlines: bool = False) -> str:
    try:
        if preserve_newlines:
            return path.read_bytes().decode("utf-8")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RolesError(f"Failed to read {path}: {exc}") from exc


def _parse_toml(text: str, source: str | Path) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RolesError(f"Invalid TOML in {source}: {exc}") from exc


def _scope_root(scope: str, project_root: Path | None, user_root: Path | None) -> Path:
    if scope == "user":
        override = os.environ.get("AGENT_WORKSHOP_USER_AGENTS_DIR", "").strip()
        if user_root is None:
            user_root = Path(override) if override else Path.home() / ".agents"
        return Path(user_root).expanduser().resolve()
    if scope == "project":
        if project_root is None:
            raise RolesError("project_root is required for project scope.")
        root = Path(project_root).expanduser().resolve()
        return _managed_path(root, root / ".agent-workshop")
    raise RolesError(f"Invalid scope {scope!r}. Expected user or project.")


def resolve_scope_root(
    scope: str, project_root: Path | None = None, user_root: Path | None = None,
) -> Path:
    return _scope_root(scope, project_root, user_root)


def _definitions(
    kind: str, project_root: Path | None, user_root: Path | None, *,
    read: Callable[[str, Path, Path], _Definition], name: str | None = None,
    scope: str | None = None, include_shadowed: bool = False,
    inspect_incomplete: bool = False,
    errors: list[dict[str, Any]] | None = None,
) -> Iterator[tuple[_Definition, bool]]:
    scopes = (scope,) if scope is not None else (
        ("project", "user") if project_root is not None else ("user",)
    )
    seen: set[str] = set()
    for scope in scopes:
        try:
            root = _scope_root(scope, project_root, user_root)
        except (RolesError, OSError) as exc:
            if not inspect_incomplete or errors is None:
                raise
            errors.append({"kind": kind, "name": "", "scope": scope, "path": "", "error": str(exc)})
            continue
        parent = root / f"{kind}s"
        try:
            _managed_path(root, parent)
            if not parent.is_dir():
                continue
            entries = (parent / name,) if name is not None else parent.iterdir()
            if errors is not None:
                entries = tuple(entries)
        except (RolesError, OSError) as exc:
            if errors is None:
                raise
            errors.append({"kind": kind, "name": "", "scope": scope, "path": str(parent), "error": str(exc)})
            continue
        for path in entries:
            manifest = path / f"{kind}.toml"
            shadowed = path.name in seen
            if shadowed and not include_shadowed:
                continue
            try:
                if inspect_incomplete:
                    # Include partial definitions, but ignore locks and unpublished scaffolds.
                    info = path.lstat()
                    if path.name.startswith(".") or stat.S_ISREG(info.st_mode):
                        continue
                    if (not stat.S_ISDIR(info.st_mode)
                            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        raise RolesError("Expected a local definition directory.")
                elif not manifest.is_file():
                    continue
                _name(path.name, f"{kind} directory name")
                _managed_path(parent, path)
                if not inspect_incomplete:
                    _managed_path(path, manifest)
                definition = read(scope, path, manifest)
            except (RolesError, OSError, UnicodeError) as exc:
                if errors is None:
                    raise
                errors.append({"kind": kind, "name": path.name, "scope": scope, "path": str(path), "error": str(exc)})
                continue
            seen.add(path.name)
            yield definition, shadowed


def _locate_definition(
    kind: str, name: str, project_root: Path | None, user_root: Path | None, scope: str | None,
) -> tuple[str, Path, Path]:
    name = _name(name, f"{kind} name")
    match = next(_definitions(
        kind, project_root, user_root, name=name, scope=scope,
        read=lambda scope, path, manifest: (scope, path, manifest),
    ), None)
    if match is None:
        location = f" in {scope} scope" if scope is not None else ""
        raise RolesError(f"Unknown {kind} {name!r}{location}.")
    return match[0]


def _read_definition(
    kind: str, name: str, project_root: Path | None, user_root: Path | None, scope: str | None = None,
) -> tuple[str, Path, dict[str, Any]]:
    scope, path, manifest = _locate_definition(kind, name, project_root, user_root, scope)
    return scope, path, _parse_toml(_read_text(manifest), manifest)


def _manifest_name(data: dict[str, Any], path: Path, kind: str) -> str:
    name = _name(data.get("name"), f"{kind} name")
    if name != path.name:
        raise RolesError(f"{kind} name {name!r} must match directory name {path.name!r}.")
    return name


def _role_spec(data: dict[str, Any], scope: str, path: Path) -> RoleSpec:
    # Anchor relative sources at the project or user root, independent of the caller's cwd.
    scope_root = path.parent.parent
    knowledge_root = scope_root.parent if scope == "project" else scope_root
    return RoleSpec(
        name=_manifest_name(data, path, "role"),
        description=_string(data.get("description"), "role description"),
        default_sandbox=_sandbox(data.get("default_sandbox"), "default_sandbox"),
        scope=scope,
        path=path,
        candidates_dir=path / "candidates",
        backend=_optional_string(data.get("backend"), "backend"),
        model=_optional_string(data.get("model"), "model"),
        effort=_optional_string(data.get("effort"), "effort"),
        allow_paths=_relative_paths(data.get("allow_paths", []), "allow_paths"),
        max_lessons=_positive_int(data.get("max_lessons", 30), "max_lessons"),
        skills=_strings(data.get("skills", ()), "skills"),
        knowledge=_knowledge_sources(data.get("knowledge", ()), scope=scope,
                                     project_root=knowledge_root),
        core_lessons_limit=data.get("core_lessons_limit", 20),
        activation=parse_activation(data.get("activation", {}), scope=scope),
    )


def _role_index(role: RoleSpec) -> dict[str, Any]:
    return {
        "name": role.name,
        "description": role.description,
        "default_sandbox": role.default_sandbox,
        "scope": role.scope,
        "path": str(role.path),
    }


def _role_settings(role: RoleSpec) -> dict[str, Any]:
    return {
        "backend": role.backend, "model": role.model, "effort": role.effort,
        "allow_paths": list(role.allow_paths), "max_lessons": role.max_lessons,
        "skills": list(role.skills), "knowledge": [asdict(source) for source in role.knowledge],
        "core_lessons_limit": role.core_lessons_limit,
        "activation": _activation_dict(role.activation),
    }


def _role_dict(role: RoleSpec) -> dict[str, Any]:
    return {
        **_role_index(role), **_role_settings(role), "candidates_dir": str(role.candidates_dir),
        "role_md": role.role_md, "playbook_md": role.playbook_md, "lessons_md": role.lessons_md,
        "lessons_hash": role.lessons_hash,
    }


def role_to_dict(role: RoleSpec) -> dict[str, Any]:
    return _role_dict(role)


def list_roles(
    *, project_root: Path | None = None, user_root: Path | None = None, include_shadowed: bool = False,
    errors: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """List role metadata, collecting definition failures when errors is provided."""
    roles = []
    for role, shadowed in _definitions(
        "role", project_root, user_root, include_shadowed=include_shadowed, errors=errors,
        read=lambda scope, path, manifest: _role_spec(_parse_toml(_read_text(manifest), manifest), scope, path),
    ):
        entry = _role_index(role)
        if include_shadowed:
            entry.update(_role_settings(role), shadowed=shadowed)
        roles.append(entry)
    return sorted(roles, key=lambda role: role["name"])


def _get_role(
    name: str, project_root: Path | None, user_root: Path | None, scope: str | None = None,
) -> RoleSpec:
    scope, path, data = _read_definition("role", name, project_root, user_root, scope)
    return _role_spec(data, scope, path)


def load_role(
    name: str, *, project_root: Path | None = None, user_root: Path | None = None,
    scope: str | None = None,
) -> RoleSpec:
    """Resolve a role and read its constitution, playbook, and lessons."""
    role = _get_role(name, project_root, user_root, scope)
    return _role_with_documents(role, {})


def _role_with_documents(role: RoleSpec, edits: dict[str, str]) -> RoleSpec:
    path = role.path

    def document(filename: str) -> str:
        target = _managed_path(path, path / filename)
        if filename in edits:
            return edits[filename]
        return _read_text(target, preserve_newlines=filename == "LESSONS.md")

    # One snapshot for both the editor and the raw-byte revision (including BOM/CRLF).
    lessons = document("LESSONS.md")
    return replace(
        role,
        candidates_dir=_managed_path(path, role.candidates_dir),
        role_md=document("ROLE.md"),
        playbook_md=document("PLAYBOOK.md"),
        lessons_md=lessons.replace("\r\n", "\n").replace("\r", "\n"),
        lessons_hash=hashlib.sha256(lessons.encode("utf-8")).hexdigest(),
    )


def build_role_context(
    name: str | RoleSpec, *, query: str = "", tags: Sequence[str] = (), topic_limit: int = 10,
    char_budget: int = 16000, project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a bounded, read-only prompt from a name or a team's loaded role snapshot."""
    from agent_workshop.roles.lessons import _lesson_body, _select_lessons, parse_lessons_document

    if type(char_budget) is not int or char_budget < 0:
        raise RolesError("char_budget must be a non-negative integer.")
    role = name if isinstance(name, RoleSpec) else load_role(
        name, project_root=project_root, user_root=user_root,
    )
    doc = parse_lessons_document(role.lessons_md)
    selected, _ = _select_lessons(doc.entries, role.core_lessons_limit, query, tags, topic_limit)
    parts = [role.role_md, role.playbook_md]
    if role.skills:
        parts.append("## Bound Skills\n\n" + "\n".join(f"- {skill}" for skill in role.skills))
    sources = []
    if role.knowledge:
        entries = []
        for source in role.knowledge:
            path = "" if Path(source.path).is_absolute() else source.path
            sources.append({**asdict(source), "path": path})
            location = "/".join(filter(None, (path, source.index_file)))
            hint = f" ({location})" if location else ""
            entries.append(f"- {source.name}{hint} — {source.summary}")
        parts.append("## Knowledge Index\n\n" + "\n".join(entries))
    prompt = "\n\n".join(part.strip() for part in parts) + "\n"
    lesson_ids = []
    if not doc.entries:
        prompt += "\n" + role.lessons_md.strip() + "\n"
    else:
        def visible(text: str) -> str:
            return re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.DOTALL).strip()

        notes = visible(doc.handwritten)
        notes = f"\n{notes}\n" if notes else ""
        # Reserve whole core lessons first, then handwritten guidance, then ranked topics.
        remaining = max(0, char_budget - len(prompt))
        blocks = []
        for entry in selected:
            block = f"\n{visible(_lesson_body(entry))}\n"
            reserve = len(notes) if entry.tier == "topic" else 0
            if len(block) + reserve <= remaining:
                lesson_ids.append(entry.lesson_id)
                blocks.append(block)
                remaining -= len(block)
        prompt += notes[:remaining] + "".join(blocks)
    return {
        "role_name": role.name, "scope": role.scope, "skills": list(role.skills),
        "knowledge_sources": sources, "lesson_ids": lesson_ids, "prompt": prompt[:char_budget],
    }


def render_role_prompt(
    name: str, *, query: str = "", tags: Sequence[str] = (), topic_limit: int = 10,
    char_budget: int = 16000, project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None,
) -> str:
    return build_role_context(
        name, query=query, tags=tags, topic_limit=topic_limit, char_budget=char_budget,
        project_root=project_root, user_root=user_root, state_dir=state_dir,
    )["prompt"]


def _state_paths(value: Any, state_dir: Path, label: str) -> tuple[str, ...]:
    paths = _relative_paths(value, label)
    for path in paths:
        if any(part.rstrip(" .").lower() == ".state.lock" for part in Path(path).parts):
            raise RolesError("The state lock is reserved.")
        _managed_path(state_dir, state_dir / path)
    return paths


def _team_action(
    name: str,
    data: dict[str, Any],
    members: tuple[str, ...],
    state_dir: Path,
    files: tuple[str, ...],
) -> TeamActionSpec:
    label = f"actions.{name}"
    owner = _name(data["owner"], f"{label}.owner") if data.get("owner") is not None else None
    steps = tuple(
        _name(step, f"{label}.steps role")
        for step in _strings(data.get("steps", []), f"{label}.steps")
    )
    if bool(owner) == bool(steps):
        raise RolesError(f"{label} must specify either an owner or non-empty steps.")
    participants = (owner,) if owner is not None else steps
    if not set(participants).issubset(members):
        raise RolesError(f"{label} must route to declared team members.")
    reads = _state_paths(data.get("reads"), state_dir, f"{label}.reads")
    writes = _state_paths(data.get("writes"), state_dir, f"{label}.writes")
    if not set(writes).issubset(files):
        raise RolesError(f"{label}.writes must be a subset of shared_state.files.")
    return TeamActionSpec(
        name=name,
        description=_string(data.get("description"), f"{label}.description"),
        owner=owner,
        steps=steps,
        reads=reads,
        writes=writes,
    )


def _team_spec(data: dict[str, Any], scope: str, path: Path) -> TeamSpec:
    kind = _team_kind(data.get("kind"))
    members = tuple(
        _name(member, "member role name") for member in _strings(data.get("members"), "members")
    )
    if not members:
        raise RolesError("members must contain at least one role name.")
    max_rounds = data.get("max_rounds", 1 if kind == "panel" else 0)
    if type(max_rounds) is not int or max_rounds not in (0, 1):
        raise RolesError("max_rounds must be 0 or 1.")
    crosscheck = data.get("conflict_crosscheck", True)
    if not isinstance(crosscheck, bool):
        raise RolesError("conflict_crosscheck must be a boolean.")
    team = TeamSpec(
        name=_manifest_name(data, path, "team"),
        description=_string(data.get("description"), "team description"),
        kind=kind,
        members=members,
        sandbox=_sandbox(data.get("sandbox", _TEAM_SANDBOXES[kind]), "sandbox"),
        max_rounds=max_rounds,
        conflict_crosscheck=crosscheck,
        scope=scope,
        path=path,
        activation=parse_activation(data.get("activation", {}), scope=scope),
    )
    if kind != "squad":
        return team

    state_dir = _managed_path(path, path / "state")
    shared = _table(data.get("shared_state"), "shared_state")
    files = _state_paths(shared.get("files"), state_dir, "shared_state.files")
    actions = {
        _name(name, "action name"): _team_action(
            name, _table(action, f"actions.{name}"), members, state_dir, files
        )
        for name, action in _table(data.get("actions", {}), "actions").items()
    }
    return replace(team, state_dir=state_dir, shared_state_files=files, actions=actions)


def _team_index(team: TeamSpec) -> dict[str, Any]:
    return {
        "name": team.name,
        "description": team.description,
        "kind": team.kind,
        "members": list(team.members),
        "scope": team.scope,
        "path": str(team.path),
    }


def _team_settings(team: TeamSpec) -> dict[str, Any]:
    return {
        "sandbox": team.sandbox, "max_rounds": team.max_rounds,
        "conflict_crosscheck": team.conflict_crosscheck,
        "activation": _activation_dict(team.activation),
        "shared_state_files": list(team.shared_state_files),
        "actions": {
            name: {"description": action.description, "owner": action.owner,
                   "steps": list(action.steps), "reads": list(action.reads),
                   "writes": list(action.writes)}
            for name, action in team.actions.items()
        },
    }


def _team_dict(team: TeamSpec) -> dict[str, Any]:
    return {
        **_team_index(team), **_team_settings(team), "team_md": team.team_md,
        "state_dir": str(team.state_dir) if team.state_dir is not None else None,
    }


def team_to_dict(team: TeamSpec) -> dict[str, Any]:
    return _team_dict(team)


def list_teams(
    *, project_root: Path | None = None, user_root: Path | None = None, include_shadowed: bool = False,
    errors: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """List team metadata, collecting definition failures when errors is provided."""
    teams = []
    for team, shadowed in _definitions(
        "team", project_root, user_root, include_shadowed=include_shadowed, errors=errors,
        read=lambda scope, path, manifest: _team_spec(_parse_toml(_read_text(manifest), manifest), scope, path),
    ):
        entry = _team_index(team)
        if include_shadowed:
            entry.update(_team_settings(team), shadowed=shadowed)
        teams.append(entry)
    return sorted(teams, key=lambda team: team["name"])


def load_team(
    name: str, *, project_root: Path | None = None, user_root: Path | None = None,
    scope: str | None = None,
) -> TeamSpec:
    """Resolve a team and read its instructions without loading member roles."""
    scope, path, data = _read_definition("team", name, project_root, user_root, scope)
    team = _team_spec(data, scope, path)
    return replace(team, team_md=_read_text(_managed_path(path, path / "TEAM.md")))


def _creation_path(
    kind: str, name: str, scope: str, project_root: Path | None, user_root: Path | None
) -> Path:
    name = _name(name, f"{kind} name")
    root = _scope_root(scope, project_root, user_root)
    return _managed_path(root, root / f"{kind}s" / name)


def _list_templates(kind: str) -> list[str]:
    root = resources.files("agent_workshop.roles").joinpath("templates", kind)
    return sorted(item.name for item in root.iterdir() if item.is_dir())


def list_role_templates() -> list[str]:
    return _list_templates("roles")


def list_team_templates() -> list[str]:
    return _list_templates("teams")


def _template_files(kind: str, name: str, filenames: Sequence[str]) -> dict[str, str]:
    template = resources.files("agent_workshop.roles").joinpath("templates", kind, name)
    try:
        return {
            filename: template.joinpath(*filename.split("/")).read_text(encoding="utf-8")
            for filename in filenames
        }
    except (OSError, UnicodeError) as exc:
        raise RolesError(f"Failed to load {kind} template {name!r}: {exc}") from exc


def _toml_text(data: dict[str, Any], section: str = "", *, array_item: bool = False) -> str:
    """Emit ordinary keys before any headers that change the current TOML table."""
    lines = []
    if section:
        lines.append(f"\n[[{section}]]\n" if array_item else f"\n[{section}]\n")
    sections = []
    arrays = []
    for key, value in data.items():
        if value is None:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            key = json.dumps(key, ensure_ascii=False)
        name = f"{section}.{key}" if section else key
        if isinstance(value, dict):
            sections.append((name, value))
        elif isinstance(value, (list, tuple)) and value and all(isinstance(v, dict) for v in value):
            arrays.append((name, value))
        else:
            encoded = json.dumps(value, ensure_ascii=False).replace(chr(127), r"\u007f")
            lines.append(f"{key} = {encoded}\n")
    for name, table in sections:
        lines.append(_toml_text(table, name))
    for name, tables in arrays:
        for table in tables:
            lines.append(_toml_text(table, name, array_item=True))
    return "".join(lines)


def _write_files(
    root: Path, files: dict[str, str], subdir: str | None = None, *,
    expected_lessons_hash: str | None = None,
) -> None:
    directory = _managed_path(root, root / subdir) if subdir is not None else None
    # Running squad actions publish under this lock, independently of definition edits.
    lock: FileLock | nullcontext = nullcontext()
    if subdir == "state" and directory is not None and directory.is_dir():
        lock = FileLock(_managed_path(root, directory / ".state.lock"))
    with lock:
        _replace_files(root, files, directory, expected_lessons_hash=expected_lessons_hash)


def _replace_files(
    root: Path, files: dict[str, str], directory: Path | None, *,
    expected_lessons_hash: str | None = None,
) -> None:
    targets = {name: _managed_path(root, root / name) for name in files}
    destinations = set(targets.values())
    previous: dict[str, bytes | None] = {}
    for name, target in targets.items():
        if (target.exists() and not target.is_file()) or any(
            parent in destinations or parent.is_file()
            for parent in target.parents if parent.is_relative_to(root)
        ):
            raise RolesError(f"Definition requires a regular file at {name}.")
        if name.startswith("state/") and target.is_file():
            continue
        previous[name] = target.read_bytes() if target.exists() else None
    if "LESSONS.md" in previous:
        from agent_workshop.roles.lessons import parse_lessons_document

        # Compare the same locked bytes used for rollback, before replacing any file.
        original = previous["LESSONS.md"]
        if expected_lessons_hash is not None and (
            original is None or hashlib.sha256(original).hexdigest() != expected_lessons_hash
        ):
            raise LessonConflictError("LESSONS.md has changed. Reload and merge the draft.")
        # Validate both sides under the definition lock, including forced replacement.
        if original:
            try:
                parse_lessons_document(original.decode("utf-8"))
            except UnicodeError as exc:
                raise RolesError("Invalid UTF-8 in LESSONS.md.") from exc
        parse_lessons_document(files["LESSONS.md"])
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        for name in previous:
            atomic_write_text(targets[name], files[name])
            written.append(name)
    except (OSError, UnicodeError):
        for name in reversed(written):
            original = previous[name]
            if original is None:
                targets[name].unlink()
            else:
                # Restore the exact bytes even when force-replacing a damaged definition.
                atomic_write_text(targets[name], original.decode("latin-1"), encoding="latin-1")
        raise


def _scaffold(
    path: Path, files: dict[str, str], *, subdir: str | None = None, force: bool
) -> None:
    with _definition_lock(path):
        if path.exists():
            if not force or not path.is_dir():
                raise RolesError(f"Definition already exists: {path}")
            _write_files(path, files, subdir)
            return

        # Publish a complete definition so concurrent discovery never sees a partial scaffold.
        with TemporaryDirectory(prefix=".scaffold-", dir=path.parent) as temporary:
            staged = Path(temporary) / path.name
            _write_files(staged, files, subdir)
            staged.rename(path)


def _role_edits(
    data: dict[str, Any], *, scope: str, description: str | None = None,
    default_sandbox: str | None = None,
    backend: str | None = _UNSET, model: str | None = _UNSET, effort: str | None = _UNSET,
    allow_paths: Sequence[str] | None = None, max_lessons: int | None = None,
    role_md: str | None = None, playbook_md: str | None = None, lessons_md: str | None = None,
    skills: Sequence[str] | None = None,
    knowledge: Sequence[KnowledgeSourceSpec | dict[str, Any]] | None = None,
    core_lessons_limit: int = _UNSET,
    activation: ActivationSpec | dict[str, Any] | None = _UNSET,
) -> dict[str, str]:
    _edit_activation(data, scope, activation)
    updates = dict(description=description, default_sandbox=default_sandbox, max_lessons=max_lessons)
    data.update((k, v) for k, v in updates.items() if v is not None)
    if allow_paths is not None:
        data["allow_paths"] = list(_strings(allow_paths, "allow_paths"))
    if skills is not None:
        data["skills"] = list(_strings(skills, "skills"))
    if knowledge is not None:
        data["knowledge"] = [asdict(source) for source in _knowledge_entries(knowledge, scope)]
    if core_lessons_limit is not _UNSET:
        data["core_lessons_limit"] = _positive_int(core_lessons_limit, "core_lessons_limit")
    for key, value in dict(backend=backend, model=model, effort=effort).items():
        if value is None:
            data.pop(key, None)
        elif value is not _UNSET:
            data[key] = value
    docs = {"ROLE.md": role_md, "PLAYBOOK.md": playbook_md, "LESSONS.md": lessons_md}
    return {k: v for k, v in docs.items() if v is not None}


def check_role_content(value: Any, patterns: Sequence[str]) -> None:
    """Check decoded text, including nested metadata, before CLI or MCP output."""
    from agent_workshop.roles.evolution import require_clean_text

    if isinstance(value, str):
        require_clean_text(value, "role content", patterns)
    elif isinstance(value, (list, tuple, dict)):
        # Team action names are user-defined keys.
        if isinstance(value, dict) and isinstance(value.get("actions"), dict):
            check_role_content(tuple(value["actions"]), patterns)
        items = value.values() if isinstance(value, dict) else value
        for item in items:
            check_role_content(item, patterns)


def check_session_activation(
    patterns: Sequence[str], *, target_type: str, name: str, client_id: str, session_handle: str,
    project_root: Path, user_root: Path | None, state_dir: Path,
    query: str = "", tags: Sequence[str] = (),
) -> None:
    """Check the live context before activate_session replaces the saved reference."""
    roots = {"project_root": project_root, "user_root": user_root}
    project = str(project_root.expanduser().resolve())
    check_role_content((client_id, session_handle, name, project), patterns)
    members: Sequence[str] = (name,)
    if target_type == "team":
        team = load_team(name, **roots)
        check_role_content((team.team_md, team.members), patterns)
        members = team.members
    for member in members:
        context = build_role_context(member, query=query, tags=tags, state_dir=state_dir, **roots)
        check_role_content(context, patterns)


def _scan_edits(
    files: dict[str, str], extra_patterns: Sequence[str], metadata: dict[str, Any],
) -> None:
    from agent_workshop.roles.evolution import require_clean_text

    for name, text in files.items():
        require_clean_text(text, name, extra_patterns)
    # TOML escaping and quoting can hide an anchored match in a decoded field.
    check_role_content(metadata, extra_patterns)


def create_role(
    name: str,
    *,
    scope: str = "project",
    project_root: Path | None = None,
    user_root: Path | None = None,
    description: str | None = None,
    sandbox: str = "read-only",
    from_template: str = "blank-role",
    force: bool = False,
    extra_patterns: Sequence[str] | None = None,
    **edits: Any,
) -> dict[str, Any]:
    """Scaffold a role from a bundled template and return its index entry."""
    path = _creation_path("role", name, scope, project_root, user_root)
    template = _name(from_template, "template name")
    files = _template_files(
        "roles", template, ("role.toml", "ROLE.md", "PLAYBOOK.md", "LESSONS.md")
    )
    data = _parse_toml(files.pop("role.toml"), template)
    data.update(name=name, default_sandbox=sandbox)
    files.update(_role_edits(data, scope=scope, description=description, **edits))
    files["role.toml"] = _toml_text(data)
    _scan_edits(files, extra_patterns or (), data)
    role = _role_spec(_parse_toml(files["role.toml"], path / "role.toml"), scope, path)
    _scaffold(path, files, subdir="candidates", force=force)
    return _role_index(role)


def _team_edits(
    data: dict[str, Any], *, scope: str, kind: str | None = None, description: str | None = None,
    members: Sequence[str] | None = None, sandbox: str | None = None,
    max_rounds: int | None = None, conflict_crosscheck: bool | None = None,
    team_md: str | None = None, shared_state_files: Sequence[str] | None = None,
    actions: dict[str, Any] | None = None,
    activation: ActivationSpec | dict[str, Any] | None = _UNSET,
) -> dict[str, str]:
    _edit_activation(data, scope, activation)
    updates = dict(kind=kind, description=description, sandbox=sandbox,
                   max_rounds=max_rounds, conflict_crosscheck=conflict_crosscheck)
    data.update((k, v) for k, v in updates.items() if v is not None)
    if members is not None:
        data["members"] = list(_strings(members, "members"))
    if data.get("kind") == "squad":
        shared = _table(data.setdefault("shared_state", {"files": []}), "shared_state")
        if shared_state_files is not None:
            shared["files"] = list(_strings(shared_state_files, "shared_state.files"))
        if actions is not None:
            data["actions"] = actions
    else:
        data.pop("shared_state", None)
        data.pop("actions", None)
    return {"TEAM.md": team_md} if team_md is not None else {}


def _state_placeholders(team: TeamSpec) -> dict[str, str]:
    return {f"state/{name}": "" for name in team.shared_state_files}


def create_team(
    name: str,
    *,
    kind: str = "panel",
    members: Sequence[str] = (),
    scope: str = "project",
    project_root: Path | None = None,
    user_root: Path | None = None,
    description: str | None = None,
    from_template: str | None = None,
    force: bool = False,
    extra_patterns: Sequence[str] | None = None,
    **edits: Any,
) -> dict[str, Any]:
    """Scaffold a team, inheriting the template's kind and members when selected."""
    path = _creation_path("team", name, scope, project_root, user_root)
    kind = _team_kind(kind)
    if from_template is None:
        data: dict[str, Any] = {"kind": kind, "members": [], "description": f"Team {name}."}
        files = {"TEAM.md": "# Team\n"}
        if kind == "squad":
            data["shared_state"] = {"files": []}
    else:
        template = _name(from_template, "template name")
        files = _template_files("teams", template, ("team.toml", "TEAM.md"))
        data = _parse_toml(files.pop("team.toml"), template)
        template_kind = data.get("kind")
        if kind != "panel" and kind != template_kind:
            raise RolesError(f"Team template {template!r} is for kind {template_kind!r}.")

    data["name"] = name
    if member_names := _strings(members, "members"):
        data["members"] = list(member_names)
    template_state = set(data.get("shared_state", {}).get("files", []))
    files.update(_team_edits(data, scope=scope, description=description, **edits))
    files["team.toml"] = _toml_text(data)
    team = _team_spec(data, scope, path)
    _parse_toml(files["team.toml"], "team.toml")
    files.update(_state_placeholders(team))
    if from_template is not None:
        existing = [f"state/{p}" for p in team.shared_state_files if p in template_state]
        files.update(_template_files("teams", from_template, existing))
    _scan_edits(files, extra_patterns or (), data)
    _scaffold(path, files, subdir="state" if team.state_dir is not None else None, force=force)
    return _team_index(team)


def update_role(
    name: str, *, scope: str | None = None, project_root: Path | None = None,
    user_root: Path | None = None, description: str | None = None,
    default_sandbox: str | None = None, backend: str | None = _UNSET,
    model: str | None = _UNSET, effort: str | None = _UNSET,
    allow_paths: Sequence[str] | None = None, max_lessons: int | None = None,
    role_md: str | None = None, playbook_md: str | None = None, lessons_md: str | None = None,
    skills: Sequence[str] | None = None,
    knowledge: Sequence[KnowledgeSourceSpec | dict[str, Any]] | None = None,
    core_lessons_limit: int = _UNSET,
    activation: ActivationSpec | dict[str, Any] | None = _UNSET,
    extra_patterns: Sequence[str] = (),
    expected_lessons_hash: str | None = None,
) -> dict[str, Any]:
    """Replace an edited lessons document only against its original on-disk revision."""
    if expected_lessons_hash is not None:
        if lessons_md is None:
            raise RolesError("expected_lessons_hash requires lessons_md.")
        if (not isinstance(expected_lessons_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_lessons_hash)):
            raise RolesError("Invalid expected_lessons_hash.")
    scope, path, manifest = _locate_definition("role", name, project_root, user_root, scope)
    with _definition_lock(path):
        _creation_path("role", name, scope, project_root, user_root)
        if lessons_md is not None and expected_lessons_hash is None:
            # Older clients can echo the displayed text, but cannot replace a newer file.
            current = _read_text(_managed_path(path, path / "LESSONS.md"))
            if lessons_md.replace("\r\n", "\n").replace("\r", "\n") != current:
                raise RolesError("Editing LESSONS.md requires expected_lessons_hash. Reload Studio.")
            lessons_md = None
        data = _parse_toml(_read_text(_managed_path(path, manifest)), manifest)
        files = _role_edits(
            data, scope=scope, description=description, default_sandbox=default_sandbox,
            backend=backend, model=model, effort=effort, allow_paths=allow_paths,
            max_lessons=max_lessons, role_md=role_md, playbook_md=playbook_md, lessons_md=lessons_md,
            skills=skills, knowledge=knowledge, core_lessons_limit=core_lessons_limit,
            activation=activation,
        )
        files["role.toml"] = _toml_text(data)
        role = _role_spec(_parse_toml(files["role.toml"], manifest), scope, path)
        role = _role_with_documents(role, files)
        _scan_edits({
            "role.toml": files["role.toml"],
            "ROLE.md": role.role_md,
            "PLAYBOOK.md": role.playbook_md,
            "LESSONS.md": role.lessons_md,
        }, extra_patterns, data)
        check_role_content(role.lessons_hash, extra_patterns)
        _write_files(path, files, expected_lessons_hash=expected_lessons_hash)
        return _role_dict(role)


def update_team(
    name: str, *, scope: str | None = None, project_root: Path | None = None,
    user_root: Path | None = None, kind: str | None = None, description: str | None = None,
    members: Sequence[str] | None = None, sandbox: str | None = None,
    max_rounds: int | None = None, conflict_crosscheck: bool | None = None,
    team_md: str | None = None, shared_state_files: Sequence[str] | None = None,
    actions: dict[str, Any] | None = None,
    activation: ActivationSpec | dict[str, Any] | None = _UNSET,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    scope, path, manifest = _locate_definition("team", name, project_root, user_root, scope)
    with _definition_lock(path):
        _creation_path("team", name, scope, project_root, user_root)
        data = _parse_toml(_read_text(_managed_path(path, manifest)), manifest)
        files = _team_edits(
            data, scope=scope, kind=kind, description=description, members=members, sandbox=sandbox,
            max_rounds=max_rounds, conflict_crosscheck=conflict_crosscheck, team_md=team_md,
            shared_state_files=shared_state_files, actions=actions, activation=activation,
        )
        rendered = _toml_text(data)
        if team_md is None:
            team_md = _read_text(_managed_path(path, path / "TEAM.md"))
        _scan_edits({"team.toml": rendered, "TEAM.md": team_md}, extra_patterns, data)
        team = _team_spec(data, scope, path)
        _parse_toml(rendered, manifest)
        files.update(_state_placeholders(team))
        files["team.toml"] = rendered
        _write_files(path, files, "state" if team.state_dir is not None else None)
        return _team_dict(replace(team, team_md=team_md))


def _delete_definition(
    kind: str, name: str, scope: str, project_root: Path | None, user_root: Path | None,
) -> dict[str, Any]:
    path = _creation_path(kind, name, scope, project_root, user_root)
    with _definition_lock(path):
        _creation_path(kind, name, scope, project_root, user_root)
        manifest = _managed_path(path, path / f"{kind}.toml")
        if not path.is_dir() or not manifest.is_file():
            raise RolesError(f"Unknown {kind} {name!r} in {scope} scope.")

        def verify_tree(directory: Path) -> None:
            for entry in directory.iterdir():
                _managed_path(path, entry)
                if entry.is_dir():
                    verify_tree(entry)

        verify_tree(path)
        shutil.rmtree(path)
    return {"deleted": True, "name": name, "scope": scope, "path": str(path)}


def delete_role(
    name: str, *, scope: str, project_root: Path | None = None, user_root: Path | None = None,
) -> dict[str, Any]:
    return _delete_definition("role", name, scope, project_root, user_root)


def delete_team(
    name: str, *, scope: str, project_root: Path | None = None, user_root: Path | None = None,
) -> dict[str, Any]:
    return _delete_definition("team", name, scope, project_root, user_root)
