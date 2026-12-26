# agent-collab

`agent-collab` 是在本机协调多个 AI 助手的命令行工具。支持咨询、独立出方案、审核和限定目录内派活，兼容注册表中的原生 CLI / ACP 接入。当前版本为 **0.8.0**，需要 Python **3.9+**，只依赖标准库。助手 CLI 仍需另行安装和登录。

基于 [KKKKhazix/khazix-skills 的 agent-cast](https://github.com/KKKKhazix/khazix-skills/tree/d7d6b2b20e6372e9be012d57897b7113d49b4f96/agent-cast)，原始提交 `d7d6b2b20e6372e9be012d57897b7113d49b4f96`。上游原有代码仍按 MIT 授权，完整声明见 [LICENSE](LICENSE)。来源和基线指纹见 [UPSTREAM.json](UPSTREAM.json)。技能名与命令名统一为 `agent-collab`。兼容入口 `python3 cast.py` 和原有配置仍可使用。

版本变更见 [CHANGELOG.md](CHANGELOG.md)。[SKILL.md](SKILL.md) 和 `agent-collab` 命令都在仓库根目录。将各助手的 `skills/agent-collab` 软链接到仓库根目录即可共享工作区，包括未提交的修改。离线安装包独立更新。0.8.0 支持[只读导出协作状态](references/usage.md#协作状态导出)，可与独立的 `project-handoff` 配合。两者分别安装、分别存储。交接不会自动派发、合并代码或推送远端。

## 使用许可

本版本中 SnowPeakAILab 的原创部分采用 [MITNC-1.1 + Commons Clause 1.0](LICENSE)，两项条款同时适用。符合许可条件的个人可免费自用，企业可免费用于内部工作。修改、分享时请保留完整许可和版权声明。

未经另行授权，不得直接转售本工具，也不得向第三方有偿提供价值全部或主要来自本工具功能的产品或服务。MITNC-1.1 对部分 AI 服务提供方及其使用方式另有限制。

此前按 MIT 发布的[旧版](https://github.com/SnowPeakAILab/agent-collab/tree/be5ede971029529825ab79bfab5dac792a32c771)仍适用原许可。

## 第一次使用

下载或克隆本仓库，将目录放在支持本地 Skill 的 Agent 的技能目录下，目录名保持为 `agent-collab`。也可以将现有项目目录链接到对应位置。先打开空文件夹，新建会话后发送下面这段话。

> 用 agent-collab 登记并检查本机已安装的 Agent。只做本机预览，告诉我能邀请谁、会分享什么。不要发出邀请或安装全局规则。

看到可邀请的成员和分享范围，说明本机预览已通过。真实协作还需安装并登录对应的命令行工具。实际请求会使用相应账号的额度，可能将文件内容发送到受邀方的模型服务。即使只读，也请先检查整个项目，包括 Git 忽略的文件。

[操作手册](references/usage.md) · [DSH 工具调用验收](references/usage.md#dsh-工具调用验收) · [反馈问题](https://github.com/SnowPeakAILab/agent-collab/issues)

反馈时只提供系统、版本、复现步骤和已脱敏的现象。请勿提交密钥、真实项目文件或完整日志。

0.4.0 已提供 [多轮审核操作流程](references/usage.md#多轮审核)和[裁决文件示例](docs/design/decisions.md)。[原设计](docs/design/0.4.0-review.md)保留用于对照。0.5.0 提供 [协作效果评估](docs/evaluation.md)，支持按首次派发时间筛选、比较审核成员组合，并回查新增问题和独立复核判断。

## 可选的全局协作规则

只在需要长期启用时安装。下面只为 Codex 配置，请按需替换入口。省略 `--hosts` 会处理全部支持的入口。

协作模式默认保存在 `~/.config/agent-collab/rules/config.json`。用 `./agent-collab rules mode --json` 查看当前模式和实际文件路径。新安装的成员配置和历史记录也使用 `~/.config/agent-collab/`。

[COLLABORATION.md](COLLABORATION.md) 保存共用原则。各助手的全局文件只保存一小段引导，引用同一份规则和命令。修改规则正文后，下次读取即可生效。更换仓库位置或升级引导模板时运行 `rules update`。已有会话可能缓存全局指令。

```bash
./agent-collab rules status
./agent-collab rules install --hosts codex --dry-run
./agent-collab rules install --hosts codex
./agent-collab rules show
./agent-collab rules decide architecture
```

默认 `suggest`，主助手遇到重大决策时先提出具体建议，获授权才邀请其他助手。切换到 `manual` 仅响应明确协作要求。需要预先授权时，使用限定项目、成员、事件和总次数的 `auto`。安装、切换模式和预览都不会调用模型。详见[全局引导](references/usage.md#全局引导)和[预授权研讨](references/usage.md#预授权研讨)。

## 0.6.0 独立判断与研讨

在 `agent-collab` 目录运行。多人咨询、规划和方案检查会从十种视角中选择互补的关注点。重要决策可先记录主助手初判，再让受邀成员各自判断问题是否成立、替代路径的代价和什么证据会改变结论。首轮不传初判，第二轮交叉质疑须主动开启。主助手核实意见，记录少数异议和后续结果。

```bash
./agent-collab deliberate perspectives
./agent-collab batch deliberate . "当前目标是否值得投入？给出替代路径及一年后的代价。" \
  --to claude,antigravity --perspectives auto --rounds 1 --dry-run --json
```

以上预览不调用模型。请先核对实际成员别名、项目副本内容、调用入口和最大调用数。完整流程见[独立研讨](references/usage.md#独立研讨)与[决策记录](references/usage.md#决策记录)。协作指令、场景正文和目录路径已变化，请为新任务重新预览。保留的旧记录继续指向原始位置，既有会话或案件在路径或配置不匹配时不能直接续跑。

### 用户只与主助手交互

主助手通过后台 CLI 或 ACP 标准输入输出派发，统一跟踪、取消和核实结果。即使连接失败，也不得转向其他助手的 App、网页、IDE 面板或交互终端，不把派发、审批或取回结果交给用户。主助手只在当前对话报告失败和未覆盖范围。

`doctor`、预览与运行记录可核对调用渠道和来源。用 [固定程序与失败处理](references/usage.md#固定程序与失败处理) 绑定 VS Code 扩展自带的 Claude CLI 或独立 agy。程序会拦截已知的界面入口。主助手另行使用其他工具的行为受项目和协作指令约束，子进程无法控制宿主的所有操作。

不需要安装或登录助手即可在仓库根目录复算合成样例。

```bash
./agent-collab eval check --fixture docs/design/evaluation-example.json
./agent-collab eval compare --fixture docs/design/evaluation-example.json --baseline A,B --add C --paired
```

合成数据只演示统计方法。对自己的记录使用 `eval build` 和 `eval summary`。旧版本可以回查交付情况，严格质量比较需要逐项裁决和可核实的同源输入。

已使用 0.5.0 初版索引的用户需运行一次 `./agent-collab eval build`。此操作重建本地统计索引，保留原始运行、批次和案件。回看特定日期时请重新指定 `--as-of`。

## 开始使用

在仓库目录执行，或把入口换成完整路径；本工具不自动修改 PATH：

```bash
./agent-collab --version
./agent-collab --help
./agent-collab doctor
./agent-collab setup
./agent-collab show --me codex
./agent-collab preview ask /你的项目目录 "请给出独立建议" --to claude --json
./agent-collab run ask /你的项目目录 "请给出独立建议" --to claude --json
```

当程序已安装但无法连接时，主助手可运行 `./agent-collab doctor --runtime --to claude,antigravity`。这会读取指定 Claude 成员的环境配置并检查 DNS，另检查 agy 的本机端口绑定权限。详见[诊断命令运行环境](references/usage.md#诊断命令运行环境)。

`doctor` 检查本地配置、程序存在性和适配器声明，不读凭据文件、不启动模型。`setup` 发现并登记本机程序，会更新配置；首次使用无需提前调用模型试跑。`test`、`run`、`resume` 和 `batch` 会真实调用助手，可能使用付费额度。`AGENT_COLLAB_HOST=成员名` 或 `--me 成员名` 可标识当前宿主，包括同一后端的多个别名。

注册表登记、找到可执行文件、离线模拟通过和真实账号调用通过是不同证据。上游 `agents.json` 的 `tested` 字段只记录历史验证，能力值 `null` 表示未知。2026-12-15 的 DSH 只读验收覆盖 Skill 和 Shell 调用，并核对了工具执行后的终答。写入、项目测试及其他 ACP 后端未在这次真实调用中验证。

## 预览、任务与材料

`preview` 与 `run --dry-run` 共用执行描述生成逻辑，输出成员、配置来源、模型/深度请求、权限边界、材料清单及指纹、超时、资源上限和回退候选。预览不启动助手、不读取成员的私有 env 文件、不创建运行记录；严格模式可能执行无模型的本地隔离探测。

```bash
./agent-collab preview review /你的项目目录 --task-file /私有目录/review-task.txt \
  --to claude --material /你的项目目录/docs/design.md --diff main...HEAD --json
./agent-collab run review /你的项目目录 --task-file /私有目录/review-task.txt \
  --to claude --material /你的项目目录/docs/design.md --diff main...HEAD \
  --expect 预览输出中的64位fingerprint --json
```

执行会重新读取当前材料并保存自己的描述。`--expect` 要求描述指纹一致；材料、成员/场景配置或相关请求发生变化时拒绝使用旧预览。它不是文件锁，也不冻结运行期间的外部修改；预览不读取的环境文件内容在执行时才解析和核对。

- `--task-file` 明确读取 UTF-8 文本（允许 BOM），上限 8 MiB；与位置参数任务互斥。为兼容旧用法，位置参数若恰好指向现有文件也会读取；建议文件任务明确使用该选项。
- `--material` 可重复，指定项目目录内的材料文件；路径按调用时工作目录解析，建议写绝对路径。不会追随逃逸项目目录的链接。任务里只提到 `something.patch` 不会自动读取该文件。
- 未指定改动的空审阅会报错，不会自动拿最近一次提交代替；也可提供显式材料或真实内嵌 diff。
- 未知、重复、缺值或冲突的运行参数会报错；`--material` 是允许重复的例外。`--` 之后按位置参数处理；成员启动命令中的选项也可用 `member add ... -- <命令及参数>` 原样传入。

| 差异参数 | 实际材料范围 |
| --- | --- |
| 默认 / `--diff HEAD` | HEAD 到当前工作文件，含暂存/未暂存的最终内容与未忽略的新文件；无首个提交时从空树比较 |
| `--diff main` | `merge-base(main, HEAD)` 到 HEAD 的已提交差异 |
| `--diff A..B` | A 到 B 的端点差异 |
| `--diff A...B` | `merge-base(A, B)` 到 B 的差异 |
| `--diff none` | 关闭自动差异，仅使用显式材料或任务中的内嵌 diff |

项目是仓库子目录时只覆盖该子目录。清单记录基线、路径、文件模式、内容哈希和遗漏；二进制、非 UTF-8 正文、子模块、冲突及超限内容不会伪装成已完整审阅。检查 `materials_complete` 和 `material_manifest.omissions`；后端完成也不代表材料完整。目录核对也受声明范围和扫描上限约束。

若同一文件同时出现在 `--diff` 和 `--material` 中，先传递选定基线的补丁，再单独附上带有 `Working-tree context` 标记的工作区版本。该路径只占一个文件名额。补充内容记录在 `files[].working_tree_context`，无法纳入时在 `omissions` 中单列，原补丁保持不变。审核历史区间时，副本中的文件来自当前工作区，判定本次改动应以所选区间的补丁为准。

## 成员、配置与优先级

默认配置为 `~/.config/agent-collab/config.json`。仅检测到旧版成员配置时，继续使用其原目录，避免丢失成员、预算和历史。`AGENT_CAST_CONFIG` 可指向独立配置。读取旧配置不自动重写，首次修改或显式迁移时升级为版本 1，保留未知字段和原始 `.bak` 备份，拒绝未知未来版本。

```bash
./agent-collab config migrate
./agent-collab config restore /完整路径/config.json.v0-原备份编号.bak
./agent-collab member list
./agent-collab member disable claude
./agent-collab member enable claude
./agent-collab member edit claude --label "Claude 工作账号" --account-label company --tags review,work
./agent-collab member remove claude
./agent-collab member add claude claude -- claude
./agent-collab set review --first claude
./agent-collab set review --order claude,codex
./agent-collab set review --order default
./agent-collab set review --first default
```

`setup` 记录新导入成员的来源和默认值；后续扫描只刷新仍等于已导入默认值的字段。旧配置和用户自定义字段/命令保留，显式编辑字段保持用户值。删除成员会清理路由引用并保存删除标记，防止 `setup` 自动复活；历史、登录和凭据不删除，需重新添加时显式 `member add`。

`--first` 只改变优先级，默认候选仍动态包含以后发现的成员；`--order` 是显式候选名单，未列出的成员不进入该场景的默认选择。二者不能同时设置，`first` 也不能越过已有 `order` 名单。停用成员不参与默认选择，点名也不可用；暂停是独立的运行控制。

成员环境与预算字段可合并到已有成员配置，不要用示例覆盖个人配置：

```json
{
  "kind": "claude",
  "cmd": ["claude"],
  "account_label": "company",
  "env_file": "/你的私有目录/company.env",
  "env": {
    "inherit": false,
    "set": {"LANG": "zh_CN.UTF-8"},
    "unset": ["OPENAI_API_KEY", "OPENAI_BASE_URL"]
  },
  "limits": {"daily_calls": 20, "daily_seconds": 1800}
}
```

环境顺序为继承 → 私有 env 文件 → `set` → `unset`。`inherit` 可以是 `true`、`false`（保留 PATH、HOME、临时目录、代理等基础变量）或明确变量名列表；宿主会话标记会清除。凭据保存在私有环境文件或 CLI 自己的登录系统，不要提交到仓库。账号标签只是配置声明，未独立验证计费账号；模型、深度、用量未由后端报告时记录未知，不猜测订阅余额。`--model`、`--effort` 只影响当次调用，不支持的硬要求会报错。

## 批次：同一份输入，独立结果

```bash
./agent-collab batch review /你的项目目录 "独立检查本次改动" \
  --to claude,codex --parallel 2 --account-parallel 1 --json
./agent-collab batch list --json
./agent-collab batch status 批次ID
./agent-collab batch result 批次ID
./agent-collab batch cancel 批次ID
./agent-collab batch prune --keep 50 --days 30
```

批次必须用 `--to a,b` 明确列出不同成员。准备阶段固定原始任务和审阅材料，采集并校验同一源快照，再为每个成员创建独立目录；只读批次与写批次都使用副本。源变化或副本校验失败时不启动子任务。复制范围明确排除 `.git`、常见依赖/缓存目录、链接与特殊文件，并把遗漏写入快照清单；子目录不是完整 Git 克隆，依赖也不会自动安装。副本隔离普通项目写入，不是操作系统隔离。

冻结的审阅文本、来源清单和材料指纹通过内部材料包原样传给子任务，不再生成嵌套 diff。内部 `--material-bundle` 与 `--diff` / `--material` 互斥，不是 `batch` 的用户输入选项；平常仍使用上面的公开材料参数。材料包序列化上限 64 MiB，正文仍受 8 MiB 限制，序列化后的实际大小计入快照和副本预算。校验用于发现内容不一致，不是身份认证。

每个子任务仍是有独立运行 ID 的普通 `run`，保留原始回答、错误、变更及核对证据。部分失败记为 `partial_failure`；分歧、未检查范围和结论验证默认 `unassessed`，由主助手核实。不会自动投票、追加模型总结、合并代码或回退到未点名成员。批次使用新会话。普通批次可先逐成员预览原始请求，研讨批次可直接用 `--dry-run` 预览并用 `--expect` 核对指纹。

默认批内最多同时 2 个子任务，同账号标签最多 1 个；`--parallel` / `--account-parallel` 调整批内限制。同一配置目录中的批次还共享以下协调限制，普通单次 `run` 不占这些批次配额。账号分组取 `account_label`，缺省取成员名，不代表真实计费身份。重叠写目录另由同一运行记录目录协调，跨配置目录不共享此保护。

```json
{
  "concurrency": {"total": 4, "per_account": 1, "queue_timeout_seconds": 300},
  "batch": {
    "max_snapshot_bytes": 268435456,
    "max_copy_bytes": 1073741824,
    "prepare_timeout_seconds": 300
  }
}
```

快照默认上限 256 MiB，快照加所有子副本的预算默认 1 GiB。准备默认 300 秒；全部待排队成员从准备完成开始共享 300 秒排队期限，超时标为 `queue_timed_out`。每个启动后的子任务另用 `AGENT_CAST_TIMEOUT`；批次没有统一总时长上限，排队、各子任务及有界清理可能累计。记录和副本保存在配置同级 `batches/<ID>/`；`batch prune` 显式清理已结束的旧批次及副本，普通 `prune` 先清理批次、再处理单次记录，保留批次引用的子记录。活动、中断、记录不完整或仍有进程/并发占位的批次保守保留，不安全链接也不清理。

终态批次的清理可以从保留记录的 `.pruning-*` 目录恢复，删除副本完成后才移除记录。旧版已丢失记录的非空残片会保留并提示；关联运行证据仍受保护，可确认无关的普通记录可以继续清理。含不安全链接或损坏记录的残片继续保守拒绝。

## 只读保护、记录与资源边界

默认只读通过提示、适配器权限和事后目录比对约束。需要操作系统文件写入保护时，显式使用：

```bash
./agent-collab preview review /你的项目目录 "检查改动" --to claude --strict-read-only --json
./agent-collab run review /你的项目目录 "检查改动" --to claude --strict-read-only --json
```

在原生 Windows 上调用 Claude Code 时，只读场景仅开放 Read、Glob 和 Grep，禁用 MCP 工具，使用 `dontAsk` 避免交互确认。写入场景使用 `acceptEdits`，受权限限制的命令可能无法执行。Windows 上的工具限制不提供操作系统级隔离。批次快照跳过目录联接并记录遗漏。

严格模式仅在本地 `sandbox-exec` 探测成功的 macOS 上可用；Linux、Windows 或探测失败时拒绝执行，不静默降级。写场景或 `--allow-dirty` 不能与严格只读并用。保护针对项目文件写入；其余文件写入也默认禁止，只放行项目外的专用临时目录及适配器明确允许的已有账号缓存路径（Claude、Codex、Antigravity）。ACP、ZCode、OpenClaw 默认没有账号缓存写入例外，依赖其他写入的 CLI 可能失败。

严格模式**不隔离网络、凭据读取或账号身份**；允许的账号缓存仍可被改写。它不是不可信代码的完整隔离环境，也不能证明远端系统没有副作用。保护范围内发现不安全硬链接或无法建立边界时拒绝启动。

运行记录保存在配置同级 `runs/<ID>/`，含 `record.json`、脱敏任务/提示和后端日志。POSIX 目录为 700、文件为 600；macOS 还清除并验证扩展 ACL。Windows 已实现并回读验证当前用户专属受保护 DACL，拒绝链接/重解析点及不安全存储；**本次 macOS 环境未执行 Windows 真机 ACL 验证**。无法建立私有权限时拒绝写入。运行记录和批次元数据、保留的任务文本、捕获日志会尝试脱敏已知环境凭据、常见密钥字段及 URL 用户信息/查询参数，但不能识别所有自定义秘密。供子任务使用的未脱敏任务临时文件在收尾时删除，强杀可能留下待检查文件；批次源快照、审阅材料和项目副本为保持输入一致仍保留原文。私有权限不等于加密。

| 默认边界 | 行为 |
| --- | --- |
| 任务文件 8 MiB；生成材料正文 8 MiB | 超大任务拒绝；材料遗漏在清单中声明 |
| 扫描 100,000 项，`--max-scan-files` 可调整 | 超限/超时不标记完整；材料和目录核对有各自的完整性状态 |
| 后端 stdout / ACP 接收总量 8 MiB，`--max-output-bytes` 可调整 | 超限终止生产者并记录 `resource_limit`，保留有界部分输出 |
| 本地命令输出独立上限 64 MiB | Git 材料读取不随模型回答上限缩小；blob 读取分批受限 |
| 后端日志 8 MiB；ACP 单行 1 MiB、事件 10,000 条、有界队列 | 超限明确失败，不把截断伪装成完整回答 |
| 批次对子进程 stdout/stderr 各保留 8 MiB | 额外捕获层标记 `truncated`，结合子运行记录及错误判断完整性 |

`AGENT_CAST_TIMEOUT` 是分钟数，每次尝试覆盖准备、调用和目录核对；模型调用预留少量收尾时间。材料与快照操作另有默认 30 秒协作式期限，本地子命令也有有界等待。预览/启动前校验、回退尝试、批次排队及清理存在各自期限，不能把它当成整条命令的硬实时保证；操作系统不可中断 I/O 也不在保证之内。

记录包含准备、扫描/内容哈希、启动、握手、调用、解析和清理时间；缺失值保持未知。阶段有嵌套，ACP 解析时间包含在模型等待时间内，不应把所有字段相加当总时长。运行中 `status` 可见实际输出字节与最近输出时间；心跳仅表示所有者仍活着，不代表模型正在产出。后端日志在收尾时保存，命令不是逐 token 流式展示接口。

## 结果、取消、预算与恢复

```bash
./agent-collab list
./agent-collab status 运行ID
./agent-collab result 运行ID
./agent-collab cancel 运行ID
./agent-collab resume 运行ID "继续核实这一个问题" --json
./agent-collab pause claude
./agent-collab pause claude --until 2026-12-12T00:00:00+08:00
./agent-collab unpause claude
./agent-collab prune --keep 50 --days 30
```

`run --json` 输出版本化对象；有回答也可能失败，应同时检查退出码、`status`、`error`、`problems`、`cleanup_errors` 及完整性字段。ACP 的 `answer` 包含可见消息，`events` 保留可见消息与工具边界，不采集思考事件；`final_answer` 是最后工具边界后的文本，可能为空，提取规则记录在 `answer_strategy`。

| 状态 | 含义 |
| --- | --- |
| `preparing` / `running` | 准备或调用中 |
| `succeeded` | 后端完成且本地检查未发现异常，仍需检查材料遗漏 |
| `failed` / `timed_out` / `cancelled` | 失败、超时或取消，可保留部分结果 |
| `guard_failed` | 后端有结果，但目录核对或收尾发现异常 |
| `interrupted` | 所有者中断，副作用需人工检查，不自动重放 |

取消请求带随机标记，由持有进程的所有者收尾，不仅凭记录里的 PID 终止进程。强杀/断电后不能保证所有子进程退出。批次协调保守保留仍存活所有者或子进程的并发占位。`prune` 显式清理已结束批次及单次记录，保留活动和中断记录；不会后台删除。

`daily_calls` / `daily_seconds` 按本机自然日、成员计数，后端启动后失败也计入，准备时原子预留再按时间结算，强制中断保留预留量。即使多个成员共用一个账号也各自计数；这些是本地软预算，不是提供商 token、费用或余额。`--force` 可绕过冷却/旧试跑结果，不绕过停用、暂停或预算。

本地时长耗尽记录为 `error.category=local_budget`，不计为提供商失败或触发其失败冷却。更早发生的后端握手超时仍记为超时。Codex 超时会保留有界的可见部分回答，但 `final_answer` 为空、`output_incomplete` 为真，不算成功。

默认不自动换人。只有场景明确配置 `fallback`，且任务未点名、未续聊、只读，失败类别及完整目录核对允许时，才按名单回退；每次尝试单独留记录并关联 `parent_run`。普通只读和严格文件保护都无法证明远端没有副作用。

在这套显式回退策略内，启动前正在冷却或本地预算不足的候选会被跳过；下一次调用仍可使用备用成员。发生文件变化、清理不完整或无法完成核对时停止回退，点名和写任务不会因此自动换人。

```json
{"scenes": {"ask": {"order": ["claude", "antigravity"], "fallback": ["antigravity"]}}}
```

## 0.3.2 的复核、预算和恢复

批次记录首次落盘后，标准错误立即显示批次 ID。`batch list` 优先展示运行中的批次，按开始时间倒序列出成员进度。`batch list --json` 返回摘要数组，含子运行 ID，不含原始任务或回答。旧的 `batch status` 和 `batch result` 继续在标准输出返回完整 JSON。部分失败与材料遗漏会在标准错误提示。单人 `run` 和 `result` 的普通文本会提示异常、部分回答与遗漏，`result --json` 仍返回完整记录。读取结果成功只说明记录可读，需核对其中的 `status`。

| 目标 | 用法 | 核对依据 |
|---|---|---|
| 复核普通审核后刚修复的工作区 | `resume 运行ID "复核第二项" --diff HEAD --dry-run`，确认后换成 `--expect 预览指纹` | 原目录重新取材，支持重复的 `--material`。已提交的修复需指定正确区间 |
| 只追问批次原结论 | `resume 子运行ID "解释第二项" --original-snapshot` | 必须与原副本指纹一致，不接受新文件或新差异。仍需后端支持续聊，计入会话轮次和预算 |
| 复核批次后的新代码 | 在实际源目录重新执行 `batch review`，明确 `--to` 并指定修复的差异范围 | 新批次、新副本、新会话。建议在任务中附上原问题编号和处理说明 |

所有只读批次子任务均需明确选择原副本才能续聊。`--force` 不能绕过此检查。写任务延续其独立副本语义。审核续聊的 `review_scope` 用 `original_batch_copy` 标明仅解释旧副本，`discussion_only` 标明本次未附新差异，`current_materials` 标明本次提供了材料。原副本追问通过 `review_origin` 保留首轮来源和遗漏数，旧材料不完整时仍提示。以上标记均不代表修复已经验证。

预算在准备阶段加锁预留。后端程序实际启动后，失败或取消也计一次，时长包含本轮准备和收尾。未启动后端的空审阅、扫描失败、无效命令和运行记录创建失败会撤销本次预留，不触发成员冷却。运行终态字段 `backend_started` 表示已启动本地后端进程，无法据此确认实际计费。强制中断或结算写入失败仍保守保留预留额。

若单独的写任务中断，先通过 `status 运行ID`、项目改动与本机进程核实现场。确认任务及所有派生进程均已结束，且已检查未完成的修改后，才可执行下列命令。

```bash
./agent-collab release-write 运行ID /原项目目录 --confirm-stopped
```

命令检查原目录、有效且已过期的心跳、运行所有者及记录中可见的后端进程。新记录还校验目录的设备号与文件编号。旧记录可能缺少后端进程信息，必须人工核对。批次副本、进程仍活跃或无法核实的记录会被拒绝。成功后保留 `interrupted`，单独登记 `write_released=true`，不结束进程、不重跑、不清除记录或返还强制中断的预算。若心跳再次变化，原确认失效，需重新核实。

## 离线打包、安装与回滚

发布工具采用允许清单，包含入口、Python 模块、场景、技能说明、变更说明、完整许可（含上游 MIT 声明）和上游来源；不打包个人配置、凭据、运行日志或项目副本。相同源文件生成字节一致的 ZIP。`MANIFEST.json` 记录并核对产品版本，校验每个文件的哈希、大小、模式和本地模块依赖；这能发现损坏，不能认证发布者身份。

以下 macOS/Linux 示例只在临时目录安装，并先放一个旧版标记验证回滚，不改当前已安装技能：

```bash
ac_release_dir="$(mktemp -d)"
python3 -B ac_package.py build . "$ac_release_dir/agent-collab-0.8.0.zip"
python3 -B ac_package.py verify "$ac_release_dir/agent-collab-0.8.0.zip"
mkdir "$ac_release_dir/agent-collab"
printf '%s\n' 'previous installation' > "$ac_release_dir/agent-collab/previous.txt"
python3 -B ac_package.py install "$ac_release_dir/agent-collab-0.8.0.zip" "$ac_release_dir/agent-collab"
python3 -B "$ac_release_dir/agent-collab/agent-collab" --help
python3 -B ac_package.py recover "$ac_release_dir/agent-collab"
python3 -B ac_package.py rollback "$ac_release_dir/agent-collab"
cat "$ac_release_dir/agent-collab/previous.txt"
```

Windows 使用同一 `ac_package.py` 子命令，将 `python3` 换成可用的 `python` 或 `py -3`，并传入已创建的私有临时目录。准备正式安装时，用核对过的 ZIP 和明确目标目录执行 `install`；目标父目录需存在，目标不能是软链接。离线安装时使用 `agent-collab` 作为技能目录名。

安装先完整验证、私有暂存，再通过带事务记录的两次重命名替换目标；每次重命名原子，但两次之间目标可能短暂不存在。中断后对同一目标执行 `recover`；状态不明确或内容被改动会保留现场并报错，不猜测删除。`rollback` 恢复上次保存的目录，同时保留被替换版本；备份内容或权限已改变时拒绝恢复。首次安装没有旧目录则没有可回滚版本。目标旁的备份、事务和回滚记录用于恢复，勿提前删除。程序回滚与 `config restore` 是两件事，安装不会覆盖个人配置。

## 开发检查

```bash
python3 -B tests/lint_agent_collab.py
python3 -B -m unittest discover -s tests -p 'test*.py' -v
python3 -B scripts/benchmark_materials.py --help
```

离线测试使用模拟 CLI 和临时目录，不调用模型。CI 定义覆盖 Python 3.9/3.13 及 Linux/macOS/Windows，另执行离线 ZIP 构建、确定性比较、校验、安装与回滚；工作流定义不代表远端已运行成功。本机验证、平台跳过项和真实 CLI 验证结果分别记录在优化清单中，不混作同一种通过结论。
