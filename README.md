# Personal Expense Tracker

A local-first Streamlit application for importing bank statements, reviewing
classifications, and understanding recorded spending. SQLite stores transactions
on the user's device. Gemini is optional, disabled by default, and never makes
accounting decisions.

> **Portfolio visuals:** the images below are illustrative mockups generated
> from synthetic transactions. They are not screenshots of a real account or
> live deployment.

## Sample output

<p align="center">
  <img src="docs/assets/dashboard-sample.svg" alt="Illustrative dashboard with date filters, spending metrics, category summary, and report insights" width="100%">
</p>

<p align="center">
  <img src="docs/assets/chat-sample.svg" alt="Illustrative spending chat using monthly spending totals" width="100%">
</p>

See [docs/architecture.md](docs/architecture.md) for the application layers,
SQLite schema, import behavior, and Gemini privacy boundaries.
For a source-by-source reverse-engineering walkthrough, start at
[docs/developer-guide/README.md](docs/developer-guide/README.md).
The expanded project documentation is indexed in
[docs/architecture.md](docs/architecture.md) and includes
[database details](docs/database.md), [request/API flows](docs/api-flow.md),
[AI workflows](docs/ai-workflow.md), a [function breakdown](docs/function-breakdown.md),
and [interview preparation](docs/interview-preparation.md).

## Features

- Import CSV or Excel statements using either debit/credit columns or a single
  amount column with an explicitly mapped direction indicator.
- Keep original source values and row provenance in a local, versioned SQLite
  database. Re-imports are idempotent by file/mapping fingerprint; stable bank
  transaction IDs prevent repeat imports across changed files.
- Use deterministic local classification for recognized merchants and financial
  movements, including local narration keywords. Unclear matches and possible
  duplicates go to a review queue; duplicate candidates are never deleted automatically.
- Escape spreadsheet formula prefixes in downloaded text cells while leaving
  the original source values untouched in the local database.
- Search the review queue and apply one category to matching transactions in
  bulk. Optionally save the searched keyword as a rule for future imports.
- Filter review items by an inclusive transaction-date range or by a specific
  uploaded statement; the queue shows each row's source statement.
- Review by direction and category; transaction type is inferred locally.
- Existing category labels are migrated to the preferred labels while income,
  refund, and transfer categories remain available where appropriate.
- Preserve transaction types such as income, refunds, transfers, card payments,
  investments, cash withdrawals, and fees. Confirmed debit expenses, fees,
  transfers, and adjustments are included together in dashboard spending totals.
  Totals use integer minor currency units and are calculated locally.
- Filter by date, category, and currency in one horizontal row; explore a
  color-coded category chart and pivot. Inspect merchants for a category and
  correct the category for selected transactions with an audit record. Monthly
  trends, recurring-payment candidates, and a 12-month forecast are also available.
- Optionally request Gemini category suggestions or use a natural-language
  spending chat on the Gemini tools page. Suggestions and Gemini fallback require
  explicit opt-in and an API key. Common chat questions are answered from local
  aggregates first; unsupported questions can use validated, read-only query
  tools—not arbitrary SQL or transaction access.
- Review corrections with an audit record, export local data, and delete stored
  transaction data from the dashboard.
- Confirm debit or credit direction while reviewing ambiguous imported rows;
  direction changes are included in the correction audit.
- Optionally copy compatible records from the earlier project-local
  `expenses.db` after explicitly choosing to migrate and specifying its
  currency. The source database is opened read-only and left untouched.

## Run locally

