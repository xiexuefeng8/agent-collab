# agent-collab 0.8.0

让主助手调用本机已安装并登录的其他 AI 助手：独立出方案、看方案、派活、审改动或咨询。用户明确指定多人时，可以发起独立批次；主助手负责核实结果和最终取舍。

技能和命令统一使用 `agent-collab`，旧 `cast.py` 入口继续可用。Python 3.9+，只依赖标准库。以下命令在技能根目录执行；Windows 请使用 PowerShell，先确认 `py -3 --version` 或 `python --version` ≥ 3.9。多版本环境使用安装时检测到的解释器，命令写作 `& '解释器完整路径' -X utf8 -B 'agent-collab 完整路径' doctor`。本文其余示例使用 POSIX 语法，PowerShell 中路径用单引号，续行可直接合并为一行。命令不会自动加入 PATH。

## 全局引导

`rules install` 在下列文件中维护一段带校验值的引导，引用仓库或解包目录中的 [统一规则](../COLLABORATION.md) 和技能。它不改动技能软链接。默认选择全部五处。以下是本工具支持的标准路径和个人配置约定，自定义主目录可在安装管理命令里用 `--home` 提供绝对路径。该参数只影响宿主文件和备份，不切换成员与模式配置。

| 入口名 | 宿主文件 |
|---|---|
| claude | `~/.claude/CLAUDE.md` |
| codex-personal | `~/.codex-personal/AGENTS.md` |
| codex | `~/.codex/AGENTS.md` |
| antigravity | `~/.gemini/config/AGENTS.md` |
| dsh | `~/.dsh/AGENTS.md` |

```bash
./agent-collab rules status --json
./agent-collab rules install --hosts claude,codex-personal --dry-run
./agent-collab rules install --hosts claude,codex-personal
./agent-collab rules update --dry-run
./agent-collab rules update
./agent-collab rules uninstall --hosts claude --dry-run
```

`current` 表示引导和路径匹配，`outdated` 表示路径或模板需要更新，`absent` 表示尚未安装。状态同时标注技能是否指向同一目录。工具检查本地文件，无法替代新会话里的实际加载确认。用户可以在新会话询问“按统一协作规则，架构选型时会如何处理？只解释，不调用其他助手”。

安装只补缺失入口，更新只替换已有的完整托管区。路径变化时从新位置运行更新。卸载保留区块外原文、个人追加内容、模式配置、备份和技能。若要同时撤销自动授权，先执行 `rules mode manual`。预览不写文件。写入前在 `~/.local/share/agent-collab/rules-backups/` 私有目录备份原文件。文件链接、重复标记、手工编辑的托管区或非空 Codex 覆盖指令会导致冲突，先自行核对差异。单个文件使用原子替换，写入异常时尝试还原已经改写的文件。机器断电后用状态检查和备份核对。只编辑统一规则正文，不直接编辑托管区。

## 预授权研讨

`rules mode` 查看当前模式，`rules mode --json` 中的 `settings` 显示实际路径。默认模式文件为 `~/.config/agent-collab/rules/config.json`。如果只有旧版 `~/.config/agent-cast/rules/config.json`，查询和预览会沿用旧文件，首次保存模式或扣减自动预算时迁移。两处同时存在时以新文件为准。缺少模式文件时默认为 `suggest`，文件损坏则暂停自动调用。

默认成员配置和历史记录与规则共享 `~/.config/agent-collab/` 根目录。通过 `AGENT_CAST_CONFIG` 指向其他成员配置时，模式文件继续使用该配置同级的 `rules/<配置文件名>`，各助手需使用相同的成员配置才能共享同一模式。

主助手识别[七类事件](../COLLABORATION.md)或普通任务 `routine`。用 `rules decide` 查看动作，`solo` 独立完成，`suggest` 先建议，`auto` 满足预授权条件。仅在用户明确要求时可用 `--requested` 查看 `explicit`，它只表示按本次授权走原有流程。判定本身从不调用模型。没有后台监视进程。主助手需遵守规则，普通 `run`、`batch` 和 `case` 命令继续供明确授权的协作使用。

```bash
./agent-collab rules mode manual
./agent-collab rules mode suggest
./agent-collab rules decide release
./agent-collab rules mode auto --project /path/to/project --to claude,antigravity \
  --triggers architecture,release --max-calls 4 --dry-run
```

只有用户明确授权所列项目、成员、材料范围、触发事件与总次数后，才能去掉上述模式命令中的 `--dry-run`。一次只保存一份授权，重新授权会替换旧授权并重新计数，切换到其他模式会撤销自动授权。不要在每次执行前重设模式。修改统一规则、成员或相关场景配置后需要重新授权。未匹配的事件或项目、未知主助手、包含自己的名单或余额不足时，退回建议。

```bash
./agent-collab rules decide architecture --project /path/to/project --me codex
./agent-collab doctor
./agent-collab rules auto architecture --project /path/to/project --me codex \
  --task-file /private/path/task.md --lead-file /private/path/lead.md --dry-run
```

