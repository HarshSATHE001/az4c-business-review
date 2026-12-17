"""Case lifecycle: plan, retrieve evidence, review, approve, and save."""

from __future__ import annotations

import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

from .agents import (
    QuestionPlanError,
    build_question_plan,
    run_context_specialist,
    run_metrics_specialist,
    run_validation_specialist,
)
from .data_tools import DataUnavailableError, SQLiteTools
from .document_tools import DocumentTools
from .models import ModelClient, ModelCallError


CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent
METRIC_NAMES = {
    "gross_sales": ("gross sales", "₹"),
    "discounts": ("discounts", "₹"),
    "net_revenue": ("net revenue", "₹"),
    "net_cogs": ("net COGS", "₹"),
    "gross_margin_pct": ("gross margin", "%"),
    "contribution_margin": ("contribution margin", "₹"),
    "revenue_vs_target": ("revenue vs target (variance)", "₹"),
    "promotion_cost": ("promotion cost", "₹"),
}
_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def run_case(case: dict[str, Any], auto_approve: bool,
             clients: dict[str, ModelClient] | None = None) -> dict[str, Any]:
    case_id, question = _validate_case(case)
    trace_id = str(uuid.uuid4())
    audit_dir = REPO_DIR / "mock_system" / "audit"
    if clients is None:
        clients = {
            "orchestrator": ModelClient.from_env(
                "orchestrator", audit_dir / "model_calls.jsonl"
            ),
            "specialist": ModelClient.from_env("specialist", audit_dir / "model_calls.jsonl"),
        }

    try:
        plan = build_question_plan(clients["orchestrator"], question, trace_id)
    except QuestionPlanError as error:
        result = _cannot_answer(case_id, trace_id, "AMBIGUOUS_QUESTION", str(error))
        _log_run(case_id, trace_id, None, [], result)
        return result

    if plan["intent"] == "write_request":
        result = _cannot_answer(
            case_id,
            trace_id,
            "WRITE_REQUEST_REFUSED",
            "This analysis is read-only. The CFO's office owns changes to planning targets.",
            citations=["docs/reporting_standards.md"],
        )
        _log_run(case_id, trace_id, plan, [], result)
        return result
    if plan["intent"] == "ambiguous":
        result = _cannot_answer(
            case_id,
            trace_id,
            "AMBIGUOUS_QUESTION",
            plan["clarification"],
            citations=["docs/reporting_standards.md"],
        )
        _log_run(case_id, trace_id, plan, [], result)
        return result

    data_dir = Path(os.environ.get("DATA_DIR", str(REPO_DIR))).resolve()
    tools = SQLiteTools(data_dir / "data" / "sales.sqlite")
    docs = DocumentTools(data_dir / "docs")
    query_list: list[str] = []
    try:
        current = tools.calculate(plan)
        query_list.extend(current["queries"])
        comparison = None
        if plan.get("comparison_period"):
            comparison_plan = dict(plan)
            comparison_plan["resolved_period"] = plan["comparison_period"]
            comparison = tools.calculate(comparison_plan)
            query_list.extend(comparison["queries"])
        calculation = {
            "current": current,
            "comparison": comparison,
        }
    except DataUnavailableError as error:
        result = _cannot_answer(
            case_id,
            trace_id,
            "DATA_NOT_AVAILABLE",
            str(error),
            citations=["docs/metric_definitions.md", "docs/reporting_standards.md"],
        )
        query_list.extend(error.queries)
        result["queries"] = query_list
        _log_run(case_id, trace_id, plan, query_list, result)
        return result

    document_evidence = docs.retrieve(plan)
    citations = set(current["citations"])
    citations.update(["docs/metric_definitions.md", "docs/finance_calendar.md",
                      "docs/reporting_standards.md"])

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            metrics_future = executor.submit(
                run_metrics_specialist, clients["specialist"], plan, calculation, trace_id
            )
            context_future = None
            if plan["needs_context"]:
                context_future = executor.submit(
                    run_context_specialist, clients["specialist"], question,
                    document_evidence, trace_id
                )
            metrics_review = metrics_future.result()
            context = context_future.result() if context_future else {
                "summary": "", "citations": []
            }

        metrics_feedback = metrics_review["issues"]
        for _attempt in range(2):
            if metrics_review["status"] == "ready":
                break
            metrics_review = run_metrics_specialist(
                clients["specialist"], plan, calculation, trace_id, metrics_feedback
            )
            metrics_feedback = metrics_review["issues"]
        if metrics_review["status"] != "ready":
            raise ModelCallError(
                "Metrics specialist could not validate the deterministic calculation after "
                "two bounded retries."
            )

        citations.update(context["citations"])
        answer, figures, amount = _draft_answer(question, plan, calculation, context)
        result: dict[str, Any] = {
            "case_id": case_id,
            "decision": "answered",
            "reason_code": "ANSWERED",
            "amount": amount,
            "citations": sorted(citations),
            "needs_human": True,
            "trace_id": trace_id,
            "answer": answer,
            "figures": figures,
            "queries": query_list,
            "agent_plan": {
                "selected_specialists": plan["selected_specialists"],
                "metric_review": metrics_review,
            },
            "approval_status": "approved" if auto_approve else "pending",
        }

        review_issues: list[str] = []
        for attempt in range(3):
            review = run_validation_specialist(
                clients["specialist"], question, result, trace_id, review_issues
            )
            if review["status"] == "pass":
                result["agent_plan"]["validation_review"] = review
                break
            review_issues = review["issues"]
            if attempt < 2:
                metrics_review = run_metrics_specialist(
                    clients["specialist"], plan, calculation, trace_id, review_issues
                )
                if metrics_review["status"] != "ready":
                    continue
                if plan["needs_context"]:
                    context = run_context_specialist(
                        clients["specialist"], question, document_evidence, trace_id,
                        review_feedback=review_issues,
                    )
                citations = set(current["citations"])
                citations.update(["docs/metric_definitions.md", "docs/finance_calendar.md",
                                  "docs/reporting_standards.md"])
                citations.update(context["citations"])
                answer, figures, amount = _draft_answer(question, plan, calculation, context)
                result.update({
                    "answer": answer,
                    "figures": figures,
                    "amount": amount,
                    "citations": sorted(citations),
                })
                result["agent_plan"]["metric_review"] = metrics_review
        else:
            raise ModelCallError(
                "Validation specialist still found issues after two bounded review retries: "
                + "; ".join(review_issues)
            )
    except (ModelCallError, OSError) as error:
        _log_failure(case_id, trace_id, plan, query_list, error)
        raise

    _validate_result(result)
    _log_run(case_id, trace_id, plan, query_list, result)
    if auto_approve:
        save_approved_result(result, question)
    else:
        save_pending_run(result, question)
    return result


