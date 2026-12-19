"""Preview selected shortcuts and revalidate the identical plan before changing files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterator, Sequence

from agent_workshop.core.config import AppConfig
from agent_workshop.core.locking import FileLockError
from agent_workshop.core.secret_guard import check_blocked_filename
from agent_workshop.roles import RolesError, check_role_content, is_valid_definition_name, require_clean_text

from . import studio


class _PlanError(RolesError):
    """A safe, actionable preflight error with no local paths or document contents."""


@dataclass(frozen=True)
class _File:
    client: str
    path: Path
    root: Path
    key: str | None
    owner: str
    action: str
    reason: str
    old_hash: str | None
    new_text: str | None
    changes: dict[str, Any] | None

    def enabled(self, mode: str) -> bool:
        return (self.action == "add" or self.action == "update" and mode == "update"
                or self.action == "remove" and mode == "cleanup")

    def public(self, mode: str) -> dict[str, Any]:
        return {
            "client": self.client, "path": self.path.relative_to(self.root).as_posix(),
            "key": self.key, "scope": "user" if self.owner == "user" else "project",
            "action": self.action, "reason": self.reason, "diff": self.changes,
            "status": "planned" if self.enabled(mode) else "kept",
        }


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _diff(before: str, after: str) -> dict[str, Any]:
    # Return counts and changed sections, never the contents of a local file.
    def lines(text):
        return studio._SHORTCUT_DIGEST.sub("", text).splitlines()

    old, new = lines(before), lines(after)
    removed = added = 0
    sections = set()
    for op, i, j, a, b in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op != "equal":
            removed += j - i
            added += b - a
            for line in (*old[i:j], *new[a:b]):
                sections.add("metadata" if line.startswith(("name:", "description:", "<!--")) else "body")
    return {"added_lines": added, "removed_lines": removed, "sections": sorted(sections)}


def _key(entry: studio._Shortcut) -> str:
    data = entry.definition
    return f"{entry.kind}:{data['scope']}:{data['name']}"


def _selection(selection: Sequence[str], mode: str) -> list[str]:
    if mode not in ("add", "update", "cleanup"):
        raise RolesError("Select add, update or cleanup.")
    if (not isinstance(selection, (list, tuple)) or any(
        not isinstance(key, str) or not re.fullmatch(r"(role|team):(user|project):[a-z0-9][a-z0-9_-]{0,63}", key)
        for key in selection
    ) or len(set(selection)) != len(selection)):
        raise RolesError("Use distinct scoped targets such as role:user:reader.")
    if mode == "cleanup" and selection:
        raise RolesError("Cleanup is a separate full inventory check. Do not supply a selection.")
    if mode != "cleanup" and not selection:
        raise RolesError("Select at least one role or team.")
    return sorted(selection)


def _locations(target: str, plugin_dir: Path | None, codex_skills_dir: Path | None):
    if target not in ("codex", "antigravity", "all"):
        raise _PlanError("Invalid shortcut client.")
    clients, roots, locations = {}, {}, {}
    for client, override in (("antigravity", plugin_dir), ("codex", codex_skills_dir)):
        if target not in (client, "all"):
            continue
        default = studio._default_plugin_dir if client == "antigravity" else studio._default_codex_skills_dir
        root = (override or default()).expanduser().absolute()
        if root.as_posix().startswith("//"):
            raise _PlanError("Client directories must be local.")
        locations[client] = os.path.normcase(str(root))
        try:
            roots[client] = studio._client_root(client, root)
        except studio._ClientMissing:
            if target != "all" or override is not None:
                raise _PlanError(f"Selected client is not installed: {client}.") from None
            clients[client] = {"status": "skipped", "reason": "missing_client"}
        else:
            clients[client] = {"status": "ready"}
    if not roots:
        raise _PlanError("No client is installed at the selected locations.")
    if len(roots) == 2:
        skills = roots["antigravity"] / "skills"
        studio._check_real_dir(skills, "skills")
        if skills.resolve() == roots["codex"].resolve():
            raise _PlanError("The two clients cannot share a skills directory.")
    return clients, roots, locations


def _read(path: Path) -> tuple[bytes | None, bool]:
    if studio._check_real_file(path):
        return path.read_bytes(), False
    # Preserve unrelated content even if this particular skill file is missing.
    occupied = (path.name == "SKILL.md" and studio._check_real_dir(path.parent, "skill")
                and any(path.parent.iterdir()))
    return None, occupied


def _inspect(
    cfg: AppConfig, client: str, root: Path, path: Path, owners: set[str], *,
    entry: studio._Shortcut | None = None, text: str | None = None, collision: bool = False,
) -> _File | None:
    if check_blocked_filename(path, extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames):
        raise _PlanError("Secret guard blocked a shortcut filename.")
    if text is not None:
        require_clean_text(text, "generated shortcut", cfg.secret_guard.extra_patterns)
    raw, occupied = _read(path)
    owner, integrity = studio._shortcut_integrity(path, raw) if raw is not None else (None, "missing")
    if entry is None and owner not in owners:
        return None  # Unmanaged or foreign files are never cleanup candidates.
    key = _key(entry) if entry else None
    desired_owner = entry.owner if entry else owner
    changes = None
    if collision:
        action, reason = "conflict", "slug_collision"
    elif occupied:
        action, reason = "unmanaged", "populated_directory"
    elif raw is None:
        action, reason = "add", "missing"
        changes = _diff("", text)
    elif owner is None:
        action, reason = "unmanaged", "no_owner"
    elif owner != desired_owner:
        action, reason = "unmanaged", "other_owner"
    elif integrity != "intact":
        action, reason = integrity, "no_digest" if integrity == "unsigned" else "digest_mismatch"
    elif text is not None and raw == text.encode("utf-8"):
        action, reason = "same", "identical"
    else:
        old = raw.decode("utf-8")
        require_clean_text(old, "previous shortcut", cfg.secret_guard.extra_patterns)
        changes = _diff(old, text or "")
        action, reason = ("remove", "stale") if entry is None else ("update", "definition_changed")
    return _File(client, path, root, key, desired_owner, action, reason,
                 _digest(raw) if raw is not None else None, text, changes)


def _check_cleanup_catalog(project: Path | None, user: Path, catalog: dict[str, Any]) -> None:
    # Normal discovery ignores a folder with no manifest. During cleanup, that could
    # mistake a damaged definition or an interrupted edit for an intentional deletion.
    for scope, _, _ in studio._shortcut_scopes(project):
        root = studio.resolve_scope_root(scope, project_root=project, user_root=user)
        for kind in ("role", "team"):
            parent = root / f"{kind}s"
            if not studio._check_real_dir(parent, "definitions"):
                continue
            for entry in parent.iterdir():
                if not is_valid_definition_name(entry.name):
                    continue
                info = studio._unlinked_stat(entry)
                if info and stat.S_ISDIR(info.st_mode) and (
                    f"{kind}:{scope}:{entry.name}" not in catalog
                    or not studio._check_real_file(entry / f"{kind}.toml")
                ):
                    raise _PlanError("Incomplete definition catalog. Run role health before cleanup.")


def _stale_paths(client: str, root: Path, current: set[str]) -> Iterator[Path]:
    skills = root if client == "codex" else root / "skills"
    if studio._check_real_dir(skills, "skills"):
        for folder in sorted(skills.iterdir()):
            if not is_valid_definition_name(folder.name) or folder.name in current:
                continue
            info = studio._unlinked_stat(folder)
            if info and stat.S_ISDIR(info.st_mode) and studio._check_real_file(folder / "SKILL.md"):
                yield folder / "SKILL.md"
    agents = root / "agents"
    if client == "antigravity" and studio._check_real_dir(agents, "agents"):
        for path in sorted(agents.iterdir()):
            if (path.suffix == ".md" and is_valid_definition_name(path.stem)
                    and path.stem not in current and studio._check_real_file(path)):
                yield path


def _plan(
    cfg: AppConfig, *, target: str, mode: str, selected: list[str], project_root: Path | None,
    user_root: Path | None, user_only: bool, plugin_dir: Path | None, codex_skills_dir: Path | None,
) -> tuple[dict[str, Any], list[_File]]:
    project, user = studio.resolve_studio_roots(project_root, user_root, user_only=user_only)
    clients, roots, locations = _locations(target, plugin_dir, codex_skills_dir)
    # Qualifiers and collisions are properties of the full catalog, not the selection.
    entries, owners = studio._shortcut_catalog(project, user)
    catalog = {_key(entry): (slug, entry) for slug, entry in entries}
    counts = Counter(slug for slug, _ in entries)
    if set(selected) - catalog.keys():
        raise _PlanError("A selected definition is missing or outside the current scope. Refresh first.")
    if mode == "cleanup":
        if any(n > 1 for n in counts.values()):
            raise _PlanError("Resolve shortcut name collisions before cleanup.")
        _check_cleanup_catalog(project, user, catalog)

    files = []
    for client, root in roots.items():
        if mode == "cleanup":
            for path in _stale_paths(client, root, set(counts)):
                item = _inspect(cfg, client, root, path, owners)
                if item:
                    files.append(item)
        else:
            for key in selected:
                slug, entry = catalog[key]
                for path, text in studio._shortcut_files(client, root, slug, entry):
                    files.append(_inspect(cfg, client, root, path, owners, entry=entry, text=text,
                                          collision=counts[slug] > 1))

    rows = [item.public(mode) for item in files]
    blocked = any(item.action == "conflict" for item in files)
    if blocked:
        for row in rows:
            if row["status"] == "planned":
                row["status"] = "not_run"
    pending = sum(item.enabled(mode) for item in files)
    report = {
        "target": target, "mode": mode, "selection": selected, "clients": clients,
        "status": "blocked" if blocked else "preview", "files": rows,
        "planned": pending, "can_apply": not blocked and pending > 0,
        "written_files": [], "removed_files": [], "partial_failure": False,
    }
    check_role_content(report, cfg.secret_guard.extra_patterns)
    # Bind the roots and exact bytes without publishing absolute paths or existing file contents.
    fingerprint = {
        "version": 1, "project": str(project) if project else None, "user": str(user),
        "user_only": user_only, "locations": locations, "report": report,
        "catalog": sorted((key, slug, entry.owner) for key, (slug, entry) in catalog.items()),
        "hashes": [(f.old_hash, _digest(f.new_text.encode("utf-8")) if f.new_text is not None else None)
                   for f in files],
    }
    report["plan_hash"] = _digest(json.dumps(fingerprint, ensure_ascii=False, allow_nan=False, sort_keys=True,
                                             separators=(",", ":")).encode("utf-8"))
    return report, files


def _perform(item: _File) -> None:
    # Check the parent chain, marker, current bytes and ownership again at point of use.
    studio._client_root(item.client, item.root)
    raw, occupied = _read(item.path)
    if occupied or (_digest(raw) if raw is not None else None) != item.old_hash:
        raise RolesError("Shortcut changed after preview.")
    if raw is not None and studio._shortcut_integrity(item.path, raw) != (item.owner, "intact"):
        raise RolesError("Shortcut ownership changed.")
    if item.action == "remove":
        item.path.unlink()
    else:
        if item.new_text is None or item.action not in ("add", "update"):
            raise RolesError("Invalid write action.")
        studio.atomic_write_text(item.path, item.new_text)


def _apply(report: dict[str, Any], files: list[_File], expected: str) -> dict[str, Any]:
    report["can_apply"] = False
    for row in report["files"]:
        if row["status"] == "planned":
            row["status"] = "not_run"
    if report["plan_hash"] != expected:
        report["status"] = "stale"
        return report
    if report["status"] == "blocked":
        return report
    report["status"] = "applied" if report["planned"] else "no_changes"
    for item, row in zip(files, report["files"], strict=True):
        if row["status"] != "not_run":
            continue
        try:
            _perform(item)
        except (OSError, RuntimeError, ValueError) as exc:
            row["status"] = "failed"
            row["reason"] = "changed_or_unsafe" if isinstance(exc, RolesError) else "io_error"
            report["clients"][item.client]["status"] = "error"
            partial = bool(report["written_files"] or report["removed_files"])
            report.update(status="partial" if partial else "failed", partial_failure=partial)
            break
        row["status"] = "removed" if item.action == "remove" else "written"
        report[row["status"] + "_files"].append({"client": item.client, "path": row["path"]})
    return report


def shortcut_plan(
    cfg: AppConfig, *, operation: str, target: str = "all", mode: str = "add",
    selection: Sequence[str] = (), expected_plan_hash: str | None = None,
    confirm: bool = False, confirm_cleanup: bool = False,
    project_root: Path | None = None, user_root: Path | None = None, user_only: bool = False,
    plugin_dir: Path | None = None, codex_skills_dir: Path | None = None,
) -> dict[str, Any]:
    """Only a fresh, explicitly confirmed plan may write. Partial sync never scans stale files."""
    if not cfg.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    selected = _selection(selection, mode)
    if operation == "sync_apply":
        if (confirm is not True or not isinstance(expected_plan_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_plan_hash)):
            raise RolesError("Apply requires explicit confirmation and the preview plan hash.")
        if confirm_cleanup is not (mode == "cleanup"):
            raise RolesError("Cleanup requires a separate confirmation, only in cleanup mode.")
    elif operation != "sync_preview" or confirm or confirm_cleanup or expected_plan_hash is not None:
        raise RolesError("Preview does not accept write confirmation.")

    def prepare():
        try:
            return _plan(cfg, target=target, mode=mode, selected=selected, project_root=project_root,
                         user_root=user_root, user_only=user_only, plugin_dir=plugin_dir,
                         codex_skills_dir=codex_skills_dir)
        except _PlanError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            # Never echo untrusted file contents, path names or low-level errors to the host.
            raise RolesError("Shortcut preflight failed. Check definitions, client directories and sensitive content.") from exc

    if operation == "sync_preview":
        return prepare()[0]
    try:
        try:
            lock = studio._shortcut_lock(cfg)
        except RolesError:
            raise RolesError("Unsafe synchronization lock path.") from None
        with lock:
            report, files = prepare()
            return _apply(report, files, expected_plan_hash)
    except (FileLockError, OSError):
        raise RolesError("Unable to acquire the shortcut synchronization lock.") from None
