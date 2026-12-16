"""Core orchestration engine for scoped, worktree-isolated task delegation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
from contextlib import ExitStack, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from agent_workshop.collab.adapters import AdapterCommand, AdapterError, get_adapter
from agent_workshop.collab.policy import (
    PolicyError,
    build_worker_env,
    evaluate_review_policy,
    format_guarded_prompt,
    generate_task_id,
    validate_extra_args,
    validate_sandbox,
    validate_task_id,
)
from agent_workshop.core.config import AppConfig
from agent_workshop.core.git_ops import (
    GitError,
    add_worktree,
    apply_patch,
    build_complete_diff,
    check_patch,
    detect_git_context,
    has_uncommitted_changes,
    remove_worktree_and_branch,
    resolve_ref,
    run_git,
)
from agent_workshop.core.locking import FileLock, FileLockTimeout, atomic_write_text
from agent_workshop.core.paths import PathSecurityError, normalize_allow_pattern


class CollabError(RuntimeError):
    """Raised when a delegation lifecycle step fails."""


class TaskNotFoundError(CollabError):
    """Raised when the requested task_id does not exist in state_dir."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _task_dir(state_dir: Path, task_id: str) -> Path:
    validate_task_id(task_id)
    return state_dir / "tasks" / task_id


def _existing_task_dir(state_dir: Path, task_id: str) -> Path:
    # FileLock creates its parent, so reject unknown tasks before opening a lock.
    task_dir = _task_dir(state_dir, task_id)
    meta_path = task_dir / "meta.json"
    if not meta_path.is_file():
        raise TaskNotFoundError(f"Task {task_id!r} not found at {meta_path}")
    return task_dir


