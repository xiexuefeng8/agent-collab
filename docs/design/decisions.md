# 审核提议、修复说明和复核裁决

以训练集和 OOT 时间窗口重叠为例。两位审核者指出同一错误，主助手复现后登记一次问题，并在原项目修复。复核时只带上已确认的问题、证据和修复说明。主助手仍需在复核对应的新版本上独立核查，才能确认修复。

下面的 ID 和摘要全部为示例。实际使用时，请从本机 `case show` 结果中复制案件 ID、提议 ID、源摘要和当前修订号。为新问题和新请求分别生成 32 位小写十六进制 ID，例如运行 `python3 -c 'import uuid; print(uuid.uuid4().hex)'`。同一次导入的重试使用原请求 ID、原内容和原修订号。将这些文件放在项目目录之外，避免把审核记录误当作源码改动。不要把口令、凭据或私有路径写入证据或修复说明。

## 1. 读取原始提议

```bash
agent-collab case show "$CASE_ID" --json
```

每次尝试记录 `claim_ids`。到案件的 `claims` 对象中按 ID 查看摘要、原尝试、成员、轮次、源摘要和提议序号。需要查证正文时，从对应尝试取得运行 ID，再执行 `agent-collab result "$RUN_ID" --json`。同一文件可以有多个根因，多位成员报告同一根因时也会保留各自提议。

| 解析状态 | 含义与处理 |
|---|---|
| `parsed` | 结构符合要求。仍需独立核实每项意见 |
| `no_findings` | 首轮明确报告没有发现问题。只覆盖本轮声明的审核范围 |
| `empty` | 没有有效回答。不能推断未发现问题 |
| `unparsed` | 无法完整解析。编号列表按条保留人工线索，其他文本保留一条摘要。请读原文逐项核对，并说明未能完整解析的限制 |
| `partial` | 只留下片段，或此次尝试没有完整交付。即使文本中含有已修复的断言，也不能直接作为复核结果 |

程序会要求成员返回 JSON，通常无需用户编写。首轮格式例如

```json
{
  "claims": [
    {"location":"src/split.py:42","severity":"high","summary":"训练截止日包含 OOT 首日，首日记录同时进入两份样本"}
  ],
  "verifications": []
}
```

## 2. 归并并裁决

每份导入文件使用 UTF-8 JSON。一次可以改动多个不同问题。整组校验通过才写入。以下三次导入分别使用独立文件，每次都先读取最新修订号，将它作为 `--if-rev` 的值。

```bash
agent-collab case decide "$CASE_ID" --file decision.json --if-rev "$REVISION"
```

`decision.json` 中的两条提议必须来自同一轮。证据要写清来源版本、相对路径和定位、核查方法及实际结果。下例的 `source_digest` 使用首轮源摘要。

```json
{
  "schema": "case-decisions/v1",
  "case_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "request_id": "dddddddddddddddddddddddddddddddd",
  "changes": [
    {
      "issue_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "claim_ids": ["cccccccccccccccccccccccccccccccc", "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"],
      "root_cause": "训练集上界错误地包含 OOT 首日",
      "severity": "high",
      "validity": "confirmed",
      "action": "fix",
      "evidence": [
        {
          "source_digest": "1111111111111111111111111111111111111111111111111111111111111111",
          "location": "src/split.py#train_mask",
          "method": "test_oot_first_day_excluded",
          "observed": "首日样本同时命中训练集与 OOT"
        }
      ]
    }
  ]
}
```

| `validity` | 可用的 `action` | 影响 |
|---|---|---|
| `confirmed` 属实 | `fix`、`defer`、`accept_risk`、`no_action`、`undecided` | 延期、接受风险或决定不处理时必须加上 `reason`。延期保留有效发现 |
| `refuted` 误报 | `no_action` | 保留否定它的反例或复现结果 |
| `inconclusive` 证据不足 | `undecided`、`defer` | 证据中记录已试的方法、缺失条件，延期需补 `reason` |
| `pending` 待核 | `undecided` | 保留已检查的范围和阻碍，不能计作已裁决 |

