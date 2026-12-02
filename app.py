import io
import json
import os
import re
import sqlite3
import sys
from html import escape
from pathlib import Path

from dotenv import load_dotenv
import pandas as pd
import streamlit as st
import httpx
APP_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_ROOT / "src"))
load_dotenv(override=False)

from config.settings import get_settings
from expense_forecast import forecast_monthly_spending
from expense_tracker.analytics.spending import (
    amount_major,
    is_spending_transaction,
    recurring_candidates,
)
from expense_tracker.chat.service import (
    answer_from_local_question,
    answer_with_local_tools,
)
from expense_tracker.domain.classification import (
    CATEGORIES,
    merchant_label,
)
from expense_tracker.domain.models import (
    CategorizationSource,
    Direction,
    ReviewStatus,
    TransactionType,
)
from expense_tracker.domain.money import minor_unit_exponent, to_major_units
from expense_tracker.importers.statement_importer import ColumnMapping
from expense_tracker.integrations.gemini import GeminiAdapter
from expense_tracker.integrations.llm_provider import LLMProviderError
from expense_tracker.repositories.sqlite_repository import SQLiteTransactionRepository
from expense_tracker.services.imports import import_statement
from expense_tracker.services.legacy_migration import migrate_legacy_database


MAX_DISPLAY_ROWS = 1000


def _column_options(columns: list[str]) -> list[str]:
  return ["(Not present)", *columns]


def _selected_column(choice: str) -> str | None:
  return None if choice == "(Not present)" else choice


def _cadence_label(days: int) -> str:
  if 6 <= days <= 8:
    return "about weekly"
  if 25 <= days <= 35:
    return "about monthly"
  if 350 <= days <= 380:
    return "about yearly"
  return f"about every {days} days"


def _load_statement(uploaded_file) -> pd.DataFrame:
  payload = uploaded_file.getvalue()
  if uploaded_file.name.lower().endswith(".csv"):
    return pd.read_csv(io.BytesIO(payload))
  return pd.read_excel(io.BytesIO(payload))


def _transactions_frame(transactions) -> pd.DataFrame:
  rows = []
  for transaction in transactions:
    source_row = json.loads(transaction.source_row_json)
    rows.append(
        {
            **source_row,
            "Tracker Transaction ID": transaction.id,
            "Tracker Transaction Date": transaction.transaction_date.isoformat(),
            "Tracker Posting Date": transaction.posting_date.isoformat() if transaction.posting_date else "",
            "Tracker Description (Original)": transaction.description_raw,
            "Tracker Description (Normalized)": transaction.description_normalized,
            "Tracker Amount": str(to_major_units(transaction.amount_minor, transaction.currency)),
            "Tracker Currency": transaction.currency,
            "Tracker Direction": transaction.direction.value,
            "Tracker Transaction Type": transaction.transaction_type.value,
            "Tracker Category": transaction.category,
            "Tracker Merchant": transaction.merchant,
            "Tracker Classification Source": transaction.categorization_source.value,
            "Tracker Confidence": transaction.confidence,
            "Tracker Review Status": transaction.review_status.value,
            "Tracker Duplicate Status": transaction.duplicate_status.value,
            "Tracker Import Batch": transaction.import_batch_id,
            "Tracker Source Row": transaction.source_row_reference,
            "Tracker Notes": transaction.notes,
        }
    )
  return pd.DataFrame(rows)


def _safe_csv_bytes(dataframe: pd.DataFrame) -> bytes:
  safe_frame = dataframe.copy()
  dangerous_prefix = re.compile(r"^[\s\ufeff]*[=+\-@]")
  for column in safe_frame.columns:
    safe_frame[column] = safe_frame[column].map(
        lambda value: "'" + value
        if isinstance(value, str) and dangerous_prefix.match(value)
        else value
    )
  return safe_frame.to_csv(index=False).encode("utf-8")


def _spending_pivot(expense_rows, currency: str) -> pd.DataFrame:
  if not expense_rows:
    return pd.DataFrame(columns=["Category", "Total", "Transactions"])
  frame = pd.DataFrame(
      [
          {
              "Category": row.category or "Other",
              "Amount (minor units)": row.amount_minor,
          }
          for row in expense_rows
      ]
  )
  pivot = pd.pivot_table(
      frame,
      index="Category",
      values="Amount (minor units)",
      aggfunc="sum",
  )
  pivot["Transactions"] = frame.groupby("Category").size()
  pivot = pivot.rename(columns={"Amount (minor units)": "Total (minor units)"})
  pivot = pivot.sort_values("Total (minor units)", ascending=False).reset_index()
  pivot["Total"] = pivot["Total (minor units)"].map(
      lambda amount: float(to_major_units(int(amount), currency))
  )
  return pivot[["Category", "Total", "Transactions"]]


def _merchant_category_details(expense_rows, category: str, currency: str) -> pd.DataFrame:
  frame = pd.DataFrame(
      [
          {
              "Merchant": row.merchant or "Unknown",
              "Amount (minor units)": row.amount_minor,
          }
          for row in expense_rows
          if (row.category or "Other") == category
      ]
  )
  if frame.empty:
    return pd.DataFrame(columns=["Merchant", "Total", "Transactions"])
  details = frame.groupby("Merchant", as_index=False).agg(
      **{
          "Amount (minor units)": ("Amount (minor units)", "sum"),
          "Transactions": ("Amount (minor units)", "size"),
      }
  )
  details["Total"] = details["Amount (minor units)"].map(
      lambda amount: float(to_major_units(int(amount), currency))
  )
  return (
      details.drop(columns=["Amount (minor units)"])
      .sort_values("Total", ascending=False)
      .reset_index(drop=True)
  )


