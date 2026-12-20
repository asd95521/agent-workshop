# Build the client plugins locally

[Direct MCP setup](../getting-started/README.md#connect-a-client) · [Codex](../clients/codex.md) · [Antigravity](../clients/antigravity.md)

Build the plugins if you need the bundled skills. If you only use the CLI or the MCP tools, the [standard installation](../getting-started/README.md) is enough. Register each client once.

## Build

From the source root, pick a **new, stable local directory** outside your checkout and client profile. The example builds a sibling folder. The builder refuses to overwrite a nonempty directory. It does not install a plugin.

```sh
uv run --managed-python --no-project --python 3.13 python -B scripts/build_client_bundle.py --output ../workshop-bundle --dry-run --json
uv run --managed-python --no-project --python 3.13 python -B scripts/build_client_bundle.py --output ../workshop-bundle --json
```

Look for `"clean": true`, `"dry_run": false` and the absolute output path in the second result. Use Python 3.11 or later for this bundle. The generated launcher uses isolated Python with site packages disabled, and 3.10 needs a separate `tomli` runtime.

- `.agents/plugins/marketplace.json` defines the local Codex marketplace.
- `plugins/codex/` includes the generated `.mcp.json` and four skills. The manifest in the source repository alone is not a complete installation.
- `plugins/antigravity/` includes the plugin rules, skills and generated `mcp_config.json`.
- `runtime/` contains the shared implementation and Studio resource.

These launchers use absolute paths to your Python interpreter and the built runtime. Keep that directory in place. If a host cannot find uv, build a fresh bundle with `--uv-bin` pointing to the absolute uv executable. Do not upload the generated directory. Rebuild on each machine.

## Register intentionally

These steps change client configuration. Back up any existing `agent-workshop` registration and customized files first. Do not install this build alongside another copy with the same plugin ID.

**Codex.** On clients with local marketplace support, check `codex plugin marketplace add --help` first. From the same source directory, use the following commands for a new installation.

```sh
codex plugin marketplace add ../workshop-bundle
codex plugin add agent-workshop@agent-workshop-uv
codex plugin list -m agent-workshop-uv --json
```

**Antigravity.** Copy the built `plugins/antigravity/` directory as `agent-workshop/` into the plugin location described in the [client guide](../clients/antigravity.md). The built copy already contains the skills. Keep its generated launcher to use the shared runtime.

## Check a local installation

Run this from the trusted checkout used to build the bundle. The command prints JSON and leaves the default user profiles untouched.

```sh
uv run --managed-python --no-project --python 3.13 python -I -B scripts/client_status.py --bundle ../workshop-bundle
```

The check compares the standard bundle with the checkout and verifies registration, version and managed plugin files in both default profiles. Custom shortcuts are ignored. A bundle with extra runtime dependencies requires separate verification.

On Windows add `--processes` to count observed Python MCP servers for Codex and Antigravity under sibling bundle directories. `other_bundle` means a different bundle is still running. Save work and restart that client. `unknown` means the check could not identify an active server. A matching path cannot prove which code an existing process has loaded. Confirm the MCP version in a fresh session. Exit status 2 means one or more requested checks failed or were inconclusive.

## Switch both clients or roll back

Use the trusted target checkout. Build the new bundle in a separate directory using the same uv and Python paths. Keep the current bundle and both Codex caches in place. These steps cover the standard two-plugin layout above, default user profiles and existing registrations. A different Antigravity file layout or a custom runtime needs manual review.

1. Save your work, close the two clients and back up their profiles. Run the preview. It does not write to either profile.
2. Check the two versions and changed files. Save the **rollback_id** locally with the original bundle. Approve only this preview by passing its **plan_id** to the same command.
3. Verify both clients with the status check above and open fresh sessions.

```sh
uv run --managed-python --no-project --python 3.13 python -I -B scripts/switch_client_bundle.py --current ../old --target ../new
uv run --managed-python --no-project --python 3.13 python -I -B scripts/switch_client_bundle.py --current ../old --target ../new --apply PLAN_ID
```

For rollback, exchange the two paths and supply the original rollback ID. Review the reverse preview and use its **new** plan ID.

```sh
uv run --managed-python --no-project --python 3.13 python -I -B scripts/switch_client_bundle.py --current ../new --target ../old --rollback SAVED_ROLLBACK_ID
uv run --managed-python --no-project --python 3.13 python -I -B scripts/switch_client_bundle.py --current ../new --target ../old --rollback SAVED_ROLLBACK_ID --apply REVERSE_PLAN_ID
```

The script verifies managed files against the current bundle, stages or reuses a versioned Codex cache, replaces managed Antigravity files and updates only the Codex marketplace path. It leaves shortcuts, roles, lessons, approval settings and running processes alone. IDs bind the preview to local content. Only use bundles you trust.

A handled failure attempts to undo each replacement while preserving edits made in the meantime. An unused versioned cache can remain. A crash, power loss or an incomplete recovery may require restoring the profile backup. Review conflicts before retrying.

## Verify

Start a fresh client session. Confirm the plugin ID `agent-workshop`, display name **Agent Workshop** and version `1.0.5`. Ask to open **Agent Workshop Studio** on the absolute path of the same project in each client. Check that the roles and teams match the project.

A request for the plugin version should not start a specialist. Where conversational routing is enabled, confirm the history entry under **总览 → 路由历史**. Each client has its own active conversation. The history can be shared when both processes use the same local state directory, user definitions and absolute project root.