核对预览中的成员、来源、快照范围、遗漏、视角和最大调用数，再将最后的 `--dry-run` 换为 `--expect <fingerprint>`。仅此步会调用模型。主助手名称使用成员别名，如 DSH 对应的已登记成员可能是 `deepseek`。初判和中立任务文件放在项目之外。自动派发复用单轮独立研讨，每位成员一个项目副本，禁止再次转派和第二轮互评。只读采用提示、独立副本和变更核验，不承诺操作系统隔离。

自动预算按派发前预留的成员席位累计，四个席位可供两位成员研讨两次。通过预览校验后才在锁内扣减，扣减后的启动失败或中断不自动返还。成员本身的暂停、每日预算和并发上限仍然生效。已启动的批次须另行取消。研讨记录包含触发事件、授权编号和预留前用量，可用 `deliberate show` 复核。

## 固定程序与失败处理

用户只与主助手交互。主助手负责后台派发、查询、取消和报告。失败时查看 `status`、`result` 或 `case show`，只在授权范围内通过原入口处理。禁止使用或要求用户打开其他助手的 App、网页、IDE 面板和交互终端。配置允许的成员回退仍限后台调用。

以下命令为已存在的成员固定可执行文件。将示例路径替换为本机文件的实际绝对路径。固定命令保留环境、账号标签、限额和路由，替换原启动命令及参数，入口变化时清除该成员旧试跑状态。不会自动扫描或切到全局版。扩展升级改变路径后需重新绑定。

```bash
python3 -B agent-collab member pin-cli claude vscode-claude /home/user/.vscode/extensions/anthropic.claude-code-2.1.325-linux-x64/resources/native-binary/claude
python3 -B agent-collab member pin-cli antigravity standalone-agy /home/user/.local/bin/agy
python3 -B agent-collab doctor
```

`doctor` 的 `channel_allowed` 判断入口策略，`program_available` 检查本机程序是否存在。预览的 `interaction` 和运行的 `identity` 区分 `cli`、`acp-stdio` 及来源。未固定来源的旧配置标记为 `configured`。已固定的路径必须是可执行文件，不能使用链接、通配符或额外启动参数。批次在启动前检查所有成员。普通命令拒绝已知桌面启动器、浏览器、直接 Shell 包装、交互参数与直接网页入口，不检查任务正文中的网址。ACP 显式请求桌面或浏览器权限、或请求执行已知界面启动命令时，本轮拒绝并停止。

这些检查不验证二进制发布者或自定义脚本的内部行为。只注册受信任的后台程序。工具无法拦截宿主另行操作电脑，主助手也必须遵守上述约定。

### 诊断命令运行环境

`python3 -B agent-collab doctor --runtime --to claude,antigravity` 只检查点名成员，不派发任务，不计入调用预算。普通 `doctor` 不读取成员环境文件。加上 `--runtime` 后会读取指定 Claude 成员的有效环境，按已配置网关和代理例外选择解析目标，不回显环境值。仅向系统解析器查询主机名，最多等待两秒，不发送 API 请求。Antigravity 检查只临时绑定 IPv4 回环地址的动态端口，随即关闭，不启动监听服务。

主会话明确报告禁用命令联网时，固定入口在启动前复查必要条件。Claude 直连网关解析失败记为 `network_policy`，Antigravity 回环端口权限被拒记为 `local_bind_denied`。两者在预检时均不启动 CLI，不占用模型调用预算，也不让成员进入冷却。代理解析、未配置目标、探测超时等不确定情形仍交给原 CLI 判断。探测成功仅表示相应本机条件满足，无法确认模型可达或账号可用。

权限恢复后，新调用会重新检查。多轮审核保持原任务、版本和配置，通过 `case preview` 的 `--retry` 只补跑失败成员，再用新计划执行 `case run`。保留原失败记录，不把纯 API 错误当成评审提议。

## 日常使用

可以直接说“让 GPT 审一下改动”“让 Claude 独立出方案”“让 Claude 和 Codex 分别看一下”。单人调用用 `run`；批次必须明确列出成员，不隐式增加模型调用。

```bash
python3 -B agent-collab doctor
python3 -B agent-collab setup
python3 -B agent-collab show --me codex
python3 -B agent-collab preview ask /你的项目目录 "请给出独立建议" --to claude --json
python3 -B agent-collab run ask /你的项目目录 "请给出独立建议" --to claude --json
```

`doctor` 不启动模型、不读凭据；`setup` 扫描并更新成员配置。`test`、`run`、`resume`、`batch` 会真实调用助手并可能使用额度。无需为了查看是否安装而先调用 `test`。`--me` 或 `AGENT_COLLAB_HOST` 标记当前宿主；指定成员后不悄悄换人。

## 预览和审阅材料

```bash
python3 -B agent-collab preview review /你的项目目录 \
  --task-file /私有目录/task.txt --to claude \
  --material /你的项目目录/docs/design.md --diff main...HEAD --json
python3 -B agent-collab run review /你的项目目录 \
  --task-file /私有目录/task.txt --to claude \
  --material /你的项目目录/docs/design.md --diff main...HEAD \
  --expect 预览输出中的64位fingerprint --json
```