@st.dialog("Merchant details for selected category")
def _show_category_merchant_dialog(
    category: str, transactions: list, currency: str
) -> None:
  st.subheader(category)
  details = _merchant_category_details(transactions, category, currency)
  st.dataframe(details, width="stretch", hide_index=True)
  merchants = details["Merchant"].tolist()
  if not merchants:
    return

  selected_merchant = st.selectbox(
      "Merchant to inspect",
      merchants,
      key=f"merchant_for_category_{category}",
  )
  merchant_transactions = sorted(
      [
          transaction for transaction in transactions
          if (transaction.category or "Other") == category
          and (transaction.merchant or "Unknown") == selected_merchant
      ],
      key=lambda transaction: transaction.transaction_date,
      reverse=True,
  )
  transaction_frame = pd.DataFrame(
      [
          {
              "Date": transaction.transaction_date.isoformat(),
              "Description": transaction.description_raw,
              "Amount": (
                  f"{to_major_units(transaction.amount_minor, currency):,.{minor_unit_exponent(currency)}f} "
                  f"{currency}"
              ),
          }
          for transaction in merchant_transactions
      ]
  )
  st.caption("Select the transaction(s) whose category you want to change.")
  selection = st.dataframe(
      transaction_frame,
      width="stretch",
      hide_index=True,
      on_select="rerun",
      selection_mode="multi-row",
      key=f"merchant_transactions_{category}_{selected_merchant}",
  )
  selected_rows = selection.selection.rows
  selected_transactions = [
      merchant_transactions[index]
      for index in selected_rows
      if index < len(merchant_transactions)
  ]
  category_choices = [
      value for value in CATEGORIES
      if value not in {
          "Unknown / Review Required",
          "Salary / Income",
          "Other Income",
          "Interest / Dividend Received",
          "Refund / Reversal",
      }
      and value != category
  ]
  placeholder = "Select a new category"
  new_category = st.selectbox(
      "New category",
      [placeholder, *category_choices],
      key=f"new_category_{category}_{selected_merchant}",
  )
  if st.button(
      "Apply category to selected transactions",
      key=f"apply_category_{category}_{selected_merchant}",
      disabled=not selected_transactions or new_category == placeholder,
  ):
    try:
      updated, skipped = st.session_state[
          "transaction_repository"
      ].bulk_update_review(
          [transaction.id for transaction in selected_transactions],
          new_category,
      )
    except (ValueError, sqlite3.Error) as error:
      st.error(f"Could not update the selected categories: {error}")
    else:
      st.session_state["category_change_notice"] = (
          f"Changed {updated} selected transaction(s) to {new_category}; "
          f"{skipped} transaction(s) were not changed."
      )
      st.rerun()


def _category_summary_html(category_totals: dict[str, int], currency: str) -> str:
  ranked = sorted(category_totals.items(), key=lambda item: (-item[1], item[0]))
  maximum = max((amount for _, amount in ranked), default=0)
  rows = []
  for index, (category, amount) in enumerate(ranked):
    width = 0 if maximum == 0 else round(amount / maximum * 100)
    hue = round((index * 137.508) % 360)
    amount_text = to_major_units(amount, currency)
    rows.append(
        '<div class="category-row">'
        f'<div class="category-name">{escape(category)}</div>'
        f'<div class="category-track"><div class="category-bar" style="width:{width}%;background-color:hsl({hue}, 68%, 52%)"></div></div>'
        f'<div class="category-amount">{amount_text:,.2f}</div>'
        '</div>'
    )
  return "".join(rows)