def _read_meta_unlocked(task_dir: Path, task_id: str) -> dict[str, Any]:
    meta_path = task_dir / "meta.json"
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TaskNotFoundError(f"Task {task_id!r} not found at {meta_path}") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CollabError(f"Failed to read task metadata {meta_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CollabError(f"Corrupted metadata in {meta_path}")
    if data.get("mode") not in ("worktree", "read-only-direct", "in-place"):
        raise CollabError(f"Corrupted metadata in {meta_path}: invalid mode.")
    runs = data.get("runs", [])
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise CollabError(f"Corrupted metadata in {meta_path}: invalid runs.")
    required = ["repo_root", "task_id", "status", "backend", "worker_cwd"]
    if data["mode"] == "worktree":
        required.extend(("worktree_path", "base_commit"))
    for key in required:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise CollabError(f"Corrupted metadata in {meta_path}: invalid {key}.")
    if data["mode"] == "worktree" and (
        Path(data["worktree_path"]).absolute() != (task_dir / "worktree").absolute()
    ):
        raise CollabError(f"Corrupted metadata in {meta_path}: unexpected worktree_path.")
    return data


def _write_meta_unlocked(task_dir: Path, meta: dict[str, Any]) -> None:
    meta["updated_at"] = _now_iso()
    atomic_write_text(
        task_dir / "meta.json",
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
    )


def _load_meta(state_dir: Path, task_id: str) -> tuple[Path, dict[str, Any]]:
    task_dir = _existing_task_dir(state_dir, task_id)
    with FileLock(task_dir / "meta.lock"):
        return task_dir, _read_meta_unlocked(task_dir, task_id)


def _save_meta(task_dir: Path, meta: dict[str, Any]) -> None:
    with FileLock(task_dir / "meta.lock"):
        _write_meta_unlocked(task_dir, meta)


def _lock_idle_task(locks: ExitStack, task_dir: Path, operation: str) -> None:
    # Always take run.lock before meta.lock, in the same order as resume_task.
    try:
        locks.enter_context(FileLock(task_dir / "run.lock", timeout=0))
    except FileLockTimeout as exc:
        raise CollabError(f"Cannot {operation} task {task_dir.name!r} while it is running.") from exc


def _read_latest_message(meta: Mapping[str, Any]) -> str:
    runs = meta.get("runs") or []
    if not runs:
        return ""
    raw_path = runs[-1].get("last_message_path")
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise CollabError("Corrupted meta.json: invalid last_message_path in latest run.")
    msg_path = Path(raw_path)
    if not msg_path.is_file():
        return ""
    return msg_path.read_text(encoding="utf-8", errors="replace").strip()


def _worktree_git_sha256(worktree_path: Path) -> str:
    git_file = worktree_path / ".git"
    if git_file.is_symlink() or not git_file.is_file():
        raise CollabError(f"Expected a regular worktree .git file at {git_file}.")
    try:
        return hashlib.sha256(git_file.read_bytes()).hexdigest()
    except OSError as exc:
        raise CollabError(f"Cannot read worktree .git file {git_file}: {exc}") from exc


def _verify_worktree_identity(
    repo_root: Path, worktree_path: Path, meta: Mapping[str, Any],
) -> None:
    """Check the original gitfile and the repository it actually points to."""
    if (
        worktree_path.is_symlink()
        or worktree_path.resolve() != worktree_path.parent.resolve() / worktree_path.name
    ):
        raise CollabError(f"Refusing redirected worktree path {worktree_path}.")
    digest = _worktree_git_sha256(worktree_path)
    if "worktree_git_sha256" in meta and digest != meta["worktree_git_sha256"]:
        raise CollabError(f"Worktree .git file changed since creation: {worktree_path}")
    try:
        common_dir = run_git(worktree_path, ["rev-parse", "--git-common-dir"]).stdout.strip()
    except (GitError, OSError) as exc:
        raise CollabError(f"Cannot verify worktree Git common directory: {exc}") from exc
    if not common_dir or (worktree_path / common_dir).resolve() != (repo_root / ".git").resolve():
        raise CollabError(f"Worktree Git common directory does not match {repo_root / '.git'}.")


def _run_status(result: Mapping[str, Any]) -> str:
    if result["timed_out"]:
        return "timed_out"
    return "completed" if result["exit_code"] == 0 else "failed"


def _windows_command_line_error(executable: str, exc: OSError) -> CollabError:
    return CollabError(
        f"Command line for backend {executable!r} exceeded the Windows 32 KB limit "
        f"(WinError 206): {exc}"
    )


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Stop the worker's process tree and bound all cleanup waits."""
    if os.name == "nt":
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, check=False, timeout=15,
            )
    elif isinstance(proc.pid, int) and proc.pid > 0:
        with suppress(OSError, AttributeError):
            os.killpg(proc.pid, signal.SIGKILL)
    with suppress(OSError):
        proc.kill()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)

    # stdout and stderr go directly to files. Give the Windows stdin writer a
    # short grace period in case a surviving descendant still holds the pipe.
    if proc.stdin is not None and not proc.stdin.closed:
        with suppress(OSError, subprocess.TimeoutExpired):
            if os.name == "nt":
                proc.communicate(timeout=1)
            else:
                proc.stdin.close()