`preview` 等价于 `run --dry-run`，输出配置来源、成员、请求参数、材料清单/指纹、权限、超时和回退候选；不启动助手、不读私有 env 文件、不写运行记录。`--expect` 在执行重新读取材料时校验描述指纹，变化则拒绝。它不锁定文件，也不涵盖预览未读取的环境文件内容；执行另行解析并核对有效环境。

任务文件必须是 UTF-8（允许 BOM），不超过 8 MiB；`--task-file` 与位置参数任务互斥。旧位置参数若是现有文件仍会读取，建议明确使用 `--task-file`。可重复的 `--material` 指定项目内文件，推荐绝对路径；不会追随逃逸目录的链接。正文仅提到 `.patch` 文件名不会自动读取文件。

| 差异参数 | 范围 |
| --- | --- |
| 默认 / `--diff HEAD` | HEAD 到工作文件，含未忽略的新文件；无首个提交时从空树比较 |
| `--diff main` | `merge-base(main, HEAD)` 到 HEAD 的已提交差异 |
| `--diff A..B` | A 到 B |
| `--diff A...B` | `merge-base(A, B)` 到 B |
| `--diff none` | 只用显式材料或任务中实际内嵌 diff |

空审阅拒绝执行，不自动选最近提交；仓库子目录只收集本子目录。清单记录模式、哈希和遗漏。二进制、非 UTF-8 正文、子模块、冲突和超限内容不标成完整；查看 `materials_complete` 与 `material_manifest.omissions`，不要把成功回答解释成已看完全部材料。

若同一文件同时出现在 `--diff` 和 `--material` 中，先传递选定基线的补丁，再单独附上带有 `Working-tree context` 标记的工作区版本。该路径只占一个文件名额。补充内容记录在 `files[].working_tree_context`，无法纳入时在 `omissions` 中单列，原补丁保持不变。审核历史区间时，副本中的文件来自当前工作区，判定本次改动应以所选区间的补丁为准。

## 成员和设置

默认配置为 `~/.config/agent-collab/config.json`，可用 `AGENT_CAST_CONFIG` 指定独立配置。新路径没有配置且旧目录仍有 `~/.config/agent-cast/config.json` 时，继续沿用旧目录。两处都有配置时，新路径优先，程序不会自动合并或覆盖已有文件。迁移时保留原始运行记录并更新当前配置中的环境文件路径。旧目录若是指向新目录的兼容软链接，写入使用新目录，历史副本的绝对路径仍可访问。配置和路径变更后应重新预览任务。

旧配置在首次修改或 `config migrate` 时迁移并备份；`config restore <备份路径>` 先备份当前配置再恢复。

```bash
python3 -B agent-collab member list
python3 -B agent-collab member disable claude
python3 -B agent-collab member enable claude
python3 -B agent-collab member edit claude --label "Claude 工作账号" --account-label company --tags review,work
python3 -B agent-collab member remove claude
python3 -B agent-collab member add claude claude -- claude
python3 -B agent-collab set review --first claude
python3 -B agent-collab set review --order claude,codex
python3 -B agent-collab set review --order default
```

`setup` 记录导入默认值与来源，仅刷新未被用户修改的已导入字段；旧成员和自定义命令保留。删除成员保留删除标记，后续扫描不自动恢复；不会删除登录凭据或历史，需恢复时显式添加。`member edit` 支持 `--label`、`--account-label`、`--login`、`--tags`。`member add ... -- <命令及参数>` 保留后端选项，避免与本工具选项混淆。

`--first` 只调整优先级，默认候选仍会纳入以后发现的成员；`--order` 是明确名单。已有名单时 `first` 必须在其中，二者不能同次设置；各自用 `default` 清除。停用、暂停、本地每日预算、失败冷却是独立约束，`--force` 不绕过停用、暂停和预算。

模型/深度用 `--model`、`--effort` 按次指定，或通过 `set <场景> --for <成员>` 保存。凭据由 CLI 登录系统或成员的私有 `env_file` 管理；配置可用 `env.inherit`、`env.set`、`env.unset` 调整环境，勿把密钥提交到仓库。`daily_calls` / `daily_seconds` 是每成员的本地软预算，不是提供商余额；`account_label` 只是声明，不能证明真实计费账号。

自定义场景放在配置同级 `scenes/`，升级程序不覆盖它们。自定义适配器与场景扩展见 [扩展指南](extend.md)。

## 明确发起批次

```bash
python3 -B agent-collab batch review /你的项目目录 "独立审核改动" \
  --to claude,codex --parallel 2 --account-parallel 1 --json
python3 -B agent-collab batch list --json
python3 -B agent-collab batch status 批次ID
python3 -B agent-collab batch result 批次ID
python3 -B agent-collab batch cancel 批次ID
python3 -B agent-collab batch prune --keep 50 --days 30
```

