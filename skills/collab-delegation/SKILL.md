---
name: collab-delegation
description: "Delegate scoped implementation tasks to local CLI agents (antigravity, codex, dsh, gemini, generic) inside isolated git worktrees with contract review, scope enforcement, and independent verification."
---

# Delegate a bounded change and review its patch

The primary agent acts as **Architect & Independent Reviewer**, delegating bounded coding tasks via `agent-workshop collab` in isolated Git worktrees. Select `antigravity` (`agy`), `codex`, `dsh`, `gemini`, or `generic` with `--backend`. Changes are only applied back to the main working tree after full diff inspection, independent verification, and explicit human confirmation.

## Trigger Boundary

- **Explicit delegation only**: use this workflow when the user asks to delegate work to a local CLI worker or invokes `collab-delegation`.
- Handle routine Q&A, codebase search, and small targeted edits directly without spawning worker CLIs.

## Supported Worker Backends

- `antigravity` (`agy` reads the prompt from stdin, using `--mode plan` for read-only or `--sandbox --mode accept-edits` for writes by default)
- `codex` (`codex exec` / `codex exec resume`)
- `dsh` (DeepSeek Harness `dsh --profile headless`, configurable patches and resume environment)
- `gemini` (`gemini -p <prompt> --output-format stream-json` with `--approval-mode plan` for read-only or `--sandbox --approval-mode auto_edit` for writes by default)
- `generic` (command template under `[collab.backends.generic]` in trusted user configuration)

Model and reasoning effort are always supplied via CLI flags (`--model`, `--effort`) or project/user configuration (`.agent-workshop.toml`), never hardcoded.

## 6-Step Closed-Loop Workflow

1. **Write a Contract Brief**:
   Read the target files and call sites first. Author a concise task brief using [task-brief-template.md](./references/task-brief-template.md) specifying exact goals, repository-relative `--allow-path` boundaries, interface contracts, prohibitions, and self-check commands.
2. **Start in Isolation (`collab start`)**:
   Run `agent-workshop collab start` with `--allow-path` boundaries. Git repositories with valid `HEAD` automatically get an isolated branch `collab/<task_id>` and worktree under the state directory. Independent tasks with disjoint `--allow-path` boundaries can run concurrently with distinct `--task-id` values.
3. **Review Diff & Policy Compliance (`collab review --strict-scope`)**:
   Run `agent-workshop collab review <task_id> --strict-scope`.
   The engine captures tracked, untracked, and binary changes via a temporary `GIT_INDEX_FILE` and checks for:
   - `[POLICY VIOLATION]`: the worker created unauthorized commits inside the worktree.
   - `[SCOPE VIOLATION]`: modified files fell outside `--allow-path`.
   Inspect the full patch line-by-line rather than trusting `last_message.md`.
4. **Independent Verification**:
   Execute real build, unit test, or validation commands yourself inside `<worktree_path>` and inspect the complete output. Never claim success from worker self-reports or `exit 0` alone.
5. **Rework (`collab resume`) or Report for Approval**:
   - **If checks fail**: use the rework template in [task-brief-template.md](./references/task-brief-template.md) with `file:line` findings and run `agent-workshop collab resume <task_id>`.
   - **If checks pass**: report changed files, diff summary, exact verification commands run, and real outputs to the user, and wait for explicit approval before applying.
6. **Dry-Run, Unstaged Apply & Cleanup (`collab apply` + `collab cleanup`)**:
   After user confirmation, run `agent-workshop collab apply <task_id> --dry-run` followed by `agent-workshop collab apply <task_id>` (applies **unstaged** without `git commit` or `git push`), then run `agent-workshop collab cleanup <task_id>`.

## Hard Safety Guardrails

1. **Sandbox Allowlist**: only `workspace-write` (default) and `read-only` are permitted; bypass flags such as `--dangerously-bypass-approvals-and-sandbox`, `danger-full-access`, and `--yolo` / `-y` are rejected.
2. **Non-Git Directory Guard**: directories without Git or without an initial commit default to `read-only`; in-place writes require explicit `--allow-in-place`.
3. **No Unauthorized Git Mutations**: never run `apply` before user approval, and never run `git commit` or `git push` automatically.
4. **Environment Hygiene**: `PYTHONDONTWRITEBYTECODE=1` is injected automatically; SOCKS `all_proxy` / `ALL_PROXY` is stripped when `https_proxy` is set unless `--keep-all-proxy` is specified.

## CLI Quick Reference

```bash
# 1. Start an isolated task
agent-workshop collab start \
  --repo /path/to/repo \
  --name feat-x \
  --backend codex \
  --allow-path src/pkg/mod.py \
  --allow-path tests/test_mod.py \
  --prompt-file /path/to/brief.md

# 2. Read-only inspection (safe for non-Git directories)
agent-workshop collab start --repo /path/to/dir --sandbox read-only --prompt "Inspect module layout"

# 3. Review diff & enforce scope/policy gates
agent-workshop collab review <task_id> --strict-scope

# 4. Resume in the same worktree/session with review feedback
agent-workshop collab resume <task_id> --prompt "Fix src/pkg/mod.py:42 edge case and re-run tests"

# 5. Dry-run check and unstaged apply after user confirmation
agent-workshop collab apply <task_id> --dry-run
agent-workshop collab apply <task_id>

# 6. Clean up temporary worktree/branch and inspect tasks
agent-workshop collab cleanup <task_id>
agent-workshop collab list
agent-workshop collab status <task_id>
```
