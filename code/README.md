# UC2 Business Review Analyst

This project answers a finance question from the supplied data pack, explains the
calculation, and saves an answer only after finance-controller approval.

## Setup

Use Python 3.12. The implementation uses only the standard library.

From the repository root, first verify the required activity-recording settings:

```powershell
py -3.12 check_setup.py
```

In `code/`, copy `.env.example` to `.env` and add a Groq and/or Gemini API key.
Do not commit `.env`. If only one provider key is configured, set both
`ORCHESTRATOR_PROVIDER` and `SPECIALIST_PROVIDER` to that provider. Defaults are
Groq `openai/gpt-oss-120b` and Gemini `gemini-3.5-flash-lite`. Provider base URLs are
read from the supplied environment variables.

No packages need installing. To use a data pack elsewhere, set `DATA_DIR` to its
root directory before invoking the app.

## Run

Run commands from this directory (`code/`):

```powershell
$env:DATA_DIR = ".."
py -3.12 -m app run --case ../samples/UC2-S01.json --out out/UC2-S01.json
py -3.12 -m app run --case ../samples/UC2-S01.json --out out/UC2-S01.json --auto-approve
py -3.12 -m app eval --cases tests/cases
py -3.12 -m unittest discover -s tests -v
```

Without `--auto-approve`, an answered run is saved to `mock_system/pending/` and
the command prints its run ID. Resume it with:

```powershell
py -3.12 -m app approve <run_id> --action approve
py -3.12 -m app approve <run_id> --action reject
py -3.12 -m app approve <run_id> --action change
```

`reject` and `change` do not write an answer to the report store. `change` marks
the run for correction; rerun the case with a clarified question. `eval` uses
auto-approval and writes `tests/score.json`.

## Design and routing

The orchestrator converts a question into a validated metric, date period,
filters, grouping, and specialist selection. It chooses the context specialist
only for questions asking for explanations or supporting business evidence.

- **Metrics specialist:** calls parameterized, read-only SQLite tools. Deterministic
  SQL and Python compute figures; model output cannot change them.
- **Business-context specialist:** retrieves matching regional notes and promotion
  briefs only when relevant. Commentary is attributed and cannot overrule table
  values. Instruction-like lines are removed before model context.
- **Validation specialist:** independently checks evidence, definitions, and the
  drafted answer; it may request at most two bounded review retries.

All model calls use Groq or Gemini and write redacted metadata (provider, model,
agent, trace, duration, status, token counts) to
`mock_system/audit/model_calls.jsonl`. Queries and decisions are recorded in
`mock_system/audit/query_log.jsonl`. Only approved answers are written to
`mock_system/report_store/`. No source-pack data is changed.

See [the architecture diagram](docs/architecture.md) and [the execution plan](PLAN.md).

## Metric and data rules

The implementation follows `docs/metric_definitions.md` and
`docs/reporting_standards.md`: return refunds are counted on the return date;
saleable returns reverse COGS, while damaged returns do not; margin uses net
revenue and net COGS; and unsupported dimensions such as salesperson are not
estimated. The financial year is April–March and named for its ending year.

## Models and data handling

The defaults use Groq `openai/gpt-oss-120b` for orchestration and Gemini
`gemini-3.5-flash-lite` for specialist calls when both providers are configured. The
providers and model names are configurable through `.env`; the model comparison
command can benchmark two configured providers/models on the same cases.

The assignment data is synthetic. In production, questions, aggregate results,
and selected document excerpts are sent to the configured model API. Do not send
client-confidential data until provider retention, residency, and contractual
controls have been approved.

## Failure handling

Malformed model output, missing credentials, failed tools, unsupported
dimensions, absent periods, and rate limits are surfaced explicitly. Transient
HTTP 429/5xx/network errors receive one bounded retry. Unknown data is never
turned into zero or an estimate. SQLite uses read-only mode and parameterized
filters. Each run has a trace ID; credentials and prompt contents are not written
to the model-call audit.

## Tests and score

`tests/cases/` and `tests/expected/` contain 22 scored cases: the five supplied
samples plus metric, accounting, period, target, promotion, missing-data,
ambiguous-question, write-refusal, and instruction-like-document cases. Run
offline unit tests with `py -3.12 -m unittest discover -s tests -v`. The scored
evaluation command makes live model calls and requires configured provider
credentials.

To compare two models, use current per-million-token USD rates for each model:

```powershell
py -3.12 -m app compare --cases tests/cases `
  --provider-a groq --model-a openai/gpt-oss-120b `
  --input-rate-a <USD-per-million> --output-rate-a <USD-per-million> `
  --provider-b gemini --model-b gemini-3.5-flash-lite `
  --input-rate-b <USD-per-million> --output-rate-b <USD-per-million> `
  --out out/model_comparison.json
```

The resulting report includes score, elapsed time, token counts, and estimated
cost using the rates supplied on the command line.
