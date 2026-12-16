"""Progressive memory router: returns entry pointers and at most 1–2 project cards."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_workshop.core.paths import PathSecurityError, ensure_within_root
from agent_workshop.memory import MemoryError
from agent_workshop.memory.init_cmd import extract_markdown_title

_GROUND_TRUTH_REMINDER = (
    "Memory cards are navigation hints only. Always verify code, Git status, "
    "logs, and real test outputs directly in the active workspace."
)
_TABLE_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)|\[\[([^\]]+)\]\]")


@dataclass(frozen=True)
class _CardCandidate:
    card_path: Path
    rel_path: str
    stem: str
    title: str
    summary: str
    keywords: tuple[str, ...]
    searchable_text: str


def _tokenize(text: str) -> list[str]:
    return [tok for tok in re.split(r"[^a-z0-9_.\u4e00-\u9fff-]+", text.lower()) if len(tok) >= 2]


def _extract_summary(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(">"):
            continue
        if stripped.startswith(("-", "*")):
            stripped = stripped.lstrip("-* ").strip()
        if stripped:
            return stripped[:180]
    return ""


def _safe_path(root: Path, path: Path, *, directory: bool = False) -> bool:
    """Skip links, including directories redirected through Windows junctions."""
    try:
        if path.is_symlink() or ensure_within_root(root, path) != path:
            return False
        return path.is_dir() if directory else path.is_file()
    except (PathSecurityError, OSError, RuntimeError):
        return False


def _parse_overview_rows(memory_root: Path) -> dict[str, tuple[str, str]]:
    """Map resolved card paths (POSIX) to (keywords_text, status_text) from 20-projects.md."""
    overview_path = memory_root / "20-projects.md"
    if not _safe_path(memory_root, overview_path):
        return {}

    rows: dict[str, tuple[str, str]] = {}
    for raw_line in overview_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or line.startswith("| :---") or line.startswith("| ---"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        match = _TABLE_LINK_RE.search(line)
        if not match:
            continue
        target = (match.group(1) or match.group(2) or "").strip()
        if not target:
            continue
        if not target.endswith(".md"):
            target = f"50-projects/{target}.md" if "/" not in target else f"{target}.md"
        card_path = memory_root / target
        if not _safe_path(memory_root, card_path):
            continue
        kw_text = f"{cells[0]} {cells[1]}"
        status_text = cells[3] if len(cells) >= 4 else ""
        rows[card_path.as_posix()] = (kw_text, status_text)
    return rows


def _collect_candidates(memory_root: Path) -> list[_CardCandidate]:
    cards_dir = memory_root / "50-projects"
    if not _safe_path(memory_root, cards_dir, directory=True):
        return []

    overview_meta = _parse_overview_rows(memory_root)
    candidates: list[_CardCandidate] = []
    for card_file in sorted(cards_dir.glob("*.md")):
        if not _safe_path(memory_root, card_file):
            continue
        text = card_file.read_text(encoding="utf-8", errors="replace")
        rel_posix = card_file.relative_to(memory_root).as_posix()
        title = extract_markdown_title(text, card_file.stem)
        kw_text, status_text = overview_meta.get(card_file.as_posix(), ("", ""))
        summary = status_text or _extract_summary(text)
        keywords = tuple(_tokenize(f"{card_file.stem} {title} {kw_text}"))
        searchable = f"{card_file.stem} {title} {kw_text} {summary} {text[:1200]}".lower()
        candidates.append(
            _CardCandidate(
                card_path=card_file,
                rel_path=rel_posix,
                stem=card_file.stem.lower(),
                title=title,
                summary=summary,
                keywords=keywords,
                searchable_text=searchable,
            )
        )
    return candidates


def _score_candidate(
    cand: _CardCandidate,
    *,
    project_tokens: list[str],
    project_basename: str,
    query_tokens: list[str],
) -> int:
    score = 0
    if project_basename:
        if cand.stem == project_basename:
            score += 100
        elif project_basename in cand.stem or project_basename in cand.keywords:
            score += 50

    for tok in project_tokens:
        if tok == cand.stem:
            score += 40
        elif tok in cand.keywords:
            score += 15
        elif tok in cand.searchable_text:
            score += 5

    for tok in query_tokens:
        if tok == cand.stem:
            score += 50
        elif tok in cand.keywords:
            score += 20
        elif tok in cand.searchable_text:
            score += 8
    return score


def route_memory(
    *,
    memory_root: Path,
    project_path: str | None = None,
    query: str | None = None,
    max_cards: int = 2,
) -> dict[str, Any]:
    """Return index guidance plus at most *max_cards* matching project cards."""
    root = Path(memory_root).expanduser().resolve()
    if not root.is_dir():
        raise MemoryError(f"Memory root directory does not exist: {root}")

    clamped_max = max(1, min(int(max_cards), 5))
    index_path = root / "00-index.md"
    prefs_path = root / "10-preferences.md"
    overview_path = root / "20-projects.md"

    index_excerpt = ""
    has_index = _safe_path(root, index_path)
    if has_index:
        lines = [
            line
            for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        index_excerpt = "\n".join(lines[:25])

    project_basename = ""
    project_tokens: list[str] = []
    if project_path:
        norm = project_path.strip().replace("\\", "/").rstrip("/")
        if norm:
            project_basename = norm.split("/")[-1].lower()
            project_tokens = _tokenize(norm)

    query_tokens = _tokenize(query) if query else []

    matched_cards: list[dict[str, Any]] = []
    if project_tokens or query_tokens:
        scored: list[tuple[int, _CardCandidate]] = []
        for cand in _collect_candidates(root):
            score = _score_candidate(
                cand,
                project_tokens=project_tokens,
                project_basename=project_basename,
                query_tokens=query_tokens,
            )
            if score > 0:
                scored.append((score, cand))
        scored.sort(key=lambda item: (-item[0], item[1].rel_path))
        for score, cand in scored[:clamped_max]:
            matched_cards.append(
                {
                    "path": str(cand.card_path),
                    "rel_path": cand.rel_path,
                    "title": cand.title,
                    "summary": cand.summary,
                    "score": score,
                }
            )

    return {
        "memory_root": str(root),
        "index_path": str(index_path) if has_index else None,
        "preferences_path": str(prefs_path) if _safe_path(root, prefs_path) else None,
        "projects_overview_path": str(overview_path) if _safe_path(root, overview_path) else None,
        "index_excerpt": index_excerpt,
        "matched_cards": matched_cards,
        "ground_truth_reminder": _GROUND_TRUTH_REMINDER,
    }
