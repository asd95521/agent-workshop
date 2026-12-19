"""Atomic inbox items with a disposable, verified metadata index."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_workshop.core.config import default_state_dir
from agent_workshop.core.locking import FileLock, FileLockError, atomic_write_text
from agent_workshop.roles import is_valid_definition_name

from . import JobsError
from .pair_coverage import report_view
from .registry import _managed, require_clean_job_text

_LOG = logging.getLogger(__name__)
_ITEM_ID = re.compile(r"inbox-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}")
_STATUSES = ("unread", "read", "resolved", "archived")
_SEVERITIES = ("action_required", "attention", "clean")
_REVIEW_STAGES = ("reviewed", "review_failed")
_METADATA = (
    "item_id", "run_id", "job_id", "job_name", "scope", "owner_key", "created_at",
    "updated_at", "severity", "status", "review_stage", "title", "summary",
)


def _state_root(state_dir: Path | None) -> Path:
    root = default_state_dir() if state_dir is None else Path(state_dir)
    root = root.expanduser().absolute()
    # Check the state directory itself before resolving it. _managed converts RolesError.
    return _managed(root.parent, root).resolve()


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield key
            yield from _strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _strings(child)


def _checked_json(value: Any, label: str, extra_patterns: Sequence[str]) -> str:
    """Scan the exact encoding and decoded fields (JSON can escape credential quotes)."""
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n"
        text.encode("utf-8")  # Escaped, unpaired surrogates can survive json.loads.
        decoded = "\n".join(_strings(value))
    except (TypeError, ValueError, RecursionError) as exc:
        raise JobsError(f"Invalid JSON data for {label}.") from exc
    require_clean_job_text(text, label, extra_patterns=extra_patterns)
    require_clean_job_text(decoded, label, extra_patterns=extra_patterns)
    return text


def _string_list(values: Sequence[str], label: str) -> list[str]:
    if (isinstance(values, (str, bytes)) or not isinstance(values, Sequence)
            or any(not isinstance(v, str) or not v.strip() for v in values)):
        raise JobsError(f"{label} must be a list of non-empty strings.")
    return list(values)


@contextmanager
def _locked_inbox(root: Path) -> Iterator[None]:
    """Lock order is run.lock -> inbox.lock -> cursor.lock. Never re-enter a lock."""
    directory = _managed(root, root / "inbox")
    lock = _managed(root, directory / "inbox.lock")
    try:
        with FileLock(lock):
            _managed(root.parent, root)
            _managed(root, directory)
            _managed(root, directory / "items")
            yield
    except (OSError, FileLockError, UnicodeError) as exc:
        raise JobsError("Could not lock or access the inbox.") from exc


def _item_path(root: Path, item_id: str) -> Path:
    if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
        raise JobsError("Invalid inbox item_id.")
    return _managed(root, root / "inbox" / "items" / f"{item_id}.json")


def _validate_item(item: dict[str, Any], item_id: str) -> None:
    if (
        not isinstance(item, dict) or item.get("item_id") != item_id
        or not all(isinstance(item.get(k), str) for k in _METADATA)
        or not is_valid_definition_name(item["job_id"])
        or item["scope"] not in ("project", "user") or not item["owner_key"].strip()
        or not item["run_id"].strip() or item["status"] not in _STATUSES
        or item["severity"] not in _SEVERITIES
        or item["review_stage"] not in ("static_only", *_REVIEW_STAGES)
        or not isinstance(item.get("report"), dict)
        or not isinstance(item.get("conversation_prompt"), str)
        or not isinstance(item.get("branch_reviews"), list)
        or not all(isinstance(r, dict) for r in item["branch_reviews"])
    ):
        raise JobsError("Invalid or mismatched inbox item.")
    for key in ("recalled_lesson_ids", "cited_lesson_ids", "recommended_actions"):
        _string_list(item.get(key), key)


def _read_item_unlocked(root: Path, item_id: str) -> dict[str, Any]:
    return _read_item_file(_item_path(root, item_id))


def _read_item_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise JobsError("Inbox item not found.")
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise JobsError("Invalid inbox item JSON.") from exc
    _validate_item(item, path.stem)
    return item


def _metadata(item: dict[str, Any]) -> dict[str, str]:
    return {key: item[key] for key in _METADATA}


def _index_text(rows: list[dict[str, str]], extra_patterns: Sequence[str]) -> str:
    return _checked_json({"version": "v1", "items": rows}, "inbox index", extra_patterns)


def _item_text(item: dict[str, Any], extra_patterns: Sequence[str]) -> str:
    """Check both encodings of the pending item without applying its policy to other owners."""
    body = _checked_json(item, "inbox item", extra_patterns)
    if extra_patterns:
        _index_text([_metadata(item)], extra_patterns)
    return body


def _rebuild_index_unlocked(
    root: Path, pending: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Derive all rows from authoritative files, optionally staging one replacement."""
    directory = _managed(root, root / "inbox" / "items")
    rows = []
    if directory.exists():
        for path in directory.iterdir():
            if path.suffix != ".json":
                continue
            if pending is not None and path.stem == pending["item_id"]:
                continue
            if not _ITEM_ID.fullmatch(path.stem):
                _LOG.warning("Skipping inbox item with invalid filename.")
                continue
            # Keep path security failures fatal even when recovering a damaged index.
            checked = _managed(root, path)
            try:
                row = _metadata(_read_item_file(checked))
                _index_text([row], ())  # Isolate invalid metadata before combining rows.
            except (JobsError, OSError, UnicodeError, ValueError):
                _LOG.warning("Skipping invalid inbox item: %s", path.name)
                continue
            rows.append(row)
    if pending is not None:
        rows.append(_metadata(pending))
    return sorted(rows, key=lambda row: row["item_id"], reverse=True)


