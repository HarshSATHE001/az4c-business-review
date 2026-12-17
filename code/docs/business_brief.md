# Business review analyst — CTO brief

## Problem and opportunity

Saffron Trail Foods has five regions and 18 months of sales data. The brief says a
CFO question currently takes about half a day and that analysts' figures often
disagree. The local pack contains 17,513 orders, 52,471 order lines, 587 returns,
and regional commentary and promotion evidence. The system uses finance's
approved metric definitions and keeps each calculation reproducible.

## Why agents, not one prompt

An orchestrator routes different question types to different specialists: metric
questions use the SQL-backed metrics specialist; explanation questions also use
the business-context specialist; every answer is checked by the validation
specialist. Deterministic tools, not model prose, calculate and reconcile
figures. This separation makes evidence, citations, failures, and human approval
visible and testable.

## Models and data destination

Default configuration: Groq `openai/gpt-oss-120b` for orchestration and Gemini
`gemini-3.5-flash-lite` for specialist calls, with environment-based provider/model
configuration. The assignment's data is synthetic. In a real deployment, the
question, aggregate calculation results, and selected document excerpts leave
the laptop for the configured provider API. Client-confidential data should
remain blocked until provider retention, residency, and contractual terms are
approved. A production rollout should evaluate an approved private deployment
option if the client requires data residency.

The comparison command reports answer score, elapsed time, token use, and
estimated cost for two models using operator-supplied token prices. A live
comparison has not been run in this workspace because no provider credentials
are configured; model quality, latency, and cost therefore remain to be
measured, not assumed.

## Architecture

See [the agent/data flow diagram](architecture.md). Local read-only SQLite tools
perform arithmetic; local document retrieval supplies narrowly selected
evidence. The orchestrator selects specialists per question, the validator
checks the answer, and a finance controller must approve it before report-store
write.

## Savings estimate (assumptions, not measured)

The assignment brief estimates four hours of analyst time per question. If the
system reduces analyst work to a ten-minute review plus one minute of automated
processing, the assumed saving is 229 minutes (3.82 hours), or approximately
95.4% per question. This excludes API fees, setup, exception handling, and
ongoing governance. The business should validate the baseline and review time
with actual finance users before using this estimate for a business case.

## Production needs and 90-day rollout

- **Days 1–30 — shadow mode:** confirm metric definitions and access controls;
  run against copied data; compare every answer to a finance analyst; do not
  publish automated reports.
- **Days 31–60 — controlled pilot:** use a small finance cohort and real
  approval workflow; log disagreements, unsupported questions, latency, and
  cost; require human approval for every answer.
- **Days 61–90 — gated expansion:** only expand metrics and users that pass
  reconciliation and security checks; add monitoring, provider/data-retention
  review, incident ownership, key rotation, backup/recovery, and a rollback
  procedure.

Before production, add access control, encrypted storage, retention policy,
privacy review, adversarial-document testing, provider SLA/rate-limit planning,
and an accountable owner for metric changes. The current assignment
implementation is a local prototype, not a production deployment.
