"""Newline-delimited JSON-RPC transport and agent-workshop tool handlers."""

from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from io import TextIOWrapper
from pathlib import Path
from typing import Any, NoReturn, Sequence, TextIO

from agent_workshop import __version__
from agent_workshop.collab.adapters import AdapterError
from agent_workshop.collab.engine import (
    CollabError,
    apply_task,
    check_task,
    cleanup_task,
    get_task_status,
    list_tasks,
    resume_task,
    start_task,
)
from agent_workshop.core.config import (
    PROJECT_CONFIG_FILENAME, AppConfig, ConfigError, SecretGuardConfig, load_config,
)
from agent_workshop.core.git_ops import GitError
from agent_workshop.core.locking import FileLockError
from agent_workshop.core.secret_guard import scan_path
from agent_workshop.jobs import (
    JobsError,
    append_review,
    create_job,
    delete_job,
    get_inbox_item,
    inbox_summary,
    job_to_dict,
    list_inbox_items,
    list_jobs,
    load_job,
    mark_inbox_item,
    merge_selected_branches,
    remove_antigravity_job,
    require_clean_job_text,
    run_job,
    sync_antigravity_job,
    update_job,
)
from agent_workshop.mcp_server.schemas import (
    ROLE_SESSION_ACTIONS,
    ROLE_SESSION_COMMON,
    TOOL_DEFINITIONS,
    TOOL_MODULES,
    InvalidParamsError,
    get_enabled_tool_definitions,
    validate_arguments,
)
from agent_workshop.mcp_server.health import check_role_health
from agent_workshop.mcp_server.shortcut_sync import shortcut_plan
from agent_workshop.mcp_server.studio import (
    MCP_APP_MIME_TYPE,
    STUDIO_APP_URI,
    STUDIO_RESOURCE_DEFINITION,
    _allowed_owner_keys,
    build_studio_snapshot,
    detect_studio_project,
    get_studio_prompt,
    inspect_studio_state,
    list_studio_prompts,
    list_studio_resources,
    load_studio_html,
    read_studio_resource,
    resolve_studio_roots,
    serialize_role,
    serialize_team,
    sync_client_shortcuts,
)
from agent_workshop.memory import MemoryError
from agent_workshop.memory.lint import lint_memory
from agent_workshop.memory.router import route_memory
from agent_workshop.roles import (
    LessonConflictError,
    RolesError,
    activate_session,
    apply_consolidate_lessons,
    check_role_content as _check_role_content,
    check_session_activation as _check_activation,
    create_role,
    create_team,
    deactivate_session,
    delete_role,
    delete_team,
    discard_candidate,
    distill_lessons,
    get_active_session,
    list_candidates,
    list_roles,
    list_teams,
    load_role,
    load_team,
    match_activation,
    preview_consolidate_lessons,
    preview_context,
    promote_candidate,
    propose_candidate,
    recall_lessons,
    record_lesson,
    rollback_lessons,
    run_route_regression,
    undo_lesson,
    update_role,
    update_team,
)
from agent_workshop.roles.route_history import read_history, route_interaction


_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26")
_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOL_DEFINITIONS}
_TOOL_ALIASES = {"collab_review": "collab_check"}
_ROLE_LEARN_OPERATION_FIELDS = {
    "record": {"trigger", "rule", "reason", "tier", "tags", "scope", "idempotency_key",
               "session_id", "message_id"},
    "undo": {"lesson_id", "session_id"},
    "recall": {"query", "tags", "topic_limit", "record_hits"},
    "consolidate_preview": set(),
    "consolidate_apply": {"expected_source_hash", "expected_plan_hash", "curated_entries",
                          "confirm_custom", "max_snapshots"},
    "rollback": {"snapshot_id", "expected_current_hash", "confirm_overwrite"},
}
_STUDIO_COMMON_FIELDS = {"operation", "name", "scope", "project_root", "user_root", "user_only"}
_STUDIO_ROLE_EDIT_FIELDS = {
    "description", "default_sandbox", "backend", "model", "effort", "allow_paths",
    "max_lessons", "role_md", "playbook_md", "lessons_md",
    "skills", "knowledge", "core_lessons_limit", "activation",
}
_STUDIO_TEAM_EDIT_FIELDS = {
    "kind", "description", "members", "sandbox", "max_rounds", "conflict_crosscheck",
    "team_md", "shared_state_files", "actions", "activation",
}
_PREVIEW_FIELDS = {"query", "tags", "topic_limit", "char_budget"}
_STUDIO_OPERATION_FIELDS = {
    "studio_role_manage": {
        "load": set(),
        "context_preview": _PREVIEW_FIELDS,
        "delete": set(),
        "create": _STUDIO_ROLE_EDIT_FIELDS | {"from_template", "force"},
        "update": _STUDIO_ROLE_EDIT_FIELDS | {"expected_lessons_hash"},
        "list_candidates": set(),
        "propose": {"trigger", "mistake", "rule", "evidence", "slug"},
        "promote": {"candidate_id", "target"},
        "discard": {"candidate_id"},
        "distill": {"apply", "merged_entries"},
        "consolidate_preview": set(),
        "consolidate_apply": _ROLE_LEARN_OPERATION_FIELDS["consolidate_apply"],
        "rollback_lessons": _ROLE_LEARN_OPERATION_FIELDS["rollback"],
    },
    "studio_team_manage": {
        "load": set(),
        "context_preview": _PREVIEW_FIELDS,
        "delete": set(),
        "inspect_state": set(),
        "create": _STUDIO_TEAM_EDIT_FIELDS | {"from_template", "force"},
        "update": _STUDIO_TEAM_EDIT_FIELDS,
    },
}
_STUDIO_ROLE_REQUIRED_FIELDS = {
    "propose": {"trigger", "mistake", "rule", "evidence"},
    "promote": {"candidate_id"},
    "discard": {"candidate_id"},
    "consolidate_apply": {"expected_source_hash"},
}
# Each pair lists required and optional fields. Studio shares the model's gates
# and adds run_now to its editor with precisely the job_run options.
_JOB_SECTIONS = {"schedule", "source", "assignee"}
_JOB_OPTIONAL = {"scope", "name", "description", "policy", "notify"}
_RUN_JOB = ({"job_id"}, {"scope", "dry_run", "force_review", "write_inbox",
                         "max_pair_checks", "extra_patterns"})