def _show_import_form() -> bool:
  uploaded_file = st.file_uploader(
      "Select a bank statement (CSV, XLSX, or XLS)",
      type=["csv", "xlsx", "xls"],
  )
  if not uploaded_file:
    return False
  try:
    dataframe = _load_statement(uploaded_file)
  except (ValueError, OSError, pd.errors.ParserError, ImportError):
    st.error("The statement could not be read. Check the file format and try again.")
    return False
  dataframe.columns = [str(column) for column in dataframe.columns]
  if dataframe.empty or len(dataframe.columns) == 0:
    st.error("The selected statement has no rows or columns.")
    return False
  if not dataframe.columns.is_unique:
    st.error("Column names must be unique. Rename duplicate headings and try again.")
    return False

  st.subheader("Map statement columns")
  st.caption(
      "The Streamlit host processes the uploaded file in memory and does not "
      "retain the source file. Run the app on your own device to keep it local."
  )
  st.dataframe(dataframe.head(5), width="stretch", hide_index=True)
  columns = [str(column) for column in dataframe.columns]
  date_formats = {
      "Year first (YYYY-MM-DD)": "year_first",
      "Day first (DD/MM/YYYY)": "day_first",
      "Month first (MM/DD/YYYY)": "month_first",
  }
  with st.form("statement_import"):
    date_controls = st.columns(3)
    with date_controls[0]:
      date_format_label = st.selectbox(
          "Date format", ["(Choose date format)", *date_formats]
      )
    with date_controls[1]:
      date_column = st.selectbox("Transaction date", columns)
    with date_controls[2]:
      description_column = st.selectbox(
          "Description / narration", columns,
          index=min(1, len(columns) - 1),
      )
    amount_mode = st.radio(
        "Amount format",
        ["Separate debit and credit columns", "One amount and direction column"],
        horizontal=True,
    )
    debit_column = None
    credit_column = None
    amount_column = None
    direction_column = None
    debit_indicator = None
    credit_indicator = None
    options = _column_options(columns)
    if amount_mode == "Separate debit and credit columns":
      amount_controls = st.columns(2)
      with amount_controls[0]:
        debit_choice = st.selectbox(
            "Debit / withdrawal amount", options, index=min(3, len(options) - 1)
        )
      with amount_controls[1]:
        credit_choice = st.selectbox("Credit / deposit amount", options, index=0)
      debit_column = _selected_column(debit_choice)
      credit_column = _selected_column(credit_choice)
    else:
      amount_controls = st.columns(2)
      with amount_controls[0]:
        amount_choice = st.selectbox("Amount", columns, index=min(2, len(columns) - 1))
      with amount_controls[1]:
        direction_column = st.selectbox("Direction indicator column", columns)
      amount_column = amount_choice
      sample_values = [
          str(value).strip()
          for value in dataframe[direction_column].dropna().unique()[:20]
      ]
      if len(sample_values) < 2:
        st.warning("Choose a direction column with distinct debit and credit values.")
        sample_values = ["DEBIT", "CREDIT"]
      direction_values = st.columns(2)
      with direction_values[0]:
        debit_indicator = st.selectbox("Debit indicator value", sample_values)
      credit_candidates = [value for value in sample_values if value != debit_indicator]
      with direction_values[1]:
        if credit_candidates:
          credit_indicator = st.selectbox("Credit indicator value", credit_candidates)
        else:
          credit_indicator = None
    metadata_controls = st.columns(3)
    with metadata_controls[0]:
      currency = st.text_input("Currency code (for example, INR)", value="")
    with metadata_controls[1]:
      account_label = st.text_input(
          "Optional local account label", help="Do not enter an account number."
      )
    with metadata_controls[2]:
      identity_choice = st.selectbox(
          "Stable transaction ID column (optional)", options, index=0
      )
    submitted = st.form_submit_button("Import and categorize locally")

  if submitted:
    mapping = ColumnMapping(
        date_column=date_column,
        description_column=description_column,
        currency=currency,
        account_label=account_label,
        date_format=date_formats.get(date_format_label),
        debit_column=debit_column,
        credit_column=credit_column,
        amount_column=amount_column,
        direction_column=direction_column,
        debit_indicator=debit_indicator,
        credit_indicator=credit_indicator,
        source_identity_column=_selected_column(identity_choice),
    )
    try:
      prepared, outcome = import_statement(
          st.session_state["transaction_repository"],
          dataframe,
          mapping,
          uploaded_file.name,
          uploaded_file.getvalue(),
      )
    except (ValueError, KeyError, sqlite3.Error) as error:
      st.error(f"Import stopped without saving rows: {error}")
      return True
    st.session_state["import_notice"] = (
        (
            f"Imported {outcome.inserted_count} transaction entries from "
            f"{prepared.source_row_count} source rows locally. "
            f"{outcome.duplicate_candidate_count} possible duplicate(s) flagged for review; "
            f"{outcome.skipped_known_identity_count} known transaction ID(s) skipped."
        )
        if outcome.batch_created and outcome.inserted_count
        else (
            "This statement and mapping were already imported; no duplicate batch was added."
            if not outcome.batch_created
            else (
                f"Recorded {prepared.source_row_count} source rows; no new transactions "
                "were added because their stable IDs already exist."
            )
        )
    )
  return True


def _show_legacy_migration(repository: SQLiteTransactionRepository) -> None:
  legacy_path = APP_ROOT / "expenses.db"
  if not legacy_path.is_file():
    return
  st.subheader("Import local history from an earlier app version")
  st.warning(
      "The older database remains untouched. If you choose to migrate it, "
      "its transactions are copied locally and marked for review. No contents "
      "are read until you submit this form."
  )
  with st.form("legacy_database_migration"):
    currency = st.text_input("Currency used by the earlier database")
    submitted = st.form_submit_button("Migrate old local expense history")
  if submitted:
    try:
      count, outcome = migrate_legacy_database(repository, legacy_path, currency)
    except (OSError, sqlite3.Error, ValueError) as error:
      st.error(f"Legacy migration stopped: {error}")
    else:
      st.success(
          (
              f"Migrated {outcome.inserted_count} of {count} legacy transaction(s) locally. "
              f"{outcome.duplicate_candidate_count} possible duplicate(s) need review."
          )
          if outcome.batch_created and outcome.inserted_count
          else (
              "The legacy database was processed but contained no new transaction IDs."
              if outcome.batch_created
              else "This legacy database was already imported."
          )
      )


def _filter_review_queue(
    transactions,
    start_date=None,
    end_date=None,
    import_batch_id: str | None = None,
):
  review_items = [
      transaction for transaction in transactions
      if transaction.review_status in (
          ReviewStatus.NEEDS_REVIEW, ReviewStatus.DUPLICATE_CANDIDATE
      )
  ]
  if import_batch_id is not None:
    return [
        item for item in review_items
        if item.import_batch_id == import_batch_id
    ]
  if start_date is not None and end_date is not None:
    return [
        item for item in review_items
        if start_date <= item.transaction_date <= end_date
    ]
  return review_items


