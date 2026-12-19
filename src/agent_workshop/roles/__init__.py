"""Custom roles, teams, and controlled role evolution."""


class RolesError(RuntimeError):
    """Raised when a role, team, or evolution operation is invalid."""


class LessonConflictError(RolesError):
    """A full-document edit was based on a superseded LESSONS.md snapshot."""


from .registry import (  # noqa: E402
    ALLOWED_ACTIVATION_MODES,
    ActivationSpec,
    KnowledgeSourceSpec,
    RoleSpec,
    TeamActionSpec,
    TeamSpec,
    build_role_context,
    check_role_content,
    check_session_activation,
    create_role,
    create_team,
    delete_role,
    delete_team,
    is_valid_definition_name,
    list_role_templates,
    list_roles,
    list_teams,
    list_team_templates,
    load_role,
    load_team,
    parse_activation,
    render_role_prompt,
    resolve_managed_path,
    resolve_scope_root,
    role_to_dict,
    team_to_dict,
    update_role,
    update_team,
)
from .lessons import (  # noqa: E402
    LessonEntry,
    apply_consolidate_lessons,
    list_lessons,
    parse_lessons_document,
    preview_consolidate_lessons,
    recall_lessons,
    record_lesson,
    rollback_lessons,
    serialize_lessons_document,
    undo_lesson,
)
from .evolution import (  # noqa: E402
    discard_candidate,
    distill_lessons,
    list_candidates,
    promote_candidate,
    propose_candidate,
    require_clean_text,
)
from .context import preview_context  # noqa: E402
from .health import inspect_definitions  # noqa: E402
from .team_runner import (  # noqa: E402
    inspect_team_state,
    run_panel,
    run_race,
    run_squad_action,
    run_team,
)
from .session import (  # noqa: E402
    activate_session,
    deactivate_session,
    get_active_session,
    match_activation,
    route_session,
)
from .regression import run_route_regression  # noqa: E402
from .cli_cmd import register_role_subcommands, register_team_subcommands  # noqa: E402

__all__ = [
    "RolesError",
    "LessonConflictError",
    "ALLOWED_ACTIVATION_MODES",
    "ActivationSpec",
    "parse_activation",
    "KnowledgeSourceSpec",
    "RoleSpec",
    "TeamActionSpec",
    "TeamSpec",
    "LessonEntry",
    "activate_session",
    "apply_consolidate_lessons",
    "build_role_context",
    "preview_context",
    "check_role_content",
    "check_session_activation",
    "deactivate_session",
    "get_active_session",
    "match_activation",
    "route_session",
    "run_route_regression",
    "list_lessons",
    "parse_lessons_document",
    "preview_consolidate_lessons",
    "recall_lessons",
    "record_lesson",
    "rollback_lessons",
    "serialize_lessons_document",
    "undo_lesson",
    "create_role",
    "create_team",
    "delete_role",
    "delete_team",
    "is_valid_definition_name",
    "list_role_templates",
    "list_team_templates",
    "list_roles",
    "list_teams",
    "load_role",
    "load_team",
    "render_role_prompt",
    "resolve_managed_path",
    "resolve_scope_root",
    "role_to_dict",
    "team_to_dict",
    "update_role",
    "update_team",
    "discard_candidate",
    "distill_lessons",
    "list_candidates",
    "promote_candidate",
    "propose_candidate",
    "require_clean_text",
    "inspect_definitions",
    "inspect_team_state",
    "run_panel",
    "run_race",
    "run_squad_action",
    "run_team",
    "register_role_subcommands",
    "register_team_subcommands",
]
