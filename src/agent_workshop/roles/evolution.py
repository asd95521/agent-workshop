"""Reviewable candidates and bounded growth for role guidance."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agent_workshop.core.locking import atomic_write_text
from agent_workshop.core.secret_guard import scan_text
from agent_workshop.roles import RolesError
from agent_workshop.roles.lessons import _markdown_lines, parse_lessons_document
from agent_workshop.roles.registry import (
    RoleSpec,
    _definition_lock,
    _get_role,
    _managed_path,
    _read_text,
    _string,
)

_CANDIDATE_ID = re.compile(r"[a-zA-Z0-9_-]+")
_CANDIDATE_SECTIONS = ("Trigger", "Mistake", "Rule", "Evidence")
_SECTION_START = re.compile(r"^## (Trigger|Mistake|Rule|Evidence)[ \t]*$", re.MULTILINE)
_TIME_FORMAT = "%Y%m%d-%H%M%S"
_TARGETS = {"lessons": "LESSONS.md", "playbook": "PLAYBOOK.md"}
_LINE_LIMIT = 120
_ENTRY_START = re.compile(r"^(?:#{2,6}|[-+*]|\d+[.)])[ \t]+(.+)$")
_PROMOTION_MARKER = re.compile(r" <!-- candidate: [a-zA-Z0-9_-]+ -->$")


def _require_clean(text: str, source: str, extra_patterns: Sequence[str]) -> None:
    report = scan_text(text, source_name=source, extra_patterns=extra_patterns)
    if report.clean:
        return
    reasons = [f"{hit.rule} (line {hit.line})" for hit in report.findings]
    if report.errors:
        reasons.append("invalid custom regex configuration")
    raise RolesError(f"Secret guard blocked {source}: {', '.join(reasons)}.")


def require_clean_text(text: str, source: str, extra_patterns: Sequence[str] = ()) -> None:
    _require_clean(text, source, extra_patterns)


def _candidates_dir(role: RoleSpec) -> Path:
    return _managed_path(role.path, role.candidates_dir)


def _candidate_path(directory: Path, candidate_id: str) -> Path:
    if not isinstance(candidate_id, str):
        raise RolesError("Invalid candidate ID.")
    stem = candidate_id.removesuffix(".md")
    if _CANDIDATE_ID.fullmatch(stem) is None:
        raise RolesError(f"Invalid candidate ID {candidate_id!r}. Expected a Markdown filename stem.")
    return _managed_path(directory, directory / f"{stem}.md")


def _candidate_info(path: Path, content: str) -> dict[str, Any]:
    first_line, _, rest = content.partition("\n")
    title = first_line[2:].strip() if first_line.startswith("# ") else path.stem
    header = rest.split("\n## ", 1)[0]
    created = next(
        (line.removeprefix("Created: ").strip() for line in header.splitlines()
         if line.startswith("Created: ")),
        None,
    )
    if created is None:
        try:
            timestamp = datetime.strptime(path.stem[:15], _TIME_FORMAT)
        except ValueError:
            pass
        else:
            created = timestamp.replace(tzinfo=timezone.utc).isoformat()
    return {
        "candidate_id": path.stem,
        "path": str(path),
        "title": title,
        "created_at": created,
        "content": content,
    }


def propose_candidate(
    role_name: str,
    *,
    trigger: str,
    mistake: str,
    rule: str,
    evidence: str,
    slug: str | None = None,
    project_root: Path | None = None,
    user_root: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Scan and save a candidate using a UTC timestamp and a unique filename."""
    role = _get_role(role_name, project_root, user_root)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    title = _string(trigger if slug is None else slug, "candidate title").splitlines()[0]
    safe_slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].rstrip("-")
    base = f"{now.strftime(_TIME_FORMAT)}-{safe_slug or 'candidate'}"
    sections = []
    for label, value in zip(_CANDIDATE_SECTIONS, (trigger, mistake, rule, evidence)):
        body = _string(value, label)
        # A heading quoted in the proposal must not become a section boundary.
        body = _SECTION_START.sub(lambda match: "\\" + match[0], body)
        sections.append(f"## {label}\n\n{body}")
    header = f"# {title}\n\nCreated: {now.isoformat()}"
    content = "\n\n".join([header, *sections]) + "\n"
    _require_clean(content, "candidate", extra_patterns)

    with _definition_lock(role.path):
        if not _managed_path(role.path, role.path / "role.toml").is_file():
            raise RolesError(f"Unknown role {role_name!r}.")
        directory = _candidates_dir(role)
        path = directory / f"{base}.md"
        suffix = 2
        while path.exists() or path.is_symlink():
            path = directory / f"{base}-{suffix}.md"
            suffix += 1
        atomic_write_text(_managed_path(directory, path), content)
    return _candidate_info(path, content)


