import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from uuid import uuid4

import pandas as pd

from expense_tracker.domain.classification import (
    classify_transaction,
    duplicate_fingerprint,
    infer_transaction_type,
    merchant_label,
    normalize_description,
)
from expense_tracker.domain.models import (
    CategorizationSource,
    Direction,
    ReviewStatus,
    Transaction,
    TransactionType,
)
from expense_tracker.domain.money import parse_minor_units


@dataclass(frozen=True)
class ColumnMapping:
  date_column: str
  description_column: str
  currency: str
  account_label: str
  date_format: str | None = None
  debit_column: str | None = None
  credit_column: str | None = None
  amount_column: str | None = None
  direction_column: str | None = None
  debit_indicator: str | None = None
  credit_indicator: str | None = None
  source_identity_column: str | None = None


@dataclass(frozen=True)
class PreparedImport:
  batch_id: str
  batch_fingerprint: str
  source_profile: str
  filename_label: str
  source_row_count: int
  transactions: list[Transaction]


def _parse_date(value: object, row_number: int, date_format: str) -> date:
  if date_format == "year_first":
    date_text = value.isoformat() if isinstance(value, date) else str(value).strip()
    parsed = pd.to_datetime(date_text[:10], format="%Y-%m-%d", errors="coerce")
  else:
    parsed = pd.to_datetime(
        value, errors="coerce", dayfirst=date_format == "day_first"
    )
  if pd.isna(parsed):
    raise ValueError(f"Source row {row_number}: a transaction date could not be parsed.")
  return parsed.date()


def _parse_amount(value: object, currency: str, row_number: int) -> int:
  if pd.isna(value):
    return 0
  try:
    return parse_minor_units(value, currency)
  except ValueError as error:
    raise ValueError(f"Source row {row_number}: {error}") from error