def _execute_worker(
    *,
    adapter_name: str,
    cmd: AdapterCommand,
    cwd: Path,
    prompt_text: str,
    run_dir: Path,
    timeout_sec: int,
    strip_proxy_env: bool,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = run_dir / "prompt.md"
    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"
    last_msg_path = run_dir / "last_message.md"

    atomic_write_text(prompt_path, prompt_text)
    env = build_worker_env(
        strip_socks_proxy=strip_proxy_env,
        unset_env=cmd.env_unset,
        extra_env=cmd.env_overrides,
    )

    t0 = time.monotonic()
    timed_out = False
    exit_code = 0

    with (
        events_path.open("w", encoding="utf-8", newline="\n") as f_out,
        stderr_path.open("w", encoding="utf-8", newline="\n") as f_err,
    ):
        try:
            argv = list(cmd.argv)
            if os.name == "nt" and argv:
                resolved = shutil.which(argv[0], path=env.get("PATH"))
                if resolved:
                    argv[0] = resolved
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                # A worker without a prompt on stdin must not read the MCP transport.
                stdin=subprocess.DEVNULL if cmd.stdin_text is None else subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=f_out,
                stderr=f_err,
                env=env,
                start_new_session=os.name != "nt",
            )
            try:
                proc.communicate(input=cmd.stdin_text, timeout=timeout_sec)
            except BaseException:
                _terminate_process_tree(proc)
                raise
            exit_code = proc.returncode
        except FileNotFoundError as exc:
            # CreateProcess error 206 can also be mapped to FileNotFoundError.
            if getattr(exc, "winerror", None) == 206:
                raise _windows_command_line_error(cmd.argv[0], exc) from exc
            raise CollabError(
                f"Backend executable {cmd.argv[0]!r} was not found on PATH: {exc}"
            ) from exc
        except OSError as exc:
            if getattr(exc, "winerror", None) == 206:
                raise _windows_command_line_error(cmd.argv[0], exc) from exc
            raise CollabError(
                f"Failed to execute backend {cmd.argv[0]!r}: {exc}"
            ) from exc
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124
            timeout_message = f"[agent-workshop] Timed out after {timeout_sec}s"
            f_err.write(f"\n{timeout_message}\n")
            f_err.flush()

        elapsed_sec = round(time.monotonic() - t0, 2)
        adapter = get_adapter(adapter_name)
        # Adapters also read the optional message file. Recover the session from
        # worker output alone on timeout, before appending our own diagnostic.
        f_out.flush()
        parsed = adapter.parse_events(events_path, None if timed_out else last_msg_path)
        if timed_out:
            if f_out.tell():
                with events_path.open("rb") as events:
                    events.seek(-1, 2)
                    if events.read(1) != b"\n":
                        f_out.write("\n")
            event = {"type": "agent-workshop.timeout", "detail": timeout_message}
            f_out.write(json.dumps(event) + "\n")

    result = {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_sec": elapsed_sec,
        "session_id": parsed.session_id,
        "usage": parsed.usage,
        "prompt_path": str(prompt_path),
        "events_path": str(events_path),
        "stderr_path": str(stderr_path),
        "last_message_path": str(last_msg_path),
    }
    try:
        existing_msg = (
            last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
            if last_msg_path.is_file()
            else ""
        )
        if not existing_msg and parsed.last_message:
            atomic_write_text(last_msg_path, parsed.last_message.strip() + "\n")
    except OSError as exc:
        if not timed_out:
            raise
        result["last_message_warning"] = str(exc)
    return result


