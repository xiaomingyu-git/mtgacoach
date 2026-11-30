from __future__ import annotations

import os
from pathlib import Path


PACKAGE_DIR = Path(__file__).resolve().parent
_data_root = os.environ.get("REPLAYCOACH_HOME")
APP_ROOT = Path(_data_root).resolve() if _data_root else PACKAGE_DIR.parent.parent
WORKSPACE_ROOT = APP_ROOT.parent

DEFAULT_CACHE_DIR = APP_ROOT / ".cache"
DEFAULT_DATA_DIR = APP_ROOT / ".data"
DEFAULT_TMP_DIR = APP_ROOT / ".tmp"
# Development-only SQLite safety copies from compact/compress maintenance.
# Kept outside ReplayCoach/.data so runtime app data stays separate.
DEFAULT_DEV_BACKUP_DIR = WORKSPACE_ROOT / ".dev-backups"
DEFAULT_CARD_DB_PATH = DEFAULT_CACHE_DIR / "cards-arena.json"
DEFAULT_STORAGE_PATH = DEFAULT_DATA_DIR / "replay-coach.sqlite3"
DEFAULT_ARCHIVE_DIR = DEFAULT_DATA_DIR / "raw-logs"


def app_relative_path(path: str | Path) -> str:
    candidate = Path(path)
    try:
        return str(candidate.resolve().relative_to(APP_ROOT.resolve()))
    except (OSError, ValueError):
        return str(candidate)


def resolve_app_path(path: str | Path) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        if candidate.exists():
            return candidate
        remapped = _remap_legacy_workspace_path(candidate)
        if remapped is not None:
            return remapped
        return candidate
    return APP_ROOT / candidate


def _remap_legacy_workspace_path(path: Path) -> Path | None:
    parts = path.parts
    lowered = [part.lower() for part in parts]
    for marker in (".data", ".cache", ".tmp"):
        if marker in lowered:
            index = lowered.index(marker)
            return APP_ROOT.joinpath(*parts[index:])
    return None
