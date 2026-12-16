"""Collector for Codex CLI rollout logs."""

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


class CodexCollector:
    name = "codex"

    def discover_files(self, source: Path) -> list[Path]:
        return _discover_jsonl_files(source)

    def parse_file(self, path: Path) -> list[DialogueTurn]:
        pairs = _DialoguePairs(self.name)
        session_id = path.stem
        workspace = None

        for record in _read_jsonl(path):
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            record_type = record.get("type")
            if record_type == "session_meta":
                session_id = _first_text(payload.get("id"), session_id)
                workspace = _first_text(payload.get("cwd")) or None
                continue
            if record_type == "event_msg":
                event_type = payload.get("type")
                if event_type not in ("user_message", "agent_message"):
                    continue
                role = "user" if event_type == "user_message" else "assistant"
                text = _first_text(payload.get("message"))
            elif record_type == "response_item":
                role = payload.get("role")
                text = _content_text(payload.get("content"), ("input_text", "output_text", "text"))
            else:
                continue
            pairs.add_message(
                role=role,
                text=text,
                session_id=session_id,
                timestamp=_first_text(record.get("timestamp"), payload.get("timestamp")),
                workspace=workspace,
            )
        return pairs.turns