def _load_index_unlocked(
    root: Path, matches: Callable[[dict[str, str]], bool], extra_patterns: Sequence[str],
) -> list[dict[str, str]]:
    path = _managed(root, root / "inbox" / "index.json")
    rows = _rebuild_index_unlocked(root)
    selected = [row for row in rows if matches(row)]
    # Apply the caller's policy before repair, without scanning other owners' rows.
    if extra_patterns and selected:
        _index_text(selected, extra_patterns)
    text = _index_text(rows, ())
    # Rewrite only the returned metadata, after serializing the untouched index.
    for row in selected:
        if "组配对冲突" in row["summary"]:
            row["summary"] = re.sub(
                r"(?<=，)\d+ 组配对冲突(?=，)", "旧版配对摘要待核对，请查看详情",
                row["summary"], count=1,
            )
            _index_text([row], extra_patterns)
    # Comparing canonical bytes also catches valid but stale JSON and invalid UTF-8.
    if not path.exists() or path.read_bytes() != text.encode("utf-8"):
        atomic_write_text(path, text)
    return selected


def _save_item_unlocked(
    root: Path, item: dict[str, Any], extra_patterns: Sequence[str], *, new_body: str | None = None,
) -> dict[str, Any]:
    path = _item_path(root, item["item_id"])
    if new_body is not None and path.exists():
        raise JobsError("Inbox item already exists.")
    body = new_body or _item_text(item, extra_patterns)
    view = report_view(item) if new_body is None else item
    if view is not item:
        _checked_json(view, "inbox report view", extra_patterns)
    index = _managed(root, root / "inbox" / "index.json")
    rows = _rebuild_index_unlocked(root, item)
    metadata = _index_text(rows, ())
    atomic_write_text(path, body)
    atomic_write_text(index, metadata)
    return view