def prepare_import(
    dataframe: pd.DataFrame,
    mapping: ColumnMapping,
    filename_label: str,
    source_bytes: bytes,
    categorization_rules: list[dict] | None = None,
) -> PreparedImport:
  if not mapping.date_column or not mapping.description_column:
    raise ValueError("Select both a transaction date and description column.")
  if not re.fullmatch(r"[A-Za-z]{3}", mapping.currency):
    raise ValueError("Currency must be a three-letter code, such as INR.")
  if mapping.date_format not in {"year_first", "day_first", "month_first"}:
    raise ValueError("Choose the statement's date format explicitly.")
  if not dataframe.columns.is_unique:
    raise ValueError("Statement column names must be unique.")
  currency = mapping.currency.upper()

  separate_amounts = bool(mapping.debit_column or mapping.credit_column)
  if separate_amounts and mapping.amount_column:
    raise ValueError("Choose either separate debit/credit columns or one amount column.")
  if not separate_amounts and not mapping.amount_column:
    raise ValueError("Select debit/credit columns or a single amount column.")
  if mapping.amount_column and not mapping.direction_column:
    raise ValueError("A single amount column requires an explicit direction column.")
  if mapping.direction_column and not (
      mapping.debit_indicator and mapping.credit_indicator
  ):
    raise ValueError("Choose the values that identify debit and credit directions.")

  selected = [
      mapping.date_column, mapping.description_column, mapping.debit_column,
      mapping.credit_column, mapping.amount_column, mapping.direction_column,
      mapping.source_identity_column,
  ]
  missing = [column for column in selected if column and column not in dataframe.columns]
  if missing:
    raise ValueError("A selected statement column is missing.")

  file_hash = hashlib.sha256(source_bytes).hexdigest()
  batch_options = {
      "file": file_hash,
      "date": mapping.date_column,
      "date_format": mapping.date_format,
      "description": mapping.description_column,
      "debit": mapping.debit_column,
      "credit": mapping.credit_column,
      "amount": mapping.amount_column,
      "direction": mapping.direction_column,
      "debit_indicator": mapping.debit_indicator,
      "credit_indicator": mapping.credit_indicator,
      "currency": currency,
      "account": mapping.account_label.strip(),
      "identity": mapping.source_identity_column,
  }
  batch_fingerprint = hashlib.sha256(
      json.dumps(batch_options, sort_keys=True).encode("utf-8")
  ).hexdigest()
  batch_id = str(uuid4())
  transactions: list[Transaction] = []

  for row_number, (_, row) in enumerate(dataframe.iterrows(), start=2):
    transaction_date = _parse_date(
        row[mapping.date_column], row_number, mapping.date_format
    )
    description = "" if pd.isna(row[mapping.description_column]) else str(row[mapping.description_column])
    normalized = normalize_description(description)
    if mapping.amount_column:
      amount_minor = _parse_amount(row[mapping.amount_column], currency, row_number)
      indicator = str(row[mapping.direction_column]).strip()
      if indicator == mapping.debit_indicator:
        directions = [(Direction.DEBIT, amount_minor)]
      elif indicator == mapping.credit_indicator:
        directions = [(Direction.CREDIT, amount_minor)]
      else:
        directions = [(Direction.UNKNOWN, amount_minor)]
    else:
      debit = _parse_amount(row[mapping.debit_column], currency, row_number) if mapping.debit_column else 0
      credit = _parse_amount(row[mapping.credit_column], currency, row_number) if mapping.credit_column else 0
      directions = []
      if debit:
        directions.append((Direction.DEBIT, debit))
      if credit:
        directions.append((Direction.CREDIT, credit))
      if len(directions) > 1:
        directions = [(direction, amount) for direction, amount in directions]
      if not directions:
        directions = [(Direction.UNKNOWN, 0)]

    source_identity = None
    if mapping.source_identity_column:
      identity = row[mapping.source_identity_column]
      if not pd.isna(identity) and str(identity).strip():
        source_identity = str(identity).strip()

    raw_source = json.dumps(row.to_dict(), default=str, ensure_ascii=False)
    for suffix, (direction, amount_minor) in enumerate(directions):
      matching_rule = next(
          (
              rule for rule in (categorization_rules or [])
              if rule["direction"] == direction.value
              and rule["description_pattern"]
              and rule["description_pattern"] in normalized
          ),
          None,
      )
      if matching_rule:
        category = matching_rule["category"]
        transaction_type = infer_transaction_type(category, direction, description)
        source = CategorizationSource.USER
        confidence = 1.0 if transaction_type != TransactionType.UNKNOWN else None
        review = (
            ReviewStatus.NOT_REQUIRED
            if transaction_type != TransactionType.UNKNOWN
            else ReviewStatus.NEEDS_REVIEW
        )
      else:
        transaction_type, category, source, confidence, review = classify_transaction(description, direction)
      ambiguous_amount = len(directions) > 1
      if ambiguous_amount:
        transaction_type = TransactionType.UNKNOWN
        category = "Unknown / Review Required"
        source = CategorizationSource.UNKNOWN
        confidence = None
        review = ReviewStatus.NEEDS_REVIEW
      fingerprint = duplicate_fingerprint(
          mapping.account_label, transaction_date.isoformat(), amount_minor,
          currency, description, direction.value,
      )
      transactions.append(
          Transaction(
              id=str(uuid4()), transaction_date=transaction_date, posting_date=None,
              description_raw=description, description_normalized=normalized,
              amount_minor=amount_minor, currency=currency,
              direction=direction, transaction_type=transaction_type, category=category,
              merchant=merchant_label(description), notes="Both debit and credit columns contain values." if ambiguous_amount else None,
              source_account_label=mapping.account_label.strip() or None,
              import_batch_id=batch_id,
              source_row_reference=f"{row_number}:{suffix}" if ambiguous_amount else str(row_number),
              source_identity=(
                  f"{source_identity}:{direction.value}"
                  if source_identity and len(directions) > 1 else source_identity
              ),
              duplicate_fingerprint=fingerprint,
              duplicate_status=ReviewStatus.NOT_REQUIRED, categorization_source=source,
              confidence=confidence, review_status=review, source_row_json=raw_source,
          )
      )

  return PreparedImport(
      batch_id=batch_id, batch_fingerprint=batch_fingerprint,
      source_profile="user-mapped statement", filename_label=filename_label[:120],
      source_row_count=len(dataframe),
      transactions=transactions,
  )