def _show_review_queue(transactions, import_batches) -> None:
  filter_mode = st.segmented_control(
      "Filter review queue by",
      options=["Date", "Statement"],
      default="Date",
      key="review_queue_filter_mode",
  )
  review_items = _filter_review_queue(transactions)
  if filter_mode == "Date":
    date_controls = st.columns(2)
    with date_controls[0]:
      start_date = st.date_input(
          "From",
          value=min(item.transaction_date for item in transactions),
          key="review_queue_start_date",
      )
    with date_controls[1]:
      end_date = st.date_input(
          "To",
          value=max(item.transaction_date for item in transactions),
          key="review_queue_end_date",
      )
    if start_date > end_date:
      st.warning("The start date must be on or before the end date.")
      review_items = []
    else:
      review_items = _filter_review_queue(
          transactions, start_date=start_date, end_date=end_date
      )
  elif import_batches:
    statement_labels = {
        batch.id: (
            f"{batch.filename_label} · {batch.imported_at} · {batch.id[:8]}"
        )
        for batch in import_batches
    }
    selected_label = st.selectbox(
        "Statement",
        options=list(statement_labels.values()),
        key="review_queue_statement",
    )
    selected_batch_id = next(
        batch_id for batch_id, label in statement_labels.items()
        if label == selected_label
    )
    review_items = _filter_review_queue(
        transactions, import_batch_id=selected_batch_id
    )
  else:
    st.info("No uploaded statements are available.")
    review_items = []

  statement_names = {
      batch.id: batch.filename_label for batch in import_batches
  }
  st.subheader("Review queue")
  st.caption(
      f"{len(review_items)} transaction(s) need review. Search a merchant or narration "
      "keyword to categorize matching transactions together."
  )
  if not review_items:
    return
  query = st.text_input("Search review queue", key="review_queue_search").strip()
  normalized_query = query.casefold()
  matches = (
      [
          item for item in review_items
          if normalized_query in item.description_raw.casefold()
          or normalized_query in (item.merchant or "").casefold()
      ]
      if query else review_items
  )
  if not matches:
    st.info("No review items match that keyword.")
    return
  has_duplicates = any(
      item.duplicate_status == ReviewStatus.DUPLICATE_CANDIDATE for item in matches
  )
  st.caption(f"{len(matches)} matching transaction(s)")
  preview = [
      {
          "Date": item.transaction_date.isoformat(),
          "Statement": statement_names.get(item.import_batch_id, "Unknown statement"),
          "Amount": f"{amount_major(item):,.2f} {item.currency}",
          "Merchant": item.merchant or "Unknown",
          "Direction": {
              Direction.DEBIT: "Debit",
              Direction.CREDIT: "Credit",
              Direction.UNKNOWN: "Unconfirmed",
          }[item.direction],
          **(
              {"Review": "Possible duplicate"}
              if item.duplicate_status == ReviewStatus.DUPLICATE_CANDIDATE
              else {}
          ),
      }
      for item in matches[:MAX_DISPLAY_ROWS]
  ]
  st.dataframe(pd.DataFrame(preview), width="stretch", hide_index=True)
  if len(matches) > MAX_DISPLAY_ROWS:
    st.caption(
        f"Showing the first {MAX_DISPLAY_ROWS} of {len(matches)} matching transactions."
    )
  if not query:
    st.info("Enter a keyword to narrow the queue and apply a category to matching transactions.")
    return
  category_choices = [
      value for value in CATEGORIES if value != "Unknown / Review Required"
  ]
  existing_categories = {item.category for item in matches}
  existing_category = next(iter(existing_categories)) if len(existing_categories) == 1 else None
  suggested_category = (
      existing_category if existing_category in category_choices else "Other"
  )
  unknown_direction = len(matches) == 1 and matches[0].direction == Direction.UNKNOWN
  with st.form("review_keyword"):
    controls = st.columns([1.5, 1, 1.5])
    with controls[0]:
      category = st.selectbox(
          "Category for matches",
          category_choices,
          index=category_choices.index(suggested_category),
      )
    confirmed_direction = None
    if unknown_direction:
      with controls[1]:
        direction_choice = st.selectbox(
            "Confirm direction",
            ["Choose direction", "Debit", "Credit"],
        )
      confirmed_direction = {
          "Debit": Direction.DEBIT,
          "Credit": Direction.CREDIT,
      }.get(direction_choice)
    with controls[2]:
      reusable_rule = st.checkbox(
          "Save keyword for future imports",
          help="The same normalized keyword will apply to future matching descriptions.",
      )
    resolve_duplicates = False
    if has_duplicates:
      resolve_duplicates = st.checkbox(
          "I checked possible duplicates and confirm these matches are distinct"
      )
    if len(matches) > 1:
      st.caption("Bulk review skips any match whose debit/credit direction is unknown.")
    submitted = st.form_submit_button("Apply category to matches")
  if submitted:
    try:
      updated, skipped = st.session_state["transaction_repository"].bulk_update_review(
          [item.id for item in matches],
          category,
          query if reusable_rule else None,
          confirmed_direction,
          resolve_duplicates,
      )
    except (ValueError, sqlite3.Error) as error:
      st.error(str(error))
    else:
      notice = f"Updated {updated} transaction(s); skipped {skipped} with unknown direction."
      if reusable_rule:
        notice += (
            " The keyword rule was saved for future imports."
            if updated else " No future rule was saved because no direction was confirmed."
        )
      st.session_state["review_notice"] = notice
      st.rerun()


