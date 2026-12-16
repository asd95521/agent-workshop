"""Fail-closed secret, credential file, and sensitive pattern scanner."""

from __future__ import annotations

import codecs
import fnmatch
import os
import re
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from agent_workshop.core.paths import match_allow_pattern

DEFAULT_SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "dist",
        "build",
        ".eggs",
    }
)

ALLOWED_ENV_EXAMPLES = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
    }
)

BLOCKED_EXACT_FILENAMES = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "auth.json",
        "credentials.json",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "cookies.sqlite",
    }
)

BLOCKED_EXTENSIONS = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".sqlite",
        ".sqlite3",
        ".db",
    }
)

_PLACEHOLDER_TOKENS = (
    "example",
    "placeholder",
    "changeme",
    "change_me",
    "dummy",
    "sample",
    "your_",
    "replace_me",
    "redacted",
    "xxxx",
    "****",
)


@dataclass(frozen=True)
class SecretFinding:
    """Single secret-guard hit. Never stores plaintext secret values."""

    path: str
    line: int | None
    rule: str
    severity: str
    message: str


@dataclass(frozen=True)
class GuardReport:
    """Result of scanning text, a file, or a directory."""

    scanned_files: int
    findings: tuple[SecretFinding, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.findings and not self.errors

    def to_dict(self) -> dict[str, object]:
        return {
            "clean": self.clean,
            "scanned_files": self.scanned_files,
            "findings": [
                {
                    "path": f.path,
                    "line": f.line,
                    "rule": f.rule,
                    "severity": f.severity,
                    "message": f.message,
                }
                for f in self.findings
            ],
            "errors": list(self.errors),
        }


_BUILTIN_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "private_key_block",
        "high",
        re.compile(
            r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
        ),
    ),
    (
        "aws_access_key",
        "high",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "github_token",
        "high",
        re.compile(
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
        ),
    ),
    (
        "anthropic_key",
        "high",
        re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "openai_like_key",
        "high",
        re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "google_api_key",
        "high",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ),
    (
        "slack_token",
        "high",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ),
    (
        "bearer_jwt",
        "high",
        re.compile(
            r"\bBearer\s+eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
            r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
        ),
    ),
    (
        "credential_url",
        "high",
        re.compile(
            r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/:@\"'`]+:([^\s/@\"'`]{3,})@[^\s/\"'`]+"
        ),
    ),
    (
        "generic_secret_assignment",
        "medium",
        re.compile(
            r"(?i)\b(?:api_?key|secret_?key|access_?token|auth_?token|"
            r"client_?secret|private_?key|password|passwd|pwd)\b"
            r"\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']"
        ),
    ),
)


def _is_placeholder(candidate: str) -> bool:
    lowered = candidate.strip().lower()
    if not lowered:
        return True
    if lowered.startswith(("<", "${", "{{", "$")):
        return True
    if set(lowered) <= {"x", "*", "-", "_", "."}:
        return True
    return any(token in lowered for token in _PLACEHOLDER_TOKENS)


def _compile_extra_patterns(
    extra_patterns: Sequence[str],
) -> tuple[list[tuple[str, str, re.Pattern[str]]], list[str]]:
    compiled: list[tuple[str, str, re.Pattern[str]]] = []
    errors: list[str] = []
    for idx, pattern in enumerate(extra_patterns):
        try:
            compiled.append((f"custom_pattern_{idx}", "high", re.compile(pattern)))
        except re.error as exc:
            errors.append(f"Invalid custom regex pattern #{idx}: {exc}")
    return compiled, errors


def check_blocked_filename(
    path: str | Path,
    *,
    extra_blocked_filenames: Sequence[str] = (),
) -> str | None:
    """Return a rule name if *path* has a blocked credential/database filename."""
    name = Path(path).name.lower()
    if name in ALLOWED_ENV_EXAMPLES or name.endswith(".pub"):
        return None
    if name == ".env" or name.startswith(".env."):
        return "blocked_env_file"
    if name in BLOCKED_EXACT_FILENAMES:
        return "blocked_credential_file"
    suffix = Path(name).suffix
    if suffix in BLOCKED_EXTENSIONS:
        return "blocked_key_or_db_extension"
    for pattern in extra_blocked_filenames:
        if fnmatch.fnmatch(name, pattern.lower()):
            return "blocked_custom_filename"
    return None


