---
name: layered-memory
description: "适用于跨会话或跨 Agent 恢复上下文、维护分层记忆，以及同步前检查目录结构、链接和凭证。"
---

# 分层记忆

## 按需读取

1. 先读入口文件 `00-index.md`，确认目录结构和导航方式。
2. 读 `10-preferences.md` 中与任务相关的偏好和工程规则，再用 `20-projects.md` 的项目名称与关键词定位卡片。
3. 只打开 `50-projects/*.md` 中最相关的 1–2 张卡片，查找项目状态、代码入口和验证命令。
4. 遇到需要追溯的具体问题，再按日期查阅 `30-daily/` 和 `40-weekly/` 中相关的日志。

始终以当前工作区文件、Git 状态和真实测试输出为准。逐项核实卡片引用的路径、分支与结论，再据此行动。禁止将整个记忆库或整段历史归档载入上下文。

## 写入规则

- 只保留长期偏好、经核实的阶段结论和可复用的验证步骤。更新已有条目，避免重复记忆。
- 保持项目卡片简洁，记录核实日期、仓库相对路径和验证命令。在 `20-projects.md` 为每张卡片保留一行关键词与状态。
- 日志归档前去重、提炼并脱敏。写入后检查相对链接、标题和文件大小。

## 安全红线

- 禁止保存 API Key、Token、密码、私钥或凭证文件。公开分享前移除私有路径和内部标识。
- 写入记忆库或同步前，用 Secret Guard 扫描待写入或传输的内容。CLI 须返回退出码 `0`，MCP 调用须无错误，两种入口均须确认 `clean=true`。扫描命中、出错或结果缺失时停止，处理后复扫。
- 同步只处理白名单内的文件，采用增量复制。默认禁止删除，保留目标端已有条目。

## CLI 与 MCP 速查

用 `agent-workshop memory --help` 查看当前版本注册的子命令。

| CLI 命令 | 用途 | MCP 工具 |
| --- | --- | --- |
| `agent-workshop memory init` | 生成中英文模板与目录，可预览计划并创建入口链接 | — |
| `agent-workshop memory route` | 按项目路径或查询词返回入口摘录和排序后的少量卡片 | `memory_route` |
| `agent-workshop memory lint` | 检查目录结构、断链、路径越界和文件大小，可启用严格模式 | `memory_lint` |
| `agent-workshop memory guard` | 扫描指定文件或目录中的凭证与敏感内容 | `memory_guard` |
| `agent-workshop memory collect` | 去重并脱敏会话日志，归档到 `30-daily/` | — |
| `agent-workshop memory sync` | 以白名单同步并校验记忆文件，默认禁止删除 | — |

```bash
agent-workshop memory guard ./memory-store --json
```