def _show_ai_categorization(transactions, api_key: str) -> None:
  st.subheader("Optional Gemini category suggestions")
  st.warning(
      "If enabled, Google Gemini receives sanitized merchant labels and the "
      "category allowlist. It does not receive transaction rows, amounts, dates, "
      "account labels, or the statement file. Suggestions are never applied automatically."
  )
  enabled = st.checkbox("I understand and want to request Gemini suggestions", key="enable_ai_categorization")
  unknown = [
      row for row in transactions
      if row.transaction_type == TransactionType.UNKNOWN
      and row.direction == Direction.DEBIT
  ]
  transfer_markers = {"UPI", "IMPS", "NEFT", "RTGS", "NACH", "ECS", "TRANSFER"}
  eligible = [
      row for row in unknown
      if not transfer_markers.intersection(row.description_normalized.split())
  ]
  labels = sorted({merchant_label(row.description_raw) for row in eligible})
  if len(eligible) < len(unknown):
    st.caption(
        f"Withheld {len(unknown) - len(eligible)} transfer-like item(s) from Gemini "
        "because a person's name does not establish a merchant or purpose."
    )
  if enabled and not api_key:
    st.info("Gemini is unavailable because GEMINI_API_KEY is not configured. Local features remain available.")
  if enabled and api_key and st.button("Suggest categories for up to 100 unknown merchants"):
    if not labels:
      st.info("There are no eligible merchant labels; transfer-like items remain local for review.")
    else:
      try:
        with st.spinner("Requesting category suggestions from Gemini..."):
          suggestions = GeminiAdapter(api_key).suggest_categories(labels[:100], CATEGORIES)
      except (ValueError, LLMProviderError, httpx.HTTPError, TimeoutError) as error:
        st.error(
            f"Gemini suggestion request failed ({type(error).__name__}): {error}"
        )
        st.caption("Local classifications were not changed.")
      else:
        st.dataframe(pd.DataFrame(suggestions), width="stretch", hide_index=True)
        if len(labels) > 100:
          st.caption(f"Only the first 100 of {len(labels)} unique merchant labels were sent.")


def _show_chat(transactions, api_key: str) -> None:
  st.subheader("Spending chat")
  st.caption(
      "Total spending, category amounts, and highest/lowest months or categories "
      "are answered locally. Gemini can interpret other spending questions, but "
      "this chat does not provide general financial advice."
  )
  allow_gemini = st.checkbox(
      "Allow Gemini fallback for questions local reporting cannot answer",
      key="enable_gemini_chat",
  )
  if allow_gemini and not api_key:
    st.info("Set GEMINI_API_KEY to enable the optional Gemini fallback. Local answers still work.")
  with st.form("spending_chat_form"):
    question = st.text_input("Ask about your spending")
    submitted = st.form_submit_button("Ask")
  if submitted and question.strip():
    history = st.session_state.setdefault("spending_chat_history", [])
    history.append({"role": "user", "content": question})
    try:
      answer = answer_from_local_question(question, transactions)
      if answer is None and allow_gemini and api_key:
        with st.spinner("Asking Gemini to interpret this question..."):
          answer = answer_with_local_tools(
              question, transactions, GeminiAdapter(api_key)
          )
      elif answer is None:
        answer = (
            "I couldn't answer that from the local summary questions yet. "
            "Enable Gemini fallback to interpret it, or ask about total spending, "
            "spending for a category, or highest/lowest month or category."
        )
    except (ValueError, LLMProviderError, httpx.HTTPError, TimeoutError) as error:
      st.error(f"Spending chat failed ({type(error).__name__}): {error}")
    else:
      history.append({"role": "assistant", "content": answer})
  elif submitted:
    st.info("Enter a question to get started.")
  for message in st.session_state.get("spending_chat_history", []):
    with st.chat_message(message["role"]):
      st.write(message["content"])


def _load_page_context():
  settings = get_settings()
  repository = st.session_state.get("transaction_repository")
  if repository is None:
    repository = SQLiteTransactionRepository(settings.database_path)
    st.session_state["transaction_repository"] = repository
  try:
    transactions = repository.list_transactions()
  except (OSError, RuntimeError, sqlite3.Error):
    st.error("The local expense database could not be opened. No data was changed.")
    st.stop()
  return settings, repository, transactions, os.environ.get("GEMINI_API_KEY", "").strip()


def _show_pending_notices() -> None:
  for key in ("import_notice", "review_notice", "category_change_notice"):
    notice = st.session_state.pop(key, None)
    if notice:
      st.success(notice)


def _show_empty_page(title: str) -> None:
  st.title(title)
  st.info(
      "No transactions have been imported yet. Import a CSV or Excel statement "
      "to populate your local dashboard and reports."
  )
  st.page_link(
      "app_pages/import_statement.py",
      label="Import your first statement",
      icon=":material/upload_file:",
      width="stretch",
  )


def _filter_transactions(transactions, key_prefix: str):
  if not transactions:
    return [], "INR"
  currencies = sorted({row.currency for row in transactions})
  controls = st.columns([1.2, 1.2, 0.8, 1.5])
  with controls[0]:
    start_date = st.date_input(
        "From",
        min(row.transaction_date for row in transactions),
        key=f"{key_prefix}_start_date",
    )
  with controls[1]:
    end_date = st.date_input(
        "Through",
        max(row.transaction_date for row in transactions),
        key=f"{key_prefix}_end_date",
    )
  with controls[2]:
    currency = st.selectbox(
        "Currency",
        currencies,
        key=f"{key_prefix}_currency",
    )
  relevant = [row for row in transactions if row.currency == currency]
  categories = sorted({row.category or "Unknown / Review Required" for row in relevant})
  with controls[3]:
    selected_category = st.selectbox(
        "Category",
        ["All categories", *categories],
        key=f"{key_prefix}_category",
    )
  if start_date > end_date:
    st.warning("The start date must be on or before the end date.")
    return [], currency
  return [
      row for row in relevant
      if start_date <= row.transaction_date <= end_date
      and (selected_category == "All categories" or row.category == selected_category)
  ], currency


