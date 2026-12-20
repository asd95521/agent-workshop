# How Agent Workshop fits into a review

[Documentation](../README.md) · [Try the example](../../examples/README.md)

A **specialist** is a role definition the assistant can load. A **worker** is a process that runs a task. You can use a specialist in the current conversation without launching a worker. A **team** defines how multiple specialists divide work.

## What belongs to a role

| File | Question it answers | Example |
| --- | --- | --- |
| `role.toml` | When is the specialist relevant and which settings apply? | [Release editor configuration](../../examples/roles/release-editor/role.toml) |
| `ROLE.md` | What is this person responsible for? | [Scope and boundaries](../../examples/roles/release-editor/ROLE.md) |
| `PLAYBOOK.md` | How does a review proceed? | [Four review steps](../../examples/roles/release-editor/PLAYBOOK.md) |
| `LESSONS.md` | What has the user corrected? | [An initially empty lesson file](../../examples/roles/release-editor/LESSONS.md) |

Keep project-specific roles in `.agent-workshop/roles/`. Keep personal defaults in `~/.agents/roles/`. When both define the same name, the project wins during normal discovery. Review the project definition before loading it. A correction updates the role's local documents. It does not train model weights.

## How a conversation starts

1. At the start of a new task, the host assistant decides whether a specialist would help. If configured, it sends one routing request containing the user's original wording, the selected intent and any relevant project-relative paths.
2. The local matcher considers the workspace, keywords, description and file patterns. A matching intent tag and a name in the original request can identify a visible explicit-only role. A tag alone cannot select one.
3. The host displays the result. In this version **automatic activation is disabled**. A user can explicitly request an active role or team. The reference is specific to one client, project and conversation.
4. Reuse loaded context for routine follow-ups. Refresh missing or changed instructions before continuing. An explicit exit prevents the same target from being suggested again in that conversation until manually reactivated.

The host determines the intent. A CLI sample with a fixed tag tests the local behavior only. The host may also retain its own transcript. See [routing data](../../SECURITY.md#local-data) before using sensitive prompts.

## How teams work

| Mode | Use it when | Result to inspect |
| --- | --- | --- |
| `panel` | Two readers should examine the same target independently | Agreements, unique findings and unresolved differences |
| `race` | You want alternative implementations in separate Git worktrees | A worktree and checks for each participant. Choose a candidate manually. |
| `squad` | A recurring procedure needs an owner or an ordered set of steps | Declared shared files and changes made by the selected action |

![A release panel with API and documentation reviewers in the Chinese Studio interface](../../assets/screenshots/release-panel.png)

A panel can report a missing migration note even if a patch touched only allowed paths. Conversely, a sound design can still modify a forbidden file. Review the patch scope and the content separately. Loading a team in chat does not dispatch the team. A team run can start multiple external workers.

## Where background work fits

A job describes the repository, branch filters, assignee and schedule. A manual inspection compares Git revisions in isolation and can put a report in the inbox. A saved cron expression needs a scheduler to run it. Treat the initial static report as evidence of what changed. Check any later human or agent review separately.

[Run a review cycle](../guides/review-cycle.md) · [Inspect a scheduled change](../reference/operations.md#jobs)
