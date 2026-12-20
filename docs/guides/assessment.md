# 专员能力考核

用[离线脚本](../../scripts/assess_roles.py)比较两件事。同一题加载专员后，表现是否优于普通会话？修改专员定义后，哪些题和评分项发生了变化？报告同时列出有记录的 Token 用量。

脚本不调用模型，不启动专员，不读取会话历史，也不写路由、经验或审批状态。它依据组织者提供的记录核验可比条件，无法证明两个会话在操作系统和模型服务层面互相隔离。分数只对已复核的有效样本负责。

## 1. 准备题包

在仓库根目录用已安装的 uv 托管 Python 运行。示例使用[三个虚构接口问题](../../examples/assessment.json)和[示例专员](../../examples/roles/api-reviewer/role.toml)。运行目录应在仓库、共享索引和同步盘之外，并限制访问权限。

```sh
uv run --managed-python --python 3.12 --no-project --offline python -I -B scripts/assess_roles.py prepare examples/assessment.json --role-dir examples/roles/api-reviewer --out ../assessment-v1
```

- 题库允许 1–64 题。每题包含唯一的 `id`、正整数 `version`、`prompt` 和 1–16 段内联 `materials`。引用使用材料编号。题号和材料编号用小写英文字母、数字、下划线或短横线，以字母或数字开头。单个题面或材料最多 32768 字符，单个 JSON 文件最多 4 MiB。
- 提前确认资料有权使用，人工检查题面是否泄题。白名单和敏感信息检查无法识别正文中夹带的参考答案。预先写好各题的判分依据，存放在作答环境无法读取的地方。公开示例只用于演练。
- 输出目录必须不存在。`plain` 与 `specialist` 各有一份相同题面。组织者保管 `records.json`，其中的 `definition` 来自指定目录的 role.toml、ROLE.md、PLAYBOOK.md、LESSONS.md 四份文本。外部知识、工具版本和索引要另外核对并冻结。
- 两个目录共享父目录。只有把单题 JSON 分别交给真正独立的环境，才能确认隔离。不能让作答者访问仓库、评分表、同伴答案或往期记录。检查工具、检索、经验与历史是否会泄题。没有隔离条件就保持 `isolated=false`。

## 2. 独立作答并记录

每题每侧各开一个独立会话。保持相同模型版本、推理设置、工具权限、证据和总预算。普通侧不加载专员，专员侧只加载选定定义。每次只提供这一题，要求输出结论、材料编号和局限。不要让作答者填写评分表。

组织者在 records.json 对应的 `cases` 条目中填写下列字段。保留原始作答和用量证据供复核。不要写入凭据、真实会话标识或无关对话。

| 字段 | 填写方法 |
|---|---|
| isolated、unseen | 确认两侧互不可见、未提前接触题目或答案后，分别将相应项改为 true。无法确认则保留 false |
| task_hash | 模板根据题号、版本、题面和材料生成。核对交付内容，保持原值 |
| session | 不重复的匿名会话代号，跨题和跨轮也不得复用 |
| model、reasoning、tools | 精确模型版本、推理档位和工具权限清单或冻结配置编号。没有工具可写 none |
| budget | 本题单侧输入加输出的 Token 上限，正整数 |
| lessons | 实际可见的经验编号列表，普通侧为空数组 |
| answer、citations、limits | 作答原文、引用的材料编号数组、局限说明。无引用时用空数组，由评卷人评价证据是否充分 |
| usage | 未知时保留 null。已知时按下文填入同一统计范围内的输入和输出数 |

用量示例为虚构计数。

```json
{"source":"synthetic","counter":"demo-v1","input":600,"output":150}
```

真实来源用 `client` 或 `provider`。`counter` 用简短标识固定具体分词器和统计口径。输入需包含本轮实际发送的上下文，已包含在输入中的缓存和输出中的推理量不要重复计数。缺少可靠计数时不按字符、费用或 [MCP 回执基线](token-budget.md)反推。

## 3. 盲评与汇总

```sh
uv run --managed-python --python 3.12 --no-project --offline python -I -B scripts/assess_roles.py blind examples/assessment.json ../assessment-v1
uv run --managed-python --python 3.12 --no-project --offline python -I -B scripts/assess_roles.py score examples/assessment.json ../assessment-v1
```

先运行 `blind`。只把生成的 review.json 和事先确定的判分依据交给评卷人。A/B 的顺序由作答内容决定，文件不附带专员名称、会话代号、经验编号或用量。正文仍可能自报身份，遇到泄露应标为受限，并重新组织盲评。已有 review.json 不会被覆盖。

评卷人逐题填写 `grades.A` 和 `grades.B`，五个维度分别为正确性、证据、适用条件、风险和不确定性。各项取整数 0–4，0 为缺失或明显错误，1 为存在重大错误，2 为部分正确，3 为基本完整且有小遗漏，4 为完整且有充分依据。每项等权，五项之和乘 5 得百分制成绩。写明 `reason`，完成复核后将 `reviewed` 设为 true。

再运行 `score`。未答或未复核为 `not_assessed`，条件不一致、超出已知预算、材料不符或可能泄题等为 `restricted`。只有 `assessed` 纳入均分。报告保留逐题原因，零有效题时均分为 null。若修改作答、用量、题面或评分表证据，旧复核会失效。保留原始文件，另建一轮。

## 4. 比较两个版本

另用新目录和独立会话重复上述步骤。真实比较应使用未提前见题的作答环境。调试时可运行以下命令。

```sh
uv run --managed-python --python 3.12 --no-project --offline python -I -B scripts/assess_roles.py compare examples/assessment.json ../assessment-v1 ../assessment-v2
```

若两次题库不同，另传 `--baseline-bank 旧题库.json`。按相同题号、完整题面摘要和作答条件匹配，两轮都已考核且会话未复用才可比较。分开读三个指标。

- `point_change` 为新专员成绩减旧专员成绩。只要任一维度下降，该题就进入 `regressed_cases`，即使总分上涨。
- `lift_change` 为两轮“专员减普通会话”的分差变化。同步看有效样本数和普通侧波动，少量样本不足以推断普遍提升。
- `tokens` 在 score 中比较普通侧与专员侧，在 compare 中比较旧版专员与新版专员。同来源、同口径才比较，分组汇总。变化率用总差值除以原总量。用量缺失或口径不一致的题仍可有成绩，但不进入用量分母。节省 Token 时也要检查单项退步。

退出码 0 表示完成处理。先读 `valid`、`total` 与逐题状态再判断结果。退出码 2 表示输入、文件、证据或复核校验失败。工具不会依据分数修改日常专员行为。
