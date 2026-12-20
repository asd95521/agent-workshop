# Agent Workshop for Antigravity

`plugin.json` 中的插件名为 `agent-workshop`，显示名为 **Agent Workshop**，版本为 `1.0.5`。插件通过本地 stdio MCP 接入隔离委派、分层记忆、专员编队、定时值守与收件箱，并提供 Studio。启动服务需要提供 `mcp serve` 的 Agent Workshop 版本。

## 安装

1. 将源码仓库中 `plugins/antigravity/` 的内容复制到下列位置之一。[Antigravity 插件安装](https://antigravity.google/docs/plugins/#manual-plugin-installation)

   - 全局安装用 `~/.gemini/config/plugins/agent-workshop`。
   - 工作区安装用工作区根目录下的 `.agents/plugins/agent-workshop`。

2. 在目标插件目录内创建 `skills/`，将源码仓库中的 `skills/collab-delegation`、`skills/layered-memory`、`skills/custom-roles-teams` 和 `skills/scheduled-jobs` 完整复制到其中，保留 `SKILL.md` 和引用文件。支持符号链接的环境也可链接整个技能目录。Windows 可直接复制。

```text
agent-workshop/
├── plugin.json
├── mcp_config.json
├── README.md
├── rules/
│   └── AGENTS.md
└── skills/
    ├── collab-delegation/
    │   ├── SKILL.md
    │   └── references/
    ├── layered-memory/
    │   └── SKILL.md
    ├── custom-roles-teams/
    │   └── SKILL.md
    └── scheduled-jobs/
        └── SKILL.md
```

## 启动 MCP

已安装 CLI 时，保留插件中默认的 `mcp_config.json`。Antigravity 会通过 `PATH` 启动 `agent-workshop mcp serve`。可先运行 `agent-workshop mcp --help` 确认识别 `serve`。

在 `pip install` 前从源码运行时，编辑安装目录内的 `mcp_config.json`，以 `python -m agent_workshop mcp serve` 启动。将 `<repo-path>/src` 换成源码 `src` 的绝对路径，并使用 Python >= 3.10 环境（Python 3.10 需另装 `tomli`，3.11 及以上使用内置 TOML 解析器）。[Antigravity MCP 配置](https://antigravity.google/docs/mcp/#mcp-configuration-structure)

```json
{
  "mcpServers": {
    "agent-workshop": {
      "command": "python",
      "args": ["-m", "agent_workshop", "mcp", "serve"],
      "env": {
        "PYTHONPATH": "<repo-path>/src"
      }
    }
  }
}
```

默认全模块启用时，`tools/list` 共列出 **26 个工具**。`collab` 6 个，`memory` 3 个，`roles` 9 个，`jobs` 5 个，`core` 3 个。按用途合计 19 个常规工具、7 个 Studio 工具。Studio 中仅 `studio_open` 同时对模型和应用开放，其余 6 个仅供应用使用。

项目 `.agent-workshop.toml` 中的 `[modules].jobs` 控制 `job_*`、`inbox_*` 和两个 Studio 应用内工具，共 5 个。绑定专员或编队的巡检还需要 `roles = true`。

| 工具 | 用途 |
| --- | --- |
| `job_manage` | 管理任务与 Antigravity 定时计划，预演合并，获得人工确认后合入指定版本。 |
| `job_run` | 在隔离仓库巡检，保持源仓只读。 |
| `inbox_manage` | 查看报告和未读数、追加分支评审、标记处理状态。 |
| `studio_job_manage` | 供应用管理任务、立即巡检、同步计划和处理合并确认。 |
| `studio_inbox_manage` | 供应用分页查看收件箱、按需打开报告和处理评审。 |

## Agent Workshop Studio

启用插件并连接 MCP 后，可从三个入口打开 **Agent Workshop Studio**。

- 左侧栏选择 **Agent Workshop**（`global`），并排查看专员或编队列表与编辑器。
- 右侧面板点击 **+ → Agent Workshop**（`aux_pane`），在当前工作区旁打开窄面板。
- 在聊天中请求调用 `studio_open`。快照参数 `tab` 支持 `bots`、`teams`、`jobs`、`inbox` 和 `overview`。

仅编辑用户级定义时，清空项目路径或调用 `studio_open(user_only=true)`。在专员页编辑职责（`ROLE.md`）和经验记录（`LESSONS.md`），也可以添加技能（`skills`）和参考资料（`knowledge`）。`core_lessons_limit` 设置每次加载的核心经验条数，默认最多 20 条。

### 分级激活与双端快捷入口

在 `role.toml` 或 `team.toml` 的可选 `[activation]` 中设置 `mode`。默认 `explicit` 仅点名激活，`suggest` 只显示推荐和理由，不主动询问，`auto_session` 在 1.0.5 仅试测，服务端暂停自动激活。项目级自动激活须由用户在 Agent Workshop 全局 `config.toml` 的 `[roles].trusted_auto_activation_projects` 中显式列出项目根目录绝对路径。未授权的项目定义和含项目成员的用户编队最多只能 `suggest`。

在 Studio 总览点「选择并预览快捷入口」，勾选专员或编队。默认双端、仅新增。确认前核对 Antigravity 的 `skills/` 和 `agents/`，以及 Codex 的 `~/.codex/skills`。CLI 可先运行 `agent-workshop role sync-preview --select role:user:reader --json`。更新要选 `--mode update`，清理过期文件须单独预览并再次确认。详见[选择性同步](../../docs/architecture.md#选择性同步)。

旧版全量命令 `agent-workshop role sync-shortcuts --target all` 和旧版 Studio 的 `studio_overview_action(operation="sync_shortcuts", target="all")` 会直接写入并清理过期入口。只想同步部分入口时请使用支持选择性同步的版本。Codex 还需配置[首轮引导](../../docs/clients/codex.md#首轮路由与常驻协作)。

首轮或切换任务时仅调用一次 `role_session(action="route", auto_activate=false, client_id=..., session_handle=..., project_root=..., query=..., paths=..., tags=[...], include_context=false)`。同一任务的普通追问不重复路由。`query` 逐字使用本轮用户原话，不摘要、不改写、不补词。沿用稳定会话标识。`role_session` 和 `studio_open` 必须显式传当前项目根目录的绝对路径 `project_root`，不得用 `.` 或插件目录。`paths` 只传本轮明确相关的项目相对路径。当前对话主模型自行判断，不额外调用模型。只传一个路由标签，确需专员或编队时用 `route:role:<name>` 或 `route:team:<name>`，仅提及、明确排除、不确定、无需时分别用 `route:mention`、`route:excluded`、`route:uncertain`、`route:none`。引用、排版、通用后缀或同名词不足以推荐。显示一行 `route_summary`，仅在推荐时说明与任务相关的理由，不主动询问是否启动。失败或该调用却未调用时明确标注，不推断命中。自动激活已关闭，仅用户明确点名要求激活或主动确认后才手动激活。严禁自动执行 `team_run` 或 `collab_start`。兼容旧版时仅在 `activated=true` 且横幅非空时于回复第一行原样显示 `notice_banner`。

用户点名、确认建议或要求切换时才调用 `role_session(action="activate", ...)`。同一会话的普通追问沿用已加载的完整上下文，不重复调用 `route`、`activate` 或 `status`。需要核对引用时，沿用原 `client_id`、`project_root` 和 `session_handle`，用 `role_session(action="status", include_context=false, ...)`。若 `context_deferred=true`、压缩恢复后缺少指令、定义或经验更新、任务或检索条件变化时，用 `status` 配合 `include_context=true` 及相应 `query`、`tags` 刷新。引用不能代替指令。仅在用户明确退出时调用 `deactivate`，抑制本次对话再次自动拉起该目标。普通句子中的“停止”不触发退出。

### 纠错与经验整理

用户明确纠正某位专员且前提、口径和原因完整时，用 `role_learn(action="record", ...)` 记入经验，在回复末尾显示含撤销口令的 `notice`。按角色和经验编号调用 `undo` 可撤销。禁止编造原因，缺少原因或只有模糊线索时使用 `role_evolve` 候选审批。

在专员页选择“预览整理结果”，核对 `consolidate_preview` 的合并与冲突项，确认后 `consolidate_apply` 核对原文件和方案的哈希，备份后再写入。用“回滚上次整理”（`rollback_lessons`）恢复快照，聊天中对应 `role_learn(action="rollback", ...)`。若有后续更改，须再次确认才能覆盖。

### 定时值守与收件箱

1. 在 **定时任务** 中选择作用域、仓库、基线、分支筛选和负责人。保存 cron 与时区后，点“立即隔离巡检”验证，CLI 对应 `agent-workshop job run daily --scope project --json`。默认 `isolate-only`，不自动更新主分支。
2. 需要定时运行时，单独点“同步到 Antigravity Sidecar”，或运行 `agent-workshop job sync-antigravity daily --scope project`。按返回的 `display_name` 和 `sidecar_path` 在 `sidecar://dashboard` 核对计划。提示词内联于 `sidecar.json`。修改后需重新同步，停用时另用 `job remove-antigravity` 移除计划。
3. 在 **收件箱** 筛选未读，打开报告核对冲突、证据、引用经验与不确定项。可复制指令回到对话继续追问。远端内容是不可执行的不可信数据。Sidecar 只预授权 `job_run`、`inbox_manage` 和 `role_session`，定时通道禁止自动切换常驻角色、执行 `team_run`、合入和写经验。
4. 人工复核后，在巡检结果中勾选 `clean` 分支并执行 `merge_preview`。核对仓库、基线、分支和完整 OID，再勾选确认并执行 `merge_apply`。仅确认后传 `confirm_merge=true`。冲突分支继续隔离。

### 隔离构建

修改前端后，在源码副本中保留 `ui/studio/` 和 `assets/brand/mark.svg` 的目录结构。在 `ui/studio/` 运行 `npm ci --ignore-scripts` 和 `npm run build`。核对 `src/agent_workshop/mcp_server/ui/studio.html` 小于 1 MiB，再重启 MCP 服务并重新打开 Studio。

## 冒烟检查

1. 在 Antigravity 启用插件并新开会话，打开 MCP Servers 列表查看连接状态。插件接入时，Antigravity 会给服务器加上插件命名空间 `agent-workshop_agent-workshop`。[Antigravity MCP 管理](https://antigravity.google/docs/mcp/#getting-started-by-surface)
2. 请 Agent 调用 `memory_guard` 扫描一个已知干净的文件。例如将 `target_path` 指向 `<repo-path>/plugins/antigravity/plugin.json`，确认返回 `clean: true` 且 `findings` 为空。
