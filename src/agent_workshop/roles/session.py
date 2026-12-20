"""Resident role and team references, isolated by client, project and conversation."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from agent_workshop.core.config import ConfigError, _trusted_projects, load_config
from agent_workshop.core.locking import FileLock, atomic_write_text, retry_windows_sharing_error
from agent_workshop.core.paths import PathSecurityError, normalize_rel_path
from agent_workshop.roles import RolesError
from agent_workshop.roles.registry import (
    RoleSpec,
    TeamSpec,
    _definitions,
    _managed_path,
    _parse_toml,
    _read_text,
    _role_spec,
    _team_spec,
    build_role_context,
    check_role_content,
    check_session_activation,
    is_valid_definition_name,
    load_role,
    load_team,
)


def _routing_spec(scope: str, path: Path, manifest: Path) -> RoleSpec | TeamSpec:
    data = _parse_toml(_read_text(manifest), manifest)
    parse = _role_spec if manifest.name == "role.toml" else _team_spec
    return parse(data, scope, path)


def _routing_paths(paths: Sequence[str]) -> list[str]:
    if not isinstance(paths, Sequence) or isinstance(paths, (str, bytes)):
        raise RolesError("paths must be a sequence of relative paths.")
    result = []
    for item in paths:
        if not isinstance(item, str) or ":" in item:
            raise RolesError("Invalid path in paths: expected a relative path without a colon.")
        try:
            result.append(normalize_rel_path(item))
        except PathSecurityError as exc:
            raise RolesError("Invalid path in paths: expected a safe relative path.") from exc
    return result


def _fold_path(path: str) -> str:
    return os.path.normcase(path).replace("\\", "/")


def _matches_workspace(
    item: str, scope: str, project: Path | None, paths: Sequence[str],
) -> bool:
    if project is None:
        return False
    if scope == "user":
        workspace = Path(item)
        if workspace.is_absolute():
            prefix = workspace.resolve().parts
            return (len(project.parts) >= len(prefix)
                    and all(os.path.normcase(a) == os.path.normcase(b)
                            for a, b in zip(project.parts, prefix)))
        return os.path.normcase(project.name) == os.path.normcase(item)
    prefix = _fold_path(item)
    return item == "." or any(p == prefix or p.startswith(prefix + "/") for p in paths)


def _matches_glob(path: str, pattern: str) -> bool:
    if "/" not in pattern:
        return fnmatchcase(path.rsplit("/", 1)[-1], pattern)
    # Track possible component offsets. Only a whole ** can span directories,
    # including zero directories, without exponential recursive backtracking.
    parts = path.split("/")
    offsets: Sequence[int] = [0]
    for part in pattern.split("/"):
        if part == "**":
            offsets = range(offsets[0], len(parts) + 1)
        else:
            offsets = [i + 1 for i in offsets if i < len(parts) and fnmatchcase(parts[i], part)]
        if not offsets:
            return False
    return len(parts) in offsets


# Release gate. No request, project setting or client shortcut can enable it in 1.0.4.
AUTO_ACTIVATION_ENABLED = False


def _normalize(text: str) -> str:
    # Preserve identifier boundaries: Doc_Index and Doc-Index become docindex,
    # never two independent words that could match "index".
    return re.sub(r"(?<=[a-z0-9])[-_](?=[a-z0-9])", "", " ".join(text.casefold().split()))


def _terms(when: str) -> set[str]:
    """Legacy descriptions supply complete hints only, never overlapping bigrams."""
    return {part for part in re.findall(
        r"[a-z0-9]{2,}|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{3,}", _normalize(when)
    ) if not part.isdigit()}


def _hits(query: str, terms: Sequence[str] | set[str]) -> list[str]:
    hits = set()
    for term in terms:
        key = _normalize(term)
        left = r"(?<![a-z0-9])" if key[0].isascii() and key[0].isalnum() else ""
        right = r"(?![a-z0-9])" if key[-1].isascii() and key[-1].isalnum() else ""
        if re.search(left + re.escape(key) + right, query):
            hits.add(key)
    return sorted(hits)


def _trusted_roots(projects: Sequence[str]) -> set[str]:
    try:
        return {os.path.normcase(path) for path in _trusted_projects(projects)}
    except ConfigError as exc:
        raise RolesError(str(exc)) from exc


@dataclass(frozen=True)
class _RoutingRules:
    project: Path | None
    trusted: bool
    roles: dict[str, RoleSpec]
    teams: dict[str, TeamSpec]
    user_workspaces: frozenset[str]

    @classmethod
    def load(cls, project_root: Path | None, user_root: Path | None, trusted_projects: Sequence[str]):
        project = Path(project_root).expanduser().resolve() if project_root is not None else None
        trusted = _trusted_roots(trusted_projects)
        # Resolve shadows before filtering. An explicit role can still be a team member.
        roles = {spec.name: spec for spec, _ in _definitions(
            "role", project, user_root, read=_routing_spec,
        )}
        teams = {spec.name: spec for spec, _ in _definitions(
            "team", project, user_root, read=_routing_spec,
        )}
        return cls(project, project is not None and os.path.normcase(str(project)) in trusted,
                   roles, teams, frozenset()).freeze_workspaces()

    def matching_workspaces(self, spec: RoleSpec | TeamSpec, folded: Sequence[str]) -> list[str]:
        return [item for item in spec.activation.workspaces
                if (item in self.user_workspaces if spec.scope == "user"
                    else _matches_workspace(item, spec.scope, self.project, folded))]

    def freeze_workspaces(self) -> _RoutingRules:
        # User selectors may need a filesystem lookup. Project selectors only depend on case paths.
        selectors = {item for spec in (*self.roles.values(), *self.teams.values())
                     if spec.scope == "user" for item in spec.activation.workspaces}
        return replace(self, user_workspaces=frozenset(
            item for item in selectors if _matches_workspace(item, "user", self.project, ())
        ))


def _rank(candidate: dict[str, Any]) -> tuple[Any, ...]:
    score = candidate["score"]
    return (
        -score["keyword_score"], -int(score["file_match"]), -score["query_score"],
        -int(score["workspace_match"]), -candidate["priority"],
        -int(candidate["target_type"] == "team"),
        candidate["name"], candidate["target_type"],
    )


def _names_target(query: str, name: str) -> bool:
    """Corroborate a single host-selected identifier, never search for a substitute."""
    words = re.split("[-_]+", name)
    query = query.casefold()
    boundary = r"(?<![a-z0-9_-])"
    end = r"(?![a-z0-9_-])"
    if re.search(boundary + r"[-_\s]+".join(map(re.escape, words)) + end, query):
        return True
    # For spoken-out compound names require the exact prefix and every word.
    # Allow one extra or missing letter per long word, never a different prefix.
    if len(words) < 3 or len(words[0]) < 3:
        return False

    def same_word(expected: str, actual: str) -> bool:
        if expected == actual:
            return True
        if len(expected) < 5 or abs(len(expected) - len(actual)) != 1:
            return False
        short, long = sorted((expected, actual), key=len)
        return any(long[:i] + long[i + 1:] == short for i in range(len(long)))

    pattern = boundary + re.escape(words[0]) + r"\s+([a-z0-9]+)" * (len(words) - 1) + end
    return any(all(same_word(a, b) for a, b in zip(words[1:], hit.groups()))
               for hit in re.finditer(pattern, query))


def match_activation(
    *, project_root: Path | None = None, user_root: Path | None = None,
    query: str = "", paths: Sequence[str] = (), trusted_projects: Sequence[str] = (),
    limit: int = 5,
) -> dict[str, Any]:
    """Rank visible activation rules without rendering prompts or changing session state."""
    return _match_activation(project_root=project_root, user_root=user_root, query=query,
                             paths=paths, trusted_projects=trusted_projects, limit=limit,
                             intent=None)


def _match_activation(
    *, project_root: Path | None, user_root: Path | None, query: str, paths: Sequence[str],
    trusted_projects: Sequence[str], intent: str | None, limit: int = 5,
) -> dict[str, Any]:
    if type(limit) is not int or limit <= 0:
        raise RolesError("limit must be a positive integer.")
    rules = _RoutingRules.load(project_root, user_root, trusted_projects)
    return _match_rules(rules, query=query, paths=paths, limit=limit, intent=intent)


def _match_rules(
    rules: _RoutingRules, *, query: str, paths: Sequence[str], limit: int = 5,
    intent: str | None = None, beyond_limit: set[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    """Rank one case against a frozen catalog. Only a supplied host intent can recommend."""
    is_trusted = rules.trusted
    roles, teams = rules.roles, rules.teams
    files = _routing_paths(paths)
    folded = [_fold_path(path) for path in files]
    normalized = _normalize(query)
    candidates = []
    named = None
    for spec in (*roles.values(), *teams.values()):
        rule = spec.activation
        kind = "team" if isinstance(spec, TeamSpec) else "role"
        requested = intent == f"{kind}:{spec.name}"
        if rule.mode == "explicit" and not requested:
            continue
        workspaces = rules.matching_workspaces(spec, folded)
        if rule.workspaces and not workspaces:
            continue
        # A verified name is independent of ranking, file hints and the top-five limit.
        # Keep it out of previews and automatic activation, even for explicit-only roles.
        if requested and _names_target(query, spec.name):
            named = {"target_type": kind, "name": spec.name, "scope": spec.scope,
                     "matched_signals": ["name"]}
        if rule.mode == "explicit":
            continue
        globs = [_fold_path(glob) for glob in rule.file_globs]
        matched = [path for path, key in zip(files, folded)
                   if any(_matches_glob(key, glob) for glob in globs)]
        keywords = _hits(normalized, rule.keywords)
        hints = _hits(normalized, _terms(rule.when))
        if not (keywords or hints or matched or (workspaces and rule.workspace_trigger)):
            continue
        signals = [label for label, hit in (
            ("workspace", workspaces), ("file_glob", matched), ("when", hints),
            ("keywords", keywords),
        ) if hit]

        reason = None
        if rule.mode == "auto_session" and not is_trusted:
            if spec.scope == "project":
                reason = "untrusted_project"
            elif isinstance(spec, TeamSpec) and any(
                name in roles and roles[name].scope == "project" for name in spec.members
            ):
                reason = "untrusted_project_member"
        if rule.mode == "auto_session" and not reason and not (keywords or rule.workspace_trigger):
            reason = "weak_signal"
        eligible = rule.mode == "auto_session" and not reason
        if eligible and not AUTO_ACTIVATION_ENABLED:
            reason = "activation_paused"
        candidates.append({
            "target_type": kind,
            "name": spec.name, "scope": spec.scope, "configured_mode": rule.mode,
            "effective_mode": "suggest" if reason else rule.mode,
            "downgraded_reason": reason, "ambiguous_tie": False, "priority": rule.priority,
            "matched_signals": signals, "matched_workspaces": workspaces,
            "matched_files": matched, "matched_terms": hints, "matched_keywords": keywords,
            "eligible_before_pause": eligible,
            "score": {"workspace_match": bool(workspaces), "file_match": bool(matched),
                      "priority": rule.priority, "query_score": len(hints),
                      "keyword_score": len(keywords)},
        })

    candidates.sort(key=_rank)
    if beyond_limit is not None:
        beyond_limit.update(_target(c) for c in candidates[limit:])
    # Resolve ambiguity before truncation, even when the caller requests one result.
    if len(candidates) >= 2:
        first = candidates[0]
        tied = [c for c in candidates if c["score"] == first["score"]]
        if len(tied) > 1 and not (
            first["target_type"] == "team" and all(
                c["target_type"] == "role" and c["name"] in teams[first["name"]].members
                for c in tied[1:]
            )
        ):
            for candidate in tied:
                candidate["ambiguous_tie"] = True
                candidate["eligible_before_pause"] = False
                candidate["effective_mode"] = "suggest"
                if candidate["downgraded_reason"] not in ("untrusted_project", "untrusted_project_member"):
                    candidate["downgraded_reason"] = "ambiguous_tie"
    result = {"recommended": candidates[0] if candidates else None, "candidates": candidates[:limit]}
    if intent is not None:
        _apply_intent(result, intent, query, named)
    return result


def _identity(
    client_id: str, project_root: Path | None, session_handle: str, state_dir: Path | None,
) -> tuple[dict[str, str], Path]:
    for field, value in (("client_id", client_id), ("session_handle", session_handle)):
        if (not isinstance(value, str) or not value.strip() or not value.isprintable()
                or value in (".", "..") or "/" in value or "\\" in value):
            raise RolesError(f"Invalid {field}: expected a non-empty, printable identifier.")
    project = Path(project_root or Path.cwd()).expanduser().resolve()
    canonical = os.path.normcase(str(project))
    key = hashlib.sha256(f"{client_id}\0{canonical}\0{session_handle}".encode()).hexdigest()[:24]
    if state_dir is None:
        state_dir = load_config(project_root=project).state_dir
    return {
        "session_key": key, "client_id": client_id, "project_root": canonical,
        "session_handle": session_handle,
    }, Path(state_dir).expanduser().absolute()


def _session_paths(root: Path, key: str) -> tuple[Path, Path, Path]:
    _managed_path(root.parent, root)
    directory = _managed_path(root, root / "sessions")
    lock = _managed_path(root, directory / f"{key}.lock")
    path = _managed_path(root, directory / f"{key}.json")
    suppressed = _managed_path(root, path.with_suffix(".suppressed"))
    return path, lock, suppressed


@contextmanager
def _session_file(
    root: Path, key: str, *, create: bool = False, check_suppression: bool = False,
) -> Iterator[Path | None]:
    path, lock, suppressed = _session_paths(root, key)
    # A lookup for an inactive conversation should leave no files behind.
    if not create and not path.exists() and not (check_suppression and suppressed.exists()):
        yield None
        return
    with FileLock(lock):
        _managed_path(root, path)
        _managed_path(root, suppressed)
        if suppressed.exists() and not suppressed.is_file():
            raise RolesError(f"Invalid suppression file: {suppressed}")
        yield path if create or path.exists() or check_suppression else None


def _resolve_target(
    target_type: str, name: str, *, project_root: Path, user_root: Path | None,
    state_dir: Path, query: str, tags: Sequence[str], scope: str | None = None,
    include_context: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Keep the persistable definition reference separate from the live render."""
    roots = {"project_root": project_root, "user_root": user_root}
    context: dict[str, Any] = {}
    sources: Sequence[str | RoleSpec]
    if target_type == "role":
        role = load_role(name, scope=scope, **roots)
        scope, members = role.scope, [role.name]
        # Pass the loaded definition to preserve its exact scope even if shadowed.
        sources = [role]
    elif target_type == "team":
        team = load_team(name, scope=scope, **roots)
        scope, members = team.scope, list(team.members)
        sources = members
        if include_context:
            context["team_md"] = team.team_md
    else:
        raise RolesError("target_type must be 'role' or 'team'.")
    if include_context:
        context["members_context"] = [
            build_role_context(source, query=query, tags=tags, state_dir=state_dir, **roots)
            for source in sources
        ]
    reference = {"target_type": target_type, "name": name, "scope": scope, "members": members}
    return reference, context