_MERGE_TIPS = {"job_id", "expected_base_oid", "branch_oids"}
_JOB_MANAGE_OPERATIONS = {
    "list": (set(), {"scope"}),
    "load": ({"job_id"}, {"scope"}),
    "create": ({"job_id"} | _JOB_SECTIONS, _JOB_OPTIONAL),
    "update": ({"job_id"}, _JOB_SECTIONS | _JOB_OPTIONAL),
    "delete": ({"job_id", "scope"}, set()),
    "sync_antigravity": ({"job_id"}, {"scope", "config_dir", "server_name"}),
    "remove_antigravity": ({"job_id", "scope"}, {"config_dir"}),
    "merge_preview": (_MERGE_TIPS, {"scope", "fetch"}),
    "merge_apply": (_MERGE_TIPS | {"confirm_merge"}, {"scope", "fetch", "expected_repo_identity"}),
}
_INBOX_OPERATIONS = {
    "list": (set(), {"status", "job_id", "scope", "limit", "offset", "extra_patterns"}),
    "show": ({"item_id"}, {"extra_patterns"}),
    "mark": ({"item_id", "status"}, {"extra_patterns"}),
    "append_review": ({"item_id", "run_id", "expected_branch_oids", "branch_reviews"},
                      {"review_stage", "summary_note", "extra_patterns"}),
    "summary": (set(), {"scope", "extra_patterns"}),
}
_JOBS_OPERATIONS = {
    "job_manage": _JOB_MANAGE_OPERATIONS,
    "job_run": {"run": _RUN_JOB},
    "studio_job_manage": {**_JOB_MANAGE_OPERATIONS, "run_now": _RUN_JOB},
    "inbox_manage": _INBOX_OPERATIONS,
    "studio_inbox_manage": _INBOX_OPERATIONS,
}
_GIT_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_RequestId = str | int | float | None
_ToolResult = tuple[dict[str, Any], bool]


