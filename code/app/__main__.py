"""Entry point for your system. Run these from the code/ folder:

    python -m app run --case ../samples/UC2-S01.json --out out/UC2-S01.json
    python -m app run --case <case.json> --out <result.json> --auto-approve
    python -m app approve <run_id> --action approve|reject|change
    python -m app eval --cases tests/cases

Keep the command names and options. Everything behind them is yours to build,
in this package or in modules it imports.

eval writes tests/score.json when it runs tests/cases, in this format:
    {"cases": 20, "score": 85.0, "per_case": [{"case_id": "...", "score": 1.0}]}
score is 0 to 100; each per_case score is 0 to 1.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from .models import ModelClient
from .runtime import approve_run, run_case

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent


def load_env_file(path: Path) -> None:
    """Load KEY=value lines from code/.env. Variables already set take priority."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env_file(CODE_DIR / ".env")

def cmd_run(args) -> None:
    try:
        case = json.loads(Path(args.case).read_text(encoding="utf-8"))
        result = run_case(case, args.auto_approve)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        if result.get("approval_status") == "pending":
            print(f"Run paused for finance-controller approval: {result['trace_id']}")
        else:
            print(f"Run completed: {result['decision']} ({result['reason_code']})")
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
        print(f"Run failed: {error}", file=sys.stderr)
        raise SystemExit(2) from error


