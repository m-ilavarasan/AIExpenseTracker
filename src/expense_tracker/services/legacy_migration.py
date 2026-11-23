import hashlib
import json
import re
import sqlite3
from datetime import date
from pathlib import Path
from uuid import uuid4

from expense_tracker.domain.classification import duplicate_fingerprint, normalize_description
from expense_tracker.domain.models import (
    CategorizationSource,
    Direction,
    ReviewStatus,
    Transaction,
    TransactionType,
)
from expense_tracker.domain.money import parse_minor_units
from expense_tracker.repositories.interfaces import TransactionRepository
from expense_tracker.repositories.interfaces import ImportSaveResult

_LEGACY_CATEGORIES = {
    "Food & Dining": ("Food & Dining", TransactionType.EXPENSE),
    "Groceries": ("Groceries", TransactionType.EXPENSE),
    "Utilities & Bills": ("Utilities & Bills", TransactionType.EXPENSE),
    "Travel & Fuel": ("Travel & Fuel", TransactionType.EXPENSE),
    "Shopping": ("Shopping", TransactionType.EXPENSE),
    "Rent & Housing": ("Rent & Housing", TransactionType.EXPENSE),
    "Medical & Health": ("Medical & Health", TransactionType.EXPENSE),
    "Personal Transfer": ("Personal Transfer", TransactionType.TRANSFER),
    "Investments & SIP": ("Investments & SIP", TransactionType.TRANSFER),
    "Other Invest": ("Other Invest", TransactionType.TRANSFER),
    "Fees": ("Fees", TransactionType.FEE),
    "Other": ("Other", TransactionType.EXPENSE),
}


def migrate_legacy_database(
    repository: TransactionRepository, database_path: Path, currency: str
) -> tuple[int, ImportSaveResult]:
  if not re.fullmatch(r"[A-Za-z]{3}", currency):
    raise ValueError("Enter a three-letter currency code for the legacy amounts.")
  if not database_path.is_file():
    raise ValueError("The previous local database was not found.")
  code = currency.upper()
  uri = f"file:{database_path.resolve().as_posix()}?mode=ro"
  connection = sqlite3.connect(uri, uri=True)
  try:
    connection.row_factory = sqlite3.Row
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'expenses'"
    ).fetchone()
    if table is None:
      raise ValueError("The previous database does not contain a supported expense table.")
    columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(expenses)")
    }
    required = {"id", "transaction_date", "clean_merchant", "category", "amount"}
    if not required.issubset(columns):
      raise ValueError("The previous database schema is not supported.")
    old_rows = connection.execute(
        "SELECT id, transaction_date, clean_merchant, category, amount FROM expenses ORDER BY id"
    ).fetchall()
  finally:
    connection.close()

  file_hash = hashlib.sha256(database_path.read_bytes()).hexdigest()
  batch_fingerprint = hashlib.sha256(
      f"legacy:{file_hash}:{code}".encode("utf-8")
  ).hexdigest()
  batch_id = str(uuid4())
  transactions = []
  for row in old_rows:
    try:
      transaction_date = date.fromisoformat(str(row["transaction_date"])[:10])
      amount_minor = parse_minor_units(row["amount"], code)
    except ValueError as error:
      raise ValueError("The previous database contains an invalid date or amount; no rows were imported.") from error
    old_category = str(row["category"])
    suggested_category, _suggested_type = _LEGACY_CATEGORIES.get(
        old_category, ("Unknown / Review Required", TransactionType.UNKNOWN)
    )
    merchant = str(row["clean_merchant"] or "UNKNOWN")
    source_row = {
        "legacy_id": row["id"],
        "transaction_date": row["transaction_date"],
        "clean_merchant": merchant,
        "category": old_category,
        "amount": str(row["amount"]),
    }
    transactions.append(
        Transaction(
            id=str(uuid4()),
            transaction_date=transaction_date,
            posting_date=None,
            description_raw=merchant,
            description_normalized=normalize_description(merchant),
            amount_minor=amount_minor,
            currency=code,
            direction=Direction.DEBIT,
            transaction_type=TransactionType.UNKNOWN,
            category="Unknown / Review Required",
            merchant=merchant,
            notes=(
                "Migrated from the previous local database; review classification. "
                f"Previous category suggestion: {suggested_category}."
            ),
            source_account_label="Legacy local history",
            import_batch_id=batch_id,
            source_row_reference=str(row["id"]),
            source_identity=f"legacy:{row['id']}",
            duplicate_fingerprint=duplicate_fingerprint(
                "Legacy local history", transaction_date.isoformat(), amount_minor,
                code, merchant, Direction.DEBIT.value,
            ),
            duplicate_status=ReviewStatus.NOT_REQUIRED,
            categorization_source=CategorizationSource.UNKNOWN,
            confidence=None,
            review_status=ReviewStatus.NEEDS_REVIEW,
            source_row_json=json.dumps(source_row, default=str, ensure_ascii=False),
        )
    )
  saved = repository.save_import(
      batch_id, batch_fingerprint, "previous local database",
      "legacy local history", len(old_rows), transactions,
  )
  return len(transactions), saved
