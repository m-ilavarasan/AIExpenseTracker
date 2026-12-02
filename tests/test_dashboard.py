import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest


class DashboardLocalFirstTests(unittest.TestCase):
  def test_review_queue_filters_dates_and_uploaded_statements_without_gemini(self) -> None:
    import pandas as pd

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from app import _filter_review_queue
    from expense_tracker.importers.statement_importer import ColumnMapping, prepare_import
    from expense_tracker.repositories.sqlite_repository import SQLiteTransactionRepository

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    with tempfile.TemporaryDirectory() as data_dir:
      with (
          patch.dict(
              os.environ,
              {"GEMINI_API_KEY": "", "EXPENSE_TRACKER_DATA_DIR": data_dir},
          ),
          patch(
              "google.genai.Client",
              side_effect=AssertionError("Review queue must not call Gemini"),
          ),
      ):
        repository = SQLiteTransactionRepository(Path(data_dir) / "expenses.sqlite3")
        mapping = ColumnMapping(
            date_column="Date",
            description_column="Narration",
            currency="INR",
            account_label="Main account",
            date_format="year_first",
            debit_column="Debit",
            credit_column="Credit",
            source_identity_column=None,
        )
        statements = [
            ("january.csv", "2026-01-03", "UNKNOWN PAYMENT JAN", b"jan-review"),
            ("february.csv", "2026-02-03", "UNKNOWN PAYMENT FEB", b"feb-review"),
        ]
        imported = []
        for filename, transaction_date, description, payload in statements:
          prepared = prepare_import(
              pd.DataFrame(
                  [{
                      "Date": transaction_date,
                      "Narration": description,
                      "Debit": 100,
                      "Credit": None,
                  }]
              ),
              mapping,
              filename,
              payload,
          )
          repository.save_import(
              prepared.batch_id,
              prepared.batch_fingerprint,
              prepared.source_profile,
              prepared.filename_label,
              prepared.source_row_count,
              prepared.transactions,
          )
          imported.extend(prepared.transactions)

        self.assertEqual(
            len(_filter_review_queue(imported, date(2026, 2, 1), date(2026, 2, 28))),
            1,
        )
        app = AppTest.from_file(app_path, default_timeout=30).run()
        app.switch_page("app_pages/review_queue.py").run()
        self.assertEqual(app.exception, [])
        self.assertEqual(
            next(item for item in app.segmented_control
                 if item.label == "Filter review queue by").options,
            ["Date", "Statement"],
        )
        self.assertTrue(any(item.label == "From" for item in app.date_input))
        next(item for item in app.date_input if item.label == "From").set_value(
            date(2026, 2, 1)
        ).run()
        self.assertTrue(
            any("1 transaction(s) need review" in item.value for item in app.caption)
        )

        next(
            item for item in app.segmented_control
            if item.label == "Filter review queue by"
        ).set_value("Statement").run()
        statement_select = next(
            item for item in app.selectbox if item.label == "Statement"
        )
        selected_statement = next(
            option for option in statement_select.options
            if "january.csv" in option
        )
        statement_select.select(selected_statement).run()
        self.assertEqual(app.exception, [])
        self.assertTrue(
            any("1 transaction(s) need review" in item.value for item in app.caption)
        )
        self.assertIn("january.csv", app.dataframe[0].value["Statement"].tolist())
        self.assertNotIn("february.csv", app.dataframe[0].value["Statement"].tolist())

  def test_review_form_confirms_direction_and_saves_reusable_rule(self) -> None:
    import pandas as pd

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from expense_tracker.domain.models import Direction, TransactionType
    from expense_tracker.importers.statement_importer import ColumnMapping, prepare_import
    from expense_tracker.repositories.sqlite_repository import SQLiteTransactionRepository

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    with tempfile.TemporaryDirectory() as data_dir:
      with patch.dict(os.environ, {"GEMINI_API_KEY": "", "EXPENSE_TRACKER_DATA_DIR": data_dir}):
        repository = SQLiteTransactionRepository(Path(data_dir) / "expenses.sqlite3")
        mapping = ColumnMapping(
            date_column="Date",
            description_column="Narration",
            currency="INR",
            account_label="Main account",
            date_format="year_first",
            debit_column=None,
            credit_column=None,
            amount_column="Amount",
            direction_column="Flow",
            debit_indicator="DR",
            credit_indicator="CR",
            source_identity_column=None,
        )
        frame = pd.DataFrame(
            [{"Date": "2026-01-03", "Narration": "INDIAN CLEARING CORP", "Amount": 100, "Flow": ""}]
        )
        prepared = prepare_import(frame, mapping, "statement.csv", b"review-direction")
        repository.save_import(
            prepared.batch_id,
            prepared.batch_fingerprint,
            prepared.source_profile,
            prepared.filename_label,
            prepared.source_row_count,
            prepared.transactions,
        )

        app = AppTest.from_file(app_path, default_timeout=30).run()
        app.switch_page("app_pages/review_queue.py").run()
        self.assertFalse(
            any(item.label == "Confirmed transaction type" for item in app.selectbox)
        )
        next(item for item in app.text_input if item.label == "Search review queue").set_value(
            "INDIAN CLEARING CORP"
        ).run()
        next(item for item in app.selectbox if item.label == "Category for matches").select(
            "Investments & SIP"
        )
        next(item for item in app.selectbox if item.label == "Confirm direction").select(
            Direction.DEBIT.value.title()
        )
        next(
            item for item in app.checkbox
            if item.label == "Save keyword for future imports"
        ).set_value(True)
        next(item for item in app.button if item.label == "Apply category to matches").click().run()

        self.assertEqual(app.exception, [])
        reviewed = SQLiteTransactionRepository(Path(data_dir) / "expenses.sqlite3").list_transactions()[0]
        self.assertEqual(reviewed.direction, Direction.DEBIT)
        self.assertEqual(reviewed.category, "Investments & SIP")
        self.assertEqual(reviewed.transaction_type, TransactionType.TRANSFER)

  def test_category_pivot_and_merchant_details_are_separate(self) -> None:
    import pandas as pd

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from app import (
        _category_summary_html,
        _merchant_category_details,
        _spending_pivot,
    )
    from expense_tracker.domain.models import Direction
    from expense_tracker.importers.statement_importer import ColumnMapping, prepare_import

    mapping = ColumnMapping(
        date_column="Date",
        description_column="Narration",
        currency="INR",
        account_label="Main account",
        date_format="year_first",
        debit_column="Debit",
        credit_column="Credit",
        source_identity_column=None,
    )
    prepared = prepare_import(
        pd.DataFrame(
            [
                {"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None},
                {"Date": "2026-01-04", "Narration": "DMART GROCERY", "Debit": 500, "Credit": None},
            ]
        ),
        mapping,
        "statement.csv",
        b"pivot",
    )
    spending = [
        row for row in prepared.transactions
        if row.direction == Direction.DEBIT and row.transaction_type.value == "expense"
    ]
    pivot = _spending_pivot(spending, "INR")
    self.assertEqual(
        list(pivot.columns), ["Category", "Total", "Transactions"]
    )
    self.assertEqual(
        pivot.set_index("Category").loc["Food & Dining", "Total"], 250.0
    )
    self.assertEqual(
        pivot.set_index("Category").loc["Groceries", "Total"], 500.0
    )
    merchant_details = _merchant_category_details(
        spending, "Food & Dining", "INR"
    )
    self.assertEqual(merchant_details.iloc[0]["Merchant"], "SWIGGY ORDER")
    self.assertEqual(merchant_details.iloc[0]["Total"], 250.0)
    all_categories_html = _category_summary_html(
        {f"Category {index}": index * 100 for index in range(1, 8)},
        "INR",
    )
    self.assertTrue(all(f"Category {index}" in all_categories_html for index in range(1, 8)))
    self.assertNotIn("Other categories", all_categories_html)
    self.assertEqual(all_categories_html.count("background-color:hsl("), 7)

  def test_csv_export_escapes_spreadsheet_formula_prefixes(self) -> None:
    import pandas as pd

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from app import _safe_csv_bytes

    csv_text = _safe_csv_bytes(pd.DataFrame({"Narration": ["=1+1", "Normal shop"]})).decode("utf-8")
    self.assertIn("'=1+1", csv_text)
    self.assertIn("Normal shop", csv_text)

  def test_chat_answers_supported_question_locally_without_api_key(self) -> None:
    import pandas as pd

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from expense_tracker.importers.statement_importer import ColumnMapping, prepare_import
    from expense_tracker.repositories.sqlite_repository import SQLiteTransactionRepository

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    with tempfile.TemporaryDirectory() as data_dir:
      with patch.dict(
          os.environ,
          {"GEMINI_API_KEY": "", "EXPENSE_TRACKER_DATA_DIR": data_dir},
      ):
        repository = SQLiteTransactionRepository(Path(data_dir) / "expenses.sqlite3")
        mapping = ColumnMapping(
            date_column="Date",
            description_column="Narration",
            currency="INR",
            account_label="Main account",
            date_format="year_first",
            debit_column="Debit",
            credit_column="Credit",
            source_identity_column=None,
        )
        prepared = prepare_import(
            pd.DataFrame(
                [{"Date": "2026-01-03", "Narration": "AMAZON SHOPPING", "Debit": 700, "Credit": None}]
            ),
            mapping,
            "statement.csv",
            b"local-chat",
        )
        repository.save_import(
            prepared.batch_id,
            prepared.batch_fingerprint,
            prepared.source_profile,
            prepared.filename_label,
            prepared.source_row_count,
            prepared.transactions,
        )
        app = AppTest.from_file(app_path, default_timeout=30).run()
        app.switch_page("app_pages/gemini_tools.py").run()
        next(
            item for item in app.text_input
            if item.label == "Ask about your spending"
        ).set_value("How much did I spend for shopping?")
        next(item for item in app.button if item.label == "Ask").click().run()

    self.assertEqual(app.exception, [])
    self.assertTrue(
        any("700.00 INR" in item.value for item in app.markdown)
    )

  def test_chat_shows_retry_guidance_when_gemini_returns_503(self) -> None:
    from google.genai.errors import APIError

    import expense_tracker.integrations.llm_provider as llm_provider

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    with tempfile.TemporaryDirectory() as data_dir:
      with patch.dict(
          os.environ,
          {"GEMINI_API_KEY": "test-key", "EXPENSE_TRACKER_DATA_DIR": data_dir},
      ):
        app = AppTest.from_file(app_path, default_timeout=30).run()
        app.switch_page("app_pages/gemini_tools.py").run()
        next(
            item for item in app.checkbox
            if item.label == "Allow Gemini fallback for questions local reporting cannot answer"
        ).set_value(True)
        next(
            item for item in app.text_input
            if item.label == "Ask about your spending"
        ).set_value("How can I save money in future?")
        with patch.object(llm_provider.time, "sleep"):
          with patch(
              "google.genai.Client",
              side_effect=APIError(
                  503,
                  {"error": {"code": 503, "message": "Service unavailable", "status": "UNAVAILABLE"}},
              ),
          ):
            next(item for item in app.button if item.label == "Ask").click().run()

    self.assertEqual(app.exception, [])
    self.assertTrue(
        any(
            "All configured LLM models failed"
            in item.value
            for item in app.error
        )
    )

  def test_app_starts_without_gemini_or_database_records(self) -> None:
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    with tempfile.TemporaryDirectory() as data_dir:
      with (
          patch.dict(os.environ, {"GEMINI_API_KEY": "", "EXPENSE_TRACKER_DATA_DIR": data_dir}),
          patch("google.genai.Client", side_effect=AssertionError("Gemini must stay off by default")),
      ):
        app = AppTest.from_file(app_path, default_timeout=30).run()

    self.assertEqual(app.exception, [])
    self.assertEqual(app.title[0].value, "Personal expense tracker")
    self.assertTrue(
        any("No transactions have been imported yet" in item.value for item in app.info)
    )
    self.assertEqual(app.expander, [])
    app.switch_page("app_pages/import_statement.py").run()
    self.assertEqual(app.exception, [])
    self.assertEqual(
        app.file_uploader[0].label,
        "Select a bank statement (CSV, XLSX, or XLS)",
    )

  def test_statement_is_imported_and_categorized_without_an_api_key(self) -> None:
    statement = (
        b"Date,Narration,Debit\n"
        b"2026-01-03,SWIGGY ORDER,250\n"
        b"2026-01-04,ATM WDL,100\n"
        b"2026-01-05,UPI TO PERSON,50\n"
    )
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    with tempfile.TemporaryDirectory() as data_dir:
      with (
          patch.dict(os.environ, {"GEMINI_API_KEY": "", "EXPENSE_TRACKER_DATA_DIR": data_dir}),
          patch("google.genai.Client", side_effect=AssertionError("Gemini must not be required for import")),
      ):
        app = AppTest.from_file(app_path, default_timeout=30).run()
        app.switch_page("app_pages/import_statement.py").run()
        app.file_uploader[0].upload("statement.csv", statement, "text/csv").run()
        next(item for item in app.selectbox if item.label == "Date format").select(
            "Year first (YYYY-MM-DD)"
        )
        next(item for item in app.text_input if item.label == "Currency code (for example, INR)").set_value("INR")
        next(button for button in app.button if button.label == "Import and categorize locally").click().run()
        self.assertEqual(app.exception, [])
        transactions = app.session_state["transaction_repository"].list_transactions()
        self.assertEqual(len(transactions), 3)
        self.assertEqual(transactions[0].category, "Food & Dining")
        self.assertEqual(transactions[0].amount_minor, 25000)
        self.assertEqual(transactions[1].category, "Cash Withdrawal")
        self.assertEqual(transactions[2].review_status.value, "needs_review")


if __name__ == "__main__":
  unittest.main()
