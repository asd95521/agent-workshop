# Changelog

This file describes the source tree. Version numbers identify the code and plugin manifests. They do not imply a package registry upload or a published Git tag.

## Unreleased

- Prepare offline specialist assessments, collect blinded human reviews and compare matched cases and recorded token usage. The script does not run a model or change client behavior.

## 1.0.5

- Check a pinned, physical user skill root behind a local junction. Retain the link restrictions for nested paths, other directories and write operations.
- Resolve skill folder aliases by a unique name in bounded SKILL.md front matter. Report collisions and identify name matches in Studio.
- Check both local installations against the bundle and source. Optionally detect older Windows client processes still using another bundle.
- Preview, confirm and reverse local upgrades while preserving user shortcuts and rejecting changes to managed files.

## 1.0.4

- Keep the existing approval gates and manual activation. Recognize explicit targets corroborated by the original request and expose the Studio entry point in both clients.
- Reuse complete session context on follow-ups. For large activations retrieve the complete context on demand. Keep replies compact and check their content and token budgets offline.
- Check role health, preview context, compare routing cases and review selected shortcut changes before applying them. Preserve local edits and detect competing lesson changes.
- Distinguish checked, skipped and unknown branch pairs in inspection summaries.

- On Windows, role knowledge sources can use 8.3 directory names. Links and junctions are still rejected.
- File scans decode UTF-8 incrementally and match complete lines. Long lines and the list of findings still need memory.
- Studio reads the inbox once per snapshot so the first page and counts reflect the same records.
- The MCP tool list describes which arguments each `role_session` action accepts. Clients no longer receive unconditional defaults for fields that are invalid during manual activation.

- The CLI, client plugins and MCP server use `agent-workshop`. Python imports use `agent_workshop`. Environment variables start with `AGENT_WORKSHOP_`.
- Project definitions now live in `.agent-workshop/` and project settings in `.agent-workshop.toml`. Rebuild plugin bundles before updating client registrations. Settings, scheduled jobs and session history are not migrated automatically.
- Added English and Chinese entry points, a self-contained release review example, screenshots, contributor instructions and privacy guidance.
- Moved detailed CLI and MCP workflows into the [operations reference](docs/reference/operations.md).
- Added Linux setup instructions for the CLI and MCP server, including paths for headless installations.
- Renamed Studio controls to distinguish a recommendation from activation and a preview from saving changes.
- Included the dependency notices for the prebuilt Studio interface.

## 1.0.2

- The current assistant can submit the original message and an intent tag in one routing request. The local matcher checks the proposed specialist or team. A mention or an exclusion produces no recommendation.
- Added project-scoped routing history to Studio. A rule preview does not append history.
- Fixed a Windows path comparison that could interrupt concurrent history writes. Client guidance now calls for absolute project roots across sessions and Studio.

## 1.0.1

- Disabled automatic activation on the server, including for legacy requests. Kept explicit activation, status and exit operations.
- Tightened matching and tie handling. Added routing receipts and an interactive rule preview.

## 1.0.0

- Established the initial versioned baseline for worktree delegation, project notes, custom roles, team reviews and scheduled branch checks.