Requires Python 3.10+.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
streamlit run app.py
```

Gemini is not required for imports, reports, rules, export, or review. To enable
an optional Gemini feature, set `GEMINI_API_KEY` in the environment (or in a
local `.env` file, which is ignored by Git) before starting Streamlit:

```powershell
$env:GEMINI_API_KEY = "your-key"
streamlit run app.py
```

The app explains what is sent and asks you to enable each AI feature. Common
chat questions are answered locally. Only an unsupported question, after you
enable Gemini fallback, is sent (with common identifiers redacted) with the
category allowlist to Google's Gemini service to select a read-only query; all
arithmetic and the answer stay local. Category suggestions send only sanitized
merchant labels and the category allowlist. Neither feature sends the statement
file, raw rows, aggregates, account labels, or balances.

Gemini requests use `gemini-3.8-flash` first, then the models listed in
[`llm_config.py`](src/expense_tracker/integrations/llm_config.py). Add or
reorder fallback models in `FALLBACK_MODELS`. For quota, rate-limit, and
temporary service failures, the provider retries each model with exponential
backoff before advancing; model usage and failures are logged. The Streamlit
workflows call the reusable `GeminiAdapter`, which delegates to `LLMProvider`
for both category suggestions and chat intent interpretation. The fallback is
`gemini-3.6-flash`; `genie-4` is a world-generation model and doesn't support
the text `generateContent` requests this app sends.

## Local data and privacy

By default, the database is stored at
`%LOCALAPPDATA%\PersonalExpenseTracker\expenses.sqlite3` on Windows. Set
`EXPENSE_TRACKER_DATA_DIR` to use another local directory. The app does not
persist the uploaded file itself. The Streamlit host processes upload contents
in memory; run the app on your own device to keep statements local and do not
use a remote or untrusted host for sensitive data. Original source rows are
stored in SQLite so exports and provenance remain available. Exports are
created only when the user downloads them. The dashboard provides filtered and
full-history CSV exports before its confirmed delete-all action.

SQLite files are not encrypted by this app. File and directory permissions are
restricted where the operating system supports it; use OS-level full-disk
encryption as a separate user-managed protection. The dashboard provides a
filtered CSV export and a confirmed action to delete locally stored records.
Do not commit statements, exports, backups, `.env`, or database files.

The app opens on the Dashboard. Use the left sidebar menu to navigate to separate
Import, Reports, Review queue, Transactions, Gemini tools, Privacy, and Local
data pages. When the database is empty, the Dashboard links directly to the
statement import page.

## Project layout

```text
app.py                                Streamlit entry point and UI workflows
app_pages/                            Separate pages linked from the left sidebar
config/settings.py                   Local application-data paths
src/expense_tracker/domain/          Transaction types, validation, classification
src/expense_tracker/importers/       Statement parsing and column mapping
src/expense_tracker/services/        Import orchestration
src/expense_tracker/chat/            Read-only chat query orchestration
src/expense_tracker/repositories/    Repository interface and SQLite adapter
src/expense_tracker/analytics/       Local aggregates and recurring suggestions
src/expense_tracker/integrations/    Gemini adapter, model config, and LLM fallback provider
expense_forecast.py                  Local trend estimate
tests/                               Unit and Streamlit workflow tests
requirements.txt                     Runtime dependencies
pyproject.toml                       Package/build configuration
```

## System design

This project uses a **local-first modular monolith** with a layered design and
the repository pattern. Streamlit is the presentation layer; import and chat
services coordinate workflows; domain models and deterministic rules define
transaction behavior; and a repository interface separates persistence from
the SQLite implementation. Analytics, review filtering, and forecasts run
locally. Gemini is an optional integration, not the source of accounting
decisions.

<p align="center">
  <img src="docs/assets/architecture.svg" alt="Expense Tracker system architecture showing Streamlit, import and domain layers, SQLite persistence, local reports and review filters, and optional Gemini integration" width="100%">
</p>

| Layer | Responsibility |
|---|---|
| Presentation | `app.py` and `app_pages/` render the Streamlit pages and collect explicit user choices. |
| Import and domain | Importers parse mapped files; domain models validate transactions and deterministic rules classify known cases. |
| Application services | Import and migration services coordinate validation and persistence. |
| Persistence | The repository protocol is implemented by SQLite, which stores import batches, transactions, rules, and correction history. |
| Local analytics | Dashboard, reports, review filters, exports, and forecasts operate on locally loaded transaction data. |
| Optional integration | Gemini can suggest categories or interpret an opted-in chat question; Python validates results and computes financial totals locally. |

This is a single-user local application, not a distributed or multi-tenant
service. See [docs/architecture.md](docs/architecture.md) for request flows,
data boundaries, design trade-offs, and production limitations.

## Import and classification notes

- The user selects transaction date, description, an explicit date order,
  currency, and amount columns.
  A single amount column also requires an explicit debit/credit indicator.
- If both debit and credit columns contain a value for one row, both monetary
  movements are retained separately and flagged for review. Unparseable dates
  or amounts stop the entire import rather than silently dropping rows.
- Exact duplicate fingerprints use local account label, date, signed direction
  amount, currency, and normalized description. No date tolerance or fuzzy
  matching is currently applied. Similarity suggestions never delete rows.
- Currency precision follows the currency code's minor-unit convention. The
  app does not infer a currency or convert between currencies.
- Recurring payments are heuristic suggestions with cadence and amount evidence,
  not confirmed subscriptions. No future transactions are created.
- Forecasts are linear estimates for the 12 months after the latest recorded
  month. Months without recorded spending are treated as zero; the forecast is
  not a guarantee.

## Tests

```powershell
python -m unittest discover -s tests -p "test_*.py"
```
