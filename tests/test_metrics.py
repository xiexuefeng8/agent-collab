"""Recompute the published synthetic facts and test changes to their denominators."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ac_metrics as metrics


class EvaluationMetricsTests(unittest.TestCase):
    def setUp(self):
        fixture = ROOT / "docs" / "design" / "evaluation-example.json"
        self.data = json.loads(fixture.read_text(encoding="utf-8"))
        self.cases = self.data["cases"]
        self.a, self.b, self.c = self.cases[0]["attempts"]
        self.timeout = self.cases[2]["attempts"][1]

    def compare(self):
        return metrics.compare(self.data, ["A", "B"], "C")

    def summary(self, **kwargs):
        return metrics.summary(self.data, **kwargs)

    def test_fixture_check_independent_of_expected(self):
        before = deepcopy(self.data)
        result = metrics.check_fixture(self.data)
        self.assertTrue(result["ok"] and result["synthetic"])
        self.assertEqual(result["actual"], self.data["expected"])
        self.assertEqual(self.data, before)
        self.cases[0]["issue_verdicts"]["I1"] = "refuted"
        with self.assertRaisesRegex(ValueError, "expected"):
            metrics.check_fixture(self.data)
        self.data["synthetic"] = False
        with self.assertRaises(ValueError):
            metrics.check_fixture(self.data)

    def test_unrelated_first_rounds_do_not_inflate_exclusions(self):
        self.cases[0]['attempts'] = [dict(self.a, member='other')]
        self.cases[1]['attempts'] = self.cases[1]['attempts'][:1]
        result = self.compare()
        self.assertEqual(result['planned_cases'], 2)
        self.assertEqual(result['discovery_cases'], 3)
        self.assertEqual(result['unrelated_cases'], ['T1'])
        self.assertEqual(result['excluded']['T2'], ['missing_first_attempt'])
        self.assertNotIn('T1', result['excluded'])
        self.assertEqual(result['exclusion_counts']['missing_first_attempt'], 1)
        self.assertEqual(result['delivery']['planned'], 4)
        other = metrics.compare(self.data, ['X'], 'Y')
        self.assertEqual(other['planned_cases'], 0)
        self.assertEqual(other['unrelated_cases'], ['T1','T2','T3'])
        self.assertEqual(other['excluded'], {})

    def test_aggregate_gain_exclusive_and_pair_quality(self):
        result = self.compare()
        self.assertEqual(result["paired_cases"], ["T1", "T2"])
        self.assertEqual(result["excluded"], {"T3": ["not_delivered", "undecided"]})
        self.assertEqual(result["exclusive"], {"A": 1, "B": 1, "C": 1})
        self.assertEqual(result["gain_by_case"], {"T1": [], "T2": ["I3"]})
        self.assertEqual(result["relative_increment"], .25)
        self.assertEqual(result["member_quality"]["A"]["support_rate"], .75)
        self.assertEqual(result["delivery"]["planned"], 9)
        self.assertEqual(result["delivery"]["delivered"], 8)
        self.assertEqual(result["paired_effect"]["mean_increment_per_case"], .5)
        self.assertIsNone(result["paired_effect"]["interval_95"])
        self.assertNotIn("Boundary test", json.dumps(result))
        self.assertNotIn("Boundary test", json.dumps(self.summary()))

    def test_duplicate_unchanged_records_and_order_do_not_change_results(self):
        expected = self.compare(), self.summary()
        self.cases.reverse()
        for case in self.cases:
            case["attempts"].reverse()
            for row in case["attempts"]:
                row["claim_issue_ids"] *= 2
            case["attempts"].append(deepcopy(case["attempts"][0]))
        self.cases.append(deepcopy(self.cases[1]))
        self.data["verification_items"].reverse()
        self.assertEqual(expected, (metrics.compare(self.data, "B,A", "C"), self.summary()))

    def test_uncertain_cost_is_never_zero_and_currency_sum_is_decimal(self):
        total = self.summary()["total"]
        self.assertEqual(total["known_cost_usd"], .35)
        self.assertEqual(total["known_cost_observations"], 5)
        self.assertIsNone(total["total_cost_usd"])
        self.assertIsNone(self.compare()["incremental_cost"]["cost_per_issue_usd"])
        self.cases[1]["attempts"][2]["cost_usd"] = .2
        self.assertEqual(self.compare()["incremental_cost"]["cost_per_issue_usd"], .3)
        for case in self.cases:
            for row in case["attempts"]:
                row["cost_usd"] = None
        self.assertIsNone(self.summary()["total"]["known_cost_usd"])
        self.assertIsNone(self.compare()["incremental_cost"]["total_cost_usd"])

    def test_queue_timeout_in_delivery_not_started_rate(self):
        self.timeout.update(backend_started=False, status="queue_timed_out")
        b = self.summary()["groups"]["B"]
        self.assertEqual((b["succeeded"], b["started_terminal"]), (2, 2))
        self.assertEqual(b["delivery_rate"], 2 / 3)
        self.assertEqual(b["seconds"]["wall"]["p90"], 30)
        self.assertEqual(self.compare()["paired_cases"], ["T1", "T2"])

    def test_retry_recovers_slot_only_even_if_all_decisions_later_complete(self):
        self.cases[-1]["issue_verdicts"]["I2"] = "confirmed"
        self.cases[-1]["attempts"].append(dict(self.timeout, attempt_no=2, attempt_id="retry",
                                               batch_id="retry-batch", status="succeeded",
                                               admissible_answer=True, cost_usd=.02))
        self.cases.append(dict(self.cases[0], case_id="preview", purpose="preview"))
        total = self.summary()["total"]
        self.assertEqual((total["planned"], total["started"], total["first_delivered"],
                          total["delivered"], total["known_cost_usd"]), (9, 10, 8, 9, .37))
        self.assertEqual(self.compare()["excluded"], {"T3": ["not_delivered"]})

    def test_delivery_counts_original_slot_but_execution_counts_actual_member(self):
        self.b.update(member="replacement", planned_member="B")
        groups = self.summary()["groups"]
        self.assertEqual(groups["B"]["planned"], 3)
        self.assertEqual(groups["B"]["substituted"], 1)
        self.assertEqual(groups["B"]["succeeded"], 1)
        self.assertEqual(groups["replacement"]["succeeded"], 1)
        self.assertEqual(groups["replacement"]["planned"], 0)
        self.assertIn("not_independent", self.compare()["excluded"]["T1"])

    def test_unknown_running_and_cancelled(self):
        self.a.update(backend_started=None, status="unknown")
        self.b.update(status="running")
        self.c.update(backend_started=False, status="cancelled")
        t = self.summary()["total"]
        self.assertEqual((t["planned"], t["terminal"], t["delivered"]), (9, 7, 5))
        self.assertEqual((t["started"], t["start_unknown"], t["started_terminal"]), (7, 1, 6))
        self.assertEqual((t["active"], t["unknown"]), (1, 1))
        self.assertEqual(t["known_cost_observations"], 3)

    def test_identical_input_required_even_if_delivery_flag_is_true(self):
        self.a.update(delivered=True, complete_materials=False)
        self.cases[1]["attempts"][2]["review_input_digest"] = "different"
        result = self.compare()
        self.assertFalse(result["paired_cases"])
        self.assertIn("incomplete_materials", result["excluded"]["T1"])
        self.assertIn("input_mismatch", result["excluded"]["T2"])
        self.assertIsNone(result["relative_increment"])
        self.assertIsNone(result["increment_case_rate"])

    def test_no_findings_is_distinct_from_unparsed_and_undecided(self):
        self.a["claim_issue_ids"] = None
        self.b["claim_issue_ids"] = []
        stats = self.summary()["groups"]
        self.assertEqual(stats["A"]["quality"]["unparsed"], 1)
        self.assertEqual(stats["B"]["quality"]["no_findings"], 1)
        self.assertEqual(stats["A"]["quality"]["pending"], 1)
        self.assertEqual(stats["A"]["quality"]["bounds"], [.5, .75])
        self.assertIn("unparsed", self.compare()["excluded"]["T1"])

    def test_order_scope_and_unresolved_issue_bounds(self):
        self.cases[1]["issue_severities"] = {"I3": "high"}
        self.assertEqual(self.compare()["gain_by_severity"], {"high": 1})
        q = self.summary()["groups"]["A"]["quality"]
        self.assertEqual(q["bounds"], [4 / 6, 5 / 6])
        self.assertEqual(q["decision_coverage"], 5 / 6)
        self.cases[0]["issue_actions"] = {"I1": "defer"}
        self.assertEqual(self.summary()["groups"]["A"]["quality"], q)
        self.cases[0]["issue_verdicts"]["I1"] = "pending"
        self.assertIn("undecided", self.compare()["excluded"]["T1"])

    def test_first_delivered_unverified_is_not_replaced_by_a_later_guess(self):
        item = dict(self.data['verification_items'][0],delivered=True,attempt_no=1,prediction='unverified')
        self.data['verification_items'] = [dict(item,attempt_no=2,prediction='fixed'),item]
        self.assertEqual(self.summary()['verification']['unverified'],1)
        item['delivered'] = False
        self.assertEqual(self.summary()['verification']['agreed_over_labeled_predictions'],[1,1])

    def test_verification_requires_independent_matching_source_and_dedupes(self):
        items = self.data["verification_items"]
        items.append(dict(items[1], attempt_no=2, prediction="still_open"))
        items[0]["label_source_digest"] = "older"
        v = self.summary()["verification"]
        self.assertEqual(v["agreed_over_labeled_predictions"], [0, 1])
        self.assertEqual(v["false_fixed"], [1, 1])
        self.assertEqual(v["missing_reference"], 1)
        self.assertEqual(v["unverified"], 1)
        self.assertEqual(v["false_fixed_items"][0]["issue_id"], "I2")

    def test_verification_by_member_does_not_mix_discovery_or_unknown_labels(self):
        by_member = self.summary()["verification_by_member"]
        self.assertEqual(set(by_member), {"A", "C"})
        self.assertEqual(by_member["A"]["false_fixed"], [1, 2])
        self.assertEqual(by_member["C"]["unverified"], 1)
        self.assertIsNone(by_member["C"]["agreement_rate"])
        self.assertEqual(self.summary(scene="ask")["verification_by_member"], {})

    def test_no_pairs_no_evidence_or_zero_baseline(self):
        for row in [self.a, self.b, *self.cases[1]["attempts"][:2]]:
            row["claim_issue_ids"] = []
        result = self.compare()
        self.assertEqual(result["baseline_confirmed"], 0)
        self.assertEqual(result["increment"], 2)
        self.assertIsNone(result["relative_increment"])
        empty = self.summary(scene="ask")
        self.assertFalse(empty["groups"])
        self.assertIsNone(empty["total"]["delivery_rate"])
        self.assertIsNone(empty["total"]["quality"]["decision_coverage"])
        self.assertIsNone(empty["verification"]["agreement_rate"])

    def test_legacy_is_descriptive_only(self):
        self.cases[0].update(purpose="legacy", source_digest=None)
        self.a.update(backend_started=None, delivered=True)
        self.assertEqual(self.summary()["groups"]["A"]["start_unknown"], 1)
        self.assertEqual(self.summary()["groups"]["A"]["delivered"], 3)
        self.assertEqual(self.compare()["paired_cases"], ["T2"])

    def test_reported_group_and_batch_wall_time(self):
        for row in (self.a, self.b, self.c):
            row.update(batch_seconds=28, reported_models=["m2", "m1"], effort="high",
                       config_fingerprint="same")
        self.c["effort"] = "low"
        output = self.summary(group_by="model")
        self.assertEqual(output["groups"]["m1, m2 | high | same"]["planned"], 2)
        self.assertEqual(output["groups"]["unknown"]["planned"], 6)
        self.assertEqual(output["total"]["seconds"]["batch"],
                         {"observations": 1, "median": 28, "p90": 28})

    def test_bootstrap_repeats_by_change_not_individual_issue(self):
        for i in range(12):
            case = deepcopy(self.cases[i % 2])
            case.update(case_id=f"extra-{i}", source_digest=f"source-{i}")
            self.cases.append(case)
        effect = self.compare()["paired_effect"]
        self.assertEqual(effect["clusters"], 14)
        self.assertIsNotNone(effect["interval_95"])
        self.cases.reverse()
        self.assertEqual(self.compare()["paired_effect"], effect)
        for case in self.cases:
            case.update(change_id="same")
        self.assertIsNone(self.compare()["paired_effect"]["interval_95"])

    def test_case_average_preserves_unequal_counts_and_rejects_boolean_expected(self):
        self.cases[0]["issue_verdicts"]["I2"] = "refuted"
        self.cases[0]["issue_verdicts"]["I3"] = "refuted"
        b = self.compare()["member_quality"]["B"]
        self.assertEqual(b["support_rate"], 1 / 3)
        self.assertEqual(b["mean_case_support_rate"], .5)
        self.cases[0]["issue_verdicts"].update(I2="confirmed", I3="confirmed")
        self.data["expected"]["discovery"]["increment_C_over_AB"] = True
        with self.assertRaises(ValueError):
            metrics.check_fixture(self.data)

    def test_conflicting_attempts_and_invalid_members_rejected(self):
        for baseline, add in (("A,A", "C"), ("A", "A"), ("", "C"), ("A", "B,C")):
            with self.assertRaises(ValueError):
                metrics.compare(self.data, baseline, add)
        with self.assertRaises(ValueError):
            metrics.compare(self.data, "A", "B", scene="check")
        self.cases[0]["attempts"].append(dict(self.a, cost_usd=23.2))
        with self.assertRaises(ValueError):
            self.summary()