`severity` 取 `high`、`medium`、`low` 或 `unknown`，省略时按未知处理。每组修改、每个问题的提议和每份证据列表分别上限 128 项。若要拆分，在同一次导入中分别列出原问题和新问题各自完整的提议列表。若要合并，在目标问题列出归并后的全部提议，并为旧问题添加一项只含 `issue_id` 和 `merge_into` 的变更，后者填写目标问题 ID。提议不能遗漏或同时分给两个问题。

重写裁决会重新确定修复状态，之前的版本仍可从事件历史追查。已派发复核的目标保留原裁决和修复说明。复核中发现的新问题另建 ID，使用新一轮的源摘要。

## 3. 登记修复

在原项目修复后，用 `fix.json` 登记修复说明。此时新快照尚未派发，`source_digest` 仍指原始复现所依据的版本。修复说明应包含改动位置和预期表现。若修复落在另一个文件，补充 `relation`，说明调用关系、修改路径或能够验证关联的测试。

```json
{
  "schema": "case-decisions/v1",
  "case_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "request_id": "ffffffffffffffffffffffffffffffff",
  "changes": [
    {
      "issue_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "repair": "train_mask 改为严格小于 OOT 起始日，首日应仅进入 OOT",
      "evidence": [
        {
          "source_digest": "1111111111111111111111111111111111111111111111111111111111111111",
          "location": "src/split.py#train_mask",
          "method": "test_oot_first_day_excluded",
          "observed": "原版首日样本同时命中两份样本，以此为回归用例"
        }
      ]
    }
  ]
}
```

```bash
agent-collab case decide "$CASE_ID" --file fix.json --if-rev "$REVISION"
agent-collab case preview "$CASE_ID" --verify "$ISSUE_ID" --to claude --diff HEAD --json
```

检查预览中的版本差异、目标问题和遗漏。确认范围后，按预览中的计划 ID 和指纹执行 `case run`。派发可能产生实际模型费用。

## 4. 记录独立验证与结案

复核成员对每个目标分别给出 `fixed`、`still_open` 或 `unverified`。例如

```json
{
  "claims": [],
  "verifications": [
    {
      "issue_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "prediction": "fixed",
      "evidence": "train_mask 已改为严格小于，等值不再落入训练窗口"
    }
  ]
}
```

主助手在对应版本独立运行边界测试后，使用 `verdict.json` 记录结果。这里的 `source_digest` 必须是**复核轮的新源摘要**。仍可复现时用 `still_open`，条件不足时用 `unverified`。使用 `verified` 还要求材料完整，至少有一次完整交付给出了明确判断。模型的预测保留原值，独立核实后的判断单独记录，二者不一致也可追查。

```json
{
  "schema": "case-decisions/v1",
  "case_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "request_id": "99999999999999999999999999999999",
  "changes": [
    {
      "issue_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "verification": "verified",
      "evidence": [
        {
          "source_digest": "2222222222222222222222222222222222222222222222222222222222222222",
          "location": "src/split.py#train_mask",
          "method": "在新版本执行 test_oot_first_day_excluded",
          "observed": "首日只进入 OOT，训练集与 OOT 交集为空"
        }
      ]
    }
  ]
}
```

```bash
agent-collab case decide "$CASE_ID" --file verdict.json --if-rev "$REVISION"
agent-collab case show "$CASE_ID" --json
agent-collab case close "$CASE_ID" --if-rev "$NEW_REVISION"
```

结案前至少执行过一次审核，所有派发均结束，每条提议都要有处理记录。仍有未核项、未解析的回答、材料遗漏或缺失的交付时，必须说明限制并以 `closed_with_gaps` 结案。即使人工核实了自由文本提议，也要保留解析缺口。正常结束且无缺口时记为 `closed_verified`。两种结果都只针对已记录的版本和声明的检查范围。

例如，成员超时未交付且决定终止本次审核时，核对当前修订号后可以执行

```bash
agent-collab case close "$CASE_ID" --if-rev "$REVISION" --gaps-reason "第二位成员超时，此次只核对了第一位成员的意见"
```