def start_task(
    *,
    config: AppConfig,
    repo: Path,
    prompt: str,
    role: str | None = None,
    user_root: Path | None = None,
    allow_paths: Sequence[str] = (),
    backend: str | None = None,
    sandbox: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    name: str | None = None,
    task_id: str | None = None,
    base_ref: str = "HEAD",
    allow_in_place: bool = False,
    timeout_sec: int | None = None,
    extra_args: Sequence[str] = (),
    keep_all_proxy: bool = False,
) -> dict[str, Any]:
    """Create an isolated task workspace (worktree when applicable) and run the worker."""
    if not prompt or not prompt.strip():
        raise CollabError("Task prompt must not be empty.")

    target_dir = Path(repo).expanduser().resolve()
    if not target_dir.is_dir():
        raise CollabError(f"Target repository/directory does not exist: {target_dir}")

    resolved_backend = (backend or config.collab.default_backend).strip().lower()
    adapter = get_adapter(resolved_backend)

    resolved_sandbox = validate_sandbox(sandbox or config.collab.default_sandbox)
    if resolved_sandbox not in adapter.supported_sandboxes:
        raise CollabError(
            f"Backend {resolved_backend!r} does not support sandbox {resolved_sandbox!r}."
        )

    resolved_model = model if model is not None else config.collab.default_model
    resolved_effort = effort if effort is not None else config.collab.default_effort
    resolved_timeout = timeout_sec if timeout_sec is not None else config.collab.timeout_sec
    if resolved_timeout <= 0:
        raise CollabError("timeout_sec must be a positive integer.")

    normalized_allow_paths = [normalize_allow_pattern(p) for p in allow_paths]
    combined_extra = validate_extra_args([*config.collab.extra_args, *extra_args])

    resolved_task_id = validate_task_id(task_id) if task_id else generate_task_id(name)
    task_dir = _task_dir(config.state_dir, resolved_task_id)
    if task_dir.exists():
        raise CollabError(f"Task {resolved_task_id!r} already exists at {task_dir}")

    git_ctx = detect_git_context(target_dir)
    resolved_role = (role or "").strip() or None
    effective_prompt = prompt
    if resolved_role is not None:
        if not config.modules.roles:
            raise CollabError("Module 'roles' is disabled in configuration.")
        try:
            from agent_workshop.roles.registry import render_role_prompt
        except ImportError as exc:
            raise CollabError(
                f"Role {resolved_role!r} requested, but the roles module is not available yet."
            ) from exc
        try:
            role_prefix = render_role_prompt(
                resolved_role, project_root=git_ctx.repo_root or target_dir, user_root=user_root,
            )
        except Exception as exc:
            raise CollabError(f"Failed to render role {resolved_role!r}: {exc}") from exc
        effective_prompt = f"{role_prefix}\n\n## Task\n\n{prompt}"

    guarded_prompt = format_guarded_prompt(effective_prompt, normalized_allow_paths, resolved_sandbox)
    warnings: list[str] = []
    mode: str
    worker_cwd: Path
    worktree_path: Path | None = None
    branch: str | None = None
    base_commit: str | None = None
    rel_subdir: str | None = None

    if resolved_sandbox == "read-only":
        mode = "read-only-direct"
        worker_cwd = target_dir
    elif git_ctx.has_valid_head and git_ctx.repo_root is not None and not allow_in_place:
        base_commit = resolve_ref(git_ctx.repo_root, base_ref)
        if has_uncommitted_changes(git_ctx.repo_root):
            warnings.append(
                f"Main working tree has uncommitted changes; worktree starts from "
                f"{base_ref} ({base_commit[:8]}) and excludes local uncommitted edits."
            )
        mode = "worktree"
        branch = f"collab/{resolved_task_id}"
        worktree_path = task_dir / "worktree"
        rel = target_dir.relative_to(git_ctx.repo_root)
        rel_subdir = "." if str(rel) == "." else rel.as_posix()
        worker_cwd = worktree_path / rel
    else:
        if not allow_in_place:
            raise CollabError(
                "Non-Git directory (or Git repository without commits) defaults to 'read-only'. "
                "Pass allow_in_place=True (--allow-in-place) explicitly to permit in-place edits."
            )
        mode = "in-place"
        worker_cwd = target_dir

    # Atomically reserve the id. A losing start must never remove the winner's workspace.
    try:
        task_dir.mkdir(parents=True)
    except FileExistsError as exc:
        raise CollabError(f"Task {resolved_task_id!r} already exists at {task_dir}") from exc
    if worktree_path is not None:
        assert git_ctx.repo_root is not None and branch is not None and base_commit is not None
        try:
            add_worktree(git_ctx.repo_root, worktree_path, branch, base_commit)
        except GitError as exc:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise CollabError(f"Failed to create isolated worktree: {exc}") from exc
        worker_cwd = worker_cwd.resolve()

    run_dir = task_dir / "runs" / "001-start"
    last_msg_path = run_dir / "last_message.md"
    backend_cfg = config.collab.backends.get(resolved_backend, {})

    worktree_git_sha256 = None
    try:
        if worktree_path is not None:
            # Capture the identity before any worker code can change it.
            worktree_git_sha256 = _worktree_git_sha256(worktree_path)
        cmd = adapter.build_start_cmd(
            cwd=worker_cwd,
            prompt=guarded_prompt,
            sandbox=resolved_sandbox,
            model=resolved_model,
            effort=resolved_effort,
            extra_args=combined_extra,
            is_git_repo=git_ctx.is_git_repo,
            last_message_path=last_msg_path,
            backend_config=backend_cfg,
        )
        run_result = _execute_worker(
            adapter_name=resolved_backend,
            cmd=cmd,
            cwd=worker_cwd,
            prompt_text=guarded_prompt,
            run_dir=run_dir,
            timeout_sec=resolved_timeout,
            strip_proxy_env=(config.collab.strip_proxy_env and not keep_all_proxy),
        )
    except Exception:
        if mode == "worktree" and git_ctx.repo_root is not None and worktree_path is not None:
            remove_worktree_and_branch(git_ctx.repo_root, worktree_path, branch)
        shutil.rmtree(task_dir, ignore_errors=True)
        raise

    run_entry = {
        "index": 1,
        "action": "start",
        "timestamp": _now_iso(),
        "model": resolved_model,
        "effort": resolved_effort,
        **run_result,
    }
    status = _run_status(run_result)
    meta: dict[str, Any] = {
        "task_id": resolved_task_id,
        "role": resolved_role,
        "backend": resolved_backend,
        "mode": mode,
        "sandbox": resolved_sandbox,
        "model": resolved_model,
        "effort": resolved_effort,
        "repo_root": str(git_ctx.repo_root or target_dir),
        "target_dir": str(target_dir),
        "rel_subdir": rel_subdir,
        "worktree_path": str(worktree_path) if worktree_path else None,
        "worker_cwd": str(worker_cwd),
        "branch": branch,
        "base_commit": base_commit,
        "allowed_paths": normalized_allow_paths,
        "session_id": run_result["session_id"],
        "status": status,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "runs": [run_entry],
    }
    if worktree_git_sha256 is not None:
        meta["worktree_git_sha256"] = worktree_git_sha256
    _save_meta(task_dir, meta)

    return {
        "task_id": resolved_task_id,
        "role": resolved_role,
        "status": status,
        "backend": resolved_backend,
        "mode": mode,
        "sandbox": resolved_sandbox,
        "model": resolved_model,
        "effort": resolved_effort,
        "worker_cwd": str(worker_cwd),
        "worktree_path": str(worktree_path) if worktree_path else None,
        "branch": branch,
        "base_commit": base_commit,
        "session_id": meta["session_id"],
        "warnings": warnings,
        "run": run_entry,
    }