def list_candidates(
    role_name: str, *, project_root: Path | None = None, user_root: Path | None = None
) -> list[dict[str, Any]]:
    """List candidates in filename order, including their reviewable contents."""
    directory = _candidates_dir(_get_role(role_name, project_root, user_root))
    if not directory.exists():
        return []
    candidates = []
    for path in sorted(directory.iterdir(), key=lambda entry: entry.stem):
        if path.suffix != ".md" or _CANDIDATE_ID.fullmatch(path.stem) is None or path.is_dir():
            continue
        path = _candidate_path(directory, path.stem)
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # A concurrent promotion or discard can consume a candidate during listing.
            continue
        except (OSError, UnicodeError) as exc:
            raise RolesError(f"Failed to read candidate {path}: {exc}") from exc
        candidates.append(_candidate_info(path, content))
    return candidates


def _candidate_rule(content: str) -> str:
    headings = list(_SECTION_START.finditer(content))
    for position, heading in enumerate(headings):
        if heading[1] == "Rule":
            end = headings[position + 1].start() if position + 1 < len(headings) else len(content)
            return _string(content[heading.end():end], "candidate rule")
    raise RolesError("Candidate is missing its Rule section.")


def _lesson_entries(text: str) -> tuple[str, list[str]]:
    """Split a document into its preamble and bullet or heading entries."""
    preamble: list[str] = []
    entries: list[list[str]] = []
    current = preamble
    for raw, fenced in _markdown_lines(text):
        line = raw.rstrip("\r\n")
        if not fenced and _ENTRY_START.match(line):
            current = []
            entries.append(current)
        current.append(line)
    return "\n".join(preamble).rstrip(), ["\n".join(entry).rstrip() for entry in entries]


def _unique_entries(entries: Sequence[str]) -> list[str]:
    unique = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        first_line, _, body = entry.partition("\n")
        heading = _ENTRY_START.sub(r"\1", first_line, count=1)
        heading = _PROMOTION_MARKER.sub("", heading)
        key = (" ".join(heading.split()).casefold(), body.strip("\n"))
        if key not in seen:
            seen.add(key)
            unique.append(entry)
    return unique


def _lesson_summary(text: str, max_lessons: int) -> dict[str, Any]:
    doc = parse_lessons_document(text)
    _, entries = _lesson_entries(doc.handwritten)
    structured = {
        tuple(" ".join(value.split()).casefold()
              for value in (entry.scope, entry.trigger, entry.rule, entry.reason))
        for entry in doc.entries
    }
    count = len(entries) + len(doc.entries)
    lines = len(text.splitlines())
    return {
        "entry_count": count,
        "max_lessons": max_lessons,
        "line_count": lines,
        "over_limit": count >= max_lessons or lines >= _LINE_LIMIT,
        "duplicate_count": count - len(_unique_entries(entries)) - len(structured),
    }


