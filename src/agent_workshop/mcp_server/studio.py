"""Packaged Studio resource, dynamic role/team MCP exposure, and shortcut sync."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from importlib import resources
from pathlib import Path, PureWindowsPath
from typing import Any, Iterator, Sequence

from agent_workshop.collab.adapters import list_adapters
from agent_workshop.collab.engine import list_tasks
from agent_workshop.core.config import PROJECT_CONFIG_FILENAME, AppConfig
from agent_workshop.core.locking import FileLock, atomic_write_text
from agent_workshop.core.secret_guard import check_blocked_filename, scan_path, scan_text
from agent_workshop.jobs import list_jobs
from agent_workshop.jobs.inbox import inbox_overview
from agent_workshop.roles import (
    RoleSpec,
    RolesError,
    TeamSpec,
    is_valid_definition_name,
    list_role_templates,
    list_roles,
    list_team_templates,
    list_teams,
    load_role,
    load_team,
    require_clean_text,
    resolve_managed_path,
    resolve_scope_root,
    role_to_dict,
    team_to_dict,
)

STUDIO_APP_URI = "ui://agent-workshop/studio.html"
ROLE_RESOURCE_PREFIX = "agent-workshop://role/"
TEAM_RESOURCE_PREFIX = "agent-workshop://team/"
SHORTCUT_MARKER = "<!-- managed-by: agent-workshop-studio-sync -->"
_SHORTCUT_OWNER = re.compile(r"^<!-- agent-workshop-sync-owner: (.*?) -->$", re.MULTILINE)
_SHORTCUT_DIGEST = re.compile(r"^<!-- agent-workshop-sync-sha256: ([0-9a-f]{64}) -->\n", re.MULTILINE)
PLUGIN_DIR_ENV = "AGENT_WORKSHOP_ANTIGRAVITY_PLUGIN_DIR"
CODEX_SKILLS_DIR_ENV = "AGENT_WORKSHOP_CODEX_SKILLS_DIR"
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
STUDIO_RESOURCE_DEFINITION = {
    "uri": STUDIO_APP_URI,
    "name": "Agent Workshop Studio",
    "description": "Interactive setup and oversight UI for Bots (roles), Teams, and Delegated Tasks.",
    "mimeType": MCP_APP_MIME_TYPE,
    "_meta": {"ui": {"prefersBorder": False}},
}
_HTML_LIMIT = 10 * 1024 * 1024
_PREVIEW_LIMIT = 64 * 1024
_REDACTED_PREVIEW = (
    "[REDACTED by Secret Guard: potential secret or scan error detected — run inspect_state for details]"
)


def load_studio_html() -> str:
    override = os.environ.get("AGENT_WORKSHOP_STUDIO_HTML", "").strip()
    source = Path(override).expanduser() if override else resources.files(
        "agent_workshop.mcp_server"
    ).joinpath("ui", "studio.html")
    with source.open("rb") as stream:
        raw = stream.read(_HTML_LIMIT + 1)
    if len(raw) > _HTML_LIMIT:
        raise ValueError("Studio HTML exceeds 10 MiB.")
    html = raw.decode("utf-8")
    if not html.strip():
        raise ValueError("Studio HTML is empty.")
    return html


def resolve_studio_roots(
    project_root: str | Path | None, user_root: str | Path | None, *, user_only: bool = False,
) -> tuple[Path | None, Path]:
    user = resolve_scope_root("user", user_root=Path(user_root) if user_root else None)
    if user_only:
        if project_root:
            raise ValueError("Cannot specify project_root when user_only is true.")
        return None, user
    if project_root:
        return Path(project_root).expanduser().resolve(), user
    return detect_studio_project(), user


def detect_studio_project() -> Path | None:
    cwd = Path.cwd()
    if (
        (cwd / ".git").exists() or (cwd / ".agent-workshop").is_dir()
        or (cwd / PROJECT_CONFIG_FILENAME).is_file()
    ):
        return cwd.resolve()
    return None


def serialize_role(role: RoleSpec) -> dict[str, Any]:
    return role_to_dict(role)


def _state_files(state: Path, directory: Path) -> Iterator[Path]:
    for entry in sorted(directory.iterdir()):
        resolve_managed_path(state, entry)
        if entry.name == ".state.lock":
            continue
        if entry.is_dir():
            yield from _state_files(state, entry)
        elif entry.is_file():
            yield entry


def _state_preview(
    path: Path, extra_patterns: Sequence[str], extra_blocked_filenames: Sequence[str],
) -> str | None:
    # Scan the same bytes we display, including any match spanning the preview limit.
    try:
        if check_blocked_filename(path, extra_blocked_filenames=extra_blocked_filenames):
            return _REDACTED_PREVIEW
        data = path.read_bytes()
        if b"\0" in data:
            return None
        text = data.decode("utf-8")
        report = scan_text(text, source_name=path.name, extra_patterns=extra_patterns)
    except Exception:
        # Scanner diagnostics and read errors must never echo untrusted content.
        return _REDACTED_PREVIEW
    if not report.clean:
        return _REDACTED_PREVIEW
    # The complete input is valid UTF-8. Only a trailing partial character can be dropped.
    return data[:_PREVIEW_LIMIT].decode("utf-8", errors="ignore")


def serialize_team(
    team: TeamSpec, *, include_state_previews: bool = True,
    extra_patterns: Sequence[str] = (), extra_blocked_filenames: Sequence[str] = (),
) -> dict[str, Any]:
    result = team_to_dict(team)
    if include_state_previews and team.state_dir is not None:
        state = resolve_managed_path(team.path, team.state_dir)
        previews: dict[str, str] = {}
        redacted: list[str] = []
        for rel_path in team.shared_state_files:
            path = resolve_managed_path(state, state / rel_path)
            if not path.is_file():
                continue
            preview = _state_preview(path, extra_patterns, extra_blocked_filenames)
            if preview is None:
                continue
            previews[rel_path] = preview
            if preview == _REDACTED_PREVIEW:
                redacted.append(rel_path)
        result["state_previews"] = previews
        result["state_previews_redacted"] = redacted
    return result


def inspect_studio_state(team: TeamSpec, cfg: AppConfig) -> dict[str, Any]:
    if team.state_dir is None:
        raise RolesError(f"Team {team.name!r} does not have squad state.")
    state = resolve_managed_path(team.path, team.state_dir)
    existing = sorted(p.relative_to(state).as_posix() for p in _state_files(state, state))
    report = scan_path(
        state, extra_patterns=cfg.secret_guard.extra_patterns,
        extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames,
        ignore_paths=(".state.lock",), skip_dirs=(),
    )
    return {
        "team": team.name, "state_dir": str(state), "declared_files": list(team.shared_state_files),
        "existing_files": existing, **report.to_dict(),
    }


def _studio_tasks(cfg: AppConfig, project_root: Path | None) -> list[dict[str, Any]]:
    # 左栏可能在没有项目上下文时打开。共享状态目录不能作为默认展示范围。
    if not cfg.modules.collab or project_root is None:
        return []
    tasks = []
    for task in list_tasks(config=cfg):
        root = task.get("repo_root") or task.get("target_dir")
        if isinstance(root, str) and Path(root) == project_root:
            tasks.append(task)
    return tasks


def _allowed_owner_keys(project_root: Path | None) -> tuple[str, ...] | None:
    if project_root is None:
        return None
    return ("user", f"project:{os.path.normcase(str(project_root.resolve()))}")


def build_studio_snapshot(
    cfg: AppConfig, *, project_root: Path | None, user_root: Path | None, tab: str = "bots",
    user_only: bool = False,
) -> dict[str, Any]:
    if tab not in ("bots", "teams", "jobs", "inbox", "overview"):
        raise ValueError("Studio tab must be bots, teams, jobs, inbox, or overview.")
    if user_only:
        project_root = None
    user = resolve_scope_root("user", user_root=user_root)
    roots = {"project_root": project_root, "user_root": user}
    definition_errors: list[dict[str, Any]] = []
    jobs, items = [], []
    summary = {"total": 0, "unread": 0, "read": 0, "resolved": 0, "archived": 0,
               "action_required": 0}
    if cfg.modules.jobs:
        # Scope the query before pagination. Global Studio must not inherit project
        # reports from the shared state directory or shadow user jobs with cwd jobs.
        scope = "user" if project_root is None else None
        listing = list_jobs(**roots, scope=scope)
        jobs = listing["jobs"]
        definition_errors.extend(listing["definition_errors"])
        items, summary = inbox_overview(
            scope=scope, owner_keys=_allowed_owner_keys(project_root),
            state_dir=cfg.state_dir, extra_patterns=cfg.secret_guard.extra_patterns,
        )
    return {
        "tab": tab,
        "modules": {"collab": cfg.modules.collab, "memory": cfg.modules.memory,
                    "roles": cfg.modules.roles, "jobs": cfg.modules.jobs},
        "default_backend": cfg.collab.default_backend,
        "available_backends": list(list_adapters()),
        "user_root": str(user),
        "project_root": str(project_root) if project_root is not None else None,
        "memory_root": str(cfg.memory.root) if cfg.memory.root is not None else None,
        "templates": {"roles": list_role_templates(), "teams": list_team_templates()},
        "roles": list_roles(**roots, include_shadowed=True, errors=definition_errors) if cfg.modules.roles else [],
        "teams": list_teams(**roots, include_shadowed=True, errors=definition_errors) if cfg.modules.roles else [],
        "definition_errors": definition_errors,
        "tasks": _studio_tasks(cfg, project_root),
        "jobs": jobs,
        "inbox_items": items,
        "inbox_summary": summary,
    }


def _format_role_markdown(role: RoleSpec, *, extra_patterns: Sequence[str] = ()) -> str:
    allow = ", ".join(role.allow_paths) or "(none)"
    skills = "\n".join(f"- {skill}" for skill in role.skills)
    sources = []
    for source in role.knowledge:
        # Render only registry metadata. Never open knowledge files or reveal local roots.
        location = "/".join(filter(None, (source.path, source.index_file)))
        if PureWindowsPath(location).anchor:
            location = "[private]"
        sources.append(f"- {source.name} ({location}) — {source.summary}")
    knowledge = "\n".join(sources)
    markdown = (
        f"# Role: {role.name}\n\n"
        f"- **Description**: {role.description}\n"
        f"- **Scope**: `{role.scope}`\n"
        f"- **Default Sandbox**: `{role.default_sandbox}`\n"
        f"- **Backend / Model / Effort**: `{role.backend or 'inherit'}` / "
        f"`{role.model or 'inherit'}` / `{role.effort or 'default'}`\n"
        f"- **Allow Paths**: `{allow}`\n\n"
        f"## Constitution (ROLE.md)\n\n{role.role_md.strip()}\n\n"
        f"## Playbook (PLAYBOOK.md)\n\n{role.playbook_md.strip()}\n\n"
        f"## Bound Skills\n\n{skills or '(none)'}\n\n"
        f"## Knowledge Index\n\n{knowledge or '(none)'}\n\n"
        f"## Lessons (LESSONS.md)\n\n{role.lessons_md.strip()}\n\n"
        f"## Execution Guidance\n\n"
        f"Follow the constitution and playbook strictly. When running in an isolated worker, invoke "
        f"`collab_start(role={role.name!r}, ...)` or inspect with `role_load(name={role.name!r})`.\n"
    )
    require_clean_text(markdown, "role resource", extra_patterns)
    return markdown


def _format_team_markdown(team: TeamSpec, *, extra_patterns: Sequence[str] = ()) -> str:
    lines = [
        f"# Team: {team.name}",
        "",
        f"- **Description**: {team.description}",
        f"- **Kind**: `{team.kind}` | **Sandbox**: `{team.sandbox}` | **Scope**: `{team.scope}`",
        f"- **Members**: {', '.join(f'`{m}`' for m in team.members)}",
        f"- **Max Rounds**: `{team.max_rounds}` | **Conflict Crosscheck**: `{team.conflict_crosscheck}`",
    ]
    if team.shared_state_files:
        lines.append(
            "- **Shared State Files**: " + ", ".join(f"`{f}`" for f in team.shared_state_files)
        )
    if team.actions:
        lines.extend(["", "## Actions"])
        for action in team.actions.values():
            route = (
                f"steps: {' -> '.join(action.steps)}"
                if action.steps
                else f"owner: {action.owner}"
            )
            lines.append(
                f"- `{action.name}` ({route}; reads: {', '.join(action.reads) or 'none'}; "
                f"writes: {', '.join(action.writes) or 'none'}): {action.description}"
            )
    lines.extend([
        "",
        "## Team Charter (TEAM.md)",
        "",
        team.team_md.strip(),
        "",
        "## Execution Guidance",
        "",
        f"Run this team via MCP `team_run(team_name={team.name!r}, ...)` or coordinate members under the charter above.",
        "",
    ])
    markdown = "\n".join(lines)
    require_clean_text(markdown, "team resource", extra_patterns)
    return markdown


def _check_listing(entry: dict[str, Any], cfg: AppConfig) -> None:
    for value in (entry["name"], entry["description"], *entry.get("members", ())):
        require_clean_text(value, "resource or prompt metadata", cfg.secret_guard.extra_patterns)


def list_studio_resources(
    cfg: AppConfig, *, project_root: Path | None = None, user_root: Path | None = None,
) -> list[dict[str, Any]]:
    """List the Studio App UI plus dynamic role and team resources."""
    resources_list: list[dict[str, Any]] = [STUDIO_RESOURCE_DEFINITION]
    if not cfg.modules.roles:
        return resources_list
    project, user = resolve_studio_roots(project_root, user_root)
    for role in list_roles(project_root=project, user_root=user, errors=[]):
        _check_listing(role, cfg)
        resources_list.append({
            "uri": f"{ROLE_RESOURCE_PREFIX}{role['name']}",
            "name": f"role:{role['name']}",
            "title": f"专员 · {role['name']}",
            "description": role["description"],
            "mimeType": "text/markdown",
        })
    for team in list_teams(project_root=project, user_root=user, errors=[]):
        _check_listing(team, cfg)
        members_text = ", ".join(team["members"])
        resources_list.append({
            "uri": f"{TEAM_RESOURCE_PREFIX}{team['name']}",
            "name": f"team:{team['name']}",
            "title": f"编队 · {team['name']}",
            "description": f"[{team['kind']}] {team['description']} (members: {members_text})",
            "mimeType": "text/markdown",
        })
    return resources_list


def read_studio_resource(
    uri: str, cfg: AppConfig, *, project_root: Path | None = None, user_root: Path | None = None,
) -> dict[str, Any]:
    """Read a dynamic role or team Markdown resource packet."""
    if not cfg.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    project, user = resolve_studio_roots(project_root, user_root)
    if uri.startswith(ROLE_RESOURCE_PREFIX):
        name = uri[len(ROLE_RESOURCE_PREFIX):]
        if not is_valid_definition_name(name):
            raise ValueError("Invalid role resource URI.")
        role = load_role(name, project_root=project, user_root=user)
        text = _format_role_markdown(role, extra_patterns=cfg.secret_guard.extra_patterns)
        return {"uri": uri, "mimeType": "text/markdown", "text": text}
    if uri.startswith(TEAM_RESOURCE_PREFIX):
        name = uri[len(TEAM_RESOURCE_PREFIX):]
        if not is_valid_definition_name(name):
            raise ValueError("Invalid team resource URI.")
        team = load_team(name, project_root=project, user_root=user)
        text = _format_team_markdown(team, extra_patterns=cfg.secret_guard.extra_patterns)
        return {"uri": uri, "mimeType": "text/markdown", "text": text}
    raise ValueError("Unknown resource URI.")


def list_studio_prompts(
    cfg: AppConfig, *, project_root: Path | None = None, user_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Expose enabled roles and teams as MCP prompts."""
    if not cfg.modules.roles:
        return []
    project, user = resolve_studio_roots(project_root, user_root)
    prompts: list[dict[str, Any]] = []
    for role in list_roles(project_root=project, user_root=user, errors=[]):
        _check_listing(role, cfg)
        prompts.append({
            "name": f"role-{role['name']}",
            "title": f"召唤专员 · {role['name']}",
            "description": role["description"],
            "arguments": [
                {"name": "task", "description": "请该专员执行的任务或分析问题", "required": False},
                {"name": "target", "description": "目标文件、目录或分支（选填）", "required": False},
            ],
        })
    for team in list_teams(project_root=project, user_root=user, errors=[]):
        _check_listing(team, cfg)
        prompts.append({
            "name": f"team-{team['name']}",
            "title": f"召唤编队 · {team['name']}",
            "description": f"[{team['kind']}] {team['description']}",
            "arguments": [
                {"name": "action", "description": "Squad 动作名（选填，panel/race 可留空）", "required": False},
                {"name": "target", "description": "目标文件、目录或任务上下文（选填）", "required": False},
                {"name": "focus", "description": "关注重点或说明（选填）", "required": False},
            ],
        })
    return prompts


