# DeepSeek Harness（dsh）接入

`dsh` 是 Agent Workshop 可选的执行后端。本文介绍本地命令行接入。请先确认你已获准使用相应的服务和账号。

## 后端配置

`[modules]` 下的 `collab`、`memory`、`roles` 和 `jobs` 默认均为 `true`。项目根目录的 `.agent-workshop.toml` 只能关闭模块，不能重新启用用户已关闭的模块。

项目配置禁止声明 `[collab.backends.dsh]`。请将以下内容写入用户配置（默认路径为 `~/.config/agent-workshop/config.toml`，Windows 为 `%APPDATA%\agent-workshop\config.toml`）。

```toml
[collab.backends.dsh]
executable = "dsh"
profile = "headless"
patches = ["<path-to-patch-file>"]
resume_args = []
```

- `executable` 可填命令名、完整路径或字符串数组形式的命令前缀。Windows 若使用 `dsh.cmd`，可用 `(Get-Command dsh.cmd).Source` 查到完整路径后填入，例如 `"<path-to-bin>/dsh.cmd"`。
- `profile` 默认为 `"headless"`，通过 `--profile` 传给 `dsh`。
- `patches` 是文件路径列表，每项分别通过 `--patch` 传入。示例路径换成 Worker 可访问的绝对路径，无补丁时用 `[]`。
- `resume_args` 是仅续接时追加的参数列表。启动和续接均通过最后的 `-` 从标准输入接收任务提示。

| 传给 `dsh` 的环境变量 | 取值 |
| --- | --- |
| `DSH_SANDBOX_MODE` | 启动传入 `workspace-write` 或 `read-only`，续接沿用原模式。 |
| `DSH_MODEL` | 提供模型时传入，来自 `--model` 或默认配置。 |
| `DSH_EFFORT` | 提供推理强度时传入，来自 `--effort` 或默认配置。 |
| `DSH_RUN_RESUME` | 续接时设置 `DSH_RUN_RESUME=1`。 |
| `DSH_RUN_SESSION_ID` | 续接时传入任务记录的会话 ID。 |

## 委派、审查和应用

在目标 Git 仓库根目录运行以下命令。将 `src/example.py` 换成实际允许改动的仓库相对路径，需要多条时重复 `--allow-path`。

```sh
agent-workshop collab start --repo "<repo-path>" --task-id dsh-example --backend dsh --sandbox workspace-write --allow-path src/example.py --prompt-file "<path-to-brief>"
agent-workshop collab check dsh-example --strict-scope
```

启动任务时可加 `--role <name>` 加载指定专员的规则。`collab review` 仍是 `collab check` 的兼容别名。

需要返工且任务记录了会话 ID 时，续接原 worktree，随后重新审查完整 diff。若使用自定义用户配置，启动和续接时都用 `--config` 指定同一份可信文件。

```sh
agent-workshop collab resume dsh-example --prompt-file "<path-to-review-feedback>"
agent-workshop collab review dsh-example --strict-scope
```

解决审查发现的问题后，在任务 worktree 内独立运行验收命令。验收通过再预检补丁。

```sh
agent-workshop collab apply dsh-example --dry-run
```

预检通过且用户明确同意后，将补丁以未暂存状态应用到主工作区。应用成功后清理任务的临时 worktree 和分支。

```sh
agent-workshop collab apply dsh-example
agent-workshop collab cleanup dsh-example
```

## 采集 JSONL 日志

准备已初始化的记忆目录和可配对的对话 JSONL。采集器接受成对的 `user_text`、`assistant_text`，或包含 `role`、`content` 的消息记录。当前 CLI 将 `generic_jsonl` 注册为 `generic`，采用 `--agent generic_jsonl` 写法的示例需换用 `--collector generic`。

```sh
agent-workshop memory collect --collector generic --source "<path-to-dsh-log>" --root "<memory-root>" --dry-run --json
```

核对预览后移除 `--dry-run`，将对话写入 `30-daily/`。
