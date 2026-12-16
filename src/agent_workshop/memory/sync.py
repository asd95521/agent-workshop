"""Whitelist-based incremental synchronization for memory stores."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from agent_workshop.core.locking import FileLock, atomic_write_text
from agent_workshop.core.paths import (
    PathSecurityError,
    ensure_within_root,
    is_path_allowed,
    normalize_allow_pattern,
    normalize_rel_path,
)
from agent_workshop.core.secret_guard import scan_file, scan_text
from agent_workshop.memory import MemoryError


_MANIFEST = ".sync-manifest.json"
_LOCK = ".sync.lock"
_SKIP_NAMES = frozenset({".git", "__pycache__", _MANIFEST, _LOCK})


class SyncBlockedError(MemoryError):
    """The secret guard did not approve all files in the sync."""


def parse_sources_conf(conf_path: Path) -> list[str]:
    """Read and normalize non-comment allowlist entries from a UTF-8 file."""
    try:
        lines = conf_path.expanduser().read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        raise MemoryError("Could not read the sources configuration as UTF-8.") from None
    return [
        normalize_allow_pattern(line)
        for raw_line in lines
        if (line := raw_line.strip()) and not line.startswith("#")
    ]


def _raise_walk_error(error: OSError) -> None:
    raise error


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _regular_files(root: Path) -> Iterator[Path]:
    for dirpath, dirs, filenames in os.walk(root, onerror=_raise_walk_error):
        directory = Path(dirpath)
        # Prune directory symlinks and Windows junctions before walking descendants.
        ordinary_dirs = []
        for name in sorted(dirs):
            if name.lower() in _SKIP_NAMES:
                continue
            info = (directory / name).lstat()
            if stat.S_ISDIR(info.st_mode) and not _is_reparse_point(info):
                ordinary_dirs.append(name)
        dirs[:] = ordinary_dirs
        for name in sorted(filenames):
            if name.lower() in _SKIP_NAMES:
                continue
            path = directory / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and not _is_reparse_point(info):
                yield path


def _sync_path(root: Path, relative: str) -> Path:
    if relative != normalize_rel_path(relative) or (os.name == "nt" and ":" in relative):
        raise PathSecurityError("Sync paths must use canonical relative file names.")
    path = root / relative
    if ensure_within_root(root, path) != path:
        raise PathSecurityError("Sync paths must not use symbolic links.")
    return path


def _regular_file_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
        raise MemoryError("A sync destination exists and is not a regular file.")
    return True


def _file_record(path: Path) -> dict[str, str | int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return {"sha256": digest.hexdigest(), "size": size}


def _copy_atomically(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with source.open("rb") as incoming, tempfile.NamedTemporaryFile(
            dir=target.parent, delete=False
        ) as outgoing:
            temporary = Path(outgoing.name)
            shutil.copyfileobj(incoming, outgoing)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def verify_sync_manifest(target_dir: Path) -> dict[str, Any]:
    """Compare the manifest's SHA-256 digests to the corresponding target files."""
    result: dict[str, Any] = {
        "valid": False,
        "checked": 0,
        "missing": [],
        "mismatched": [],
        "errors": [],
    }
    root = target_dir.expanduser().resolve()
    try:
        manifest = _sync_path(root, _MANIFEST)
        if not _regular_file_exists(manifest):
            raise FileNotFoundError
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except FileNotFoundError:
        result["errors"].append("Sync manifest is missing.")
        return result
    except (MemoryError, OSError, ValueError):
        result["errors"].append("Could not read a valid sync manifest.")
        return result

    files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(files, dict):
        result["errors"].append("Sync manifest must contain a files object.")
        return result
    for relative, record in sorted(files.items()):
        expected = record.get("sha256") if isinstance(record, dict) else None
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            result["errors"].append("Sync manifest contains an invalid SHA-256 record.")
            continue
        try:
            path = _sync_path(root, relative)
            if any(part.lower() in _SKIP_NAMES for part in Path(relative).parts):
                raise PathSecurityError("Sync manifest refers to a reserved path.")
        except (OSError, PathSecurityError, RuntimeError):
            result["errors"].append("Sync manifest contains an unsafe file path.")
            continue
        result["checked"] += 1
        try:
            if not _regular_file_exists(path):
                result["missing"].append(relative)
            elif _file_record(path)["sha256"] != expected.lower():
                result["mismatched"].append(relative)
        except NotADirectoryError:
            result["missing"].append(relative)
        except MemoryError:
            result["mismatched"].append(relative)
        except OSError:
            result["errors"].append(f"Could not verify {relative!r}.")
    result["valid"] = not (result["missing"] or result["mismatched"] or result["errors"])
    return result