成员必须不同且显式点名。批次固定同一原始任务、材料与源快照，为每名成员校验独立副本；只读与写任务都使用副本。副本不含 `.git`、常见依赖/缓存、链接与特殊文件，遗漏写入清单；不是完整克隆，也不自动安装依赖。源变化或副本校验失败时不启动子任务。每个子任务保留普通运行 ID 和结果；部分成功记为 `partial_failure`，不会投票、额外调用模型总结或自动合并。分歧和未验证范围保持 `unassessed`，由主助手核实。

审阅文本、来源清单和指纹通过校验过的内部材料包原样传递，不重复生成 diff。包本身最多 64 MiB，正文仍受 8 MiB 限制；实际序列化字节计入快照和副本预算。内部 `--material-bundle` 不接受与 `--diff` / `--material` 混用，`batch` 也不接收它作为用户输入。

默认批内并发 2，同 `account_label` 并发 1，分别由 `--parallel` / `--account-parallel` 调整。相同配置目录下的批次共享 `concurrency.total`（默认 4）与 `concurrency.per_account`（默认 1），缺少账号标签时按成员名分组。**普通单次 `run` 不参与批次并发配额**，不同配置目录也不协调；重叠写目录另按同一运行记录目录检查。

批次准备上限 `batch.prepare_timeout_seconds` 默认 300 秒，全部待排队任务从准备完成起共用 `concurrency.queue_timeout_seconds`（默认 300 秒）。源快照 `batch.max_snapshot_bytes` 默认 256 MiB，快照加所有副本 `batch.max_copy_bytes` 默认 1 GiB。子任务各自使用 `AGENT_CAST_TIMEOUT`；没有整个批次的统一总时限。批次使用新会话，仅 `batch deliberate` 支持 `--expect` 和 `--dry-run`。配置同级 `batches/<ID>/` 保留材料、副本及结果；`batch prune` 显式清理已结束的旧批次与副本。普通 `prune` 先清理批次、再处理单次记录，保留批次引用的子记录；活动/中断、记录不完整、仍有进程/并发占位或包含不安全链接的批次保守保留。

## 文件保护和结果核实

默认只读是提示、适配器权限和事后比对。`--strict-read-only` 仅在本机探测成功的 macOS `sandbox-exec` 上提供项目文件写入保护；Linux、Windows、探测失败时拒绝执行，不降级。写场景或 `--allow-dirty` 与之冲突。

严格模式允许项目外专用临时目录，以及 Claude、Codex、Antigravity 适配器指定的已有账号缓存写入。**网络、凭据读取和账号身份没有隔离**，允许的缓存也可改写；这不是不可信代码的完整隔离环境。ACP 等无缓存写入例外的 CLI 可能因所需写入被拒绝而失败。副本及事后目录比对也不能证明远端无副作用。

`run --json` 的回答不能代替成功判定：同时检查退出码、`status`、`error`、`problems`、`cleanup_errors`、材料和目录核对完整性。`status` / `result` 查看原记录，`cancel` 请求所有者清理自己启动的进程；强杀或断电后会出现 `interrupted`，不自动重放，不能保证子进程已退出。支持的后端可用 `resume <运行ID> <任务>` 续聊，身份/目录变化会拒绝。

运行记录在配置同级 `runs/<ID>/`。POSIX 目录 700、文件 600，macOS 清除并验证扩展 ACL；Windows 已实现回读验证的当前用户专属 DACL，不能建立私有权限时拒绝写入。**本次 macOS 开发环境未执行 Windows 真机 ACL 验证**。运行记录及批次元数据、保留的任务文本、日志尽力脱敏已知秘密。精确任务输入临时文件在收尾时删除，强杀可能残留；源快照、审阅材料和副本仍保留原文。私有权限不等于加密。

批次子进程退出后，标准输出和标准错误共用最多 5 秒收尾时间，且不会超过子任务的外层截止时间。收集异常会在终端和 `children[].output.capture_errors` 中标出输出流和阶段，例如 `stderr:timeout` 表示标准错误未按时收完，`stdout:storage` 表示无法建立标准输出日志。此时即便子运行已成功，批次也会将该成员标为 `guard_failed`。请先核对运行 ID 和日志收集状态，再决定是否重试。没有正常运行记录时，错误摘要不引用子进程的标准错误正文。

默认后端 stdout / ACP 接收总量 8 MiB（`--max-output-bytes` 可改）、日志 8 MiB；ACP 单行 1 MiB、事件 10,000 条和有界队列。超限明确失败并保留有界部分输出。材料正文默认 8 MiB，扫描默认 100,000 项（`--max-scan-files` 可改）；遗漏/超限不标成完整。批次另保留每子进程 stdout/stderr 各 8 MiB，截断会明确标记。

