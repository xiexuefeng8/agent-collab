# 0.5.0 与 0.6.0 协作效果评估

`agent-collab eval` 在本机回答三个问题。计划的任务交付了多少？多一位审核者找到了哪些额外问题？这些结论有多少获得过独立核实？

0.6.0 增加[独立研讨](../references/usage.md#独立研讨)。`eval summary --scene deliberate` 描述每轮运行能否交付结构完整的回答。`deliberate summary` 单独读取主助手的裁决和后续观察，统计多少不同意见得到证据支持、多少已拒绝提议后来被确认，以及预测是否应验。前者来自最近一次构建的索引，后者来自当前本地记录。不同视角有不同指令，研讨不纳入同条件的审核配对。可用下方合成数据在本机复算。

全部命令都不启动模型，不调整成员顺序。默认输出中文摘要，增加 `--json` 可查看统计分母、排除原因和证据编号。

## 先用合成样例体验

在仓库根目录运行。命令只读[样例文件](design/evaluation-example.json)，不会读取或覆盖个人评估索引。安装包用户可以显式传入仓库中样例的完整路径。

```bash
sample=docs/design/evaluation-example.json
./agent-collab eval check --fixture "$sample"
./agent-collab eval summary --fixture "$sample" --scene review --group-by member
./agent-collab eval compare --fixture "$sample" --baseline A,B --add C --paired
./agent-collab eval explain --fixture "$sample" --case T2 --issue I3 --json
```

`check` 独立复算文件中约定的 A、B、C 组合，与 `expected` 逐项比较。其他命令直接使用样例中的观测数据。合成输入必须是标记了 `synthetic=true` 的 v1 样例，输出始终带合成标识。样例没有真实派发时间，使用日期筛选会排除这些案件。

| 观察范围 | 样例结果 | 如何读 |
|---|---|---|
| 全部三项任务 | 9 个计划席位，8 个完整交付 | B 在 T3 超时，这次失败计入交付统计 |
| T1 和 T2 的共同完整样本 | A+B 确认 4 项，加入 C 后确认 5 项 | T2 的 I3 是新增问题，增幅 1/4。T3 未进入比较 |
| 首轮费用 | 5/9 次调用有记录，已知小计 0.35 美元 | T2 的 C 缺少费用，不能计算每项新增发现的平均费用 |
| 复核判断 | 两次“已修复”中有一次仍可复现，另有一条未验证 | 可用 `eval explain --fixture "$sample" --case T1 --issue I2` 追查 |

`summary` 按成员统计提议。JSON 的 `verification_by_member` 单列每位成员的复核一致率、误判修复和缺失参照。对同一问题和代码版本，采用该成员首次完整交付且可解析的复核判断。首次失败的占位记录不会遮住补跑，已交付的明确“无法判断”仍会保留。同一成员对同一根因重复报告只计一次，不同成员分别保留贡献。`compare` 在相同案件中对已确认问题取并集。因此汇总表里的成员提议数与组合发现数可能不同。这个样例只演示口径，不能据此判断真实模型优劣。

## 在本地历史上运行

先建立索引，再连续读取同一截面的报告。下面的成员名要换成本机历史中的别名。只读汇总不要求当前仍启用这些成员。

本次修复将私有 SQLite 索引更新到第 2 版。遇到旧索引会提示运行 `eval build`，原始运行、批次和案件记录不变。默认重建时核对运行心跳和批次所有者。显式指定 `--as-of` 时依照当时的记录，保留截面内已经对账的中断时间，不用今天的进程状态推断历史。

```bash
./agent-collab eval build
./agent-collab eval summary --group-by scene
./agent-collab eval summary --scene review --group-by member --json
./agent-collab eval compare --baseline claude,codex --add antigravity --paired --json
./agent-collab eval explain --case 案件编号 --issue 问题编号 --json
```

1. 先看 `index_errors`、计划席位、实际启动、启动未知、进行中和材料状态。索引异常、遗漏和无法对账的记录会限制解释范围。
2. 在 `compare` 中查看 `paired_cases`、`excluded`、`gain_by_case` 和 `exclusive`。后两项分别说明新成员额外发现的问题，以及从当前组合移除任一成员会失去的独有发现数。排除原因可重叠。
3. 从 `gain_by_case` 选择一组案件和问题编号交给 `explain`。报告按轮次列出源摘要、裁决、尝试、关联提议和复核判断。只指定案件会展示所有问题。用 `case show` 核对原始证据，必要时再按运行编号查看 `result`。

`build` 在当前配置文件同级的私有 `evaluation/index.sqlite3` 中重建索引。索引保留分类、编号、摘要和读数，不复制任务原文、回答或日志。后续新增记录需要再次构建才能进入报告。索引不存在、源记录已删除或引用失效时，先检查原始记录并重建。清除索引不会触发调用或改写历史。不同配置若放在同一目录中，会共用该目录下的运行历史与索引。

## 固定统计时间和样本

```bash
./agent-collab eval build --as-of 2026-12-12T18:00:00+08:00
./agent-collab eval summary --scene review --purpose discovery \
  --from 2026-12-01T00:00:00+08:00 --until 2026-12-12T18:00:00+08:00 --json
```

- `--as-of` 是重建时读取的历史截面。默认使用本机当前时间。每次重建替换当前索引。如需回到最新截面，再执行一次无时间参数的 `eval build`。历史可复现性依赖仍保留的原始记录。
- `summary` 和 `compare` 可用 `--from` 与 `--until` 按案件首次正式派发时间筛选，含起点、不含终点。筛选保留截至索引时间已登记的后续复核。缺日期的案件单列为 `excluded_undated_cases`。时间需包含时区。JSON 使用 Unix 秒，另附 `as_of_utc`。
- `summary --scene` 可选 `ask`、`plan`、`check`、`review`、`work`、`deliberate`。省略时汇总全部六个场景。研讨按每轮实际派发计数，查看独立判断的核实结果请用 `deliberate summary`。
- `summary --group-by` 可选 `member`、`model`、`tool`、`scene`、`purpose`。模型分组使用实际报告的模型组合、请求深度及配置指纹。无报告时保留 unknown。可选 `--purpose discovery|verification|legacy`，分别查看首轮发现、复核或普通运行与旧批次。
- `compare` 始终严格配对，`--paired` 可显式标明这一选择。首版只比较 `review` 场景。逐项确认、材料完整、输入一致和指定成员独立完成首轮首次尝试都是必要条件。超时后补跑成功可以恢复最终交付，仍然保留首次失败。普通运行和旧批次可提供可靠性统计，无法单凭历史回答补出可比证据。

## 解释边界

比较结果的 `discovery_cases` 统计筛选范围内的全部首轮。至少计划了一名目标成员的案件进入 `planned_cases`，其中缺少其他目标成员的案件仍列入 `excluded`。完全无关的案件编号单列在 `unrelated_cases`。因此相关计划数等于严格配对数加被排除的案件数。一个案件可能有多项排除原因。

只读回退保留原计划席位，实际启动和费用归实际执行者。启动前跳过的候选及原因可在 `eval explain` 的 `skipped_candidates` 中查看，跳过者不会增加调用次数。旧记录能证明是替补却找不到原计划成员时，计划归入 `unknown`。原批次副本上的 `ask` 追问按自身结果计算，讨论旧审核材料不算新版本复核。

ACP 审核只使用终答。工具调用前的过程消息可回查，不能作为明确无发现的证据。对非结构化或部分回答做过人工归并后，`explain` 可以按问题编号追溯提议，仍须通过解析和完整交付检查才能计入严格比较。

交付率以已终结的计划席位为分母。启动后成功率采用实际启动且已终结的尝试。费用仅统计明确报告的美元数，缺失时展示已知小计与覆盖数。CLI 进程启动次数不能代替提供商实际账单。并行批次的等待时长不能用成员耗时相加。

严格配对只能说明共同可比样本中增加了多少经核实的问题。另看排除比例、问题严重性和独立复核结果，避免把延迟裁决或未成功交付的任务忽略掉。少于 10 组独立改动时仅列观察值。更详细的口径见[评估设计](design/0.5.0-evaluation.md)。
