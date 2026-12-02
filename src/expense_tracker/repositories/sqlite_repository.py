import os
import sqlite3
from uuid import uuid4
from datetime import date
from pathlib import Path
from contextlib import contextmanager
from collections.abc import Iterator

from expense_tracker.domain.models import (
    CategorizationSource,
    Direction,
    ReviewStatus,
    Transaction,
    TransactionType,
)
from expense_tracker.domain.classification import (
    _CATEGORY_RENAMES,
    infer_transaction_type,
    normalize_description,
    validate_classification,
)
from expense_tracker.repositories.interfaces import ImportBatch, ImportSaveResult


class SQLiteTransactionRepository:
  def __init__(self, database_path: Path):
    self.database_path = database_path

  def _connect(self) -> sqlite3.Connection:
    self.database_path.parent.mkdir(parents=True, exist_ok=True)
    try:
      os.chmod(self.database_path.parent, 0o700)
    except OSError:
      pass
    connection = sqlite3.connect(self.database_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.execute("PRAGMA secure_delete = ON")
    try:
      self._migrate(connection)
    except (sqlite3.Error, RuntimeError):
      connection.close()
      raise
    try:
      os.chmod(self.database_path, 0o600)
    except OSError:
      pass
    return connection

  @contextmanager
  def _connection(self) -> Iterator[sqlite3.Connection]:
    connection = self._connect()
    try:
      with connection:
        yield connection
    finally:
      connection.close()

  @staticmethod
  def _migrate(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
    )
    row = connection.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    if row is None:
      connection.execute("INSERT INTO schema_version (version) VALUES (0)")
      version = 0
    else:
      version = int(row["version"])
    if version > 3:
      raise RuntimeError(f"Database schema version {version} is newer than this application supports.")
    if version < 1:
      connection.executescript(
          """
          CREATE TABLE import_batches (
            id TEXT PRIMARY KEY,
            batch_fingerprint TEXT NOT NULL UNIQUE,
            source_profile TEXT NOT NULL,
            filename_label TEXT NOT NULL,
            imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            row_count INTEGER NOT NULL DEFAULT 0,
            transaction_count INTEGER NOT NULL DEFAULT 0,
            inserted_count INTEGER NOT NULL DEFAULT 0,
            skipped_count INTEGER NOT NULL DEFAULT 0,
            duplicate_count INTEGER NOT NULL DEFAULT 0
          );
          CREATE TABLE transactions (
            id TEXT PRIMARY KEY,
            transaction_date TEXT NOT NULL,
            posting_date TEXT,
            description_raw TEXT NOT NULL,
            description_normalized TEXT NOT NULL,
            amount_minor INTEGER NOT NULL CHECK (amount_minor >= 0),
            currency TEXT NOT NULL CHECK (length(currency) = 3),
            direction TEXT NOT NULL CHECK (direction IN ('debit', 'credit', 'unknown')),
            transaction_type TEXT NOT NULL,
            category TEXT,
            merchant TEXT,
            notes TEXT,
            source_account_label TEXT,
            import_batch_id TEXT NOT NULL REFERENCES import_batches(id),
            source_row_reference TEXT NOT NULL,
            source_identity TEXT,
            duplicate_fingerprint TEXT NOT NULL,
            duplicate_status TEXT NOT NULL,
            categorization_source TEXT NOT NULL,
            confidence REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
            review_status TEXT NOT NULL,
            source_row_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(import_batch_id, source_row_reference)
          );
          CREATE UNIQUE INDEX unique_source_identity
            ON transactions(source_account_label, source_identity)
            WHERE source_identity IS NOT NULL;
          CREATE INDEX transactions_by_date ON transactions(transaction_date);
          CREATE INDEX transactions_by_category ON transactions(category);
          CREATE INDEX transactions_by_account_date ON transactions(source_account_label, transaction_date);
          CREATE INDEX transactions_by_duplicate_fingerprint ON transactions(duplicate_fingerprint);
          CREATE TABLE correction_events (
            id TEXT PRIMARY KEY,
            transaction_id TEXT NOT NULL REFERENCES transactions(id),
            old_category TEXT,
            new_category TEXT,
            old_transaction_type TEXT,
            new_transaction_type TEXT,
            source TEXT NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
          );
          CREATE TABLE categorization_rules (
            id TEXT PRIMARY KEY,
            description_pattern TEXT NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('debit', 'credit')),
            category TEXT NOT NULL,
            transaction_type TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 100,
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(description_pattern, direction)
          );
          """
      )
      connection.execute("UPDATE schema_version SET version = 1")
      version = 1
    if version < 2:
      connection.execute("ALTER TABLE correction_events ADD COLUMN old_direction TEXT")
      connection.execute("ALTER TABLE correction_events ADD COLUMN new_direction TEXT")
      connection.execute("UPDATE schema_version SET version = 2")
      version = 2
    if version < 3:
      for old_category, new_category in _CATEGORY_RENAMES.items():
        connection.execute(
            "UPDATE transactions SET category = ? WHERE category = ?",
            (new_category, old_category),
        )
        connection.execute(
            "UPDATE correction_events SET old_category = ? WHERE old_category = ?",
            (new_category, old_category),
        )
        connection.execute(
            "UPDATE correction_events SET new_category = ? WHERE new_category = ?",
            (new_category, old_category),
        )
        connection.execute(
            "UPDATE categorization_rules SET category = ? WHERE category = ?",
            (new_category, old_category),
        )
      connection.execute("UPDATE schema_version SET version = 3")
    connection.commit()

  def save_import(
      self,
      batch_id: str,
      batch_fingerprint: str,
      source_profile: str,
      filename_label: str,
      source_row_count: int,
      transactions: list[Transaction],
  ) -> ImportSaveResult:
    with self._connection() as connection:
      if connection.execute(
          "SELECT 1 FROM import_batches WHERE batch_fingerprint = ?",
          (batch_fingerprint,),
      ).fetchone():
        return ImportSaveResult(False, 0, 0, 0)
      existing_fingerprints = {
          row["duplicate_fingerprint"]
          for row in connection.execute("SELECT duplicate_fingerprint FROM transactions")
      }
      batch_seen: set[str] = set()
      batch_source_identities: set[str] = set()
      inserted_count = 0
      skipped_count = 0
      duplicate_count = 0
      connection.execute(
          """INSERT INTO import_batches
             (id, batch_fingerprint, source_profile, filename_label, row_count, transaction_count)
             VALUES (?, ?, ?, ?, ?, ?)""",
          (batch_id, batch_fingerprint, source_profile, filename_label, source_row_count, len(transactions)),
      )
      for transaction in transactions:
        validate_classification(
            transaction.category or "Unknown / Review Required",
            transaction.transaction_type,
            transaction.direction,
        )
        if transaction.source_identity and transaction.source_identity in batch_source_identities:
          skipped_count += 1
          continue
        if transaction.source_identity and connection.execute(
            "SELECT 1 FROM transactions WHERE source_account_label IS ? AND source_identity = ? LIMIT 1",
            (transaction.source_account_label, transaction.source_identity),
        ).fetchone():
          skipped_count += 1
          continue
        if transaction.source_identity:
          batch_source_identities.add(transaction.source_identity)
        duplicate_status = transaction.duplicate_status
        review_status = transaction.review_status
        if transaction.duplicate_fingerprint in existing_fingerprints or transaction.duplicate_fingerprint in batch_seen:
          duplicate_status = ReviewStatus.DUPLICATE_CANDIDATE
          review_status = ReviewStatus.DUPLICATE_CANDIDATE
          duplicate_count += 1
        batch_seen.add(transaction.duplicate_fingerprint)
        connection.execute(
            """INSERT INTO transactions (
              id, transaction_date, posting_date, description_raw, description_normalized,
              amount_minor, currency, direction, transaction_type, category, merchant, notes,
              source_account_label, import_batch_id, source_row_reference, source_identity,
              duplicate_fingerprint, duplicate_status, categorization_source, confidence,
              review_status, source_row_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                transaction.id, transaction.transaction_date.isoformat(),
                transaction.posting_date.isoformat() if transaction.posting_date else None,
                transaction.description_raw, transaction.description_normalized,
                transaction.amount_minor, transaction.currency, transaction.direction.value,
                transaction.transaction_type.value, transaction.category, transaction.merchant,
                transaction.notes, transaction.source_account_label, batch_id,
                transaction.source_row_reference, transaction.source_identity,
                transaction.duplicate_fingerprint, duplicate_status.value,
                transaction.categorization_source.value, transaction.confidence,
                review_status.value, transaction.source_row_json,
            ),
        )
        inserted_count += 1
        existing_fingerprints.add(transaction.duplicate_fingerprint)
      connection.execute(
          """UPDATE import_batches
             SET inserted_count = ?, skipped_count = ?, duplicate_count = ?
             WHERE id = ?""",
          (inserted_count, skipped_count, duplicate_count, batch_id),
      )
    return ImportSaveResult(True, inserted_count, skipped_count, duplicate_count)

  def list_transactions(
      self, start_date: date | None = None, end_date: date | None = None
  ) -> list[Transaction]:
    clauses: list[str] = []
    parameters: list[str] = []
    if start_date:
      clauses.append("transaction_date >= ?")
      parameters.append(start_date.isoformat())
    if end_date:
      clauses.append("transaction_date <= ?")
      parameters.append(end_date.isoformat())
    where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with self._connection() as connection:
      rows = connection.execute(
          "SELECT * FROM transactions" + where_clause + " ORDER BY transaction_date, source_row_reference",
          parameters,
      ).fetchall()
    return [self._transaction_from_row(row) for row in rows]

  def list_import_batches(self) -> list[ImportBatch]:
    with self._connection() as connection:
      rows = connection.execute(
          """SELECT id, filename_label, imported_at, transaction_count
             FROM import_batches ORDER BY imported_at DESC, filename_label, id"""
      ).fetchall()
    return [
        ImportBatch(
            id=row["id"],
            filename_label=row["filename_label"],
            imported_at=row["imported_at"],
            transaction_count=row["transaction_count"],
        )
        for row in rows
    ]

  def update_review(
      self, transaction_id: str, category: str,
      transaction_type: TransactionType | None = None,
      resolve_duplicate: bool = False, reusable_rule: bool = False,
      direction: Direction | None = None,
  ) -> None:
    with self._connection() as connection:
      row = connection.execute(
          """SELECT id, category, transaction_type, direction, duplicate_status,
                    description_normalized, description_raw, transaction_date,
                    amount_minor, currency, source_account_label
             FROM transactions WHERE id = ?""",
          (transaction_id,),
      ).fetchone()
      if row is None:
        raise ValueError("The selected transaction no longer exists.")
      direction = direction or Direction(row["direction"])
      pattern = row["description_normalized"] if reusable_rule else None
      self._save_review(
          connection, row, category, direction, transaction_type,
          resolve_duplicate, pattern,
      )

  def bulk_update_review(
      self, transaction_ids: list[str], category: str,
      reusable_pattern: str | None = None,
      confirmed_direction: Direction | None = None,
      resolve_duplicates: bool = False,
  ) -> tuple[int, int]:
    if not transaction_ids:
      return 0, 0
    pattern = normalize_description(reusable_pattern or "")
    if reusable_pattern is not None and len(pattern) < 3:
      raise ValueError("A reusable keyword must contain at least three letters or numbers.")
    with self._connection() as connection:
      rows = []
      for start in range(0, len(transaction_ids), 500):
        id_batch = transaction_ids[start : start + 500]
        placeholders = ",".join("?" for _ in id_batch)
        rows.extend(
            connection.execute(
                f"""SELECT id, category, transaction_type, direction, duplicate_status,
                           description_normalized, description_raw, transaction_date,
                           amount_minor, currency, source_account_label
                    FROM transactions WHERE id IN ({placeholders})""",
                id_batch,
            ).fetchall()
        )
      one_confirmed_unknown = (
          len(rows) == 1
          and rows[0]["direction"] == Direction.UNKNOWN.value
          and confirmed_direction in (Direction.DEBIT, Direction.CREDIT)
      )
      known_rows = [
          row for row in rows
          if row["direction"] != Direction.UNKNOWN.value or one_confirmed_unknown
      ]
      for row in known_rows:
        direction = Direction(row["direction"])
        if direction == Direction.UNKNOWN and one_confirmed_unknown:
          direction = confirmed_direction or Direction.UNKNOWN
        transaction_type = infer_transaction_type(category, direction, row["description_raw"])
        validate_classification(category, transaction_type, direction)
      for row in known_rows:
        direction = Direction(row["direction"])
        if direction == Direction.UNKNOWN and one_confirmed_unknown:
          direction = confirmed_direction or Direction.UNKNOWN
        self._save_review(
            connection,
            row,
            category,
            direction,
            None,
            resolve_duplicates,
            None,
        )
      if pattern and known_rows:
        directions = {
            (confirmed_direction or Direction.UNKNOWN).value if row["direction"] == Direction.UNKNOWN.value
            else row["direction"]
            for row in known_rows
        }
        for direction in directions:
          inferred_type = infer_transaction_type(category, Direction(direction), pattern)
          connection.execute(
              """INSERT INTO categorization_rules
                 (id, description_pattern, direction, category, transaction_type)
                 VALUES (?, ?, ?, ?, ?)
                 ON CONFLICT(description_pattern, direction) DO UPDATE SET
                   category = excluded.category,
                   transaction_type = excluded.transaction_type,
                   enabled = 1,
                   updated_at = CURRENT_TIMESTAMP""",
              (str(uuid4()), pattern, direction, category, inferred_type.value),
          )
    return len(known_rows), len(rows) - len(known_rows)

  @staticmethod
  def _save_review(
      connection: sqlite3.Connection,
      row: sqlite3.Row,
      category: str,
      direction: Direction,
      transaction_type: TransactionType | None,
      resolve_duplicate: bool,
      reusable_pattern: str | None,
  ) -> None:
    from expense_tracker.domain.classification import duplicate_fingerprint

    old_direction = Direction(row["direction"])
    transaction_type = transaction_type or infer_transaction_type(
        category, direction, row["description_raw"]
    )
    validate_classification(category, transaction_type, direction)
    pattern = normalize_description(reusable_pattern or "")
    if reusable_pattern is not None and len(pattern) < 3:
      raise ValueError("A reusable keyword must contain at least three letters or numbers.")
    if reusable_pattern is not None and direction == Direction.UNKNOWN:
      raise ValueError("Select debit or credit direction before saving a reusable rule.")
    fingerprint = duplicate_fingerprint(
        row["source_account_label"] or "",
        row["transaction_date"],
        row["amount_minor"],
        row["currency"],
        row["description_raw"],
        direction.value,
    )
    connection.execute(
        """UPDATE transactions
           SET direction = ?, duplicate_fingerprint = ?, category = ?,
               transaction_type = ?, categorization_source = 'user',
               confidence = CASE WHEN ? = 'unknown' THEN NULL ELSE 1.0 END,
               review_status = CASE
                 WHEN ? = 'unknown' THEN 'needs_review'
                 WHEN duplicate_status = 'duplicate_candidate' AND ? = 0
                   THEN 'duplicate_candidate'
                 ELSE 'reviewed'
               END,
               duplicate_status = ?, updated_at = CURRENT_TIMESTAMP
           WHERE id = ?""",
        (
            direction.value,
            fingerprint,
            category,
            transaction_type.value,
            transaction_type.value,
            transaction_type.value,
            int(resolve_duplicate),
            ReviewStatus.NOT_REQUIRED.value if resolve_duplicate else row["duplicate_status"],
            row["id"],
        ),
    )
    if reusable_pattern is not None:
      connection.execute(
          """INSERT INTO categorization_rules
             (id, description_pattern, direction, category, transaction_type)
             VALUES (?, ?, ?, ?, ?)
             ON CONFLICT(description_pattern, direction) DO UPDATE SET
               category = excluded.category,
               transaction_type = excluded.transaction_type,
               enabled = 1,
               updated_at = CURRENT_TIMESTAMP""",
          (
              str(uuid4()), pattern, direction.value, category,
              transaction_type.value,
          ),
      )
    connection.execute(
        """INSERT INTO correction_events
           (id, transaction_id, old_category, new_category,
            old_transaction_type, new_transaction_type, old_direction,
            new_direction, source, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'user', ?)""",
        (
            str(uuid4()), row["id"], row["category"], category,
            row["transaction_type"], transaction_type.value,
            old_direction.value, direction.value,
            "User reviewed classification"
            + (" and direction" if old_direction != direction else "")
            + (" and duplicate status" if resolve_duplicate else "")
            + (
                "; reusable keyword saved for future imports"
                if reusable_pattern is not None else ""
            ),
        ),
    )

  def list_rules(self) -> list[dict]:
    with self._connection() as connection:
      rows = connection.execute(
           """SELECT description_pattern, direction, category, transaction_type
              FROM categorization_rules WHERE enabled = 1
              ORDER BY priority DESC, length(description_pattern) DESC"""
      ).fetchall()
    return [dict(row) for row in rows]

  def delete_all_data(self) -> None:
    with self._connection() as connection:
      connection.execute("DELETE FROM correction_events")
      connection.execute("DELETE FROM transactions")
      connection.execute("DELETE FROM import_batches")
      connection.execute("DELETE FROM categorization_rules")

  @staticmethod
  def _transaction_from_row(row: sqlite3.Row) -> Transaction:
    from datetime import date as date_type

    return Transaction(
        id=row["id"], transaction_date=date_type.fromisoformat(row["transaction_date"]),
        posting_date=date_type.fromisoformat(row["posting_date"]) if row["posting_date"] else None,
        description_raw=row["description_raw"], description_normalized=row["description_normalized"],
        amount_minor=row["amount_minor"], currency=row["currency"],
        direction=Direction(row["direction"]), transaction_type=TransactionType(row["transaction_type"]),
        category=row["category"], merchant=row["merchant"], notes=row["notes"],
        source_account_label=row["source_account_label"], import_batch_id=row["import_batch_id"],
        source_row_reference=row["source_row_reference"], source_identity=row["source_identity"],
        duplicate_fingerprint=row["duplicate_fingerprint"],
        duplicate_status=ReviewStatus(row["duplicate_status"]),
        categorization_source=CategorizationSource(row["categorization_source"]),
        confidence=row["confidence"], review_status=ReviewStatus(row["review_status"]),
        source_row_json=row["source_row_json"],
    )
