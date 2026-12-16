"""Shared types and parsing helpers for session logs."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Protocol


@dataclass(frozen=True)
class DialogueTurn:
    source_agent: str
    session_id: str
    timestamp_utc: str
    workspace_hint: str | None
    user_text: str
    assistant_text: str

    def turn_hash(self) -> str:
        fields = (self.source_agent, self.session_id, self.user_text.strip(), self.assistant_text.strip())
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


class LogCollector(Protocol):
    name: str

    def discover_files(self, source: Path) -> list[Path]: ...

    def parse_file(self, path: Path) -> list[DialogueTurn]: ...


_WRAPPER_TAG = re.compile(
    r"<(/?)(system-reminder|SYSTEM_MESSAGE|environment_context|INSTRUCTIONS|user_rules)>",
    re.IGNORECASE,
)


def strip_system_wrappers(text: str) -> str:
    """Remove paired system wrappers, including nested blocks."""
    openings: dict[str, list[int]] = defaultdict(list)
    spans: list[tuple[int, int]] = []
    for match in _WRAPPER_TAG.finditer(text):
        closing, tag = match.groups()
        starts = openings[tag.lower()]
        if not closing:
            starts.append(match.start())
        elif starts:
            spans.append((starts.pop(), match.end()))

    parts: list[str] = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            parts.append(text[end:start])
        end = max(end, stop)
    parts.append(text[end:])
    stripped = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n(?:[ \t]*\n)+", "\n\n", stripped).strip()


def _discover_jsonl_files(source: Path) -> list[Path]:
    return [source] if source.is_file() else sorted(
        path for path in source.rglob("*.jsonl") if path.is_file()
    )


def _read_jsonl(path: Path) -> Iterator[dict[str, object]]:
    with path.open(encoding="utf-8-sig") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record


def _first_text(*values: object) -> str:
    return next((value for value in values if isinstance(value, str) and value.strip()), "")


def _content_text(content: object, text_types: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            text
            for block in content
            if isinstance(block, dict) and block.get("type") in text_types
            if (text := _first_text(block.get("text")))
        )
    return ""


class _DialoguePairs:
    """Pair each assistant reply with a pending user message from the same session."""

    def __init__(self, source_agent: str) -> None:
        self.source_agent = source_agent
        self.turns: list[DialogueTurn] = []
        self._pending: dict[str, tuple[str, str | None, str]] = {}

    def add_message(
        self,
        *,
        role: object,
        text: str,
        session_id: str,
        timestamp: str,
        workspace: str | None,
    ) -> None:
        if not strip_system_wrappers(text):
            return
        if role == "user":
            self._pending[session_id] = (timestamp, workspace, text)
        elif role == "assistant":
            user = self._pending.pop(session_id, None)
            if user is not None:
                user_timestamp, user_workspace, user_text = user
                self.turns.append(
                    DialogueTurn(
                        source_agent=self.source_agent,
                        session_id=session_id,
                        timestamp_utc=user_timestamp or timestamp,
                        workspace_hint=user_workspace or workspace,
                        user_text=user_text,
                        assistant_text=text,
                    )
                )
