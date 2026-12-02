import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from expense_tracker.analytics.spending import query_local_aggregates, recurring_candidates
from expense_tracker.chat.service import answer_from_local_question, answer_with_local_tools
from expense_tracker.domain.classification import (
    CATEGORIES,
    classify_transaction,
    merchant_label,
    redact_identifiers,
)
from expense_tracker.domain.models import Direction, ReviewStatus, TransactionType
from expense_tracker.domain.money import parse_minor_units, to_major_units
from expense_tracker.importers.statement_importer import ColumnMapping, prepare_import
from expense_tracker.repositories.sqlite_repository import SQLiteTransactionRepository
from expense_tracker.services.legacy_migration import migrate_legacy_database


class ExpenseTrackerTests(unittest.TestCase):
  def setUp(self) -> None:
    self.temp_dir = tempfile.TemporaryDirectory()
    self.repository = SQLiteTransactionRepository(Path(self.temp_dir.name) / "tracker.sqlite3")

  def tearDown(self) -> None:
    self.temp_dir.cleanup()

  @staticmethod
  def mapping(**overrides) -> ColumnMapping:
    options = {
        "date_column": "Date",
        "description_column": "Narration",
        "currency": "INR",
        "account_label": "Main account",
        "date_format": "year_first",
        "debit_column": "Debit",
        "credit_column": "Credit",
        "source_identity_column": "Reference",
    }
    options.update(overrides)
    return ColumnMapping(**options)

  def save_import(self, prepared):
    return self.repository.save_import(
        prepared.batch_id,
        prepared.batch_fingerprint,
        prepared.source_profile,
        prepared.filename_label,
        prepared.source_row_count,
        prepared.transactions,
    )

  def test_import_persists_both_directions_and_separates_financial_movements(self) -> None:
    frame = pd.DataFrame(
        [
            {"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None, "Reference": "D1"},
            {"Date": "2026-01-04", "Narration": "ATM WDL", "Debit": 100, "Credit": None, "Reference": "D2"},
            {"Date": "2026-01-05", "Narration": "SALARY CREDIT", "Debit": None, "Credit": 1000, "Reference": "C1"},
            {"Date": "2026-01-06", "Narration": "UPI TO PERSON", "Debit": 50, "Credit": None, "Reference": "D3"},
            {"Date": "2026-01-07", "Narration": "REFUND", "Debit": None, "Credit": 25, "Reference": "C2"},
        ]
    )
    prepared = prepare_import(frame, self.mapping(), "statement.csv", b"statement")

    self.assertTrue(
        self.save_import(prepared)
    )
    transactions = self.repository.list_transactions()
    by_reference = {row.source_identity: row for row in transactions}
    self.assertEqual(len(transactions), 5)
    self.assertEqual(by_reference["D1"].transaction_type, TransactionType.EXPENSE)
    self.assertEqual(by_reference["D2"].category, "Cash Withdrawal")
    self.assertEqual(by_reference["C1"].transaction_type, TransactionType.INCOME)
    self.assertEqual(by_reference["C2"].transaction_type, TransactionType.REFUND)
    self.assertEqual(by_reference["D3"].review_status, ReviewStatus.NEEDS_REVIEW)
    self.assertEqual(json.loads(by_reference["D1"].source_row_json)["Narration"], "SWIGGY ORDER")

    result = query_local_aggregates(transactions, "overall_spending")
    self.assertEqual(result["result"][0]["total_minor"], 35000)
    self.assertEqual(result["count"], 2)

  def test_import_batches_list_uploaded_statement_names(self) -> None:
    statements = [
        ("march.csv", b"march-batch"),
        ("april.csv", b"april-batch"),
    ]
    for filename, payload in statements:
      prepared = prepare_import(
          pd.DataFrame(
              [{
                  "Date": "2026-03-01",
                  "Narration": f"UNKNOWN PAYMENT {filename}",
                  "Debit": 10,
                  "Credit": None,
                  "Reference": filename,
              }]
          ),
          self.mapping(),
          filename,
          payload,
      )
      self.save_import(prepared)

    batches = self.repository.list_import_batches()

    self.assertEqual({batch.filename_label for batch in batches}, {"march.csv", "april.csv"})
    self.assertEqual({batch.transaction_count for batch in batches}, {1})

  def test_indian_clearing_corp_is_categorized_as_investment_transfer(self) -> None:
    prepared = prepare_import(
        pd.DataFrame(
            [{"Date": "2026-01-03", "Narration": "INDIAN CLEARING CORP", "Debit": 100, "Credit": None, "Reference": "A"}]
        ),
        self.mapping(),
        "statement.csv",
        b"investment-marker",
    )
    self.assertEqual(prepared.transactions[0].transaction_type, TransactionType.TRANSFER)
    self.assertEqual(prepared.transactions[0].category, "Investments & SIP")
    spending = query_local_aggregates(
        prepared.transactions, "overall_spending", currency="INR"
    )
    self.assertEqual(spending["result"][0]["total_minor"], 10000)

  def test_user_keyword_examples_map_to_the_requested_categories(self) -> None:
    examples = {
        "INDIAN CLEARING CORP": ("Investments & SIP", TransactionType.TRANSFER),
        "DHANYA INVESTMENT": ("Other Invest", TransactionType.TRANSFER),
        "AIRTEL POSTPAID": ("Utilities & Bills", TransactionType.EXPENSE),
        "PALM CAFE": ("Food & Dining", TransactionType.EXPENSE),
        "JEYACHANDRAN RETAIL": ("Groceries", TransactionType.EXPENSE),
        "VETRIVEL TRAVELS": ("Travel & Fuel", TransactionType.EXPENSE),
        "VIJAYA MEDICALS": ("Medical & Health", TransactionType.EXPENSE),
        "PRABHAKAR RENT": ("Rent & Housing", TransactionType.EXPENSE),
        "AKG BANK CHARGE": ("Fees", TransactionType.FEE),
    }
    for description, (category, transaction_type) in examples.items():
      with self.subTest(description=description):
        classified_type, classified_category, *_ = classify_transaction(
            description, Direction.DEBIT
        )
        self.assertEqual(classified_category, category)
        self.assertEqual(classified_type, transaction_type)

  def test_keyword_category_is_suggested_while_direction_stays_unconfirmed(self) -> None:
    transaction_type, category, _, confidence, review = classify_transaction(
        "INDIAN CLEARING CORP", Direction.UNKNOWN
    )
    self.assertEqual(transaction_type, TransactionType.UNKNOWN)
    self.assertEqual(category, "Investments & SIP")
    self.assertIsNone(confidence)
    self.assertEqual(review, ReviewStatus.NEEDS_REVIEW)
    credit_type, credit_category, _, _, credit_review = classify_transaction(
        "AIRTEL BILL", Direction.CREDIT
    )
    self.assertEqual(credit_type, TransactionType.UNKNOWN)
    self.assertEqual(credit_category, "Utilities & Bills")
    self.assertEqual(credit_review, ReviewStatus.NEEDS_REVIEW)

  def test_reimport_is_idempotent_and_possible_duplicates_are_reviewed(self) -> None:
    row = {"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None, "Reference": ""}
    frame = pd.DataFrame([row])
    first = prepare_import(frame, self.mapping(), "statement.csv", b"first")
    second = prepare_import(frame, self.mapping(), "statement.csv", b"first")
    self.assertTrue(self.save_import(first))
    self.assertFalse(self.save_import(second))
    self.assertEqual(len(self.repository.list_transactions()), 1)

    separate_batch = prepare_import(frame, self.mapping(), "statement.csv", b"another export")
    self.assertTrue(self.save_import(separate_batch))
    transactions = self.repository.list_transactions()
    self.assertEqual(len(transactions), 2)
    self.assertEqual(
        [row.duplicate_status for row in transactions],
        [ReviewStatus.NOT_REQUIRED, ReviewStatus.DUPLICATE_CANDIDATE],
    )

  def test_stable_source_identity_prevents_reimport_across_changed_files(self) -> None:
    row = {"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None, "Reference": "BANK-123"}
    first = prepare_import(pd.DataFrame([row]), self.mapping(), "statement.csv", b"export-one")
    changed = prepare_import(pd.DataFrame([row]), self.mapping(), "statement.csv", b"export-two")
    self.save_import(first)
    result = self.save_import(changed)
    self.assertEqual(result.inserted_count, 0)
    self.assertEqual(result.skipped_known_identity_count, 1)
    self.assertEqual(len(self.repository.list_transactions()), 1)

  def test_unknown_direction_and_zero_rows_are_retained_for_review(self) -> None:
    frame = pd.DataFrame(
        [{"Date": "2026-01-03", "Narration": "MYSTERY", "Amount": 0, "Flow": ""}]
    )
    mapping = self.mapping(
        debit_column=None,
        credit_column=None,
        amount_column="Amount",
        direction_column="Flow",
        debit_indicator="DR",
        credit_indicator="CR",
        source_identity_column=None,
    )
    prepared = prepare_import(frame, mapping, "statement.csv", b"zero")
    self.assertEqual(len(prepared.transactions), 1)
    self.assertEqual(prepared.transactions[0].amount_minor, 0)
    self.assertEqual(prepared.transactions[0].direction, Direction.UNKNOWN)
    self.assertEqual(prepared.transactions[0].review_status, ReviewStatus.NEEDS_REVIEW)

  def test_ambiguous_dates_require_an_explicit_date_order(self) -> None:
    frame = pd.DataFrame(
        [{"Date": "01/02/2026", "Narration": "SWIGGY ORDER", "Debit": 100, "Credit": None, "Reference": ""}]
    )
    day_first = prepare_import(
        frame, self.mapping(date_format="day_first"), "statement.csv", b"day-first"
    )
    month_first = prepare_import(
        frame, self.mapping(date_format="month_first"), "statement.csv", b"month-first"
    )
    self.assertEqual(day_first.transactions[0].transaction_date, date(2026, 2, 1))
    self.assertEqual(month_first.transactions[0].transaction_date, date(2026, 1, 2))
    with self.assertRaises(ValueError):
      prepare_import(
          frame, self.mapping(date_format=None), "statement.csv", b"unspecified"
      )

  def test_review_writes_audit_record_and_delete_clears_user_data(self) -> None:
    frame = pd.DataFrame(
        [{"Date": "2026-01-03", "Narration": "UPI TO PERSON", "Debit": 100, "Credit": None, "Reference": ""}]
    )
    prepared = prepare_import(frame, self.mapping(), "statement.csv", b"review")
    self.save_import(prepared)
    transaction = self.repository.list_transactions()[0]
    self.repository.update_review(
        transaction.id, "Unknown / Review Required", TransactionType.UNKNOWN, False
    )
    still_unknown = self.repository.list_transactions()[0]
    self.assertEqual(still_unknown.review_status, ReviewStatus.NEEDS_REVIEW)
    self.assertIsNone(still_unknown.confidence)
    self.repository.update_review(
        transaction.id, "Personal Transfer", TransactionType.TRANSFER, False
    )
    reviewed = self.repository.list_transactions()[0]
    self.assertEqual(reviewed.review_status, ReviewStatus.REVIEWED)
    with self.repository._connection() as connection:
      self.assertEqual(connection.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0], 2)
    self.repository.delete_all_data()
    self.assertEqual(self.repository.list_transactions(), [])

  def test_selected_category_edit_changes_only_selected_rows_and_audits(self) -> None:
    frame = pd.DataFrame(
        [
            {"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None, "Reference": "A"},
            {"Date": "2026-01-04", "Narration": "STARBUCKS CAFE", "Debit": 400, "Credit": None, "Reference": "B"},
        ]
    )
    self.save_import(prepare_import(frame, self.mapping(), "statement.csv", b"category-edit"))
    before = self.repository.list_transactions()

    updated, skipped = self.repository.bulk_update_review(
        [before[0].id], "Groceries"
    )

    after = {transaction.id: transaction for transaction in self.repository.list_transactions()}
    self.assertEqual((updated, skipped), (1, 0))
    self.assertEqual(after[before[0].id].category, "Groceries")
    self.assertEqual(after[before[0].id].categorization_source.value, "user")
    self.assertEqual(after[before[1].id].category, "Food & Dining")
    with self.repository._connection() as connection:
      event = connection.execute(
          "SELECT old_category, new_category FROM correction_events"
      ).fetchone()
    self.assertEqual((event["old_category"], event["new_category"]), ("Food & Dining", "Groceries"))

  def test_review_can_confirm_unknown_direction_and_save_a_future_rule(self) -> None:
    frame = pd.DataFrame(
        [{"Date": "2026-01-03", "Narration": "INDIAN CLEARING CORP", "Amount": 100, "Flow": "", "Reference": "A"}]
    )
    mapping = self.mapping(
        debit_column=None,
        credit_column=None,
        amount_column="Amount",
        direction_column="Flow",
        debit_indicator="DR",
        credit_indicator="CR",
    )
    self.save_import(prepare_import(frame, mapping, "statement.csv", b"unknown-direction"))
    transaction = self.repository.list_transactions()[0]
    self.assertEqual(transaction.category, "Investments & SIP")
    with self.assertRaisesRegex(ValueError, "Select debit or credit direction"):
      self.repository.update_review(
          transaction.id,
          "Investments & SIP",
          TransactionType.TRANSFER,
          False,
          reusable_rule=True,
      )
    self.repository.update_review(
        transaction.id,
        "Investments & SIP",
        TransactionType.TRANSFER,
        False,
        reusable_rule=True,
        direction=Direction.DEBIT,
    )
    reviewed = self.repository.list_transactions()[0]
    self.assertEqual(reviewed.direction, Direction.DEBIT)
    self.assertEqual(reviewed.category, "Investments & SIP")
    self.assertEqual(self.repository.list_rules()[0]["direction"], "debit")
    with self.repository._connection() as connection:
      event = connection.execute(
          "SELECT old_direction, new_direction FROM correction_events ORDER BY created_at DESC LIMIT 1"
      ).fetchone()
    self.assertEqual((event["old_direction"], event["new_direction"]), ("unknown", "debit"))
    future = prepare_import(
        pd.DataFrame(
            [{"Date": "2026-01-04", "Narration": "INDIAN CLEARING CORP", "Amount": 200, "Flow": "DR", "Reference": "B"}]
        ),
        mapping,
        "statement.csv",
        b"future-investment",
        self.repository.list_rules(),
    )
    self.assertEqual(future.transactions[0].category, "Investments & SIP")
    self.assertEqual(future.transactions[0].categorization_source.value, "user")

  def test_schema_migration_preserves_events_and_renames_categories(self) -> None:
    connection = sqlite3.connect(Path(self.temp_dir.name) / "schema-v1.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
      connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
      connection.execute("INSERT INTO schema_version VALUES (1)")
      connection.execute(
          """CREATE TABLE correction_events (
               id TEXT PRIMARY KEY, transaction_id TEXT NOT NULL,
               old_category TEXT, new_category TEXT,
               old_transaction_type TEXT, new_transaction_type TEXT,
               source TEXT NOT NULL, note TEXT,
               created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
             )"""
      )
      connection.execute("CREATE TABLE transactions (category TEXT)")
      connection.execute("CREATE TABLE categorization_rules (category TEXT)")
      connection.execute(
          """INSERT INTO correction_events
             (id, transaction_id, old_category, new_category, source)
             VALUES ('event-1', 'tx-1', 'Investment / SIP', 'Bank Charges & Fees', 'user')"""
      )
      connection.execute("INSERT INTO transactions VALUES ('Groceries & Household Supplies')")
      connection.execute("INSERT INTO categorization_rules VALUES ('Utilities')")
      SQLiteTransactionRepository._migrate(connection)
      version = connection.execute("SELECT version FROM schema_version").fetchone()[0]
      columns = {
          row[1] for row in connection.execute("PRAGMA table_info(correction_events)")
      }
      event = connection.execute(
          "SELECT old_category, new_category FROM correction_events WHERE id = 'event-1'"
      ).fetchone()
      transaction_category = connection.execute("SELECT category FROM transactions").fetchone()[0]
      rule_category = connection.execute("SELECT category FROM categorization_rules").fetchone()[0]
    finally:
      connection.close()
    self.assertEqual(version, 3)
    self.assertIn("old_direction", columns)
    self.assertIn("new_direction", columns)
    self.assertEqual(
        (event["old_category"], event["new_category"]),
        ("Investments & SIP", "Fees"),
    )
    self.assertEqual(transaction_category, "Groceries")
    self.assertEqual(rule_category, "Utilities & Bills")

  def test_user_confirmed_exact_pattern_becomes_a_future_only_rule(self) -> None:
    first_frame = pd.DataFrame(
        [{"Date": "2026-01-03", "Narration": "LOCAL FLOWER SHOP", "Debit": 100, "Credit": None, "Reference": "A"}]
    )
    first = prepare_import(first_frame, self.mapping(), "statement.csv", b"first-rule-import")
    self.save_import(first)
    historical = self.repository.list_transactions()[0]
    self.assertEqual(historical.review_status, ReviewStatus.NEEDS_REVIEW)
    self.repository.update_review(
        historical.id, "Shopping", TransactionType.EXPENSE, False, reusable_rule=True
    )
    self.assertEqual(self.repository.list_rules()[0]["description_pattern"], "LOCAL FLOWER SHOP")

    next_frame = pd.DataFrame(
        [{"Date": "2026-02-03", "Narration": "LOCAL FLOWER SHOP", "Debit": 120, "Credit": None, "Reference": "B"}]
    )
    future = prepare_import(
        next_frame, self.mapping(), "statement.csv", b"future-rule-import",
        self.repository.list_rules(),
    )
    self.save_import(future)
    rows = self.repository.list_transactions()
    self.assertEqual(rows[0].category, "Shopping")
    self.assertEqual(rows[1].category, "Shopping")
    self.assertEqual(rows[1].categorization_source.value, "user")
    self.assertEqual(rows[1].review_status, ReviewStatus.NOT_REQUIRED)

  def test_bulk_keyword_review_updates_history_future_imports_and_recurring(self) -> None:
    frame = pd.DataFrame(
        [
            {"Date": "2026-01-01", "Narration": "LOCAL PAYMENT SUBSCRIPTION", "Amount": 100, "Flow": "DR", "Reference": "A"},
            {"Date": "2026-01-31", "Narration": "LOCAL PAYMENT SUBSCRIPTION", "Amount": 100, "Flow": "DR", "Reference": "B"},
            {"Date": "2026-03-02", "Narration": "LOCAL PAYMENT SUBSCRIPTION", "Amount": 100, "Flow": "DR", "Reference": "C"},
            {"Date": "2026-03-03", "Narration": "LOCAL PAYMENT SUBSCRIPTION", "Amount": 100, "Flow": "", "Reference": "D"},
        ]
    )
    mapping = self.mapping(
        debit_column=None,
        credit_column=None,
        amount_column="Amount",
        direction_column="Flow",
        debit_indicator="DR",
        credit_indicator="CR",
    )
    prepared = prepare_import(frame, mapping, "statement.csv", b"bulk-review")
    self.save_import(prepared)
    rows = self.repository.list_transactions()
    updated, skipped = self.repository.bulk_update_review(
        [row.id for row in rows],
        "Utilities & Bills",
        reusable_pattern="LOCAL PAYMENT",
    )
    self.assertEqual((updated, skipped), (3, 1))
    reviewed = self.repository.list_transactions()
    self.assertTrue(
        all(
            row.category == "Utilities & Bills"
            and row.transaction_type == TransactionType.EXPENSE
            and row.review_status == ReviewStatus.REVIEWED
            for row in reviewed[:3]
        )
    )
    self.assertEqual(reviewed[3].direction, Direction.UNKNOWN)
    self.assertEqual(len(recurring_candidates(reviewed[:3])), 1)

    future = prepare_import(
        pd.DataFrame(
            [{"Date": "2026-04-01", "Narration": "LOCAL PAYMENT MONTHLY", "Amount": 100, "Flow": "DR", "Reference": "E"}]
        ),
        mapping,
        "statement.csv",
        b"bulk-rule-future",
        self.repository.list_rules(),
    )
    self.assertEqual(future.transactions[0].category, "Utilities & Bills")
    self.assertEqual(future.transactions[0].categorization_source.value, "user")

  def test_currency_minor_units_follow_currency_precision(self) -> None:
    self.assertEqual(parse_minor_units("12.34", "INR"), 1234)
    self.assertEqual(parse_minor_units("120", "JPY"), 120)
    self.assertEqual(parse_minor_units("1.234", "KWD"), 1234)
    self.assertEqual(to_major_units(1234, "JPY"), 1234)
    with self.assertRaises(ValueError):
      parse_minor_units("12.345", "INR")

  def test_ai_safe_labels_redact_payment_ids_and_phone_numbers(self) -> None:
    sanitized = merchant_label("UPI-RAVI-MERCHANT-RAVI@OKAXIS-98765-43210-2026-01-03")
    self.assertNotIn("RAVI@OKAXIS", sanitized)
    self.assertNotIn("98765", sanitized)
    self.assertIn("2026 01 03", sanitized)
    self.assertIn("[REDACTED ID]", redact_identifiers("pay to person@example.com"))

  def test_legacy_database_migration_is_explicit_local_and_idempotent(self) -> None:
    legacy_path = Path(self.temp_dir.name) / "legacy.db"
    connection = sqlite3.connect(legacy_path)
    try:
      connection.execute(
          """CREATE TABLE expenses (
               id INTEGER PRIMARY KEY, transaction_date TEXT NOT NULL,
               clean_merchant TEXT NOT NULL, category TEXT NOT NULL,
               amount REAL NOT NULL, fingerprint TEXT NOT NULL
             )"""
      )
      connection.executemany(
          "INSERT INTO expenses VALUES (?, ?, ?, ?, ?, ?)",
          [
              (1, "2026-01-03", "SWIGGY", "Food & Dining", 250, "a"),
              (2, "2026-01-04", "UPI PERSON", "Personal Transfer", 100, "b"),
          ],
      )
      connection.commit()
    finally:
      connection.close()
    original_bytes = legacy_path.read_bytes()

    migrated_count, result = migrate_legacy_database(self.repository, legacy_path, "INR")
    self.assertEqual(migrated_count, 2)
    self.assertTrue(result)
    rows = self.repository.list_transactions()
    self.assertEqual(len(rows), 2)
    self.assertEqual(rows[1].category, "Unknown / Review Required")
    self.assertEqual(rows[1].review_status, ReviewStatus.NEEDS_REVIEW)
    self.assertEqual(legacy_path.read_bytes(), original_bytes)
    migrated_count, result = migrate_legacy_database(self.repository, legacy_path, "INR")
    self.assertEqual(migrated_count, 2)
    self.assertFalse(result)

  def test_recurring_payments_are_suggestions_with_cadence_evidence(self) -> None:
    frame = pd.DataFrame(
        [
            {"Date": "2026-01-01", "Narration": "AIRTEL BILL", "Debit": 500, "Credit": None, "Reference": "1"},
            {"Date": "2026-02-01", "Narration": "AIRTEL BILL", "Debit": 510, "Credit": None, "Reference": "2"},
            {"Date": "2026-03-01", "Narration": "AIRTEL BILL", "Debit": 500, "Credit": None, "Reference": "3"},
        ]
    )
    prepared = prepare_import(frame, self.mapping(), "statement.csv", b"recurring")
    candidates = recurring_candidates(prepared.transactions)
    self.assertEqual(len(candidates), 1)
    self.assertEqual(candidates[0]["occurrences"], 3)
    self.assertEqual(candidates[0]["confidence"], "heuristic")

    frame.loc[1, "Debit"] = 1000
    dissimilar = prepare_import(frame, self.mapping(), "statement.csv", b"dissimilar")
    self.assertEqual(recurring_candidates(dissimilar.transactions), [])

  def test_chat_answers_common_total_question_locally_before_gemini(self) -> None:
    frame = pd.DataFrame(
        [{"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None, "Reference": "D1"}]
    )
    prepared = prepare_import(frame, self.mapping(), "statement.csv", b"chat")

    class UnexpectedGemini:
      def interpret_question(self, question, categories):
        raise AssertionError("A common spending total should be answered locally.")

    answer = answer_with_local_tools(
        "How much did I spend in INR?", prepared.transactions, UnexpectedGemini()
    )
    self.assertIn("250.00 INR", answer)
    self.assertIn("1 transaction(s)", answer)
    self.assertNotIn("SWIGGY", answer)

  def test_chat_answers_month_and_category_extremes_locally(self) -> None:
    frame = pd.DataFrame(
        [
            {"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 100, "Credit": None, "Reference": "1"},
            {"Date": "2026-01-04", "Narration": "DMART GROCERY", "Debit": 300, "Credit": None, "Reference": "2"},
            {"Date": "2026-02-03", "Narration": "SWIGGY ORDER", "Debit": 500, "Credit": None, "Reference": "3"},
            {"Date": "2026-02-04", "Narration": "AMAZON SHOPPING", "Debit": 700, "Credit": None, "Reference": "4"},
        ]
    )
    prepared = prepare_import(frame, self.mapping(), "statement.csv", b"chat-extremes")

    self.assertIn(
        "February 2026",
        answer_from_local_question("Which month did I spend the most?", prepared.transactions),
    )
    self.assertIn(
        "January 2026",
        answer_from_local_question("Which month did I spend the least?", prepared.transactions),
    )
    self.assertIn(
        "Shopping",
        answer_from_local_question("Which category did I spend the most on?", prepared.transactions),
    )
    self.assertIn(
        "Groceries",
        answer_from_local_question("Which category did I spend the least on?", prepared.transactions),
    )
    shopping_total = answer_from_local_question(
        "How much did I spend for shopping?", prepared.transactions
    )
    self.assertIn("700.00 INR", shopping_total)
    self.assertIn("Shopping", shopping_total)
    max_spent = answer_from_local_question("What is my max spent?", prepared.transactions)
    self.assertIn("February 2026", max_spent)
    self.assertIn("Shopping", max_spent)

  def test_chat_falls_back_to_gemini_for_unrecognized_questions(self) -> None:
    frame = pd.DataFrame(
        [{"Date": "2026-01-03", "Narration": "SWIGGY ORDER", "Debit": 250, "Credit": None, "Reference": "D1"}]
    )
    prepared = prepare_import(frame, self.mapping(), "statement.csv", b"chat-fallback")

    class FakeGemini:
      def interpret_question(self, question, categories):
        self.question = question
        return {"tool": "overall_spending", "currency": "INR", "limit": 20}

    client = FakeGemini()
    answer = answer_with_local_tools(
        "Explain seasonal patterns in my spending.",
        prepared.transactions,
        client,
    )
    self.assertIn("250.00 INR", answer)
    self.assertEqual(client.question, "Explain seasonal patterns in my spending.")

  def test_gemini_delegates_retries_to_llm_provider(self) -> None:
    from unittest.mock import patch

    from expense_tracker.integrations.gemini import GeminiAdapter

    with patch("expense_tracker.integrations.gemini.genai.Client") as client_factory:
      client = client_factory.return_value.__enter__.return_value
      client.models.generate_content.return_value.text = (
          '{"tool":"overall_spending","limit":20}'
      )

      result = GeminiAdapter("test-key").interpret_question(
          "Explain seasonal patterns in my spending.", CATEGORIES
      )

    retry_options = client_factory.call_args.kwargs["http_options"].retry_options
    self.assertEqual(retry_options.attempts, 1)
    self.assertIn(503, retry_options.http_status_codes)
    self.assertEqual(result["tool"], "overall_spending")

  def test_chat_rejects_unallowlisted_tools_and_requests_currency_clarification(self) -> None:
    class InvalidGemini:
      def interpret_question(self, question, categories):
        return {"tool": "execute_sql", "limit": 20}

    with self.assertRaises(ValueError):
      answer_with_local_tools("show spending", [], InvalidGemini())

    rows = []
    for code, narration in [("INR", "SWIGGY"), ("USD", "AMAZON")]:
      frame = pd.DataFrame(
          [{"Date": "2026-01-03", "Narration": narration, "Debit": 100, "Credit": None, "Reference": ""}]
      )
      rows.extend(
          prepare_import(
              frame, self.mapping(currency=code, source_identity_column=None),
              "statement.csv", code.encode("ascii"),
          ).transactions
      )

    class AmbiguousCurrencyGemini:
      def interpret_question(self, question, categories):
        return {"tool": "overall_spending", "limit": 20}

    answer = answer_with_local_tools("how much did I spend?", rows, AmbiguousCurrencyGemini())
    self.assertIn("multiple currencies", answer)


if __name__ == "__main__":
  unittest.main()