def _resume_cwd(meta: dict[str, Any]) -> Path:
    if meta.get("status") == "cleaned":
        raise CollabError(f"Task {meta['task_id']!r} has been cleaned.")
    worker_cwd = Path(meta["worker_cwd"])
    if not worker_cwd.is_dir():
        raise CollabError(f"worker_cwd no longer exists: {worker_cwd}")
    return worker_cwd


def resume_task(
    *,
    config: AppConfig,
    task_id: str,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
    extra_args: Sequence[str] = (),
    keep_all_proxy: bool = False,
) -> dict[str, Any]:
    """Resume an existing delegated task inside its original worktree/cwd and session."""
    if not prompt or not prompt.strip():
        raise CollabError("Follow-up prompt must not be empty.")

    task_dir = _existing_task_dir(config.state_dir, task_id)
    with FileLock(task_dir / "run.lock"):
        _, meta = _load_meta(config.state_dir, task_id)
        session_id = meta.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise CollabError(f"Task {task_id!r} has no recorded session_id to resume.")

        worker_cwd = _resume_cwd(meta)

        sandbox = validate_sandbox(str(meta.get("sandbox", "")))
        backend_name = str(meta["backend"])
        adapter = get_adapter(backend_name)
        if not adapter.supports_resume:
            raise CollabError(f"Backend {backend_name!r} does not support resume.")

        resolved_model = model if model is not None else meta.get("model")
        resolved_effort = effort if effort is not None else meta.get("effort")
        resolved_timeout = timeout_sec if timeout_sec is not None else config.collab.timeout_sec
        if resolved_timeout <= 0:
            raise CollabError("timeout_sec must be a positive integer.")

        combined_extra = validate_extra_args([*config.collab.extra_args, *extra_args])
        git_ctx = detect_git_context(worker_cwd)

        run_index = len(meta.get("runs", [])) + 1
        run_dir = task_dir / "runs" / f"{run_index:03d}-resume"
        last_msg_path = run_dir / "last_message.md"
        guarded_prompt = format_guarded_prompt(
            prompt,
            meta.get("allowed_paths", []),
            sandbox,
        )
        backend_cfg = config.collab.backends.get(backend_name, {})

        cmd = adapter.build_resume_cmd(
            cwd=worker_cwd,
            session_id=session_id,
            prompt=guarded_prompt,
            sandbox=sandbox,
            model=resolved_model,
            effort=resolved_effort,
            extra_args=combined_extra,
            is_git_repo=git_ctx.is_git_repo,
            last_message_path=last_msg_path,
            backend_config=backend_cfg,
        )
        run_result = _execute_worker(
            adapter_name=backend_name,
            cmd=cmd,
            cwd=worker_cwd,
            prompt_text=guarded_prompt,
            run_dir=run_dir,
            timeout_sec=resolved_timeout,
            strip_proxy_env=(config.collab.strip_proxy_env and not keep_all_proxy),
        )

        run_entry = {
            "index": run_index,
            "action": "resume",
            "timestamp": _now_iso(),
            "model": resolved_model,
            "effort": resolved_effort,
            **run_result,
        }
        # Keep status reads available during the worker and merge into the latest metadata.
        with FileLock(task_dir / "meta.lock"):
            meta = _read_meta_unlocked(task_dir, task_id)
            if _resume_cwd(meta) != worker_cwd:
                raise CollabError(f"Task {task_id!r} changed worker_cwd during resume.")
            if run_result.get("session_id"):
                meta["session_id"] = run_result["session_id"]
            meta["model"] = resolved_model
            meta["effort"] = resolved_effort
            meta["status"] = _run_status(run_result)
            meta.setdefault("runs", []).append(run_entry)
            _write_meta_unlocked(task_dir, meta)

    return {
        "task_id": meta["task_id"],
        "status": meta["status"],
        "backend": backend_name,
        "mode": meta["mode"],
        "sandbox": sandbox,
        "model": resolved_model,
        "effort": resolved_effort,
        "worker_cwd": meta["worker_cwd"],
        "worktree_path": meta.get("worktree_path"),
        "branch": meta.get("branch"),
        "session_id": meta.get("session_id"),
        "warnings": [],
        "run": run_entry,
    }