def _insert_item(
    root: Path, fields: dict[str, Any], extra_patterns: Sequence[str],
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    item_id = f"inbox-{now:%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:8]}"
    item = {
        **fields, "item_id": item_id, "created_at": now.isoformat(), "updated_at": now.isoformat(),
        "status": "unread", "review_stage": "static_only", "branch_reviews": [],
        "cited_lesson_ids": [],
    }
    _validate_item(item, item_id)
    # FileLock creates its parent. Reject even index-only patterns before first use.
    body = _item_text(item, extra_patterns)
    with _locked_inbox(root):
        return _save_item_unlocked(root, item, extra_patterns, new_body=body)


def create_inbox_item(
    *, job_id: str, job_name: str, scope: str, owner_key: str, run_id: str, severity: str,
    title: str, summary: str, report: dict[str, Any], recalled_lesson_ids: Sequence[str] = (),
    conversation_prompt: str = "", recommended_actions: Sequence[str] = (),
    state_dir: Path | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Create an unread static report, independent of later semantic reviews."""
    return _insert_item(_state_root(state_dir), {
        "job_id": job_id, "job_name": job_name, "scope": scope, "owner_key": owner_key,
        "run_id": run_id, "severity": severity, "title": title, "summary": summary,
        "report": report, "conversation_prompt": conversation_prompt,
        "recalled_lesson_ids": _string_list(recalled_lesson_ids, "recalled_lesson_ids"),
        "recommended_actions": _string_list(recommended_actions, "recommended_actions"),
    }, extra_patterns)


def _filtered_unlocked(
    root: Path, scope: str | None, owner_key: str | None, extra_patterns: Sequence[str],
    owner_keys: Collection[str] | None = None,
) -> list[dict[str, str]]:
    if scope not in (None, "user", "project"):
        raise JobsError("Invalid inbox scope.")
    if isinstance(owner_keys, (str, bytes)):
        raise JobsError("Expected a collection of inbox owner keys.")

    def matches(row: dict[str, str]) -> bool:
        return (
            (scope is None or row["scope"] == scope)
            and (owner_key is None or row["owner_key"] == owner_key)
            and (owner_keys is None or row["owner_key"] in owner_keys)
        )

    return _load_index_unlocked(root, matches, extra_patterns)


def _counts(rows: Sequence[dict[str, str]]) -> dict[str, int]:
    counts = {status: 0 for status in _STATUSES}
    counts.update(total=len(rows), action_required=0)
    for row in rows:
        counts[row["status"]] += 1
        counts["action_required"] += row["severity"] == "action_required"
    return counts


def inbox_overview(
    *, scope: str | None, owner_keys: Collection[str] | None,
    state_dir: Path, extra_patterns: Sequence[str],
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Return the first Studio page and totals from the same validated inbox snapshot."""
    root = _state_root(state_dir)
    with _locked_inbox(root):
        rows = _filtered_unlocked(root, scope, None, extra_patterns, owner_keys)
        return rows[:20], _counts(rows)


def list_inbox_items(
    *, status: str | None = None, job_id: str | None = None, scope: str | None = None,
    owner_key: str | None = None, owner_keys: Collection[str] | None = None,
    limit: int = 50, offset: int = 0,
    state_dir: Path | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Return a newest-first metadata page, with the total before pagination."""
    if status is not None and status not in _STATUSES:
        raise JobsError("Invalid inbox status.")
    if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
        raise JobsError("Expected a positive limit and non-negative offset.")
    root = _state_root(state_dir)
    with _locked_inbox(root):
        rows = [
            row for row in _filtered_unlocked(root, scope, owner_key, extra_patterns, owner_keys)
            if (status is None or row["status"] == status)
            and (job_id is None or row["job_id"] == job_id)
        ]
    return {"items": rows[offset:offset + limit], "total": len(rows),
            "limit": limit, "offset": offset}


def get_inbox_item(
    item_id: str, *, state_dir: Path | None = None, extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    root = _state_root(state_dir)
    with _locked_inbox(root):
        item = _read_item_unlocked(root, item_id)
    _checked_json(item, "inbox item", extra_patterns)
    view = report_view(item)
    if view is not item:
        _checked_json(view, "inbox report view", extra_patterns)
    return view


def mark_inbox_item(
    item_id: str, *, status: str, state_dir: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    if status not in _STATUSES:
        raise JobsError("Invalid inbox status.")
    root = _state_root(state_dir)
    with _locked_inbox(root):
        item = _read_item_unlocked(root, item_id)
        item.update(status=status, updated_at=datetime.now(timezone.utc).isoformat())
        return _save_item_unlocked(root, item, extra_patterns)


def _validated_reviews(
    report: dict[str, Any], expected: Mapping[str, str], reviews: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if (not isinstance(expected, Mapping) or not isinstance(reviews, Sequence)
            or isinstance(reviews, (str, bytes))):
        raise JobsError("Invalid expected_branch_oids or branch_reviews.")
    branches = report.get("branches")
    if not isinstance(branches, list):
        raise JobsError("Missing report branches.")
    tips = {}
    for branch in branches:
        if (not isinstance(branch, dict) or not isinstance(branch.get("branch"), str)
                or not isinstance(branch.get("head_oid"), str) or not branch["head_oid"]
                or branch["branch"] in tips):
            raise JobsError("Invalid branch in inbox report.")
        tips[branch["branch"]] = branch["head_oid"]
    validated = []
    for review in reviews:
        if not isinstance(review, Mapping) or not all(
            isinstance(review.get(k), str) and review[k].strip()
            for k in ("branch", "opinion", "reason")
        ):
            raise JobsError("Review requires branch, opinion and reason.")
        name = review["branch"]
        if name not in tips or expected.get(name) != tips[name]:
            raise JobsError("Review branch OID does not match this report.")
        if review.keys() - {"branch", "opinion", "reason", "cited_lesson_ids", "uncertainties"}:
            raise JobsError("Unexpected branch review field.")
        entry = dict(review)
        for key in ("cited_lesson_ids", "uncertainties"):
            if key in entry:
                entry[key] = _string_list(entry[key], key)
        validated.append(entry)
    return validated


def append_review(
    item_id: str, *, run_id: str, expected_branch_oids: Mapping[str, str],
    branch_reviews: Sequence[Mapping[str, Any]], review_stage: str = "reviewed",
    summary_note: str | None = None, state_dir: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Attach opinions to the exact inspected run and branch heads, preserving read status."""
    if review_stage not in _REVIEW_STAGES or (review_stage == "reviewed" and not branch_reviews):
        raise JobsError("Invalid review stage or empty review.")
    if summary_note is not None and not isinstance(summary_note, str):
        raise JobsError("summary_note must be text.")
    root = _state_root(state_dir)
    with _locked_inbox(root):
        item = _read_item_unlocked(root, item_id)
        if item["run_id"] != run_id:
            raise JobsError("Review run_id does not match this report.")
        entries = _validated_reviews(item["report"], expected_branch_oids, branch_reviews)
        item["branch_reviews"].extend(entries)
        cited = list(item["cited_lesson_ids"])
        for entry in entries:
            cited.extend(entry.get("cited_lesson_ids", ()))
        item["cited_lesson_ids"] = list(dict.fromkeys(cited))
        if summary_note:
            item["summary"] += "\n" + summary_note
        item.update(review_stage=review_stage, updated_at=datetime.now(timezone.utc).isoformat())
        return _save_item_unlocked(root, item, extra_patterns)


def inbox_summary(
    *, scope: str | None = None, owner_key: str | None = None,
    owner_keys: Collection[str] | None = None, state_dir: Path | None = None,
    extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    root = _state_root(state_dir)
    with _locked_inbox(root):
        rows = _filtered_unlocked(root, scope, owner_key, extra_patterns, owner_keys)
    return _counts(rows)


def notify_desktop(title: str, message: str, *, enabled: bool = True) -> dict[str, Any]:
    """Best-effort local notification. Never execute report text as shell code."""
    if not enabled:
        return {"sent": False, "reason": "disabled"}
    try:
        require_clean_job_text(title, "notification title")
        require_clean_job_text(message, "notification message")
        if os.name == "nt":
            script = (
                "$ErrorActionPreference='Stop';"
                "$mgr=[Windows.UI.Notifications.ToastNotificationManager,"
                "Windows.UI.Notifications,ContentType=WindowsRuntime];"
                "$type=[Windows.UI.Notifications.ToastTemplateType,"
                "Windows.UI.Notifications,ContentType=WindowsRuntime]::ToastText02;"
                "$xml=$mgr::GetTemplateContent($type);"
                "$xml.GetElementsByTagName('text')[0].InnerText=$env:AW_TITLE;"
                "$xml.GetElementsByTagName('text')[1].InnerText=$env:AW_MESSAGE;"
                "$mgr::CreateToastNotifier('Agent Workshop').Show("
                "[Windows.UI.Notifications.ToastNotification,"
                "Windows.UI.Notifications,ContentType=WindowsRuntime]::new($xml))"
            )
            system = Path(os.environ["SystemRoot"]) / "System32"
            shell = system / "WindowsPowerShell/v1.0/powershell.exe"
            cmd = [str(shell), "-NoProfile", "-NonInteractive", "-Command", script]
            subprocess.run(cmd, env={**os.environ, "AW_TITLE": title, "AW_MESSAGE": message},
                           creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True,
                           timeout=2, check=True)
        else:
            subprocess.run(["notify-send", "--", title, message], capture_output=True,
                           timeout=2, check=True)
    except Exception:
        return {"sent": False, "reason": "unavailable"}
    return {"sent": True}