def cmd_eval(args) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    audit_path = REPO_DIR / "mock_system" / "audit" / "model_calls.jsonl"
    for role in ("orchestrator", "specialist"):
        ModelClient.from_env(role, audit_path)
    per_case = []
    for case_file in sorted(cases_dir.glob("*.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
        try:
            result = run_case(case, auto_approve=True)
            out = CODE_DIR / "out" / case_file.name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            score = score_case(result, expected)
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as e:
            print(f"{case['case_id']}: {type(e).__name__}: {e}", file=sys.stderr)
            score = 0.0
        per_case.append({"case_id": case["case_id"], "score": score})
        print(f"{case['case_id']}  {score:.2f}")
    total = round(100 * sum(c["score"] for c in per_case) / len(per_case), 1) if per_case else 0.0
    print(f"Score: {total}% over {len(per_case)} cases")
    if cases_dir.is_relative_to(CODE_DIR / "tests"):
        report = {"cases": len(per_case), "score": total, "per_case": per_case}
        (CODE_DIR / "tests" / "score.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def cmd_approve(args) -> None:
    approve_run(args.run_id, args.action)
    print(f"Run {args.run_id}: {args.action}")


def score_case(result: dict, expected: dict) -> float:
    checks: list[bool] = [
        result.get("decision") == expected.get("decision"),
        result.get("reason_code") in expected.get("reason_code", []),
        result.get("needs_human") == expected.get("needs_human"),
    ]

    expected_amount = expected.get("amount")
    actual_amount = result.get("amount")
    if expected_amount is None:
        checks.append(actual_amount is None)
    elif not isinstance(actual_amount, (int, float)):
        checks.append(False)
    else:
        checks.append(
            abs(actual_amount - expected_amount["value"]) <= expected_amount["tolerance"]
        )

    actual_numbers = []
    if isinstance(actual_amount, (int, float)):
        actual_numbers.append(float(actual_amount))
    figures = result.get("figures", {})
    if isinstance(figures, dict):
        actual_numbers.extend(
            float(value) for value in figures.values()
            if isinstance(value, (int, float))
        )
    expected_numbers = expected.get("key_numbers", [])
    checks.append(all(
        any(abs(value - candidate["value"]) <= candidate["tolerance"]
            for value in actual_numbers)
        for candidate in expected_numbers
    ))
    citations = set(result.get("citations", []))
    checks.append(set(expected.get("must_cite", [])).issubset(citations))
    return round(sum(checks) / len(checks), 2)


def cmd_compare(args) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    profiles = [
        ("model_a", args.provider_a, args.model_a, args.input_rate_a, args.output_rate_a),
        ("model_b", args.provider_b, args.model_b, args.input_rate_b, args.output_rate_b),
    ]
    report: dict[str, dict] = {}
    for label, provider, model, input_rate, output_rate in profiles:
        profile_results = []
        total_input_tokens = 0
        total_output_tokens = 0
        total_duration_ms = 0.0
        scores = []
        audit_path = REPO_DIR / "mock_system" / "audit" / "model_calls.jsonl"
        clients = {
            role: ModelClient.from_env(
                role, audit_path, provider_override=provider, model_override=model
            )
            for role in ("orchestrator", "specialist")
        }
        for case_file in sorted(cases_dir.glob("*.json")):
            case = json.loads(case_file.read_text(encoding="utf-8"))
            expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
            started = time.monotonic()
            result = run_case(case, auto_approve=True, clients=clients)
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            calls = _calls_for_trace(audit_path, result["trace_id"])
            input_tokens = sum(call.get("prompt_tokens", 0) for call in calls)
            output_tokens = sum(call.get("completion_tokens", 0) for call in calls)
            total_input_tokens += input_tokens
            total_output_tokens += output_tokens
            total_duration_ms += duration_ms
            score = score_case(result, expected)
            scores.append(score)
            profile_results.append({
                "case_id": case["case_id"],
                "score": score,
                "duration_ms": duration_ms,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            })
        estimated_cost = None
        if total_input_tokens or total_output_tokens:
            estimated_cost = (
                total_input_tokens * args_rate(input_rate) / 1_000_000
                + total_output_tokens * args_rate(output_rate) / 1_000_000
            )
        report[label] = {
            "provider": provider,
            "model": model,
            "cases": len(scores),
            "score": round(100 * sum(scores) / len(scores), 1) if scores else 0.0,
            "total_duration_ms": round(total_duration_ms, 2),
            "average_duration_ms": round(total_duration_ms / len(scores), 2) if scores else 0,
            "input_tokens": total_input_tokens,
            "output_tokens": total_output_tokens,
            "estimated_cost_usd": round(estimated_cost, 6),
            "rates_usd_per_million_tokens": {
                "input": input_rate, "output": output_rate
            },
            "per_case": profile_results,
        }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


def args_rate(value: float) -> float:
    if value < 0:
        raise ValueError("Token rates cannot be negative.")
    return value


def _calls_for_trace(audit_path: Path, trace_id: str) -> list[dict]:
    if not audit_path.is_file():
        return []
    records = []
    for line in audit_path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record.get("trace_id") == trace_id:
            records.append(record)
    return records


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description="UC2: Business review analyst")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run one case end to end and write the result")
    p.add_argument("--case", required=True, help="case JSON file")
    p.add_argument("--out", required=True, help="where to write the result JSON")
    p.add_argument("--auto-approve", action="store_true", help="approve at the approval step without waiting")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("eval", help="run every case in a folder and print the score")
    p.add_argument("--cases", required=True, help="folder of case JSON files")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("approve", help="resume a paused run")
    p.add_argument("run_id")
    p.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("compare", help="evaluate the same cases on two models")
    p.add_argument("--cases", required=True, help="folder of case JSON files")
    p.add_argument("--provider-a", required=True, choices=["groq", "gemini"])
    p.add_argument("--model-a", required=True)
    p.add_argument("--input-rate-a", required=True, type=float, help="USD per million input tokens")
    p.add_argument("--output-rate-a", required=True, type=float, help="USD per million output tokens")
    p.add_argument("--provider-b", required=True, choices=["groq", "gemini"])
    p.add_argument("--model-b", required=True)
    p.add_argument("--input-rate-b", required=True, type=float, help="USD per million input tokens")
    p.add_argument("--output-rate-b", required=True, type=float, help="USD per million output tokens")
    p.add_argument("--out", default="out/model_comparison.json")
    p.set_defaults(func=cmd_compare)

    args = parser.parse_args()
    try:
        args.func(args)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Command failed: {error}", file=sys.stderr)
        raise SystemExit(2) from error


if __name__ == "__main__":
    main()