def check_task(
    *,
    config: AppConfig,
    task_id: str,
    stat_only: bool = False,
) -> dict[str, Any]:
    """Capture the complete diff and run mechanical scope and policy checks."""
    _, meta = _load_meta(config.state_dir, task_id)
    last_message = _read_latest_message(meta)

    if meta["mode"] == "worktree":
        worktree_path = Path(meta["worktree_path"])
        if not worktree_path.is_dir():
            raise CollabError(f"Worktree does not exist: {worktree_path}")

        _verify_worktree_identity(Path(meta["repo_root"]), worktree_path, meta)
        diff = build_complete_diff(worktree_path, meta["base_commit"])
        patch_sha256 = hashlib.sha256(diff.patch_bytes).hexdigest() if diff.patch_bytes else ""
        policy_res = evaluate_review_policy(
            diff.changed_files,
            meta.get("allowed_paths", []),
            diff.extra_commits,
        )
        patch_text = (
            None if stat_only else diff.patch_bytes.decode("utf-8", errors="replace")
        )
        return {
            "task_id": meta["task_id"],
            "status": meta["status"],
            "backend": meta["backend"],
            "mode": meta["mode"],
            "branch": meta.get("branch"),
            "base_commit": meta.get("base_commit"),
            "worktree_path": meta.get("worktree_path"),
            "session_id": meta.get("session_id"),
            "allowed_paths": meta.get("allowed_paths", []),
            "changed_files": list(diff.changed_files),
            "diff_stat": diff.diff_stat,
            "patch": patch_text,
            "patch_sha256": patch_sha256,
            "scope_violations": list(policy_res.scope_violations),
            "policy_violations": list(policy_res.policy_violations),
            "passed_checks": policy_res.passed,
            "last_message": last_message,
        }

    # read-only-direct or in-place
    worker_cwd = Path(meta["worker_cwd"])
    git_status = ""
    git_diff_stat = ""
    if worker_cwd.is_dir():
        git_ctx = detect_git_context(worker_cwd)
        if git_ctx.is_git_repo:
            st = run_git(worker_cwd, ["status", "--short"], check=False)
            git_status = st.stdout.strip()
            if git_ctx.has_valid_head:
                ds = run_git(
                    worker_cwd, ["diff", "--no-ext-diff", "--no-textconv", "--stat", "HEAD"],
                    check=False,
                )
                git_diff_stat = ds.stdout.strip()

    return {
        "task_id": meta["task_id"],
        "status": meta["status"],
        "backend": meta["backend"],
        "mode": meta["mode"],
        "worker_cwd": meta["worker_cwd"],
        "session_id": meta.get("session_id"),
        "changed_files": [],
        "diff_stat": git_diff_stat,
        "patch": None,
        "patch_sha256": "",
        "scope_violations": [],
        "policy_violations": [],
        "passed_checks": True,
        "git_status": git_status,
        "git_diff_stat": git_diff_stat,
        "last_message": last_message,
    }


