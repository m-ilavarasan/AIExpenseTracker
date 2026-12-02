from dataclasses import dataclass
from datetime import date
from typing import Protocol

from expense_tracker.domain.models import Direction, Transaction, TransactionType


@dataclass(frozen=True)
class ImportSaveResult:
  batch_created: bool
  inserted_count: int
  skipped_known_identity_count: int
  duplicate_candidate_count: int

  def __bool__(self) -> bool:
    return self.batch_created


@dataclass(frozen=True)
class ImportBatch:
  id: str
  filename_label: str
  imported_at: str
  transaction_count: int


class TransactionRepository(Protocol):
  def save_import(
      self, batch_id: str, batch_fingerprint: str, source_profile: str,
      filename_label: str, source_row_count: int, transactions: list[Transaction]
  ) -> ImportSaveResult: ...

  def list_transactions(
      self, start_date: date | None = None, end_date: date | None = None
  ) -> list[Transaction]: ...

  def list_import_batches(self) -> list[ImportBatch]: ...

  def update_review(
      self, transaction_id: str, category: str,
      transaction_type: TransactionType | None = None,
      resolve_duplicate: bool = False, reusable_rule: bool = False,
      direction: Direction | None = None,
  ) -> None: ...

  def bulk_update_review(
      self, transaction_ids: list[str], category: str,
      reusable_pattern: str | None = None,
      confirmed_direction: Direction | None = None,
      resolve_duplicates: bool = False,
  ) -> tuple[int, int]: ...

  def list_rules(self) -> list[dict]: ...

  def delete_all_data(self) -> None: ...
