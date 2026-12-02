# Architecture and data handling

The active application is a local-first Streamlit tool. Its entry point is
[`app.py`](../app.py); reusable transaction and analytics logic lives under
`src/expense_tracker/`. The UI delegates persistence to a small repository
adapter and uses deterministic local calculations for every financial total.
The entry point registers separate pages in the left sidebar;
the Dashboard is the default page and directs empty databases to Import.

## Application flow

```mermaid
flowchart TD
    U[CSV or Excel statement] --> UI[Streamlit UI and explicit column mapping]
    UI --> IMP[Statement importer]
    IMP --> DOM[Validated transaction model and local classification rules]
    DOM --> SVC[Import service and duplicate review]
    SVC --> REPO[SQLite repository and schema migrations]
    REPO --> DB[(Local SQLite database)]
    DB --> ANA[Read-only local analytics]
    ANA --> DASH[Filtered totals, date or statement review queue, CSV export and forecast]
    ANA --> CHAT[Typed allowlisted query tools]
    CHAT -->|Only if enabled; question and allowlist| GEMINI[Gemini query interpretation]
    GEMINI -->|Validated query intent only| CHAT
    CHAT --> ANA
    GEMINI --> UI
    UI -->|Explicit opt-in| CAT[Optional sanitized category suggestions]
    CAT --> UI
```

![Expense Tracker system architecture](assets/architecture.svg)

### Dependency direction

- The Streamlit UI calls import and chat services and reads through the
  transaction repository interface.
- Import services validate statement mappings and use domain classification
  before writing through the repository.
- Domain models and analytics do not import Streamlit or call Gemini.
- The SQLite repository implements persistence. Gemini is an optional adapter
  in `integrations/`.
- The package uses the `src/` layout and `pyproject.toml` for packaging.

## Import and accounting behavior

- CSV/XLS/XLSX is parsed in memory. Users explicitly map date, description,
  currency, and either debit/credit amounts or one amount plus a direction
  indicator. No uploaded source file is saved by the app.
- All mapped source rows, including zero-value and unclear-direction rows, are
  represented locally with the original source row JSON and row provenance.
  An invalid date or amount stops the import rather than silently dropping the
  file's rows.
- Money is stored as integer minor units with an uppercase currency code.
  Currency precision is based on the code; no conversion or currency inference
  occurs.
- Classification is deterministic and uses local narration keywords. Transaction
  types remain distinct for review and audit; confirmed debit expenses, fees,
  transfers, and adjustments are included together in dashboard spending totals.
  Keyword categories can be suggested even when direction is unknown, but those
  rows remain outside spending totals until reviewed.
- Review assigns a category and direction; transaction type is inferred locally.
  Search-based bulk review updates matching known-direction history, skips
  unknown-direction matches, and can save the searched keyword for future imports.
  Direction and category corrections are audited.
- If an earlier project-local `expenses.db` exists, the UI offers a separate,
  explicit migration form. The user supplies the currency; the old database is
  opened read-only and left unchanged. Migrated classifications remain marked
  for review.
- Stable source IDs are idempotent within an account label. Re-imports of the
  same file and mapping are skipped. Otherwise the duplicate fingerprint uses
  local account label, date, amount, currency, and normalized description.
  Duplicate candidates are retained for review; there is no fuzzy matcher or
  automatic deletion.
- A recurring-payment candidate requires at least three reviewed spending
  records grouped by merchant and category, with amounts within 35% of the median and plausible, reasonably
  consistent intervals. It is only a
  heuristic; the app does not create future transactions.

## SQLite and local storage

`SQLiteTransactionRepository` creates and versions the database on first use,
enables foreign keys and secure deletion, and uses parameterized SQL and
transactions for writes. The initial schema includes:

- `schema_version` for migrations.
- `import_batches` for source profile, sanitized filename label, fingerprint,
  import time, source row count, prepared transaction count, inserted count,
  skipped stable IDs, and possible duplicate count.
