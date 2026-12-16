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

## Verify

Start a fresh client session. Confirm the plugin ID `agent-workshop`, display name **Agent Workshop** and version `1.0.2`. Ask to open **Agent Workshop Studio** on the absolute path of the same project in each client. Check that the roles and teams match the project.

A request for the plugin version should not start a specialist. Where conversational routing is enabled, confirm the history entry under **总览 → 路由历史**. Each client has its own active conversation. The history can be shared when both processes use the same local state directory, user definitions and absolute project root.