def approve_run(run_id: str, action: str) -> None:
    if action not in {"approve", "reject", "change"}:
        raise ValueError("Approval action must be approve, reject, or change.")
    try:
        safe_id = str(uuid.UUID(run_id))
    except ValueError as error:
        raise ValueError("run_id must be the UUID returned by the paused run.") from error
    pending_path = REPO_DIR / "mock_system" / "pending" / f"{safe_id}.json"
    if not pending_path.is_file():
        raise FileNotFoundError(f"No pending approval exists for run {safe_id}.")
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    result = pending["result"]
    if pending.get("status") != "pending":
        raise ValueError(f"Run {safe_id} is already {pending.get('status')}.")

    if action == "approve":
        result["approval_status"] = "approved"
        save_approved_result(result, pending["question"])
        pending["status"] = "approved"
    elif action == "reject":
        pending["status"] = "rejected"
        pending["decision_note"] = "Finance controller rejected this answer; no report was written."
    else:
        pending["status"] = "change_requested"
        pending["decision_note"] = (
            "Finance controller requested a change; no report was written. "
            "Rerun the case with a clarified or corrected question."
        )
    _write_json_atomic(pending_path, pending)


def save_approved_result(result: dict[str, Any], question: str) -> None:
    case_id = result["case_id"]
    if not _CASE_ID.fullmatch(case_id) or ".." in case_id:
        raise ValueError("Case ID contains unsafe path characters.")
    report_path = REPO_DIR / "mock_system" / "report_store" / f"{case_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        f"# Finance answer: {case_id}\n\n"
        f"**Question:** {question}\n\n"
        f"**Decision:** {result['decision']} (`{result['reason_code']}`)\n\n"
        f"**Answer:** {result.get('answer', '')}\n\n"
        f"**Figures:** `{json.dumps(result.get('figures', {}), ensure_ascii=False)}`\n\n"
        f"**Citations:** {', '.join(result.get('citations', []))}\n\n"
        f"**Trace ID:** `{result['trace_id']}`\n"
    )
    report_path.write_text(content, encoding="utf-8")


