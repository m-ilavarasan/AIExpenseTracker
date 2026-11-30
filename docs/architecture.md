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
    ANA --> DASH[Filtered totals, review queue, CSV export and forecast]
    ANA --> CHAT[Typed allowlisted query tools]
    CHAT -->|Only if enabled| GEMINI[Gemini query interpretation]
    GEMINI -->|Validated query and filters| CHAT
    CHAT --> ANA
    ANA -->|Selected aggregate only| GEMINI
    GEMINI --> UI
    UI -->|Explicit opt-in| CAT[Optional sanitized category suggestions]
    CAT --> UI
```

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
