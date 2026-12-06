"""
core/paths.py -- where Inspectarr keeps its data.

The database holds every setting, so its location cannot itself be a setting.
It comes from the environment instead:

  INSPECTARR_DATA_DIR   the data folder (default: ./data beside the app;
                        /app/data in the Docker image)
  INSPECTARR_DB         the database file (default: <data dir>/inspectarr.db)

`settings_location()` is what the app passes around as its "config path"
(CONFIG_PATH): the database file. Code that reads or writes settings goes
through core.config / core.config_store, which recognise a database path and
use the settings store instead of a YAML file.
"""
from __future__ import annotations

import os

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def data_dir() -> str:
    path = os.environ.get("INSPECTARR_DATA_DIR") or os.path.join(APP_DIR, "data")
    return os.path.abspath(path)


def db_path() -> str:
    path = os.environ.get("INSPECTARR_DB") or os.path.join(data_dir(), "inspectarr.db")
    return os.path.abspath(path)


def settings_location() -> str:
    """The settings live in the database."""
    return db_path()


def is_settings_db(path) -> bool:
    """True when `path` names a settings database rather than a YAML file."""
    return str(path).lower().endswith(DB_SUFFIXES)
