"""Read-only client evidence for the CLI and Studio's manual health check."""

from __future__ import annotations

import os
import re
import stat
from collections import Counter
from pathlib import Path
from typing import Any

from agent_workshop.core.config import AppConfig, is_local_absolute_path
from agent_workshop.roles import (
    RoleSpec, RolesError, TeamSpec, inspect_definitions, is_valid_definition_name,
    role_to_dict, team_to_dict,
)

from . import studio


def _client(client: str, override: Path | None) -> tuple[Path | None, str]:
    try:
        path = override or (studio._default_codex_skills_dir() if client == "codex"
                            else studio._default_plugin_dir())
        if path.as_posix().startswith("//"):
            return None, "network"
        root = studio._client_root(client, path)
        if not studio._check_real_dir(root, "client"):
            return None, "missing"
        return root, "ok"
    except studio._ClientMissing:
        return None, "missing"
    except PermissionError:
        return None, "denied"
    except (OSError, ValueError, RuntimeError):
        return None, "unsafe"


def _user_skills(directory: Path, allowed: Path | None) -> Path:
    """Accept one pinned, direct user-level link, never traverse the link itself."""
    if allowed is None or not studio._check_real_dir(directory.parent, "user"):
        return directory
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        return directory
    junction = getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)
    if not stat.S_ISLNK(info.st_mode) and not junction:
        return directory

    target = os.readlink(directory)
    if os.name == "nt" and target.startswith("\\\\?\\") and target[5:7] == ":\\":
        target = target[4:]
    if (not is_local_absolute_path(target) or Path(target) != allowed
            or not studio._check_real_dir(allowed, "shared skills")):
        raise RolesError("Unverified user skills link.")
    return allowed


def _declared_name(path: Path) -> str | None:
    """Read a bounded, flat name from a front matter block. Never execute YAML."""
    with path.open("rb") as stream:
        left = 8192
        first = stream.readline(left + 1)
        if first.removeprefix(b"\xef\xbb\xbf").rstrip(b"\r\n") != b"---":
            return None
        left -= len(first)
        name = None
        while left > 0:
            line = stream.readline(left + 1)
            left -= len(line)
            if not line or left < 0:
                return None
            if line.rstrip(b"\r\n") == b"---":
                return name
            if re.match(rb"^name\s*:", line):
                if name is not None:
                    return None
                match = re.fullmatch(
                    rb"""name\s*:\s*(["']?)([a-z0-9][a-z0-9_-]{0,63})\1(?:[ \t]+#[^\r\n]*)?\s*""", line,
                )
                if not match:
                    return None
                name = match[2].decode("ascii")
    return None


def _declared_skills(directory: Path) -> Counter[str]:
    """Confine fallback discovery to direct, ordinary children of a verified root."""
    result: Counter[str] = Counter()
    for i, child in enumerate(directory.iterdir()):
        if i >= 512:
            raise RolesError("Skill catalog limit exceeded.")
        if child.name.startswith("."):
            continue
        try:
            path = child / "SKILL.md"
            if studio._check_real_file(path):
                name = _declared_name(path)
                if name:
                    result[name] += 1
        except (OSError, RolesError, ValueError):
            # A linked or unreadable sibling is never evidence for a binding.
            continue
    return result


def _skill(
    name: str, directories: dict[str, Path], allowed: Path | None, catalogs: dict[Path, Counter[str]],
) -> dict[str, str]:
    # Preserve the direct lookup without parsing ordinary skill files.
    if not is_valid_definition_name(name):
        return {"status": "invalid"}
    roots = {}
    issue = None
    for source, directory in directories.items():
        try:
            if directory.as_posix().startswith("//"):
                issue = "network"
                continue
            if source == "user":
                directory = _user_skills(directory, allowed)
            if not studio._check_real_dir(directory, "skills"):
                continue
            if studio._check_real_file(directory / name / "SKILL.md"):
                return {"status": "ok", "source": source, "name": name}
            roots[directory] = source
        except PermissionError:
            issue = "denied"
        except (RolesError, OSError, ValueError):
            issue = "unsafe"
    matches = []
    for directory, source in roots.items():
        try:
            if directory not in catalogs:
                catalogs[directory] = _declared_skills(directory)
        except PermissionError:
            issue = "denied"
            continue
        except (OSError, RolesError, ValueError):
            issue = "unverified"
            continue
        count = catalogs[directory][name]
        if count > 1 or (count and matches):
            return {"status": "collision", "name": name}
        if count:
            matches.append(source)
    if matches:
        return {"status": "ok", "source": matches[0], "name": name, "matched_by": "frontmatter"}
    return {"status": issue or ("missing" if roots else "unverified"), "name": name}


