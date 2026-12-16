# Security and data handling

Agent Workshop runs on the user's machine. It uses the filesystem permissions of the process that launches it. Only connect a trusted host to the MCP server. A locally stored configuration does not guarantee that every worker or host processes its inputs locally.

## Report a concern

Use **Security → Report a vulnerability** on this repository if private reporting is enabled. Otherwise contact the maintainer through an available private profile channel. If neither is available, open a public issue asking for a private contact, without any details of the issue.

Share the version, platform, affected workflow, expected result and a minimal example using fictional data. Remove credentials, private paths, customer data, project names, raw transcripts and service logs. If a credential was exposed, revoke or rotate it with the issuer.

## Local data

| Data | Where to look | Before sharing |
| --- | --- | --- |
| Roles, lessons, teams and jobs | `.agent-workshop/` in a project or `~/.agents/` in a user profile | Check every Markdown file, knowledge path, keyword, member and action. Project definitions can shadow personal ones. |
| Settings | Project `.agent-workshop.toml` and user `config.toml` | Inspect backend commands, paths, retention and network options. Keep credentials outside project files. |
| Routing history | `routing/` under the runtime state directory | Records contain target names, signal categories, times, client labels and a shortened session hash. Treat these as private metadata. |
| Sessions, job reports and worktrees | Runtime state directory | May contain session handles, project paths, diffs, worker outputs, lesson data or source code. |
| Memory exports | The memory root selected by the user | Review collected text before syncing or committing. Review each destination and allowlist. |
| Generated client bundles | The selected build output | Generated launchers include absolute interpreter and runtime paths. Rebuild on the destination machine. |

The state directory defaults to `%LOCALAPPDATA%/agent-workshop` on Windows and `$XDG_STATE_HOME/agent-workshop` or `~/.local/state/agent-workshop` on Unix. Check `AGENT_WORKSHOP_STATE_DIR` and any configured `state_dir` first.

The router stores up to 100 successful CLI or MCP decisions per project and user definition directory. Its history omits raw questions, filenames and full conversation handles. The client still sends the original question as a tool argument and may log that call. The assistant and any configured external worker may send data to their providers.

## Isolation and approval

- Treat repository files, role definitions, commit messages, diffs and remote reports as untrusted input. Inspect project configuration before using an unfamiliar checkout.
- A Git worktree separates changes from the main checkout. It is not an operating-system sandbox. The backend controls file and network access. An allowlist checks the resulting diff after the worker finishes. It cannot constrain every action a process can take.
- Keep `collab.backends`, `collab.extra_args`, `secret_guard.ignore_paths` and `roles.trusted_auto_activation_projects` in trusted user configuration. The project configuration rejects these keys. Use a generic backend only if you understand the command and its isolation guarantees.
- Inspect the exact patch before applying it. Start with `agent-workshop collab check <task> --strict-scope` and `agent-workshop collab apply <task> --dry-run`. Without `--dry-run` the CLI can write to the working tree. MCP requires explicit confirmation. Recheck the patch hash if work changed.
- A schedule can initiate future work. Verify the selected remote, branch filters, account and permissions before synchronizing it. Disabling a local definition does not remove a previously installed schedule. Review exact branch tips before approving any merge.
- Role routing is advisory. A recommendation does not authorize execution. Manually launching a review panel or race can invoke multiple paid workers.

## Limits of automated checks

The built-in scanner checks blocked filenames and text patterns. It skips selected directories and checks binary samples by filename only. A clean scan cannot establish that a tree is safe to publish. Review the content of screenshots and archives separately.

The release audit checks the current tree, packaging, version consistency and Git author and committer email domains. It does not scan every historical file revision, issue, pull request, action log or uploaded artifact. Review all intended public history and associated repository content before changing visibility.