def _render_dashboard(transactions) -> None:
  if not transactions:
    _show_empty_page("Personal expense tracker")
    return

  st.markdown(
      '<div class="dashboard-hero">'
      '<div><h1>Personal Expense Tracker</h1>'
      '<p>PRIVATE, LOCAL-FIRST STATEMENT DASHBOARD</p></div>'
      '</div>',
      unsafe_allow_html=True,
  )
  filtered, selected_currency = _filter_transactions(transactions, "dashboard")

  review_rows = [
      row for row in filtered
      if row.review_status in (ReviewStatus.NEEDS_REVIEW, ReviewStatus.DUPLICATE_CANDIDATE)
  ]
  confirmed_rows = [
      row for row in filtered
      if row.review_status not in (
          ReviewStatus.NEEDS_REVIEW, ReviewStatus.DUPLICATE_CANDIDATE
      )
  ]
  spending_rows = [row for row in confirmed_rows if is_spending_transaction(row)]
  expenses_minor = sum(row.amount_minor for row in spending_rows)
  exponent = minor_unit_exponent(selected_currency)
  category_totals: dict[str, int] = {}
  for row in spending_rows:
    category = row.category or "Other"
    category_totals[category] = category_totals.get(category, 0) + row.amount_minor
  top_category, top_category_minor = (
      max(category_totals.items(), key=lambda item: item[1])
      if category_totals else ("No spending yet", 0)
  )
  top_share = top_category_minor / expenses_minor * 100 if expenses_minor else 0
  local_merchants = {
      row.merchant or "Unknown"
      for row in confirmed_rows
      if row.categorization_source in (
          CategorizationSource.RULE, CategorizationSource.USER
      )
      and row.category != "Unknown / Review Required"
  }
  metric_cards = st.columns(3)
  metric_values = (
      (
          "TOTAL EXPENSES",
          f"{to_major_units(expenses_minor, selected_currency):,.{exponent}f} {selected_currency}",
          f"Across {len(spending_rows)} reviewed debit transactions",
      ),
      (
          "TOP CATEGORY",
          top_category,
          (
              f"{to_major_units(top_category_minor, selected_currency):,.{exponent}f} {selected_currency}"
              f" · {top_share:.1f}% of spending"
          ) if expenses_minor else "No reviewed spending in this period",
      ),
      (
          "LOCAL MATCHING",
          f"{len(local_merchants)} merchants",
          f"{len(review_rows)} transaction(s) still need review",
      ),
  )
  for column, (label, value, note) in zip(metric_cards, metric_values):
    with column:
      st.markdown(
          '<div class="summary-card">'
          f'<div class="summary-label">{escape(label)}</div>'
          f'<div class="summary-value">{escape(value)}</div>'
          f'<div class="summary-note">{escape(note)}</div>'
          '</div>',
          unsafe_allow_html=True,
      )

  summary_columns = st.columns([1, 1.04], gap="large")
  with summary_columns[0]:
    category_summary = (
        _category_summary_html(category_totals, selected_currency)
        if category_totals
        else '<div class="insight-line">No reviewed spending to summarize for this period.</div>'
    )
    st.markdown(
        '<div class="report-card"><h3>Expense Summary by Category</h3>'
        f'{category_summary}</div>',
        unsafe_allow_html=True,
    )
  with summary_columns[1]:
    st.markdown(
        '<div class="report-card">'
        '<h3>Report insights</h3><span class="local-pill">LOCAL-FIRST</span>'
        f'<div class="insight-line">{len(spending_rows)} reviewed debit transaction(s) in this date range.</div>'
        f'<div class="insight-line">{len(local_merchants)} merchants matched with local rules or your saved reviews.</div>'
        f'<div class="insight-line">{len(review_rows)} transaction(s) still need review.</div>'
        '<div class="insight-line">Totals and charts are calculated on this device. Gemini is optional.</div>'
        '</div>',
        unsafe_allow_html=True,
    )
    st.download_button(
        "Download filtered transactions (CSV)",
        data=_safe_csv_bytes(_transactions_frame(filtered)),
        file_name="expense-transactions.csv",
        mime="text/csv",
    )


