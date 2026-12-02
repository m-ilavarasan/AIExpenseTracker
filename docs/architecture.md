# Architecture

Expense Tracker is a **local-first, single-user modular monolith** built with
Streamlit. Its layers separate the interface, transaction rules, application
workflows, persistence, analytics, and optional AI integration.

![Expense Tracker system architecture](assets/architecture.svg)

## System design

- **Presentation:** `app.py` and `app_pages/` render the dashboard, import,
  review, reports, and transaction pages.
- **Domain and workflows:** importers map uploaded data to validated
  transactions; local rules classify known cases; services coordinate imports
  and migration.
- **Persistence:** a repository interface is implemented by SQLite. It stores
  import batches, transactions, user rules, and correction history.
- **Local processing:** reports, forecasts, exports, and review filters run in
  Python. Review items can be filtered by date range or exact statement batch.
- **Optional AI:** Gemini provides suggestions or structured chat intent only
  after opt-in. Python validates the response and computes all financial totals.

## Dashboard

The current dashboard layout uses synthetic example values:

![Illustrative current dashboard layout](assets/dashboard-sample.svg)

## Data and limits

Statement files are parsed in memory and are not retained. Original source rows
and transaction data are stored locally in SQLite. No transaction rows or
computed aggregates are sent to Gemini; only sanitized labels or a redacted
question and category allowlist may be sent after opt-in.

This design targets one local user, not a public multi-user service. SQLite is
not encrypted by the app, currencies are not converted, and duplicate matching
uses exact fingerprints and stable source IDs rather than fuzzy matching.

## Further reading

- [Database schema](database.md)
- [Request flows](api-flow.md)
- [Classification and AI workflows](ai-workflow.md)
- [Developer guide](developer-guide/README.md)

Run the test suite with:

```powershell
python -m unittest discover -s tests -p "test_*.py"
```
