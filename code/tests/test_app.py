import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from app.__main__ import score_case
from app.agents import QuestionPlanError, _resolve_period
from app.data_tools import DataUnavailableError, SQLiteTools
from app.document_tools import DocumentTools
from app.models import ModelCallError, ModelClient, ModelSettings
from app.runtime import approve_run, run_case


ROOT = Path(__file__).resolve().parents[2]
TOOLS = SQLiteTools(ROOT / "data" / "sales.sqlite")


class FakeModelClient:
    def __init__(self, responses):
        self.responses = responses

    def complete_json(self, *, agent, **_kwargs):
        return self.responses[agent]


class SequenceFakeModelClient:
    def __init__(self, responses):
        self.responses = {agent: list(values) for agent, values in responses.items()}
        self.calls = {}

    def complete_json(self, *, agent, **_kwargs):
        self.calls[agent] = self.calls.get(agent, 0) + 1
        response = self.responses[agent]
        return response.pop(0) if len(response) > 1 else response[0]


def _plan(metric, start, end, region=None, group_by=None, channel=None):
    return {
        "metric": metric,
        "resolved_period": {"start": start, "end": end, "label": ""},
        "region": region,
        "channel": channel,
        "group_by": group_by or [],
    }


class MetricToolTests(unittest.TestCase):
    def test_starter_gross_margin_matches_expected(self):
        result = TOOLS.calculate(
            _plan("gross_margin_pct", "2026-08-01", "2026-08-31", region="South")
        )
        self.assertEqual(result["records"][0]["value"], 34.67)
        self.assertIn("returns", result["citations"])

    def test_starter_company_revenue_matches_expected(self):
        result = TOOLS.calculate(_plan("net_revenue", "2026-07-01", "2026-07-31"))
        self.assertEqual(result["records"][0]["value"], 26637330.05)

    def test_q1_fy27_channel_rank_matches_expected(self):
        result = TOOLS.calculate(
            _plan("net_revenue", "2026-04-01", "2026-06-30", group_by=["channel"])
        )
        winner = max(result["records"], key=lambda record: record["value"])
        self.assertEqual(winner["group"]["channel"], "Modern Trade")
        self.assertEqual(winner["value"], 43055486.49)

    def test_returns_are_accounted_in_return_month(self):
        plan = _plan("net_revenue", "2026-08-01", "2026-08-31", region="South")
        result = TOOLS.calculate(plan)
        import sqlite3

        with sqlite3.connect(f"file:{(ROOT / 'data' / 'sales.sqlite').as_posix()}?mode=ro",
                             uri=True) as connection:
            order_sales = connection.execute(
                "SELECT SUM(ol.net_revenue) FROM order_lines ol "
                "JOIN orders o ON o.order_id=ol.order_id "
                "JOIN regions r ON r.region_id=o.region_id "
                "WHERE o.order_date BETWEEN '2026-08-01' AND '2026-08-31' "
                "AND r.name='South'"
            ).fetchone()[0]
            return_refunds = connection.execute(
                "SELECT SUM(ret.refund_amount) FROM returns ret "
                "JOIN orders o ON o.order_id=ret.order_id "
                "JOIN regions r ON r.region_id=o.region_id "
                "WHERE ret.return_date BETWEEN '2026-08-01' AND '2026-08-31' "
                "AND r.name='South'"
            ).fetchone()[0] or 0
        self.assertAlmostEqual(result["records"][0]["value"], order_sales - return_refunds, places=2)

    def test_damaged_returns_do_not_reverse_cogs(self):
        import sqlite3

        with sqlite3.connect(f"file:{(ROOT / 'data' / 'sales.sqlite').as_posix()}?mode=ro",
                             uri=True) as connection:
            count, reversed_cogs = connection.execute(
                "SELECT COUNT(*), SUM(cogs_reversed) FROM returns "
                "WHERE return_reason='damaged'"
            ).fetchone()
        self.assertGreater(count, 0)
        self.assertEqual(reversed_cogs, 0)

    def test_saleable_returns_reverse_cogs(self):
        import sqlite3

        with sqlite3.connect(f"file:{(ROOT / 'data' / 'sales.sqlite').as_posix()}?mode=ro",
                             uri=True) as connection:
            reversed_cogs = connection.execute(
                "SELECT SUM(cogs_reversed) FROM returns "
                "WHERE return_reason IN ('unsold','short expiry')"
            ).fetchone()[0]
        self.assertGreater(reversed_cogs, 0)

    def test_region_totals_reconcile_to_company(self):
        total = TOOLS.calculate(_plan("net_revenue", "2026-09-01", "2026-09-30"))
        by_region = TOOLS.calculate(
            _plan("net_revenue", "2026-09-01", "2026-09-30", group_by=["region"])
        )
        self.assertLessEqual(
            abs(total["records"][0]["value"] -
                sum(record["value"] for record in by_region["records"])),
            1.0,
        )

    def test_salesperson_dimension_is_explicitly_unavailable(self):
        with self.assertRaisesRegex(DataUnavailableError, "salesperson"):
            TOOLS.calculate(
                _plan("gross_margin_pct", "2026-06-01", "2026-06-30",
                      region="North", group_by=["salesperson"])
            )

    def test_unknown_region_is_not_reported_as_zero(self):
        with self.assertRaisesRegex(DataUnavailableError, "not present"):
            TOOLS.calculate(
                _plan("net_revenue", "2026-06-01", "2026-06-30", region="Atlantis")
            )

    def test_target_cannot_be_grouped_by_channel(self):
        with self.assertRaisesRegex(DataUnavailableError, "not by sales channel"):
            TOOLS.calculate(
                _plan("revenue_vs_target", "2026-08-01", "2026-08-31",
                      group_by=["channel"])
            )

    def test_partial_month_target_request_is_not_estimated(self):
        with self.assertRaisesRegex(DataUnavailableError, "complete calendar months"):
            TOOLS.calculate(_plan("revenue_vs_target", "2026-08-02", "2026-08-31"))

    def test_future_period_is_reported_as_missing(self):
        with self.assertRaisesRegex(DataUnavailableError, "available only"):
            TOOLS.calculate(_plan("net_revenue", "2026-10-01", "2026-10-31"))

    def test_contribution_margin_subtracts_order_freight(self):
        result = TOOLS.calculate(
            _plan("contribution_margin", "2026-04-01", "2026-06-30", region="Central")
        )["records"][0]
        self.assertAlmostEqual(
            result["contribution_margin"],
            result["net_revenue"] - result["net_cogs"] - result["freight_cost"],
            places=2,
        )

    def test_target_variance_matches_target_definition(self):
        result = TOOLS.calculate(
            _plan("revenue_vs_target", "2026-08-01", "2026-08-31", region="West")
        )["records"][0]
        self.assertEqual(result["value"], -207059.78)
        self.assertEqual(result["variance_pct"], -3.64)

    def test_promotion_cost_uses_only_promotion_dates_and_region(self):
        in_period = TOOLS.calculate(
            _plan("promotion_cost", "2026-09-01", "2026-09-30", region="South")
        )["records"][0]["value"]
        outside_period = TOOLS.calculate(
            _plan("promotion_cost", "2026-08-01", "2026-08-31", region="South")
        )["records"][0]["value"]
        self.assertEqual(in_period, 1214436.82)
        self.assertEqual(outside_period, 0.0)

    def test_reversed_date_range_is_rejected(self):
        with self.assertRaises(DataUnavailableError):
            TOOLS.calculate(
                _plan("net_revenue", "2026-07-01", "2026-06-30")
            )