def _render_reports(transactions) -> None:
  if not transactions:
    _show_empty_page("Reports and analysis")
    return
  st.title("Reports and analysis")
  filtered, selected_currency = _filter_transactions(transactions, "reports")
  spending_rows = [
      row for row in filtered
      if row.review_status not in (
          ReviewStatus.NEEDS_REVIEW, ReviewStatus.DUPLICATE_CANDIDATE
      )
      and is_spending_transaction(row)
  ]

  st.subheader("Spending by category")
  pivot = _spending_pivot(spending_rows, selected_currency)
  if spending_rows:
    st.caption("Select a category row, then open its merchant details.")
    pivot_display = pivot.head(100)
    pivot_event = st.dataframe(
        pivot_display,
        width="stretch",
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="spending_category_pivot",
    )
    selected_rows = pivot_event.selection.rows
    if selected_rows and selected_rows[0] < len(pivot_display):
      selected_category = pivot_display.iloc[selected_rows[0]]["Category"]
      if st.button(
          f"View merchants in {selected_category}",
          key="view_category_merchants",
      ):
        _show_category_merchant_dialog(
            selected_category,
            spending_rows,
            selected_currency,
        )
  else:
    st.info("There is no reviewed spending to show in the pivot.")

  st.subheader("Historical spending and next 12 months forecast")
  monthly = [
      {"month": row.transaction_date.strftime("%Y-%m"), "amount_minor": row.amount_minor}
      for row in spending_rows
  ]
  if monthly:
    monthly_frame = pd.DataFrame(monthly).groupby("month", as_index=False)["amount_minor"].sum()
    monthly_frame["amount"] = monthly_frame["amount_minor"].map(
        lambda amount: float(to_major_units(int(amount), selected_currency))
    )
    forecast_input = [
        {"month": row["month"], "total": row["amount"]}
        for row in monthly_frame.to_dict("records")
    ]
    forecast = forecast_monthly_spending(forecast_input, 12)
    historical_series = monthly_frame.set_index("month")["amount"].rename(
        "Actual spending"
    )
    forecast_series = forecast.set_index("Month")["Predicted Spend"].rename(
        "Forecast spending"
    )
    chart_data = pd.concat([historical_series, forecast_series], axis=1).sort_index()
    st.line_chart(chart_data)
    st.caption("The forecast is a linear estimate, not a guarantee.")
    st.dataframe(forecast, width="stretch", hide_index=True)
  else:
    st.info("No reviewed spending falls within the selected period.")

  st.subheader("Recurring-payment candidates")
  st.caption(
      "Candidates use reviewed debit transactions grouped by merchant and "
      "category. Suggestions are heuristic; no future transaction is created."
  )
  candidates = recurring_candidates(filtered)
  recurring_display = [
      {
          "Merchant": item["merchant"],
          "Category": item["category"],
          "Expected cadence": _cadence_label(item["cadence_days"]),
          "Last occurrence": item["last_occurrence"],
          "Amount range": (
              f"{to_major_units(item['amount_min_minor'], item['currency']):,.{minor_unit_exponent(item['currency'])}f}"
              f"-{to_major_units(item['amount_max_minor'], item['currency']):,.{minor_unit_exponent(item['currency'])}f} "
              f"{item['currency']}"
          ),
          "Occurrences": item["occurrences"],
      }
      for item in candidates
  ]
  st.dataframe(
      pd.DataFrame(recurring_display) if recurring_display else pd.DataFrame(
          columns=["Merchant", "Category", "Expected cadence", "Last occurrence", "Amount range", "Occurrences"]
      ),
      width="stretch",
      hide_index=True,
  )


def _render_import_page(repository: SQLiteTransactionRepository) -> None:
  st.title("Import transactions")
  st.caption(
      "Statements are processed in memory and imported to your local database. "
      "The original statement file is not retained."
  )
  _show_legacy_migration(repository)
  _show_import_form()
  _show_pending_notices()


def _render_review_page(transactions, repository: SQLiteTransactionRepository) -> None:
  if not transactions:
    _show_empty_page("Review queue")
    return
  st.title("Review queue")
  _show_review_queue(transactions, repository.list_import_batches())
  _show_pending_notices()


def _render_transactions_page(transactions) -> None:
  if not transactions:
    _show_empty_page("Transactions and exports")
    return
  st.title("Transactions and exports")
  filtered, _ = _filter_transactions(transactions, "transactions")
  search = st.text_input("Search local descriptions or merchants")
  display_rows = filtered
  if search.strip():
    query = search.casefold()
    display_rows = [
        row for row in display_rows
        if query in row.description_raw.casefold() or query in (row.merchant or "").casefold()
    ]
  table = _transactions_frame(display_rows)
  st.dataframe(table.head(MAX_DISPLAY_ROWS), width="stretch", hide_index=True)
  if len(table) > MAX_DISPLAY_ROWS:
    st.caption(f"Showing {MAX_DISPLAY_ROWS:,} rows; export includes all filtered rows.")
  st.download_button(
      "Export filtered transactions (CSV)",
      data=_safe_csv_bytes(table),
      file_name="expense-transactions.csv",
      mime="text/csv",
  )
  st.download_button(
      "Export full local transaction history",
      data=_safe_csv_bytes(_transactions_frame(transactions)),
      file_name="expense-tracker-history.csv",
      mime="text/csv",
  )


def _render_ai_tools_page(transactions, api_key: str) -> None:
  st.title("Gemini tools")
  if not transactions:
    st.info("Import transactions before requesting category suggestions or spending insights.")
  filtered, _ = _filter_transactions(transactions, "gemini")
  _show_ai_categorization(filtered, api_key)
  _show_chat(filtered, api_key)


def _render_privacy_page() -> None:
  st.title("Privacy and local storage")
  st.info(
      "The app does not send statements to Gemini or enable telemetry/cloud "
      "sync. Run it on your device for private use. SQLite is not encrypted by "
      "this app; use operating-system disk encryption for device-level protection."
  )
  st.markdown(
      "Original source rows stay in your local SQLite database. Gemini features "
      "are optional and require explicit opt-in; the statement file and raw "
      "transaction rows are not sent."
  )


def _render_local_data_page(
    settings, repository: SQLiteTransactionRepository
) -> None:
  st.title("Local data controls")
  st.caption(f"Local database location: {settings.database_path}")
  st.warning(
      "Export any data you want to keep before deleting. This clears stored "
      "transactions, corrections, import batches, and user-authored rules."
  )
  confirm_delete = st.checkbox(
      "I understand this permanently deletes all locally stored transactions",
      key="confirm_delete_local_data",
  )
  if st.button("Delete all local data", disabled=not confirm_delete):
    try:
      repository.delete_all_data()
    except sqlite3.Error:
      st.error("Local data could not be deleted. No deletion was confirmed.")
    else:
      st.success("Local transaction data was deleted.")
      st.rerun()