review_task = check_task


def apply_task(
    *,
    config: AppConfig,
    task_id: str,
    dry_run: bool = False,
    force_out_of_scope: bool = False,
    expected_patch_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate and apply a worktree patch to the main working tree (unstaged)."""
    task_dir = _existing_task_dir(config.state_dir, task_id)
    with ExitStack() as locks:
        _lock_idle_task(locks, task_dir, "apply")
        locks.enter_context(FileLock(task_dir / "meta.lock"))
        return _apply_task_locked(
            task_dir, task_id, dry_run=dry_run, force_out_of_scope=force_out_of_scope,
            expected_patch_sha256=expected_patch_sha256,
        )


def _apply_task_locked(
    task_dir: Path,
    task_id: str,
    *,
    dry_run: bool,
    force_out_of_scope: bool,
    expected_patch_sha256: str | None = None,
) -> dict[str, Any]:
    meta = _read_meta_unlocked(task_dir, task_id)
    if meta["mode"] != "worktree":
        raise CollabError(
            f"`apply` is only valid for worktree tasks (task {task_id!r} has mode={meta['mode']!r})."
        )

    worktree_path = Path(meta["worktree_path"])
    repo_root = Path(meta["repo_root"])
    if not worktree_path.is_dir():
        raise CollabError(f"Worktree no longer exists: {worktree_path}")
    if not repo_root.is_dir():
        raise CollabError(f"repo_root no longer exists: {repo_root}")

    _verify_worktree_identity(repo_root, worktree_path, meta)
    diff = build_complete_diff(worktree_path, meta["base_commit"])
    patch_sha256 = hashlib.sha256(diff.patch_bytes).hexdigest() if diff.patch_bytes else ""
    if expected_patch_sha256 is not None and patch_sha256 != expected_patch_sha256:
        raise CollabError(
            f"Patch SHA-256 mismatch for task {task_id!r}: worktree changed since review. "
            "Review the current patch before applying."
        )
    policy_res = evaluate_review_policy(
        diff.changed_files,
        meta.get("allowed_paths", []),
        diff.extra_commits,
    )

    warnings: list[str] = []
    if diff.extra_commits:
        warnings.append(
            f"Task {task_id!r} created {len(diff.extra_commits)} commit(s) in worktree; "
            "diff against base_commit will still be applied unstaged."
        )

    if policy_res.scope_violations and not force_out_of_scope:
        joined = ", ".join(policy_res.scope_violations)
        raise CollabError(
            f"Refusing to apply changes outside --allow-path ({joined}); "
            "pass --force-out-of-scope to override."
        )

    if not diff.patch_bytes:
        return {
            "task_id": task_id,
            "applied": False,
            "dry_run": dry_run,
            "patch_path": None,
            "patch_sha256": patch_sha256,
            "changed_files": [],
            "diff_stat": "",
            "warnings": warnings,
            "message": "No changes to apply.",
        }

    patch_path = task_dir / "final.patch"
    patch_path.write_bytes(diff.patch_bytes)

    ok, check_err = check_patch(repo_root, patch_path)
    if not ok:
        raise CollabError(
            f"git apply --check failed (preserved patch at {patch_path}):\n{check_err}"
        )

    if dry_run:
        return {
            "task_id": task_id,
            "applied": False,
            "dry_run": True,
            "patch_path": str(patch_path),
            "patch_sha256": patch_sha256,
            "changed_files": list(diff.changed_files),
            "diff_stat": diff.diff_stat,
            "warnings": warnings,
            "message": f"Dry-run check passed ({len(diff.changed_files)} file(s)).",
        }

    apply_patch(repo_root, patch_path)
    meta["status"] = "applied"
    meta["applied_at"] = _now_iso()
    meta["applied_patch_sha256"] = patch_sha256
    meta["final_patch"] = str(patch_path)
    _write_meta_unlocked(task_dir, meta)

    return {
        "task_id": task_id,
        "applied": True,
        "dry_run": False,
        "patch_path": str(patch_path),
        "patch_sha256": patch_sha256,
        "changed_files": list(diff.changed_files),
        "diff_stat": diff.diff_stat,
        "warnings": warnings,
        "message": f"Applied {len(diff.changed_files)} file(s) to {repo_root} (unstaged, no commit created).",
    }


def _check_cleanup_changes(worktree_path: Path, meta: Mapping[str, Any]) -> None:
    """Reject unapplied changes, including edits made after a recorded apply."""
    diff = build_complete_diff(worktree_path, meta["base_commit"])
    if meta.get("status") == "applied":
        applied_hash = meta.get("applied_patch_sha256")
        if applied_hash and hashlib.sha256(diff.patch_bytes).hexdigest() != applied_hash:
            raise CollabError(
                f"Task {meta['task_id']!r} worktree changed after apply. "
                "Pass --force to discard the changes."
            )
    elif diff.changed_files or diff.extra_commits:
        raise CollabError(
            f"Task {meta['task_id']!r} has unapplied changes in worktree "
            f"({len(diff.changed_files)} file(s), {len(diff.extra_commits)} commit(s)). "
            "Apply first or pass --force to discard."
        )


def cleanup_task(
    *,
    config: AppConfig,
    task_id: str,
    force: bool = False,
    purge: bool = False,
) -> dict[str, Any]:
    """Remove temporary worktree and branch, optionally purging metadata logs."""
    task_dir = _existing_task_dir(config.state_dir, task_id)
    warnings: list[str] = []
    with ExitStack() as locks:
        _lock_idle_task(locks, task_dir, "purge" if purge else "cleanup")
        locks.enter_context(FileLock(task_dir / "meta.lock"))
        meta = _read_meta_unlocked(task_dir, task_id)
        if meta["mode"] == "worktree":
            worktree_path = Path(meta["worktree_path"])
            expected_worktree_path = (task_dir / "worktree").resolve()
            repo_root = Path(meta["repo_root"])
            branch = meta.get("branch")

            if worktree_path.is_dir():
                _verify_worktree_identity(repo_root, worktree_path, meta)
                if not force:
                    _check_cleanup_changes(worktree_path, meta)

            if repo_root.is_dir():
                warnings.extend(
                    remove_worktree_and_branch(
                        repo_root, worktree_path, branch,
                        expected_worktree_path=expected_worktree_path,
                    )
                )

        # A resume that reaches the lock before rmtree must also see the terminal state.
        meta["status"] = "cleaned"
        _write_meta_unlocked(task_dir, meta)

    # Windows cannot remove the task directory while either lock is open.
    if purge:
        shutil.rmtree(task_dir)
    return {
        "task_id": task_id,
        "cleaned": True,
        "purged": purge,
        "retained_meta_path": None if purge else str(task_dir / "meta.json"),
        "warnings": warnings,
    }


def list_tasks(*, config: AppConfig) -> list[dict[str, Any]]:
    """List all recorded tasks sorted by creation timestamp."""
    tasks_root = config.state_dir / "tasks"
    items: list[dict[str, Any]] = []
    if tasks_root.is_dir():
        for meta_path in sorted(tasks_root.glob("*/meta.json")):
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    items.append(data)
            except (OSError, json.JSONDecodeError):
                continue
    items.sort(key=lambda m: str(m.get("created_at", "")))
    return items


def get_task_status(*, config: AppConfig, task_id: str) -> dict[str, Any]:
    """Return full metadata for *task_id*."""
    _, meta = _load_meta(config.state_dir, task_id)
    return meta