def _write_session_unlocked(
    path: Path, identity: dict[str, str], reference: dict[str, Any],
    *, extra_patterns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Persist only the reference while the caller holds the conversation lock."""
    now = datetime.now(timezone.utc).isoformat()
    saved = {**identity, **reference, "activated_at": now, "updated_at": now}
    if extra_patterns is not None:
        check_role_content(saved, extra_patterns)
    root = path.parent.parent
    suppressed = _managed_path(root, path.with_suffix(".suppressed"))
    markers = _suppressed_targets(suppressed)
    _managed_path(root, path)
    atomic_write_text(path, json.dumps(saved, ensure_ascii=False, indent=2) + "\n")
    if _target(reference) in markers:
        del markers[_target(reference)]
        _save_suppression(suppressed, markers)
    return saved


def activate_session(
    target_type: str, name: str, *, client_id: str, session_handle: str,
    project_root: Path | None = None, user_root: Path | None = None,
    state_dir: Path | None = None, query: str = "", tags: Sequence[str] = (),
) -> dict[str, Any]:
    """Replace one conversation's reference only after all members render successfully."""
    identity, root = _identity(client_id, project_root, session_handle, state_dir)
    reference, context = _resolve_target(
        target_type, name, project_root=Path(identity["project_root"]), user_root=user_root,
        state_dir=root, query=query, tags=tags,
    )
    with _session_file(root, identity["session_key"], create=True) as path:
        assert path is not None
        saved = _write_session_unlocked(path, identity, reference)
    return {"active": True, **saved, **context}


def _read_session(path: Path, identity: dict[str, str]) -> dict[str, Any]:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RolesError(f"Failed to read {path}: {exc}") from exc
    except ValueError as exc:
        raise RolesError(f"Invalid session JSON: {path}") from exc
    fields = {"target_type", "name", "scope", "members", "activated_at", "updated_at"}
    if (
        not isinstance(saved, dict) or saved.keys() != identity.keys() | fields
        or any(saved[key] != value for key, value in identity.items())
        or saved["target_type"] not in ("role", "team")
        or saved["scope"] not in ("user", "project")
        or not is_valid_definition_name(saved["name"])
        or not isinstance(saved["members"], list) or not saved["members"]
        or not all(is_valid_definition_name(member) for member in saved["members"])
        or not all(isinstance(saved[key], str) for key in ("activated_at", "updated_at"))
    ):
        raise RolesError(f"Invalid or mismatched session reference: {path}")
    return saved


def get_active_session(
    *, client_id: str, session_handle: str, project_root: Path | None = None,
    user_root: Path | None = None, state_dir: Path | None = None,
    include_context: bool = True, query: str = "", tags: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Read an atomic snapshot, refreshing the original definition only for live context."""
    identity, root = _identity(client_id, project_root, session_handle, state_dir)
    if not include_context:
        # Writers publish a complete reference with os.replace. A snapshot may see
        # either side of a concurrent switch or exit, never a partial render.
        try:
            path, _, _ = _session_paths(root, identity["session_key"])
            return {"active": True, **_read_session(path, identity)}
        except FileNotFoundError:
            return None
        except RolesError as exc:
            # On Windows a file being replaced may resolve to a pending-delete
            # path. Discard that result and repeat all checks under the normal lock.
            if os.name != "nt" or not isinstance(exc.__cause__, (PathSecurityError, PermissionError)):
                raise
    with _session_file(root, identity["session_key"]) as path:
        if path is None:
            return None
        saved = _read_session(path, identity)
    if not include_context:
        return {"active": True, **saved}
    reference, context = _resolve_target(
        saved["target_type"], saved["name"], scope=saved["scope"],
        project_root=Path(identity["project_root"]), user_root=user_root, state_dir=root,
        include_context=include_context, query=query, tags=tags,
    )
    return {"active": True, **saved, **reference, **context}


def deactivate_session(
    *, client_id: str, session_handle: str, project_root: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Remove only the reference for this client, project and conversation."""
    identity, root = _identity(client_id, project_root, session_handle, state_dir)
    key = identity["session_key"]
    with _session_file(root, key) as path:
        if path is not None:
            try:
                saved = _read_session(path, identity)
            except RolesError:
                # Corrupt references can still be explicitly removed.
                saved = None
            if saved is not None:
                marker = {field: saved[field] for field in ("target_type", "name", "scope")}
                marker["deactivated_at"] = datetime.now(timezone.utc).isoformat()
                suppressed = _managed_path(root, path.with_suffix(".suppressed"))
                markers = _suppressed_targets(suppressed)
                markers[_target(saved)] = marker
                _save_suppression(suppressed, markers)
            retry_windows_sharing_error(path.unlink)
    return {"active": False, "deactivated": path is not None, "session_key": key}


def _target(item: dict[str, Any]) -> tuple[str, str, str]:
    return item["target_type"], item["name"], item["scope"]


def _save_suppression(path: Path, markers: dict) -> None:
    if not markers:
        path.unlink(missing_ok=True)
        return
    entries = list(markers.values())
    # Preserve the v1.0.0 representation when only one target was exited.
    data = entries[0] if len(entries) == 1 else entries
    atomic_write_text(path, json.dumps(data, ensure_ascii=False) + "\n")


def _suppressed_targets(path: Path) -> dict[tuple[str, str, str], dict[str, str]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(_read_text(path))
    except ValueError as exc:
        raise RolesError(f"Invalid suppression JSON: {path}") from exc
    entries = data if isinstance(data, list) else [data]
    if not entries:
        raise RolesError(f"Invalid suppression reference: {path}")
    result = {}
    for marker in entries:
        if (not isinstance(marker, dict)
                or marker.keys() != {"target_type", "name", "scope", "deactivated_at"}
                or marker["target_type"] not in ("role", "team")
                or marker["scope"] not in ("project", "user")
                or not is_valid_definition_name(marker["name"])
                or not isinstance(marker["deactivated_at"], str)):
            raise RolesError(f"Invalid suppression reference: {path}")
        result[_target(marker)] = marker
    return result


def _apply_intent(
    match: dict[str, Any], intent: str, query: str, named: dict[str, Any] | None,
) -> None:
    """Intersect the host's choice with local matches, never substitute another target."""
    match["recommended"] = None
    if intent in ("none", "mention", "excluded", "uncertain"):
        match["decision"] = intent
        return
    kind, _, name = intent.partition(":")
    if kind not in ("role", "team") or not is_valid_definition_name(name):
        raise RolesError("Expected one route intent or route:role:<name> / route:team:<name>.")
    match["decision"] = "mismatch"
    if not query.strip():
        return
    if named is not None:
        match.update(decision="recommend", recommended=named)
        return
    for candidate in match["candidates"]:
        if (candidate["target_type"], candidate["name"]) != (kind, name):
            continue
        if candidate["ambiguous_tie"]:
            match["decision"] = "tie"
        elif candidate["matched_signals"] == ["workspace"]:
            match["decision"] = "workspace_only"
        else:
            match["decision"] = "recommend"
            match["recommended"] = candidate
        return


def _intent_receipt(result: dict[str, Any]) -> dict[str, Any]:
    action = "未激活"
    advice = "无推荐"
    if result["active_sticky"]:
        result["decision"] = "sticky"
        action = "沿用 " + result["active_session"]["name"]
    elif result["suppressed"]:
        result["decision"] = "suppressed"
        action = "已退出，未激活"
    elif lead := result["recommended"]:
        evidence = "、".join(label for key, label in (
            ("keywords", "领域词"), ("when", "职责描述"), ("file_glob", "任务文件"),
        ) if key in lead["matched_signals"])
        noun = "编队" if lead["target_type"] == "team" else "专员"
        reason = "用户点名" if "name" in lead["matched_signals"] else f"任务意图与{evidence}匹配"
        advice = f"推荐{noun} {lead['name']}｜{reason}"
    if result["decision"] != "recommend":
        result["recommended"] = None
    result["route_summary"] = f"路由已调用｜{advice}｜{action}"
    return result


def _route_result(result: dict[str, Any], **updates: Any) -> dict[str, Any]:
    """One receipt per route call. Never include the query, paths or role prompts."""
    result.update(updates)
    result["auto_activation_enabled"] = AUTO_ACTIVATION_ENABLED
    if "decision" in result:
        return _intent_receipt(result)
    lead = result["recommended"]
    active = result.get("active_session")
    # Older callers still get their diagnostic ranking. Without a host verdict
    # the receipt must not advertise the first keyword hit as a recommendation.
    subject = "仅规则匹配，未推荐" if lead else "候选 无"
    status = "未激活"
    if result["activated"]:
        subject = f"候选 {result['name']}"
        status = f"已激活 {result['name']}"
    elif active:
        status = f"沿用 {active['name']}"
    elif result["suppressed"]:
        status = "已退出，未激活"
    elif lead and not AUTO_ACTIVATION_ENABLED:
        status = "自动激活已暂停，未激活"
    result["route_summary"] = f"路由已调用｜{subject}｜{status}"
    return result


def _resolve_match(
    match: dict[str, Any], active_session: dict[str, Any] | None,
    suppressed: Collection[tuple[str, str, str]],
) -> dict[str, Any]:
    """Resolve a ranked choice against supplied state, without reading or writing a session."""
    candidate = match["recommended"]
    sticky = active_session is not None
    blocked = not sticky and candidate is not None and _target(candidate) in suppressed
    return _route_result(
        dict(match), active=sticky, active_sticky=sticky, suppressed=blocked,
        **({"active_session": active_session} if sticky else {}),
    )


def route_session(
    *, client_id: str, session_handle: str, project_root: Path | None = None,
    user_root: Path | None = None, state_dir: Path | None = None,
    query: str = "", tags: Sequence[str] = (), paths: Sequence[str] = (),
    auto_activate: bool = False, include_context: bool = True,
    trusted_projects: Sequence[str] = (), extra_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Refresh a sticky session or conditionally activate the top match under one lock."""
    identity, root = _identity(client_id, project_root, session_handle, state_dir)
    project = Path(identity["project_root"])
    roots = {"project_root": project, "user_root": user_root}
    intents = [tag.removeprefix("route:") for tag in tags if tag.startswith("route:")]
    if len(intents) > 1:
        raise RolesError("Only one route intent is allowed.")
    # The routing tag is never a memory retrieval tag or a grant of permission.
    render = {**roots, "state_dir": root, "query": query,
              "tags": [tag for tag in tags if not tag.startswith("route:")]}
    may_activate = AUTO_ACTIVATION_ENABLED and auto_activate is True and not intents
    with _session_file(root, identity["session_key"], create=may_activate,
                       check_suppression=True) as path:
        active_session = None
        if path is not None and path.exists():
            saved = _read_session(path, identity)
            reference, context = _resolve_target(
                saved["target_type"], saved["name"], scope=saved["scope"],
                include_context=not intents, **render,
            )
            check_role_content((saved, reference, context), extra_patterns)
            active_session = {"active": True, **saved, **reference}
            if include_context and not intents:
                active_session.update(context)

        match = _match_activation(
            query=query, paths=paths, trusted_projects=trusted_projects,
            intent=intents[0] if intents else None, **roots,
        )
        check_role_content(match, extra_patterns)
        result = {
            "activated": False, "notice_banner": "", **match,
        }
        candidate = match["recommended"]
        suppressed = {}
        if active_session is None and candidate is not None and path is not None:
            suppressed = _suppressed_targets(_managed_path(root, path.with_suffix(".suppressed")))
        result = _resolve_match(result, active_session, suppressed)
        if (result["active_sticky"] or result["suppressed"] or not may_activate
                or candidate is None or path is None or candidate["effective_mode"] != "auto_session"
                or candidate["ambiguous_tie"]):
            return result

        kind, name = candidate["target_type"], candidate["name"]
        check_session_activation(
            extra_patterns, target_type=kind, name=name, client_id=client_id,
            session_handle=session_handle, **render,
        )
        reference, context = _resolve_target(kind, name, **render)
        # A project definition may have appeared since discovery. Do not persist
        # a different target or silently grant trust to a newly shadowed member.
        if reference["scope"] != candidate["scope"]:
            raise RolesError("Target scope changed during activation.")
        if (kind == "team" and reference["scope"] == "user"
                and any(member["scope"] == "project" for member in context["members_context"])
                and identity["project_root"] not in _trusted_roots(trusted_projects)):
            raise RolesError("Team member scope changed during activation.")
        banner = (
            f"[已自动激活：专员 {name}｜回复“退出专员”可关闭]" if kind == "role" else
            f"[已自动激活：编队 {name}｜回复“退出该小队”可关闭]"
        )
        # Check the actual render and all output metadata before committing, even
        # when the client opts out of receiving the context.
        check_role_content((context, banner), extra_patterns)
        saved = _write_session_unlocked(path, identity, reference, extra_patterns=extra_patterns)
        result.update(active=True, activated=True, notice_banner=banner, **saved)
        if include_context:
            result.update(context)
        return _route_result(result)
