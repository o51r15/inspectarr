"""
core/settings_store.py -- Inspectarr's settings, kept in the database.

One table, `settings_revisions`. Every save adds a row holding the whole
settings document as JSON; the newest row is the current settings and the
older rows are the history. That gives three things the YAML file never had:

  * an undo: any earlier version can be restored (a restore is itself a new
    row, so it can be undone too);
  * a record of what changed and which part of the app changed it;
  * a cheap "has anything changed?" check for the parse cache: the newest
    row's id, which another process (the CLI) also bumps when it saves.

A save that changes nothing adds no row. The newest KEEP rows are kept.

Plain sqlite3 with short-lived connections, WAL and a busy timeout, so it
shares the file safely with StateManager's long-lived connection.
"""
from __future__ import annotations

import functools
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

KEEP = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings_revisions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    saved_at  TEXT NOT NULL,
    source    TEXT NOT NULL DEFAULT '',
    data      TEXT NOT NULL
)
"""

_LOCK = threading.Lock()
_READY: set = set()


# Held while something reads the settings, changes them and saves them back.
# Two of those at the same moment would each start from the same version, and
# the second save would undo the first.
EDITING = threading.RLock()


def one_at_a_time(fn):
    """Decorator for a function that reads, changes and saves the settings."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with EDITING:
            return fn(*args, **kwargs)
    return wrapper


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _connect(path: str):
    """A short-lived connection that is always closed.

    (sqlite3's own `with conn:` only commits; it never closes.) isolation_level
    None means no hidden transactions: save() opens its own with BEGIN.
    """
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        if path not in _READY:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_SCHEMA)
            _READY.add(path)
        yield conn
    finally:
        conn.close()


def _dumps(data: dict) -> str:
    # default=str: a YAML import can contain dates; they are kept as text.
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def latest_id(path: str) -> int:
    """Id of the current settings, 0 when none are stored yet."""
    with _connect(path) as conn:
        row = conn.execute("SELECT MAX(id) FROM settings_revisions").fetchone()
    return int(row[0] or 0)


def has_settings(path: str) -> bool:
    return latest_id(path) > 0


def read(path: str) -> tuple[int, dict]:
    """(revision id, settings). (0, {}) when nothing is stored yet."""
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT id, data FROM settings_revisions ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return 0, {}
    return int(row["id"]), json.loads(row["data"])


def get(path: str, rev_id: int) -> dict | None:
    with _connect(path) as conn:
        row = conn.execute("SELECT data FROM settings_revisions WHERE id = ?",
                           (int(rev_id),)).fetchone()
    return json.loads(row["data"]) if row else None


# Settings that no longer mean anything now that settings and events live in
# the database. Imported config.yaml files carry them; nothing reads them.
RETIRED = (("logging", "log_file"), ("state", "db_file"))


def drop_retired(data: dict) -> list[str]:
    """Remove RETIRED keys from `data` in place; return their dotted names.
    A section left empty by it (state:) goes too."""
    removed = []
    for section, key in RETIRED:
        block = data.get(section)
        if isinstance(block, dict) and key in block:
            del block[key]
            removed.append(f"{section}.{key}")
            if not block:
                del data[section]
    return removed


