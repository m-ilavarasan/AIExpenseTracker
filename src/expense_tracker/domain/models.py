from dataclasses import dataclass
from datetime import date
from enum import Enum
import re


class Direction(str, Enum):
  DEBIT = "debit"
  CREDIT = "credit"
  UNKNOWN = "unknown"


class TransactionType(str, Enum):
  EXPENSE = "expense"
  INCOME = "income"
  TRANSFER = "transfer"
  REFUND = "refund"
  FEE = "fee"
  ADJUSTMENT = "adjustment"
  UNKNOWN = "unknown"


class CategorizationSource(str, Enum):
  RULE = "rule"
  USER = "user"
  AI_SUGGESTION = "ai_suggestion"
  UNKNOWN = "unknown"


class ReviewStatus(str, Enum):
  NOT_REQUIRED = "not_required"
  NEEDS_REVIEW = "needs_review"
  DUPLICATE_CANDIDATE = "duplicate_candidate"
  REVIEWED = "reviewed"


@dataclass(frozen=True)
class Transaction:
  id: str
  transaction_date: date
  posting_date: date | None
  description_raw: str
  description_normalized: str
  amount_minor: int
  currency: str
  direction: Direction
  transaction_type: TransactionType
  category: str | None
  merchant: str | None
  notes: str | None
  source_account_label: str | None
  import_batch_id: str
  source_row_reference: str
  source_identity: str | None
  duplicate_fingerprint: str
  duplicate_status: ReviewStatus
  categorization_source: CategorizationSource
  confidence: float | None
  review_status: ReviewStatus
  source_row_json: str

  def __post_init__(self) -> None:
    if not self.id or not self.import_batch_id or not self.source_row_reference:
      raise ValueError("Transaction IDs and import provenance are required.")
    if self.amount_minor < 0:
      raise ValueError("Transaction amount cannot be negative minor units.")
    if not re.fullmatch(r"[A-Z]{3}", self.currency):
      raise ValueError("Currency must be a three-letter uppercase code.")
    if self.confidence is not None and not 0 <= self.confidence <= 1:
      raise ValueError("Categorization confidence must be between 0 and 1.")
    if self.transaction_type == TransactionType.EXPENSE and self.direction != Direction.DEBIT:
      raise ValueError("An expense must be a debit.")
    if self.transaction_type in (TransactionType.INCOME, TransactionType.REFUND) and self.direction != Direction.CREDIT:
      raise ValueError("Income and refunds must be credits.")