- `transactions` for dates, original and normalized descriptions, minor-unit
  amount, direction, classification, source identity, duplicate fingerprint,
  review state, and import provenance.
- `categorization_rules` for user-confirmed narration keywords and direction.
- `correction_events` for user category, direction, and review history.

The default path is `%LOCALAPPDATA%\\PersonalExpenseTracker\\expenses.sqlite3`
on Windows. `EXPENSE_TRACKER_DATA_DIR` can point to another user-controlled
local directory. Database files are not encrypted by the app. Permissions are
restricted where supported; use OS-level full-disk encryption for at-rest
protection. The UI offers filtered CSV export and a confirmed delete-all action.

## Gemini and privacy

Gemini is optional, requires `GEMINI_API_KEY`, and is disabled by default. Local
import, classification, review, filters, charts, forecasts, persistence, and
exports continue to work if the key is absent or the network is unavailable.
The app does not log prompts or responses or persist chat history.

The reusable `LLMProvider` selects the primary model and ordered fallbacks from
`expense_tracker.integrations.llm_config`. It retries transient rate-limit,
quota, and service errors with bounded exponential backoff, then advances to
the next model. Model selections and failures are logged; prompts and generated
responses are not. Update `FALLBACK_MODELS` in that configuration module to add
or reorder fallbacks. The Streamlit categorization and chat flows use
`GeminiAdapter`, which delegates API calls to this provider.
`genie-4` is not a suitable fallback here because it does not support the
text-generation endpoint used by the app.

### Category suggestions

The feature explains the disclosure and requires an explicit checkbox before
sending sanitized merchant labels and the category allowlist. It sends no
transaction rows, amount, date, account label, original statement, or balance.
The response is validated against the category list and remains a suggestion;
it never overwrites a local classification.

### Natural-language chat

Common questions about totals, highest/lowest months, and highest/lowest
categories are calculated locally. Only an unsupported question is sent after
the user explicitly enables Gemini fallback. Common email-like, payment-ID,
phone, and long numeric identifiers are redacted. Gemini returns a structured
intent selecting one of four read-only tools:
`overall_spending`, `category_totals`, `monthly_totals`, or `top_categories`.
The app validates the tool, date range, category, currency format, and result
limit before calculating totals locally. Only the question and category
allowlist are sent; the aggregate and final answer remain local.
If the local history has multiple currencies and no currency was specified,
the app asks for clarification rather than comparing unlike amounts.
Gemini cannot provide SQL, Python, shell commands, or database mutations.

No raw transaction rows or descriptions, full account identifiers, balances,
database content, or uploaded files are sent in chat. Answers are summaries of
recorded aggregates, not financial, tax, investment, or banking advice.

## Limitations

- Bank-specific profiles are not yet provided. The user must choose year-first,
  day-first, or month-first date order; other custom date formats are unsupported.
- Classification rules are deliberately conservative and cover only common
  merchant and movement patterns. Review unknown items.
- Duplicate detection uses exact fingerprints and stable source IDs; fuzzy
  similarity and date tolerance are not implemented.
- Currencies remain separate. If more than one currency is present, comparisons
  should specify the currency; no conversion is done.
- Recurrence detection and forecasts are estimates, not guarantees.
- SQLite is a local single-user store, not a multi-user web deployment. Before
  serving multiple users, add authorization, tenant isolation, transport and
  storage encryption, backups, retention controls, and a deployment threat model.

## Verification

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

## Project architecture diagram

The flowchart above shows the major data paths. The folder layout below maps
those responsibilities to source code:

```text
app.py                         Streamlit entry point and shared page renderers
app_pages/                     One top-level script per Streamlit page
config/settings.py             Environment-based local data directory
src/expense_tracker/
  domain/                      Transaction invariants, money, classification
  importers/                   DataFrame-to-Transaction conversion
  services/                    Import orchestration and legacy migration
  repositories/                Persistence contract and SQLite implementation
  analytics/                   Local spending summaries and recurrence heuristic
  chat/                        Local question handling and validated query intent
  integrations/                Gemini prompts, model configuration, retry/fallback
expense_forecast.py            Local least-squares monthly projection
tests/                         Unit tests and in-process Streamlit AppTest tests
docs/                          Architecture, data, API, AI, and learning guides
```

