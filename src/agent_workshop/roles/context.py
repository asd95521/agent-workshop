"""One role prompt assembler for activation and read-only, scoped context previews."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import RolesError
from .lessons import _lesson_body, _select_lessons, parse_lessons_document
from .registry import (
    RoleSpec, check_role_content, load_role, load_team, role_to_dict, team_to_dict,
)

_EXCERPT_CHARS = 200
# Redact to end of line so a path containing spaces cannot leave a visible suffix.
_LOCAL_PATH = re.compile(
    r"(?i)(?:(?<![a-z0-9])[a-z]:[\\/]|file://|\\\\|(?:~|\$HOME|%USERPROFILE%)[\\/]|"
    r"(?<![a-z0-9_./:])[/\\]|(?<=:)[/\\](?!/))[^\r\n]*"
)


def _excerpt(text: str, shown: int) -> tuple[str, bool]:
    # Find paths in the full text, including those cut off inside their prefix.
    end = min(shown, _EXCERPT_CHARS)
    cursor = 0
    pieces = []
    for match in _LOCAL_PATH.finditer(text):
        if match.start() >= end:
            break
        pieces.extend((text[cursor:match.start()], "[路径已隐藏]"))
        cursor = match.end()
        if cursor >= end:
            break
    pieces.append(text[cursor:end])
    masked = "".join(pieces)
    return masked[:_EXCERPT_CHARS], max(shown, len(masked)) > _EXCERPT_CHARS


def _span(
    kind: str, text: str, start: int, available: int, *, reason: str = "", **details: Any,
) -> dict[str, Any]:
    """Report half-open ranges in the actual prompt, before excerpt redaction."""
    shown = 0 if reason else min(len(text), max(0, available))
    status = "omitted" if not shown else ("full" if shown == len(text) else "partial")
    info = {
        "kind": kind, "status": status, "chars": len(text), "visible_chars": shown,
        "start": start if shown else None, "end": start + shown if shown else None, **details,
    }
    if status != "full":
        info["reason"] = reason or ("budget" if text else "empty")
    if shown and kind not in ("skills", "knowledge"):
        info["excerpt"], info["excerpt_shortened"] = _excerpt(text, shown)
    return info


def _visible(text: str) -> str:
    return re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.DOTALL).strip()


def assemble_role_context(
    role: RoleSpec, *, query: str, tags: Sequence[str], topic_limit: int, char_budget: int,
    trace: list[dict[str, Any]] | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Keep selection, packing and offsets together. Normal callers receive no diagnostics."""
    doc = parse_lessons_document(role.lessons_md)
    excluded = {} if trace is not None else None
    if trace is not None:
        for entry in doc.entries:
            check_role_content(asdict(entry), extra_patterns)  # Includes decoded lesson metadata.
    selected, _ = _select_lessons(
        doc.entries, role.core_lessons_limit, query, tags, topic_limit, excluded=excluded,
    )
    parts: list[str] = []
    offset = 0

    def section(kind: str, text: str, rows: list[str] | None = None) -> None:
        nonlocal offset
        if parts:
            offset += 2  # Separator between sections.
        raw = text + "\n\n" + "\n".join(rows) if rows else text
        value = raw.strip()
        parts.append(value)
        if trace is not None:
            trace.append(_span(kind, value, offset, char_budget - offset))
            cursor = offset + len(text) + 2
            for position, row in enumerate(rows or (), 1):
                # Only the last row can be shortened by stripping the enclosing section.
                line = row[:offset + len(value) - cursor]
                trace.append(_span("skill" if kind == "skills" else "index", line,
                                   cursor, char_budget - cursor, position=position))
                cursor += len(row) + 1
        offset += len(value)

    section("role", role.role_md)
    section("playbook", role.playbook_md)
    if role.skills:
        section("skills", "## Bound Skills", [f"- {skill}" for skill in role.skills])
    sources = []
    if role.knowledge:
        rows = []
        for source in role.knowledge:
            path = "" if Path(source.path).is_absolute() else source.path
            sources.append({**asdict(source), "path": path})
            location = "/".join(filter(None, (path, source.index_file)))
            hint = f" ({location})" if location else ""
            rows.append(f"- {source.name}{hint} — {source.summary}")
        section("knowledge", "## Knowledge Index", rows)
    prompt = "\n\n".join(parts) + "\n"
    lesson_ids = []
    if not doc.entries:
        text = role.lessons_md.strip()
        if trace is not None:
            trace.append(_span("handwritten", text, len(prompt) + 1, char_budget - len(prompt) - 1))
        prompt += "\n" + text + "\n"
    else:
        text = _visible(doc.handwritten)
        notes = f"\n{text}\n" if text else ""
        # Reserve whole core lessons first, then handwritten guidance, then ranked topics.
        remaining = max(0, char_budget - len(prompt))
        blocks = []
        for entry in selected:
            block = f"\n{_visible(_lesson_body(entry))}\n"
            reserve = len(notes) if entry.tier == "topic" else 0
            if len(block) + reserve <= remaining:
                lesson_ids.append(entry.lesson_id)
                blocks.append(block)
                remaining -= len(block)
            elif excluded is not None:
                excluded[entry.lesson_id] = "budget"

        if trace is not None and excluded is not None:
            trace.append(_span("handwritten", text, len(prompt) + 1, remaining - 1))
            cursor = len(prompt) + min(len(notes), remaining)
            positions = {entry.lesson_id: i for i, entry in enumerate(doc.entries, 1)}
            for lesson_id, block in zip(lesson_ids, blocks, strict=True):
                position = positions[lesson_id]
                trace.append(_span("lesson", block[1:-1], cursor + 1, len(block), position=position,
                                   tier=doc.entries[position - 1].tier, lesson_id=lesson_id))
                cursor += len(block)
            for position, entry in enumerate(doc.entries, 1):
                if entry.lesson_id in excluded:
                    trace.append(_span("lesson", _visible(_lesson_body(entry)), 0, 0, position=position,
                                       tier=entry.tier, reason=excluded[entry.lesson_id]))
        prompt += notes[:remaining] + "".join(blocks)
    return {
        "role_name": role.name, "scope": role.scope, "skills": list(role.skills),
        "knowledge_sources": sources, "lesson_ids": lesson_ids, "prompt": prompt[:char_budget],
    }


