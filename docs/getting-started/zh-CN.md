# 安装和配置

[English](README.md) · [中文首页](../../README.zh-CN.md)

## 先跑示例

在包含 `pyproject.toml` 的源码目录中运行。需要 [uv](https://docs.astral.sh/uv/)，不用准备模型账号。

```sh
uv run --managed-python --no-project --python 3.13 python -I -B examples/try_workshop.py
```

首次运行时 uv 可能下载 Python。脚本在临时目录里建立两位专员，检查三条请求，然后写入并撤销一条规则。输出中应有 `Active roles: 0` 和 `Remaining lessons: 0`。临时目录会随脚本退出一起删除。

## 从源码安装

在没有现成 `.venv` 的源码目录里执行。末尾的点表示安装当前目录里的代码，避免装到 PyPI 上的同名项目。

```sh
uv venv --managed-python --python 3.13
uv pip install .
```

安装包支持 Python 3.10 及以上版本。3.10 需要 `tomli`，安装时会一并处理。跑 Git 工作树任务或检查分支还需要 Git。下面按系统选择一组命令即可。

### Linux

```bash
source .venv/bin/activate
command -v agent-workshop
agent-workshop --version
```

在 Ubuntu 24.04 x86_64、Python 3.13 上验证过源码安装和 MCP 启动。通过 SSH 登录的服务器也能使用命令行。没有桌面通知服务时，直接运行 `agent-workshop inbox list --status unread` 查收件箱。

Linux 默认从 `~/.config/agent-workshop/config.toml` 读用户配置，把路由历史等运行数据写到 `~/.local/state/agent-workshop/`。如果设置了 `XDG_CONFIG_HOME` 或 `XDG_STATE_HOME`，相应的 `agent-workshop/` 目录会放在该变量指定的路径下。

客户端和 MCP 服务可以装在同一台 Linux 机器上。配置中的 `command` 填 `command -v agent-workshop` 输出的绝对路径。Windows 上生成的插件包写有本机路径，换到 Linux 后需要[重新构建](../guides/client-bundle.md)。

### Windows

在 PowerShell 中运行。

```powershell
.\.venv\Scripts\Activate.ps1
(Get-Command agent-workshop).Source
agent-workshop --version
```

也可以跳过激活，直接用 `.\.venv\Scripts\agent-workshop.exe`。客户端配置里要填完整路径。Windows 用户配置在 `%APPDATA%/agent-workshop/config.toml`，运行数据在 `%LOCALAPPDATA%/agent-workshop/`。

两种系统都应显示 `agent-workshop 1.0.4`。如果看到其他版本，先检查命令路径是否指向刚创建的虚拟环境。

### 已有其他安装时

客户端里的插件和 MCP 服务都使用 `agent-workshop`。同一客户端保留一个入口即可。切换安装目录后，更新可执行文件路径或重新构建插件包。

项目配置放在 `.agent-workshop.toml`，项目专员、编队和任务放在 `.agent-workshop/`。安装时不会自动搬迁已有的配置、会话历史或定时任务。个人定义默认仍从 `~/.agents/` 读取。如果要隔离试用，可以为测试进程设置 `AGENT_WORKSHOP_USER_AGENTS_DIR` 和 `AGENT_WORKSHOP_STATE_DIR`，分别指向新的定义目录和状态目录。

## 创建发布编辑

保持虚拟环境处于激活状态，切换到一个空的练习目录。下面的命令会在这里创建 `.agent-workshop/roles/release-editor/`。

```sh
agent-workshop role create release-editor --from-template doc-auditor --activation-mode suggest --activation-keyword "发布说明"
agent-workshop role load release-editor
agent-workshop role route --client cli --session demo --query "检查发布说明是否漏写日期" --tag route:role:release-editor --json
agent-workshop role active --client cli --session demo --json
```

第三条命令模拟对话模型传来的意图。返回 `"decision": "recommend"` 和 `"activated": false`，表示插件推荐了发布编辑。最后一条查当前会话，结果应为 `"active": false`。

想改评审范围，编辑 `ROLE.md`。具体检查步骤写在 `PLAYBOOK.md`。日后补充的规则放在 `LESSONS.md`。

## 给发布编辑加一条规则

```sh
agent-workshop role learn release-editor --trigger "发布说明提到旧接口停用" --rule "写明停用日期。没有可靠出处时，标注日期待确认。" --reason "调用方要安排迁移"
agent-workshop role recall release-editor --json
```

在输出里找到这条规则的 `lesson_id`。如果编号是 `L001`，可用 `agent-workshop role undo release-editor L001` 撤销。再运行一次 `agent-workshop role recall release-editor --json`，检查刚才的规则是否已移除。已有其他记录时，按实际编号操作。

## 接到对话里

按 [Codex](../clients/codex.md) 或 [Antigravity](../clients/antigravity.md) 的说明注册服务。客户端用 `agent-workshop mcp serve` 启动它。需要对话中的推荐时，再配置文档里的路由规则。单独注册 MCP 服务不会让它自动读取每条消息。

新开一次对话，让客户端列出练习目录的专员，检查有没有 `release-editor`。如果客户端支持 MCP Apps，打开 Agent Workshop Studio，进入「总览 → 路由历史 → 查看记录」，就能查到前面那次命令行请求。

### 为什么匹配了关键词，却没有推荐专员？

比如「把发布说明的链接移到页脚」和「检查发布说明有没有写明停用日期」，都包含「发布说明」。前一句只要求调整排版，后一句才需要发布编辑。下图第三行的「规则首选」是 `release-editor`，最终判断是「仅提及」，所以没有推荐专员。

![示例项目的路由历史](../../assets/screenshots/routing-history.png)

接入对话后，当前模型把用户原话和意图标签一起交给插件。插件用项目里的规则复核，不额外调用模型。示例脚本直接提供标签，方便在离线环境复现。推荐不会自动激活专员。

### 找不到记录怎么办？

找不到记录时，先核对 `role_session` 和 `studio_open` 用的 `project_root`。两处都要填同一个项目的绝对路径。再核对用户定义目录和状态目录。全局视图不汇总项目历史，Studio 的路由试测也不会写入历史。
