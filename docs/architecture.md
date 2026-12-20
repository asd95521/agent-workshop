# Agent Workshop 架构与接口

命令行和 MCP 服务调用同一组 Python 函数，共用配置、文件锁和路径检查。各模块的操作说明见[隔离委派](../skills/collab-delegation/SKILL.md)、[分层记忆](../skills/layered-memory/SKILL.md)、[专员编队](../skills/custom-roles-teams/SKILL.md)和[定时巡检](../skills/scheduled-jobs/SKILL.md)。

[CLI 入口](../src/agent_workshop/cli.py) · [插件配置](../plugins/antigravity/mcp_config.json)

## 分层配置与模块开关

核心运行环境为 Python ≥ 3.10 和系统 Git。Python 3.11 起用标准库 `tomllib` 解析 TOML，3.10 用 `tomli`。配置从低到高依次为默认值、用户配置、项目 `.agent-workshop.toml`、环境变量和显式参数。`--config` 或 `AGENT_WORKSHOP_CONFIG` 指定的文件位于用户配置层。[依赖声明](../pyproject.toml) · [配置加载器](../src/agent_workshop/core/config.py)

```toml
[modules]
collab = true
memory = true
roles = true
jobs = true
```

四个开关默认全开，分别控制 `collab`、`memory`、`role` / `team` 和 `job` / `inbox` 命令。项目 `.agent-workshop.toml` 的 `[modules]` 只采纳 `false`，不能重新启用用户已关闭的模块。环境变量 `AGENT_WORKSHOP_MODULE_COLLAB`、`AGENT_WORKSHOP_MODULE_MEMORY`、`AGENT_WORKSHOP_MODULE_ROLES`、`AGENT_WORKSHOP_MODULE_JOBS` 可覆盖项目设置。

项目配置禁止声明 `collab.backends`、`collab.extra_args`、`secret_guard.ignore_paths` 和 `roles.trusted_auto_activation_projects`，这些字段应写入可信用户配置。项目的 `secret_guard.extra_patterns` 和 `extra_blocked_filenames` 追加到用户规则并去重。TOML 中的相对 `state_dir` 以声明它的文件所在目录为基准，环境变量和 CLI 中的相对路径以当前工作目录为基准。

模块关闭后，对应 CLI 命令会报错，顶层 `agent-workshop guard` 仍可独立扫描。MCP 的 `tools/list` 按宿主项目筛选工具。非 Studio 工具调用按 `project_root`、`repo`、`memory_root`、`target_path` 的顺序确定目标目录（文件取父目录），缺省用当前工作目录。目标配置禁用的工具会被拒绝。`collab start --role`、`race` 和 `team run --from-task` 均需同时启用 `collab` 和 `roles`。[开关校验](../src/agent_workshop/core/config.py) · [工具筛选](../src/agent_workshop/mcp_server/schemas.py) · [调用校验](../src/agent_workshop/mcp_server/server.py)

## 隔离委派与本地检查

1. **派发。** `collab start` 只接受 `workspace-write` 和 `read-only`，并检查适配器是否支持该模式。在有提交的 Git 仓库中，写任务默认从 `--base-ref`（默认 `HEAD`）创建 `collab/<task_id>` 分支和 worktree。主工作区的未提交修改不随任务带入。只读任务在指定目录直接执行。非 Git 目录或尚无提交的仓库默认只允许只读任务，写请求须显式加 `--allow-in-place`。
2. **检查改动。** `collab check` 为 worktree 创建临时 `GIT_INDEX_FILE`，用 `git read-tree <base_commit>` 初始化，再用 `git add -A` 捕获工作树最终内容。相对同一基线执行 `git diff --cached`，用 `--name-only -z` 取路径、`--stat` 取统计、`--binary` 取补丁字节。范围含已跟踪文件的修改和删除、未被 Git 忽略的 untracked 文件及二进制改动，真实暂存区保持独立。
3. **判定。** 指定非空 `--allow-path` 后，变更路径未命中白名单即记为 `[SCOPE VIOLATION]`。从 `git rev-list --oneline <base_commit>..HEAD` 发现额外提交即记为 `[POLICY VIOLATION]`。CLI 默认报告结果，`--strict-scope` 遇到任一种违规返回 `2`。`--stat-only` 省略补丁正文。直接只读或原地任务只提供可用的 Git 状态和统计，完整补丁检查仅适用于 worktree。
4. **应用与清理。** `collab apply` 重新捕获补丁，默认拒绝越界（CLI 返回 `1`），只有显式 `--force-out-of-scope` 才覆盖范围限制。额外提交本身只产生警告，所以调用方应在严格检查失败时停下。非空补丁保存为 `final.patch`，先经 `git apply --check`。CLI 加 `--dry-run` 止于预检，获批后执行 `git apply` 仅写主工作区，不自动暂存、提交或推送。`collab cleanup` 默认保留任务元数据，并保护未应用的改动。

`AGENT_WORKSHOP_STATE_DIR` 可指定运行状态根目录，`tasks/<task_id>/meta.json` 记录基线、白名单和运行历史，`runs/` 位于各任务目录下。`check`、`apply` 和 `cleanup` 会核验 worktree 的 `.git` 文件和所属仓库。默认清理时还会比对已记录的 `applied_patch_sha256`，拒绝丢弃应用后又变动的补丁。[委派引擎](../src/agent_workshop/collab/engine.py) · [Git 操作](../src/agent_workshop/core/git_ops.py)

`--backend` 支持 5 个内置 worker 适配器，分别是 `antigravity`（`agy`）、`codex`、`dsh`、`gemini` 和 `generic`。运行时由后端落实沙箱，路径白名单在 diff 阶段核验。[策略](../src/agent_workshop/collab/policy.py) · [适配器注册表](../src/agent_workshop/collab/adapters/__init__.py)