def _rpc_error(request_id: _RequestId, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


_ACTIVATION_INLINE_BYTES = 8 * 1024


def _session_text(payload: dict[str, Any]) -> str:
    # Keep the original 8 KiB boundary independent of compact tool text.
    return json.dumps(payload, allow_nan=False, ensure_ascii=False, indent=2)


def _activation_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    """Defer large prompts as a unit. Never truncate a member's instructions."""
    if len(_session_text(payload).encode("utf-8", errors="backslashreplace")) <= _ACTIVATION_INLINE_BYTES:
        return payload
    return {
        **{k: v for k, v in payload.items() if k not in ("team_md", "members_context")},
        "context_deferred": True,
        "context_hint": (
            '执行前按需取回完整上下文，用 role_session(action="status", '
            'include_context=true)，沿用原 client_id、project_root、session_handle、'
            'user_root、query 和 tags。'
        ),
    }


def _tool_result(payload: dict[str, Any], is_error: bool) -> dict[str, Any]:
    # Compact the tool's JSON text. Keep structured data and RPC framing intact.
    encoded = json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    # Filesystem strings can include lone surrogates. Escape just those invalid code points.
    if re.search(r"[\ud800-\udfff]", encoded):
        encoded = encoded.encode("utf-8", errors="backslashreplace").decode("utf-8")
    return {
        "content": [{"type": "text", "text": encoded}],
        "structuredContent": payload,
        "isError": is_error,
    }


def _reject_json_constant(constant: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant: {constant}")


def _require_tool_enabled(name: str, cfg: AppConfig) -> None:
    module = TOOL_MODULES[_TOOL_ALIASES.get(name, name)]
    if module != "core" and not getattr(cfg.modules, module):
        raise InvalidParamsError(f"Tool {name!r} is disabled because module {module!r} is disabled.")


def _tool_target_dir(arguments: dict[str, Any]) -> Path:
    for key in ("project_root", "repo", "memory_root"):
        if root := arguments.get(key):
            return Path(root).expanduser().resolve()
    if path := arguments.get("target_path"):
        target = Path(path).expanduser()
        return (target if target.is_dir() else target.parent).resolve()
    return Path.cwd()


def _check_operation_fields(
    operation: str, arguments: dict[str, Any], allowed: set[str], required: set[str],
) -> None:
    unexpected = arguments.keys() - allowed
    if unexpected:
        fields = ", ".join(repr(field) for field in sorted(unexpected))
        raise InvalidParamsError(f"Unexpected arguments for {operation!r}: {fields}.")
    missing = required - arguments.keys()
    if missing:
        fields = ", ".join(repr(field) for field in sorted(missing))
        raise InvalidParamsError(f"Missing required arguments for {operation!r}: {fields}.")


_OVERVIEW_FIELDS = {
    "role_health": (set(), {"target"}),
    "route_regression": ({"cases"}, {"overrides"}),
    "sync_preview": (set(), {"target", "selection", "mode"}),
    "sync_apply": ({"expected_plan_hash", "confirm"}, {"target", "selection", "mode", "confirm_cleanup"}),
}


def _validate_operation(tool: str, arguments: dict[str, Any]) -> set[str] | None:
    """Check caller-supplied fields before defaults and select the applicable schema fields."""
    if tool == "studio_overview_action":
        operation = arguments.get("operation")
        if isinstance(operation, str) and operation in _OVERVIEW_FIELDS:
            mandatory, optional = _OVERVIEW_FIELDS[operation]
            allowed = {"operation", "project_root", "user_root", "user_only"} | mandatory | optional
            _check_operation_fields(operation, arguments, allowed, mandatory)
            return allowed
        if {"cases", "overrides"}.intersection(arguments):
            raise InvalidParamsError("cases and overrides apply only to route_regression.")
        if {"selection", "mode", "expected_plan_hash", "confirm", "confirm_cleanup"}.intersection(arguments):
            raise InvalidParamsError("Selective sync fields apply only to sync_preview and sync_apply.")
    if tool in _JOBS_OPERATIONS:
        return _validate_job_operation(tool, arguments)
    if tool == "role_session":
        operation = arguments.get("action")
        if not isinstance(operation, str):
            return None
        if operation not in ROLE_SESSION_ACTIONS:
            raise InvalidParamsError(f"Unsupported operation for {tool!r}.")
        mandatory, optional = ROLE_SESSION_ACTIONS[operation]
        allowed = ROLE_SESSION_COMMON.union(mandatory, optional)
        _check_operation_fields(operation, arguments, allowed, set(mandatory))
        return allowed
    if tool == "role_learn":
        operation = arguments.get("action")
        operations = _ROLE_LEARN_OPERATION_FIELDS
        common = {"action", "role_name", "project_root", "user_root", "extra_patterns"}
        required = {"record": {"trigger", "rule", "reason"},
                    "consolidate_apply": {"expected_source_hash"}}
    elif tool in _STUDIO_OPERATION_FIELDS:
        operation = arguments.get("operation")
        operations = _STUDIO_OPERATION_FIELDS[tool]
        common = _STUDIO_COMMON_FIELDS
        required = _STUDIO_ROLE_REQUIRED_FIELDS if tool == "studio_role_manage" else {}
        if operation == "context_preview":
            required = {"context_preview": {"scope"}}
    else:
        return None
    if not isinstance(operation, str):
        return None  # The schema checks the selector's type and presence.
    if operation not in operations:
        raise InvalidParamsError(f"Unsupported operation for {tool!r}.")

    allowed = common | operations[operation]
    _check_operation_fields(operation, arguments, allowed, required.get(operation, set()))
    if "expected_lessons_hash" in arguments and "lessons_md" not in arguments:
        raise InvalidParamsError("expected_lessons_hash requires 'lessons_md'.")
    if operation == "undo" and not {"lesson_id", "session_id"}.intersection(arguments):
        raise InvalidParamsError("Undo requires 'lesson_id' or 'session_id'.")
    if (operation == "consolidate_apply"
            and not {"expected_plan_hash", "curated_entries"}.intersection(arguments)):
        raise InvalidParamsError("Apply requires 'expected_plan_hash' or 'curated_entries'.")
    if arguments.get("confirm_overwrite") is True and "expected_current_hash" not in arguments:
        raise InvalidParamsError("Overwrite confirmation requires 'expected_current_hash'.")
    return allowed


def _validate_job_operation(tool: str, arguments: dict[str, Any]) -> set[str] | None:
    studio = tool.startswith("studio_")
    selector = "operation" if studio else "action"
    operation = arguments.get(selector, "run" if tool == "job_run" else None)
    if not isinstance(operation, str):
        return None  # The schema checks the selector's type and presence.
    if operation not in _JOBS_OPERATIONS[tool]:
        raise InvalidParamsError(f"Unsupported operation for {tool!r}.")
    required, optional = _JOBS_OPERATIONS[tool][operation]
    allowed = {selector, "project_root", "user_root"} | required | optional
    if studio:
        allowed.add("user_only")
    _check_operation_fields(operation, arguments, allowed, required)
    if operation == "create":
        for section, key in (("schedule", "cron"), ("assignee", "name")):
            if isinstance(arguments[section], dict) and key not in arguments[section]:
                raise InvalidParamsError(f"Missing required argument '{section}.{key}'.")
    if operation == "merge_apply" and arguments["confirm_merge"] is not True:
        raise InvalidParamsError("Applying a merge requires confirm_merge=true.")
    if "expected_base_oid" in arguments:
        oid = arguments["expected_base_oid"]
        if not isinstance(oid, str) or not _GIT_OID.fullmatch(oid):
            raise InvalidParamsError("Expected a full Git OID for 'expected_base_oid'.")
    for field in ("branch_oids", "expected_branch_oids"):
        if field not in arguments:
            continue
        tips = arguments[field]
        if not isinstance(tips, dict) or not tips or any(
            not isinstance(name, str) or not name.strip()
            or not isinstance(oid, str) or not _GIT_OID.fullmatch(oid)
            for name, oid in tips.items()
        ):
            raise InvalidParamsError(
                f"Expected a non-empty map of branches to 40- or 64-hex Git OIDs for {field!r}."
            )
    return allowed


def _require_inbox_access(item: dict[str, Any], owner_keys: tuple[str, ...] | None) -> None:
    if owner_keys is None:
        visible = item["scope"] == "user"
    else:
        visible = item.get("owner_key") in owner_keys
    if not visible:
        raise JobsError("Inbox item not found.")


class AgentWorkshopMCPServer:
    """Serve agent-workshop tools on an MCP stdio connection."""

    def __init__(self, config_path: Path | None = None, state_dir: Path | None = None) -> None:
        self._config_path = config_path
        self._state_dir = state_dir
        self._tools = {
            "collab_start": self._collab_start,
            "collab_status": self._collab_status,
            "collab_check": self._collab_check,
            "collab_resume": self._collab_resume,
            "collab_apply": self._collab_apply,
            "collab_cleanup": self._collab_cleanup,
            "memory_route": self._memory_route,
            "memory_lint": self._memory_lint,
            "memory_guard": self._memory_guard,
            "role_list": self._role_list,
            "role_load": self._role_load,
            "role_create": self._role_create,
            "role_evolve": self._role_evolve,
            "role_session": self._role_session,
            "role_learn": self._role_learn,
            "team_run": self._team_run,
            "job_manage": self._job_manage,
            "job_run": self._job_run,
            "inbox_manage": self._inbox_manage,
            "studio_open": self._studio_open,
            "studio_snapshot": self._studio_snapshot,
            "studio_role_manage": self._studio_role_manage,
            "studio_team_manage": self._studio_team_manage,
            "studio_job_manage": self._studio_job_manage,
            "studio_inbox_manage": self._studio_inbox_manage,
            "studio_overview_action": self._studio_overview_action,
        }

    def serve_stdio(self, stdin: TextIO, stdout: TextIO) -> None:
        """Process one request per line from UTF-8 text streams until EOF."""
        if isinstance(stdin, TextIOWrapper):
            stdin.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        if isinstance(stdout, TextIOWrapper):
            stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n", write_through=True)
        while True:
            line = stdin.readline()
            if not line:
                break
            try:
                message = json.loads(line, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                response = _rpc_error(None, -32700, "Parse error")
            else:
                response = self.handle_message(message)
            if response is not None:
                stdout.write(json.dumps(response, allow_nan=False) + "\n")
                stdout.flush()

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        """Handle a decoded JSON-RPC request, returning None for a notification."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "Invalid Request")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(None, -32600, "Invalid Request")
        if "id" not in msg:
            return None

        request_id = msg["id"]
        if request_id is not None and type(request_id) not in (str, int, float):
            return _rpc_error(None, -32600, "Invalid Request")
        if isinstance(request_id, float) and not math.isfinite(request_id):
            return _rpc_error(None, -32600, "Invalid Request")
        if method not in (
            "initialize",
            "ping",
            "tools/list",
            "tools/call",
            "resources/list",
            "resources/read",
            "prompts/list",
            "prompts/get",
        ):
            return _rpc_error(request_id, -32601, "Method not found")
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return _rpc_error(request_id, -32602, "Params must be an object.")

        if method == "initialize":
            version = params.get("protocolVersion")
            if version not in _PROTOCOL_VERSIONS:
                version = _PROTOCOL_VERSIONS[0]
            result = {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {"name": "agent-workshop", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "resources/list":
            try:
                host_project = detect_studio_project()
                cfg = self._load_config(host_project)
                result = {"resources": list_studio_resources(cfg, project_root=host_project)}
            except (ConfigError, RolesError, OSError, UnicodeError) as exc:
                return _rpc_error(request_id, -32603, str(exc))
        elif method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                return _rpc_error(request_id, -32602, "Unknown Studio resource URI.")
            if uri == STUDIO_APP_URI:
                try:
                    html = load_studio_html()
                except (OSError, ValueError) as exc:
                    return _rpc_error(request_id, -32603, str(exc))
                result = {"contents": [{
                    "uri": STUDIO_APP_URI, "mimeType": MCP_APP_MIME_TYPE, "text": html,
                    "_meta": STUDIO_RESOURCE_DEFINITION["_meta"],
                }]}
            else:
                try:
                    host_project = detect_studio_project()
                    cfg = self._load_config(host_project)
                    content = read_studio_resource(uri, cfg, project_root=host_project)
                except (RolesError, ValueError) as exc:
                    return _rpc_error(request_id, -32602, str(exc))
                except (ConfigError, OSError, UnicodeError) as exc:
                    return _rpc_error(request_id, -32603, str(exc))
                result = {"contents": [content]}
        elif method == "prompts/list":
            try:
                host_project = detect_studio_project()
                cfg = self._load_config(host_project)
                result = {"prompts": list_studio_prompts(cfg, project_root=host_project)}
            except (ConfigError, RolesError, OSError, UnicodeError) as exc:
                return _rpc_error(request_id, -32603, str(exc))
        elif method == "prompts/get":
            prompt_name = params.get("name")
            prompt_args = params.get("arguments", {})
            if not isinstance(prompt_name, str) or not prompt_name:
                return _rpc_error(request_id, -32602, "Prompt name must be a non-empty string.")
            if not isinstance(prompt_args, dict):
                return _rpc_error(request_id, -32602, "Prompt arguments must be an object.")
            try:
                host_project = detect_studio_project()
                cfg = self._load_config(host_project)
                result = get_studio_prompt(prompt_name, prompt_args, cfg, project_root=host_project)
            except (RolesError, ValueError) as exc:
                return _rpc_error(request_id, -32602, str(exc))
            except (ConfigError, OSError, UnicodeError) as exc:
                return _rpc_error(request_id, -32603, str(exc))
        elif method == "tools/list":
            try:
                cfg = self._load_config(detect_studio_project())
            except (ConfigError, OSError, UnicodeError) as exc:
                return _rpc_error(request_id, -32603, str(exc))
            result = {"tools": get_enabled_tool_definitions(cfg.modules)}
        else:
            try:
                result = self._call_tool(params)
            except InvalidParamsError as exc:
                return _rpc_error(request_id, -32602, str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            raise InvalidParamsError("A known tool name is required.")
        tool = _TOOL_ALIASES.get(name, name)
        if tool not in self._tools:
            raise InvalidParamsError("A known tool name is required.")

        try:
            studio = tool.startswith("studio_")
            module = TOOL_MODULES[tool]
            raw_arguments = params.get("arguments", {})
            if not isinstance(raw_arguments, dict):
                raise InvalidParamsError("Tool arguments must be an object.")
            allowed = _validate_operation(tool, raw_arguments)
            arguments = validate_arguments(_TOOL_SCHEMAS[tool], raw_arguments)
            if allowed is not None:
                arguments = {key: value for key, value in arguments.items() if key in allowed}
            if studio:
                user_only = arguments["user_only"]
                if user_only and arguments.get("project_root"):
                    raise InvalidParamsError("Cannot specify project_root when user_only is true.")
                project, user = resolve_studio_roots(
                    arguments.get("project_root"), arguments.get("user_root"), user_only=user_only,
                )
                cfg = self._load_target_config(name, None, project)
                if project is None and arguments.get("scope") == "project":
                    raise RolesError("Select or enter a project_root path for project scope.")
                arguments["project_root"] = project
                arguments["user_root"] = user
                if tool != "studio_overview_action":
                    arguments.pop("user_only")
            else:
                target_dir = _tool_target_dir(arguments)
                cfg = self._load_target_config(name, None, target_dir)
                if module in ("roles", "jobs"):
                    user_root = arguments.get("user_root")
                    arguments["project_root"] = target_dir
                    arguments["user_root"] = Path(user_root) if user_root else None
            if module == "jobs":
                arguments["extra_patterns"] = (
                    *cfg.secret_guard.extra_patterns, *arguments.get("extra_patterns", ()),
                )
                # A lookup error can include the submitted ID even if no manifest exists.
                if "job_id" in arguments:
                    require_clean_job_text(
                        arguments["job_id"], "job_id", arguments["extra_patterns"],
                    )
            payload, is_error = self._tools[tool](cfg, **arguments)
            if module == "jobs":
                _check_role_content(payload, arguments["extra_patterns"])
            return _tool_result(payload, is_error)
        except InvalidParamsError:
            raise
        except (
            CollabError,
            AdapterError,
            GitError,
            MemoryError,
            RolesError,
            JobsError,
            FileLockError,
            OSError,
            ValueError,
            TypeError,
        ) as exc:
            return _tool_result({"error": str(exc)}, True)
        except Exception as exc:
            # Keep the stdio session alive without exposing unexpected exception details.
            return _tool_result({"error": f"Internal error: {type(exc).__name__}"}, True)

    def _load_config(self, project_root: Path | None = None) -> AppConfig:
        return load_config(
            config_path=self._config_path,
            project_root=project_root,
            overrides={"state_dir": str(self._state_dir)} if self._state_dir is not None else None,
        )

    def _load_target_config(
        self, name: str, cfg: AppConfig | None, project_root: Path | None, *,
        force_reload: bool = False,
    ) -> AppConfig:
        if (cfg is None or force_reload or project_root is None
                or project_root.resolve() != Path.cwd()):
            cfg = self._load_config(project_root)
            _require_tool_enabled(name, cfg)
        return cfg

    def _collab_start(self, cfg: AppConfig, repo: str, **arguments: Any) -> _ToolResult:
        target = Path(repo).expanduser().resolve()
        if user_root := arguments.pop("user_root", None):
            arguments["user_root"] = Path(user_root).expanduser().resolve()
        return start_task(config=cfg, repo=target, **arguments), False

    def _collab_status(self, cfg: AppConfig, task_id: str | None = None) -> _ToolResult:
        if not task_id:
            return {"tasks": list_tasks(config=cfg)}, False
        return get_task_status(config=cfg, task_id=task_id), False

    def _collab_check(
        self, cfg: AppConfig, task_id: str, stat_only: bool, strict_scope: bool
    ) -> _ToolResult:
        payload = check_task(config=cfg, task_id=task_id, stat_only=stat_only)
        return payload, strict_scope and not payload["passed_checks"]

    def _collab_resume(self, cfg: AppConfig, **arguments: Any) -> _ToolResult:
        return resume_task(config=cfg, **arguments), False

    def _collab_apply(
        self, cfg: AppConfig, task_id: str, dry_run: bool, confirm_apply: bool,
        force_out_of_scope: bool, expected_patch_sha256: str | None = None,
    ) -> _ToolResult:
        if not dry_run and confirm_apply is not True:
            return {
                "task_id": task_id,
                "applied": False,
                "dry_run": False,
                "error": (
                    "Refusing live apply: set confirm_apply=true after inspecting dry_run=true."
                ),
            }, True

        # apply_task checks the patch before applying it unstaged, even in live mode.
        payload = apply_task(
            config=cfg,
            task_id=task_id,
            dry_run=dry_run,
            force_out_of_scope=force_out_of_scope,
            expected_patch_sha256=expected_patch_sha256,
        )
        return payload, False

    def _collab_cleanup(self, cfg: AppConfig, **arguments: Any) -> _ToolResult:
        return cleanup_task(config=cfg, **arguments), False

    @staticmethod
    def _memory_root(cfg: AppConfig, memory_root: str | None) -> Path:
        root = Path(memory_root).expanduser() if memory_root is not None else cfg.memory.root
        if root is None:
            raise MemoryError("Specify memory_root or set memory.root in the configuration.")
        return root

    def _memory_route(
        self, cfg: AppConfig, memory_root: str | None = None, **arguments: Any
    ) -> _ToolResult:
        root = self._memory_root(cfg, memory_root)
        return route_memory(memory_root=root, **arguments), False

    def _memory_lint(
        self, cfg: AppConfig, *, memory_root: str | None = None, strict: bool
    ) -> _ToolResult:
        root = self._memory_root(cfg, memory_root)
        return self._lint_at_root(cfg, root, strict)

    def _lint_at_root(self, cfg: AppConfig, root: Path, strict: bool) -> _ToolResult:
        report = lint_memory(
            memory_root=root,
            max_index_lines=cfg.memory.max_index_lines,
            max_card_lines=cfg.memory.max_card_lines,
            max_file_bytes=cfg.memory.max_file_bytes,
            strict=strict,
        )
        return report.to_dict(), not report.clean

    def _memory_guard(
        self, cfg: AppConfig, target_path: str, fail_on_match: bool,
        extra_patterns: Sequence[str] = (),
    ) -> _ToolResult:
        target = Path(target_path).expanduser()
        return self._guard_at_path(cfg.secret_guard, target, fail_on_match, extra_patterns)

    @staticmethod
    def _guard_at_path(
        guard: SecretGuardConfig, target: Path, fail_on_match: bool, extra_patterns: Sequence[str] = (),
    ) -> _ToolResult:
        report = scan_path(
            target,
            extra_patterns=(*guard.extra_patterns, *extra_patterns),
            extra_blocked_filenames=guard.extra_blocked_filenames,
            ignore_paths=guard.ignore_paths,
        )
        return report.to_dict(), fail_on_match and not report.clean

    def _role_list(self, cfg: AppConfig, **roots: Path | None) -> _ToolResult:
        listing = {"roles": list_roles(**roots), "teams": list_teams(**roots)}
        _check_role_content(listing, cfg.secret_guard.extra_patterns)
        return listing, False

    def _role_load(
        self, cfg: AppConfig, name: str, *, scope: str | None = None, **roots: Path | None,
    ) -> _ToolResult:
        role = serialize_role(load_role(name, scope=scope, **roots))
        _check_role_content(role, cfg.secret_guard.extra_patterns)
        return role, False

    def _role_create(self, cfg: AppConfig, **arguments: Any) -> _ToolResult:
        role = create_role(**arguments, extra_patterns=cfg.secret_guard.extra_patterns)
        return {
            key: str(value) if isinstance(value, Path) else value for key, value in role.items()
        }, False

    def _role_evolve(
        self, cfg: AppConfig, role_name: str, action: str, *,
        project_root: Path | None, user_root: Path | None, extra_patterns: Sequence[str] = (),
        **arguments: Any,
    ) -> _ToolResult:
        roots = {"project_root": project_root, "user_root": user_root}
        patterns = (*cfg.secret_guard.extra_patterns, *extra_patterns)
        if action == "list_candidates":
            candidates = list_candidates(role_name, **roots)
            _check_role_content(candidates, patterns)
            return {"candidates": candidates}, False

        if action == "propose":
            proposal = {}
            for field in ("trigger", "mistake", "rule", "evidence"):
                if field not in arguments:
                    raise InvalidParamsError(f"Missing required argument {field!r} for {action!r}.")
                proposal[field] = arguments[field]
            return propose_candidate(
                role_name, **proposal, slug=arguments.get("slug"), extra_patterns=patterns, **roots,
            ), False

        if action in ("promote", "discard"):
            candidate_id = arguments.get("candidate_id")
            if candidate_id is None:
                raise InvalidParamsError(f"Missing required argument 'candidate_id' for {action!r}.")
            if action == "discard":
                return discard_candidate(role_name, candidate_id, **roots), False
            return promote_candidate(
                role_name, candidate_id, target=arguments["target"], extra_patterns=patterns, **roots,
            ), False

        if action == "distill":
            return distill_lessons(
                role_name, apply=arguments["apply"], merged_entries=arguments.get("merged_entries"),
                extra_patterns=patterns, **roots,
            ), False
        raise InvalidParamsError("Unsupported role evolution action.")

    def _role_session(
        self, cfg: AppConfig, action: str, *, user_root: Path | None, **arguments: Any,
    ) -> _ToolResult:
        arguments["state_dir"] = self._state_dir or cfg.state_dir
        patterns = cfg.secret_guard.extra_patterns
        if action == "deactivate":
            return deactivate_session(**arguments), False
        if action == "activate":
            _check_activation(patterns, user_root=user_root, **arguments)
            payload = activate_session(user_root=user_root, **arguments)
        elif action == "status":
            payload = get_active_session(user_root=user_root, **arguments) or {"active": False}
        elif action == "route":
            payload = route_interaction(
                user_root=user_root, trusted_projects=cfg.roles.trusted_auto_activation_projects,
                extra_patterns=patterns, **arguments,
            )
        else:
            raise InvalidParamsError("Unsupported role session action.")
        _check_role_content(payload, patterns)
        if action == "activate":
            payload = _activation_receipt(payload)
        return payload, False

    def _role_learn(
        self, cfg: AppConfig, role_name: str, action: str, *,
        extra_patterns: Sequence[str] = (), **arguments: Any,
    ) -> _ToolResult:
        patterns = (*cfg.secret_guard.extra_patterns, *extra_patterns)
        if action == "rollback":
            return rollback_lessons(role_name, extra_patterns=patterns, **arguments), False
        arguments["state_dir"] = self._state_dir or cfg.state_dir
        if action == "record":
            return record_lesson(role_name, extra_patterns=patterns, **arguments), False
        if action == "undo":
            return undo_lesson(role_name, extra_patterns=patterns, **arguments), False
        if action == "consolidate_apply":
            return apply_consolidate_lessons(role_name, extra_patterns=patterns, **arguments), False
        if action == "recall":
            if arguments.get("record_hits"):
                # The core records hits before returning, so check a read-only recall first.
                preview = recall_lessons(role_name, **{**arguments, "record_hits": False})
                _check_role_content(preview, patterns)
            payload = recall_lessons(role_name, **arguments)
        elif action == "consolidate_preview":
            payload = preview_consolidate_lessons(role_name, **arguments)
        else:
            raise InvalidParamsError("Unsupported role learning action.")
        _check_role_content(payload, patterns)
        return payload, False

    def _team_run(
        self, cfg: AppConfig, team_name: str, *,
        project_root: Path, user_root: Path | None, action: str | None = None,
        target: str | None = None, from_task: str | None = None, focus: str | None = None,
        repo: str | None = None, allow_paths: Sequence[str] = (),
        model: str | None = None, effort: str | None = None, timeout_sec: int | None = None,
    ) -> _ToolResult:
        try:
            from agent_workshop.roles.team_runner import run_team
        except ImportError as exc:
            raise RolesError("team_runner is not available yet.") from exc

        return run_team(
            config=cfg, team_name=team_name, action=action, target=target, from_task=from_task,
            focus=focus, repo=repo, allow_paths=allow_paths or (),
            model=model, effort=effort, timeout_sec=timeout_sec,
            project_root=project_root, user_root=user_root,
        ), False

    def _job_manage(
        self, cfg: AppConfig, action: str, *, project_root: Path | None, user_root: Path | None,
        extra_patterns: Sequence[str], scope: str | None = None, **fields: Any,
    ) -> _ToolResult:
        roots = {"project_root": project_root, "user_root": user_root}
        if action == "list":
            return list_jobs(scope=scope, **roots), False
        job_id = fields.pop("job_id")
        if action in ("create", "update"):
            if action == "create" and scope is None:
                scope = "project" if project_root else "user"
            save = create_job if action == "create" else update_job
            return save(
                job_id, scope=scope, extra_patterns=extra_patterns, **roots, **fields,
            ), False
        if action == "delete":
            return delete_job(job_id, scope=scope, **roots), False
        if "config_dir" in fields:
            fields["config_dir"] = Path(fields["config_dir"]).expanduser()
        if action == "remove_antigravity":
            # A verified sidecar can outlive its manifest.
            return remove_antigravity_job(
                job_id, scope=scope, project_root=project_root, **fields,
            ), False

        job = load_job(job_id, scope=scope, **roots)
        if action == "load":
            return job_to_dict(job), False
        _check_role_content(job_to_dict(job), extra_patterns)
        # Match the runner's resolution for relative repositories, even when the MCP
        # host was started in another directory.
        source = job.source
        repo = ((project_root or Path.cwd()) / Path(source.repo).expanduser()).resolve()
        if action == "sync_antigravity":
            job = replace(job, source=replace(source, repo=str(repo)))
            return sync_antigravity_job(
                job, project_root=project_root, extra_patterns=extra_patterns, **fields,
            ), False
        if action in ("merge_preview", "merge_apply"):
            return merge_selected_branches(
                repo=repo, base_branch=source.base_branch, remote=source.remote,
                fetch=fields.get("fetch", source.fetch), branch_oids=fields["branch_oids"],
                expected_base_oid=fields["expected_base_oid"], dry_run=action == "merge_preview",
                expected_repo_identity=fields.get("expected_repo_identity"),
                confirm_merge=fields.get("confirm_merge", False),
                state_dir=self._state_dir or cfg.state_dir, extra_patterns=extra_patterns,
            ), False
        raise InvalidParamsError("Unsupported job action.")

    def _job_run(
        self, cfg: AppConfig, job_id: str, action: str, *, project_root: Path | None,
        user_root: Path | None, extra_patterns: Sequence[str], scope: str | None = None,
        **options: Any,
    ) -> _ToolResult:
        roots = {"project_root": project_root, "user_root": user_root}
        job = load_job(job_id, scope=scope, **roots)
        if job.assignee.target_type in ("role", "team") and not cfg.modules.roles:
            raise JobsError("Module 'roles' is disabled in configuration.")
        _check_role_content(job_to_dict(job), extra_patterns)
        return run_job(
            job_id, scope=job.scope, **roots, state_dir=self._state_dir or cfg.state_dir,
            extra_patterns=extra_patterns,
            extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames,
            **options,
        ), False

    def _inbox_manage(
        self, cfg: AppConfig, action: str, *, project_root: Path | None, user_root: Path | None,
        extra_patterns: Sequence[str], **fields: Any,
    ) -> _ToolResult:
        state_dir = self._state_dir or cfg.state_dir
        options = {"state_dir": state_dir, "extra_patterns": extra_patterns}
        owner_keys = _allowed_owner_keys(project_root)
        if action in ("list", "summary"):
            if project_root is None:
                fields["scope"] = "user"
            query = list_inbox_items if action == "list" else inbox_summary
            return query(owner_keys=owner_keys, **options, **fields), False

        # Check immutable ownership before applying this project's patterns or editing by ID.
        item = get_inbox_item(fields["item_id"], state_dir=state_dir)
        _require_inbox_access(item, owner_keys)
        if action == "show":
            if not extra_patterns:
                return item, False
            item = get_inbox_item(fields["item_id"], **options)
        elif action == "mark":
            item = mark_inbox_item(**options, **fields)
        elif action == "append_review":
            item = append_review(**options, **fields)
        else:
            raise InvalidParamsError("Unsupported inbox action.")
        _require_inbox_access(item, owner_keys)
        return item, False

    def _studio_job_manage(self, cfg: AppConfig, operation: str, **fields: Any) -> _ToolResult:
        if operation == "run_now":
            return self._job_run(cfg, action="run", **fields)
        return self._job_manage(cfg, action=operation, **fields)

    def _studio_inbox_manage(self, cfg: AppConfig, operation: str, **fields: Any) -> _ToolResult:
        return self._inbox_manage(cfg, action=operation, **fields)

    def _studio_snapshot(
        self, cfg: AppConfig, *, project_root: Path | None, user_root: Path, tab: str,
    ) -> _ToolResult:
        snapshot = build_studio_snapshot(
            cfg, project_root=project_root, user_root=user_root, tab=tab,
        )
        _check_role_content(
            (snapshot["roles"], snapshot["teams"], snapshot["jobs"], snapshot["inbox_items"],
             snapshot["definition_errors"]),
            cfg.secret_guard.extra_patterns,
        )
        return snapshot, False

    _studio_open = _studio_snapshot

    def _studio_role_manage(
        self, cfg: AppConfig, operation: str, name: str, *, scope: str | None = None,
        project_root: Path | None, user_root: Path,
        from_template: str | None = None, **fields: Any,
    ) -> _ToolResult:
        roots = {"project_root": project_root, "user_root": user_root}
        patterns = cfg.secret_guard.extra_patterns
        if operation == "context_preview":
            return preview_context("role", name, scope=scope, extra_patterns=patterns, **roots, **fields), False
        if operation == "create":
            scope = scope or ("project" if project_root else "user")
            create_role(name, scope=scope, from_template=from_template or "blank-role",
                        extra_patterns=patterns, **roots, **fields)
        if operation in ("create", "load"):
            return self._role_load(cfg, name, scope=scope, **roots)
        if operation == "update":
            try:
                updated = update_role(name, scope=scope, extra_patterns=patterns, **roots, **fields)
            except LessonConflictError as exc:
                return {"error": str(exc), "code": "lessons_conflict"}, True
            _check_role_content(updated, patterns)
            return updated, False
        if operation == "delete":
            if scope is None:
                raise InvalidParamsError("Select a scope for deletion.")
            return delete_role(name, scope=scope, **roots), False

        # The lesson APIs resolve by name. Keep project definitions in project scope
        # (part of the plan hash and state key), and bypass project shadowing for users.
        role = load_role(name, scope=scope, **roots)
        roots["user_root"] = role.path.parent.parent
        if role.scope == "user":
            roots["project_root"] = None
        if operation in ("consolidate_preview", "consolidate_apply"):
            return self._role_learn(cfg, name, operation, **roots, **fields)
        if operation == "rollback_lessons":
            return self._role_learn(cfg, name, "rollback", **roots, **fields)
        if operation in ("list_candidates", "propose", "promote", "discard", "distill"):
            return self._role_evolve(cfg, name, operation, **roots, **fields)
        raise InvalidParamsError("Unsupported Studio role operation.")

    def _studio_team_manage(
        self, cfg: AppConfig, operation: str, name: str, *, scope: str | None = None,
        project_root: Path | None, user_root: Path, force: bool = False,
        from_template: str | None = None, **fields: Any,
    ) -> _ToolResult:
        roots = {"project_root": project_root, "user_root": user_root}
        patterns = cfg.secret_guard.extra_patterns
        if operation == "context_preview":
            return preview_context("team", name, scope=scope, extra_patterns=patterns, **roots, **fields), False
        if operation == "create":
            scope = scope or ("project" if project_root else "user")
            create_team(name, scope=scope, force=force, from_template=from_template,
                        extra_patterns=patterns, **roots, **fields)
        if operation == "update":
            updated = update_team(name, scope=scope, extra_patterns=patterns, **roots, **fields)
            _check_role_content(updated, patterns)
            return updated, False
        if operation == "delete":
            if scope is None:
                raise InvalidParamsError("Select a scope for deletion.")
            return delete_team(name, scope=scope, **roots), False
        team = load_team(name, scope=scope, **roots)
        payload = serialize_team(
            team, include_state_previews=operation != "inspect_state", extra_patterns=patterns,
            extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames,
        )
        # Previews have already been scanned in full and redacted before truncation.
        _check_role_content({k: v for k, v in payload.items() if k != "state_previews"}, patterns)
        if operation == "inspect_state":
            report = inspect_studio_state(team, cfg)
            return report, not report["clean"]
        return payload, False

    def _studio_overview_action(
        self, cfg: AppConfig, operation: str, *, project_root: Path | None,
        user_root: Path | None = None, task_id: str | None = None,
        target_path: str | None = None, memory_root: str | None = None,
        strict: bool = False, plugin_dir: str | None = None, user_only: bool = False,
        target: str = "antigravity", query: str = "", paths: Sequence[str] = (),
        cases: list[dict[str, Any]] | None = None, overrides: list[dict[str, Any]] | None = None,
        selection: Sequence[str] = (), mode: str = "add", expected_plan_hash: str | None = None,
        confirm: bool = False, confirm_cleanup: bool = False,
    ) -> _ToolResult:
        if operation != "route_preview" and (query or paths):
            raise InvalidParamsError("query and paths apply only to route_preview.")
        if operation == "role_health":
            return check_role_health(
                cfg, target=target, project_root=project_root, user_root=user_root, user_only=user_only,
            ), False
        if operation in ("sync_preview", "sync_apply"):
            return shortcut_plan(
                cfg, operation=operation, target=target, mode=mode, selection=selection,
                project_root=project_root, user_root=user_root, user_only=user_only,
                expected_plan_hash=expected_plan_hash, confirm=confirm, confirm_cleanup=confirm_cleanup,
            ), False
        if operation == "sync_shortcuts":
            plugin = Path(plugin_dir).expanduser() if plugin_dir else None
            return sync_client_shortcuts(
                cfg, target=target, project_root=project_root, user_root=user_root,
                plugin_dir=plugin, user_only=user_only,
            ), False
        if target != "antigravity":
            raise InvalidParamsError("target applies only to shortcut sync and role_health.")
        if operation in ("route_preview", "route_history", "route_regression"):
            if not cfg.modules.roles:
                raise RolesError("Module 'roles' is disabled in configuration.")
            if operation == "route_regression":
                return run_route_regression(
                    cases or [], overrides=overrides, project_root=project_root, user_root=user_root,
                    trusted_projects=cfg.roles.trusted_auto_activation_projects,
                    extra_patterns=cfg.secret_guard.extra_patterns,
                ), False
            if operation == "route_history":
                if project_root is None:
                    raise RolesError("Select a project to inspect its routing history.")
                history = read_history(self._state_dir or cfg.state_dir, project_root, user_root)
                _check_role_content(history, cfg.secret_guard.extra_patterns)
                return history, False
            preview = match_activation(
                project_root=project_root, user_root=user_root, query=query, paths=paths,
                trusted_projects=cfg.roles.trusted_auto_activation_projects,
            )
            _check_role_content(preview, cfg.secret_guard.extra_patterns)
            return preview, False
        if operation in ("task_detail", "task_check"):
            if not cfg.modules.collab:
                raise CollabError("Module 'collab' is disabled in configuration.")
            if not task_id:
                raise InvalidParamsError(f"Specify task_id for {operation}.")
            if operation == "task_detail":
                return self._collab_status(cfg, task_id)
            return self._collab_check(cfg, task_id, stat_only=False, strict_scope=strict)
        if operation == "memory_lint":
            if not cfg.modules.memory:
                raise MemoryError("Module 'memory' is disabled in configuration.")
            root = Path(memory_root).expanduser() if memory_root else cfg.memory.root
            if root is None:
                raise MemoryError("Specify memory_root or set memory.root in the configuration.")
            return self._lint_at_root(cfg, root, strict)
        path = Path(target_path).expanduser() if target_path else project_root
        if path is None:
            raise InvalidParamsError("Specify target_path or project_root for guard_scan.")
        if project_root is not None and not path.is_absolute():
            path = project_root / path
        if not user_only:
            target_root = (path if path.is_dir() else path.parent).resolve()
            # A nested file with no local config still belongs to the selected project.
            if (project_root is not None and target_root.is_relative_to(project_root)
                    and not (target_root / PROJECT_CONFIG_FILENAME).is_file()):
                target_root = project_root
            cfg = self._load_target_config(
                "studio_overview_action", cfg, target_root, force_reload=True,
            )
        return self._guard_at_path(cfg.secret_guard, path, strict)
