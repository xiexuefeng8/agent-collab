"""Offline reports must never launch a provider or disclose review bodies."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from unittest.mock import patch

from test_reliability import LocalCase, ROOT, cast
import ac_eval_cli


FIXTURE = ROOT / "docs/design/evaluation-example.json"


class EvaluationCliTests(LocalCase):
    def setUp(self):
        super().setUp()
        config = patch.dict(os.environ, self.env, clear=True)
        config.start()
        self.addCleanup(config.stop)
        self.demo = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def invoke(self, *args):
        out = StringIO()
        with redirect_stdout(out), patch.object(cast, "call", side_effect=AssertionError):
            ac_eval_cli.eval_command(list(args), cast)
        return out.getvalue()

    def report(self, *args):
        result = json.loads(self.invoke(*args, "--json"))
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["model_calls"], 0)
        self.assertNotIn(str(self.base), json.dumps(result))
        self.assertNotIn(str(ROOT), json.dumps(result))
        return result

    def fixture_file(self):
        path = self.base / "demo.json"
        path.write_text(json.dumps(self.demo), encoding="utf-8")
        return str(path)

    def test_synthetic_check_summary_and_comparison_never_open_index(self):
        fixture = ["--fixture", str(FIXTURE)]
        with patch.object(ac_eval_cli.store, "load", side_effect=AssertionError):
            checked = self.report("check", *fixture)
            self.assertEqual(checked["actual"], self.demo["expected"])
            self.assertTrue(checked["ok"])
            summary = self.report("summary", "--scene", "review", "--group-by", "member", *fixture)
            self.assertEqual(summary["total"]["delivered"], 8)
            self.assertEqual(summary["groups"]["B"]["planned"], 3)
            self.assertEqual(summary["verification"]["false_fixed"], [1, 2])
            self.assertIsNone(summary["total"]["total_cost_usd"])
            compare = ["compare", "--baseline", "A,B", "--add", "C", "--paired", *fixture]
            compared = self.report(*compare)
            self.assertEqual(compared["gain_by_case"]["T2"], ["I3"])
            self.assertEqual(compared["relative_increment"], .25)
            self.assertIn("T3", compared["excluded"])
            for report in (checked, summary, compared):
                self.assertIs(report["synthetic"], True)
                self.assertEqual(report["source"], "fixture")
            for args in (["check", *fixture], ["summary", *fixture], compare,
                         ["explain", "--case", "T1", "--issue", "I2", *fixture]):
                self.assertIn("合成样例", self.invoke(*args))
        self.assertFalse((self.base / "evaluation").exists())

    def test_explain_only_relevant_labels_and_references(self):
        attempt = self.demo["cases"][0]["attempts"][0]
        attempt.update(answer="private raw answer", claim_ids=["x", "y", "z"])
        self.demo["verification_items"][1]["evidence"] = "private evidence"
        args = ["explain", "--case", "T1", "--issue", "I2", "--fixture", self.fixture_file()]
        data = self.report(*args)
        self.assertEqual(data["rounds"][0]["issue_verdicts"], {"I2": "confirmed"})
        self.assertEqual(data["rounds"][0]["attempts"][0]["claims"], [
            {"claim_id": "y", "issue_id": "I2"}, {"claim_id": "z", "issue_id": "I2"}])
        self.assertEqual(len(data["verification_items"]), 1)
        self.assertEqual(data["verification_items"][0]["independent_label"], "still_open")
        self.assertNotIn("private", json.dumps(data))
        with self.assertRaises(cast.Fail):
            self.invoke("explain", "--case", "T1", "--issue", "absent", "--fixture", args[-1])

    def test_half_open_cohort_uses_first_dispatch_and_keeps_later_verdict(self):
        for row, at in zip(self.demo["cases"], [0, 1, None]):
            row.update(first_dispatched_at=at, dispatched_at=120)
        fixture = self.fixture_file()
        window = ["--from", "1970-01-01T08:00:00+08:00", "--until", "1970-01-01T00:00:01Z"]
        data = self.report("summary", "--fixture", fixture, *window)
        self.assertEqual(data["total"]["planned"], 3)
        self.assertEqual(data["excluded_undated_cases"], 1)
        self.assertEqual(data["verification"]["false_fixed"], [1, 2])
        self.assertEqual(data["verification"]["unverified"], 0)
        comparison = self.report("compare", "--fixture", fixture, "--baseline", "A,B", "--add", "C", *window)
        self.assertEqual(comparison["paired_cases"], ["T1"])
        self.assertEqual(comparison["increment"], 0)
        discovery = self.report("summary", "--fixture", fixture, "--purpose", "discovery")
        self.assertEqual(discovery["verification"]["false_fixed"], [0, 0])

    def test_empty_index_as_of_and_build_do_not_write_runs_or_config(self):
        original = self.config_path.read_bytes()
        with self.assertRaisesRegex(cast.Fail, "eval build"):
            self.invoke("summary")
        result = self.report("build", "--as-of", "2020-01-01T08:00:00+08:00")
        self.assertEqual(result["as_of_utc"], "2020-01-01T00:00:00+00:00")
        self.assertFalse(result["synthetic"])
        summary = self.report("summary")
        self.assertEqual(summary["as_of"], result["as_of"])
        self.assertEqual(summary["total"]["planned"], 0)
        self.assertIsNone(summary["total"]["delivery_rate"])
        self.assertIn("没有评估记录", self.invoke("summary"))
        self.assertIn("无可比样本", self.invoke("compare", "--baseline", "one", "--add", "two"))
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertFalse((self.base / "runs").exists())
        self.assertFalse((self.base / "batches").exists())

    def test_invalid_parameters_rejected_before_any_index_access(self):
        invalid = [
            [], ["run"], ["build", "--fixture", str(FIXTURE)],
            ["build", "--as-of", "2026-12-12T10:00:00"],
            ["summary", "--group-by", "secret"], ["summary", "--json", "--json"],
            ["summary", "--scene", "review", "--scene", "ask"], ["summary", "--scene", "typo"],
            ["summary", "--from", "2026-12-12T01:00Z", "--until", "2026-12-12T01:00Z"],
            ["summary", "--purpose", "undocumented"], ["check"], ["explain", "--issue", "I1"],
            ["compare", "--baseline", "a,a", "--add", "c"],
            ["compare", "--baseline", "a,b", "--add", "b"],
            ["compare", "--scene", "ask", "--baseline", "a", "--add", "c"],
        ]
        with patch.object(ac_eval_cli.store, "load", side_effect=AssertionError), \
                patch.object(ac_eval_cli.store, "build", side_effect=AssertionError):
            for args in invalid:
                with self.subTest(args=args), self.assertRaises(cast.Fail) as err:
                    self.invoke(*args)
                self.assertEqual(err.exception.code, 1)
            self.assertIn("eval compare", self.invoke("--help"))

    def test_unmarked_or_miscounted_samples_rejected(self):
        self.demo["synthetic"] = False
        with self.assertRaises(cast.Fail):
            self.invoke("summary", "--fixture", self.fixture_file())
        self.demo["synthetic"] = True
        self.demo["expected"]["discovery"]["planned"] += 1
        with self.assertRaisesRegex(cast.Fail, "expected"):
            self.invoke("check", "--fixture", self.fixture_file())

    def test_duplicate_json_keys_and_nonfinite_numbers_rejected(self):
        path = self.base / "invalid.json"
        for fields in ('"synthetic":false,', '"value":NaN,', '"value":1e999,'):
            path.write_text("{" + fields + json.dumps(self.demo)[1:], encoding="utf-8")
            with self.subTest(fields=fields), self.assertRaises(cast.Fail):
                self.invoke("summary", "--fixture", str(path))

    def case(self, *args):
        proc = self.cli("case", *args, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_fake_case_dispatch_joins_runs_batches_and_no_findings(self):
        material = self.folder / "boundary.py"
        material.write_text("def check(value): return value > 0\n", encoding="utf-8")
        task = self.base / "task.txt"
        task.write_text("private test instructions", encoding="utf-8")
        for name in ("good", "other"):
            self.add_fake(name, body='import json; print(json.dumps({"result":json.dumps({"claims":[]})}))')

        cid = self.case("create", str(self.folder), "--task-file", str(task))["case_id"]
        plan = self.case("preview", cid, "--diff", "none", "--material", str(material), "--to", "good,other")
        self.assertEqual(self.report("build")["attempts"], 0)
        completed = self.case("run", cid, "--plan", plan["plan_id"], "--expect", plan["plan_digest"])
        self.assertEqual(self.report("summary")["total"]["planned"], 0)
        built = self.report("build")
        self.assertEqual(built["index_errors"], [])
        self.assertEqual((built["cases"], built["rounds"], built["attempts"]), (1, 1, 2))
        summary = self.report("summary", "--scene", "review")
        total = summary["total"]
        self.assertEqual((total["planned"], total["started"], total["delivered"]), (2, 2, 2))
        self.assertEqual(total["quality"]["no_findings"], 2)
        paired = self.report("compare", "--baseline", "good", "--add", "other")
        self.assertEqual(paired["paired_cases"], [cid])
        self.assertEqual(paired["increment"], 0)
        self.assertIsNone(paired["relative_increment"])
        detail = self.report("explain", "--case", cid)
        first = detail["rounds"][0]
        self.assertEqual(first["source_digest"], plan["source_digest"])
        self.assertEqual({a["run_id"] for a in first["attempts"]},
                         {a["run_id"] for a in completed["rounds"][0]["attempts"]})
        self.assertNotIn(task.read_text(encoding="utf-8"), json.dumps(detail))

    def test_adjudication_and_new_source_verification_remain_separate(self):
        source = self.folder / "boundary.py"
        source.write_text("def check(value): return value > 0\n", encoding="utf-8")
        task = self.base / "review.txt"
        task.write_text("Review zero boundary", encoding="utf-8")
        iid = "b" * 32

        def fake(name, payload):
            body = 'import json; print(json.dumps({"result":' + repr(json.dumps(payload)) + '}))'
            self.add_fake(name, body=body)

        fake("one", {"claims": []})
        fake("two", {"claims": [{"summary": "zero rejected", "location": "boundary.py:1"}]})
        cid = self.case("create", str(self.folder), "--task-file", str(task))["case_id"]

        def dispatch(members, *opts):
            plan = self.case("preview", cid, "--diff", "none", "--material", str(source),
                             "--to", members, *opts)
            return self.case("run", cid, "--plan", plan["plan_id"], "--expect", plan["plan_digest"])

        def decide(state, observed, **fields):
            evidence = {"source_digest": state["rounds"][-1]["source_digest"],
                        "location": "boundary.py:1", "method": "check(0)", "observed": observed}
            doc = {"schema": "case-decisions/v1", "case_id": cid,
                   "request_id": f"{state['revision']:032x}",
                   "changes": [dict(issue_id=iid, evidence=[evidence], **fields)]}
            decision = self.base / "decision.json"
            decision.write_text(json.dumps(doc), encoding="utf-8")
            return self.case("decide", cid, "--file", str(decision), "--if-rev", str(state["revision"]))

        first = dispatch("one,two")
        before = datetime.fromtimestamp(first["updated_at"] + .001, tz=timezone.utc).isoformat()
        accepted = decide(first, "zero rejected", claim_ids=list(first["claims"]), root_cause="off by one",
                          validity="confirmed", action="fix", severity="high")
        source.write_text("def check(value): return value >= 0\n", encoding="utf-8")
        decide(accepted, "old version fails at zero", repair="include zero")
        fake("two", {"claims": [], "verifications": [
            {"issue_id": iid, "prediction": "fixed", "evidence": "now includes zero"}]})
        second = dispatch("two", "--verify", iid)
        decide(second, "zero accepted", verification="verified")
        compare = ["compare", "--baseline", "one", "--add", "two"]
        self.report("build", "--as-of", before)
        self.assertIn("undecided", self.report(*compare)["excluded"][cid])
        self.assertEqual(self.report("build")["index_errors"], [])
        recovered = self.report(*compare)
        self.assertEqual(recovered["gain_by_case"], {cid: [iid]})
        self.assertEqual(recovered["gain_by_severity"], {"high": 1})
        self.assertEqual(recovered["delivery"]["planned"], 2)
        summary = self.report("summary")
        self.assertEqual(summary["total"]["planned"], 3)
        self.assertEqual(summary["verification"]["agreed_over_labeled_predictions"], [1, 1])
        detail = self.report("explain", "--case", cid, "--issue", iid)
        self.assertEqual(len(detail["rounds"]), 2)
        self.assertEqual(detail["verification_items"][0]["source_digest"], second["rounds"][-1]["source_digest"])
        self.assertNotIn("zero accepted", json.dumps(detail))

    def test_cli_entry_can_check_design_sample(self):
        result = self.cli("eval", "check", "--fixture", str(FIXTURE), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])
