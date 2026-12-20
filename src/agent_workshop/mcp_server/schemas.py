"""MCP tool definitions and validation for their input schemas."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from agent_workshop.core.config import ALLOWED_SANDBOXES, ModulesConfig
from agent_workshop.mcp_server.studio import STUDIO_APP_URI


_STRING = {"type": "string"}
_BOOLEAN = {"type": "boolean"}
_INTEGER = {"type": "integer"}
_STRING_ARRAY = {"type": "array", "items": _STRING}
_ROLE_ROOTS = {"project_root": _STRING, "user_root": _STRING}
# (required, optional) in addition to the common session fields. Keep the wire
# schema flat for clients that expose one tool signature for all four actions.
ROLE_SESSION_ACTIONS = {
    "activate": (("target_type", "name"), ("query", "tags")),
    "status": ((), ("query", "tags", "include_context")),
    "deactivate": ((), ()),
    "route": ((), ("query", "tags", "paths", "auto_activate", "include_context")),
}
ROLE_SESSION_COMMON = {"action", "client_id", "session_handle", *_ROLE_ROOTS}
_NULLABLE_STRING = {"type": ["string", "null"]}
_FALSE = {"type": "boolean", "default": False}
_STUDIO_ROOTS = {
    "project_root": _NULLABLE_STRING, "user_root": _NULLABLE_STRING, "user_only": _FALSE,
}
_STUDIO_VIEW = {
    "tab": {"type": "string", "enum": ["bots", "teams", "jobs", "inbox", "overview"],
            "default": "bots"},
    **_STUDIO_ROOTS,
}
_APP_ONLY = {"ui": {"visibility": ["app"]}}
_SCOPE = {"type": "string", "enum": ["project", "user"]}
_SANDBOX = {"type": "string", "enum": sorted(ALLOWED_SANDBOXES)}
_ACTIVATION = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "mode": {"type": "string", "enum": ["explicit", "auto_session", "suggest"]},
        "when": _STRING, "workspaces": _STRING_ARRAY, "file_globs": _STRING_ARRAY,
        "keywords": _STRING_ARRAY, "workspace_trigger": _BOOLEAN,
        "priority": _INTEGER,
    },
}
_ROUTE_CASES = {
    "type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "query"],
        "properties": {
            "id": _STRING, "query": _STRING, "paths": _STRING_ARRAY, "intent": _STRING,
            "sticky": _STRING, "suppressed": _STRING_ARRAY,
            "expected": {"type": "object", "additionalProperties": False, "properties": {
                "first": _NULLABLE_STRING, "candidate": _NULLABLE_STRING,
                "decision": _STRING, "target": _NULLABLE_STRING,
            }},
        },
    },
}
_RULE_OVERRIDES = {
    "type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["target", "activation"],
        "properties": {"target": _STRING, "activation": _ACTIVATION},
    },
}
_KNOWLEDGE_ITEM = {
    "type": "object",
    "properties": {
        "name": _STRING, "path": _STRING, "summary": _STRING, "index_file": _NULLABLE_STRING,
    },
    "required": ["name", "path", "summary"],
    "additionalProperties": False,
}
_CONTEXT_PREVIEW = {
    "query": _STRING, "tags": _STRING_ARRAY, "topic_limit": _INTEGER, "char_budget": _INTEGER,
}
_ROLE_RESOURCES = {
    "activation": _ACTIVATION,
    "skills": _STRING_ARRAY,
    "knowledge": {"type": "array", "items": _KNOWLEDGE_ITEM},
    "core_lessons_limit": _INTEGER,
}
_TIER = {"type": "string", "enum": ["core", "topic"]}
_LESSON_ITEM = {
    "type": "object",
    "properties": {
        "lesson_id": _STRING, "tier": _TIER, "trigger": _STRING, "rule": _STRING,
        "reason": _STRING, "tags": _STRING_ARRAY, "created_at": _STRING, "scope": _STRING,
        "status": {"type": "string", "enum": ["active", "retired"], "default": "active"},
    },
    "required": ["lesson_id", "tier", "trigger", "rule", "reason"],
    "additionalProperties": False,
}
_CONSOLIDATION = {
    "expected_source_hash": _STRING, "expected_plan_hash": _STRING,
    "curated_entries": {"type": "array", "items": _LESSON_ITEM},
    "confirm_custom": _FALSE, "max_snapshots": _INTEGER,
    "snapshot_id": _STRING, "expected_current_hash": _STRING, "confirm_overwrite": _FALSE,
}

# Job sections double as partial updates. Only the registry supplies definition defaults.
_JOB_SCHEDULE = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "cron": _STRING, "timezone": _STRING, "enabled": _BOOLEAN,
        "reuse_conversation": _BOOLEAN, "model": _NULLABLE_STRING,
    },
}
_JOB_SOURCE = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": ["git-branches"]},
        "repo": _STRING, "base_branch": _STRING, "remote": _STRING,
        "watch_branches": _STRING_ARRAY, "authors": _STRING_ARRAY,
        "match_mode": {"type": "string", "enum": ["and", "or"]},
        "fetch": _BOOLEAN, "max_branches": _INTEGER,
    },
}
_JOB_ASSIGNEE = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "target_type": {"type": "string", "enum": ["role", "team"]}, "name": _STRING,
        "scope": {**_NULLABLE_STRING, "enum": ["project", "user", None]},
    },
}
_JOB_POLICY = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "merge_mode": {"type": "string", "enum": ["isolate-only"]},
        "require_clean_base": {"type": "boolean", "enum": [True]},
    },
}
_JOB_NOTIFY = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "antigravity_conversation": _BOOLEAN, "inbox": _BOOLEAN, "desktop_alert": _BOOLEAN,
    },
}
_BRANCH_OIDS = {"type": "object", "additionalProperties": _STRING}
_BRANCH_REVIEW_ITEM = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "branch": _STRING, "opinion": _STRING, "reason": _STRING,
        "cited_lesson_ids": _STRING_ARRAY, "uncertainties": _STRING_ARRAY,
    },
    "required": ["branch", "opinion", "reason"],
}
_JOB_ACTIONS = ["list", "load", "create", "update", "delete"]
_JOB_ADMIN_ACTIONS = ["sync_antigravity", "remove_antigravity", "merge_preview", "merge_apply"]
_JOB_FIELDS = {
    "job_id": _STRING, "scope": _SCOPE, "name": _STRING, "description": _STRING,
    "schedule": _JOB_SCHEDULE, "source": _JOB_SOURCE, "assignee": _JOB_ASSIGNEE,
    "policy": _JOB_POLICY, "notify": _JOB_NOTIFY, "config_dir": _STRING, "server_name": _STRING,
    "expected_base_oid": _STRING, "branch_oids": _BRANCH_OIDS, "expected_repo_identity": _STRING,
    "fetch": _BOOLEAN, "confirm_merge": _BOOLEAN,
}
_JOB_RUN_FIELDS = {
    "dry_run": _FALSE, "force_review": _FALSE, "write_inbox": {"type": "boolean", "default": True},
    "max_pair_checks": _INTEGER, "extra_patterns": _STRING_ARRAY,
}
_INBOX_ACTION = {"type": "string", "enum": ["list", "show", "mark", "append_review", "summary"]}
_INBOX_FIELDS = {
    "item_id": _STRING, "job_id": _STRING, "scope": _SCOPE,
    "status": {"type": "string", "enum": ["unread", "read", "resolved", "archived"]},
    "limit": _INTEGER, "offset": _INTEGER, "run_id": _STRING,
    "expected_branch_oids": _BRANCH_OIDS,
    "branch_reviews": {"type": "array", "items": _BRANCH_REVIEW_ITEM},
    "review_stage": {"type": "string", "enum": ["reviewed", "review_failed"]},
    "summary_note": _STRING, "extra_patterns": _STRING_ARRAY,
}


def _session_field(name: str, spec: dict[str, Any], default_note: str = "") -> dict[str, Any]:
    """Describe action-specific fields without injecting defaults into other actions."""
    allowed = []
    for action, (required, optional) in ROLE_SESSION_ACTIONS.items():
        if name in required or name in optional:
            allowed.append(action + (" (required)" if name in required else ""))
    return {**spec, "description": f"Only for {', '.join(allowed)}.{default_note}"}


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: tuple[str, ...] = (),
    *, title: str | None = None, meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tool = {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }
    if title is not None:
        tool["title"] = title
    if meta is not None:
        tool["_meta"] = meta
    return tool


TOOL_DEFINITIONS = [
    _tool(
        "collab_start",
        "Start a delegated task with the specified write allowlist.",
        {
            "repo": _STRING,
            "prompt": _STRING,
            "role": _STRING,
            "user_root": _STRING,
            "allow_paths": _STRING_ARRAY,
            "backend": _STRING,
            "model": _STRING,
            "effort": _STRING,
            "sandbox": {"type": "string", "enum": sorted(ALLOWED_SANDBOXES)},
            "name": _STRING,
            "task_id": _STRING,
            "base_ref": {"type": "string", "default": "HEAD"},
            "allow_in_place": {"type": "boolean", "default": False},
            "timeout_sec": _INTEGER,
            "extra_args": _STRING_ARRAY,
            "keep_all_proxy": {"type": "boolean", "default": False},
        },
        ("repo", "prompt", "allow_paths"),
    ),
    _tool(
        "collab_status",
        "Inspect a task by ID or list recorded tasks.",
        {"task_id": {"type": ["string", "null"]}},
    ),
    _tool(
        "collab_check",
        "Check the Git diff, allowed paths and worker commits locally.",
        {
            "task_id": _STRING,
            "stat_only": {"type": "boolean", "default": False},
            "strict_scope": {"type": "boolean", "default": True},
        },
        ("task_id",),
    ),
    _tool(
        "collab_resume",
        "Run a follow-up prompt in an existing task's session.",
        {
            "task_id": _STRING,
            "prompt": _STRING,
            "model": _STRING,
            "effort": _STRING,
            "timeout_sec": _INTEGER,
            "extra_args": _STRING_ARRAY,
            "keep_all_proxy": {"type": "boolean", "default": False},
        },
        ("task_id", "prompt"),
    ),
    _tool(
        "collab_apply",
        "Check a patch by default. Set dry_run=false and confirm_apply=true to apply it unstaged.",
        {
            "task_id": _STRING,
            "dry_run": {"type": "boolean", "default": True},
            "confirm_apply": {"type": "boolean", "default": False},
            "expected_patch_sha256": _STRING,
            "force_out_of_scope": {"type": "boolean", "default": False},
        },
        ("task_id",),
    ),
    _tool(
        "collab_cleanup",
        "Remove a task's temporary worktree and branch, optionally purging its records.",
        {
            "task_id": _STRING,
            "force": {"type": "boolean", "default": False},
            "purge": {"type": "boolean", "default": False},
        },
        ("task_id",),
    ),
    _tool(
        "memory_route",
        "Find memory entry guidance and relevant project cards.",
        {
            "memory_root": _STRING,
            "project_path": _STRING,
            "query": _STRING,
            "max_cards": {"type": "integer", "default": 2},
        },
    ),
    _tool(
        "memory_lint",
        "Check memory store structure, links, and size limits.",
        {"memory_root": _STRING, "strict": {"type": "boolean", "default": False}},
    ),
    _tool(
        "memory_guard",
        "Scan a file or directory and report the locations and rules for secret matches.",
        {
            "target_path": _STRING,
            "fail_on_match": {"type": "boolean", "default": True},
            "extra_patterns": _STRING_ARRAY,
        },
        ("target_path",),
    ),
    _tool(
        "role_list",
        "List visible role and team metadata without loading their instructions.",
        _ROLE_ROOTS,
    ),
    _tool(
        "role_load",
        "Load the named role's constitution, playbook, and lessons.",
        {"name": _STRING, **_ROLE_ROOTS},
        ("name",),
    ),
    _tool(
        "role_create",
        "Create a project- or user-scoped role from a bundled template.",
        {
            "name": _STRING,
            "scope": {"type": "string", "enum": ["project", "user"], "default": "project"},
            "description": _STRING,
            "sandbox": {
                "type": "string", "enum": sorted(ALLOWED_SANDBOXES), "default": "read-only",
            },
            "from_template": {"type": "string", "default": "blank-role"},
            "force": {"type": "boolean", "default": False},
            **_ROLE_RESOURCES,
            **_ROLE_ROOTS,
        },
        ("name",),
    ),
    _tool(
        "role_evolve",
        "Manage role candidates and lessons. Propose requires trigger, mistake, rule, and evidence. "
        "Promote and discard require candidate_id.",
        {
            "role_name": _STRING,
            "action": {
                "type": "string",
                "enum": ["propose", "list_candidates", "promote", "discard", "distill"],
            },
            "trigger": _STRING,
            "mistake": _STRING,
            "rule": _STRING,
            "evidence": _STRING,
            "slug": _STRING,
            "candidate_id": _STRING,
            "target": {"type": "string", "enum": ["lessons", "playbook"], "default": "lessons"},
            "apply": {"type": "boolean", "default": False},
            "merged_entries": _STRING_ARRAY,
            "extra_patterns": _STRING_ARRAY,
            **_ROLE_ROOTS,
        },
        ("role_name", "action"),
    ),
    _tool(
        "role_session",
        "Activate a role or team by target_type and name, refresh its live context with status, "
        "deactivate it, or route once per new task. Pass the absolute workspace root as "
        "project_root (never '.') and the verbatim user query. Judge intent "
        "yourself and pass one tag: route:role:<name>, route:team:<name>, route:none, "
        "route:mention, route:excluded or route:uncertain. Show route_summary, never ask to "
        "start. Automatic activation is paused. Send only the fields for the chosen action. "
        "For activate, omit include_context and auto_activate. Reuse complete context on follow-ups. "
        "If context_deferred or instructions are missing or changed, get full status with the relevant "
        "query and tags. Use include_context=false only to check references. "
        "For deactivate, send only the session identifiers and roots.",
        {
            "action": {"type": "string", "enum": list(ROLE_SESSION_ACTIONS)},
            "target_type": _session_field("target_type", {"type": "string", "enum": ["role", "team"]}),
            "name": _session_field("name", _STRING),
            "client_id": _STRING, "session_handle": _STRING,
            "query": _session_field("query", _STRING),
            "tags": _session_field("tags", _STRING_ARRAY),
            "paths": _session_field("paths", _STRING_ARRAY),
            "auto_activate": _session_field("auto_activate", _BOOLEAN, " Leave false."),
            "include_context": _session_field(
                "include_context", _BOOLEAN, " Defaults to true. Use false for routing receipts.",
            ),
            **_ROLE_ROOTS,
        },
        ("action", "client_id", "session_handle"),
    ),
    _tool(
        "role_learn",
        "Record a correction with trigger, rule and reason, undo by lesson_id or session_id, "
        "or recall lessons. To apply a preview, provide expected_source_hash and either "
        "expected_plan_hash or curated_entries. Confirm custom edits with confirm_custom. "
        "Rollback restores the specified snapshot or the latest one.",
        {
            "role_name": _STRING,
            "action": {"type": "string", "enum": [
                "record", "undo", "recall", "consolidate_preview", "consolidate_apply", "rollback",
            ]},
            "trigger": _STRING, "rule": _STRING, "reason": _STRING,
            "tier": {**_TIER, "default": "core"}, "tags": _STRING_ARRAY, "scope": _STRING,
            "idempotency_key": _STRING, "session_id": _STRING, "message_id": _STRING,
            "lesson_id": _STRING, "query": _STRING, "topic_limit": _INTEGER, "record_hits": _FALSE,
            **_CONSOLIDATION,
            "extra_patterns": _STRING_ARRAY,
            **_ROLE_ROOTS,
        },
        ("role_name", "action"),
    ),
    _tool(
        "team_run",
        "Run the named panel, race, or squad against a target or delegated task.",
        {
            "team_name": _STRING,
            "action": _STRING,
            "target": _STRING,
            "from_task": _STRING,
            "focus": _STRING,
            "repo": _STRING,
            "allow_paths": _STRING_ARRAY,
            "model": _STRING,
            "effort": _STRING,
            "timeout_sec": _INTEGER,
            **_ROLE_ROOTS,
        },
        ("team_name",),
    ),
    _tool(
        "job_manage",
        "Manage jobs and Antigravity schedules. Preview with expected_base_oid and branch_oids. "
        "Only apply those exact tips with explicit human approval and confirm_merge=true.",
        {
            "action": {"type": "string", "enum": _JOB_ACTIONS + _JOB_ADMIN_ACTIONS},
            **_JOB_FIELDS, **_ROLE_ROOTS,
        },
        ("action",),
    ),
    _tool(
        "job_run",
        "Inspect branches in isolation without changing the repository. A live run can update "
        "the cursor and deliver a report to the inbox.",
        {
            "action": {"type": "string", "enum": ["run"], "default": "run"},
            "job_id": _STRING, "scope": _SCOPE, **_JOB_RUN_FIELDS, **_ROLE_ROOTS,
        },
        ("job_id",),
    ),
    _tool(
        "inbox_manage",
        "List, show, mark or summarize inspection reports. Append reviews using item_id, run_id, "
        "expected_branch_oids and branch_reviews.",
        {"action": _INBOX_ACTION, **_INBOX_FIELDS, **_ROLE_ROOTS},
        ("action",),
    ),
    _tool(
        "studio_open", "Open Agent Workshop Studio. For project views pass the absolute workspace "
        "root as project_root (never '.') so history matches role_session.", _STUDIO_VIEW,
        title="Agent Workshop Studio",
        meta={
            "ui": {"resourceUri": STUDIO_APP_URI, "visibility": ["model", "app"]},
            "ui/resourceUri": STUDIO_APP_URI,
            "openai/ui": {"entrypoints": [{"type": "global"}]},
            "com.google.antigravity/ui": {"entrypoints": [
                {"type": "aux_pane", "title": "Agent Workshop"},
                {"type": "global", "title": "Agent Workshop"},
            ]},
        },
    ),
    _tool("studio_snapshot", "Refresh the selected Studio view.", _STUDIO_VIEW, meta=_APP_ONLY),
    _tool(
        "studio_role_manage", "Edit a scoped bot, preview its context, or manage its learning candidates. "
        "When updating lessons_md, send the original lessons_hash as expected_lessons_hash.",
        {
            "operation": {"type": "string", "enum": [
                "load", "create", "update", "delete", "list_candidates", "propose", "promote",
                "discard", "distill", "consolidate_preview", "consolidate_apply",
                "rollback_lessons", "context_preview",
            ]},
            "name": _STRING, "scope": _SCOPE, "from_template": _NULLABLE_STRING,
            "description": _STRING, "default_sandbox": _SANDBOX, "backend": _NULLABLE_STRING,
            "model": _NULLABLE_STRING, "effort": _NULLABLE_STRING, "allow_paths": _STRING_ARRAY,
            "max_lessons": _INTEGER, "role_md": _STRING, "playbook_md": _STRING,
            "lessons_md": _STRING, "expected_lessons_hash": _STRING, "candidate_id": _STRING,
            "target": {"type": "string", "enum": ["lessons", "playbook"], "default": "lessons"},
            "trigger": _STRING, "mistake": _STRING, "rule": _STRING, "evidence": _STRING,
            "slug": _STRING, "apply": _FALSE, "merged_entries": _STRING_ARRAY,
            "force": _FALSE, **_ROLE_RESOURCES, **_CONSOLIDATION, **_CONTEXT_PREVIEW, **_STUDIO_ROOTS,
        },
        ("operation", "name"), meta=_APP_ONLY,
    ),
    _tool(
        "studio_team_manage", "Edit a scoped team, preview its context, or inspect squad state.",
        {
            "operation": {"type": "string", "enum": [
                "load", "create", "update", "delete", "inspect_state", "context_preview",
            ]},
            "name": _STRING, "scope": _SCOPE, "from_template": _NULLABLE_STRING,
            "kind": {"type": "string", "enum": ["panel", "race", "squad"]},
            "description": _STRING, "members": _STRING_ARRAY, "sandbox": _SANDBOX,
            "max_rounds": _INTEGER, "conflict_crosscheck": {"type": "boolean"}, "team_md": _STRING,
            "shared_state_files": _STRING_ARRAY, "actions": {"type": "object"},
            "activation": _ACTIVATION,
            "force": _FALSE, **_CONTEXT_PREVIEW, **_STUDIO_ROOTS,
        },
        ("operation", "name"), meta=_APP_ONLY,
    ),
    _tool(
        "studio_job_manage", "Edit jobs, inspect now, sync schedules or manage reviewed merges.",
        {
            "operation": {
                "type": "string", "enum": _JOB_ACTIONS + ["run_now"] + _JOB_ADMIN_ACTIONS,
            },
            **_JOB_FIELDS, **_JOB_RUN_FIELDS, **_STUDIO_ROOTS,
        },
        ("operation",), meta=_APP_ONLY,
    ),
    _tool(
        "studio_inbox_manage", "Page through reports, open details, mark items or append reviews.",
        {"operation": _INBOX_ACTION, **_INBOX_FIELDS, **_STUDIO_ROOTS},
        ("operation",), meta=_APP_ONLY,
    ),
    _tool(
        "studio_overview_action", "Inspect a task or role health, run checks, scan a path, lint memory, or sync shortcuts.",
        {
            "operation": {"type": "string", "enum": [
                "task_detail", "task_check", "guard_scan", "memory_lint", "sync_shortcuts",
                "route_preview", "route_history", "role_health", "route_regression",
                "sync_preview", "sync_apply",
            ]},
            "query": _STRING, "paths": _STRING_ARRAY,
            "cases": _ROUTE_CASES, "overrides": _RULE_OVERRIDES,
            "mode": {"type": "string", "enum": ["add", "update", "cleanup"]},
            "selection": _STRING_ARRAY, "expected_plan_hash": _STRING,
            "confirm": _BOOLEAN, "confirm_cleanup": _BOOLEAN,
            "task_id": _STRING, "target_path": _STRING, "memory_root": _NULLABLE_STRING,
            "target": {"type": "string", "enum": ["antigravity", "codex", "all"],
                       "default": "antigravity"},
            "strict": _FALSE, "plugin_dir": _NULLABLE_STRING, **_STUDIO_ROOTS,
        },
        ("operation",), meta=_APP_ONLY,
    ),
]

TOOL_MODULES = {
    tool["name"]: "roles" if tool["name"].startswith(("role_", "team_"))
    else tool["name"].split("_", 1)[0]
    for tool in TOOL_DEFINITIONS
}
TOOL_MODULES.update(
    studio_open="core", studio_snapshot="core", studio_overview_action="core",
    studio_role_manage="roles", studio_team_manage="roles",
    job_manage="jobs", job_run="jobs", inbox_manage="jobs",
    studio_job_manage="jobs", studio_inbox_manage="jobs",
)


def get_enabled_tool_definitions(
    modules: ModulesConfig, *, studio_modules: ModulesConfig | None = None,
) -> list[dict[str, Any]]:
    """Return schemas for the tools enabled by the module configuration."""
    enabled = []
    for tool in TOOL_DEFINITIONS:
        name = tool["name"]
        selected = studio_modules if studio_modules is not None and name.startswith("studio_") else modules
        module = TOOL_MODULES[name]
        if module == "core" or getattr(selected, module):
            enabled.append(deepcopy(tool))
    return enabled


class InvalidParamsError(ValueError):
    """A tool call does not match the advertised parameters."""


_JSON_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict,
               "null": type(None)}


def _validate_value(schema: dict[str, Any], value: Any, path: str) -> Any:
    expected = schema.get("type")
    if expected is not None:
        types = [expected] if isinstance(expected, str) else expected
        # A JSON boolean is never an integer, even though bool subclasses int.
        if not any(type(value) is _JSON_TYPES[item] for item in types):
            raise InvalidParamsError(f"Argument {path!r} must have type {' or '.join(types)}.")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidParamsError(f"Argument {path!r} must be one of {schema['enum']}.")
    if isinstance(value, list) and "items" in schema:
        return [_validate_value(schema["items"], item, f"{path}[{index}]")
                for index, item in enumerate(value)]
    if not isinstance(value, dict):
        return value

    properties = schema.get("properties", {})
    additional = schema.get("additionalProperties", True)
    prefix = f"{path}." if path else ""
    for name in schema.get("required", ()):
        if name not in value:
            raise InvalidParamsError(f"Missing required argument {prefix + name!r}.")
    result = {}
    for name, item in value.items():
        field = properties.get(name, additional)
        if field is False:
            raise InvalidParamsError(f"Unknown argument {prefix + name!r}.")
        result[name] = item if field is True else _validate_value(field, item, prefix + name)
    for name, field in properties.items():
        if name not in value and "default" in field:
            result[name] = _validate_value(field, deepcopy(field["default"]), prefix + name)
    return result


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate tool arguments recursively without modifying the request or the schema."""
    return _validate_value(schema, arguments, "")
