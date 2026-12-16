"""Scheduled jobs, isolated inspections, and the review inbox."""


class JobsError(ValueError):
    """Raised when a job definition or operation is invalid."""


from .registry import (  # noqa: E402
    AssigneeSpec,
    JobSpec,
    NotifySpec,
    PolicySpec,
    ScheduleSpec,
    SourceSpec,
    create_job,
    delete_job,
    job_to_dict,
    list_jobs,
    load_job,
    parse_cron_expression,
    require_clean_job_text,
    update_job,
    validate_iana_timezone,
)
from .git_branches import (  # noqa: E402
    _IsolatedBareStore,
    _run_isolated_git,
    inspect_git_branches,
    merge_selected_branches,
)
from .inbox import (  # noqa: E402
    append_review,
    create_inbox_item,
    get_inbox_item,
    inbox_summary,
    list_inbox_items,
    mark_inbox_item,
    notify_desktop,
)
from .runner import SOURCE_RUNNERS, run_job  # noqa: E402
from .antigravity_sync import (  # noqa: E402
    DEFAULT_SERVER_NAME,
    remove_antigravity_job,
    sync_all_antigravity_jobs,
    sync_antigravity_job,
)

__all__ = [
    "JobsError",
    "_IsolatedBareStore",
    "_run_isolated_git",
    "AssigneeSpec",
    "DEFAULT_SERVER_NAME",
    "JobSpec",
    "NotifySpec",
    "PolicySpec",
    "SOURCE_RUNNERS",
    "ScheduleSpec",
    "SourceSpec",
    "append_review",
    "create_inbox_item",
    "create_job",
    "delete_job",
    "get_inbox_item",
    "inbox_summary",
    "inspect_git_branches",
    "job_to_dict",
    "list_inbox_items",
    "list_jobs",
    "load_job",
    "mark_inbox_item",
    "merge_selected_branches",
    "notify_desktop",
    "parse_cron_expression",
    "remove_antigravity_job",
    "require_clean_job_text",
    "run_job",
    "sync_all_antigravity_jobs",
    "sync_antigravity_job",
    "update_job",
    "validate_iana_timezone",
]
