# Installation and first review

[中文](zh-CN.md) · [Documentation](../README.md)

## Run the sample

Run this with [uv](https://docs.astral.sh/uv/) in the directory containing `pyproject.toml`. You don't need a model account.

```sh
uv run --managed-python --no-project --python 3.13 python -I -B examples/try_workshop.py
```

The first run may download Python. The script tries three requests, records a correction and undoes it. Look for `Active roles: 0` and `Remaining lessons: 0`. The script removes its temporary project when it exits.

## Install the CLI

Start in a fresh copy of the source tree. Keep the dot on the second line to install the code in this directory. The package named `agent-workshop` on PyPI belongs to a different project.

```sh
uv venv --managed-python --python 3.13
uv pip install .
```

The package requires Python 3.10 or later. On 3.10 the installer adds `tomli`. Worktrees and branch checks also require Git. Choose your shell below.

### Linux

```bash
source .venv/bin/activate
command -v agent-workshop
agent-workshop --version
```

We tested installation and MCP startup on Ubuntu 24.04 x86_64 with Python 3.13. You can use the CLI over SSH without a desktop. If the server has no notification service, check unread reports with `agent-workshop inbox list --status unread`.

The default configuration file is `~/.config/agent-workshop/config.toml`. Runtime data, including routing history, goes under `~/.local/state/agent-workshop/`. If you set `XDG_CONFIG_HOME` or `XDG_STATE_HOME`, the corresponding `agent-workshop/` directory moves under that base path.

For a client on the same machine, use the absolute path from `command -v agent-workshop`. [Build plugin bundles](../guides/client-bundle.md) on the machine that runs the service. A bundle built on Windows contains Windows paths.

### Windows

In PowerShell, run these commands.

```powershell
.\.venv\Scripts\Activate.ps1
(Get-Command agent-workshop).Source
agent-workshop --version
```

You can also run `.\.venv\Scripts\agent-workshop.exe` directly. Windows reads the user configuration from `%APPDATA%/agent-workshop/config.toml` and stores runtime data under `%LOCALAPPDATA%/agent-workshop/`.

On both platforms, expect `agent-workshop 1.0.5`. If you see a different version, check that the executable is inside the environment you just created.

### Existing installations

The plugin and MCP server both use the ID `agent-workshop`. Register one entry per client. If you move the installation, update the executable path or rebuild the plugins.

Project settings go in `.agent-workshop.toml`. Project roles, teams and jobs live under `.agent-workshop/`. Installation does not migrate settings, session history or schedules. Personal definitions still default to `~/.agents/`. For an isolated trial, point `AGENT_WORKSHOP_USER_AGENTS_DIR` and `AGENT_WORKSHOP_STATE_DIR` at fresh directories for that process.

## Make your own reviewer

Leave the environment active. Switch to an empty practice directory and run these commands. They create a project role in `.agent-workshop/roles/release-editor/`.

```sh
agent-workshop role create release-editor --from-template doc-auditor --activation-mode suggest --activation-keyword "release notes"
agent-workshop role load release-editor
agent-workshop role route --client cli --session demo --query "Review the release notes" --tag route:role:release-editor --json
agent-workshop role active --client cli --session demo --json
```

The third command includes the intent tag a host assistant would normally send. It should return `"decision": "recommend"` and `"activated": false`. The final command checks the session. It should still say `"active": false`.

Edit `ROLE.md` to change what the reviewer covers. Put the steps in `PLAYBOOK.md`. To add a rule to `LESSONS.md`, see [record and undo a correction](../guides/review-cycle.md).

## Connect a client

The client runs `agent-workshop mcp serve` over stdio. Use the executable path you found above. On Windows, use forward slashes or escape backslashes in JSON and TOML strings. Register the server once per client.

Add this section to your [Codex configuration](../clients/codex.md) if you haven't registered the plugin.

```toml
[mcp_servers.agent-workshop]
command = "/absolute/path/to/.venv/bin/agent-workshop"
args = ["mcp", "serve"]
```

In [Antigravity](../clients/antigravity.md), add the entry to your existing `mcpServers` object.

```json
{
  "mcpServers": {
    "agent-workshop": {
      "command": "/absolute/path/to/.venv/bin/agent-workshop",
      "args": ["mcp", "serve"]
    }
  }
}
```

Start a new conversation and ask the client to list the roles in your practice directory. You should see `release-editor`. For suggestions during a conversation, add the [routing instructions](../reference/operations.md#routing). Registering an MCP server alone doesn't give it access to every message.

If your client supports MCP Apps, open Agent Workshop Studio and select **总览 → 路由历史 → 查看记录**. Look for the earlier CLI request. The preview form in Studio doesn't write history.

## Reading the routing history

Both “Move the release notes link to the footer” and “Check the release notes for a retirement date” contain *release notes*. Only the second needs a reviewer. In the third row below, the local rules matched `release-editor`, but the final decision was `仅提及` (mention only).

![Routing history for a sample project](../../assets/screenshots/routing-history.png)

The current assistant sends the original request and its intent label to the plugin. The plugin checks the project rules locally without another model call. The offline example supplies those labels directly. Automatic activation is off, so even a recommendation leaves the reviewer idle.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Unexpected version | Check which executable the client starts. Use the absolute path inside the environment you created. |
| Tools work but the UI doesn't open | Check for MCP Apps support. You can still use `agent-workshop role list` and `agent-workshop team list`. |
| No history | Pass the same absolute `project_root` to `role_session` and `studio_open`. Check the user definitions and state directories. The global view doesn't list project history. |
| No suggestion | Check the role's activation settings and the intent tag. New roles default to explicit selection. |
| Old behavior after an update | Reopen the client session to restart the server and refresh the skill list. |