def promote_candidate(
    role_name: str,
    candidate_id: str,
    *,
    target: str = "lessons",
    project_root: Path | None = None,
    user_root: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Append the candidate's rule to the selected guidance file and consume it."""
    if not isinstance(target, str) or target not in _TARGETS:
        raise RolesError("Promotion target must be lessons or playbook.")
    role = _get_role(role_name, project_root, user_root)
    with _definition_lock(role.path):
        candidate = _candidate_path(_candidates_dir(role), candidate_id)
        content = _read_text(candidate)
        _require_clean(content, "candidate", extra_patterns)
        rule = " ".join(_candidate_rule(content).split())
        # Provenance lets retry consume a candidate if its rule was already written.
        marker = f" <!-- candidate: {candidate.stem} -->"
        entry = f"- {rule}{marker}"
        _require_clean(entry, "promoted rule", extra_patterns)

        path = _managed_path(role.path, role.path / _TARGETS[target])
        text = _read_text(path, preserve_newlines=target == "lessons")
        append = entry not in text.splitlines()
        if append and target == "lessons" and parse_lessons_document(text).entries:
            newline = "\r\n" if "\r\n" in text else "\n"
            if not text.endswith(("\r", "\n")):
                text += newline
            text += newline + entry + newline
        elif append:
            text = f"{text.rstrip()}\n\n{entry}\n" if text.strip() else f"{entry}\n"
        lessons = text if target == "lessons" else _read_text(
            _managed_path(role.path, role.path / "LESSONS.md")
        )
        # Validate before either writing the target or consuming the candidate.
        stats = _lesson_summary(lessons, role.max_lessons)
        if append:
            atomic_write_text(path, text)
        candidate.unlink()
    return {
        "candidate_id": candidate.stem,
        "target": target,
        "path": str(path),
        "needs_distill": stats["over_limit"],
        "entry_count": stats["entry_count"],
        "line_count": stats["line_count"],
    }


def discard_candidate(
    role_name: str,
    candidate_id: str,
    *,
    project_root: Path | None = None,
    user_root: Path | None = None,
) -> dict[str, Any]:
    """Remove a candidate by ID within its role's candidate directory."""
    role = _get_role(role_name, project_root, user_root)
    with _definition_lock(role.path):
        path = _candidate_path(_candidates_dir(role), candidate_id)
        if not path.is_file():
            raise RolesError(f"Unknown candidate {candidate_id!r}.")
        path.unlink()
    return {"candidate_id": path.stem, "path": str(path), "discarded": True}


def _merged_entry(value: str) -> str:
    entry = _string(value, "merged entry")
    if _ENTRY_START.match(entry.splitlines()[0]):
        return entry
    first, *rest = entry.splitlines()
    return "\n".join([f"- {first}", *(f"    {line}" if line else "" for line in rest)])


def distill_lessons(
    role_name: str,
    *,
    apply: bool = False,
    merged_entries: Sequence[str] | None = None,
    project_root: Path | None = None,
    user_root: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Report lesson growth, or replace entries after a guarded distillation."""
    role = _get_role(role_name, project_root, user_root)
    path = _managed_path(role.path, role.path / "LESSONS.md")
    if not apply:
        return {
            "path": str(path),
            "applied": False,
            **_lesson_summary(_read_text(path), role.max_lessons),
        }

    with _definition_lock(role.path):
        original = _read_text(path)
        if parse_lessons_document(original).entries:
            raise RolesError("Structured v1 LESSONS.md must use consolidate instead of legacy distill.")
        preamble, entries = _lesson_entries(original)
        if merged_entries is None:
            entries = _unique_entries(entries)
        else:
            if isinstance(merged_entries, (str, bytes)):
                raise RolesError("merged_entries must be a sequence of entries.")
            entries = [_merged_entry(entry) for entry in merged_entries]
        text = "\n\n".join(part for part in (preamble, "\n".join(entries)) if part)
        if text:
            text += "\n"
        _require_clean(text, "distilled lessons", extra_patterns)
        stats = _lesson_summary(text, role.max_lessons)
        if text != original:
            atomic_write_text(path, text)
    return {"path": str(path), "applied": True, **stats}