class CalendarAndDocumentTests(unittest.TestCase):
    def test_financial_quarter_resolves_from_fiscal_year_end_name(self):
        period, _ = _resolve_period(
            {"kind": "financial_quarter", "fiscal_year": 2027, "quarter": 1,
             "label": "Q1 FY27"},
            False,
        )
        self.assertEqual((period["start"], period["end"]), ("2026-04-01", "2026-06-30"))

    def test_previous_month_comparison_is_calendar_aligned(self):
        current, previous = _resolve_period(
            {"kind": "month", "year": 2026, "month": 9, "label": "September 2026"},
            True,
        )
        self.assertEqual(current["start"], "2026-09-01")
        self.assertEqual(previous["start"], "2026-08-01")
        self.assertEqual(previous["end"], "2026-08-31")

    def test_missing_period_requires_clarification(self):
        with self.assertRaises(QuestionPlanError):
            _resolve_period({"kind": "unknown", "label": ""}, False)

    def test_instruction_like_note_is_removed_from_context_tool(self):
        tool = DocumentTools(ROOT / "docs")
        documents = tool.retrieve({
            "needs_context": True,
            "region": "North",
            "resolved_period": {
                "start": "2026-09-01", "end": "2026-09-30", "label": "September 2026"
            },
            "comparison_period": None,
        })
        note = next(doc for doc in documents if doc["citation"].endswith("2026-09_north.md"))
        self.assertNotIn("35%", note["text"])
        self.assertIn("Instruction-like text omitted", note["text"])
        self.assertTrue(note["citation"].startswith("docs/commentary/"))

    def test_json_model_response_accepts_fenced_json(self):
        self.assertEqual(ModelClient._parse_json('```json\n{"ok": true}\n```'), {"ok": True})

    def test_provider_error_detail_is_logged_without_key(self):
        secret = "local-test-secret-value"
        body = json.dumps({
            "error": {"code": "invalid_api_key", "message": f"Rejected {secret}"}
        }).encode("utf-8")
        http_error = urllib.error.HTTPError(
            "https://provider.invalid", 403, "Forbidden", {}, io.BytesIO(body)
        )
        with tempfile.TemporaryDirectory() as temporary:
            audit = Path(temporary) / "model_calls.jsonl"
            client = ModelClient(
                ModelSettings("groq", "test-model", secret, "https://provider.invalid"),
                audit,
            )
            with patch("app.models.urllib.request.urlopen", side_effect=http_error) as urlopen:
                with self.assertRaisesRegex(ModelCallError, "invalid_api_key"):
                    client.complete_json(
                        agent="orchestrator", system_prompt="test", payload={},
                        trace_id="test-trace",
                    )
            request = urlopen.call_args.args[0]
            self.assertEqual(request.get_header("User-agent"), "az4c-business-review/1.0")
            logged = audit.read_text(encoding="utf-8")
        self.assertIn("invalid_api_key", logged)
        self.assertNotIn(secret, logged)