_CHUNK_SIZE = 64 * 1024
_LINE_ENDS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_LINE_BREAK = re.compile("\r\n|[" + _LINE_ENDS + "]")


def _file_lines(chunks: Iterable[str]) -> Iterator[str]:
    """Yield the equivalent of str.splitlines(), including a CRLF split over two chunks."""
    fragments: list[str] = []
    last_cr = False
    for chunk in chunks:
        if not chunk:
            continue
        if last_cr and chunk.startswith("\n"):
            chunk = chunk[1:]
        last_cr = chunk.endswith("\r")
        if not chunk:
            continue
        lines = chunk.splitlines()
        tail = "" if chunk[-1] in _LINE_ENDS else lines.pop()
        if fragments and lines:
            fragments.append(lines[0])
            lines[0] = "".join(fragments)
            fragments.clear()
        yield from lines
        if tail:
            fragments.append(tail)
    if fragments:
        yield "".join(fragments)


def _text_lines(text: str) -> Iterator[str]:
    """Slice an existing large string by line, without copying and rejoining it in chunks."""
    start = 0
    for boundary in _LINE_BREAK.finditer(text):
        yield text[start:boundary.start()]
        start = boundary.end()
    if start < len(text):
        yield text[start:]


def _scan_lines(
    lines: Iterable[str], source_name: str, extra_patterns: Sequence[str],
) -> GuardReport:
    compiled_extra, errors = _compile_extra_patterns(extra_patterns)
    rules = list(_BUILTIN_RULES) + compiled_extra
    findings: list[SecretFinding] = []

    for line_no, line in enumerate(lines, start=1):
        for rule_name, severity, regex in rules:
            # Avoid retrying the URL scheme regex at every offset in long plain words.
            if rule_name == "credential_url" and "://" not in line:
                continue
            if rule_name in ("generic_secret_assignment", "credential_url"):
                if all(_is_placeholder(m.group(1)) for m in regex.finditer(line)):
                    continue
            elif regex.search(line) is None:
                continue
            findings.append(
                SecretFinding(
                    path=source_name,
                    line=line_no,
                    rule=rule_name,
                    severity=severity,
                    message=f"Matched rule '{rule_name}'.",
                )
            )

    return GuardReport(scanned_files=1, findings=tuple(findings), errors=tuple(errors))


def scan_text(
    text: str,
    *,
    source_name: str = "<text>",
    extra_patterns: Sequence[str] = (),
) -> GuardReport:
    """Scan text without making a second full-size list of lines."""
    lines = text.splitlines() if len(text) <= _CHUNK_SIZE else _text_lines(text)
    return _scan_lines(lines, source_name, extra_patterns)


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def scan_file(
    file_path: Path,
    *,
    display_path: str | None = None,
    extra_patterns: Sequence[str] = (),
    extra_blocked_filenames: Sequence[str] = (),
) -> GuardReport:
    """Scan a single file by filename blocklist and UTF-8 text rules."""
    label = display_path or file_path.as_posix()
    findings: list[SecretFinding] = []
    errors: list[str] = []

    blocked_rule = check_blocked_filename(
        file_path,
        extra_blocked_filenames=extra_blocked_filenames,
    )
    if blocked_rule is not None:
        findings.append(
            SecretFinding(
                path=label,
                line=None,
                rule=blocked_rule,
                severity="high",
                message=f"Blocked sensitive filename by rule '{blocked_rule}'.",
            )
        )

    try:
        with file_path.open("rb") as handle:
            head = handle.read(8192)
            if _is_binary_bytes(head):
                return GuardReport(
                    scanned_files=1,
                    findings=tuple(findings),
                    errors=tuple(errors),
                )
            blocks = chain((head,), iter(lambda: handle.read(_CHUNK_SIZE), b""))
            decoded = codecs.iterdecode(blocks, "utf-8", errors="replace")
            # Keep complete logical lines for arbitrary custom regexes. A failed
            # read discards partial text findings, as with the original whole-file read.
            text_report = _scan_lines(_file_lines(decoded), label, extra_patterns)
    except OSError as exc:
        errors.append(f"Failed to read {label}: {exc}")
        return GuardReport(scanned_files=1, findings=tuple(findings), errors=tuple(errors))

    findings.extend(text_report.findings)
    errors.extend(text_report.errors)
    return GuardReport(scanned_files=1, findings=tuple(findings), errors=tuple(errors))


