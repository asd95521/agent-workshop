"""Scaffold initialization for layered cross-agent memory stores."""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any

from agent_workshop.core.locking import atomic_write_text
from agent_workshop.memory import MemoryError

SUPPORTED_LANGUAGES = ("en", "zh")
_TEMPLATE_FILES = ("00-index.md", "10-preferences.md", "20-projects.md")
_SUBDIRS = ("30-daily", "40-weekly", "50-projects")


def load_template(lang: str, filename: str) -> str:
    """Load a packaged memory template for *lang* (`en` or `zh`)."""
    norm_lang = lang.strip().lower()
    if norm_lang not in SUPPORTED_LANGUAGES:
        allowed = ", ".join(SUPPORTED_LANGUAGES)
        raise MemoryError(f"Unsupported template language {lang!r}; expected one of: {allowed}.")
    try:
        ref = resources.files("agent_workshop.memory").joinpath("templates", norm_lang, filename)
        return ref.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError) as exc:
        raise MemoryError(f"Failed to load template {norm_lang}/{filename}: {exc}") from exc


def _timestamp_tag() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _backup_existing(path: Path, tag: str, *, dry_run: bool = False) -> Path:
    """Never overwrite a backup, even for two forced writes in the same second."""
    base = path.with_name(f"{path.name}.bak.{tag}")
    content = b"" if dry_run else path.read_bytes()
    backup = base
    suffix = 0
    while True:
        if dry_run:
            if not os.path.lexists(backup):
                return backup
        else:
            try:
                fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                return backup
        suffix += 1
        backup = base.with_name(f"{base.name}.{suffix}")


def _check_entry(link_entry: Path, index_path: Path) -> tuple[Path, bool]:
    """Resolve the parent only so replacement always operates on the entry itself."""
    raw_entry = Path(link_entry).expanduser()
    if not raw_entry.name or raw_entry.name == "..":
        raise MemoryError("link_entry must name a file.")
    entry = raw_entry.parent.resolve() / raw_entry.name
    if entry == index_path:
        raise MemoryError("link_entry must be distinct from the memory index.")
    is_link = entry.is_symlink()
    try:
        points_to_index = entry.resolve() == index_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise MemoryError("Cannot resolve link_entry safely.") from exc
    if is_link:
        return entry, points_to_index
    if points_to_index or (entry.exists() and index_path.exists() and entry.samefile(index_path)):
        raise MemoryError("link_entry must be distinct from the memory index.")
    if entry.exists() and not entry.is_file():
        raise MemoryError("link_entry must name a file.")
    return entry, False


def _is_non_empty_file(path: Path) -> bool:
    return path.is_file() and bool(path.read_text(encoding="utf-8", errors="replace").strip())


def init_memory_store(
    *,
    root: Path,
    lang: str = "en",
    dry_run: bool = False,
    force: bool = False,
    link_entry: Path | None = None,
) -> dict[str, Any]:
    """Initialize a layered memory directory without clobbering existing user files."""
    norm_lang = lang.strip().lower()
    if norm_lang not in SUPPORTED_LANGUAGES:
        allowed = ", ".join(SUPPORTED_LANGUAGES)
        raise MemoryError(f"Unsupported language {lang!r}; expected one of: {allowed}.")

    memory_root = Path(root).expanduser().resolve()
    index_path = memory_root / "00-index.md"
    entry_path = None
    already_linked = False
    if link_entry is not None:
        entry_path, already_linked = _check_entry(link_entry, index_path)
    tag = _timestamp_tag()

    created_dirs: list[str] = []
    written_files: list[str] = []
    skipped_files: list[str] = []
    backed_up_files: list[str] = []
    warnings: list[str] = []

    if not memory_root.exists():
        created_dirs.append(str(memory_root))
        if not dry_run:
            memory_root.mkdir(parents=True, exist_ok=True)

    for subdir in _SUBDIRS:
        sub_path = memory_root / subdir
        if not sub_path.exists():
            created_dirs.append(str(sub_path))
            if not dry_run:
                sub_path.mkdir(parents=True, exist_ok=True)

    for filename in _TEMPLATE_FILES:
        target = memory_root / filename
        if already_linked and target == index_path and target.exists():
            skipped_files.append(str(target))
            continue
        content = load_template(norm_lang, filename)
        if _is_non_empty_file(target):
            if not force:
                skipped_files.append(str(target))
                continue
            backed_up_files.append(str(_backup_existing(target, tag, dry_run=dry_run)))
        written_files.append(str(target))
        if not dry_run:
            atomic_write_text(target, content)

    link_status: dict[str, Any] | None = None
    if entry_path is not None:
        is_link = entry_path.is_symlink()
        non_empty_regular = not is_link and _is_non_empty_file(entry_path)
        if already_linked:
            link_status = {"path": str(entry_path), "mode": "symlink", "target": str(index_path)}
        elif not force and (non_empty_regular or is_link):
            skipped_files.append(str(entry_path))
            warnings.append(
                f"Skipped link_entry {entry_path}: existing file or symlink preserved (pass force=True to replace)."
            )
            link_status = {"path": str(entry_path), "mode": "skipped", "target": str(index_path)}
        else:
            if non_empty_regular:
                backed_up_files.append(str(_backup_existing(entry_path, tag, dry_run=dry_run)))
            if not dry_run:
                entry_path.parent.mkdir(parents=True, exist_ok=True)
                if is_link or entry_path.is_file():
                    entry_path.unlink()

                try:
                    os.symlink(index_path, entry_path)
                    link_mode = "symlink"
                except OSError:
                    pointer = (
                        f"# Cross-Agent Memory Entry\n\n"
                        f"- Index: [{index_path.name}]({index_path.as_posix()})\n"
                        f"- Preferences: [{(memory_root / '10-preferences.md').name}]({(memory_root / '10-preferences.md').as_posix()})\n"
                        f"- Projects Overview: [{(memory_root / '20-projects.md').name}]({(memory_root / '20-projects.md').as_posix()})\n"
                    )
                    atomic_write_text(entry_path, pointer)
                    link_mode = "pointer_file"
            else:
                link_mode = "dry_run"

            link_status = {
                "path": str(entry_path),
                "mode": link_mode,
                "target": str(index_path),
            }

    return {
        "memory_root": str(memory_root),
        "lang": norm_lang,
        "dry_run": dry_run,
        "created_dirs": created_dirs,
        "written_files": written_files,
        "skipped_files": skipped_files,
        "backed_up_files": backed_up_files,
        "link_entry": link_status,
        "warnings": warnings,
    }


def extract_markdown_title(text: str, fallback: str) -> str:
    """Return the first Markdown H1 heading or *fallback*."""
    for line in text.splitlines():
        m = re.match(r"^\s*#\s+(.+?)\s*$", line)
        if m:
            return m.group(1).strip()
    return fallback