### Request flows

**Statement import:** The user chooses a statement and maps its columns in
Streamlit. `prepare_import` validates the mapping and every row, applies
deterministic local classification, and returns transactions. The import
service asks the SQLite repository to save them in one transaction. Invalid
date or amount data stops the import rather than being silently dropped.

**Dashboard/report request:** A page loads transactions from SQLite, applies
date/currency/category filters in memory, and calculates totals from the
selected transaction objects. Reports may use pandas to group chart rows.
These paths do not call Gemini.

**Chat request:** Streamlit attempts a local question parser first. If it
cannot answer and the user enabled Gemini, the Gemini adapter requests a
structured intent. Python validates the intent, filters the in-memory local
transactions, calculates the aggregate, and formats the answer. Gemini does
not query SQLite or calculate account totals.

### End-to-end user journey

1. Start the app and land on the Dashboard. If the local database is empty, the
   Dashboard links to Import.
2. Upload a CSV/Excel file and explicitly select date order, columns, currency,
   and optional stable transaction identifier.
3. Review the preview and submit. The app creates transaction records and
   identifies exact re-imports, stable-ID matches, and possible duplicates.
4. Visit the Review queue, filter by transaction-date range or uploaded
   statement, then confirm categories, direction, or duplicate status. A user
   may optionally save a keyword rule for future imports.
5. Use Dashboard and Reports for local totals, category pivots, monthly
   estimates, and recurring-payment candidates.
6. Export a filtered or full-history CSV if needed. Exports escape
   spreadsheet-formula prefixes in text cells.
7. Optionally enable Gemini for sanitized merchant suggestions or unsupported
   chat questions. AI suggestions are not applied automatically.
8. Use Local data controls to delete stored records after explicit
   confirmation.

### Technical design decisions

| Decision | Reason and trade-off |
|---|---|
| Modular monolith with layered responsibilities | Keeps deployment simple for a local single-user app while separating UI, domain, services, persistence, analytics, and integrations. It is not designed for horizontal scaling or tenant isolation. |
| Local-first SQLite | Keeps the app usable offline and avoids a hosted database. It is not encrypted by the app and is not a multi-user database. |
| Domain transaction dataclass | Gives imports, reviews, analytics, and chat one typed record shape independent of Streamlit and SQLite. |
| Repository protocol | Separates service orchestration from the SQLite adapter and enables tests to use a substitute implementation. |
| Integer minor units plus `Decimal` conversion | Makes stored arithmetic exact for supported currency precision; display formatting happens at the boundary. |
| Explicit column mapping | Avoids unsafe assumptions about bank-specific column headings, but requires user setup for each statement format. |
| Deterministic local rules | Provides predictable imports without network access; ambiguous cases go to review instead of being silently guessed. |
| Optional Gemini adapter | Supports suggestions and flexible query interpretation without making AI the source of accounting truth. |
| Structured, allowlisted chat intents | Limits the LLM to query choices and filters; actual selection and arithmetic remain Python-side. |
| Schema versioning and import fingerprints | Supports incremental database changes and avoids adding the same file/mapping batch twice. |
| pandas at tabular boundaries | Simplifies file reading, report grouping, and chart preparation without making pandas the domain model. |

### Production-readiness assessment

**Suitable today:** a single-user, locally run learning/portfolio application
for manually imported statements, provided the user backs up and protects the
local database.

**Not ready as a public or multi-user service:** there is no authentication,
tenant isolation, hosted-database concurrency strategy, backup/restore
workflow, app-managed database encryption, or operational monitoring. The
Streamlit process can see uploaded statement bytes. Do not expose it on an
untrusted network or use it for multiple users without a separate threat model
and deployment design.