### Linux 和 Windows 的差异

| 边界 | 实现 |
| --- | --- |
| 编码 | 配置、元数据和文本协议显式使用 UTF-8。Git 文本输出按 UTF-8 解码，解码错误用替换字符表示。补丁按原始字节保存和应用。 |
| 路径 | 仓库相对路径与白名单统一为 POSIX `/`。拒绝绝对路径、盘符、UNC、NUL 及 `..` 分量。需要约束实际目标时，`ensure_within_root` 在解析路径后检查根边界。 |
| 并发写入 | `FileLock` 结合按路径的进程内线程锁与跨进程文件锁。Windows 使用 `msvcrt.locking`，Unix 使用 `fcntl.flock`。原子文本写入使用同目录临时文件、`fsync` 和 `os.replace`。 |
| Linux 进程和通知 | 执行任务时启动独立的进程组。超时时按组终止。桌面通知使用 `notify-send`，无法发送时仍可查看收件箱。用户配置及运行目录见 [Linux 安装说明](getting-started/zh-CN.md#linux)。 |
| Windows 启动与清理 | 启动 worker 前通过 `shutil.which` 解析可执行文件，包括 PATH 上的 `.cmd` 入口。清理 worktree 时对 `git worktree remove --force` 默认最多尝试 3 次，仍失败再尝试移除目录，随后执行 `worktree prune` 和任务分支清理，返回未处理成功的警告。 |

实现见 [路径归一化](../src/agent_workshop/core/paths.py)、[FileLock 与原子写入](../src/agent_workshop/core/locking.py)、[worker 启动](../src/agent_workshop/collab/engine.py)及 [worktree 清理](../src/agent_workshop/core/git_ops.py)。

## 分层记忆与受控同步

`memory init --root <dir> --lang en` 建立以下四层，也支持 `--lang zh`。CLI 可用 `--root`、配置 `[memory]` 的 `root` 或 `AGENT_WORKSHOP_MEMORY_ROOT` 指定记忆目录。[初始化](../src/agent_workshop/memory/init_cmd.py) · [路由](../src/agent_workshop/memory/router.py)

| 层 | 文件与使用方式 |
| --- | --- |
| 1 · 入口 | `00-index.md` 说明阅读顺序。`route` 返回前 25 个非空行作为入口摘录。 |
| 2 · 偏好与总览 | `10-preferences.md` 记录跨项目约定，`20-projects.md` 提供项目、关键词与卡片的映射。路由结果给出两个文件的路径。 |
| 3 · 项目卡片 | `50-projects/*.md` 按项目名或查询词打分。返回命中卡片的路径、标题、摘要和分数，默认最多 2 张，`--max-cards` 限在 1–5 之间。 |
| 4 · 时间线 | `30-daily/` 保存按日采集的对话，`40-weekly/` 留作周度归档。历史正文按需查阅。 |

- **结构校验。** `memory lint` 校验必需入口、H1 标题、Markdown 和 wiki 链接，报告断链及越出记忆根目录的引用。默认入口至多 80 行、项目卡片至多 250 行、单个 Markdown 文件至多 65536 字节，对应 `max_index_lines`、`max_card_lines`、`max_file_bytes`。`--strict` 还检查三个子目录，发现问题返回 `2`。[lint 实现](../src/agent_workshop/memory/lint.py)
- **采集与去重。** `LogCollector` 定义 `discover_files` 和 `parse_file`，已注册 `codex`、`claude`、`generic`。采集器配对用户与助手消息，剥离已知的成对系统包装。按来源、会话及清理后的对话内容生成哈希标记，对同一日文件加锁去重。默认 `--mode redact` 先脱敏再扫描完整条目，`--mode block` 跳过有命中的条目。结果给出新增、重复及阻断计数。[采集接口](../src/agent_workshop/memory/collectors/base.py) · [写入流程](../src/agent_workshop/memory/collectors/__init__.py)
- **敏感信息检查。** `secret_guard` 检查凭证文件名、文本密钥模式和自定义正则。命中或扫描出错都会令报告 `clean=false`。文件开头 8 KiB 内含 NUL 时只检查文件名。其余文件按 64 KiB 分块，以 UTF-8 增量解码，跨块的行会拼完整后再匹配。超长单行和大量检查结果仍会占用额外内存。报告给出位置、规则及错误，不回显命中的正文。[扫描器](../src/agent_workshop/core/secret_guard.py)
- **增量同步。** `memory sync` 要求源与目标互不包含，并从 `--sources-conf` 或可重复的 `--allow-path` 取得非空白名单。先暂存普通文件快照，扫描路径和快照内容，任一被拦即终止本批复制。通过后在目标 `.sync.lock` 下按 SHA-256 跳过未变文件，逐文件原子替换，最后写入 `.sync-manifest.json`。`--verify-only` 按清单核验目标。默认保留目标多余文件，显式 `--allow-delete` 才删除。[同步实现](../src/agent_workshop/memory/sync.py)

## 专员、评审规则和编队

个人专员和编队放在 `~/.agents/{roles,teams}/`，项目定义在 `<repo>/.agent-workshop/{roles,teams}/`，同名时优先项目定义。`role list` 和 `team list` 仅读取 `role.toml` 或 `team.toml` 元数据，不加载 Markdown 正文。`role load` 读取 `ROLE.md`、`PLAYBOOK.md`、`LESSONS.md`，`team load` 读取编队定义和 `TEAM.md`。会话只在需要时读取成员的完整说明。[定义注册表](../src/agent_workshop/roles/registry.py)

### 专员文件与会话

| 层 | 配置与加载方式 |
| --- | --- |
| 工作范围 | `ROLE.md` 写明专员负责什么、哪些事不能做。整理经验时不会改这个文件。`PLAYBOOK.md` 记录操作步骤。 |
| 绑定技能 | `role.toml` 的 `skills` 默认为空列表，按名称复用已有技能。 |
| 资料索引 | `[[knowledge]]` 声明 `name`、`path`、`summary` 和可选的相对 `index_file`。项目目录使用项目内相对路径，用户级允许本机绝对路径。拒绝网络路径、链接和路径越界。上下文只带索引，隐藏本机绝对路径。 |
| 动态经验 | `LESSONS.md` 可混排手写内容与 v1 经验块。`build_role_context()` 按预算优先保留核心经验，`core_lessons_limit` 默认 20 条。专题经验按 `query`、`tags` 召回。 |

服务对 `client_id`、规范化项目根路径和 `session_handle` 的组合取哈希，按客户端、项目和对话隔离会话。持久状态只保存身份、目标与成员引用及时间戳。同一会话的普通追问直接沿用已加载的上下文。跨会话恢复、压缩恢复或显式切换、退出前需要核实时，沿用原标识。`status(include_context=false)` 校验并读取原子写入的引用，通常不等写锁，不加载定义，成员列表反映激活时的快照。Windows 上若恰逢文件替换导致路径或读取异常，将重新核验路径并按常规加锁读取，核验失败即停止。默认的 `status(include_context=true)` 重新读取原作用域内的定义和最新经验。

同一会话的普通追问沿用已加载的完整上下文，不重复调用 `route`、`activate` 或 `status`。需要核对引用时，沿用原 `client_id`、`project_root` 和 `session_handle`，用 `role_session(action="status", include_context=false, ...)`。若 `context_deferred=true`、压缩恢复后缺少指令、定义或经验更新、任务或检索条件变化时，用 `status` 配合 `include_context=true` 及相应 `query`、`tags` 刷新。引用不能代替指令。项目、用户根或会话标识变化时禁止跨范围复用。若引用失效或重新加载失败，停止沿用旧指令。服务不会主动推送外部文件改动。需要最新内容时显式刷新。

### 推荐与手动激活

`role.toml` 和 `team.toml` 共用可选的 `[activation]`。默认 `explicit` 只响应点名，不参与自动匹配。`suggest` 只显示推荐和理由，不主动询问，`auto_session` 在 1.0.5 仅试测，服务端暂停自动激活。`match_activation` 先解析同名覆盖，再按 `workspaces` 限定工作区，结合相对路径的 `file_globs` 命中、`priority` 和 `when` 与查询的匹配情况排序。客户端读取返回的 `effective_mode`，有歧义时按 `suggest` 处理。

用户配置中的 `[roles].trusted_auto_activation_projects` 对应代码里的 [`RolesConfig.trusted_auto_activation_projects`](../src/agent_workshop/core/config.py)，默认为空。1.0.5 只在试测规则时用到这份列表，添加项目也不会开启自动激活。需要测试旧规则时，在用户的 `config.toml` 里填项目根目录的绝对路径。插件会先规范路径，再逐一比对。不在列表里的项目专员、项目编队和引用这些成员的用户编队，最多只能得到 `suggest`。

#### 主模型判断与本地规则

每项新任务开始时，当前对话的主模型判断用户意图。客户端在一次 MCP 请求里分别传入用户原话和意图标签。这样就不会因为摘要多了“核对”一词而匹配到不相关的专员。服务端不读取聊天记录，无法独立验证客户端是否逐字转发，也不调用分类模型。原文作为工具参数仍可能进入客户端自身的工具日志。

在 `route` 的既有 `tags` 参数中保留一个 `route:` 前缀的标签。它不参与经验检索。其余操作沿用原标签语义。CLI 等价参数为 `--tag route:none` 等。

|主模型传入的标签|路由结果|
|---|---|
|`route:none`、`route:mention`、`route:excluded`、`route:uncertain`|分别记录无需、仅提及、明确排除、意图不明。即使本地有候选也不推荐。|
|`route:role:<name>` 或 `route:team:<name>`|主模型判断确有必要且能辨认目标时使用。若原话点名、标签一致、目标在当前工作区可见，允许推荐 `explicit` 目标，无需文件或关键词命中。其余情况要求原话非空、类型和名称命中本地前五、有工作区以外的证据且无并列歧义。未通过不递补。|
|无路由标签|兼容旧客户端的完整规则诊断，历史标为仅规则试配。不能将此结果当作主模型已推荐。|

点名校验只比对标签指定的完整名称，支持空格、连字符、下划线和大小写变体。空格分隔的名称至少有三段且首段至少三个字符并完全匹配时，后续长度至少五个字符的词允许多写或漏写一个字母。仍保留 `workspaces` 限制和项目同名覆盖。点名不改变规则排名，历史中的规则首选可以为空。

例如“把 OpenAPI 设为斜体”是排版，传 `route:mention`。“核对 OpenAPI 字段的默认值”涉及专业判断，已知本机存在对应专员时可传 `route:role:api-reviewer`。标签仅用于推荐，不能授权激活。已有常驻时继续沿用，已退出时不重复推荐该目标。带标签的回执省略排名、命中词、路径和专员正文，使用 `status` 单独恢复手动常驻上下文。

#### Studio 试测与历史

客户端根据规则发起 MCP 调用。Codex 入口为用户级 `~/.codex/AGENTS.md`，Antigravity 可在 `~/.gemini/config/GEMINI.md` 和插件规则中配置。没有后台轮询对话。只有实际调用才有服务回执，客户端应区分未调用、调用失败、无候选、仅建议、已退出和沿用。Studio 的“总览 → 路由试测”单独调用 `studio_overview_action(operation="route_preview")`，只计算当前范围内已保存规则的前五名，不读取或创建常驻会话。

“总览 → 路由历史 → 查看记录”按需调用 Studio 专用的 `studio_overview_action(operation="route_history")`。只读当前项目和用户定义目录下的记录，不能跨项目汇总。普通对话不加载历史。CLI 与 MCP 的成功路由在 `state_dir/routing/` 下按项目与用户目录摘要分文件保存最近 100 条，写入使用文件锁和原子替换。记录包含时间、客户端类别、会话短摘要、规则首选及信号类别、判断结果和推荐或沿用对象，不保存原话、匹配词、路径或会话原始标识。记录能证明服务处理过调用，不能证明用户看到或采用了建议。历史写入失败时回执提示“历史未写入”，保留损坏的原文件。未调用、调用失败、试测以及手动会话管理均不计为一次路由。

```toml
[activation]
mode = "suggest"
when = "审查接口文档与字段默认值"
keywords = ["Doc_Index", "OpenAPI", "GraphQL", "Markdown", "AsyncAPI"]
file_globs = ["*.spec", "*.schema", "*.dat", "*.proto"]
priority = 10
```

- `keywords` 每项为独立的领域词或别名（2–80 字，最多 64 项）。完整匹配英文标识符，忽略大小写及标识符内部的连字符和下划线。中文关键词按完整短语匹配。多项命中按规范化后的不同词数计分。
- `when` 兼容旧描述，只匹配完整英文词和至少三个字的连续中文片段。仅命中描述或文件时最多建议。原有配置不会自动补写关键词。CLI 可重复传 `--activation-keyword`，也可在 Studio 编辑。
- `workspaces` 默认只限制作用范围。显式指定 `workspace_trigger = true` 才允许目录本身构成信号，且必须提供工作区。CLI 选项为 `--activation-workspace-trigger` 和 `--no-activation-workspace-trigger`。
- 排序依次比较关键词命中数、是否命中文件、描述命中数、工作区命中和优先级。同分时检查完整同分集合。仅当一个编队与其自身成员并列时保留编队优先。其余并列最多建议，首选退出或降级后不自动递补。
- `matched_keywords`、`matched_terms` 和 `matched_files` 给出证据。`eligible_before_pause` 仅表示候选通过强信号、模式、信任和歧义检查，实际常驻还受当前会话和退出记录限制。服务端暂停开关不能由客户端、项目或用户配置开启。旧请求也不能通过路由写入新会话。
- 每个会话按类型、名称和作用域保存退出记录，兼容旧版单对象标记。用户手动重新激活时只清除对应记录。建议有变化时保留已有常驻，并在 `route_summary` 中提示。摘要不含问题原文、文件路径和专员提示词。

CLI 与 MCP 共用 [`route_session`](../src/agent_workshop/roles/session.py)。首轮或切换任务时仅调用一次 `role_session(action="route", auto_activate=false, client_id=..., session_handle=..., project_root=..., query=..., paths=..., tags=[...], include_context=false)`。同一任务的普通追问不重复路由。`query` 逐字使用本轮用户原话，不摘要、不改写、不补词。沿用稳定会话标识。`role_session` 和 `studio_open` 必须显式传当前项目根目录的绝对路径 `project_root`，不得用 `.` 或插件目录。`paths` 只传本轮明确相关的项目相对路径。当前对话主模型自行判断，不额外调用模型。只传一个路由标签，确需专员或编队时用 `route:role:<name>` 或 `route:team:<name>`，仅提及、明确排除、不确定、无需时分别用 `route:mention`、`route:excluded`、`route:uncertain`、`route:none`。引用、排版、通用后缀或同名词不足以推荐。显示一行 `route_summary`，仅在推荐时说明与任务相关的理由，不主动询问是否启动。失败或该调用却未调用时明确标注，不推断命中。自动激活已关闭，仅用户明确点名要求激活或主动确认后才手动激活。严禁自动执行 `team_run` 或 `collab_start`。

1. 已有会话返回 `active_sticky=true` 和最新 `active_session`。即使推荐改变，也不静默覆盖。
2. 用户显式退出时调用 `deactivate`，普通句子中的“停止”不触发退出。当前对话再次推荐同一类型、名称和作用域的目标时返回 `suppressed=true`，不自动拉起。用户再次点名后用 `activate` 恢复。
3. `include_context` 只用于 `route` 和 `status`。手动激活使用 `activate`，传入 `target_type` 和 `name`，省略 `include_context` 与 `auto_activate`。1.0.5 在服务端暂停自动激活。`role_session` 的 `route` 操作返回 `activated=false` 和空 `notice_banner`。`activate` 仅用于点名、确认或主动切换。路由禁止自动执行 `team_run` 或 `collab_start`。
4. MCP `activate` 校验完整上下文后，按未压缩的完整回执（中文原文、两空格缩进）的 UTF-8 字节数判断。恰好 8,192 字节时仍返回全文，超过时，则只返回会话引用、`context_deferred=true` 和读取提示。需要完整公约与成员指令时直接用相同标识与原 `query`、`tags` 调用 `status(include_context=true)`。无需重新激活。

### 双端快捷入口

Studio 的「同步双端入口」和总览中的「选择并预览快捷入口」打开同一窗口。默认选择双端、仅新增，初始没有勾选项。按作用域、类型或名称筛选后勾选目标，点「预览变更」，核对逐端文件和差异，再单独确认。更改选择后需重新预览。筛选会保留其他已选项，请核对已选计数。选择编队不会隐式选中成员。

#### 选择性同步

CLI 示例假设用户级专员 `reader` 与项目级编队 `panel` 均已创建。重复 `--select` 增加目标。先预览，将结果中的 `plan_hash` 填入执行命令。更新和清理需要各自的预览，指纹不能互换。

```sh
agent-workshop role sync-preview --target all --select role:user:reader --select team:project:panel --json
agent-workshop role sync-apply --target all --select role:user:reader --select team:project:panel --expected-plan-hash "REPLACE_WITH_PLAN_HASH" --confirm --json
```

| 操作模式 | 范围和确认 |
| --- | --- |
| `add` | 默认模式。只新增选中目标缺少的入口，已有文件全部保留 |
| `update` | 新增缺项并更新选中目标中归属及摘要可核验、内容有变化的入口。与 `add` 一样不扫描或清理过期文件 |
| `cleanup` | 单独核对所选客户端的完整定义，禁止同时传选择项。仅删除已失效的托管入口文件。执行时须同时给出 `--confirm` 和 `--confirm-cleanup` |

- CLI 目标默认 `all`。`--target codex` 或 `--target antigravity` 只处理一端。`--user-only` 只处理用户级。CLI 可用 `--plugin-dir` 与 `--codex-skills-dir` 指定安装位置。双端默认目录缺一端会标记 `skipped`，显式选择的客户端或指定目录缺失则报错。
- Studio 复用 `studio_overview_action` 的 `sync_preview` 和 `sync_apply`，显式传 `target`、`mode` 和 `selection`。省略 `target` 时沿用 Antigravity。应用操作使用服务端配置的目标目录，不接受自定义写路径。确认时传回原输入、`expected_plan_hash` 和 `confirm=true`。清理还需 `confirm_cleanup=true`。旧服务不支持时请使用同版本 CLI，不会自动改用全量写入。
- 预览不写文件或创建目标目录。先核对全部用户和当前项目定义的重名、归属与长名称，再筛选。只展示相对路径、变动区域和增删行数（不计摘要行），不输出本机文件正文。手改、无摘要、非托管、目录已有其他内容或归属不符时保留。命名冲突须先处理，不能仅通过取消勾选另一方来绕过。
- 指纹覆盖项目、定义根、客户端位置、已选目标、操作模式、模板渲染结果、目标文件原始字节或缺失状态及操作清单。确认后在共用同步锁内重建计划，`stale` 表示没有执行原计划。每次写入前再次检查路径、归属和内容。外部程序仍可能在最后检查和替换之间修改文件。
- 文件逐个原子替换，跨客户端不保证事务性。执行遇错时停止，检查 `written`、`removed`、`failed` 和 `not_run` 记录，再重新预览剩余变更。发生错误或结果不明时，先核对两端实际状态。

#### 兼容的全量同步

`agent-workshop role sync-shortcuts` 会执行全量写入和过期清理，默认选择 `all`。旧版 Studio 应用内的 `studio_overview_action(operation="sync_shortcuts", target="all")` 显式选择双端，省略 `target` 时默认 `antigravity`。两者共用[同步器](../src/agent_workshop/mcp_server/studio.py)，在同一把锁内从可见定义生成入口，按用户或项目归属更新。双端结果按 `clients` 分列，默认位置缺少一端时可跳过该端（`skipped`），部分写入失败时检查 `partial_failure` 和各端错误。

- [Antigravity](clients/antigravity.md) 在插件的 `skills/` 与 `agents/` 生成技能和 Agent 入口，由插件规则引导首轮路由。
- [Codex](clients/codex.md#首轮路由与常驻协作) 在 `~/.codex/skills` 生成托管技能，跳过 `.system`、手写技能和 `sha256` 校验不符的文件。由 `custom-roles-teams` 技能或用户级规则引导首轮路由。

双端在覆盖和清理前都检查文件归属、入口名称和原始字节的 SHA-256。摘要仅用于发现变更。重复同步会保留内容相同的文件及其修改时间。旧版无摘要入口、手改文件和归属不明的文件均保留。需要重新生成时，先核对差异并备份，确认后将原文件移出入口目录，再同步。

`written_files` 只统计实际写入。各端 `synced_roles` 和 `synced_teams` 包含内容一致的完整入口，Antigravity 必须同时具备两个文件。双端汇总按名称去重，判断某一端是否就绪请看 `clients`。Codex 和双端报告将有归属但缺少有效摘要的入口列入 `skipped_modified`，Antigravity 单端沿用 `skipped_unmanaged`。

### 批量路由回归

在 Studio **总览 → 批量路由回归** 逐条加入脱敏用例，或追加本地 JSON。选择当前可见的专员或编队，编辑临时规则并点「加入对比」。点「运行回归」后逐条展开，分别核对规则首选、匹配依据和给定意图下的决策。JSON 编辑区可删改用例和草稿。草稿仅保留在当前页面内存，切换项目会隔离。输入检查通过后可显式导出用例与草稿，宿主不支持下载时可手工复制 JSON。

CLI 使用 `agent-workshop role route-regression --input cases.json --json`，`--input -` 从标准输入读取。`--user-only` 仅使用用户级定义。Studio 通过 `studio_overview_action(operation="route_regression", cases=..., overrides=...)` 提交内容，不接收文件名、会话标识或写入选项。关闭 roles 模块后不可用。

假设已创建用户级专员 `reader`，当前规则匹配 `OpenAPI`。下面的临时改动只替换关键词。比较前后结果时请核对已有描述和文件命中。

```json
{
  "cases": [
    {"id":"review","query":"核对 OpenAPI 变更","paths":["api/spec.yaml"],"intent":"route:role:reader","expected":{"first":"role:user:reader","decision":"recommend","target":"role:user:reader"}},
    {"id":"format","query":"把 OpenAPI 设为斜体","intent":"route:mention","expected":{"decision":"mention","target":null}},
    {"id":"exit","query":"核对 OpenAPI 变更","intent":"route:role:reader","suppressed":["role:user:reader"],"expected":{"decision":"suppressed"}},
    {"id":"explore","query":"核对接口变更"}
  ],
  "overrides": [
    {"target":"role:user:reader","activation":{"mode":"suggest","keywords":["OpenAPI","接口变更"]}}
  ]
}
```

- 每批 1–100 条、总计 256 KiB，每条最多 8 KiB、32 个项目相对路径。`id` 必须唯一，`query` 必填。`intent` 只接受一个 `route:…` 标签。省略时仅试测规则，结果为 `rules_only`。手工模拟 `sticky` 或 `suppressed` 时要提供意图。常驻优先，退出按类型、作用域和名称精确匹配。
- 目标写作 `role:user:reader` 或 `team:project:panel`。`expected.first` 比较首选，`candidate` 检查是否在前五，`decision` 检查决策，`target` 检查实际推荐或常驻目标。`null` 表示明确期望为空。没有期望的用例不计分，`passed` 为 `null`。`changes` 区分排名、依据、决策和目标变化。未进前五不显示具体名次。
- 同批只读取一次可见清单。对照相同工作区和信任配置下的 `saved_revision` 与 `draft_revision`。`overrides` 最多 32 条，每个可见目标仅一条，仅覆盖指定的 `activation` 字段。切至 `explicit` 时清空条件。不要在样例中写入真实问题、敏感信息或本机绝对路径。
- 试测共用当前版本的排序和决策，不调用模型、不读取真实会话、不写历史、不激活或派发。结果不能衡量主模型选择意图标签的能力。原单次 `route_preview` 的 `recommended` 保留规则首选含义。

### 按需检查专员与编队

在 Studio **总览** 点「检查专员健康」，或运行 `agent-workshop role health --json`。CLI 默认检查双端，支持 `--target codex|antigravity|all`、`--user-only`、`--plugin-dir` 和 `--codex-skills-dir`。Studio 使用 `studio_overview_action(operation="role_health", target="all")`，沿用服务端配置的目录，省略目标时只查 Antigravity。关闭 roles 模块时不可用。

- 按作用域和名称检查清单、必要正文和经验格式。项目和用户同名时分别列出，标注覆盖关系。编队按项目优先解析成员，损坏的项目清单会阻止同名成员加载。可单独核对用户级定义。
- 绑定技能优先按合法目录名查 `SKILL.md`。若没有直接匹配，在已核验的技能根目录下只查一级子目录。每个根目录最多检查 512 项，每份文件仅读取最多 8 KiB 的前置元数据，识别顶层单行 `name`。不执行 YAML、不返回正文或本机路径。唯一匹配时标 `matched_by=frontmatter`，重名报告 `collision`。目录索引只在本次检查期间复用。检查范围包括目标客户端技能目录、用户定义根下的 `skills/` 和当前项目的 `.agents/skills/`。未找到仅指已检查的目录。没有可核验的目录时标「未验证」。
- 共享技能库可在用户配置 `[roles]` 下用 `skill_link_target` 指定一个本机物理目录的绝对路径。仅当用户 `skills` 目录的直接链接或 Windows 联接点与配置完全匹配，才只读检查该物理目录。项目配置不能授权，缺省拒绝链接。网络路径、多层跳转和目录内的链接仍受保护，不改变写入、同步或自动激活权限。
- 资料按声明顺序编号。目录和索引分开检查。仅对已声明的普通索引文件尝试只读打开，不读正文。目录缺失时不探测其下的索引。按项报告越界、网络、链接、类型和权限问题。诊断不回显本机路径、异常原文或资料内容。
- 双端入口复用同步器的命名、归属和摘要检查，分别报告缺失、手改、旧版无摘要和与当前定义不符。文件可用不能证明宿主已识别，宿主状态保持「未验证」。上下文另行预览，检查不会调用技能、启动会话、记录历史、写文件或触发同步。

### 上下文预览

在专员或编队详情展开「上下文预览」，填写可选提问、专题标签和预算，点「生成预览」。也可用 CLI 读取已保存的定义。下面示例假设存在用户级专员 `reader` 和编队 `review`。

```sh
agent-workshop role preview reader --scope user --query "检查单位" --tag units --char-budget 16000 --topic-limit 10 --json
agent-workshop team preview review --scope user --user-only --json
```

Studio 沿用 `studio_role_manage` 和 `studio_team_manage`，操作为 `context_preview`，必须给出 `name` 和 `scope`。两端都支持 `query`、`tags`、`topic_limit`、`char_budget`。编队公约单独计数，成员按项目优先逐位解析，显示实际作用域。只查看用户级定义时加 `--user-only`。预览不会启动会话、读取手册、执行技能、派发任务或更新命中和路由历史。

- 每位专员默认使用 16,000 个字符、最多 10 条专题经验。先放职责、作业方法、技能名与知识索引。经验预算优先保留完整核心条目，其次是手写内容，再是匹配的专题条目。核心或专题条目只有完整进入正文才报告编号。
- `sections` 按实际组装结果记录完整、部分或未进入。区间 `[start, end)` 从零开始，按原始正文字符计算，不计入右端点。未进入项没有区间，按原因区分预算、条数上限、未命中、停用或空内容。片段在完整扫描后脱敏，最多显示 200 个字符。展示省略与预算裁切分开标记。
- `transport.context_bytes` 仅计公约和成员上下文的格式化 JSON（UTF-8、两空格缩进）。完整激活回执还包含会话等字段。预览不会伪造会话，实际传输保持「未验证」。传输延迟不改变组装结果，无法补回预算已裁去的内容。

### 经验写入与回滚

- **直接记录** 要求用户明确纠错，且目标专员、适用前提 `trigger`、正确做法 `rule` 和用户给出的原因 `reason` 都明确。用 `role_learn(action="record", ...)` 写入，重试复用 `idempotency_key`。成功后在回复末尾显示 `notice`，收到撤销口令时用原 `role_name` 和 `lesson_id` 调用 `undo`。禁止补造原因。
- **候选审批** 适用于缺少原因、模糊线索或返工等摩擦。`role_evolve` 的 `propose` 要求 `trigger`、`mistake`、`rule`、`evidence`，扫描后写入 `candidates/`。人工逐条批准后用 `role promote` 晋升至 `LESSONS.md` 或 `PLAYBOOK.md`，否决用 `role discard`。旧版 `role distill` 统计受 `max_lessons`（默认 30）和行数阈值约束，含 v1 块时禁止用它重写。[进化实现](../src/agent_workshop/roles/evolution.py)
- **整理与回滚** 通过 `role_learn` 提供。`consolidate_preview` 按适用范围与前提分组，合并相同口径，保留冲突组，单列未命中候选。确认后将 `source_hash` 和 `plan_hash` 分别作为 `expected_source_hash` 和 `expected_plan_hash` 传给 `consolidate_apply`。服务在锁内核对双哈希、保存快照后原子写入。冲突时重新预览。`rollback` 可指定 `snapshot_id`，默认恢复最近快照。如有后续修改，需重新确认覆盖并传入 `expected_current_hash` 和 `confirm_overwrite=true`。[经验实现](../src/agent_workshop/roles/lessons.py) · [CLI 参数](../src/agent_workshop/roles/cli_cmd.py)
- **Studio** 的整理和回滚由 `studio_role_manage` 按选中的定义作用域派发，回滚操作名为 `rollback_lessons`。仅用户模式的所有请求都带 `user_only=true` 和 `project_root=null`，避免自动探测当前项目。
- **经验正文编辑** 使用原始 UTF-8 字节的 SHA-256。读取正文与生成 `lessons_hash` 共用同一份文件内容，显示文本会归一换行。修改经验时，调用方按原根目录、作用域和名称把打开时的指纹作为 `expected_lessons_hash` 传给 `update` 或 Python 的 `update_role`。服务在定义锁内用写前备份的字节核对，版本不符时整次更新均不写入，Studio 返回 `lessons_conflict`。只改其他字段时省略正文和指纹。未带指纹的旧请求只能回传未变的正文。此保护协调使用同一定义锁的写入，外部编辑器仍可能在核验后改写文件。

| 编队 | 执行过程与产物 |
| --- | --- |
| `panel` 并行盲审 | 各成员在只读模式下独立评审同一输入，首轮提示不含其他人的报告。按位置汇总为 `consensus`、`unique_findings`、`conflicts`。仅当存在冲突、`conflict_crosscheck=true` 且 `max_rounds=1` 时，请涉事成员复核。配置只接受 0 或 1，硬上限 `max_rounds <= 1` 指额外复核轮数。 |
| `race` 并行实现 | 通过 `collab` 为各成员并行启动 `workspace-write` 任务，每人有独立 worktree。逐个调用 `check_task`，返回任务 ID、分支、违规及 diff 统计，供人选择要交付的补丁。 |
| `squad` 持久分工 | 在 `team.toml` 的 `[actions.<name>]` 中指定单一 `owner` 或有序 `steps`。成员在 `--repo` 指定目录（默认项目根目录）以只读模式运行，返回 `summary` 与 `state_updates`。共享文件位于该编队的 `state/`。 |

`panel` 和 `squad` 的只读 worker 使用 `generic` 时，命令本身须能强制只读，并在可信用户配置的 `[collab.backends.generic]` 中声明 `enforces_read_only = true`。

`squad` 只将动作声明的 `reads` 作为共享状态输入。每个拟写路径必须在该动作的 `writes` 中，且 `writes` 必须是 `[shared_state]` 的 `files` 子集。所有步骤通过路径和 `secret_guard` 校验后，执行器才获取 `state/.state.lock` 的 `FileLock`，在锁内重读 **`reads` 集合** 并与执行前快照比较。一致时逐文件原子替换，有变化则拒绝写入并提示重试。需要检测并发覆盖的文件应同时列入 `reads` 和 `writes`。[编队运行器](../src/agent_workshop/roles/team_runner.py) · [squad 配置示例](../src/agent_workshop/roles/templates/teams/delivery-squad/team.toml)

**范围检查与内容评审。** `collab check` 不调用模型，只检查委派任务的 Git 事实和约束。语义结论由 `team run` 的角色 worker 给出。`panel` 可以直接读取 `--target` 指定的文件、目录或 Git diff 修订范围，也可以用 `--from-task` 触发一次新的 `check_task`。只有 `passed_checks=true` 才将文件清单、统计和补丁交给成员。评审判断与补丁应用各有独立入口。[目标解析与编队调度](../src/agent_workshop/roles/team_runner.py)

## 定时巡检与收件箱

`[modules].jobs` 控制定时任务和收件箱。MCP 按 `project_root` 检查目标项目的开关和扫描规则。`job list/create/show/update/delete` 和 `job_manage` 共用[任务注册表](../src/agent_workshop/jobs/registry.py)。任务保存为 `jobs/<job_id>.toml`，按 `schedule`、`source`、`assignee`、`policy`、`notify` 分组。项目级 `<repo>/.agent-workshop/jobs/` 覆盖同名的 `~/.agents/jobs/` 定义，指定 `scope` 可精确选取。

`agent-workshop job run`、`job_run` 与 Studio 的 `run_now` 经 `SOURCE_RUNNERS` 调用 `git-branches`。默认 `isolate-only`。临时裸仓只读借用源仓对象库，远端拉取、`merge-tree` 和分支配对预演均在隔离仓中完成，不更新源仓 worktree、索引或跟踪分支。运行器加载已绑定专员或编队的最新上下文，需启用 `roles`。有变更时，按配置投递报告后再推进游标。`--dry-run` 不投递、不推进游标。[运行器](../src/agent_workshop/jobs/runner.py) · [隔离 Git 操作](../src/agent_workshop/jobs/git_branches.py)

[配对覆盖统计](../src/agent_workshop/jobs/pair_coverage.py)以本轮入选分支为范围。每个无序分支对只计一次，`report.pair_coverage.checked` 等于 `clean + conflict`。`planned` 等于已查、基线问题跳过、次数限制跳过和未知组数之和。基线无共同祖先保留独立原因。旧报告读取时按明细重算，冲突记录相互矛盾或缺失时标为未知，缺少分支范围时计划数为 `null`。原摘要和复核备注保留在展示副本的 `original_summary` 中，历史文件不迁移。Studio 复制续接指令仅使用固定模板、校验后的标识和计数。配对结果不替代整批合并预演。

`studio_open` 和 `studio_snapshot` 返回 `jobs`、`inbox_summary` 和最近 20 条 `inbox_items` 元数据。每次刷新只读取一遍收件箱，同一把锁内对所有可见记录计数，列表只取其中前 20 条。MCP 和 Studio 按 `owner_key` 限制收件箱访问，只允许用户级和当前项目的条目。Studio 在 `user_only=true` 时只查询用户级数据，关闭模块时返回空列表和零计数。`inbox list/show/mark/append-review` 对应 `inbox_manage` 的 `action` 与 `studio_inbox_manage` 的 `operation`。`list` 先过滤再分页，`show` 按需读取完整报告。`<state_dir>/inbox/items/` 内的条目是数据源，`index.json` 可重建。`append_review` 用 `item_id`、`run_id` 和 `expected_branch_oids` 核对评审对象，追加 `branch_reviews`，保留阅读状态。远端内容按不可信数据处理，报告分别展示静态发现、专员意见、引用经验和不确定项。[收件箱](../src/agent_workshop/jobs/inbox.py)

`job_manage` 和 `studio_job_manage` 提供独立的 `merge_preview` 与 `merge_apply`。两者均要求完整的 `expected_base_oid` 和非空 `branch_oids`。Studio 只提供已选 `clean` 分支的合入预览，改变选择即撤销预览。实际合并须获得人工确认并传入 `confirm_merge=true`。Studio 还会将预览返回的 `repo_identity` 作为 `expected_repo_identity` 传回，目标仓库不符时拒绝合并。后端加仓库锁，复查干净基线和所有选定版本，按序预演整批合并，再一次快进本地分支。CLI 对应 `job merge` 的 `--dry-run` 与 `--apply-merge --confirm-merge`。不自动推送。

`job sync-antigravity` 或 `sync_antigravity` 将单个计划写入 `~/.gemini/config/sidecars/<sidecar_id>/`。ID 按用户或项目路径摘要隔离。`sidecar.json` 中的 `args` 包含 cron、对话选项与提示词，`.agent-workshop-managed.json` 校验归属与内容。定时 Sidecar 仅预授权 `job_run`、`inbox_manage` 和 `role_session`，禁止借 `role_session` 自动切换常驻角色，禁止运行 `team_run`、写经验或合并。[同步器](../src/agent_workshop/jobs/antigravity_sync.py)

## stdio MCP 接口

工具结果的 `content[0].text` 使用紧凑 JSON，直接保留中文，字符串内部的换行、缩进和符号经解析后不变。文件名中的孤立代理码位仍转义。`structuredContent` 和 `isError` 的含义不变。客户端可直接选用结构化结果，或解析文本块，无需向模型重复传入两份。外层 JSON-RPC 仍按行传输。

`agent-workshop mcp serve` 用纯标准库实现 JSON-RPC 2.0。stdin 和 stdout 采用 UTF-8，每行一个 JSON 对象。服务支持工具、资源和动态 Prompt，通知不产生响应。每次列出或调用工具都会重新加载配置。调用时递归校验参数，并按具体操作检查允许字段和模块开关。[传输与派发](../src/agent_workshop/mcp_server/server.py) · [工具 schema](../src/agent_workshop/mcp_server/schemas.py)

默认启用全部模块时，`tools/list` 共列出 **26 个工具**，其中 19 个常规工具、7 个 Studio 工具。`studio_open` 同时向模型和应用开放，其余 6 个 Studio 工具仅向应用开放。

| 模块 | 工具（6 + 3 + 9 + 5 + 3 = 26） |
| --- | --- |
| `collab` · 6 | `collab_start`、`collab_status`、`collab_check`、`collab_resume`、`collab_apply`、`collab_cleanup` |
| `memory` · 3 | `memory_route`、`memory_lint`、`memory_guard` |
| `roles` · 9 | `role_list`、`role_load`、`role_create`、`role_evolve`、`role_session`、`role_learn`、`team_run`、`studio_role_manage`、`studio_team_manage` |
| `jobs` · 5 | `job_manage`、`job_run`、`inbox_manage`、`studio_job_manage`、`studio_inbox_manage` |
| `core` · 3 | `studio_open`、`studio_snapshot`、`studio_overview_action` |

- `collab_check` 的 `strict_scope` 默认是 `true`，违规时结果带 `isError=true`。`collab_apply` 默认 `dry_run=true`、`confirm_apply=false`。可将 `collab_check` 返回的 `patch_sha256` 作为 `expected_patch_sha256` 传入，补丁发生变化时拒绝应用。调用方应先预检并取得人工同意，再同时传入 `dry_run=false` 和 `confirm_apply=true`。服务校验这两个参数，实写前重新执行补丁预检，最终改动为 unstaged。
- `memory_guard` 需要 `target_path`，返回扫描文件数、`clean`、`findings` 与 `errors`。命中仅回报路径、行号、规则、严重度和说明，匹配到的明文零回显。默认 `fail_on_match=true`，扫描不干净时将工具结果标为错误。