def _resident_instructions(
    target_type: str, name: str, *, activation: dict[str, Any] | None = None,
    project_owner: str | None = None,
) -> str:
    """Keep MCP prompts and both clients' shortcuts in sync."""
    mode = (activation or {}).get("mode", "explicit")
    routing = ""
    if project_owner:
        routing += "仅在所属项目中生效。未经用户明确信任的项目不得自动激活常驻协作。\n\n"
    if mode == "explicit":
        routing += (
            f'仅在用户点名此目标时，首轮或切换任务的 `role_session(action="route", auto_activate=false, ...)` '
            f'使用原话和 `route:{target_type}:{name}`。仅提及时用 `route:mention`，排除时用 `route:excluded`。'
            '同一任务只路由一次。显示 `route_summary`，不得自动激活。\n\n'
        )
    else:
        routing += (
            '自动激活已暂停。仅在首轮或切换任务时调用一次 `role_session(action="route", auto_activate=false, '
            'client_id=..., session_handle=..., project_root=..., query=..., paths=..., tags=[...], include_context=false)`。'
            '所有 role_session 和 studio_open 必须显式传当前项目根目录的绝对路径 project_root，禁止用点号或插件目录。'
            'query 用本轮用户原话，不改写。当前主模型自行判断，不额外调用模型。'
            f'确需本职责时传 `route:{target_type}:{name}`，仅提及、排除、不确定或无需时分别传 '
            '`route:mention`、`route:excluded`、`route:uncertain` 或 `route:none`，只传一个路由标签。'
            '显示 `route_summary`，仅推荐时给出理由，不主动询问是否启动。失败或未调用时明确说明。'
            '不得绕过路由直接激活，严禁自动执行 `team_run` 或 `collab_start`。\n\n'
        )
    if target_type == "role":
        execution = (
            f"按需用 `role_load(name={name!r})` 查阅完整 `ROLE.md`、`PLAYBOOK.md` 和 `LESSONS.md`。"
            f"遵守专员红线与沙箱约束，获准独立委派时才用 `collab_start(role={name!r}, ...)`。"
        )
    else:
        execution = (
            f"按需用 `role_load` 查阅成员契约。仅在用户要求运行编队时调用 `team_run(team_name={name!r}, ...)`，"
            "按编队公约汇总已验证结果与待验证项，保留人工审批。"
        )
    return (
        "## 对话内常驻协作\n\n"
        f"{routing}"
        f'1. 用户明确要求激活时调用 `role_session(action="activate", target_type="{target_type}", name="{name}", '
        "client_id=..., session_handle=..., project_root=...)`，使用当前客户端和本次对话的稳定标识。\n"
        '2. 沿用同一客户端、项目绝对路径和对话句柄。普通追问复用完整上下文，不重复激活或查询。'
        '只查引用用 `role_session(action="status", include_context=false, ...)`。若 `context_deferred=true`、压缩恢复后缺少指令、定义或经验更新、'
        '任务或检索条件变化时，用 `status` 配合 `include_context=true` 和相应 `query`、`tags` 刷新。'
        '仅在用户显式退出时调用 `role_session(action="deactivate", ...)`。普通句中出现“停止”不退出。\n'
        f"3. {execution}\n"
        '4. 仅在用户明确纠错、目标专员唯一且前提、口径、原因齐全时，调用 `role_learn(action="record", '
        'role_name=..., trigger=..., rule=..., reason=...)`。禁止编造原因。成功后在回复末尾附一行含撤销口令的 '
        '`notice`。目标不清先澄清，缺少原因或仅有线索时走 `role_evolve` 候选审批。\n'
    )


