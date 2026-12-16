"""Collector for paired and role-based JSONL logs."""

from __future__ import annotations

from pathlib import Path

from .base import DialogueTurn, _DialoguePairs, _discover_jsonl_files, _first_text, _read_jsonl


class GenericJsonlCollector:
    name = "generic"

    def discover_files(self, source: Path) -> list[Path]:
        return _discover_jsonl_files(source)

    def parse_file(self, path: Path) -> list[DialogueTurn]:
        pairs = _DialoguePairs(self.name)
        for record in _read_jsonl(path):
            session_id = _first_text(record.get("session_id"), path.stem)
            timestamp = _first_text(record.get("timestamp_utc"), record.get("timestamp"))
            workspace = _first_text(record.get("workspace_hint"), record.get("cwd")) or None
            user = _first_text(record.get("user_text"), record.get("user"))
            assistant = _first_text(record.get("assistant_text"), record.get("assistant"))
            if user and assistant:
                pairs.turns.append(
                    DialogueTurn(self.name, session_id, timestamp, workspace, user, assistant)
                )
            else:
                pairs.add_message(
                    role=record.get("role"),
                    text=_first_text(record.get("content"), record.get("text")),
                    session_id=session_id,
                    timestamp=timestamp,
                    workspace=workspace,
                )
        return pairs.turns
