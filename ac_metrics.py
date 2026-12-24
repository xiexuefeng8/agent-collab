"""Deterministic evaluation of normalized local facts. No I/O or provider calls."""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
import math
import random
import statistics


_TERMINAL = {"succeeded", "failed", "guard_failed", "cancelled", "canceled", "timed_out",
             "queue_timeout", "queue_timed_out", "partial_failure", "launch_failed", "aborted",
             "interrupted", "skipped", "blocked"}
_DECIDED = ("confirmed", "refuted")
_PREDICTIONS = ("fixed", "still_open")
_GROUPS = ("member", "tool", "model", "scene", "purpose")
_VERSION = 1


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _numeric(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _name(value):
    return isinstance(value, str) and bool(value.strip())


def _require(ok):
    if not ok:
        # Do not echo arbitrary input, particularly evidence and free text.
        raise ValueError("评估数据缺少必要字段，或存在冲突的轮次、席位或尝试")


def _rounds(data, scene):
    """Never infer a new slot from an attempt. Contradictory identities fail closed."""
    _require(isinstance(data, dict) and isinstance(data.get("cases"), list))
    seen = {}
    for case in data["cases"]:
        _require(isinstance(case, dict) and _name(case.get("case_id"))
                 and type(case.get("round_no")) is int and case["round_no"] >= 1
                 and isinstance(case.get("attempts"), list))
        key = case["case_id"], case["round_no"]
        if key in seen:
            _require(case == seen[key])
            continue
        seen[key] = case
    for key in sorted(seen):
        case = seen[key]
        if scene and case.get("scene") != scene:
            continue
        if case.get("purpose") == "preview" or not case["attempts"]:
            continue
        attempts, identities = {}, {}
        for row in case["attempts"]:
            _require(isinstance(row, dict) and _name(row.get("slot_id"))
                     and _name(row.get("attempt_id")) and _name(row.get("member"))
                     and type(row.get("attempt_no")) is int and row["attempt_no"] >= 1
                     and _name(row.get("status")))
            seq = row["slot_id"], row["attempt_no"]
            aid = row["attempt_id"]
            _require(attempts.get(seq, row) == row and identities.get(aid, seq) == seq)
            attempts[seq], identities[aid] = row, seq
            ids = row.get("claim_issue_ids")
            _require(ids is None or (isinstance(ids, list) and all(map(_name, ids))))
        _require(isinstance(case.get("issue_verdicts", {}), dict)
                 and isinstance(case.get("issue_severities", {}), dict))
        yield case, [attempts[k] for k in sorted(attempts)]


def _successful(row):
    return row["status"] == "succeeded" and row.get("exit_code", 0) == 0


def _delivered(case, row):
    if not _successful(row) or row.get("backend_started") is False:
        return False
    if case.get("purpose") == "legacy" or case.get("scene") != "review":
        # Legacy delivery may be observable even when launch metadata is missing.
        return row.get("delivered") is True
    return (row.get("backend_started") is True and row.get("delivered", True) is True
            and all(row.get(k) is True for k in
                    ("complete_materials", "comparable_input", "admissible_answer")))


def _planned(row):
    return row.get("planned_member") or row["member"]


def _group(case, row, by, planned=False):
    if by == "member":
        return _planned(row) if planned else row["member"]
    if by == "model":
        models = row.get("reported_models") or []
        if isinstance(models, str):
            models = [models]
        if not isinstance(models, list) or not models or not all(map(_name, models)):
            return "unknown"
        return " | ".join((", ".join(sorted(set(models))),
                           row.get("reported_effort") or row.get("effort") or "unknown",
                           row.get("config_fingerprint") or "unknown"))
    return (case if by in ("scene", "purpose") else row).get(by) or "unknown"


def _distribution(values):
    ordered = sorted(x for x in values if _numeric(x))
    return {"observations": len(ordered),
            "median": statistics.median(ordered) if ordered else None,
            "p90": ordered[math.ceil(.9 * len(ordered)) - 1] if ordered else None}


def _cost(rows):
    # The store normalizes only explicit USD values; no currency conversion or zero imputation.
    amounts = [Decimal(str(row["cost_usd"])) for row in rows
               if row.get("backend_started") is True and _numeric(row.get("cost_usd"))]
    possible = sum(row.get("backend_started") is not False for row in rows)
    known = float(sum(amounts)) if amounts else None
    if known is not None and not math.isfinite(known):
        raise ValueError("已知费用小计超出数值范围")
    return {"known_cost_observations": len(amounts), "known_cost_usd": known,
            "total_cost_usd": known if len(amounts) == possible else None,
            "missing_cost_observations": possible - len(amounts)}


def _quality(pairs):
    counts, by_case, seen = Counter(), defaultdict(Counter), set()
    unparsed = no_findings = 0
    for case, row in pairs:
        ids = row.get("claim_issue_ids")
        if ids is None or row.get("parsed") is False:
            unparsed += 1
            continue
        no_findings += not ids
        for issue in ids:
            key = case["case_id"], row["member"], issue
            if key in seen:
                continue
            seen.add(key)
            verdict = case.get("issue_verdicts", {}).get(issue)
            verdict = verdict if verdict in _DECIDED else "pending"
            counts[verdict] += 1
            by_case[case["case_id"]][verdict] += 1
    c, f, u = counts["confirmed"], counts["refuted"], counts["pending"]
    case_rates = [v["confirmed"] / (v["confirmed"] + v["refuted"])
                  for v in by_case.values() if v["confirmed"] + v["refuted"]]
    return {"confirmed": c, "refuted": f, "pending": u, "unparsed": unparsed,
            "no_findings": no_findings, "support_rate": _ratio(c, c + f),
            "cases_with_decisions": len(case_rates),
            "mean_case_support_rate": statistics.mean(case_rates) if case_rates else None,
            "refuted_rate": _ratio(f, c + f), "decision_coverage": _ratio(c + f, c + f + u),
            "bounds": [_ratio(c, c + f + u), _ratio(c + u, c + f + u)]}


def _stats(slots, attempts):
    """A slot is a planned delivery; execution/cost statistics use the actual member."""
    counts = Counter()
    for case, rows in slots:
        first = rows[0]
        if first["attempt_no"] == 1 and first["member"] == _planned(first) and _delivered(case, first):
            counts["first_delivered"] += 1
        result = next((r for r in rows if _delivered(case, r)), None)
        if result is not None:
            counts["delivered"] += 1
            if result["member"] != _planned(first):
                counts["substituted"] += 1
        elif any(r["status"] not in _TERMINAL for r in rows):
            counts["unknown" if any(r["status"] == "unknown" for r in rows) else "active"] += 1
    terminal = len(slots) - counts["active"] - counts["unknown"]
    rows = [r for _, r in attempts]
    started = [r for r in rows if r.get("backend_started") is True]
    ended = [r for r in started if r["status"] in _TERMINAL]
    successes = sum(map(_successful, ended))
    batches, phases, usage = {}, defaultdict(list), defaultdict(list)
    for case, row in attempts:
        batch = row.get("batch_id")
        if batch and _numeric(row.get("batch_seconds")):
            batches[batch] = row["batch_seconds"]
        if row["status"] in _TERMINAL:
            phases["wall"].append(row.get("wall_seconds"))
            for name in ("queue", "prepare", "backend", "cleanup"):
                phases[name].append((row.get("timings") or {}).get(name))
        if row.get("backend_started") is True:
            for name in ("input_tokens", "output_tokens", "total_tokens",
                         "cache_read_input_tokens", "cache_creation_input_tokens"):
                value = (row.get("usage") or {}).get(name)
                if type(value) is int and value >= 0:
                    usage[name].append(value)
    phases["batch"] = list(batches.values())
    # Empty cohorts use the same timing schema as nonempty cohorts.
    for phase in ("wall", "queue", "prepare", "backend", "cleanup"):
        phases.setdefault(phase, [])
    quality = _quality((case, r) for case, r in attempts
                       if case.get("scene") == "review" and case.get("purpose") == "discovery"
                       and case["round_no"] == 1 and r["attempt_no"] == 1
                       and _planned(r) == r["member"] and _delivered(case, r))
    return {"planned": len(slots), "terminal": terminal, "active": counts["active"],
            "unknown": counts["unknown"], "first_delivered": counts["first_delivered"],
            "delivered": counts["delivered"], "substituted": counts["substituted"],
            "delivery_rate": _ratio(counts["delivered"], terminal),
            "attempts": len(rows), "started": len(started), "started_terminal": len(ended),
            "start_unknown": sum(r.get("backend_started") is not True
                                 and r.get("backend_started") is not False for r in rows),
            "succeeded": successes, "success_rate": _ratio(successes, len(ended)),
            "statuses": dict(sorted(Counter(r["status"] for r in rows).items())),
            **_cost(rows), "quality": quality,
            "seconds": {k: _distribution(v) for k, v in phases.items()},
            "usage": {k: {"observations": len(v), "known": sum(v)} for k, v in usage.items()}}


def _verification(items):
    _require(isinstance(items, list))
    first = {}
    for item in items:
        _require(isinstance(item, dict))
        key = tuple(item.get(k) for k in ("case_id", "issue_id", "member", "source_digest"))
        _require(all(map(_name, key)) and type(item.get("round_no")) is int)
        key += (item["round_no"],)
        seq = item.get("attempt_no", 1)
        _require(type(seq) is int and seq >= 1)
        # A failed dispatch creates a placeholder, not an independent judgement.
        # Keep an explicit "unverified" from the first delivered review.
        rank = (item.get("delivered") is False, seq)
        if key in first:
            prev, old = first[key]
            if seq == prev[1]:
                _require(rank == prev)
                _require(all(old.get(k) == item.get(k) for k in ("prediction", "independent_label")))
            if rank >= prev:
                continue
        first[key] = rank, item
    matched = labeled = fixed = missing = unverified = 0
    errors = []
    for key in sorted(first):
        _, item = first[key]
        pred, label = item.get("prediction"), item.get("independent_label")
        if pred not in _PREDICTIONS:
            unverified += 1
        elif (label not in _PREDICTIONS
              or item.get("label_source_digest", key[3]) != key[3]):
            missing += 1
        else:
            labeled += 1
            matched += pred == label
            if pred == "fixed":
                fixed += 1
                if label != pred:
                    errors.append({k: item[k] for k in ("case_id", "round_no", "issue_id", "member")})
    return {"agreed_over_labeled_predictions": [matched, labeled],
            "agreement_rate": _ratio(matched, labeled), "false_fixed": [len(errors), fixed],
            "false_fixed_rate": _ratio(len(errors), fixed), "false_fixed_items": errors,
            "unverified": unverified, "missing_reference": missing}


def _metadata(data):
    return {"metrics_version": _VERSION, "synthetic": data.get("synthetic") is True,
            "null_policy": "分母为零或缺少观测时返回 null，费用不完整时仅列已知小计。"}


def summary(data, scene=None, group_by="member"):
    """Report slot outcomes separately from per-attempt use, including retries."""
    if group_by not in _GROUPS:
        raise ValueError("不支持的统计分组")
    slots, attempts = [], []
    by_slot, by_attempt = defaultdict(list), defaultdict(list)
    for case, rows in _rounds(data, scene):
        by_id = defaultdict(list)
        for row in rows:
            by_id[row["slot_id"]].append(row)
            attempts.append((case, row))
            by_attempt[_group(case, row, group_by)].append((case, row))
        for seq in by_id.values():
            slots.append((case, seq))
            by_slot[_group(case, seq[0], group_by, planned=True)].append((case, seq))
    groups = {label: _stats(by_slot[label], by_attempt[label])
              for label in sorted(by_slot.keys() | by_attempt.keys())}
    items = data.get("verification_items", []) if scene in (None, "review") else []
    verification = _verification(items)
    by_member = defaultdict(list)
    for item in items:
        by_member[item["member"]].append(item)
    return {**_metadata(data), "group_by": group_by, "scene": scene, "total": _stats(slots, attempts),
            "groups": groups, "verification": verification,
            "verification_by_member": {member: _verification(rows)
                                       for member, rows in sorted(by_member.items())}}


def _paired_effect(totals):
    """Bootstrap paired gains by change, preserving repeated cases within a change."""
    sizes = list(totals.values())
    n = sum(size for _, size in sizes)
    point = _ratio(sum(gain for gain, _ in sizes), n)
    result = {"mean_increment_per_case": point, "clusters": len(sizes), "interval_95": None,
              "resamples": 0, "seed": 1729}
    if len(sizes) < 10:
        result["reason"] = "独立改动少于 10 组，仅报告观测值"
        return result
    # Bound work on unusually large archives without silently subsampling the cohort.
    if len(sizes) > 20000:
        result["reason"] = "样本超出本地重采样上限，仅报告观测值"
        return result
    rng = random.Random(result["seed"])
    samples = []
    for _ in range(1000):
        gain = count = 0
        for value, size in rng.choices(sizes, k=len(sizes)):
            gain += value
            count += size
        samples.append(gain / count)
    samples.sort()
    result.update(interval_95=[samples[24], samples[974]], resamples=len(samples))
    return result


def _pair(case, rows, members):
    """Only original planned first attempts can earn independent credit."""
    first = defaultdict(list)
    for row in rows:
        if row["attempt_no"] == 1:
            first[_planned(row)].append(row)
    reasons, selected = set(), {}
    if not _name(case.get("source_digest")) or not _name(case.get("review_input_digest")):
        reasons.add("missing_input_digest")
    if case.get("omissions"):
        reasons.add("incomplete_materials")
    if case.get("independent") is False:
        reasons.add("not_independent")
    for member in members:
        candidates = first[member]
        if len(candidates) != 1:
            reasons.add("ambiguous_first_attempt" if candidates else "missing_first_attempt")
            continue
        row = selected[member] = candidates[0]
        if row["member"] != member or row.get("fallback") or row.get("independent") is False:
            reasons.add("not_independent")
        if not _delivered(case, row):
            reasons.add("not_delivered")
        if row.get("complete_materials") is not True:
            reasons.add("incomplete_materials")
        if row.get("comparable_input") is not True or any(
                row.get(name, case.get(name)) != case.get(name)
                for name in ("source_digest", "review_input_digest")):
            reasons.add("input_mismatch")
        ids = row.get("claim_issue_ids")
        if ids is None or row.get("parsed") is False:
            reasons.add("unparsed")
        elif any(case.get("issue_verdicts", {}).get(issue) not in _DECIDED for issue in ids):
            reasons.add("undecided")
    return selected, sorted(reasons)


def compare(data, baseline, add, scene="review"):
    """Compare unions on one fixed set of complete, independent, adjudicated reviews."""
    if scene != "review":
        raise ValueError("严格配对仅适用于 review")
    if isinstance(baseline, str):
        baseline = baseline.split(",")
    if (not isinstance(baseline, (list, tuple)) or not baseline
            or not all(_name(m) and "," not in m for m in [*baseline, add])):
        raise ValueError("请指定基线成员和一位新增成员")
    baseline, add = sorted(m.strip() for m in baseline), add.strip()
    members = baseline + [add]
    if len(set(members)) != len(members):
        raise ValueError("基线和新增成员不能重复")
    excluded, gain_by_case, gains, paired = {}, {}, Counter(), defaultdict(list)
    exclusive, confirmed = Counter(), Counter()
    costs, clusters, evidence = [], defaultdict(lambda: [0, 0]), {}
    base_count = combined = 0
    selected_cases, unrelated = [], []
    for case, rows in _rounds(data, scene):
        if case["round_no"] != 1 or case.get("purpose") != "discovery":
            continue
        cid = case["case_id"]
        relevant = [r for r in rows if _planned(r) in members]
        if not relevant:
            unrelated.append(cid)
            continue
        selected_cases.append(dict(case, attempts=relevant))
        chosen, reasons = _pair(case, relevant, members)
        if reasons:
            excluded[cid] = reasons
            continue
        verdicts = case.get("issue_verdicts", {})
        sets = {}
        for name, row in chosen.items():
            paired[name].append((case, row))
            sets[name] = {i for i in row["claim_issue_ids"] if verdicts[i] == "confirmed"}
            confirmed[name] += len(sets[name])
        original = set().union(*(sets[m] for m in baseline))
        additional = sets[add] - original
        base_count += len(original)
        combined += len(original | additional)
        gain_by_case[cid] = sorted(additional)
        evidence[cid] = {m: sorted(ids) for m, ids in sets.items()}
        for m in members:
            exclusive[m] += len(sets[m] - set().union(*(sets[n] for n in members if n != m)))
        for issue in additional:
            gains[case.get("issue_severities", {}).get(issue) or "unknown"] += 1
        costs.append(chosen[add])
        cluster = clusters[case.get("change_id") or case["source_digest"]]
        cluster[0] += len(additional)
        cluster[1] += 1
    increment = combined - base_count
    cost = _cost(costs)
    cost["cost_per_issue_usd"] = (_ratio(cost["total_cost_usd"], increment)
                                  if cost["total_cost_usd"] is not None else None)
    if not increment:
        cost["reason"] = "未获得新增发现" if gain_by_case else "无可比样本"
    elif cost["total_cost_usd"] is None:
        cost["reason"] = "附加成员费用不完整"
    with_gain = sum(bool(ids) for ids in gain_by_case.values())
    counts = Counter(reason for reasons in excluded.values() for reason in reasons)
    delivery = summary({"cases": selected_cases}, scene)
    return {**_metadata(data), "scene": scene, "baseline": baseline, "add": add,
            "comparison": "同源首轮首次尝试，仅反映已裁决的完整配对样本。",
            "discovery_cases": len(selected_cases) + len(unrelated), "unrelated_cases": unrelated,
            "planned_cases": len(selected_cases), "paired_cases": sorted(gain_by_case),
            "excluded": excluded, "exclusion_counts": dict(sorted(counts.items())),
            "delivery": delivery["total"], "delivery_by_member": delivery["groups"],
            "baseline_confirmed": base_count, "combined_confirmed": combined, "increment": increment,
            "relative_increment": _ratio(increment, base_count),
            "cases_with_increment": with_gain, "increment_case_rate": _ratio(with_gain, len(gain_by_case)),
            "member_quality": {m: _quality(paired[m]) for m in members},
            "confirmed_by_member": {m: confirmed[m] for m in members},
            "confirmed_by_case": evidence, "exclusive": {m: exclusive[m] for m in members},
            "gain_by_case": gain_by_case, "gain_by_severity": dict(sorted(gains.items())),
            "incremental_cost": cost, "paired_effect": _paired_effect(clusters)}


def _contains_bool(value):
    # JSON true compares equal to 1 in Python but is never a valid v1 count.
    if isinstance(value, dict):
        return any(map(_contains_bool, value.values()))
    if isinstance(value, list):
        return any(map(_contains_bool, value))
    return type(value) is bool


def check_fixture(data):
    """Recompute the v1 A/B/C fixture's assertions from facts, without using expected as input."""
    if (not isinstance(data, dict) or data.get("synthetic") is not True
            or data.get("schema") != "ac-evaluation-design-fixture/v1"):
        raise ValueError("请提供明确标注 synthetic 的 v1 合成评估样例")
    try:
        result = compare(data, ["A", "B"], "C")
        delivery = result["delivery"]
        verified = _verification(data.get("verification_items"))
        quality = result["member_quality"]
        known = delivery["known_cost_usd"]
        cents = None if known is None else Decimal(str(known)) * 100
        actual = {
            "discovery": {
                **{k: delivery[k] for k in ("planned", "started", "delivered", "known_cost_observations")},
                "paired_cases": result["paired_cases"],
                "confirmed_over_decided": {m: [q["confirmed"], q["confirmed"] + q["refuted"]]
                                           for m, q in quality.items()},
                "confirmed_union": {"A": result["confirmed_by_member"]["A"],
                                    "AB": result["baseline_confirmed"],
                                    "ABC": result["combined_confirmed"]},
                "increment_C_over_AB": result["increment"],
                "relative_increment": result["relative_increment"],
                "cases_with_increment_in_pairs": [result["cases_with_increment"], len(result["paired_cases"])],
                "known_cost_cents": None if cents is None else (
                    int(cents) if cents == int(cents) else float(cents)),
            },
            "verification": {k: verified[k] for k in
                             ("agreed_over_labeled_predictions", "false_fixed", "unverified")},
        }
    except (KeyError, AttributeError, TypeError, OverflowError) as error:
        raise ValueError("合成样例字段无效") from error
    if data.get("expected") != actual or _contains_bool(data.get("expected")):
        raise ValueError("合成样例复算结果与 expected 不一致")
    return {"ok": True, **_metadata(data), "actual": actual}
