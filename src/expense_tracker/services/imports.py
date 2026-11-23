from expense_tracker.importers.statement_importer import ColumnMapping, PreparedImport, prepare_import
from expense_tracker.repositories.interfaces import TransactionRepository
from expense_tracker.repositories.interfaces import ImportSaveResult


def import_statement(
    repository: TransactionRepository,
    dataframe,
    mapping: ColumnMapping,
    filename_label: str,
    source_bytes: bytes,
) -> tuple[PreparedImport, ImportSaveResult]:
  prepared = prepare_import(
      dataframe, mapping, filename_label, source_bytes, repository.list_rules()
  )
  saved = repository.save_import(
      prepared.batch_id, prepared.batch_fingerprint, prepared.source_profile,
      prepared.filename_label, prepared.source_row_count, prepared.transactions,
  )
  return prepared, saved