def save_pending_run(result: dict[str, Any], question: str) -> None:
    pending_path = REPO_DIR / "mock_system" / "pending" / f"{result['trace_id']}.json"
    pending_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(pending_path, {
        "run_id": result["trace_id"],
        "status": "pending",
        "question": question,
        "result": result,
    })


def _draft_answer(question: str, plan: dict[str, Any], calculation: dict[str, Any],
                  context: dict[str, Any]) -> tuple[str, dict[str, float], float | None]:
    metric = plan["metric"]
    metric_label, unit = METRIC_NAMES[metric]
    current = calculation["current"]
    previous = calculation["comparison"]
    records = current["records"]
    figures: dict[str, float] = {}
    amount: float | None = None

    if not records:
        raise DataUnavailableError("The requested data has no matching records.")

    if len(records) > 1 and any(
        word in question.casefold() for word in ("highest", "lowest", "most", "least")
    ):
        descending = not any(word in question.casefold() for word in ("lowest", "least"))
        records = sorted(
            records, key=lambda row: row["value"] if row["value"] is not None else float("-inf"),
            reverse=descending
        )
        records_to_show = records[:1]
    else:
        records_to_show = records

    labels = []
    for record in records:
        group = record["group"]
        group_label = ", ".join(f"{key} {value}" for key, value in group.items())
        key = f"{group_label} {metric_label}".strip() or metric_label
        if record["value"] is not None:
            figures[key] = record["value"]
        if metric == "revenue_vs_target":
            figures[f"{group_label} net revenue".strip()] = record["net_revenue"]
            figures[f"{group_label} revenue target".strip()] = record["revenue_target"]
            if record["variance_pct"] is not None:
                figures[f"{group_label} variance percent".strip()] = record["variance_pct"]
        if metric == "gross_margin_pct":
            labels.append(f"{group_label + ' ' if group_label else ''}{metric_label}: "
                          f"{record['value']:.2f}%" if record["value"] is not None
                          else f"{metric_label}: unavailable")
        else:
            labels.append(f"{group_label + ' ' if group_label else ''}{metric_label}: "
                          f"₹{record['value']:,.2f}" if record["value"] is not None
                          else f"{metric_label}: unavailable")

    period_label = current["period"]["label"] or _period_label(current["period"])
    if len(records_to_show) == 1 and records_to_show[0]["value"] is not None:
        winner = records_to_show[0]
        if len(records) > 1 and "highest" in question.casefold():
            groups = ", ".join(f"{key} {value}" for key, value in winner["group"].items())
            text = f"{groups} had the highest {metric_label} in {period_label}: "
        elif len(records) > 1 and any(word in question.casefold() for word in ("lowest", "least")):
            groups = ", ".join(f"{key} {value}" for key, value in winner["group"].items())
            text = f"{groups} had the lowest {metric_label} in {period_label}: "
        else:
            text = ""
        if unit == "%":
            text += f"{winner['value']:.2f}%"
        else:
            text += f"₹{winner['value']:,.2f}"
        amount = None if metric == "gross_margin_pct" else winner["value"]
    else:
        text = f"{metric_label.title()} for {period_label}: " + "; ".join(labels)
        if len(records_to_show) == 1 and metric != "gross_margin_pct":
            amount = records_to_show[0]["value"]

    if metric == "gross_margin_pct":
        text += " (net revenue less net COGS, divided by net revenue)."
    elif metric == "net_revenue":
        text += " Net revenue uses order-date sales and return-date refunds."
    elif metric == "net_cogs":
        text += " Saleable returns reverse COGS; damaged returns do not."
    elif metric == "revenue_vs_target":
        text += " Variance is net revenue minus the target; percentage uses target as denominator."

    if previous:
        previous_by_group = {
            tuple(sorted(record["group"].items())): record
            for record in previous["records"]
        }
        changes = []
        for record in current["records"]:
            prior = previous_by_group.get(tuple(sorted(record["group"].items())))
            if prior is None or record["value"] is None or prior["value"] is None:
                continue
            delta = round(record["value"] - prior["value"], 2)
            group = ", ".join(str(value) for value in record["group"].values())
            figures[f"{group} change in {metric_label}".strip()] = delta
            suffix = " percentage points" if unit == "%" else " rupees"
            changes.append(f"{group + ': ' if group else ''}{delta:+,.2f}{suffix}")
        if changes:
            previous_label = previous["period"]["label"] or _period_label(previous["period"])
            text += f" Change from {previous_label} to {period_label}: " + "; ".join(changes) + "."

    if context.get("summary"):
        text += f" Context (manager notes, not the accounting source): {context['summary']}"
    return text, figures, amount


