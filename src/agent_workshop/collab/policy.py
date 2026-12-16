"""Delegation safety policies, sandbox allowlists, and violation checks."""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from agent_workshop.core.config import ALLOWED_SANDBOXES
from agent_workshop.core.paths import find_scope_violations

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

FORBIDDEN_SINGLE_FLAGS = frozenset(
    {
        "--dangerously-bypass-approvals-and-sandbox",
        "danger-full-access",
        "--dangerously-skip-permissions",
        "--yolo",
        "-y",
        "--approval-mode",
        "--sandbox",
        "--add-dir",
    }
)


class PolicyError(ValueError):
    """Raised when a delegation request violates sandbox or safety policies."""


@dataclass(frozen=True)
class PolicyCheckResult:
    scope_violations: tuple[str, ...]
    policy_violations: tuple[str, ...]
    passed: bool


def validate_task_id(task_id: str) -> str:
    """Ensure *task_id* is path-safe and cannot collide with Git lock refs."""
    if (
        not TASK_ID_RE.match(task_id)
        or ".." in task_id
        or task_id.endswith(".lock")
        or task_id in (".", "..")
    ):
        raise PolicyError(
            f"Invalid task_id {task_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$, "
            "not contain '..', and not end with '.lock'."
        )
    return task_id


def generate_task_id(name: str | None = None) -> str:
    """Generate a unique, path-safe task ID with an optional slug prefix."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(2)
    if name:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._").lower()[:32]
        if slug:
            return validate_task_id(f"{slug}-{ts}-{suffix}")
    return f"{ts}-{suffix}"


def validate_sandbox(sandbox: str) -> str:
    """Enforce the sandbox allowlist (`workspace-write` or `read-only`)."""
    if sandbox not in ALLOWED_SANDBOXES:
        allowed = ", ".join(sorted(ALLOWED_SANDBOXES))
        raise PolicyError(
            f"Sandbox mode {sandbox!r} is forbidden; allowed modes: {allowed}."
        )
    return sandbox


def validate_extra_args(extra_args: Sequence[str]) -> tuple[str, ...]:
    """Reserve sandbox and approval settings for the adapter."""
    args = tuple(extra_args)
    for raw_arg in args:
        arg = raw_arg.strip().casefold()
        flag = re.split(r"[\s=]", arg, maxsplit=1)[0]
        if flag in FORBIDDEN_SINGLE_FLAGS or arg.startswith("-s"):
            raise PolicyError(f"Forbidden CLI argument {raw_arg!r} violates safety policy.")

        # A separate -c/--config value is checked as a bare token on the next iteration.
        if flag == "--config" or arg.startswith("-c"):
            prefix = "--config" if flag == "--config" else "-c"
            arg = arg.removeprefix(prefix).lstrip().removeprefix("=")
        key = arg.partition("=")[0].rsplit(".", 1)[-1].strip().strip("'\"").strip()
        if key in ("sandbox_mode", "approval_policy", "writable_roots", "network_access"):
            raise PolicyError(f"Forbidden CLI configuration key {key!r} violates safety policy.")
    return args


def build_worker_env(
    *,
    base_env: Mapping[str, str] | None = None,
    strip_socks_proxy: bool = True,
    unset_env: Sequence[str] = (),
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Clean inherited worker settings before applying the current command's overrides."""
    env = dict(os.environ) if base_env is None else dict(base_env)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    if strip_socks_proxy:
        all_proxy = (env.get("all_proxy") or env.get("ALL_PROXY") or "").strip().lower()
        has_https_proxy = bool(
            (env.get("https_proxy") or env.get("HTTPS_PROXY") or "").strip()
        )
        if all_proxy.startswith("socks") and has_https_proxy:
            env.pop("all_proxy", None)
            env.pop("ALL_PROXY", None)

    if unset_env:
        unset = {name.strip().casefold() for name in unset_env}
        env = {key: value for key, value in env.items() if key.casefold() not in unset}
    if extra_env:
        env.update(extra_env)
    return env


def format_guarded_prompt(
    user_prompt: str,
    allowed_paths: Sequence[str],
    sandbox: str,
) -> str:
    """Prepend non-negotiable engineering guardrails to the worker prompt."""
    lines = [
        "[ORCHESTRATOR GUARDRAILS]",
        "- Do NOT run `git commit`, `git push`, `git reset --hard`, or any destructive Git history operations.",
        "- Do NOT add or upgrade external dependencies, or modify unrelated files.",
    ]
    if sandbox == "read-only":
        lines.append(
            "- You are running in `read-only` mode: inspect and analyze only; do not rely on file writes persisting."
        )
    if allowed_paths:
        lines.append(
            f"- Scope boundary: ONLY modify or create files within: {', '.join(allowed_paths)}."
        )
    lines.extend(
        [
            "- At the end, concisely list modified/created files, verification commands you ran with real outputs, and remaining caveats.",
            "",
            "[TASK]",
            user_prompt.strip(),
            "",
        ]
    )
    return "\n".join(lines)


def evaluate_review_policy(
    changed_files: Sequence[str],
    allowed_paths: Sequence[str],
    extra_commits: Sequence[str],
) -> PolicyCheckResult:
    """Evaluate scope and policy violations from a worktree diff."""
    scope_violations = (
        tuple(find_scope_violations(changed_files, allowed_paths))
        if allowed_paths
        else ()
    )
    policy_violations = tuple(
        f"[POLICY VIOLATION] Worker created commit: {commit}"
        for commit in extra_commits
    )
    passed = not scope_violations and not policy_violations
    return PolicyCheckResult(
        scope_violations=scope_violations,
        policy_violations=policy_violations,
        passed=passed,
    )
