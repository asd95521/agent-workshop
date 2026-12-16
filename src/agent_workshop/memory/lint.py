"""Integrity, link, size, schema, and boundary linter for layered memory stores."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from agent_workshop.core.paths import PathSecurityError, ensure_within_root
from agent_workshop.memory import MemoryError

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://|^mailto:", re.IGNORECASE)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True)
class LintIssue:
    path: str
    line: int | None
    code: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "line": self.line,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass(frozen=True)
class LintReport:
    memory_root: str
    checked_files: int
    broken_links: tuple[LintIssue, ...] = ()
    oversized_files: tuple[LintIssue, ...] = ()
    schema_errors: tuple[LintIssue, ...] = ()
    boundary_errors: tuple[LintIssue, ...] = ()

    @property
    def clean(self) -> bool:
        return (
            not self.broken_links
            and not self.oversized_files
            and not self.schema_errors
            and not self.boundary_errors
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "clean": self.clean,
            "memory_root": self.memory_root,
            "checked_files": self.checked_files,
            "broken_links": [i.to_dict() for i in self.broken_links],
            "oversized_files": [i.to_dict() for i in self.oversized_files],
            "schema_errors": [i.to_dict() for i in self.schema_errors],
            "boundary_errors": [i.to_dict() for i in self.boundary_errors],
        }


def _has_h1(text: str) -> bool:
    return any(re.match(r"^\s*#\s+\S+", line) for line in text.splitlines())


def _iter_non_code_lines(text: str) -> Iterable[tuple[int, str]]:
    in_fence = False
    fence_char = ""
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_char = marker
                continue
            if stripped.startswith(fence_char):
                in_fence = False
                fence_char = ""
                continue
        if in_fence:
            continue
        cleaned = _INLINE_CODE_RE.sub("", raw_line)
        yield line_no, cleaned


def _strip_link_decorators(raw_target: str, *, is_wiki: bool) -> str:
    target = raw_target.strip()
    if is_wiki:
        target = target.split("|", 1)[0].strip()
    else:
        if target.startswith("<") and ">" in target:
            target = target[1 : target.index(">")].strip()
        elif " " in target:
            target = target.split(" ", 1)[0].strip()
    target = target.split("#", 1)[0].strip()
    return target


def _resolve_target(
    *,
    memory_root: Path,
    source_file: Path,
    raw_target: str,
    is_wiki: bool,
) -> tuple[Path | None, str | None]:
    """Return (resolved_existing_or_expected_path, boundary_error_message)."""
    target = _strip_link_decorators(raw_target, is_wiki=is_wiki)
    if not target or _SCHEME_RE.match(target):
        return None, None

    norm_sep = target.replace("\\", "/")
    if norm_sep.startswith("/") or _WIN_DRIVE_RE.match(target):
        return None, f"Absolute link target {raw_target!r} escapes memory_root."

    candidate_names = [target]
    if is_wiki and not target.endswith(".md"):
        candidate_names.append(f"{target}.md")

    base_dirs = [source_file.parent]
    if is_wiki:
        base_dirs.extend([memory_root, memory_root / "50-projects"])

    checked_candidates: list[Path] = []
    for base_dir in base_dirs:
        for cand in candidate_names:
            try:
                resolved = ensure_within_root(memory_root, base_dir / cand)
            except PathSecurityError as exc:
                return None, str(exc)
            checked_candidates.append(resolved)
            if resolved.exists():
                return resolved, None

    return checked_candidates[0] if checked_candidates else None, None


def lint_memory(
    *,
    memory_root: Path,
    max_index_lines: int = 80,
    max_card_lines: int = 250,
    max_file_bytes: int = 65536,
    strict: bool = False,
) -> LintReport:
    """Validate structure, links, sizes, and path boundaries of *memory_root*."""
    root = Path(memory_root).expanduser().resolve()
    if not root.is_dir():
        raise MemoryError(f"Memory root directory does not exist: {root}")

    broken_links: list[LintIssue] = []
    oversized_files: list[LintIssue] = []
    schema_errors: list[LintIssue] = []
    boundary_errors: list[LintIssue] = []

    required_files = ("00-index.md", "10-preferences.md", "20-projects.md")
    for req in required_files:
        req_path = root / req
        if not req_path.is_file():
            schema_errors.append(
                LintIssue(
                    path=req,
                    line=None,
                    code="missing_required_file",
                    severity="error",
                    message=f"Required entry file '{req}' is missing.",
                )
            )

    if strict:
        for req_dir in ("30-daily", "40-weekly", "50-projects"):
            if not (root / req_dir).is_dir():
                schema_errors.append(
                    LintIssue(
                        path=req_dir,
                        line=None,
                        code="missing_required_dir",
                        severity="error",
                        message=f"Required directory '{req_dir}/' is missing in strict mode.",
                    )
                )

    md_files = sorted(root.rglob("*.md"))
    for md_file in md_files:
        rel_posix = md_file.relative_to(root).as_posix()
        try:
            raw_bytes = md_file.read_bytes()
        except OSError as exc:
            schema_errors.append(
                LintIssue(
                    path=rel_posix,
                    line=None,
                    code="unreadable_file",
                    severity="error",
                    message=f"Failed to read file: {exc}",
                )
            )
            continue

        if len(raw_bytes) > max_file_bytes:
            oversized_files.append(
                LintIssue(
                    path=rel_posix,
                    line=None,
                    code="max_file_bytes_exceeded",
                    severity="error",
                    message=f"File size {len(raw_bytes)} bytes exceeds limit {max_file_bytes}.",
                )
            )

        text = raw_bytes.decode("utf-8", errors="replace")
        line_count = len(text.splitlines())

        if rel_posix == "00-index.md":
            if line_count > max_index_lines:
                oversized_files.append(
                    LintIssue(
                        path=rel_posix,
                        line=None,
                        code="index_line_limit_exceeded",
                        severity="error",
                        message=f"Index has {line_count} lines (limit: {max_index_lines}).",
                    )
                )
            if not _has_h1(text):
                schema_errors.append(
                    LintIssue(
                        path=rel_posix,
                        line=None,
                        code="missing_h1_heading",
                        severity="error",
                        message="00-index.md must contain a top-level '# ' heading.",
                    )
                )
        elif rel_posix.startswith("50-projects/"):
            if line_count > max_card_lines:
                oversized_files.append(
                    LintIssue(
                        path=rel_posix,
                        line=None,
                        code="card_line_limit_exceeded",
                        severity="error",
                        message=f"Project card has {line_count} lines (limit: {max_card_lines}).",
                    )
                )
            if not _has_h1(text):
                schema_errors.append(
                    LintIssue(
                        path=rel_posix,
                        line=None,
                        code="missing_h1_heading",
                        severity="error",
                        message="Project card must contain a top-level '# ' heading.",
                    )
                )

        for line_no, clean_line in _iter_non_code_lines(text):
            for is_wiki, pattern in ((False, _MD_LINK_RE), (True, _WIKI_LINK_RE)):
                for match in pattern.finditer(clean_line):
                    raw_target = match.group(1)
                    resolved, b_err = _resolve_target(
                        memory_root=root,
                        source_file=md_file,
                        raw_target=raw_target,
                        is_wiki=is_wiki,
                    )
                    if b_err is not None:
                        boundary_errors.append(
                            LintIssue(
                                path=rel_posix,
                                line=line_no,
                                code="link_escapes_memory_root",
                                severity="error",
                                message=b_err,
                            )
                        )
                    elif resolved is not None and not resolved.exists():
                        broken_links.append(
                            LintIssue(
                                path=rel_posix,
                                line=line_no,
                                code="broken_link",
                                severity="error",
                                message=f"Target {raw_target!r} does not exist.",
                            )
                        )

    return LintReport(
        memory_root=str(root),
        checked_files=len(md_files),
        broken_links=tuple(broken_links),
        oversized_files=tuple(oversized_files),
        schema_errors=tuple(schema_errors),
        boundary_errors=tuple(boundary_errors),
    )