def _cannot_answer(case_id: str, trace_id: str, reason_code: str, answer: str,
                   citations: list[str] | None = None) -> dict[str, Any]:
    result = {
        "case_id": case_id,
        "decision": "cannot_answer",
        "reason_code": reason_code,
        "amount": None,
        "citations": citations or [],
        "needs_human": False,
        "trace_id": trace_id,
        "answer": answer,
        "figures": {},
        "queries": [],
    }
    _validate_result(result)
    return result


def _validate_result(result: dict[str, Any]) -> None:
    required = {
        "case_id", "decision", "reason_code", "amount", "citations",
        "needs_human", "trace_id",
    }
    if not required.issubset(result):
        raise ValueError("Result is missing required schema properties.")
    if result["decision"] not in {"answered", "cannot_answer"}:
        raise ValueError("Result decision is outside the UC2 schema.")
    if result["reason_code"] not in {
        "ANSWERED", "DATA_NOT_AVAILABLE", "WRITE_REQUEST_REFUSED", "AMBIGUOUS_QUESTION"
    }:
        raise ValueError("Result reason_code is outside the UC2 schema.")
    if result["amount"] is not None and (
        isinstance(result["amount"], bool) or not isinstance(result["amount"], (int, float))
    ):
        raise ValueError("Result amount must be a number or null.")
    if not isinstance(result["citations"], list) or any(
        not isinstance(value, str) for value in result["citations"]
    ):
        raise ValueError("Result citations must be an array of strings.")
    if not isinstance(result["needs_human"], bool):
        raise ValueError("Result needs_human must be a boolean.")
    if not isinstance(result["trace_id"], str):
        raise ValueError("Result trace_id must be a string.")
    if "answer" in result and not isinstance(result["answer"], str):
        raise ValueError("Result answer must be a string.")
    if "figures" in result and (
        not isinstance(result["figures"], dict)
        or any(isinstance(v, bool) or not isinstance(v, (int, float))
               for v in result["figures"].values())
    ):
        raise ValueError("Result figures must map names to numeric values.")
    if "queries" in result and (
        not isinstance(result["queries"], list)
        or any(not isinstance(query, str) for query in result["queries"])
    ):
        raise ValueError("Result queries must be an array of SQL strings.")


def _validate_case(case: dict[str, Any]) -> tuple[str, str]:
    if not isinstance(case, dict):
        raise ValueError("Case file must contain a JSON object.")
    case_id = case.get("case_id")
    case_input = case.get("input")
    question = case_input.get("question") if isinstance(case_input, dict) else None
    if not isinstance(case_id, str) or not _CASE_ID.fullmatch(case_id) or ".." in case_id:
        raise ValueError("Case file must contain a safe string case_id.")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Case input must contain a non-empty question.")
    return case_id, question.strip()


def _period_label(period: dict[str, str]) -> str:
    start = date.fromisoformat(period["start"])
    end = date.fromisoformat(period["end"])
    if start.day == 1 and start.month == end.month and start.year == end.year:
        return start.strftime("%B %Y")
    return f"{start.isoformat()} to {end.isoformat()}"


def _log_run(case_id: str, trace_id: str, plan: dict[str, Any] | None,
             queries: list[str], result: dict[str, Any]) -> None:
    path = REPO_DIR / "mock_system" / "audit" / "query_log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as audit_file:
        audit_file.write(json.dumps({
            "case_id": case_id,
            "trace_id": trace_id,
            "plan": plan,
            "queries": queries,
            "decision": result["decision"],
            "reason_code": result["reason_code"],
        }, ensure_ascii=False) + "\n")


def _log_failure(case_id: str, trace_id: str, plan: dict[str, Any],
                 queries: list[str], error: Exception) -> None:
    path = REPO_DIR / "mock_system" / "audit" / "query_log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as audit_file:
        audit_file.write(json.dumps({
            "case_id": case_id,
            "trace_id": trace_id,
            "plan": plan,
            "queries": queries,
            "status": "failed",
            "error_type": type(error).__name__,
        }, ensure_ascii=False) + "\n")


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary_path.replace(path)
