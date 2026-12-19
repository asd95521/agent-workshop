"""On-demand, read-only diagnostics. Never return local paths or exception text."""

from __future__ import annotations

import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import RolesError
from .lessons import parse_lessons_document
from .registry import (
    RoleSpec, TeamSpec, _check_knowledge_path, _definitions, _knowledge_entries,
    _KnowledgePathError, _knowledge_path, _managed_path, _optional_string, _parse_toml, _role_spec, _team_spec,
    check_role_content, is_valid_definition_name,
)


@dataclass
class DefinitionHealth:
    kind: str
    scope: str
    name: str
    checks: list[dict[str, Any]] = field(default_factory=list)
    spec: RoleSpec | TeamSpec | None = field(default=None, repr=False)
    shadowed: bool = False

    def add(self, check: str, status: str, **details: Any) -> None:
        self.checks.append({"check": check, "status": status, **details})

    @property
    def usable(self) -> bool:
        # Missing reference materials are allowed by the ordinary registry loader.
        return self.spec is not None and all(
            c["status"] == "ok" or (
                c["check"] in ("knowledge", "index") and c["status"] in ("missing", "denied", "not_checked")
            ) for c in self.checks
        )


def _safe_label(name: str, patterns: Sequence[str]) -> str:
    if is_valid_definition_name(name):
        try:
            check_role_content(name, patterns)
            return name
        except RolesError:
            pass
    return ""


def _status(exc: Exception) -> str:
    if isinstance(exc, _KnowledgePathError):
        return exc.status
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, FileNotFoundError):
        return "missing"
    if isinstance(exc, (NotADirectoryError, IsADirectoryError)):
        return "wrong_type"
    if isinstance(exc, OSError):
        return "unreadable"
    if isinstance(exc.__cause__, Exception):
        return _status(exc.__cause__)
    return "invalid"


def _document(path: Path, patterns: Sequence[str]) -> tuple[str, str]:
    try:
        info = path.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return "linked", ""
        if not stat.S_ISREG(info.st_mode):
            return "wrong_type", ""
        if info.st_nlink > 1:
            return "linked", ""
        text = _managed_path(path.parent, path).read_text(encoding="utf-8")
        try:
            check_role_content(text, patterns)
        except RolesError:
            return "blocked", ""
        if path.name == "LESSONS.md":
            parse_lessons_document(text)
        return "ok", text
    except (RolesError, OSError, ValueError, RecursionError) as exc:
        return _status(exc), ""


def _knowledge(item: DefinitionHealth, sources: Any, base: Path) -> None:
    if not isinstance(sources, list):
        item.add("knowledge", "invalid")
        return
    for position, raw in enumerate(sources, 1):
        try:
            # Diagnose an invalid index separately from the directory it belongs to.
            source_data = dict(raw) if isinstance(raw, dict) else raw
            index_file = source_data.pop("index_file", None) if isinstance(source_data, dict) else None
            source = next(_knowledge_entries([source_data], item.scope))
            path = Path(source.path)
            root = Path(path.anchor) if path.is_absolute() else base
            directory = root / path
            _check_knowledge_path(root, directory)
            directory.stat()  # A missing suffix is deliberately valid during ordinary loading.
        except (RolesError, OSError, ValueError) as exc:
            item.add("knowledge", _status(exc), position=position)
            if isinstance(raw, dict) and raw.get("index_file"):
                item.add("index", "not_checked", position=position)
            continue
        item.add("knowledge", "ok", position=position)
        try:
            declared = _optional_string(index_file, "knowledge.index_file")
            if not declared:
                continue
            index = directory / _knowledge_path(declared)
            _check_knowledge_path(directory, index, index=True)
            with index.open("rb"):
                pass  # Prove read access without consuming or returning any contents.
        except (RolesError, OSError, ValueError) as exc:
            item.add("index", _status(exc), position=position)
        else:
            item.add("index", "ok", position=position)


def _inspect(kind: str, scope: str, path: Path, manifest: Path, patterns: Sequence[str]) -> DefinitionHealth:
    item = DefinitionHealth(kind, scope, _safe_label(path.name, patterns))
    status, text = _document(manifest, patterns)
    if not item.name:
        status = "blocked"
    if status == "ok":
        try:
            data = _parse_toml(text, manifest)
            try:
                check_role_content(data, patterns)  # Also check decoded TOML escape sequences.
            except RolesError:
                status = "blocked"
            else:
                if kind == "role":
                    sources = data.pop("knowledge", [])
                    item.spec = _role_spec(data, scope, path)
                    base = path.parent.parent
                    _knowledge(item, sources, base.parent if scope == "project" else base)
                else:
                    item.spec = _team_spec(data, scope, path)
        except (RolesError, OSError, ValueError, RecursionError) as exc:
            status = _status(exc)
    item.checks.insert(0, {"check": "manifest", "status": status})
    files = ("ROLE.md", "PLAYBOOK.md", "LESSONS.md") if kind == "role" else ("TEAM.md",)
    for filename in files:
        item.add(filename, _document(path / filename, patterns)[0])
    return item


def inspect_definitions(
    *, project_root: Path | None, user_root: Path, extra_patterns: Sequence[str] = (),
) -> list[DefinitionHealth]:
    """Keep invalid and shadowed rows. Resolve member references in project-first order."""
    items: list[DefinitionHealth] = []
    visible: dict[tuple[str, str], DefinitionHealth] = {}
    for kind in ("role", "team"):
        errors: list[dict[str, Any]] = []
        for item, _ in _definitions(
            kind, project_root, user_root, include_shadowed=True, inspect_incomplete=True, errors=errors,
            read=lambda scope, path, manifest: _inspect(kind, scope, path, manifest, extra_patterns),
        ):
            items.append(item)
        for error in errors:
            item = DefinitionHealth(kind, error["scope"], _safe_label(error["name"], extra_patterns))
            item.add("manifest", "invalid")
            items.append(item)

    items.sort(key=lambda item: (item.kind, item.name, item.scope))
    for item in items:
        if not item.name or item.checks[0]["status"] == "missing":
            continue
        key = (item.kind, item.name)
        if key in visible:
            item.shadowed = True
        else:
            visible[key] = item
    for item in items:
        if isinstance(item.spec, TeamSpec):
            for member in item.spec.members:
                role = visible.get(("role", member))
                status = "missing" if role is None else ("ok" if role.usable else "invalid")
                item.add("member", status, name=_safe_label(member, extra_patterns),
                         scope=role.scope if role else None)
    return items
