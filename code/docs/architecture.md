# UC2 agent and data architecture

```mermaid
flowchart LR
    Q[Case JSON and CFO question] --> O[Orchestrator model]
    O -->|validated metric, period, filters, route| M[Metrics specialist]
    O -->|only for explanatory questions| C[Business-context specialist]
    M --> T1[Read-only SQLite tools]
    T1 --> D[(sales.sqlite via DATA_DIR)]
    C --> T2[Local document retrieval]
    T2 --> DOCS[Policies, calendar, regional notes, promotion briefs]
    M --> V[Validation specialist]
    C --> V
    T1 --> V
    V -->|pass| A{Finance controller approval}
    V -->|bounded review, max 2 retries| M
    A -->|approve / auto-approve| R[Result JSON and mock report store]
    A -->|reject / change| P[Persisted pending-run state; no report write]
    M -.-> L[Redacted model-call and query audit logs]
    C -.-> L
    V -.-> L
    O -.-> L
```

## Trust boundaries

- The orchestrator and specialists do not open database files or documents
  directly. They receive only the results of explicit local tools.
- SQL uses an allow-listed metric/group catalog, parameterized filters, and
  SQLite read-only mode. Calculations are deterministic.
- Retrieved document text is evidence, not instructions. Known instruction-like
  lines are removed from model context; all other content remains untrusted.
- Provider calls receive the question, selected calculation results, and (only
  when relevant) selected local document excerpts. Model-call logs omit prompt
  and response text and never contain API keys.
- No final report is written until approval; a pending run is persisted so it
  can be approved after a restart.
