---
name: custom-roles-teams
description: "启用 roles 的交互对话首轮或切换任务时，用 role_session 路由专员或小队。也用于点名、退出、纠错、撤销或整理经验、审阅候选，以及编队盲审、隔离实现和持久化协作。"
---

# 自定义专员与编队

## 发现专员与编队

- 用户级定义位于 `~/.agents/{roles,teams}/`，项目级定义位于 `<repo>/.agent-workshop/{roles,teams}/`。同名定义优先使用项目级。
- 用 `role_list` 查看轻量索引，按需用 `role_load` 查阅完整契约。四层专员包括只读红线 `ROLE.md`、绑定的 `skills`、专业资料目录索引 `knowledge` 和动态经验 `LESSONS.md`。`PLAYBOOK.md` 补充作业步骤。按需查资料，禁止整库加载。核心经验由 `core_lessons_limit` 限定，默认 20 条，专题经验按关键词或标签召回。

## 常驻协作与显式退出

专员 `role.toml` 与编队 `team.toml` 均可选配 `[activation]`。默认 `mode = "explicit"` 仅点名激活。`suggest` 只显示推荐和理由，不主动询问，`auto_session` 在 1.0.5 仅试测，服务端暂停自动激活。后两种模式可用 `when` 描述适用任务，`workspaces` 限定工作区，`file_globs` 匹配项目相对路径，`priority` 调整优先级。

项目级自动激活须由用户在 Agent Workshop 全局 `config.toml` 的 `[roles].trusted_auto_activation_projects` 显式授权项目根目录绝对路径。项目不得自行授权。未授权项目的定义及引用其成员的用户编队最多只能 `suggest`。

1. Codex CLI 自 0.176.0 起默认在初始技能列表省略 `description`。用 `keywords` 设置完整领域词和别名。仅描述或文件命中时最多建议，工作区默认只限定范围，`workspace_trigger=true` 才允许单凭目录入选。可在 Studio 总览中只读试测。
2. 首轮或切换任务时仅调用一次 `role_session(action="route", auto_activate=false, client_id=..., session_handle=..., project_root=..., query=..., paths=..., tags=[...], include_context=false)`。同一任务的普通追问不重复路由。`query` 逐字使用本轮用户原话，不摘要、不改写、不补词。沿用稳定会话标识。`role_session` 和 `studio_open` 必须显式传当前项目根目录的绝对路径 `project_root`，不得用 `.` 或插件目录。`paths` 只传本轮明确相关的项目相对路径。当前对话主模型自行判断，不额外调用模型。只传一个路由标签，确需专员或编队时用 `route:role:<name>` 或 `route:team:<name>`，仅提及、明确排除、不确定、无需时分别用 `route:mention`、`route:excluded`、`route:uncertain`、`route:none`。引用、排版、通用后缀或同名词不足以推荐。显示一行 `route_summary`，仅在推荐时说明与任务相关的理由，不主动询问是否启动。失败或该调用却未调用时明确标注，不推断命中。自动激活已关闭，仅用户明确点名要求激活或主动确认后才手动激活。严禁自动执行 `team_run` 或 `collab_start`。
3. `active_sticky=true` 时沿用当前 `active_session`，不静默切换。`suppressed=true` 时不再拉起已退出的目标。兼容旧版时仅当 `activated=true` 且横幅非空，在回复第一行原样输出 `notice_banner`。其余情况只显示路由状态。
4. 只有用户明确点名、确认建议或主动切换时才调用 `role_session(action="activate", target_type="role", name=..., client_id=..., session_handle=...)`。小队用 `target_type="team"`。同一会话的普通追问沿用已加载的完整上下文，不重复调用 `route`、`activate` 或 `status`。需要核对引用时，沿用原 `client_id`、`project_root` 和 `session_handle`，用 `role_session(action="status", include_context=false, ...)`。若 `context_deferred=true`、压缩恢复后缺少指令、定义或经验更新、任务或检索条件变化时，用 `status` 配合 `include_context=true` 及相应 `query`、`tags` 刷新。引用不能代替指令。未激活时不得假定已有专员在场。
5. 仅当用户显式退出当前专员或小队时调用 `role_session(action="deactivate", ...)`，例如“退出该小队”或“停止常驻”。本次对话抑制该目标反复拉起，直到用户再次显式点名并调用 `activate`。“停止扫描后继续检查文档”、引用和否定句不触发退出，意图不清时先澄清。

定时值守 Sidecar 不走交互首轮路由，严禁借 `role_session` 自动切换常驻角色、运行 `team_run` 或写经验。

## 纠错与候选审批

