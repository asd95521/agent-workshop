"""Collector for Claude Code session logs."""

from __future__ import annotations

from pathlib import Path

from .base import (
    DialogueTurn,
    _DialoguePairs,
    _content_text,
    _discover_jsonl_files,
    _first_text,
    _read_jsonl,
)


class ClaudeCollector:
    name = "claude"

    def discover_files(self, source: Path) -> list[Path]:
        return _discover_jsonl_files(source)

    def parse_file(self, path: Path) -> list[DialogueTurn]:
        pairs = _DialoguePairs(self.name)
        for record in _read_jsonl(path):
            role = record.get("type")
            message = record.get("message")
            if role not in ("user", "assistant") or not isinstance(message, dict):
                continue
            pairs.add_message(
                role=role,
                text=_content_text(message.get("content"), ("text",)),
                session_id=_first_text(record.get("sessionId"), path.stem),
                timestamp=_first_text(record.get("timestamp")),
                workspace=_first_text(record.get("cwd")) or None,
            )
        return pairs.turns