def preview_context(
    target_type: str, name: str, *, scope: str, project_root: Path | None = None,
    user_root: Path | None = None, query: str = "", tags: Sequence[str] = (),
    topic_limit: int = 10, char_budget: int = 16000, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Preview a saved definition, without session state, routing, hit recording or execution."""
    if target_type not in ("role", "team") or scope not in ("user", "project"):
        raise RolesError("Select a role or team and its exact scope.")
    for label, value in (("char_budget", char_budget), ("topic_limit", topic_limit)):
        if type(value) is not int or value < 0:
            raise RolesError(f"{label} must be a non-negative integer.")
    roots = {"project_root": project_root, "user_root": user_root}
    context: dict[str, Any] = {}
    report: dict[str, Any] = {
        "target_type": target_type, "name": name, "scope": scope, "members": [],
        "char_budget": char_budget, "topic_limit": topic_limit,
    }
    try:
        check_role_content((name, query, tags), extra_patterns)
        if target_type == "team":
            team = load_team(name, scope=scope, **roots)
            check_role_content(team_to_dict(team), extra_patterns)
            context["team_md"] = team.team_md
            report["charter"] = _span("charter", team.team_md, 0, len(team.team_md))
            # As in session._resolve_target, only the team itself has an explicit scope.
            members = team.members
        else:
            members = (name,)

        context["members_context"] = []
        for member in members:
            role = load_role(member, scope=scope if target_type == "role" else None, **roots)
            check_role_content(role_to_dict(role), extra_patterns)
            trace: list[dict[str, Any]] = []
            assembled = assemble_role_context(
                role, query=query, tags=tags, topic_limit=topic_limit, char_budget=char_budget,
                trace=trace, extra_patterns=extra_patterns,
            )
            check_role_content(assembled, extra_patterns)
            context["members_context"].append(assembled)
            report["members"].append({
                "name": role.name, "scope": role.scope, "prompt_chars": len(assembled["prompt"]),
                "lesson_ids": assembled["lesson_ids"], "sections": trace,
                "budget_limited": any(part.get("reason") == "budget" for part in trace),
            })
    except (RolesError, OSError, ValueError, RecursionError):
        # Registry errors can contain paths or untrusted file contents.
        raise RolesError("Context preview unavailable. Check definition health and sensitive content.") from None

    # Only the context portion is known. A real receipt also contains session and client fields.
    report["transport"] = {
        "status": "unverified",
        "context_bytes": len(json.dumps(context, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")),
    }
    return report
