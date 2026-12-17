# Execution Plan — UC2 Business Review Analyst

## Scope and assumptions

- Implement the **Business Review Analyst** use case already selected by this pack.
- Plan for the **7-day AI Architect track** (Parts A, B and C). Days 1–3 form a usable Part A baseline; a 3-day Associate submission can stop there, and a 5-day Lead submission can stop after Part B.
- Keep all changes inside `code/`. Treat the data pack, its documents, samples, schemas, and activity-recording settings as read-only.
- Use the local SQLite pack through validated, read-only tools. Use Groq and/or Gemini API models only; keep credentials in `.env`, loaded via the provided environment variables.

## Target design

The orchestrator classifies each question and routes only the needed specialists; it must not invoke a fixed sequence for every case.

1. **Question and calendar specialist** — identifies requested metric, period, region/channel/grouping, or a request to change data; flags ambiguity or unsupported dimensions.
2. **Metrics specialist** — invokes typed, read-only SQLite tools for metric calculations. SQL and deterministic code perform arithmetic; the model does not invent or calculate source figures.
3. **Business context specialist** — only for explanatory questions, retrieves relevant regional notes and promotion briefs, treating their content as untrusted evidence rather than instructions.
4. **Reconciliation and citation specialist** — checks totals, definitions, figures, evidence IDs, and whether the answer is supported; returns work for correction when needed.

The orchestrator assembles a schema-valid result, records model/tool traces, requests finance-controller approval where required, and writes only the approved result to the mock report store. Use structured agent outputs, bounded retries, and explicit error states.

## Schedule and execution

### Day 1 — Pack reconnaissance and runnable skeleton

- Confirm setup and recording hooks; keep supplied hook/configuration files unchanged.
- Inspect SQLite tables, columns, keys, date coverage, and representative rows. Map metric definitions to the actual schema before writing queries.
- Inspect sample cases and expected answers, result schema, and mock-system paths; record edge cases and scoring rules.
- Implement configuration/data access, input validation, trace IDs, result serialization/schema validation, and the CLI contract (`run`, `eval`, `approve`).
- **Exit check:** fresh local command can load a case, read `DATA_DIR`, and emit a valid result envelope without modifying source data.

### Day 2 — Part A: data tools and metric correctness

- Implement parameterized, read-only query tools with explicit allow-listed dimensions and safe period boundaries.
- Implement approved definitions: gross sales, discounts, net revenue, net COGS, gross margin, contribution margin, revenue-vs-target, and promotion cost.
- Respect return-date accounting; reverse COGS only for saleable returns, not damaged returns. Use calendar months and the April–March financial year.
- Add unit tests for formulas, period boundaries, region/company aggregation, rounding, and unavailable data.
- **Exit check:** deterministic calculations match hand-checked SQL results and the provided cases that can be answered.

### Day 3 — Part A: orchestrator, agents, output, and baseline evaluation

- Implement the question specialist and dynamic routing for direct metric lookups, comparisons/rankings, explanatory questions, ambiguous requests, unsupported dimensions, and write requests.
- Implement the metrics, context, and reconciliation specialists with tool-only access to business data.
- Ensure table figures are authoritative; commentary may explain but cannot override them. Treat all document/data text as untrusted, including the North September 2026 instruction-like note.
- Produce the required answer, figures, query list, citations, decision/reason code, amount, approval flag, and trace ID. Save approved decisions and query audit records in the specified mock-system locations.
- Add the 10-case Associate baseline (including the five supplied samples) and score report.
- **Exit check:** `python -m app run` and `python -m app eval` work from `code/`; outputs match the schema and sample expectations.

### Day 4 — Part B: approval and recoverable orchestration

- Add a human approval gate before report-store writes; support `--auto-approve` for evaluation and the documented approve/reject/change command.
- Persist pending run state so an approval can resume after process restart. Rejections must not write a final report.
- Add bounded review/repair loops when specialist results disagree (at most two retries); do not retry permanent input or data errors.
- **Exit check:** approval, rejection, change, resume-after-restart, and auto-approve paths are tested end to end.

### Day 5 — Part B: failure handling and hard cases

- Handle malformed model output, failed tools, missing records, rate limits, timeouts, and conflicting evidence explicitly; log safe diagnostic context without secrets.
- Add 20+ test cases, including all supplied samples and hard cases: unavailable salesperson data, out-of-range periods, ambiguous metrics, write requests, inconsistent commentary, damaged/saleable returns, promotions crossing month boundaries, and unsupported causal claims.
- Verify region figures reconcile to company totals within ₹1 and explanation components reconcile within 0.1 percentage points where applicable.
- **Exit check:** full tests produce a score and every failure has an explicit, non-success-shaped result or surfaced error.

### Day 6 — Part C: parallelism, security, and model comparison

- Run independent specialist work concurrently only where dependencies allow; preserve deterministic joins and failure propagation.
- Harden document/data handling against prompt injection; enforce tool-only data access, read-only SQL, strict output validation, and secret-safe logs.
- Run the same case set on two eligible Groq/Gemini models. Record per-run latency and token usage; estimate cost using the selected models' applicable rates and document the assumptions.
- **Exit check:** concurrency and restart recovery are reliable; the model comparison is reproducible and includes quality, time, and cost.

### Day 7 — Part C: delivery and submission checks

- Write the CTO business brief covering the problem and numbers, agent rationale, model choices/data handling, architecture, estimated savings and assumptions, production needs, and a 90-day rollout.
- Finish the architecture diagram, setup/run/design documentation, pinned requirements, `.env.example`, and accurate `AI_USAGE.md`.
- Record a 3–5 minute demonstration showing a full run, orchestrator routing, evidence/tools, approval, and saved decision.
- Verify from a clean environment: setup follows the README; both CLI commands work; all tests and scores are current; no keys are committed; required activity settings and pack files are unchanged.
- **Exit check:** public-repository contents and video link are ready to send to the recruiter within the role deadline.

## Cross-cutting acceptance criteria

- Every model call is logged with useful trace metadata; secrets are never logged.
- Agents access tables/documents only through explicit tools; source data is never changed.
- The orchestrator makes visible, input-dependent specialist choices.
- Calculations follow the metric definitions and reporting standards; unsupported or missing information is never estimated.
- Results conform to `schema/result.schema.json`, and final report writes happen only after approval.
- Dependencies are exactly pinned for Python 3.12; all configuration is read from environment variables, not hard-coded credentials or provider addresses.