def save(path: str, data: dict, source: str = "", keep_retired: bool = False) -> int:
    """Store `data` as the current settings. Returns its revision id.

    Nothing is written when `data` equals the current settings. RETIRED keys
    are dropped, except by the one-time config.yaml import: the old event-log
    location is still needed once, to copy that log in (see retire_old_keys).
    """
    if not isinstance(data, dict):
        raise TypeError("settings must be a mapping")
    if not keep_retired:
        data = json.loads(_dumps(data))      # a copy: the caller's dict is left alone
        drop_retired(data)
    text = _dumps(data)
    with _LOCK, _connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id, data FROM settings_revisions ORDER BY id DESC LIMIT 1").fetchone()
            if row is not None and json.loads(row["data"]) == json.loads(text):
                conn.execute("COMMIT")
                return int(row["id"])
            cur = conn.execute(
                "INSERT INTO settings_revisions (saved_at, source, data) VALUES (?, ?, ?)",
                (_now(), source or "", text))
            new_id = int(cur.lastrowid)
            conn.execute("DELETE FROM settings_revisions WHERE id <= ?", (new_id - KEEP,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    _invalidate(path)
    return new_id


def restore(path: str, rev_id: int, source: str = "") -> int:
    """Make an earlier version current again (as a new revision)."""
    data = get(path, rev_id)
    if data is None:
        raise KeyError(f"no saved settings with id {rev_id}")
    return save(path, data, source or f"restore of version {rev_id}")


def history(path: str, limit: int = 50) -> list[dict]:
    """Newest first: id, saved_at, source and the settings it changed."""
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT id, saved_at, source, data FROM settings_revisions "
            "ORDER BY id DESC LIMIT ?", (int(limit) + 1,)).fetchall()
    out = []
    for i, row in enumerate(rows[:limit]):
        older = json.loads(rows[i + 1]["data"]) if i + 1 < len(rows) else None
        current = json.loads(row["data"])
        out.append({"id": int(row["id"]), "saved_at": row["saved_at"], "source": row["source"],
                    "changed": changed_paths(older, current) if older is not None else None})
    return out


def changed_paths(old, new, prefix: str = "") -> list[str]:
    """Dotted paths of every setting that differs between two documents.

    Lists are compared whole (a changed rule shows as `rules`). Values are
    never returned, only where they are, so secrets do not leak into the
    history list.
    """
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for key in list(old.keys()) + [k for k in new.keys() if k not in old]:
            sub = f"{prefix}.{key}" if prefix else str(key)
            if key not in old or key not in new:
                out.append(sub)
            else:
                out.extend(changed_paths(old[key], new[key], sub))
        return out
    return [] if old == new else [prefix or "(all)"]


def import_yaml(path: str, yaml_path: str, source: str = "") -> int:
    """Store a config.yaml file's settings as a new revision."""
    import yaml
    with open(yaml_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{yaml_path} does not hold a settings mapping")
    return save(path, data, source or f"imported from {yaml_path}", keep_retired=True)


def retire_old_keys(path: str) -> list[str]:
    """Drop RETIRED keys from the current settings, as one new version.
    Called at start-up once the old event log has been copied in. Returns
    what was removed (empty when there was nothing to do)."""
    _, data = read(path)
    removed = drop_retired(data)
    if removed:
        save(path, data, "update: removed settings that no longer apply ("
             + ", ".join(removed) + ")")
    return removed


def fresh_settings() -> dict:
    """What a brand-new install starts with: the shipping defaults plus empty
    connection blocks, filled in from Settings -> Connections."""
    import copy
    from core.defaults import DEFAULTS
    data = copy.deepcopy(DEFAULTS)
    data.setdefault("qbittorrent", {"url": "", "username": "", "password": ""})
    data.setdefault("arrs", {app: {"enabled": False, "url": "", "api_key": ""}
                             for app in ("sonarr", "radarr", "lidarr")})
    data.setdefault("rules", [])
    return data


def ensure_settings(path: str, legacy_files=()) -> str:
    """Make sure the database holds settings; say what was done.

    Nothing stored yet: the first existing file in `legacy_files` (an old
    config.yaml) is imported and left exactly where it is; with none, a fresh
    install starts from fresh_settings(). Settings already stored: nothing
    happens, even if a config.yaml is still lying around -- the database is
    the only source once it has settings.
    """
    import os
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if has_settings(path):
        return f"Settings: {path}"
    for candidate in legacy_files:
        if candidate and os.path.isfile(candidate) and not is_db_file(candidate):
            rev = import_yaml(path, candidate, f"imported from {os.path.basename(candidate)}")
            return (f"Settings imported from {candidate} into {path} (version {rev}). "
                    f"The file was not changed and is no longer read.")
    save(path, fresh_settings(), "first start")
    return f"No settings found: started with defaults in {path}"


def prepare(legacy_config: str = None, announce=print) -> str:
    """The settings location for the web app and the CLI: the database,
    with an old config.yaml imported on first start. Returns its path."""
    import os
    from core import paths
    location = paths.settings_location()
    candidates = [legacy_config, os.environ.get("INSPECTARR_CONFIG"),
                  os.path.join(paths.APP_DIR, "config.yaml"), "config.yaml"]
    message = ensure_settings(location, candidates)
    if announce:
        announce(message)
    return location


def is_db_file(path: str) -> bool:
    from core.paths import is_settings_db
    return is_settings_db(path)


# --- the parse cache in core.config ------------------------------------------

def _invalidate(path: str) -> None:
    try:
        from core.config import invalidate_config_cache
        invalidate_config_cache(path)
    except Exception:
        pass
