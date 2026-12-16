"""Session log collectors for `memory`."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agent_workshop.core.locking import FileLock, atomic_write_text
from agent_workshop.core.paths import ensure_within_root
from agent_workshop.core.secret_guard import redact_text, scan_text
from agent_workshop.memory import MemoryError

from .base import DialogueTurn, LogCollector, strip_system_wrappers
from .claude import ClaudeCollector
from .codex import CodexCollector
from .generic_jsonl import GenericJsonlCollector


_COLLECTORS: dict[str, type[LogCollector]] = {
    "claude": ClaudeCollector,
    "codex": CodexCollector,
    "generic": GenericJsonlCollector,
}

__all__ = [
    "DialogueTurn",
    "LogCollector",
    "CodexCollector",
    "ClaudeCollector",
    "GenericJsonlCollector",
    "get_collector",
    "list_collectors",
    "collect_daily_memory",
]


def list_collectors() -> tuple[str, ...]:
    return tuple(_COLLECTORS)


def get_collector(name: str) -> LogCollector:
    try:
        return _COLLECTORS[name]()
    except KeyError:
        raise MemoryError(f"Unknown collector. Choose from {', '.join(list_collectors())}.") from None


def _daily_date(date_str: str | None) -> str:
    if date_str is None:
        return datetime.now(timezone.utc).date().isoformat()
    try:
        resolved = date.fromisoformat(date_str).isoformat()
    except ValueError:
        raise MemoryError("Collection date must be in YYYY-MM-DD format.") from None
    if date_str != resolved:
        raise MemoryError("Collection date must be in YYYY-MM-DD format.")
    return resolved


def collect_daily_memory(
    *,
    memory_root: Path,
    source: Path,
    collector_name: str,
    date_str: str | None = None,
    mode: str = "redact",
    dry_run: bool = False,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Collect complete dialogue turns into a daily Markdown file."""
    if mode not in ("redact", "block"):
        raise MemoryError("Collection mode must be 'redact' or 'block'.")
    root = memory_root.expanduser().resolve()
    source = source.expanduser()
    if not root.is_dir():
        raise MemoryError("Memory root must be an existing directory.")
    if not source.exists():
        raise MemoryError("Log source does not exist.")

    resolved_date = _daily_date(date_str)
    daily_file = root / "30-daily" / f"{resolved_date}.md"
    if ensure_within_root(root, daily_file) != daily_file:
        raise MemoryError("Daily memory path must not use a symbolic link.")
    collector = get_collector(collector_name)

    if mode == "redact":
        try:
            redact_text("", extra_patterns=extra_patterns)
        except ValueError:
            raise MemoryError("Invalid custom secret-guard regex.") from None
    try:
        turns = [
            turn
            for path in collector.discover_files(source)
            for turn in collector.parse_file(path)
        ]
    except (OSError, UnicodeError):
        raise MemoryError("Could not read session logs as UTF-8.") from None

    summary: dict[str, Any] = {
        "daily_file": str(daily_file),
        "collector": collector.name,
        "mode": mode,
        "dry_run": dry_run,
        "parsed_turns": len(turns),
        "added_turns": 0,
        "skipped_duplicates": 0,
        "blocked_turns": 0,
        "findings": [],
    }

    def append_entries() -> None:
        if ensure_within_root(root, daily_file) != daily_file:
            raise MemoryError("Daily memory path must not use a symbolic link.")
        try:
            with daily_file.open(encoding="utf-8", newline="") as handle:
                existing = handle.read()
        except FileNotFoundError:
            existing = ""

        seen = set(existing.splitlines())
        entries: list[str] = []
        for raw_turn in turns:
            user = strip_system_wrappers(raw_turn.user_text)
            assistant = strip_system_wrappers(raw_turn.assistant_text)
            if not user or not assistant:
                continue
            turn = replace(raw_turn, user_text=user, assistant_text=assistant)
            session_id = turn.session_id
            if session_id.splitlines() != [session_id] or "<" in session_id or ">" in session_id:
                summary["blocked_turns"] += 1
                summary["findings"].append({"rule": "invalid_session_id"})
                continue
            marker = f"<!-- turn-hash: {turn.source_agent}:{session_id}:{turn.turn_hash()} -->"
            if marker in seen:
                summary["skipped_duplicates"] += 1
                continue
            seen.add(marker)

            if mode == "redact":
                user = redact_text(user, extra_patterns=extra_patterns)
                assistant = redact_text(assistant, extra_patterns=extra_patterns)
            timestamp = " ".join(turn.timestamp_utc.splitlines())
            heading = f"### {turn.source_agent}" + (f" · {timestamp}" if timestamp else "")
            entry = f"{marker}\n{heading}\n\n**User**\n\n{user}\n\n**Assistant**\n\n{assistant}"
            report = scan_text(entry, extra_patterns=extra_patterns)
            if not report.clean:
                summary["blocked_turns"] += 1
                summary["findings"].extend(asdict(finding) for finding in report.findings)
                if report.errors:
                    summary["findings"].append({"rule": "scan_error"})
                continue
            entries.append(entry)

        summary["added_turns"] = len(entries)
        if entries and not dry_run:
            existing = existing or f"# Daily Memory {resolved_date}\n"
            separator = "\n" if existing.endswith("\n") else "\n\n"
            atomic_write_text(daily_file, existing + separator + "\n\n".join(entries) + "\n")

    if turns:
        if dry_run:
            append_entries()
        else:
            # Share the write lock with sync when the memory store is a sync destination.
            lock_path = root / ".sync.lock"
            if ensure_within_root(root, lock_path) != lock_path:
                raise MemoryError("Memory lock path must not use a symbolic link.")
            with FileLock(lock_path):
                append_entries()
    return summary
