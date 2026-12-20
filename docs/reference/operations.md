# CLI and MCP operations

[Documentation](../README.md) · [Quick start](../getting-started/README.md) · [Security](../../SECURITY.md) · [完整接口表](../architecture.md#stdio-mcp-接口)

Use `agent-workshop --help` to list commands and `agent-workshop <group> --help` for group-specific options. CLI examples assume an activated environment containing the [source installation](../getting-started/README.md). Commands that start a worker, copy files, apply a patch or create a schedule are called out below.

## Clients and modules

The local service speaks newline-delimited JSON-RPC over stdio. Start it with `agent-workshop mcp serve`. With all four modules enabled, `tools/list` exposes 26 tools. Of these, six are reserved for the Studio app. `studio_open` is also available to a host assistant. Use the CLI if the client cannot display MCP Apps.

Tool responses contain compact Unicode JSON in `content[0].text` and the same data in `structuredContent`. Parse one representation. Whitespace inside prompts and error messages is preserved.

| Module | CLI groups | MCP tools |
| --- | --- | --- |
| Collaboration | `collab` | `collab_start`, `collab_status`, `collab_check`, `collab_resume`, `collab_apply`, `collab_cleanup` |
| Project notes | `memory`, `guard` | `memory_route`, `memory_lint`, `memory_guard` |
| Specialists | `role`, `team` | `role_list`, `role_load`, `role_create`, `role_evolve`, `role_session`, `role_learn`, `team_run`, `studio_role_manage`, `studio_team_manage` |
| Scheduled checks | `job`, `inbox` | `job_manage`, `job_run`, `inbox_manage`, `studio_job_manage`, `studio_inbox_manage` |
| Studio | — | `studio_open`, `studio_snapshot`, `studio_overview_action` |

Configuration precedence increases from defaults through user configuration, project `.agent-workshop.toml`, environment variables and explicit overrides. The user configuration location is `~/.config/agent-workshop/config.toml` on Unix and `%APPDATA%/agent-workshop/config.toml` on Windows. A file specified by `--config` or `AGENT_WORKSHOP_CONFIG` replaces the usual user file.

```toml
[modules]
collab = true
memory = true
roles = true
jobs = true
```

A project may turn a module off. It cannot re-enable a module that the user disabled. `[modules].jobs` covers inspection, schedules, inboxes and the related Studio tools. Roles must also be enabled for assigned jobs. The standalone `guard` command is independent of the switches.

The [collaboration](../../skills/collab-delegation/SKILL.md), [memory](../../skills/layered-memory/SKILL.md), [roles](../../skills/custom-roles-teams/SKILL.md) and [jobs](../../skills/scheduled-jobs/SKILL.md) skills describe the corresponding host workflows.

## Routing

For `role_session`, send `action`, `client_id`, `session_handle` and the absolute project root. Add only the fields for the selected action. Client integrations should omit unrelated fields, even when the value is `false`.

| Action | Additional fields |
| --- | --- |
| `activate` | Requires `target_type` and `name`. Optionally pass `query` and `tags`. |
| `status` | Optional `query`, `tags` and `include_context`. |
| `deactivate` | None. |
| `route` | Optional `query`, `tags`, `paths`, `auto_activate` and `include_context`. Use `auto_activate=false` and `include_context=false` for a routing receipt. |

The local matcher and the host assistant share responsibility. The assistant reads the original request and proposes an intent. [`route_session`](../../src/agent_workshop/roles/session.py) checks local evidence, respects existing sessions and produces the receipt.

| `[activation]` mode | Behavior in 1.0.5 |
| --- | --- |
| `explicit` | Default. Only manual selection. |
| `suggest` | Eligible for a recommendation after the host and local rules agree. |
| `auto_session` | Preview only. Automatic activation is disabled in the server. |

Use `keywords` for exact terms and aliases, `file_globs` for project-relative paths and `workspaces` to limit applicability. `when` supplies a short description. The candidate ranking compares keyword count, file match, description matches, workspace match and priority in that order. A workspace-only match cannot produce a host recommendation. `RolesConfig.trusted_auto_activation_projects` is empty by default. There is no need to add a project to that list for suggestions.

The following is a suggested host instruction for an interactive client. Replace the identity fields with the actual client and conversation values. Scheduled tasks skip this protocol.

> On a new task, call `role_session(action="route", auto_activate=false, client_id=..., session_handle=..., project_root=..., query=..., paths=..., tags=[...], include_context=false)` once. Pass the user's exact message and only relevant project-relative paths. Use the same absolute project root in every `role_session` and `studio_open` request. Pick one intent tag yourself. Do not call a separate model for routing. Display `route_summary` and, for a recommendation, explain the reason. Never ask to start a specialist. Do not repeat the call for routine follow-ups. Report failures accurately. Never dispatch workers as a result of routing.

| Intent tag | Meaning |
| --- | --- |
| `route:none` | The current task needs no specialist. |
| `route:mention` | The name is quoted or edited as text. |
| `route:excluded` | The user explicitly rules out this help. |
| `route:uncertain` | The appropriate target is unclear. |
| `route:role:<name>` or `route:team:<name>` | Propose one specific target. |

A name in the original request, corroborated by the matching target tag, can select a visible definition even in `explicit` mode. Workspace restrictions and prior exits still apply. Otherwise the target must match by type and name within the first five local candidates and pass ambiguity and suppression checks. Without an intent tag, diagnostic clients receive the rule ranking. A rule hit alone is not an assistant recommendation.

Use `activate` only on explicit request. The same client ID, project root and session handle are needed for `status` and `deactivate`. Respect `active_sticky=true` and `suppressed=true`. For an activation larger than 8 KiB (measured before compacting the Unicode JSON with two-space indentation), `context_deferred=true` indicates that the charter and instructions must be retrieved together with `status`, `include_context=true` and the original query and tags before relying on them. Reuse the complete context on ordinary follow-ups within that conversation. Use `status` with `include_context=false` only to inspect the saved reference. Membership reflects activation time. If the definition, lessons, task or retrieval terms change, or instructions were lost during compaction, request `status` with `include_context=true` (default) and the relevant `query` and `tags`. Do not substitute stale instructions on failure or reuse them across different roots or conversations. No routing action runs a team.

Open **总览 → 路由历史 → 查看记录** to inspect up to 100 successful routing calls scoped to a project and user definition directory. The preview form uses `studio_overview_action(operation="route_preview")`. It checks the rules without reading the active session or writing a history entry. History is loaded on demand using `operation="route_history"`.

## Specialists and lessons

The [worked example](../guides/review-cycle.md) creates a release editor. Its `role.toml` can name skills, index `knowledge` sources and set `core_lessons_limit` (default 20). Keep the scope in `ROLE.md` and the operating steps in `PLAYBOOK.md`. Current lessons are stored in `LESSONS.md`.

- Save a correction for one known specialist with `role_learn(action="record", ...)`. Provide the condition, corrected rule and user-supplied rationale. Keep the returned ID for undo.
- For an uncertain correction, propose evidence with `role_evolve(action="propose", ...)`. A maintainer can review candidates before promoting one to a lesson or procedure.
- Use `consolidate_preview` to see a proposed consolidation. Recheck changes, confirm the plan, then supply its source and plan hashes to `consolidate_apply`. Retain the snapshot ID for rollback. Later edits require renewed review before overwriting.

When editing `LESSONS.md`, keep the `lessons_hash` returned with the original `studio_role_manage` load. Use the same roots, scope and name on update. Send the edited `lessons_md` and the original hash as `expected_lessons_hash`. Python callers of `update_role` use the same fields. The hash covers the original bytes, including line endings. Omit both fields for other edits. A changed document without a hash is rejected. No hash is needed to create a new role.

A `lessons_conflict` error means none of the submitted fields were saved. Studio keeps the draft and opens a merge editor based on the latest file. Review the changed lines, merge the draft and explicitly save again. With an older server that returns no hash, Studio leaves the lessons document read-only. Keep a copy of unsaved work before closing the editor.

**Read-only health check.** Run `agent-workshop role health --json` for both clients, or add `--user-only` or `--target codex` to limit the scope. In Studio choose the health check in Overview. Expand a row to inspect manifests, documents, team references, declared skills, knowledge directories and index readability, and each shortcut. Skill discovery covers only the selected client's skills directory, the user definitions root's `skills/` and the project's `.agents/skills/`. If there is no matching folder, discovery checks only the bounded front matter of direct children for a unique declared name. For a shared user skills link, pin the physical directory with `skill_link_target` under `[roles]` in the user configuration. See [path checks](../architecture.md#按需检查专员与编队). Client recognition remains unverified. The check does not execute skills.

**Compare routing rules.** Run `agent-workshop role route-regression --input cases.json --json` or use the batch tool in Studio Overview. Supply synthetic examples and optional activation edits as [described in the routing example](../architecture.md#批量路由回归). Without an intent the report shows rules only. Omit expectations to inspect differences without scoring a case. No live session or history is accessed. The comparison never activates a specialist or saves a rule.

**Preview saved context.** Use `agent-workshop role preview reader --scope user --query "check units" --tag units --json` or `agent-workshop team preview review --scope user --json`. In Studio expand the preview in a role or team detail view. Team members resolve project first unless you add `--user-only`. Each role has its own `--char-budget` (16,000 by default) and `--topic-limit` (10). Offsets are zero-based, end-exclusive character positions before redaction. The preview lists only fully included lesson IDs. Excerpts have a separate 200-character display limit. Context bytes exclude session metadata, so actual MCP delivery remains unverified. No session, hit counter or routing history is written.

**Selective shortcut sync.** In Studio select targets, preview the relative file changes, then confirm. On the CLI run `agent-workshop role sync-preview --select role:user:reader --json`. Review the plan and repeat the same options with `role sync-apply --expected-plan-hash HASH --confirm`. Add multiple targets by repeating `--select`. Default mode `add` creates missing entries. Mode `update` also replaces intact, changed entries. Neither mode prunes files or selects team members automatically. Full cleanup is separate. Preview `--mode cleanup` without any selections and also pass `--confirm-cleanup` when applying. See the [scope and retry rules](../architecture.md#选择性同步). The server revalidates the plan under the shared lock. If interrupted, check each file's status and preview again.

**Legacy full sync writes and prunes client files.** Inspect the destination first. `agent-workshop role sync-shortcuts` defaults to both clients. Choose `--target codex` or `--target antigravity` for one client. Older Studio clients call `studio_overview_action(operation="sync_shortcuts", target="all")` for both. The app operation defaults to Antigravity if the target is omitted. Codex uses `~/.codex/skills`. The Antigravity plugin uses `skills/` and `agents/`. Both clients preserve local edits and legacy files without a reliable digest during updates and cleanup. Unchanged files keep their timestamps. Inspect `skipped_modified` and `skipped_unmanaged` in each client report. Antigravity-only sync includes both categories in `skipped_unmanaged`. Review and back up any preserved file before moving it outside the shortcut directory to allow regeneration.

## Teams

To inspect an existing definition and its members, use `agent-workshop team load release-panel --json`. The following command **starts external workers**. Run it only after configuring a backend and reviewing which content it can receive. It assumes the example team is installed in the target project.

```sh
agent-workshop team run release-panel --target README.md --json
```

A panel can also review an existing collaboration task with `--from-task <task-id>`. The command rechecks the task before starting reviewers. Use this before cleanup. A race compares separate implementations. A squad runs a named action against declared shared files. See the [team modes](../concepts/README.md#how-teams-work) and the [squad template](../../src/agent_workshop/roles/templates/teams/delivery-squad/team.toml).

## Delegation

The built-in worker adapters are `codex`, `antigravity` (the `agy` executable), `gemini`, `dsh` and `generic`. The default is `codex`. Install, authorize and configure the chosen CLI separately. A generic adapter runs the configured command and relies on that command to enforce permissions.

In a committed Git repository, choose a new task ID. This example **starts a worker** in a separate worktree at the starting commit. Existing unstaged edits in the main working directory are not copied.

```sh
agent-workshop collab start --repo . --task-id readme-pass --allow-path README.md --prompt "Summarize the project in one sentence in README.md."
agent-workshop collab check readme-pass --strict-scope
agent-workshop collab apply readme-pass --dry-run
```

Inspect the diff and test the worktree. A strict check exits with code `2` for an out-of-scope path or an extra worker commit. It compares Git content without calling a model. Stop on a violation. An extra commit alone is only a warning during application.

After review and explicit approval, `agent-workshop collab apply readme-pass` applies the patch to the main checkout and leaves changes unstaged. Inspect `git status --short` before using `agent-workshop collab cleanup readme-pass`. Cleanup can remove the task worktree. By default it keeps task metadata.

MCP `collab_apply` defaults to a dry run. Include `expected_patch_sha256` from `collab_check` to bind approval to the reviewed patch. A live request needs `dry_run=false` and `confirm_apply=true`. See [scope and isolation](../../SECURITY.md#isolation-and-approval).

## Memory

Project cards are short, reviewable files that help the assistant find relevant context. In a scratch directory initialize an English store (or choose `--lang zh`).

```sh
agent-workshop memory init --root notes --lang en
agent-workshop memory lint --root notes --strict
```

Write a card such as `notes/50-projects/release.md` containing a heading and the team's review conventions. Then run the following.

```sh
agent-workshop memory route --root notes --query release --json
agent-workshop memory guard notes --json
```

`memory collect` reads session logs. Use a synthetic source for a trial and review the output before sharing. `memory sync` copies selected files. The following command **writes** the selected project cards into a second store. Use `--verify-only` on a later run to compare against its manifest.

```sh
agent-workshop memory sync --source notes --target notes-copy --allow-path "50-projects/*.md"
```

## Jobs

Start with the [disabled job](../../examples/jobs/release-watch.toml) in a practice repository with Git 2.38 or later and an existing `main` branch. Install the matching role and team definitions as described in the [example](../../examples/README.md). Confirm the filters and base branch first. An explicit run can inspect a job even if its schedule is disabled. With fetching off, it uses local and remote-tracking refs that already exist.

```sh
agent-workshop job show release-watch --scope project --json
agent-workshop job run release-watch --scope project --dry-run --json
agent-workshop inbox list --status unread
```

The first inspection is a static Git comparison. A dry run skips delivery and cursor updates. The sample also disables remote fetching. Real jobs may contact a remote if `source.fetch` is enabled. A saved cron expression does not start a scheduler. To install a scheduled job, first review its configuration and enable the schedule, then explicitly sync it to Antigravity. Remove the installed schedule separately when retiring it.

Read `report.pair_coverage` before interpreting pair conflicts. The ratio is checked pairs over planned pairs among the selected branches. For example, 0/10 with ten baseline skips leaves all ten outcomes undetermined. A baseline conflict or missing common ancestor can prevent a pair check before it consumes any budget. Missing or contradictory rows count as unknown. Open older items with `inbox show` to see the coverage derived from their details and the preserved `original_summary`. Reading a report leaves the original item unchanged.

Review the report, cited evidence and uncertainties before acting. For an approved merge, run `merge_preview`, check the repository and exact base and branch object IDs, then use `merge_apply` with the same reviewed IDs and `confirm_merge=true`. Keep conflicts isolated. The [scheduled jobs skill](../../skills/scheduled-jobs/SKILL.md) lists the CLI commands.
