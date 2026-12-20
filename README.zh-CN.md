# ![Agent Workshop](assets/brand/banner.svg)

[English](README.md) · [安装和配置](docs/getting-started/zh-CN.md) · [示例](examples/README.md) · [文档](docs/README.md) · [更新记录](CHANGELOG.md)

Agent Workshop 是 Codex 和 Antigravity 的本地插件。你可以在项目里写好专员的职责和评审规则，两个客户端共用一份。评审时补充的规则可以随时查看或撤销。

## 发布前的接口评审

一个 API 准备删掉某个字段。[接口评审专员](examples/roles/api-reviewer/ROLE.md)检查哪些调用方还在读它，[发布编辑](examples/roles/release-editor/ROLE.md)核对发布说明有没有写清停用日期，以及调用方该怎么改。

你可以单独请其中一位检查，也可以让两位组成[评审小组](examples/teams/release-panel/team.toml)，各自审查同一份改动。

![Agent Workshop Studio 中的发布评审小组和两位成员](assets/screenshots/release-panel.png)

## 运行示例

在源码根目录用 [uv](https://docs.astral.sh/uv/) 运行[示例脚本](examples/try_workshop.py)。脚本在临时项目里测试专员推荐，写入一条评审规则，再把它撤销。整个过程不调用模型，也不改客户端配置。第一次运行时 uv 可能会下载 Python。

```sh
uv run --managed-python --no-project --python 3.13 python -I -B examples/try_workshop.py
```

自动激活已关闭，推荐专员不会启动任务。要在自己的项目里试用这两位专员，参见[示例说明](examples/README.md)。

## 安装

在源码根目录新建虚拟环境。安装命令末尾的 `.` 指向当前目录。[PyPI 上的同名包](https://pypi.org/project/agent-workshop/)属于另一个项目，请从这里的源码安装。

```sh
uv venv --managed-python --python 3.13
uv pip install .
```

[Linux](docs/getting-started/zh-CN.md#linux) 和 [Windows](docs/getting-started/zh-CN.md#windows) 都能运行命令行和 MCP 服务。Linux 服务器不需要桌面环境。

激活虚拟环境后，运行 `agent-workshop --version` 检查安装。客户端用 `agent-workshop mcp serve` 启动服务。要在对话里显示 Studio，客户端还需支持 MCP Apps。

## 常用文档

- [创建专员，记录或撤销一条规则](docs/getting-started/zh-CN.md) · [编队的三种用法](docs/architecture.md#专员评审规则和编队)
- [检查委派任务改了哪些文件](skills/collab-delegation/SKILL.md) · [项目记忆](skills/layered-memory/SKILL.md) · [定时检查分支](skills/scheduled-jobs/SKILL.md)
- [构建插件](docs/guides/client-bundle.md) · [Codex](docs/clients/codex.md) · [Antigravity](docs/clients/antigravity.md) · [DeepSeek Harness](docs/clients/dsh.md)
- [架构与接口](docs/architecture.md) · [命令参考](docs/reference/operations.md) · [后续计划](docs/ROADMAP.md) · [离线 token 检查](docs/guides/token-budget.md) · [参与贡献](CONTRIBUTING.md)

专员定义和路由历史保存在本机。运行编队时，客户端或执行后端可能把任务内容发给模型服务商，并产生费用。独立 Git 工作树用来隔开改动，不能限制进程读取其他文件。详见[数据和权限说明](SECURITY.md)。

[MIT 许可证](LICENSE) · [Studio 第三方声明](src/agent_workshop/mcp_server/THIRD_PARTY_NOTICES.txt)
