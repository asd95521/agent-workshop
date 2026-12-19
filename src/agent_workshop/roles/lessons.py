"""Versioned Markdown lessons, role recall and guarded lesson edits."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote

from agent_workshop.core.config import ConfigError, load_config
from agent_workshop.core.locking import FileLock, atomic_write_text
from agent_workshop.roles import RolesError
from agent_workshop.roles.registry import (
    RoleSpec,
    _definition_lock,
    _get_role,
    _managed_path,
    _positive_int,
    _read_text,
    _string,
    _strings,
    load_role,
)

_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_NAMESPACE = re.compile(r"<!--[ \t]*agent-workshop:lessons\b")
_MARKER = re.compile(r"<!--[ \t]*agent-workshop:lessons:v1:(start|end)(?:[ \t]+([^<>]*?))?[ \t]*-->")
_FIELD = re.compile(r"^(?:[-*+]\s+)?(?:\*\*)?(Trigger|Rule|Reason)(?:\*\*)?:\s*(.*)$")
_ID = re.compile(r"L[0-9]+")
_HASH = re.compile(r"[0-9a-f]{64}")
_SNAPSHOT_ID = re.compile(r"snap-[0-9]{8}T[0-9]{6}Z-[0-9]{6}[0-9a-f]{16}")
_SNAPSHOT_HEADER = "<!-- agent-workshop:lesson-snapshot:v1 "


@dataclass(frozen=True)
class LessonEntry:
    lesson_id: str
    tier: Literal["core", "topic"]
    trigger: str
    rule: str
    reason: str
    tags: tuple[str, ...] = ()
    created_at: str = ""
    scope: str = "general"
    status: Literal["active", "retired"] = "active"


@dataclass(frozen=True)
class _Block:
    entry: LessonEntry
    raw: str


@dataclass
class LessonsDocument:
    entries: list[LessonEntry] = field(default_factory=list)
    # The original blocks anchor edits, even when an adjacent entry is removed.
    _parts: list[str | _Block] = field(default_factory=list, repr=False)

    @property
    def handwritten(self) -> str:
        return "".join(part for part in self._parts if isinstance(part, str))


def _markdown_lines(text: str) -> Iterator[tuple[str, bool]]:
    """Yield original lines and whether they belong to a fenced code example."""
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            yield line, True
        elif marker and (marker[1].startswith("~") or "`" not in marker[2]):
            fence = marker[1]
            yield line, True
        else:
            yield line, False


def _metadata(header: str) -> dict[str, str]:
    meta = {}
    for token in header.split():
        key, sep, value = token.partition("=")
        if not sep or not key or key in meta:
            raise RolesError("Invalid or duplicate lesson metadata.")
        meta[key] = value
    if not _ID.fullmatch(meta.get("id", "")) or meta.get("tier") not in ("core", "topic"):
        raise RolesError("Invalid lesson id or tier.")
    if meta.get("status", "active") not in ("active", "retired") or not meta.get("scope", "general"):
        raise RolesError("Invalid lesson status or scope.")
    return meta


def _parse_entry(meta: dict[str, str], body: str) -> LessonEntry:
    fields: dict[str, list[str]] = {}
    current = None
    for line, fenced in _markdown_lines(body):
        match = None if fenced else _FIELD.match(line.strip())
        if match:
            if match[1] in fields:
                raise RolesError(f"Duplicate lesson field: {match[1]}.")
            current = fields[match[1]] = [match[2]]
        elif current is not None:
            current.append(line.rstrip("\r\n"))
    values = {key: "\n".join(lines).strip() for key, lines in fields.items()}
    if not all(values.get(key) for key in ("Trigger", "Rule", "Reason")):
        raise RolesError("A lesson requires Trigger, Rule and Reason.")
    return LessonEntry(
        lesson_id=meta["id"], tier=meta["tier"], trigger=values["Trigger"],
        rule=values["Rule"], reason=values["Reason"],
        tags=tuple(unquote(tag) for tag in meta.get("tags", "").split(",") if tag),
        created_at=unquote(meta.get("created", "")), scope=unquote(meta.get("scope", "general")),
        status=meta.get("status", "active"),
    )


def parse_lessons_document(text: str) -> LessonsDocument:
    """Recognize only complete v1 blocks and keep all other text in its original position."""
    doc = LessonsDocument()
    seen = set()
    meta = None
    last = 0
    offset = 1 if text.startswith("\ufeff") else 0
    for line, fenced in _markdown_lines(text[offset:]):
        start = offset
        offset += len(line)
        if fenced or not _NAMESPACE.search(line):
            continue
        marker = _MARKER.fullmatch(line.strip())
        if not marker:
            raise RolesError("Malformed or unsupported lesson marker. Expected v1.")
        if marker[1] == "start":
            if meta is not None:
                raise RolesError("Nested lesson blocks are not allowed.")
            meta = _metadata(marker[2] or "")
            if meta["id"] in seen:
                raise RolesError(f"Duplicate lesson id: {meta['id']}.")
            seen.add(meta["id"])
            doc._parts.append(text[last:start])
            block_start, body_start = start, offset
        else:
            if meta is None or marker[2]:
                raise RolesError("Unexpected lesson end marker.")
            entry = _parse_entry(meta, text[body_start:start])
            doc.entries.append(entry)
            doc._parts.append(_Block(entry, text[block_start:offset]))
            meta = None
            last = offset
    if meta is not None:
        raise RolesError("Unclosed lesson block.")
    doc._parts.append(text[last:])
    return doc


def _lesson_body(entry: LessonEntry) -> str:
    return (
        f"### {entry.lesson_id}\n- **Trigger**: {entry.trigger}\n"
        f"- **Rule**: {entry.rule}\n- **Reason**: {entry.reason}"
    )


def _serialize_entry(entry: LessonEntry) -> str:
    tags = ",".join(quote(tag, safe="") for tag in entry.tags)
    return (
        f"<!-- agent-workshop:lessons:v1:start id={entry.lesson_id} tier={entry.tier} "
        f"status={entry.status} scope={quote(entry.scope)} created={quote(entry.created_at, safe=':')} "
        f"tags={tags} -->\n{_lesson_body(entry)}\n<!-- agent-workshop:lessons:v1:end -->\n"
    )


def serialize_lessons_document(doc: LessonsDocument) -> str:
    """Reuse unchanged blocks verbatim. New IDs follow the original document."""
    remaining = {entry.lesson_id: entry for entry in doc.entries}
    if len(remaining) != len(doc.entries):
        raise RolesError("Duplicate lesson id.")
    parts = []
    for part in doc._parts:
        if isinstance(part, str):
            parts.append(part)
        elif (entry := remaining.pop(part.entry.lesson_id, None)) is not None:
            parts.append(part.raw if part.entry == entry else _serialize_entry(entry))
    text = "".join(parts)
    if remaining:
        if text and not text.endswith(("\r", "\n")):
            text += "\n"
        text += "".join(_serialize_entry(entry) for entry in remaining.values())
    # Reject injected markers, ambiguous fields or additions swallowed by an open fence.
    if parse_lessons_document(text).entries != doc.entries:
        raise RolesError("Lesson edits did not round-trip.")
    return text


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _source(role: RoleSpec) -> tuple[Path, str]:
    # load_role normalizes newlines. Edits and hashes must use the original bytes.
    path = _managed_path(role.path, role.path / "LESSONS.md")
    return path, _read_text(path, preserve_newlines=True)


def _state_location(role: RoleSpec, state_dir: Path | None) -> tuple[Path, Path]:
    if state_dir is None:
        project = role.path.parents[2] if role.scope == "project" else None
        try:
            state_dir = load_config(project_root=project).state_dir
        except ConfigError as exc:
            raise RolesError("Cannot resolve the role state directory.") from exc
    root = Path(state_dir).expanduser()
    identity = f"{role.scope}:{os.path.normcase(str(role.path.resolve()))}"
    return root, root / "roles" / _sha256(identity)[:24]


@contextmanager
def _locked_state_file(role: RoleSpec, state_dir: Path | None, name: str) -> Iterator[Path]:
    root, directory = _state_location(role, state_dir)
    # On Windows resolving a path during its first creation can change the drive prefix.
    # Establish and check each directory before descending. Resolve the data under lock.
    root.mkdir(parents=True, exist_ok=True)
    for folder in (directory.parent, directory):
        folder.mkdir(exist_ok=True)
        _managed_path(root, folder)
    lock = directory / f"{name}.lock"
    if lock.exists() or lock.is_symlink():
        _managed_path(root, lock)
    with FileLock(lock):
        yield _managed_path(root, directory / f"{name}.json")


def _counters(path: Path) -> dict[str, int]:
    try:
        data = json.loads(_read_text(path))
    except ValueError as exc:
        raise RolesError(f"Invalid state in {path.name}.") from exc
    if not isinstance(data, dict) or any(type(n) is not int or n < 0 for n in data.values()):
        raise RolesError(f"Invalid counters in {path.name}.")
    return data


def _high_water(path: Path) -> int:
    previous = _counters(path).get("high_water") if path.exists() else 0
    if previous is None:
        raise RolesError("Missing high water mark in lesson_seq.json.")
    return previous


def _highest_id(entries: Sequence[LessonEntry]) -> int:
    return max((int(entry.lesson_id[1:]) for entry in entries), default=0)


def _preserve_high_water(
    role: RoleSpec, state_dir: Path | None, entries: Sequence[LessonEntry],
) -> None:
    """An imported ID may not have been allocated by this state directory."""
    highest = _highest_id(entries)
    with _locked_state_file(role, state_dir, "lesson_seq") as path:
        if highest > _high_water(path):
            atomic_write_text(path, json.dumps({"high_water": highest}) + "\n")


@contextmanager
def _reserve_lesson_id(
    role: RoleSpec, state_dir: Path | None, entries: Sequence[LessonEntry] | None = None,
) -> Iterator[str]:
    """Keep the sequence locked until the caller validates the fully serialized edit."""
    with _locked_state_file(role, state_dir, "lesson_seq") as path:
        if entries is None:
            entries = parse_lessons_document(_source(role)[1]).entries
        number = max(_high_water(path), _highest_id(entries)) + 1
        yield f"L{number:03d}"
        atomic_write_text(path, json.dumps({"high_water": number}) + "\n")


def _allocate_lesson_id(role: RoleSpec, *, state_dir: Path | None = None) -> str:
    """Reserve an ID independently of the definition lock and any document rollback."""
    with _reserve_lesson_id(role, state_dir) as lesson_id:
        return lesson_id


def _record_hits(role: RoleSpec, state_dir: Path | None, entries: Sequence[LessonEntry]) -> None:
    if not entries:
        return
    with _locked_state_file(role, state_dir, "lesson_hits") as path:
        hits = _counters(path) if path.exists() else {}
        for entry in entries:
            hits[entry.lesson_id] = hits.get(entry.lesson_id, 0) + 1
        atomic_write_text(path, json.dumps(hits, sort_keys=True) + "\n")


def _select_lessons(
    entries: Sequence[LessonEntry], core_limit: int, query: str, tags: Sequence[str], topic_limit: int,
    *, excluded: dict[str, str] | None = None,
) -> tuple[list[LessonEntry], bool]:
    if type(topic_limit) is not int or topic_limit < 0:
        raise RolesError("topic_limit must be a non-negative integer.")
    if not isinstance(query, str):
        raise RolesError("query must be a string.")
    wanted = {tag.strip().casefold() for tag in _strings(tags, "tags") if tag.strip()}
    query = query.casefold()
    terms = set(re.findall(r"\w+", query))
    core = []
    topics = []
    for entry in entries:
        if entry.status != "active":
            if excluded is not None:
                excluded[entry.lesson_id] = "retired"
            continue
        if entry.tier == "core":
            core.append(entry)
            continue
        if excluded is not None:
            excluded[entry.lesson_id] = "no_match"
        if (topic_limit or excluded is not None) and (wanted or terms):
            labels = {tag.casefold() for tag in entry.tags}
            text = " ".join((entry.trigger, entry.rule, entry.reason, *entry.tags)).casefold()
            # A tag can occur inside a longer query without whitespace boundaries.
            score = (len(wanted & labels), sum(tag in query for tag in labels),
                     sum(term in text for term in terms))
            if any(score):
                topics.append((score, entry))
    # An explicit tag match outranks free text. Ties keep document order.
    topics.sort(key=lambda pair: pair[0], reverse=True)
    selected = core[:core_limit] + [entry for _, entry in topics[:topic_limit]]
    if excluded is not None:
        for entry in core[core_limit:]:
            excluded[entry.lesson_id] = "core_limit"
        for _, entry in topics[topic_limit:]:
            excluded[entry.lesson_id] = "topic_limit"
        for entry in selected:
            excluded.pop(entry.lesson_id, None)
    return selected, len(core) > core_limit


def _entry_dict(entry: LessonEntry) -> dict[str, Any]:
    return {**asdict(entry), "tags": list(entry.tags)}


def recall_lessons(
    role_name: str, *, query: str = "", tags: Sequence[str] = (), topic_limit: int = 10,
    record_hits: bool = False, project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Read a single definition snapshot. Only explicit hit recording touches state."""
    if type(record_hits) is not bool:
        raise RolesError("record_hits must be a boolean.")
    role = load_role(role_name, project_root=project_root, user_root=user_root)
    doc = parse_lessons_document(role.lessons_md)
    entries, truncated = _select_lessons(
        doc.entries, role.core_lessons_limit, query, tags, topic_limit,
    )
    if record_hits:
        _record_hits(role, state_dir, entries)
    return {
        "role_name": role.name, "scope": role.scope, "entries": [_entry_dict(e) for e in entries],
        "core_truncated": truncated, "over_core_limit": truncated,
    }