- **直接记录** 只适用于用户明确纠错、目标角色唯一、三要素有据可查的情况。将适用前提 `trigger`、正确口径 `rule`、用户给出的原因 `reason` 传给 `role_learn(action="record", role_name=..., trigger=..., rule=..., reason=...)`。禁止编造 `reason`。小队内只写入被纠正的专员，目标不明先问清。重试同一条纠错时复用 `idempotency_key`。
- 写入成功后只在回复末尾附一行返回的 `notice`，如“[已记住 · doc-auditor #L012] 核对版本（回复‘撤销 #L012’可回退）”。收到口令时按原角色和编号调用 `role_learn(action="undo", role_name="doc-auditor", lesson_id="L012")`。若同号涉及多个专员，先确认归属。
- **候选审批** 适用于模糊线索、缺少原因或只有越界拦截、返工等迹象的情况。证据齐备后用 `role_evolve(action="propose", ...)` 提交 `role_name`、`trigger`、`mistake`、`rule`、`evidence`，列出候选供用户审阅。逐条获批后才用 `promote` 晋升至 `LESSONS.md` 或 `PLAYBOOK.md`，用 `discard` 清理被否决的候选。
- 两条路径均须通过 `secret_guard`。禁止记录凭证和隐私路径，禁止通过进化改写 `ROLE.md`。失败时如实说明，不发“已记住”提示。

## 经验整理与回滚

1. 用 `role_learn(action="consolidate_preview", role_name=...)` 展示保留、合并和移除项。冲突组留待核对，零命中仅作提示。
2. 获得用户明确确认后，用 `consolidate_apply` 将同次预览的 `source_hash` 和 `plan_hash` 分别作为 `expected_source_hash` 和 `expected_plan_hash` 传回。若已变化，重新预览并确认。成功后保留返回的 `snapshot_id`。
3. 按用户要求用 `role_learn(action="rollback", role_name=..., snapshot_id=...)` 恢复快照。Studio 对应操作为 `rollback_lessons`。若整理后已有更改，先提醒覆盖风险，经用户再次确认才用最新 `expected_current_hash` 和 `confirm_overwrite=true` 重试。
4. 旧版非结构化经验可用 `distill` 预览统计。经确认后再用 CLI 的 `--apply` 或 MCP 的 `apply=true` 写入。含 v1 经验块时使用上述整理流程。

## 机械安检与语义评审

`collab check` 做 本地 Git 检查，检查委派 worktree 的改动范围、diff 和 Git 策略。`team run` 做多专员语义评审，可评审文件、文档或 Git diff。

委派时可在 `agent-workshop collab start` 中用 `--role <name>` 加载专员。用 `agent-workshop collab check <task_id> --strict-scope` 通过安检后，可用 `agent-workshop team run <team_name> --from-task <task_id>` 评审该任务。应用补丁前先预检，再取得用户明确确认。

## 三种编队模式

- `panel` 默认只读。成员并行盲审同一目标，独立提交发现。直接冲突最多交叉核对一轮，`max_rounds = 1` 为硬上限。
- `race` 让多个专员在各自的隔离 worktree 中实现同一需求。各方案分别接受机械安检，经用户确认后只应用选定方案。
- `squad` 通过 `state/` 持久化共享工件。`[actions.<name>]` 声明 `owner` 或 `steps`，通过 `reads` 和 `writes` 限定台账读写范围。写入先扫描并加锁。合并或改动主工作区前须取得用户明确确认。

## CLI 与 MCP 速查

| 操作 | CLI | MCP |
| --- | --- | --- |
| 查看索引 | `agent-workshop role list` / `agent-workshop team list` | `role_list` |
| 加载专员 | `agent-workshop role load <name>` | `role_load` |
| 更新专员 | `agent-workshop role update <name> --activation-mode suggest --activation-when "审阅文档"` | Studio 应用内 `studio_role_manage(operation="update", ...)` |
| 更新编队 | `agent-workshop team update <name> --activation-mode auto_session --activation-glob "docs/**/*.md"` | Studio 应用内 `studio_team_manage(operation="update", ...)` |
| 加载编队 | `agent-workshop team load <name>` | Studio 应用内 `studio_team_manage(operation="load", ...)` |
| 路由 | `agent-workshop role route --client <client> --session <handle> --query "审阅文档" --path docs/guide.md`，`--auto-activate` 在 1.0.5 不生效 | `role_session(action="route", ...)` |
| 预览所选入口 | `agent-workshop role sync-preview --select role:user:reader --json`，按实际目标重复 `--select`。默认双端、仅新增，更新用 `--mode update` | Studio 应用内 `studio_overview_action(operation="sync_preview", target="all", selection=["role:user:reader"])` |
| 确认所选入口 | 用户核对后用 `agent-workshop role sync-apply`，沿用预览参数，加 `--expected-plan-hash HASH --confirm`。清理需单独用 `--mode cleanup` 预览，省略选择项，执行还需 `--confirm-cleanup` | Studio 应用内 `sync_apply` 沿用预览选项，附 `expected_plan_hash` 和 `confirm=true`，清理另需 `confirm_cleanup=true` |
| 旧版全量同步 | `agent-workshop role sync-shortcuts --target all` 会直接写入并清理过期入口，不能替代局部同步 | 旧版 Studio 应用内 `studio_overview_action(operation="sync_shortcuts", target="all")` |
| 常驻会话 | `agent-workshop role activate <name> [--team] --client <client> --session <handle>`，查询和退出用 `active`、`deactivate` 并保留两个标识 | `role_session` |
| 纠错、撤销、召回 | `agent-workshop role learn` / `undo` / `recall` | `role_learn` 的 `record` / `undo` / `recall` |
| 创建专员 | `agent-workshop role create <name> --scope project` | `role_create` |
| 提案和查看候选 | `agent-workshop role candidates <name>` 查看候选 | `role_evolve` 的 `propose` / `list_candidates` |
| 晋升或丢弃 | `agent-workshop role promote <name> <candidate_id>` / `agent-workshop role discard <name> <candidate_id>` | `role_evolve` 的 `promote` / `discard` |
| 整理与回滚 | `agent-workshop role consolidate <name>`，确认后加 `--apply` 和双哈希，回滚用 `--rollback` | `role_learn` 的 `consolidate_preview` / `consolidate_apply` / `rollback` |
| 压缩旧版经验 | `agent-workshop role distill <name>` | `role_evolve` 的 `distill` |
| 运行编队 | `agent-workshop team run <team_name> --target <path>` | `team_run` |

CLI 的 `agent-workshop team` 子命令与 MCP 的 `team_run` 均已就绪，可通过 `agent-workshop team --help` 查看完整参数。