def get_studio_prompt(
    name: str,
    arguments: dict[str, Any],
    cfg: AppConfig,
    *,
    project_root: Path | None = None,
    user_root: Path | None = None,
) -> dict[str, Any]:
    """Render an MCP prompt for invoking a named role or team."""
    if not cfg.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    project, user = resolve_studio_roots(project_root, user_root)
    if name.startswith("role-") and is_valid_definition_name(name[5:]):
        role = load_role(name[5:], project_root=project, user_root=user)
        task = str(arguments.get("task") or "").strip()
        target = str(arguments.get("target") or "").strip()
        markdown = _format_role_markdown(role, extra_patterns=cfg.secret_guard.extra_patterns)
        lines = [markdown.strip(), "", _resident_instructions(
            "role", role.name, activation=vars(role.activation),
            project_owner="project" if role.scope == "project" else None,
        ).rstrip()]
        if task or target:
            lines.extend(["", "## Requested Assignment"])
            if task:
                lines.append(f"- **Task**: {task}")
            if target:
                lines.append(f"- **Target**: `{target}`")
        text = "\n".join(lines) + "\n"
        return {
            "description": role.description,
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    if name.startswith("team-") and is_valid_definition_name(name[5:]):
        team = load_team(name[5:], project_root=project, user_root=user)
        require_clean_text(team.description, "team description", cfg.secret_guard.extra_patterns)
        action = str(arguments.get("action") or "").strip()
        target = str(arguments.get("target") or "").strip()
        focus = str(arguments.get("focus") or "").strip()
        markdown = _format_team_markdown(team, extra_patterns=cfg.secret_guard.extra_patterns)
        lines = [markdown.strip(), "", _resident_instructions(
            "team", team.name, activation=vars(team.activation),
            project_owner="project" if team.scope == "project" else None,
        ).rstrip()]
        if action or target or focus:
            lines.extend(["", "## Requested Run"])
            if action:
                lines.append(f"- **Action**: `{action}`")
            if target:
                lines.append(f"- **Target**: `{target}`")
            if focus:
                lines.append(f"- **Focus**: {focus}")
        text = "\n".join(lines) + "\n"
        return {
            "description": team.description,
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    raise ValueError(f"Unknown prompt {name!r}.")


def _default_plugin_dir() -> Path:
    override = os.environ.get(PLUGIN_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "config" / "plugins" / "agent-workshop"


def _default_codex_skills_dir() -> Path:
    override = os.environ.get(CODEX_SKILLS_DIR_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".codex" / "skills"


def _yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _shortcut_metadata(owner: str) -> str:
    return f"{SHORTCUT_MARKER}\n<!-- agent-workshop-sync-owner: {owner} -->\n"


def _shortcut_slug(slug: str) -> str:
    if len(slug) <= 64:
        return slug
    return f"{slug[:55]}-{hashlib.sha256(slug.encode('utf-8')).hexdigest()[:8]}"


def _public_text(value: str, activation: dict[str, Any]) -> str:
    """Keep local roots and multiline metadata out of global shortcuts."""
    for workspace in activation.get("workspaces", ()):
        if PureWindowsPath(workspace).anchor:
            # Also cover workspaces with spaces and mixed Windows separators.
            pattern = r"[/\\]".join(re.escape(part) for part in re.split(r"[/\\]", workspace))
            value = re.sub(pattern, "[private]", value, flags=re.IGNORECASE)
    # Free text can also contain paths that aren't workspace selectors.
    value = re.sub(
        r"(?<![a-zA-Z0-9_./])(?:[A-Za-z]:[/\\]|\\|/(?!/)|(?<!:)//)\S+", "[private]", value,
    )
    value = "".join(c if c.isprintable() else " " for c in value)
    return " ".join(value.split()).replace("<!--", "").replace("-->", "").replace("---", "")


def _shortcut_description(base: str, activation: dict[str, Any]) -> str:
    mode = activation.get("mode", "explicit")
    when = _public_text(activation.get("when", ""), activation)
    summary = ""
    if mode in ("auto_session", "suggest"):
        globs = [
            glob for glob in activation.get("file_globs", ())
            if not PureWindowsPath(glob).anchor and ".." not in PureWindowsPath(glob).parts
            and ":" not in glob and glob.isprintable() and "<" not in glob and ">" not in glob
        ]
        files = f" 文件 {', '.join(globs)}" if globs else ""
        scope = "限指定工作区" if activation.get("workspaces") else "无工作区限制"
        summary = (
            f' [{mode}] {when} {scope}。仅首轮或新任务用用户原话 role_session(action="route", auto_activate=false)，'
            f'展示 route_summary，不主动询问，自动激活已暂停。{files}'
        )
    if len(base) + len(summary) <= 1024:
        return base + summary
    # Keep routing instructions visible even when the base or glob list is very long.
    summary = summary[:900]
    return base[:1021 - len(summary)] + summary + "..."


@dataclass(frozen=True)
class _Shortcut:
    owner: str
    kind: str
    definition: dict[str, Any]

    def render(self, slug: str, *, agent: bool = False) -> str:
        data = self.definition
        name = data["name"]
        activation = data.get("activation") or {}
        description = _public_text(data["description"], activation)
        base = description
        if self.kind == "role":
            backend = _public_text(data.get("backend") or "inherit", activation)
            sandbox = data["default_sandbox"]
            if agent:
                body = (
                    f"# {name}\n\n你是 Agent Workshop 托管专员 `{name}`"
                    f"（默认沙箱 `{sandbox}`，引擎 `{backend}`）。"
                )
            else:
                body = (
                    f"# 专员：{name}\n\n- 职责：{description}\n"
                    f"- 默认沙箱：`{sandbox}` | 默认引擎：`{backend}` | 作用域：`{data['scope']}`"
                )
        else:
            members = ", ".join(data["members"])
            base = f"[{data['kind']}] {description}"
            if agent:
                body = (
                    f"# {name}\n\n你是 Agent Workshop 托管编队 `{name}`"
                    f"（`{data['kind']}`，成员 `{members}`）的协调入口。"
                )
            else:
                actions = ", ".join(sorted(data.get("actions") or {})) or "无"
                body = (
                    f"# 编队：{name}\n\n- 职责：{description}\n"
                    f"- 模式：`{data['kind']}` | 沙箱：`{data['sandbox']}` | 成员：`{members}`\n"
                    f"- 动作路由：`{actions}`"
                )
        instructions = _resident_instructions(
            self.kind, name, activation=activation,
            project_owner=self.owner if self.owner != "user" else None,
        )
        metadata = _shortcut_metadata(self.owner)
        content = (
            f"---\nname: {slug}\ndescription: {_yaml_quote(_shortcut_description(base, activation))}\n"
            f"---\n\n{metadata}{body}\n\n{instructions}"
        )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        stamped = f"{metadata}<!-- agent-workshop-sync-sha256: {digest} -->\n"
        return content.replace(metadata, stamped, 1)


def _shortcut_scopes(project: Path | None) -> list[tuple[str, str, str]]:
    scopes = [("user", "user", "")]
    if project is not None:
        key = hashlib.sha256(project.as_posix().encode("utf-8")).hexdigest()[:12]
        scopes.append(("project", f"project:{key}", f"proj-{key[:8]}-"))
    return scopes


def _shortcut_entries(
    scopes: list[tuple[str, str, str]], roles: list[dict[str, Any]], teams: list[dict[str, Any]],
) -> Iterator[tuple[str, _Shortcut]]:
    for scope, owner, prefix in scopes:
        role_names = {role["name"] for role in roles if role["scope"] == scope}
        for kind, definitions in (("role", roles), ("team", teams)):
            for definition in definitions:
                if definition["scope"] != scope:
                    continue
                name = definition["name"]
                qualifier = "team-" if kind == "team" and name in role_names else ""
                slug = _shortcut_slug(f"{prefix}{qualifier}{name}")
                yield slug, _Shortcut(owner, kind, definition)


def _shortcut_catalog(project: Path | None, user: Path) -> tuple[list[tuple[str, _Shortcut]], set[str]]:
    errors: list[dict[str, Any]] = []
    roots = {"project_root": project, "user_root": user, "include_shadowed": True}
    roles = list_roles(**roots, errors=errors)
    teams = list_teams(**roots, errors=errors)
    if errors:
        raise RolesError("Invalid role or team definitions. Refusing to infer stale shortcuts.")
    scopes = _shortcut_scopes(project)
    return list(_shortcut_entries(scopes, roles, teams)), {owner for _, owner, _ in scopes}


def _discover_shortcuts(project: Path | None, user: Path) -> tuple[dict[str, _Shortcut], set[str]]:
    entries, owners = _shortcut_catalog(project, user)
    shortcuts: dict[str, _Shortcut] = {}
    for slug, shortcut in entries:
        if slug in shortcuts:
            raise RolesError(f"shortcut slug collision: {slug!r}")
        shortcuts[slug] = shortcut
    return shortcuts, owners


def _unlinked_stat(path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if stat.S_ISLNK(info.st_mode) or path.is_symlink() or reparse:
        raise RolesError(f"Linked managed path is not allowed: {path}")
    return info


def _check_real_dir(path: Path, label: str) -> bool:
    """Inspect ancestors before descending. Never resolve a link to its destination."""
    path = path.absolute()
    if ".." in path.parts:
        raise RolesError(f"Invalid {label} path: {path}")
    for part in (*reversed(path.parents), path):
        info = _unlinked_stat(part)
        if info is None:
            return False
        if not stat.S_ISDIR(info.st_mode):
            raise RolesError(f"Expected a directory for {label}: {part}")
    return True


def _check_real_file(path: Path) -> bool:
    if not _check_real_dir(path.parent, "managed directory"):
        return False
    info = _unlinked_stat(path)
    if info is None:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise RolesError(f"Invalid or hard-linked managed file: {path}")
    return True


class _ClientMissing(RolesError):
    """Only absent, implicitly selected clients may be skipped in an all-client sync."""


def _client_root(client: str, override: Path | None) -> Path:
    if client == "codex":
        root = (override or _default_codex_skills_dir()).expanduser().absolute()
        if root.name.startswith(".") or ".system" in root.parts:
            raise RolesError(f"Protected Codex skills directory: {root}")
        if not _check_real_dir(root.parent, "Codex parent"):
            raise _ClientMissing(f"Codex parent directory does not exist: {root.parent}")
        _check_real_dir(root, "Codex skills")
        return root

    root = (override or _default_plugin_dir()).expanduser().absolute()
    if not _check_real_dir(root, "Antigravity plugin"):
        raise _ClientMissing(f"Antigravity plugin directory does not exist: {root}")
    for marker in ("plugin.json", "mcp_config.json"):
        info = _unlinked_stat(root / marker)
        if info and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            return root
    raise _ClientMissing(f"Antigravity plugin directory has no plugin.json or mcp_config.json: {root}")


def _shortcut_integrity(path: Path, raw: bytes) -> tuple[str | None, str]:
    """Inspect a single read. Never infer ownership from a legacy marker alone."""
    # Even a damaged body may have a recognizable header. Never trust lossy decoding.
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    owners = [m[1] for line in lines if (m := _SHORTCUT_OWNER.fullmatch(line))]
    if (lines.count(SHORTCUT_MARKER) != 1 or len(owners) != 1
            or not re.fullmatch(r"user|project:[0-9a-f]{12}", owners[0])):
        return None, "unmanaged"
    owner = owners[0]
    digest = _SHORTCUT_DIGEST.search(text)
    if digest is None:
        return owner, "modified" if "agent-workshop-sync-sha256:" in text else "unsigned"
    slug = path.parent.name if path.name == "SKILL.md" else path.stem
    unsigned, count = _SHORTCUT_DIGEST.subn("", text)
    valid = (
        count == 1 and text.encode("utf-8") == raw
        and text.startswith(f"---\nname: {slug}\n")
        and text[:digest.start()].endswith(_shortcut_metadata(owner))
        and hashlib.sha256(unsigned.encode("utf-8")).hexdigest() == digest[1]
    )
    return owner, "intact" if valid else "modified"


@dataclass
class _SyncPlan:
    root: Path
    codex: bool
    desired: dict[Path, tuple[_Shortcut, str]]
    existing: list[Path]
    report: dict[str, Any]


def _shortcut_files(client: str, root: Path, slug: str, shortcut: _Shortcut) -> Iterator[tuple[Path, str]]:
    skills = root if client == "codex" else root / "skills"
    yield skills / slug / "SKILL.md", shortcut.render(slug)
    if client == "antigravity":
        yield root / "agents" / f"{slug}.md", shortcut.render(slug, agent=True)


def _prepare_sync(
    cfg: AppConfig, client: str, root: Path, shortcuts: dict[str, _Shortcut],
) -> _SyncPlan:
    codex = client == "codex"
    skills = root if codex else root / "skills"
    agents = root / "agents"
    desired = {}
    for slug, shortcut in shortcuts.items():
        for path, content in _shortcut_files(client, root, slug, shortcut):
            desired[path] = (shortcut, content)
    for path, (_, content) in desired.items():
        require_clean_text(content, path.name, cfg.secret_guard.extra_patterns)
        _check_real_file(path)

    report: dict[str, Any] = {
        "synced_roles": [], "synced_teams": [], "written_files": [],
        "removed_files": [], "skipped_unmanaged": [], "skipped_modified": [],
    }
    if codex:
        report.update(target="codex", skills_dir=str(root))
    else:
        report["plugin_dir"] = str(root)

    # Check stale paths as well, before either client writes its first file.
    existing = []
    if _check_real_dir(skills, "skills"):
        for sub in sorted(skills.iterdir()):
            info = _unlinked_stat(sub)
            if not info or not stat.S_ISDIR(info.st_mode):
                continue
            skill = sub / "SKILL.md"
            present = _check_real_file(skill)
            if sub.name.startswith("."):
                hidden = skill if present else sub
                report["skipped_unmanaged"].append(hidden.relative_to(root).as_posix())
            elif present:
                existing.append(skill)
            elif any(sub.iterdir()):
                # Never turn a populated user directory into a managed skill.
                desired.pop(skill, None)
                report["skipped_unmanaged"].append(sub.relative_to(root).as_posix())
    if not codex and _check_real_dir(agents, "agents"):
        for path in sorted(agents.iterdir()):
            if path.suffix == ".md" and _check_real_file(path):
                existing.append(path)
    return _SyncPlan(root, codex, desired, existing, report)


def _apply_sync(plan: _SyncPlan, active_owners: set[str]) -> None:
    root, report = plan.root, plan.report
    for directory in ([root] if plan.codex else [root / "skills", root / "agents"]):
        if not _check_real_dir(directory, "shortcut directory"):
            directory.mkdir()
    ready: dict[tuple[str, str, str], int] = {}
    for path in dict.fromkeys([*plan.desired, *plan.existing]):
        relative = path.relative_to(root).as_posix()
        desired = plan.desired.get(path)
        # Recheck at the point of use. Only the selected owners can prune stale files.
        raw = None
        if _check_real_file(path):
            try:
                raw = path.read_bytes()
            except PermissionError:
                # An unreadable entry cannot establish ownership, even if it is stale.
                report["skipped_unmanaged"].append(relative)
                continue
            owner, integrity = _shortcut_integrity(path, raw)
            if owner not in active_owners or (desired and owner != desired[0].owner):
                if plan.codex or desired or (owner is None and SHORTCUT_MARKER.encode() in raw):
                    report["skipped_unmanaged"].append(relative)
                continue
            if integrity != "intact":
                report["skipped_modified"].append(relative)
                continue
            if not desired:
                path.unlink()
                report["removed_files"].append(relative)
                if path.name == "SKILL.md" and not any(path.parent.iterdir()):
                    path.parent.rmdir()
                continue
        if desired:
            shortcut, content = desired
            if raw != content.encode("utf-8"):
                atomic_write_text(path, content)
                report["written_files"].append(relative)
            name = shortcut.definition["name"]
            entity = (shortcut.owner, shortcut.kind, name)
            ready[entity] = ready.get(entity, 0) + 1
            # Antigravity requires both the skill and the agent entry.
            if ready[entity] == (1 if plan.codex else 2):
                report[f"synced_{shortcut.kind}s"].append(name)


def _shortcut_lock(cfg: AppConfig) -> FileLock:
    lock = cfg.state_dir / "locks" / "sync-shortcuts.lock"
    _check_real_file(lock)
    return FileLock(lock)


def _sync_shortcuts(
    cfg: AppConfig, targets: dict[str, Path | None], *,
    project_root: Path | None, user_root: Path | None, user_only: bool,
) -> dict[str, Any]:
    if not cfg.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    both = len(targets) == 2
    clients: dict[str, dict[str, Any]] = {}
    with _shortcut_lock(cfg):
        roots = {}
        for client, override in targets.items():
            try:
                roots[client] = _client_root(client, override)
            except _ClientMissing as exc:
                if not both or override is not None:
                    raise
                clients[client] = {"status": "skipped", "reason": str(exc)}
        if not roots:
            raise RolesError("No client shortcuts synced: " + " / ".join(
                item["reason"] for item in clients.values()
            ))
        if len(roots) == 2 and roots["codex"] == roots["antigravity"] / "skills":
            raise RolesError("Codex and Antigravity cannot share a skills directory.")
        project, user = resolve_studio_roots(project_root, user_root, user_only=user_only)
        shortcuts, owners = _discover_shortcuts(project, user)
        plans = {
            client: _prepare_sync(cfg, client, root, shortcuts)
            for client, root in roots.items()
        }
        for client, plan in plans.items():
            try:
                _apply_sync(plan, owners)
            except RolesError:
                # A link detected on recheck must abort even during a dual sync.
                raise
            except (OSError, RuntimeError) as exc:
                if not both:
                    raise
                clients[client] = {**plan.report, "status": "error", "error": str(exc)}
            else:
                if not both:
                    if not plan.codex:
                        # The single-client Antigravity response predates skipped_modified.
                        plan.report["skipped_unmanaged"].extend(plan.report.pop("skipped_modified"))
                    return plan.report
                clients[client] = {**plan.report, "status": "ok"}

    if not any(item["status"] == "ok" for item in clients.values()):
        reasons = [item.get("reason") or item["error"] for item in clients.values()]
        raise RolesError("No client shortcuts synced: " + " / ".join(reasons))
    result = {
        "target": "all", "clients": clients,
        "partial_failure": any(item["status"] == "error" for item in clients.values()),
    }
    for key in ("synced_roles", "synced_teams", "written_files", "removed_files",
                "skipped_unmanaged", "skipped_modified"):
        values = [value for item in clients.values() for value in item.get(key, ())]
        result[key] = list(dict.fromkeys(values)) if key.startswith("synced_") else values
    return result


def sync_antigravity_shortcuts(
    cfg: AppConfig,
    *,
    project_root: Path | None = None,
    user_root: Path | None = None,
    plugin_dir: Path | None = None,
    user_only: bool = False,
) -> dict[str, Any]:
    """Generate managed `skills/` and `agents/` shortcuts in the local Antigravity plugin."""
    return _sync_shortcuts(
        cfg, {"antigravity": plugin_dir}, project_root=project_root, user_root=user_root,
        user_only=user_only,
    )


def sync_codex_shortcuts(
    cfg: AppConfig,
    *,
    project_root: Path | None = None,
    user_root: Path | None = None,
    skills_dir: Path | None = None,
    user_only: bool = False,
) -> dict[str, Any]:
    """Install only owned, unmodified skills under the local Codex skills directory."""
    return _sync_shortcuts(
        cfg, {"codex": skills_dir}, project_root=project_root, user_root=user_root,
        user_only=user_only,
    )


def sync_client_shortcuts(
    cfg: AppConfig,
    *,
    target: str = "antigravity",
    project_root: Path | None = None,
    user_root: Path | None = None,
    plugin_dir: Path | None = None,
    codex_skills_dir: Path | None = None,
    user_only: bool = False,
) -> dict[str, Any]:
    roots = {"project_root": project_root, "user_root": user_root, "user_only": user_only}
    if target == "antigravity":
        return sync_antigravity_shortcuts(cfg, plugin_dir=plugin_dir, **roots)
    if target == "codex":
        return sync_codex_shortcuts(cfg, skills_dir=codex_skills_dir, **roots)
    if target == "all":
        return _sync_shortcuts(cfg, {"antigravity": plugin_dir, "codex": codex_skills_dir}, **roots)
    raise RolesError(f"Unknown shortcut target: {target!r}.")
