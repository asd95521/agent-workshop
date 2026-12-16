# Reviewing an API change

[Setup](../docs/getting-started/README.md) · [中文安装说明](../docs/getting-started/zh-CN.md)

An API is about to drop a field. The [API reviewer](roles/api-reviewer/ROLE.md) checks which clients still read it. The [release editor](roles/release-editor/ROLE.md) checks whether the notes tell those users when to migrate and what to use instead.

## Run the example

From the repository root, run the following command.

```sh
uv run --managed-python --no-project --python 3.13 python -I -B examples/try_workshop.py
```

[The script](try_workshop.py) copies the sample definitions to a temporary project. It supplies the intent labels, runs the local matcher and checks that none of the three requests started a reviewer. It also writes, reads and undoes a correction. It doesn't fetch branches or start a model.

## Use the definitions in a practice project

Copy `roles/`, `teams/` and `jobs/` into the practice project's `.agent-workshop/` directory. Check for existing files with the same names before copying. From that project, run the following commands.

```sh
agent-workshop role list
agent-workshop team load release-panel --json
agent-workshop job show release-watch --scope project --json
```

The [panel](teams/release-panel/team.toml) lists both reviewers under `members`. Without `--json`, `team load` prints the panel's instructions.

The [branch check](jobs/release-watch.toml) uses the current project and compares `release/*` branches with `main`. Its schedule, network fetch and desktop alerts are off. You can still [run a manual preview](../docs/reference/operations.md#jobs).