def main() -> None:
  st.set_page_config(page_title="Personal Expense Tracker", layout="wide")
  st.markdown(
      """
      <style>
      .dashboard-hero {
        background:
          radial-gradient(ellipse at 82% 0%, rgba(111, 145, 247, .22), transparent 42%),
          linear-gradient(120deg, #172641 0%, #111B2E 58%, #14223A 100%);
        color: #F4F7FF;
        border: 1px solid #293B5A;
        border-radius: 20px;
        padding: 26px 30px;
        margin: 0 0 22px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        box-shadow: 0 18px 48px rgba(0, 0, 0, .22);
      }
      .dashboard-hero h1 {
        color: #F4F7FF;
        font-size: 27px;
        font-weight: 700;
        letter-spacing: -.035em;
        margin: 0;
      }
      .dashboard-hero p {
        color: #A8B8D2;
        font-size: 12px;
        letter-spacing: .12em;
        margin: 7px 0 0;
      }
      .summary-card, .report-card {
        background: linear-gradient(145deg, #17243A 0%, #121D30 100%);
        border: 1px solid #263650;
        border-radius: 18px;
        padding: 21px 23px;
        box-shadow: 0 12px 32px rgba(0, 0, 0, .14);
      }
      .summary-card {
        min-height: 124px;
        transition: border-color .18s ease, transform .18s ease;
      }
      .summary-card:hover, .report-card:hover { border-color: #3B5278; }
      .summary-card:hover { transform: translateY(-2px); }
      .summary-label {
        color: #98A9C3;
        font-size: 11px;
        font-weight: 650;
        letter-spacing: .12em;
      }
      .summary-value {
        color: #F0F4FC;
        font-size: 23px;
        font-weight: 700;
        letter-spacing: -.025em;
        margin: 10px 0 7px;
      }
      .summary-note { color: #9BAAC0; font-size: 12px; line-height: 1.5; }
      .report-card h3 {
        color: #EAF0FB;
        font-size: 17px;
        font-weight: 650;
        margin: 0 0 14px;
      }
      .local-pill {
        display: inline-block;
        background: rgba(69, 198, 167, .12);
        color: #6FE0C1;
        border: 1px solid rgba(69, 198, 167, .22);
        border-radius: 999px;
        padding: 5px 11px;
        font-size: 10px;
        letter-spacing: .1em;
        font-weight: 700;
        margin-bottom: 10px;
      }
      .insight-line { color: #B5C1D4; font-size: 13px; line-height: 1.55; margin: 11px 0; }
      .category-row {
        display: grid; grid-template-columns: minmax(110px, 145px) 1fr 95px;
        gap: 12px; align-items: center; margin: 17px 0;
      }
      .category-name, .category-amount { color: #B5C1D4; font-size: 12px; }
      .category-amount { text-align: right; white-space: nowrap; color: #E3EAF6; font-variant-numeric: tabular-nums; }
      .category-track { background: #26344B; border-radius: 999px; height: 9px; overflow: hidden; }
      .category-bar { border-radius: 999px; height: 9px; box-shadow: 0 0 12px rgba(124, 156, 255, .24); }
      @media (max-width: 700px) {
        .dashboard-hero { display: block; padding: 22px; }
        .category-row { grid-template-columns: 92px 1fr 76px; gap: 8px; }
      }
      @media (prefers-reduced-motion: reduce) {
        .summary-card { transition: none; }
        .summary-card:hover { transform: none; }
      }
      </style>
      """,
      unsafe_allow_html=True,
  )

  settings = get_settings()
  st.session_state["transaction_repository"] = SQLiteTransactionRepository(
      settings.database_path
  )

  pages = [
      st.Page(
          "app_pages/dashboard.py",
          title="Dashboard",
          icon=":material/dashboard:",
          help="Your spending overview and category summary. This is the default landing page.",
      ),
      st.Page(
          "app_pages/import_statement.py",
          title="Import",
          icon=":material/upload_file:",
          help="Import a statement or migrate local history from an earlier app version.",
      ),
      st.Page(
          "app_pages/reports.py",
          title="Reports",
          icon=":material/bar_chart:",
          help="Explore category totals, monthly trends, forecasts, and recurring-payment candidates.",
      ),
      st.Page(
          "app_pages/review_queue.py",
          title="Review queue",
          icon=":material/rule:",
          help="Review uncertain transactions, correct categories, and save local keyword rules.",
      ),
      st.Page(
          "app_pages/transactions.py",
          title="Transactions",
          icon=":material/table_view:",
          help="Search local transaction history and export filtered or complete CSV files.",
      ),
      st.Page(
          "app_pages/gemini_tools.py",
          title="Gemini tools",
          icon=":material/auto_awesome:",
          help="Request optional merchant category suggestions or ask questions about recorded spending.",
      ),
      st.Page(
          "app_pages/privacy.py",
          title="Privacy",
          icon=":material/lock:",
          help="Read how transaction data is stored locally and what optional Gemini tools receive.",
      ),
      st.Page(
          "app_pages/local_data.py",
          title="Local data",
          icon=":material/storage:",
          help="View the local database location and manage stored transaction data.",
      ),
  ]
  page = st.navigation(pages, position="sidebar", expanded=True)
  page.run()

if __name__ == "__main__":
  main()
