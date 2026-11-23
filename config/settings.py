import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
  data_dir: Path

  @property
  def database_path(self) -> Path:
    return self.data_dir / "expenses.sqlite3"


def get_settings() -> Settings:
  configured_dir = os.environ.get("EXPENSE_TRACKER_DATA_DIR")
  if configured_dir:
    data_dir = Path(configured_dir).expanduser()
  else:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base_dir = Path(local_app_data) if local_app_data else Path.home() / ".local" / "share"
    data_dir = base_dir / "PersonalExpenseTracker"
  return Settings(data_dir=data_dir)
