"""Read-only evaluation views over one explicit local snapshot or a synthetic fixture."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3

import ac_eval_store as store
import ac_metrics as metrics
from ac_request import read_text


HELP = """离线评估，不启动模型。先运行 build，后续报告读取同一份本地索引。
  agent-collab eval build [--as-of 时间]
  agent-collab eval summary [--scene 场景] [--group-by member|model|tool|scene|purpose]
                            [--purpose discovery|verification|legacy]
  agent-collab eval compare --baseline 成员一,成员二 --add 新成员 [--scene review] [--paired]
  agent-collab eval explain --case 案件ID [--issue 问题ID]
  agent-collab eval check --fixture 合成样例.json
所有命令支持 --json。summary、compare 和 explain 可用 --fixture 指定合成数据。
summary 和 compare 可按首次派发时间筛选 [--from 起点] [--until 终点]，含起点、不含终点。
时间使用带时区的 ISO 8601 格式，例如 2026-12-12T18:00:00+08:00。"""
OPTIONS = {
    "build": ("--as-of",),
    "summary": ("--fixture", "--scene", "--group-by", "--purpose", "--from", "--until"),
    "compare": ("--fixture", "--scene", "--baseline", "--add", "--from", "--until"),
    "explain": ("--fixture", "--case", "--issue"),
    "check": ("--fixture",),
}
REQUIRED = {"compare": ("baseline", "add"), "explain": ("case",), "check": ("fixture",)}
EXCLUSIONS = {
    "ambiguous_first_attempt": "首次尝试重复", "missing_first_attempt": "缺少首次尝试",
    "missing_input_digest": "缺少输入摘要", "incomplete_materials": "材料不全",
    "not_independent": "不满足独立审核条件", "not_delivered": "未完整交付",
    "input_mismatch": "输入无法核对", "unparsed": "提议未完整解析", "undecided": "尚未裁决",
}


def _timestamp(value):
    if value is None:
        return None
    try:
        if not re.fullmatch(r"\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d(:\d\d(\.\d{1,6})?)?(Z|[+-]\d\d:[0-5]\d)", value):
            raise ValueError
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        # Check renderability before build replaces any existing index.
        datetime.fromtimestamp(stamp, tz=timezone.utc)
        return stamp
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("时间需要包含日期、时刻和时区，例如 2026-12-12T18:00:00+08:00") from exc


def _parse(args, api):
    command, rest = args[0], list(args[1:])
    if command not in OPTIONS:
        raise ValueError(HELP)
    opts = api.options(rest, *OPTIONS[command])
    flags = api.flags(rest, "--json", *(["--paired"] if command == "compare" else []))
    if rest or any(not value.strip() for value in opts.values()):
        raise ValueError(HELP)
    for key in REQUIRED.get(command, ()):
        if key not in opts:
            raise ValueError(f"eval {command} 需要 --{key}")
    if command == "summary":
        if opts.setdefault("group_by", "member") not in ("member", "model", "tool", "scene", "purpose"):
            raise ValueError("--group-by 支持 member、model、tool、scene 和 purpose")
        if "purpose" in opts and opts["purpose"] not in ("discovery", "verification", "legacy"):
            raise ValueError("--purpose 支持 discovery、verification 和 legacy")
        if "scene" in opts and opts["scene"] not in ("ask", "plan", "check", "review", "work", "deliberate"):
            raise ValueError("--scene 支持 ask、plan、check、review、work 和 deliberate")
    if command == "compare":
        if opts.setdefault("scene", "review") != "review":
            raise ValueError("严格配对仅支持 review 场景")
        opts["baseline"] = [name.strip() for name in opts["baseline"].split(",")]
        members = opts["baseline"] + [opts["add"]]
        if len(set(members)) != len(members) or not all(api.MEMBER_NAME_RE.fullmatch(m) for m in members):
            raise ValueError("请指定不同的基线成员和一名新增成员")
        opts["paired"] = True
    for key in ("from", "until", "as_of"):
        if key in opts:
            opts[key] = _timestamp(opts[key])
    if "from" in opts and "until" in opts and opts["from"] >= opts["until"]:
        raise ValueError("--from 必须早于 --until")
    return command, opts, "json" in flags


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复的 JSON 字段")
    return result


def _finite_number(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("需要有限数值")
    return number


def _fixture(filename):
    try:
        path = Path(filename).expanduser()
    except RuntimeError as exc:
        raise ValueError("无法解析样例路径") from exc
    if path.is_symlink() or not path.is_file():
        raise ValueError("--fixture 需要普通 JSON 文件")
    try:
        data = json.loads(read_text(path), object_pairs_hook=_unique_fields,
                          parse_constant=_finite_number, parse_float=_finite_number)
    except (ValueError, RecursionError) as exc:
        raise ValueError("合成样例须为不超过 8 MiB 的 UTF-8 JSON") from exc
    if not (isinstance(data, dict) and data.get("synthetic") is True and
            data.get("schema") == "ac-evaluation-design-fixture/v1"):
        raise ValueError("--fixture 仅接受标记 synthetic=true 的 v1 合成样例")
    if not isinstance(data.get("cases"), list) or not isinstance(data.get("verification_items"), list):
        raise ValueError("合成样例缺少 cases 或 verification_items 数组")
    return data


def _select(data, opts):
    """Assign all rounds to the cohort of the first dispatch, including verification."""
    start, end = opts.get("from"), opts.get("until")
    purpose, scene = opts.get("purpose"), opts.get("scene")
    allowed, undated = set(), set()
    rows = []
    for row in data["cases"]:
        if scene and row.get("scene") != scene:
            continue
        cid = row["case_id"]
        if start is not None or end is not None:
            t = row.get("first_dispatched_at", row.get("dispatched_at"))
            if t is None:
                undated.add(cid)
                continue
            if (start is not None and t < start) or (end is not None and t >= end):
                continue
        allowed.add(cid)
        if not purpose or row["purpose"] == purpose:
            rows.append(row)
    checks = [v for v in data.get("verification_items", [])
              if purpose in (None, "verification") and v["case_id"] in allowed]
    return dict(data, cases=rows, verification_items=checks), len(undated)


def _project(row, fields):
    return {key: row[key] for key in fields if key in row}


def _explain(data, case_id, issue):
    """Restrict the report to IDs, digest references, execution facts and labels."""
    rounds = []
    found = False
    for row in data["cases"]:
        if row["case_id"] != case_id:
            continue
        view = _project(row, ("round_no", "scene", "purpose", "revision", "plan_id",
                              "source_digest", "review_input_digest", "dispatched_at",
                              "first_dispatched_at"))
        for key in ("issue_verdicts", "issue_actions", "issue_severities"):
            view[key] = {i: value for i, value in row.get(key, {}).items() if not issue or issue == i}
        found |= issue in view["issue_verdicts"]
        view["attempts"] = []
        for attempt in row["attempts"]:
            item = _project(attempt, ("attempt_id", "attempt_no", "slot_id", "batch_id", "run_id",
                                      "member", "planned_member", "plan_id", "parse_status", "backend_started",
                                      "status", "delivered", "wall_seconds", "skipped_candidates",
                                      "perspective", "judgment_digest",
                                      "cost_usd", "comparable_input", "complete_materials", "admissible_answer"))
            claims = attempt.get("claim_ids") or []
            ids = attempt.get("claim_issue_ids")
            if ids is None:
                ids = [None] * len(claims)
            item["claims"] = [{"claim_id": claims[k] if k < len(claims) else None, "issue_id": i}
                              for k, i in enumerate(ids) if not issue or i == issue]
            found |= bool(item["claims"])
            view["attempts"].append(item)
        rounds.append(view)
    checks = [_project(v, ("round_no", "issue_id", "member", "attempt_id", "attempt_no", "source_digest",
                           "delivered", "prediction", "independent_label"))
              for v in data.get("verification_items", [])
              if v["case_id"] == case_id and (not issue or v["issue_id"] == issue)]
    if not rounds or (issue and not (found or checks)):
        raise ValueError("当前截面未找到该案件或问题，请核对 ID 和索引时间")
    return {"case_id": case_id, "issue_id": issue, "rounds": rounds, "verification_items": checks}


def _report(command, opts, api):
    if command == "build":
        data = store.build(api, as_of=opts.get("as_of"))
    elif "fixture" in opts:
        data = _fixture(opts["fixture"])
    else:
        data = store.load(api)
    synthetic = "fixture" in opts
    if not synthetic and data.get("synthetic") is not False:
        raise ValueError("索引标记异常，请重新执行 eval build")
    stamp = None if synthetic else data["as_of"]
    report = {"schema_version": 1, "command": command, "metrics_version": 1, "model_calls": 0,
              "source": "fixture" if synthetic else "index", "synthetic": synthetic,
              "filters": {k: v for k, v in opts.items() if k != "fixture"},
              "as_of": stamp, "as_of_utc": None if stamp is None else datetime.fromtimestamp(
                  stamp, tz=timezone.utc).isoformat(),
              "index_errors": [] if synthetic else data.get("errors", [])}
    if command == "build":
        report.update(cases=len({r["case_id"] for r in data["cases"]}), rounds=len(data["cases"]),
                      attempts=sum(len(r["attempts"]) for r in data["cases"]),
                      verification_items=len(data["verification_items"]))
    elif command == "check":
        report.update(metrics.check_fixture(data))
    elif command == "explain":
        report.update(_explain(data, opts["case"], opts.get("issue")))
    else:
        selection, report["excluded_undated_cases"] = _select(data, opts)
        if command == "summary":
            report.update(metrics.summary(selection, scene=opts.get("scene"), group_by=opts["group_by"]))
        else:
            report.update(metrics.compare(selection, opts["baseline"], opts["add"], scene="review"))
    return report


def _fraction(pair):
    numerator, denominator = pair
    return f"{numerator}/{denominator}" if denominator else "无可比样本"


def _percentage(ratio):
    return "无法计算" if ratio is None else f"{ratio:.1%}"


def _amount(value):
    return "未知" if value is None else f"${value:.6g}"


def _human(report):
    if report["synthetic"]:
        print("【合成样例】仅演示统计方法")
    else:
        print(f"本地索引截至 {report['as_of_utc']}")
    if report["index_errors"]:
        print(f"索引有 {len(report['index_errors'])} 条异常记录，请用 --json 查看原因")
    if report.get("excluded_undated_cases"):
        print(f"缺少首次派发时间，已排除 {report['excluded_undated_cases']} 项")
    cmd = report["command"]
    if cmd == "build":
        print(f"已重建索引  案件 {report['cases']}  轮次 {report['rounds']}  "
              f"尝试 {report['attempts']}  复核判断 {report['verification_items']}")
    elif cmd == "check":
        d = report["actual"]["discovery"]
        print(f"样例复算通过  交付 {d['delivered']}/{d['planned']}  配对 {len(d['paired_cases'])}  "
              f"新增 {d['increment_C_over_AB']}  增幅 {_percentage(d['relative_increment'])}")
    elif cmd == "summary":
        t, verification = report["total"], report["verification"]
        if not t["planned"] and not (verification["unverified"] or verification["missing_reference"]
                                    or verification["agreed_over_labeled_predictions"][1]):
            print("当前截面和筛选范围内没有评估记录")
            return
        print(f"按 {report['filters']['group_by']} 分组  交付/终结席位  计划  启动  启动未知  已确认提议/已裁决提议  已知费用/总费用")
        for name, group in [("合计", report["total"]), *report["groups"].items()]:
            q = group["quality"]
            print(f"{name}  {group['delivered']}/{group['terminal']}  {group['planned']}  {group['started']}  "
                  f"{group['start_unknown']}  {q['confirmed']}/{q['confirmed'] + q['refuted']}  "
                  f"{_amount(group['known_cost_usd'])}/{_amount(group['total_cost_usd'])}")
        print(f"首次交付 {t['first_delivered']}  进行中 {t['active']}  状态未知 {t['unknown']}  "
              f"待裁决提议 {t['quality']['pending']}  未解析 {t['quality']['unparsed']}")
        for key, label in (("batch", "批次等待"), ("wall", "尝试耗时")):
            times = t["seconds"][key]
            if times["observations"]:
                print(f"{label}中位数 {times['median']:.2f} 秒  P90 {times['p90']:.2f} 秒  "
                      f"观测 {times['observations']} 次")
        print(f"费用覆盖 {t['known_cost_observations']}/{t['started']}  "
              f"复核一致 {_fraction(verification['agreed_over_labeled_predictions'])}  "
              f"误判已修复 {_fraction(verification['false_fixed'])}  未核 {verification['unverified']}  "
              f"缺独立参照 {verification['missing_reference']}")
        if report["filters"]["group_by"] == "member":
            for member, stats in report["verification_by_member"].items():
                print(f"  {member}  复核一致 {_fraction(stats['agreed_over_labeled_predictions'])}  "
                      f"误判已修复 {_fraction(stats['false_fixed'])}  未核 {stats['unverified']}  "
                      f"缺独立参照 {stats['missing_reference']}")
    elif cmd == "compare":
        opts = report["filters"]
        print(f"{'+'.join(opts['baseline'])} 增加 {opts['add']}  "
              f"全部首轮 {report['discovery_cases']}  无关 {len(report['unrelated_cases'])}  "
              f"相关计划 {report['planned_cases']}  "
              f"严格配对 {len(report['paired_cases'])}  排除 {len(report['excluded'])}")
        if report["exclusion_counts"]:
            print("排除原因（可重叠）  " + "  ".join(
                f"{EXCLUSIONS.get(k, k)} {v}" for k, v in report["exclusion_counts"].items()))
        delivery = report["delivery"]
        print(f"全部相关席位交付 {delivery['delivered']}/{delivery['terminal']}  "
              f"首次交付 {delivery['first_delivered']}  进行中 {delivery['active']}  未知 {delivery['unknown']}")
        if not report["paired_cases"]:
            print("无可比样本，保留现有选择")
            return
        print(f"确认问题 {report['baseline_confirmed']} → {report['combined_confirmed']}  "
              f"新增 {report['increment']}  增幅 {_percentage(report['relative_increment'])}  "
              f"有新增的案件 {report['cases_with_increment']}/{len(report['paired_cases'])}")
        print("各成员独有问题  " + "  ".join(f"{k} {v}" for k, v in report["exclusive"].items()))
        for cid, issues in report["gain_by_case"].items():
            if issues:
                print(f"  案件 {cid}  新增问题 {', '.join(issues)}")
        cost = report["incremental_cost"]
        print(f"增量费用合计 {_amount(cost['total_cost_usd'])}  已知小计 {_amount(cost['known_cost_usd'])}  "
              f"每项新增费用 {_amount(cost['cost_per_issue_usd'])}")
        effect = report["paired_effect"]
        if effect["interval_95"]:
            lower, upper = effect["interval_95"]
            print(f"每项任务平均新增 {effect['mean_increment_per_case']:.2f}  "
                  f"按改动分组的 95% 区间 [{lower:.2f}, {upper:.2f}]")
        else:
            print(effect["reason"])
    else:
        print(f"案件 {report['case_id']}")
        for row in report["rounds"]:
            print(f"第 {row['round_no']} 轮  {row['purpose']}  版本 {row.get('source_digest') or '未知'}")
            for issue, verdict in row["issue_verdicts"].items():
                print(f"  {issue}  {verdict}")
            for attempt in row["attempts"]:
                refs = ", ".join(c["issue_id"] or "待裁决" for c in attempt["claims"])
                print(f"  {attempt['member']}  {attempt['status']}  运行 {attempt.get('run_id') or '未知'}  {refs}")
        for item in report["verification_items"]:
            print(f"  复核 {item['issue_id']}  {item['member']}  "
                  f"{item['prediction']}  独立参照 {item.get('independent_label') or '未知'}")


def eval_command(args, api):
    if list(args) in (["--help"], ["-h"]) or (len(args) == 2 and args[0] in OPTIONS and args[1] == "--help"):
        print(HELP)
        return
    if not args:
        raise api.Fail(HELP, 1)
    try:
        command, opts, as_json = _parse(args, api)
        report = _report(command, opts, api)
        if as_json:
            api.print_json(report)
        else:
            _human(report)
    except ValueError as exc:
        raise api.Fail(str(exc), 1) from exc
    except BrokenPipeError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise api.Fail("无法访问评估文件，请检查权限和本地索引", 1) from exc
    except (TypeError, KeyError, IndexError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise api.Fail("评估记录格式异常，请检查样例或重新执行 eval build", 1) from exc
