"""Cross-platform path normalization and allowlist scope enforcement."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, Sequence

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_GLOB_META = frozenset("*?[")


class PathSecurityError(ValueError):
    """Raised when a path escapes the repository root or uses an unsafe form."""


def _validate_raw_path(raw: str) -> str:
    if "\x00" in raw:
        raise PathSecurityError("Path must not contain NUL bytes.")
    text = raw.strip().replace("\\", "/")
    if not text:
        raise PathSecurityError("Path must not be empty.")
    if text.startswith("/"):
        raise PathSecurityError(f"Absolute or UNC path is not allowed: {raw!r}")
    if _WINDOWS_DRIVE_RE.match(text):
        raise PathSecurityError(f"Windows drive-prefixed path is not allowed: {raw!r}")
    return text


def normalize_rel_path(path: str | Path, *, allow_root: bool = False) -> str:
    """Normalize a repository-relative path to POSIX format and reject escapes."""
    raw = str(path)
    text = _validate_raw_path(raw)

    parts: list[str] = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise PathSecurityError(f"Parent traversal '..' is not allowed: {raw!r}")
        parts.append(segment)

    if not parts:
        if allow_root:
            return "."
        raise PathSecurityError(f"Path resolves to repository root: {raw!r}")

    return "/".join(parts)


def normalize_allow_pattern(pattern: str) -> str:
    """Normalize a scope allowlist entry (exact path, directory prefix, or glob)."""
    text = _validate_raw_path(pattern)
    trailing_slash = text.endswith("/")

    parts: list[str] = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise PathSecurityError(f"Parent traversal '..' is not allowed in pattern: {pattern!r}")
        parts.append(segment)

    if not parts:
        return "."

    normalized = "/".join(parts)
    if trailing_slash and not any(ch in normalized for ch in _GLOB_META):
        return normalized + "/"
    return normalized


def _has_glob_meta(pattern: str) -> bool:
    return any(ch in pattern for ch in _GLOB_META)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX-normalized glob pattern (supporting ``**``) into a regex."""
    regex_parts: list[str] = ["^"]
    i = 0
    n = len(pattern)

    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # Consume '**'
                is_dir_prefix = i + 2 < n and pattern[i + 2] == "/"
                is_preceded_by_slash = i > 0 and pattern[i - 1] == "/"
                if is_dir_prefix:
                    regex_parts.append("(?:.+/)?")
                    i += 3
                elif is_preceded_by_slash and i + 2 == n:
                    # Trailing '/**' already had '/' emitted; require at least one char inside dir
                    regex_parts.append(".+")
                    i += 2
                else:
                    regex_parts.append(".*")
                    i += 2
            else:
                regex_parts.append("[^/]*")
                i += 1
        elif ch == "?":
            regex_parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                regex_parts.append(re.escape(ch))
                i += 1
            else:
                body = pattern[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                elif body.startswith("^"):
                    body = "\\" + body
                regex_parts.append(f"[{body}]")
                i = end + 1
        else:
            regex_parts.append(re.escape(ch))
            i += 1

    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def match_allow_pattern(rel_path: str | Path, pattern: str) -> bool:
    """Return True if *rel_path* falls within normalized *pattern*."""
    norm_path = normalize_rel_path(rel_path, allow_root=False)
    norm_pattern = normalize_allow_pattern(pattern)

    if norm_pattern == ".":
        return True

    if not _has_glob_meta(norm_pattern):
        if norm_pattern.endswith("/"):
            return norm_path.startswith(norm_pattern)
        return norm_path == norm_pattern or norm_path.startswith(norm_pattern + "/")

    return bool(_glob_to_regex(norm_pattern).match(norm_path))


def is_path_allowed(rel_path: str | Path, allow_patterns: Sequence[str]) -> bool:
    """Return True iff *rel_path* matches at least one allow pattern (fail-closed on empty)."""
    if not allow_patterns:
        return False
    return any(match_allow_pattern(rel_path, pattern) for pattern in allow_patterns)


def find_scope_violations(
    changed_paths: Iterable[str | Path],
    allow_patterns: Sequence[str],
) -> list[str]:
    """Return sorted unique normalized paths that are outside *allow_patterns*."""
    violations: set[str] = set()
    for raw_path in changed_paths:
        norm = normalize_rel_path(raw_path, allow_root=False)
        if not is_path_allowed(norm, allow_patterns):
            violations.add(norm)
    return sorted(violations)


def _normalize_windows_extended_prefix(path: Path) -> Path:
    """Remove extended prefixes only from resolved drive and UNC share paths."""
    if os.name != "nt":
        return path
    raw = str(path)
    if not raw.startswith("\\\\?\\"):
        return path

    tail = raw[4:]
    if _WINDOWS_DRIVE_RE.match(tail) and (len(tail) == 2 or tail[2] == "\\"):
        return Path(tail)
    if re.match(r"UNC\\[^\\]+\\[^\\]+", tail, re.IGNORECASE):
        return Path("\\\\" + tail[4:])
    return path


def ensure_within_root(root: Path, target: Path) -> Path:
    """Resolve *target* and ensure it does not escape *root*."""
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    # Concurrent creation can leave only one resolved path with an extended prefix.
    resolved_root = _normalize_windows_extended_prefix(resolved_root)
    resolved_target = _normalize_windows_extended_prefix(resolved_target)
    if not resolved_target.is_relative_to(resolved_root):
        raise PathSecurityError(
            f"Target path {resolved_target} escapes root {resolved_root}."
        )
    return resolved_target