def list_lessons(
    role_name: str, *, include_retired: bool = False, project_root: Path | None = None,
    user_root: Path | None = None, state_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """List structured lessons in document order, independent of recall limits."""
    if type(include_retired) is not bool:
        raise RolesError("include_retired must be a boolean.")
    role = load_role(role_name, project_root=project_root, user_root=user_root)
    entries = parse_lessons_document(role.lessons_md).entries
    return [_entry_dict(e) for e in entries if include_retired or e.status == "active"]


def _scan(text: str, source: str, patterns: Sequence[str]) -> None:
    # evolution also imports the lesson parser.
    from agent_workshop.roles.evolution import require_clean_text

    require_clean_text(text, source, patterns)


def _scan_metadata(entry: LessonEntry, patterns: Sequence[str]) -> None:
    # Markdown percent-encodes these fields. New patterns must also apply to old records.
    for value in (*entry.tags, entry.scope, entry.created_at):
        _scan(value, "lesson metadata", patterns)


def _guarded_document(text: str, patterns: Sequence[str]) -> LessonsDocument:
    _scan(text, "LESSONS.md", patterns)
    doc = parse_lessons_document(text)
    for entry in doc.entries:
        _scan_metadata(entry, patterns)
    return doc


def _checked_entry(entry: LessonEntry, patterns: Sequence[str]) -> LessonEntry:
    if entry.tier not in ("core", "topic") or entry.status not in ("active", "retired"):
        raise RolesError("Invalid lesson tier or status.")
    if not isinstance(entry.created_at, str):
        raise RolesError("Invalid lesson creation time.")
    fields = {}
    for name in ("trigger", "rule", "reason"):
        value = _string(getattr(entry, name), name)
        fields[name] = value.replace("\r\n", "\n").replace("\r", "\n")
        _scan(fields[name], name, patterns)
    tags = tuple(_string(tag, "tag") for tag in _strings(entry.tags, "tags"))
    entry = replace(entry, tags=tags, scope=_string(entry.scope, "scope"), **fields)
    _scan_metadata(entry, patterns)
    return entry


def _content_hash(entry: LessonEntry) -> str:
    # The service assigns the ID and timestamp. Neither belongs to the request.
    content = replace(entry, lesson_id="", created_at="")
    return _sha256(_canonical_json(_entry_dict(content)))


def _token(value: str | None, name: str) -> str | None:
    return None if value is None else _sha256(_string(value, name))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise RolesError("Duplicate JSON key in managed lesson data.")
    return data


def _read_index(path: Path) -> dict[str, dict[str, dict[str, str]]]:
    if not path.exists():
        return {"keys": {}, "sessions": {}}
    try:
        data = json.loads(_read_text(path), object_pairs_hook=_unique_object)
    except ValueError as exc:
        raise RolesError("Invalid lesson idempotency index.") from exc
    if not isinstance(data, dict) or data.keys() != {"keys", "sessions"}:
        raise RolesError("Invalid lesson idempotency index.")
    for group in data.values():
        if not isinstance(group, dict):
            raise RolesError("Invalid lesson index mapping.")
        for key, ref in group.items():
            if (not _HASH.fullmatch(key) or not isinstance(ref, dict)
                    or not all(isinstance(v, str) for v in ref.values())
                    or not _ID.fullmatch(ref.get("lesson_id", ""))
                    or not _HASH.fullmatch(ref.get("content_hash", ""))
                    or not _HASH.fullmatch(ref.get("file_hash", ""))):
                raise RolesError("Invalid or ambiguous lesson reference.")
    return data


def _receipt(
    role: RoleSpec, path: Path, entry: LessonEntry, file_hash: str, *, deduplicated: bool,
) -> dict[str, Any]:
    lesson_id = entry.lesson_id
    summary = " ".join(entry.rule.split())[:120]
    return {
        "role_name": role.name, "scope": role.scope, "lesson_id": lesson_id,
        "tier": entry.tier, "file_hash": file_hash, "deduplicated": deduplicated,
        "path": str(path),
        "notice": f"[已记住 · {role.name} #{lesson_id}] {summary}（回复“撤销 #{lesson_id}”可回退）",
    }


def record_lesson(
    role_name: str, *, trigger: str, rule: str, reason: str,
    tier: Literal["core", "topic"] = "core",
    tags: Sequence[str] = (), scope: str = "general", idempotency_key: str | None = None,
    session_id: str | None = None, message_id: str | None = None, project_root: Path | None = None,
    user_root: Path | None = None, state_dir: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Append one correction. A replay returns its receipt without moving the session cursor."""
    role = _get_role(role_name, project_root, user_root)
    entry = _checked_entry(
        LessonEntry("", tier, trigger, rule, reason, _strings(tags, "tags"), scope=scope),
        extra_patterns,
    )
    key = _token(idempotency_key, "idempotency_key")
    session = _token(session_id, "session_id")
    message = _token(message_id, "message_id")
    digest = _content_hash(entry)
    # All writers acquire the definition first, then the optional index, then the sequence.
    index_lock = _locked_state_file(role, state_dir, "lesson_idempotency") if (
        key or session
    ) else nullcontext(None)
    with _definition_lock(role.path), index_lock as index_path:
        path, original = _source(role)
        doc = _guarded_document(original, extra_patterns)
        if index_path is not None:
            index = _read_index(index_path)
            if key and (ref := index["keys"].get(key)):
                if ref["content_hash"] != digest:
                    raise RolesError("The idempotency key is already bound to different content.")
                existing = next((e for e in doc.entries if e.lesson_id == ref["lesson_id"]), None)
                if existing is not None:
                    if _content_hash(existing) != digest:
                        raise RolesError("The recorded lesson has changed since this request.")
                    return _receipt(role, path, existing, ref["file_hash"], deduplicated=True)

        with _reserve_lesson_id(role, state_dir, doc.entries) as lesson_id:
            entry = replace(entry, lesson_id=lesson_id,
                            created_at=datetime.now(timezone.utc).isoformat())
            doc.entries.append(entry)
            text = serialize_lessons_document(doc)
            _scan(text, "LESSONS.md", extra_patterns)
        file_hash = _sha256(text)
        if index_path is not None:
            previous = _canonical_json(index)
            ref = {"lesson_id": entry.lesson_id, "content_hash": digest, "file_hash": file_hash}
            if message:
                ref["message_hash"] = message
            if key:
                index["keys"][key] = ref
            if session:
                index["sessions"][session] = ref
            # Persist only digests and IDs. A retry always verifies the actual document.
            atomic_write_text(index_path, _canonical_json(index) + "\n")
        try:
            atomic_write_text(path, text)
        except OSError:
            if index_path is not None:
                atomic_write_text(index_path, previous + "\n")
            raise
        return _receipt(role, path, entry, file_hash, deduplicated=False)


def undo_lesson(
    role_name: str, lesson_id: str | None = None, *, session_id: str | None = None,
    project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Remove an explicit role-local ID or the session's last unmodified recording."""
    role = _get_role(role_name, project_root, user_root)
    with _definition_lock(role.path):
        path, original = _source(role)
        doc = parse_lessons_document(original)
        ref = None
        if lesson_id is None:
            session = _token(session_id, "session_id")
            if not session:
                raise RolesError("Undo requires a lesson_id or session_id.")
            with _locked_state_file(role, state_dir, "lesson_idempotency") as index_path:
                ref = _read_index(index_path)["sessions"].get(session)
            if ref is None:
                raise RolesError("No unique last lesson for this role and session.")
            lesson_id = ref["lesson_id"]
        if not isinstance(lesson_id, str) or not _ID.fullmatch(lesson_id):
            raise RolesError("Invalid lesson ID.")
        entry = next((e for e in doc.entries if e.lesson_id == lesson_id), None)
        if entry is None or (ref and ref["content_hash"] != _content_hash(entry)):
            raise RolesError("The requested lesson is missing or has changed.")
        doc.entries.remove(entry)
        text = serialize_lessons_document(doc)
        _scan(text, "LESSONS.md", extra_patterns)
        for remaining in doc.entries:
            _scan_metadata(remaining, extra_patterns)
        _preserve_high_water(role, state_dir, [entry])
        atomic_write_text(path, text)
        return {"undone": True, "role_name": role.name, "lesson_id": lesson_id,
                "file_hash": _sha256(text)}


def _read_hits(role: RoleSpec, state_dir: Path | None) -> dict[str, int]:
    # Hit updates replace the whole file atomically. A preview must not create a lock file.
    root, directory = _state_location(role, state_dir)
    for folder in (directory.parent, directory):
        if not folder.exists() and not folder.is_symlink():
            return {}
        _managed_path(root, folder)
    path = _managed_path(root, directory / "lesson_hits.json")
    return _counters(path) if path.exists() else {}


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()


def _proposal(
    entries: Sequence[LessonEntry],
) -> tuple[list[LessonEntry], list[dict[str, Any]], list[dict[str, Any]]]:
    groups: dict[tuple[str, str], list[LessonEntry]] = {}
    for entry in entries:
        if entry.status == "active":
            key = entry.scope.casefold(), _normalized(entry.trigger)
            groups.setdefault(key, []).append(entry)

    keep = {e.lesson_id: e for e in entries}
    merges = []
    conflicts = []
    for (scope, trigger), group in groups.items():
        if len(group) < 2:
            continue
        if len({_normalized(e.rule) for e in group}) > 1:
            # Mark the whole group pending, including any duplicates. The entries
            # themselves remain valid v1 entries until an explicit human edit.
            conflicts.append({"scope": scope, "trigger": trigger, "status": "pending",
                              "lesson_ids": [e.lesson_id for e in group]})
            continue
        winner = max(group, key=lambda e: (len(e.reason), e.created_at, int(e.lesson_id[1:])))
        tags = tuple(dict.fromkeys(tag for e in group for tag in e.tags))
        keep[winner.lesson_id] = replace(winner, tags=tags)
        retired = [e.lesson_id for e in group if e != winner]
        for lesson_id in retired:
            del keep[lesson_id]
        merges.append({"keep_id": winner.lesson_id, "retire_ids": retired, "tags": list(tags)})
    return list(keep.values()), merges, conflicts


def _plan_hash(role: RoleSpec, source_hash: str, entries: Sequence[LessonEntry]) -> str:
    return _sha256(_canonical_json({
        "role": role.name, "scope": role.scope, "source_hash": source_hash,
        "proposed_entries": [_entry_dict(e) for e in entries],
    }))


def preview_consolidate_lessons(
    role_name: str, *, project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Propose same-scope merges without changing definitions or recording hits."""
    role = _get_role(role_name, project_root, user_root)
    _, original = _source(role)
    entries = parse_lessons_document(original).entries
    proposed, merges, conflicts = _proposal(entries)
    hits = _read_hits(role, state_dir)
    source_hash = _sha256(original)
    keep = {e.lesson_id for e in proposed}
    return {
        "role_name": role.name, "scope": role.scope, "source_hash": source_hash,
        "plan_hash": _plan_hash(role, source_hash, proposed),
        "before_count": len(entries), "after_count": len(proposed),
        "merge_candidates": merges, "conflict_groups": conflicts,
        "stale_candidates": [
            {"lesson_id": e.lesson_id, "hit_count": 0} for e in entries
            if e.status == "active" and not hits.get(e.lesson_id, 0)
        ],
        "proposed_entries": [_entry_dict(e) for e in proposed],
        "keep_ids": [e.lesson_id for e in proposed],
        "retire_ids": [e.lesson_id for e in entries if e.lesson_id not in keep],
    }


def _curated(
    items: Sequence[dict[str, Any]], patterns: Sequence[str],
) -> list[LessonEntry]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise RolesError("curated_entries must be a list of lessons.")
    entries = []
    for item in items:
        try:
            entry = LessonEntry(**item)
        except TypeError:
            raise RolesError("Invalid curated lesson fields.") from None
        if not isinstance(entry.lesson_id, str) or not _ID.fullmatch(entry.lesson_id):
            raise RolesError("Invalid curated lesson ID.")
        entries.append(_checked_entry(entry, patterns))
    return entries


def _snapshot_files(role: RoleSpec) -> tuple[Path, list[Path]]:
    directory = _managed_path(role.path, role.path / "snapshots")
    if not directory.exists():
        return directory, []
    if not directory.is_dir():
        raise RolesError("The snapshots path must be a directory.")
    paths = []
    for path in directory.iterdir():
        if path.suffix == ".md" and _SNAPSHOT_ID.fullmatch(path.stem):
            _managed_path(role.path, path)
            if path.is_file():
                if path.stat().st_nlink != 1:
                    raise RolesError("Linked lesson snapshot files are not allowed.")
                paths.append(path)
    return directory, sorted(paths)


def _snapshot(
    role: RoleSpec, original: str, after_hash: str, created: datetime,
) -> tuple[str, str]:
    before_hash = _sha256(original)
    metadata = _canonical_json({
        "version": "v1", "role_name": role.name, "scope": role.scope,
        "before_hash": before_hash, "after_hash": after_hash, "body_sha256": before_hash,
        "created_at": created.isoformat(timespec="microseconds"),
    })
    # The sortable timestamp includes microseconds. Bind the filename to all
    # metadata (especially after_hash), not just to the backed-up Markdown.
    snapshot_id = f"snap-{created:%Y%m%dT%H%M%SZ-%f}{_sha256(metadata)[:16]}"
    return snapshot_id, f"{_SNAPSHOT_HEADER}{metadata} -->\n{original}"


def _read_snapshot(role: RoleSpec, path: Path) -> tuple[datetime, str, str]:
    raw = _read_text(_managed_path(role.path, path), preserve_newlines=True)
    header, _, body = raw.partition("\n")
    try:
        data = json.loads(header.removeprefix(_SNAPSHOT_HEADER).removesuffix(" -->"))
        created = datetime.fromisoformat(data["created_at"])
        after_hash = data["after_hash"]
        if created.tzinfo != timezone.utc or not _HASH.fullmatch(after_hash):
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise RolesError("Invalid lesson snapshot metadata.") from exc
    # Reconstruct the complete v1 header from the actual body and current role.
    if _snapshot(role, body, after_hash, created) != (path.stem, raw):
        raise RolesError("Lesson snapshot metadata or content has been altered.")
    return created, after_hash, body


def _save_snapshot(
    role: RoleSpec, original: str, after_hash: str, limit: int,
) -> tuple[Path, list[Path]]:
    directory, paths = _snapshot_files(role)
    managed = []
    now = datetime.now(timezone.utc)
    for path in paths:
        try:
            created, _, _ = _read_snapshot(role, path)
        except RolesError:
            # Never prune a file on the strength of its name alone.
            continue
        managed.append(path)
        if created >= now:
            now = created + timedelta(microseconds=1)
    snapshot_id, content = _snapshot(role, original, after_hash, now)
    directory.mkdir(exist_ok=True)
    path = _managed_path(role.path, directory / f"{snapshot_id}.md")
    if path.exists():
        raise RolesError("Lesson snapshot already exists.")
    atomic_write_text(path, content)
    return path, managed[:max(0, len(managed) + 1 - limit)]


def apply_consolidate_lessons(
    role_name: str, *, expected_source_hash: str, expected_plan_hash: str | None = None,
    curated_entries: Sequence[dict[str, Any]] | None = None, confirm_custom: bool = False,
    max_snapshots: int = 20, project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Verify both the source and the exact proposed edit under the definition lock."""
    _positive_int(max_snapshots, "max_snapshots")
    if type(confirm_custom) is not bool:
        raise RolesError("confirm_custom must be a boolean.")
    role = _get_role(role_name, project_root, user_root)
    with _definition_lock(role.path):
        path, original = _source(role)
        before_hash = _sha256(original)
        if before_hash != expected_source_hash:
            raise RolesError("LESSONS.md has changed. Refresh the consolidation preview.")
        doc = _guarded_document(original, extra_patterns)
        before = doc.entries
        proposed, _, _ = _proposal(before)
        if curated_entries is None:
            if expected_plan_hash is None:
                raise RolesError("Applying the proposed plan requires expected_plan_hash.")
            entries = proposed
        else:
            entries = _curated(curated_entries, extra_patterns)
            if entries != proposed and not confirm_custom:
                raise RolesError("Custom edits require confirm_custom=True.")
        if (expected_plan_hash is not None
                and expected_plan_hash != _plan_hash(role, before_hash, entries)):
            raise RolesError("Lesson consolidation plan hash mismatch.")
        doc.entries = entries
        text = serialize_lessons_document(doc)
        _scan(text, "consolidated LESSONS.md", extra_patterns)
        after_hash = _sha256(text)
        if entries != before:
            _preserve_high_water(role, state_dir, before + entries)
        snapshot, expired = _save_snapshot(role, original, after_hash, max_snapshots)
        try:
            atomic_write_text(path, text)
        except OSError:
            _managed_path(role.path, snapshot).unlink()
            raise
        for old in expired:
            _managed_path(role.path, old).unlink()
        return {
            "applied": True, "role_name": role.name, "snapshot_id": snapshot.stem,
            "before_count": len(before), "after_count": len(entries),
            "before_hash": before_hash, "after_hash": after_hash, "path": str(path),
        }


def rollback_lessons(
    role_name: str, *, snapshot_id: str | None = None, expected_current_hash: str | None = None,
    confirm_overwrite: bool = False, project_root: Path | None = None,
    user_root: Path | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Restore a verified v1 snapshot without silently overwriting subsequent edits."""
    if type(confirm_overwrite) is not bool:
        raise RolesError("confirm_overwrite must be a boolean.")
    if snapshot_id is not None and (
        not isinstance(snapshot_id, str) or not _SNAPSHOT_ID.fullmatch(snapshot_id)
    ):
        raise RolesError("Invalid lesson snapshot ID.")
    role = _get_role(role_name, project_root, user_root)
    with _definition_lock(role.path):
        path, current = _source(role)
        current_hash = _sha256(current)
        directory, paths = _snapshot_files(role)
        if not paths:
            raise RolesError("No managed lesson snapshots found.")
        snapshot = paths[-1] if snapshot_id is None else directory / f"{snapshot_id}.md"
        _, after_hash, body = _read_snapshot(role, snapshot)
        if current_hash != after_hash and not (
            confirm_overwrite and expected_current_hash == current_hash
        ):
            raise RolesError(
                f"LESSONS.md has subsequent changes (after={after_hash}, current={current_hash}). "
                "Provide expected_current_hash and confirm_overwrite=True to overwrite."
            )
        if expected_current_hash is not None and expected_current_hash != current_hash:
            raise RolesError("Current LESSONS.md hash mismatch.")
        doc = _guarded_document(body, extra_patterns)
        atomic_write_text(path, body)
        return {
            "restored": True, "role_name": role.name, "snapshot_id": snapshot.stem,
            "entry_count": len(doc.entries), "file_hash": _sha256(body),
        }