`AGENT_CAST_TIMEOUT` 以分钟限制每次尝试的准备、调用和目录核对；材料/快照另有默认 30 秒协作式期限，清理另有有界等待。预览、回退、排队及清理有各自期限，不是整个命令的硬实时保证。记录包含扫描/内容哈希等阶段用时，阶段有嵌套，ACP 解析包含在模型等待内，不能把所有字段相加。运行中 `status` 显示实际输出字节/最近输出时间；心跳只证明所有者存活，日志在收尾时保存，并非逐 token 展示。`prune --keep 50 --days 30` 显式清理已结束批次及单次记录，保守保留活动/中断记录。

Git 等本地命令使用独立 64 MiB 输出上限，不随模型回答上限缩小。已显式配置的只读回退可跳过启动前冷却或本地预算不足的候选；点名、续聊、写任务仍不自动换人。本地时长耗尽记录为 `local_budget`，不触发提供商失败冷却。超时保留的部分回答仍属失败。

清理保留批次记录直到副本删除完成，可重试保留记录的 `.pruning-*` 目录。旧版缺少记录的非空残片保留并提示，关联运行证据也保留；不猜测删除不明现场。

## 独立研讨

所有场景要求独立判断、注明证据与反证条件，允许有理由地认同或质疑。多人 `batch ask`、`batch plan`、`batch check` 默认根据任务分配互补视角，单次调用和续聊不额外消耗调用。先用 `agent-collab deliberate perspectives` 查看十种视角。可按 `--to` 顺序指定 `--perspectives strategy,user`，或用 `--perspectives shared` 让成员采用共同要求。单人预览和执行可用 `--perspective strategy`。写任务和正式审核批次不分配角色。正式同条件比较继续使用 `case`。

主助手准备两份独立的 UTF-8 文档。任务文件只包含用户目标、已知事实、硬约束和成功标准。初判文件记下自己的判断、理由和改判条件，放在项目以外并保留原件。初判可选，只记录文本的 SHA-256。系统会检查直接重复和文件位置，无法识别材料中改述过的偏好。确保整个源目录适合共享，批次会复制普通文件，包括未受 Git 跟踪的文件。

```bash
agent-collab batch deliberate /项目目录 --task-file /私有目录/question.txt \
  --to claude,antigravity --lead-file /私有目录/lead.txt \
  --perspectives auto --blind --rounds 1 --dry-run --json
# 保持参数不变，将上面的 --dry-run 换成 --expect 和预览返回的 fingerprint。
agent-collab deliberate show "$FIRST_BATCH_ID" --json
agent-collab deliberate decide "$FIRST_BATCH_ID" --file /私有目录/decision.json --lead-file /私有目录/lead.txt
agent-collab deliberate observe "$FIRST_BATCH_ID" --file /私有目录/observation.json
agent-collab deliberate summary --json
```

首轮默认盲评。参与人数为 2 至 26 人，自动分配超过 10 人时会复用视角。研讨使用源目录快照，不接收额外差异和材料参数。需要系统层文件保护时加 `--strict-read-only`，平台不支持会停止。预览显示入口、视角、遗漏、摘要和最大调用数。重跑派发命令会创建新研讨。

仅在允许额外调用和共享观点时，预览与执行都指定 `--rounds 2`。首轮任一成员失败或观点格式不全都会停止。第二轮在同一冻结版本上新建独立会话，以相同标准检验打乱顺序的候选，要求逐一说明支持依据及反证。只转发允许的观点字段，过滤已知署名，不提供主助手初判。自由文本仍可能暴露风格或来源，不提供强匿名保证。每轮有单独的批次 ID 和并发、时间、预算约束。按当前批次 ID 查看状态或取消，取汇总使用首轮 ID。