def _should_ignore(rel_posix: str, ignore_paths: Sequence[str]) -> bool:
    if not ignore_paths:
        return False
    return any(match_allow_pattern(rel_posix, pat) for pat in ignore_paths)


def scan_path(
    target: Path,
    *,
    extra_patterns: Sequence[str] = (),
    extra_blocked_filenames: Sequence[str] = (),
    ignore_paths: Sequence[str] = (),
    skip_dirs: Iterable[str] = DEFAULT_SKIP_DIRS,
) -> GuardReport:
    """Recursively scan a file or directory for secrets and blocked credential files."""
    if not target.exists():
        return GuardReport(
            scanned_files=0,
            errors=(f"Target path does not exist: {target}",),
        )

    if target.is_file():
        return scan_file(
            target,
            display_path=target.name,
            extra_patterns=extra_patterns,
            extra_blocked_filenames=extra_blocked_filenames,
        )

    skip_set = frozenset(skip_dirs)
    all_findings: list[SecretFinding] = []
    all_errors: list[str] = []
    scanned = 0

    def _on_walk_error(exc: OSError) -> None:
        all_errors.append(f"Directory traversal error: {exc}")

    root = target.resolve()
    for dirpath, dirnames, filenames in os.walk(root, onerror=_on_walk_error):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_set)
        for filename in sorted(filenames):
            full_path = Path(dirpath) / filename
            rel_posix = full_path.relative_to(root).as_posix()
            if _should_ignore(rel_posix, ignore_paths):
                continue
            report = scan_file(
                full_path,
                display_path=rel_posix,
                extra_patterns=extra_patterns,
                extra_blocked_filenames=extra_blocked_filenames,
            )
            scanned += report.scanned_files
            all_findings.extend(report.findings)
            all_errors.extend(report.errors)

    return GuardReport(
        scanned_files=scanned,
        findings=tuple(all_findings),
        errors=tuple(all_errors),
    )


def redact_text(
    text: str,
    *,
    extra_patterns: Sequence[str] = (),
) -> str:
    """Replace matched secret values in *text* with `[REDACTED:<rule>]` markers."""
    compiled_extra, errors = _compile_extra_patterns(extra_patterns)
    if errors:
        raise ValueError("; ".join(errors))

    result = text
    for rule_name, _severity, regex in list(_BUILTIN_RULES) + compiled_extra:
        if rule_name == "credential_url":
            def _sub_url(m: re.Match[str], rname: str = rule_name) -> str:
                secret = m.group(1)
                if _is_placeholder(secret):
                    return m.group(0)
                start, end = m.span(1)
                rel_start = start - m.start()
                rel_end = end - m.start()
                whole = m.group(0)
                return f"{whole[:rel_start]}[REDACTED:{rname}]{whole[rel_end:]}"

            result = regex.sub(_sub_url, result)
        elif rule_name == "generic_secret_assignment":
            def _sub_assign(m: re.Match[str], rname: str = rule_name) -> str:
                secret = m.group(1)
                if _is_placeholder(secret):
                    return m.group(0)
                start, end = m.span(1)
                rel_start = start - m.start()
                rel_end = end - m.start()
                whole = m.group(0)
                return f"{whole[:rel_start]}[REDACTED:{rname}]{whole[rel_end:]}"

            result = regex.sub(_sub_assign, result)
        else:
            result = regex.sub(f"[REDACTED:{rule_name}]", result)

    return result