def _shortcut_status(path: Path, shortcut: studio._Shortcut, slug: str, agent: bool) -> str:
    try:
        if not studio._check_real_file(path):
            return "missing"
        raw = path.read_bytes()
        owner, integrity = studio._shortcut_integrity(path, raw)
        if owner is None:
            return "unmanaged"
        if owner != shortcut.owner:
            return "other_owner"
        if integrity != "intact":
            return integrity
        expected = shortcut.render(slug, agent=agent).encode("utf-8")
        return "ok" if raw == expected else "outdated"
    except PermissionError:
        return "denied"
    except (RolesError, OSError, ValueError):
        return "unsafe"


def check_role_health(
    cfg: AppConfig, *, target: str = "all", project_root: Path | None = None,
    user_root: Path | None = None, user_only: bool = False, plugin_dir: Path | None = None,
    codex_skills_dir: Path | None = None,
) -> dict[str, Any]:
    """Report positive evidence separately from unobserved host state. Never sync or activate."""
    if not cfg.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    if target not in ("all", "codex", "antigravity"):
        raise RolesError("Unknown health check target.")
    project, user = studio.resolve_studio_roots(project_root, user_root, user_only=user_only)
    clients = {}
    for client, override in (("codex", codex_skills_dir), ("antigravity", plugin_dir)):
        if target in (client, "all"):
            clients[client] = _client(client, override)

    definitions = inspect_definitions(
        project_root=project, user_root=user, extra_patterns=cfg.secret_guard.extra_patterns,
    )
    roles = [role_to_dict(d.spec) for d in definitions if isinstance(d.spec, RoleSpec)]
    teams = [team_to_dict(d.spec) for d in definitions if isinstance(d.spec, TeamSpec)]
    entries = list(studio._shortcut_entries(studio._shortcut_scopes(project), roles, teams))
    counts = Counter(slug for slug, _ in entries)
    shortcuts = {(s.kind, s.definition["scope"], s.definition["name"]): (slug, s) for slug, s in entries}
    rows = []
    catalogs: dict[Path, Counter[str]] = {}
    for item in definitions:
        entry = shortcuts.get((item.kind, item.scope, item.name))
        for client, (root, status) in clients.items():
            directories = {}
            if root:
                directories["client"] = root if client == "codex" else root / "skills"
            directories["user"] = user / "skills"
            if project:
                directories["project"] = project / ".agents" / "skills"
            if isinstance(item.spec, RoleSpec):
                for position, name in enumerate(item.spec.skills, 1):
                    evidence = _skill(name, directories, cfg.roles.skill_link_target, catalogs)
                    item.add("skill", client=client, position=position, **evidence)

            checks = ("shortcut_skill",) if client == "codex" else ("shortcut_skill", "shortcut_agent")
            for check in checks:
                if not entry:
                    evidence = "not_checked"
                elif counts[entry[0]] > 1:
                    evidence = "collision"
                elif root is None:
                    evidence = "client_missing" if status == "missing" else status
                else:
                    slug, shortcut = entry
                    agent = check == "shortcut_agent"
                    path = (root / "agents" / f"{slug}.md" if agent
                            else directories["client"] / slug / "SKILL.md")
                    evidence = _shortcut_status(path, shortcut, slug, agent)
                item.add(check, evidence, client=client)

        rows.append({
            "scope": item.scope, "kind": item.kind, "name": item.name,
            "shadowed": item.shadowed, "checks": item.checks,
            "status": "ok" if all(c["status"] == "ok" for c in item.checks) else "attention",
        })

    return {
        "target": target, "context": "not_checked",
        "clients": {name: {"status": status, "recognition": "unverified"}
                    for name, (_, status) in clients.items()},
        "items": rows, "attention": sum(row["status"] == "attention" for row in rows),
    }