| Area | Assessment |
|---|---|
| Core correctness | Good foundations: explicit mapping, typed records, money validation, transactions, schema migrations, and focused tests. Classification and duplicate matching are intentionally heuristic/exact and require review. |
| API resilience | Retries transient Gemini failures and uses a fallback model; API requests are optional. No circuit breaker or persistent health state is implemented. |
| Privacy | Local-first and explicit opt-in; raw source rows are still stored locally in SQLite. Gemini receives selected sanitized text only. |
| Operations | Minimal: local process and SQLite. Add backups, restore tests, structured operational logging, health checks, and dependency-update policy before deployment. |
| Performance | Reasonable for personal statement sizes. Uploads and transaction history are loaded into memory, and no explicit upload-size or database-history bound is present. |
| Accessibility | Uses native Streamlit controls and tables. Review page-specific keyboard/screen-reader behavior before a public release. |

### Security review

This is a code-based risk assessment, not a penetration test or a guarantee of
security.

**Positive controls observed**

- Gemini is optional, requires an API key, and each AI feature has explicit
  user opt-in.
- Statement contents and transaction rows are not sent to Gemini. Chat sends
  a redacted question and category allowlist; categorization sends sanitized
  merchant labels and the allowlist.
- Gemini output is parsed and checked against typed structures, an allowed
  tool list, dates, currency format, categories, and result limits. The LLM
  cannot submit SQL or write to the database.
- SQLite queries bind values as parameters. Bulk-review SQL creates only the
  placeholder count dynamically; transaction IDs remain bound parameters.
- Legacy migration opens the old database read-only and requires explicit
  submission.
- CSV exports escape common spreadsheet formula prefixes in text cells.
- Dynamic values inserted in the dashboard's custom HTML are HTML-escaped;
  category bar width and hue are derived from numeric calculations.
- File permission changes are attempted for the data directory and database.

**Residual risks and production actions**

- The app stores original source-row JSON, descriptions, and transaction
  metadata locally. SQLite is not encrypted. Use OS disk encryption and
  protected backups; consider app-level encryption only with a sound key
  management plan.
- `os.chmod` failures are ignored and Windows permissions do not map exactly
  to POSIX mode bits. Do not treat this as guaranteed access control.
- There is no authentication or tenant boundary. A remotely accessible
  Streamlit deployment could expose every record in its database to a user
  with access to the app.
- Uploaded files are parsed into memory and have no app-level size/row limit.
  Add explicit upload and row limits before allowing untrusted or remote users.
- `unsafe_allow_html=True` is used for dashboard cards. Current dynamic labels
  are escaped, and the inserted style values are calculated, but future changes
  must preserve escaping and avoid interpolating untrusted HTML/CSS.
- Merchant labels and questions are user-controlled prompt text. A malicious
  prompt can influence a model response; downstream allowlists and validation
  reduce impact but cannot guarantee the suggestion is semantically correct.
- Provider failures are logged with their exception text. Review SDK error
  contents before using centralized logs; avoid adding prompts, API keys, or
  transaction data to logs.
- Delete-all uses SQLite deletes and `secure_delete`; this is not a guarantee
  of forensic erasure from SSDs, backups, filesystem snapshots, or exports.
- No request rate limit, circuit breaker, monitoring, dependency scanning, or
  automated backup policy is provided.

Before public deployment, add authentication and authorization, isolate each
user's database, set upload limits, configure secure secrets, review
Streamlit's network exposure, run dependency/security scans, test backup and
restore, and document retention/deletion behavior.

## More detailed project documents

- [Database schema and persistence](database.md)
- [Request and API sequence flows](api-flow.md)
- [Local classification and Gemini workflows](ai-workflow.md)
- [Detailed function analysis of the supplied LLM-provider test](function-breakdown.md)
- [Interview preparation, resume text, and future enhancements](interview-preparation.md)