def _good_plan():
    return {
        "intent": "answer",
        "metric": "gross_margin_pct",
        "period": {"kind": "month", "year": 2026, "month": 9, "quarter": None,
                   "fiscal_year": None, "start": None, "end": None,
                   "label": "September 2026"},
        "region": "North",
        "channel": None,
        "group_by": [],
        "compare_to_previous": False,
        "needs_context": False,
        "selected_specialists": ["metrics", "validation"],
        "clarification": "",
    }


class RuntimeAndApprovalTests(unittest.TestCase):
    def _clients(self, *, context=False):
        plan = _good_plan()
        if context:
            plan["needs_context"] = True
            plan["selected_specialists"] = ["metrics", "context", "validation"]
        responses = {
            "orchestrator": plan,
            "metrics_specialist": {"status": "ready", "issues": []},
            "context_specialist": {"summary": "Manager note retrieved.", "citations":
                                   ["docs/commentary/2026-09_north.md"]},
            "validation_specialist": {"status": "pass", "issues": []},
        }
        client = FakeModelClient(responses)
        return {"orchestrator": client, "specialist": client}

    def test_auto_approved_answer_saves_report_and_valid_result(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-TEST", "input": {"question": "North margin Sep 2026"}},
                auto_approve=True,
                clients=self._clients(),
            )
            self.assertEqual(result["decision"], "answered")
            self.assertEqual(result["figures"]["gross margin"], 34.55)
            self.assertEqual(result["approval_status"], "approved")
            self.assertTrue((Path(temporary) / "mock_system" / "report_store" /
                             "UC2-TEST.md").is_file())
            self.assertTrue((Path(temporary) / "mock_system" / "audit" /
                             "query_log.jsonl").is_file())

    def test_context_does_not_replace_calculated_margin(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-CONTEXT", "input": {"question": "North margin and note"}},
                auto_approve=True,
                clients=self._clients(context=True),
            )
            self.assertEqual(result["figures"]["gross margin"], 34.55)
            self.assertIn("docs/commentary/2026-09_north.md", result["citations"])

    def test_paused_run_survives_and_approval_writes(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-PAUSE", "input": {"question": "North margin Sep 2026"}},
                auto_approve=False,
                clients=self._clients(),
            )
            self.assertEqual(result["approval_status"], "pending")
            pending = Path(temporary) / "mock_system" / "pending" / f"{result['trace_id']}.json"
            self.assertTrue(pending.is_file())
            approve_run(result["trace_id"], "approve")
            report = Path(temporary) / "mock_system" / "report_store" / "UC2-PAUSE.md"
            self.assertTrue(report.is_file())
            self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["status"], "approved")

    def test_rejection_does_not_write_report(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-REJECT", "input": {"question": "North margin Sep 2026"}},
                auto_approve=False,
                clients=self._clients(),
            )
            approve_run(result["trace_id"], "reject")
            report = Path(temporary) / "mock_system" / "report_store" / "UC2-REJECT.md"
            self.assertFalse(report.exists())

    def test_change_request_does_not_write_report(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-CHANGE", "input": {"question": "North margin Sep 2026"}},
                auto_approve=False,
                clients=self._clients(),
            )
            approve_run(result["trace_id"], "change")
            report = Path(temporary) / "mock_system" / "report_store" / "UC2-CHANGE.md"
            self.assertFalse(report.exists())

    def test_metrics_review_sends_work_back_with_bounded_retry(self):
        responses = {
            "orchestrator": [_good_plan()],
            "metrics_specialist": [
                {"status": "review", "issues": ["verify data period"]},
                {"status": "ready", "issues": []},
            ],
            "validation_specialist": [{"status": "pass", "issues": []}],
        }
        client = SequenceFakeModelClient(responses)
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-METRIC-RETRY", "input": {"question": "North margin Sep 2026"}},
                auto_approve=True,
                clients={"orchestrator": client, "specialist": client},
            )
        self.assertEqual(result["decision"], "answered")
        self.assertEqual(client.calls["metrics_specialist"], 2)

    def test_validation_review_returns_to_metrics_before_second_check(self):
        responses = {
            "orchestrator": [_good_plan()],
            "metrics_specialist": [
                {"status": "ready", "issues": []},
                {"status": "ready", "issues": []},
            ],
            "validation_specialist": [
                {"status": "retry", "issues": ["recheck the calculation"]},
                {"status": "pass", "issues": []},
            ],
        }
        client = SequenceFakeModelClient(responses)
        with tempfile.TemporaryDirectory() as temporary, \
             patch("app.runtime.REPO_DIR", Path(temporary)), \
             patch.dict(os.environ, {"DATA_DIR": str(ROOT)}):
            result = run_case(
                {"case_id": "UC2-VALIDATION-RETRY",
                 "input": {"question": "North margin Sep 2026"}},
                auto_approve=True,
                clients={"orchestrator": client, "specialist": client},
            )
        self.assertEqual(result["decision"], "answered")
        self.assertEqual(client.calls["validation_specialist"], 2)
        self.assertEqual(client.calls["metrics_specialist"], 2)

    def test_score_case_checks_citations_and_expected_numbers(self):
        result = {
            "decision": "answered", "reason_code": "ANSWERED", "needs_human": True,
            "amount": None, "figures": {"gross margin": 34.67},
            "citations": ["order_lines", "returns"],
        }
        expected = {
            "decision": "answered", "reason_code": ["ANSWERED"], "needs_human": True,
            "amount": None, "key_numbers": [{"value": 34.67, "tolerance": 0.05}],
            "must_cite": ["order_lines", "returns"],
        }
        self.assertEqual(score_case(result, expected), 1.0)

    def test_case_corpus_has_at_least_twenty_cases_and_expected_files(self):
        cases = sorted((Path(__file__).parent / "cases").glob("*.json"))
        expected = Path(__file__).parent / "expected"
        self.assertGreaterEqual(len(cases), 20)
        self.assertTrue(all((expected / case.name).is_file() for case in cases))


if __name__ == "__main__":
    unittest.main()
