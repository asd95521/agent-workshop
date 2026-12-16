"""Local, bounded receipts for real CLI/MCP routes. Rule previews never write here."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_workshop.core.locking import FileLock, FileLockError, atomic_write_text
from agent_workshop.core.paths import _normalize_windows_extended_prefix
from agent_workshop.roles import RolesError
from agent_workshop.roles.registry import _managed_path, check_role_content, resolve_scope_root
from agent_workshop.roles.session import route_session


HISTORY_LIMIT = 100
_DECISIONS = (
    "recommend", "none", "excluded", "mention", "uncertain", "mismatch", "workspace_only",
    "tie", "sticky", "suppressed", "rules_only", "activated",
)
_SIGNALS = ("keywords", "when", "file_glob", "workspace")
_CLIENTS = ("codex", "antigravity", "other")


def _history_path(state_dir: Path, project_root: Path, user_root: Path | None) -> Path:
    user = resolve_scope_root("user", user_root=user_root)
    namespace = "\0".join(
        os.path.normcase(str(_normalize_windows_extended_prefix(p.resolve())))
        for p in (project_root.expanduser(), user)
    )
    key = hashlib.sha256(namespace.encode()).hexdigest()[:24]
    root = state_dir.expanduser().absolute()
    _managed_path(root.parent, root)
    directory = _managed_path(root, root / "routing")
    return _managed_path(root, directory / f"{key}.json")


def _valid_entry(row: Any) -> bool:
    # Never relay arbitrary strings or additional fields from an edited state file.
    return (
        isinstance(row, dict)
        and row.keys() == {"time", "client", "chat", "first", "signals", "decision", "target"}
        and isinstance(row["time"], str)
        and len(row["time"]) == 20 and row["time"].endswith("Z")
        and datetime.fromisoformat(row["time"][:-1]).isoformat() + "Z" == row["time"]
        and row["client"] in _CLIENTS and row["decision"] in _DECISIONS
        and isinstance(row["chat"], str) and re.fullmatch("[a-f0-9]{12}", row["chat"])
        and isinstance(row["signals"], list) and len(row["signals"]) <= len(_SIGNALS)
        and all(value in _SIGNALS for value in row["signals"])
        and all(value is None or (
            isinstance(value, str) and re.fullmatch(r"(role|team):[a-z0-9][a-z0-9_-]{0,63}", value)
        ) for value in (row["first"], row["target"]))
    )


def _entries(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        if not path.is_file() or path.stat().st_size > 128 * 1024:
            raise ValueError
        data = json.loads(path.read_bytes().decode("utf-8"))
        if not isinstance(data, list) or len(data) > HISTORY_LIMIT or not all(map(_valid_entry, data)):
            raise ValueError
        return data
    except (ValueError, RecursionError) as exc:
        raise RolesError("Invalid routing history. Original file preserved.") from exc


def read_history(state_dir: Path, project_root: Path, user_root: Path | None) -> dict[str, Any]:
    path = _history_path(state_dir, project_root, user_root)
    return {"entries": _entries(path), "limit": HISTORY_LIMIT}


def _label(item: dict[str, Any] | None) -> str | None:
    return f"{item['target_type']}:{item['name']}" if item else None


def _record(path: Path, result: dict[str, Any], client: str, handle: str) -> None:
    first = next(iter(result["candidates"]), None)
    decision = result.get("decision", "rules_only")
    target = None
    if result["activated"]:
        decision, target = "activated", result
    elif result["active_sticky"]:
        decision, target = "sticky", result["active_session"]
    elif result["suppressed"]:
        decision = "suppressed"
    elif decision == "recommend":
        target = result["recommended"]
    chat = hashlib.sha256(f"{path.stem}\0{client}\0{handle}".encode()).hexdigest()[:12]
    lock = _managed_path(path.parent, path.with_suffix(".lock"))
    with FileLock(lock, timeout=0.5):
        _managed_path(path.parent, path)
        rows = _entries(path)
        row = {
            "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "client": client if client in _CLIENTS else "other", "chat": chat,
            "first": _label(first), "signals": first["matched_signals"] if first else [],
            "decision": decision, "target": _label(target),
        }
        if not _valid_entry(row):
            raise RolesError("Invalid routing receipt.")
        atomic_write_text(path, json.dumps([row, *rows[:HISTORY_LIMIT - 1]]) + "\n")


def route_interaction(
    *, state_dir: Path, project_root: Path, user_root: Path | None, **arguments: Any,
) -> dict[str, Any]:
    """Do not log errors, raw inputs or rendered prompts. History is best effort."""
    result = route_session(
        state_dir=state_dir, project_root=project_root, user_root=user_root, **arguments,
    )
    check_role_content(result, arguments.get("extra_patterns", ()))
    try:
        path = _history_path(state_dir, project_root, user_root)
        _record(path, result, arguments["client_id"], arguments["session_handle"])
    except (RolesError, OSError, FileLockError, ValueError):
        result["history_recorded"] = False
        result["route_summary"] += "｜历史未写入"
    # Legacy diagnostic callers retain the full ranking. For host decisions send
    # only a receipt and target identities, never a duplicate candidate list.
    if "decision" in result:
        del result["candidates"]
        for field in ("active_session", "recommended"):
            if item := result.get(field):
                result[field] = {key: item[key] for key in ("target_type", "name", "scope")}
    return result