研讨摘要与裁决存入配置同级的 `deliberations/<首轮批次ID>.json`，包含观点正文和来源，清理原批次不会删除该记录。原始运行和副本仍遵循已有保留策略。主助手核实各轮来源并登记决策，结论保持独立。缺少初判时不能统计纠正主助手的贡献。研讨可用 `eval summary --scene deliberate` 查交付与用量，不进入 `eval compare`。完整文件格式与示例见[决策记录](#决策记录)。

### 决策记录

主助手把 `deliberate show` 中的 `id`、`plan.fingerprint` 和各轮 `responses[].run_id` 填入决策文件。相同原因归并为一项，所有运行都须关联。以下为单轮两成员的合成示例。

```json
{
  "discussion_id": "首轮批次ID",
  "fingerprint": "预览指纹",
  "conclusion": "暂缓全面迁移，先试点",
  "changed": true,
  "reason": "实测超出窗口，需验证分批迁移",
  "findings": [{
    "id": "F1", "sources": ["运行ID一", "运行ID二"], "issue": "全量迁移超出窗口",
    "kind": "correction", "dissent": true, "verdict": "confirmed", "action": "adopt",
    "evidence": "主助手复测同规模样本需八秒，预算为三秒", "reason": "超出上线约束"
  }],
  "predictions": [{
    "id": "P1", "finding": "F1", "claim": "分批迁移可缩短停顿",
    "criterion": "全量回放时最长停顿低于三秒", "due": "2027-06-30"
  }]
}
```

观点类别可选 `known`、`new`、`alternative`、`correction`。缺少初判时 `changed` 和 `dissent` 填 `null`，仅可用 `known` 或 `alternative`。原假设被纠正时要求有异议。事实判断可选 `confirmed`、`refuted`、`unknown`，行动可选 `adopt`、`reject`、`defer`。采纳须有确认依据，未知项保留待定。没有预测时填空数组。首次决策保留原文，重提需追加新证据。

每次 `observe` 只登记一项。用决策输出中的 `decision_digest` 核对原件。

```json
{
  "discussion_id": "首轮批次ID", "decision_digest": "决策摘要",
  "kind": "prediction", "target": "P1", "outcome": "supported",
  "evidence": "核验日回放报告中最长停顿为两秒"
}
```

| kind | target | outcome |
|---|---|---|
| prediction | 到期的预测 ID，按执行机本地日期 | supported 或 refuted |
| impact | decision | improved、unchanged 或 worse |
| blind_spot | 事后发现的共同盲点 ID | confirmed |
| recheck | 原观点 ID | confirmed、refuted 或 unknown，提供新证据 |

`deliberate summary` 依据主助手登记的证据汇总。分数对依次表示分子、分母，分母为零时没有可用观察。已核实异议与假设纠正均按归并观点计数，重审取最新判断。决策改善与预测准确性只用后续观察。成本仅在所有席位都报告费用且有确认新增观点时计算。未解决的分歧、证据质量和未来预测仍须主助手核查。

## 多轮审核

`case` 在同一份代码上收集独立意见，再用新会话复核修复。仅支持只读 `review`，最多一轮发现、一轮复核。每轮由主助手点名成员。先把任务、裁决文件放在源目录以外，避免改变被审代码。每次从输出中取实际 ID 和 `revision`，示例变量均为占位符。

```bash
agent-collab case create /源目录 --task-file /私有目录/task.txt --json
agent-collab case preview "$CASE_ID" --to claude,antigravity --diff HEAD --json
agent-collab case run "$CASE_ID" --plan "$PLAN_ID" --expect "$PLAN_DIGEST" --json
agent-collab case show "$CASE_ID" --round 1 --json
agent-collab case decide "$CASE_ID" --file /私有目录/decision.json --if-rev "$REVISION"
# 在原目录修复，重新取修订号再登记修复说明
agent-collab case decide "$CASE_ID" --file /私有目录/repair.json --if-rev "$REVISION"
agent-collab case preview "$CASE_ID" --to claude --verify "$ISSUE_ID" --diff HEAD --json
agent-collab case run "$CASE_ID" --plan "$NEW_PLAN_ID" --expect "$NEW_PLAN_DIGEST" --json
agent-collab case decide "$CASE_ID" --file /私有目录/verdict.json --if-rev "$REVISION"
agent-collab case close "$CASE_ID" --if-rev "$REVISION" --json
```

只有 `case run` 派发模型，可能消耗额度。预览不读取成员的私有环境文件。建档保留原任务路径与哈希，原文件移动后可给预览和执行另传内容一致的 `--task-file`。执行前会重新核对源目录、输入、计划指纹、修订和配置，任何一项变化都需重新预览。相同计划重复提交返回已有状态。普通只读沿用独立副本和事后检查，要求系统限制写入时在预览加 `--strict-read-only`。

- `--diff A..B` 和 `A...B` 按目标提交重建文件树。遇到不能可靠还原的链接、子模块或大对象会停止。补充文件来自工作区。对未提交改动用 `--diff HEAD`，非 Git 目录可用 `--diff none --material /源目录/具体文件`。复核时另附从首轮冻结树到新树的补丁。仅重新打包、修改时间戳或改写任务无法代替修复。
- 只在首轮允许显式 `--allow-incomplete` 收集不完整线索。复核要求完整输入。多项问题用逗号分隔。主助手核实来源、证据和实际结论，不能把成员预测直接记为修复。检查 `live_source`，当前目录发生变化时重新审核当前版本或说明结案范围。
- `case decide` 输入 UTF-8 JSON，顶层为 `{"schema":"case-decisions/v1","case_id":"…","request_id":"…","changes":[…]}`。各 ID 为 32 位小写十六进制，新请求和新问题可用 `uuid.uuid4().hex` 生成。每项含 `issue_id` 和非空 `evidence` 列表，每条证据包含 `source_digest`、`location`、`method`、`observed`。首次登记再填 `claim_ids`、`root_cause`、`validity`（如 confirmed）和 `action`（如 fix）。修复登记加 `repair`，间接修复附 `relation`，此时仍引用原问题版本。最终裁决用新版本证据，填 `verification` 为 verified、still_open 或 unverified。重复提交同一请求须保留原修订号。
- `case list` 查案件，`case show` 查批次和子运行。原始回答用 `result` 查看。中断后用 `case reconcile 案件ID` 对账，不自动重放。上一轮存在可补跑的失败成员时，按原差异和材料预览，加 `--retry --to 失败成员`，再显式执行。原输入、成员配置或权限有变时会停止。
- 补跑预览和执行前都会核对成员暂停、失败冷却及本地预算。此时拦截不会增加尝试。若排队后才触发限制，子运行保留未启动证据，完成目录核对且没有副作用时可再次补跑。无法证实是否启动的中断仍需人工核实。
- ACP 审核保留完整过程记录，只解析最后一次工具调用后的终答。没有终答的过程文字或 JSON 不算交付。Claude 的纯 API 诊断可从错误记录回查，含评审内容的失败回答保留为线索。
- 结案前所有提议需要登记去向。有缺口需 `--gaps-reason` 说明原因。案件保留在配置目录同级的 `cases` 中。原始代码副本含项目正文，`case archive 案件ID --if-rev 修订号` 删除已关闭案件的专用代码树，保留事件及摘要，后续 `prune` 才能清理对应批次和子运行。旧版本清理工具不识别新引用，请分开配置目录。

## 协作效果评估

`eval` 只在本机计算已有记录的交付情况、耗时、用量和新增发现。不会启动模型、修改路由或替用户选择成员。先构建私有 SQLite 索引，再按同一时间截面分析。新记录或裁决需要重新构建才会进入结果。更改或清理历史后，旧索引可能失效。

本次 0.5.0 修复更新了私有索引格式。使用过初版索引时请重新运行 `eval build`。当前截面会核对运行心跳和批次所有者，显式 `--as-of` 截面只按当时的记录判断。计划席位按原定成员统计，跳过者不产生调用。原批次副本上的普通咨询追问可计交付，讨论旧代码仍不能确认修复。

```bash
agent-collab eval build
agent-collab eval summary --scene review --group-by member --json
agent-collab eval compare --baseline claude,codex --add antigravity --paired
agent-collab eval explain --case "$CASE_ID" --issue "$ISSUE_ID" --json
```

可用 `eval build --as-of 2026-12-12T18:00:00+08:00` 回看仍有原始记录的截面。筛选使用带时区的 `--from` 和 `--until`，按案件首次派发时间纳入起点、排除终点。汇总可按成员、工具、报告模型、场景、轮次目的分组。未报告费用不会填零。启动、首次交付、补跑后最终交付分别计数。

组合比较只取同源、独立、完整交付、逐项已核实的首轮首次尝试。检查严格配对数、排除原因和费用覆盖率。复核结论按成员和同一代码版本与独立证据比对。旧版本记录用于描述运行情况。缺少可比证据时保留原选择。仓库的 `docs/design/evaluation-example.json` 可配合 `eval check --fixture` 离线复算，演示结果不能解释真实助手的表现。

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
python3 -B agent-collab release-write 运行ID /原项目目录 --confirm-stopped
```

命令检查原目录、有效且已过期的心跳、运行所有者及记录中可见的后端进程。新记录还校验目录的设备号与文件编号。旧记录可能缺少后端进程信息，必须人工核对。批次副本、进程仍活跃或无法核实的记录会被拒绝。成功后保留 `interrupted`，单独登记 `write_released=true`，不结束进程、不重跑、不清除记录或返还强制中断的预算。若心跳再次变化，原确认失效，需重新核实。

## 协作状态导出

当前主助手继续负责时，正常派发和收回结果。用户要求换会话、换模型或更换主助手时，由独立技能 `project-handoff` 保存进度。没有协作任务也能单独交接。单纯邀请评审不保存交接包。

主助手可以在本机按项目查询。下面的命令不调用模型、不执行项目脚本、不修改案件或运行状态。

```bash
./agent-collab export --project "$project" --open --json
./agent-collab export --project "$project" --ref "batch:$batch_id" --ref "run:$run_id" --json
```

- `--project` 填实际派发时使用的项目或 worktree 根目录。使用独立配置时，沿用原来的 `AGENT_CAST_CONFIG`。子任务运行在批次副本时，用原目录和批次编号。跨项目汇编的研讨副本单独查询，不将其他项目的编号强行绑定到当前项目。
- 指定一个或多个 `--ref`，支持 `run:ID`、`batch:ID`、`case:ID`、`discussion:ID`。ID 为 32 位小写十六进制。研讨进行中使用批次 ID，首轮结束、研讨记录写入后可用首轮批次 ID 查询研讨。
- 未记下编号时，`--open` 查询当前记录目录，筛选本项目仍在运行或中断未解除的单次任务及批次、开放案件和未裁决研讨。这里只列有持久记录的协作，不能据此断定没有其他进程或写入者。已知已结束的任务要用 `--ref`。
- 输出 `agent-collab/status-v1` JSON，包含项目、存储目录摘要、观察时间及各条记录的状态。批次附成员、子运行 ID 和状态，研讨附裁决标志和可用的初判摘要。没有任务正文、模型答复、授权、会话令牌或环境配置。状态为 `succeeded` 也需要主助手另行核实结论。
- 退出码 2 表示查询不完整。指定记录缺失、不可读或项目不匹配时返回 `unavailable`。发现模式遇到无法归属的坏记录会标记 `complete=false`。不把缺失当作失败后可重试的许可。

需要交接时，主助手将受信任的本机入口绝对路径传给交接工具的 `save --collab-cli`，逐条用 `--ref` 选择需要的协作。接手时先离线 `verify`，再用 `verify --collab-cli` 比对。原件在手时用 `--lead-file` 核对初判。记录摘要和结论后再决定是否有必要继续工作。仅查询使用 `batch status`、`case show`、`deliberate show` 等命令。`case reconcile` 会写记录，`resume` 会发起模型调用。

## 离线安装与恢复

技能名为 `agent-collab`。在各助手的技能目录中创建同名软链接，直接指向包含 `SKILL.md` 的仓库根目录。使用软链接时，工作区修改会同步生效，已打开的会话可能需要重新加载技能。

如需独立的离线副本，在完整源码仓库根目录执行下列命令。先创建输出目录。

```bash
python3 -B ac_package.py build . /私有临时目录/agent-collab-0.8.0.zip
python3 -B ac_package.py verify /私有临时目录/agent-collab-0.8.0.zip
python3 -B ac_package.py install /私有临时目录/agent-collab-0.8.0.zip /私有临时目录/agent-collab
python3 -B /私有临时目录/agent-collab/agent-collab --help
python3 -B ac_package.py recover /私有临时目录/agent-collab
python3 -B ac_package.py rollback /私有临时目录/agent-collab
```

已安装包中的 `ac_package.py` 也支持 `verify`、`install`、`recover`、`rollback`；`build` 需要完整仓库。先在临时目标验证，再安装到明确的技能目录；不要直接覆盖当前正在使用的版本。目标父目录须存在，目标不能是软链接。相同源文件生成确定性 ZIP，清单校验哈希/大小/模式和依赖；不包含个人配置、凭据或运行记录，哈希不能认证发布者。

安装采用私有暂存和带事务记录的两次重命名，期间目标可能短暂不存在；中断后 `recover` 恢复或完成事务。替换已有目录才有旧版可供 `rollback`，首次安装无旧版时会拒绝回滚。回滚保留被替换版本；备份被改动时拒绝恢复。保留目标旁的备份/事务/回滚记录。安装和程序回滚不修改个人配置；配置恢复另用 `config restore`。独立安装的离线副本需要重新安装才能更新。

## 工具兼容与来源

注册表包含 Codex、Claude Code、Antigravity、ZCode、OpenClaw，以及 Gemini CLI、Grok Build、OpenCode、Hermes、pi-acp、DeepSeek Harness、CodeBuddy、Qwen、Kimi、MiniMax 的 ACP 启动声明。**登记或可执行文件存在，不等于当前版本及账号已验证**；上游 `tested` 字段不是本版复测结论。

离线测试使用模拟 CLI。真实会话只回复 `OK` 可以证明文本往返成功，工具调用需要单独验收。

### DSH 工具调用验收

以下 macOS/Linux 示例假设 DSH 已安装本技能，成员名为 `deepseek`，启动命令使用 `dsh --profile acp`。先核对 `doctor` 和预览中的成员、`acp-stdio` 渠道、`ui_fallback: false`、只读权限与空回退列表。只读由提示和事后目录检查约束。

```bash
./agent-collab doctor
probe_dir="$(mktemp -d)"
python3 -B -c 'import secrets; print("acp-demo-" + secrets.token_hex(8))' > "$probe_dir/acp-probe.txt"
probe_task='只做两件事。先使用 Skill 工具加载 agent-collab，不执行技能中的命令，不转派。然后用 Shell 工具仅执行 cat acp-probe.txt。禁止修改文件或联网。最后一条消息只返回文件中的单行内容，工具不可用则如实说明。'
./agent-collab preview ask "$probe_dir" "$probe_task" --to deepseek --json
```

获得真实调用授权后再执行下一步。替换预览指纹，保持同一终端中的变量不变。此步骤调用一次 DSH，可能消耗额度。

```bash
./agent-collab run ask "$probe_dir" "$probe_task" --to deepseek --expect 预览指纹 --json
cat "$probe_dir/acp-probe.txt"
```

要求状态为 `succeeded`，`result.events` 中可见 Skill 和 Shell 的工具事件，`result.backend_reported_status` 为 `end_turn`，`result.final_answer` 与随机值一致。工具调用和更新可共用一个 ID，按 ID 区分不同调用。核对 `change_check_complete` 为真，`changes`、`problems`、`cleanup_errors` 均为空。验收后可删除本次生成的文件及空临时目录。

### 来源

本项目基于 [KKKKhazix/khazix-skills 的 agent-cast](https://github.com/KKKKhazix/khazix-skills/tree/main/agent-cast)，原始提交 `d7d6b2b20e6372e9be012d57897b7113d49b4f96`，上游原有代码保留 MIT 授权与版权声明。SnowPeakAILab 的原创部分采用 MITNC-1.1 + Commons Clause 1.0。源码根目录及发布包均附完整许可 `LICENSE` 和来源记录 `UPSTREAM.json`。交接技能另行安装。
