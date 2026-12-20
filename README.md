# ![Agent Workshop](assets/brand/banner.svg)

[简体中文](README.zh-CN.md) · [Installation](docs/getting-started/README.md) · [Examples](examples/README.md) · [Docs](docs/README.md) · [Changelog](CHANGELOG.md)

Agent Workshop is a local plugin for Codex and Antigravity. Define reviewers in your project, use them in either client and keep a record of corrections you can inspect or undo.

## A release review

An API is dropping a field. The [API reviewer](examples/roles/api-reviewer/ROLE.md) checks which clients still read it. The [release editor](examples/roles/release-editor/ROLE.md) checks the migration instructions and the date the field will disappear. You can ask either reviewer for help or have the [release panel](examples/teams/release-panel/team.toml) review the same change independently.

![Agent Workshop Studio showing the two members of the release panel](assets/screenshots/release-panel.png)

## Try the example

From the source directory, run the [example script](examples/try_workshop.py) with [uv](https://docs.astral.sh/uv/). It tests which reviewer to suggest, records a correction and undoes it in a temporary project. It makes no model calls and leaves your client settings alone. The first run may download Python.

```sh
uv run --managed-python --no-project --python 3.13 python -I -B examples/try_workshop.py
```

Automatic activation is off. A suggestion won't start a reviewer. See [the example files](examples/README.md) to try them in your own project.

## Install from source

Create a fresh environment in the source directory. Keep the dot in `uv pip install .` to install this checkout. The [package with this name on PyPI](https://pypi.org/project/agent-workshop/) belongs to a different project.

```sh
uv venv --managed-python --python 3.13
uv pip install .
```

The CLI and MCP server run on [Linux](docs/getting-started/README.md#linux) and [Windows](docs/getting-started/README.md#windows). A Linux server needs no desktop. Studio appears inside clients that support MCP Apps.

Activate the environment and run `agent-workshop --version`. See the [setup guide](docs/getting-started/README.md#install-the-cli) for shell commands and [client configuration](docs/getting-started/README.md#connect-a-client). The client starts the server with `agent-workshop mcp serve`.

## Documentation

- [Record and undo a correction](docs/guides/review-cycle.md) · [Panel, race and squad](docs/concepts/README.md#how-teams-work)
- [Review a delegated patch](docs/reference/operations.md#delegation) · [Project notes](docs/reference/operations.md#memory) · [Scheduled branch checks](docs/reference/operations.md#jobs)
- [Build the plugins](docs/guides/client-bundle.md) · [Codex](docs/clients/codex.md) · [Antigravity](docs/clients/antigravity.md) · [DeepSeek Harness](docs/clients/dsh.md)
- [CLI and MCP reference](docs/reference/operations.md) · [Architecture (中文)](docs/architecture.md) · [Roadmap](docs/ROADMAP.md) · [Offline token checks (中文)](docs/guides/token-budget.md) · [Contributing](CONTRIBUTING.md)

Role definitions and routing history live on your machine. Your client and workers may send task content to a provider and incur charges. Git worktrees separate edits but do not restrict which files a worker can read. See [Security and data handling](SECURITY.md).

[MIT license](LICENSE) · [Studio dependency notices](src/agent_workshop/mcp_server/THIRD_PARTY_NOTICES.txt)