def _stage_files(
    source: Path,
    staging: Path,
    patterns: Sequence[str],
    extra_patterns: Sequence[str],
    extra_blocked_filenames: Sequence[str],
) -> dict[str, dict[str, str | int]]:
    records: dict[str, dict[str, str | int]] = {}
    blocked: list[str] = []
    for path in _regular_files(source):
        relative = path.relative_to(source).as_posix()
        try:
            allowed = is_path_allowed(relative, patterns)
        except re.error:
            raise MemoryError("Invalid sync allowlist glob.") from None
        if not allowed:
            continue
        path = _sync_path(source, relative)
        path_report = scan_text(relative, extra_patterns=extra_patterns)
        label = repr(relative) if path_report.clean else "<sensitive path>"
        snapshot = staging / relative
        try:
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, snapshot)
        except OSError:
            blocked.append(f"{label} (read_error)")
            continue
        report = scan_file(
            snapshot,
            display_path=label,
            extra_patterns=extra_patterns,
            extra_blocked_filenames=extra_blocked_filenames,
        )
        if not (report.clean and path_report.clean):
            rules = {finding.rule for finding in report.findings + path_report.findings}
            if report.errors or path_report.errors:
                rules.add("scan_error")
            blocked.append(f"{label} ({', '.join(sorted(rules))})")
        else:
            records[relative] = _file_record(snapshot)

    if blocked:
        raise SyncBlockedError("Sync blocked by secret guard: " + ", ".join(blocked))
    return records


def sync_memory(
    *,
    source_dir: Path,
    target_dir: Path,
    sources_conf: Path | None = None,
    allow_patterns: Sequence[str] = (),
    allow_delete: bool = False,
    dry_run: bool = False,
    extra_patterns: Sequence[str] = (),
    extra_blocked_filenames: Sequence[str] = (),
) -> dict[str, Any]:
    """Synchronize only allowlisted files after a complete secret-guard preflight."""
    source = source_dir.expanduser().resolve()
    target = target_dir.expanduser().resolve()
    if not source.is_dir():
        raise MemoryError("Sync source must be an existing directory.")
    if target.exists() and not target.is_dir():
        raise MemoryError("Sync target must be a directory.")
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise MemoryError("Sync source and target directories must be disjoint.")

    patterns = parse_sources_conf(sources_conf) if sources_conf is not None else []
    patterns.extend(normalize_allow_pattern(pattern) for pattern in allow_patterns)
    if not patterns:
        raise MemoryError("Sync requires a non-empty allowlist.")
    if not scan_text("", extra_patterns=extra_patterns).clean:
        raise SyncBlockedError("Sync blocked by secret guard: invalid custom regex.")

    # Scan snapshots so changes to active source logs cannot bypass the preflight.
    temp_root = Path(tempfile.gettempdir()).resolve()
    if temp_root.is_relative_to(source) or temp_root.is_relative_to(target):
        raise MemoryError("The temporary directory must be outside the sync source and target.")
    with tempfile.TemporaryDirectory(prefix="agent-workshop-sync-", dir=temp_root) as temp_dir:
        staging = Path(temp_dir)
        records = _stage_files(source, staging, patterns, extra_patterns, extra_blocked_filenames)
        lock_path = _sync_path(target, _LOCK)
        _regular_file_exists(lock_path)
        lock = nullcontext() if dry_run else FileLock(lock_path)
        with lock:
            manifest = _sync_path(target, _MANIFEST)
            _regular_file_exists(manifest)
            destinations = {relative: _sync_path(target, relative) for relative in records}
            synced_paths = set(destinations.values())
            if len(synced_paths) != len(records):
                raise PathSecurityError("Multiple source files map to the same destination.")

            changed: list[str] = []
            for relative, destination in destinations.items():
                if (
                    not _regular_file_exists(destination)
                    or _file_record(destination)["sha256"] != records[relative]["sha256"]
                ):
                    changed.append(relative)
            extras = (
                [path for path in _regular_files(target) if path not in synced_paths]
                if allow_delete and target.is_dir()
                else []
            )

            if not dry_run:
                for relative in changed:
                    _copy_atomically(staging / relative, destinations[relative])
                for path in extras:
                    path.unlink()
                payload = {"files": records, "updated_at": datetime.now(timezone.utc).isoformat()}
                atomic_write_text(
                    manifest, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                )

    return {
        "source_dir": str(source),
        "target_dir": str(target),
        "manifest_path": str(manifest),
        "dry_run": dry_run,
        "matched_files": len(records),
        "copied_files": len(changed),
        "skipped_unchanged": len(records) - len(changed),
        "deleted_files": len(extras),
    }
