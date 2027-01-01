"""
core/cases.py -- what Inspectarr remembers about a torrent it caught.

One row per torrent, in exactly one state. Everything that has to know what
was decided (the scan, the hold timer, the review page, the scheduler) reads
it here. Clean torrents have no case.

This file only remembers. Deciding is core/decide.py, acting core/actions.py.
"""
import json
import logging
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone

log = logging.getLogger("inspectarr")

# --- the states -------------------------------------------------------------------
NOTED = "noted"          # caught, nothing done: watching only, or below the floor
HELD = "held"            # paused, waiting for a person
ALLOWED = "allowed"      # released by a person or the timer: left alone for good
KEPT = "kept"            # kept paused by a person: left alone for good
REMOVING = "removing"    # to be deleted, not finished yet
REMOVED = "removed"      # deleted (telling the arr may still be waiting)
GONE = "gone"            # left the download client by itself

DECIDED = (ALLOWED, KEPT)
OVER = (REMOVED, GONE)   # a torrent that is here again after this is a new catch

# --- what the arr knows about it (Case.blocked) ---------------------------------------
BLOCKED = "blocked"      # on its blocklist
UNKNOWN = "unknown"      # it answered that it doesn't have this release
WAITING = "waiting"      # it could not be reached; tried again later
GAVE_UP = "gave_up"      # unreachable for GIVE_UP_AFTER

GIVE_UP_AFTER = timedelta(days=7)
KEEP_DAYS = 365          # how long finished cases and history stay, at least


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(when: datetime) -> str:
    return when.isoformat()


@dataclass
class Case:
    hash: str
    state: str
    name: str = ""
    category: str = ""
    rule: str = ""
    app: str = "sonarr"
    risk_level: str | None = None
    risk_score: int | None = None
    bad_files: list = field(default_factory=list)
    inspection_id: str | None = None
    note: str = ""                       # why it is in this state, in words
    told: str = ""                       # what the last alert was about, so it isn't repeated
    # holding
    paused: bool | None = None           # False: the client refused, it is still downloading
    expires_at: str | None = None        # None: waits for a person
    # removing
    attempts: int = 0
    next_try: str | None = None          # None: at the next scan
    last_error: str | None = None
    # telling the arr
    blocked: str | None = None           # None: not asked yet
    block_attempts: int = 0
    block_next: str | None = None
    block_since: str | None = None
    opened_at: str | None = None
    changed_at: str | None = None

    def due(self, at: datetime) -> bool:
        return not self.next_try or self.next_try <= iso(at)

    def expired(self, at: datetime) -> bool:
        return bool(self.state == HELD and self.expires_at and self.expires_at <= iso(at))


_COLUMNS = [f.name for f in fields(Case)]
_TYPES = {"risk_score": "INTEGER", "paused": "INTEGER", "attempts": "INTEGER", "block_attempts": "INTEGER"}


class CaseStore:
    """The `cases` table. Shares the StateManager's connection and lock."""

    def __init__(self, state):
        self._state = state
        with state._lock, state._conn() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS cases (%s)" % ", ".join(
                f"{c} {_TYPES.get(c, 'TEXT')}" + (" PRIMARY KEY" if c == "hash" else "") for c in _COLUMNS))
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_state ON cases (state, changed_at DESC)")
            conn.commit()

    # --- one case ----------------------------------------------------------------
    def get(self, hash: str) -> Case | None:
        rows = self._select("WHERE hash = ?", hash)
        return rows[0] if rows else None

    def save(self, case: Case) -> Case:
        """Store it. Raises if that fails: acting on something that isn't
        remembered is how a torrent gets handled twice."""
        case.changed_at = iso(now())
        case.opened_at = case.opened_at or case.changed_at
        values = [getattr(case, c) for c in _COLUMNS]
        values = [json.dumps(v) if isinstance(v, list) else int(v) if isinstance(v, bool) else v for v in values]
        with self._state._lock, self._state._conn() as conn:
            conn.execute(f"INSERT OR REPLACE INTO cases ({', '.join(_COLUMNS)}) "
                         f"VALUES ({', '.join('?' * len(_COLUMNS))})", values)
            conn.commit()
        return case

    def drop(self, hash: str) -> None:
        with self._state._lock, self._state._conn() as conn:
            conn.execute("DELETE FROM cases WHERE hash = ?", (hash,))
            conn.commit()

    # --- lists ---------------------------------------------------------------------
    def all(self) -> dict[str, Case]:
        return {c.hash: c for c in self._select("")}

    def held(self) -> list[Case]:
        return self._select("WHERE state = ? ORDER BY opened_at DESC", HELD)

    def removing(self) -> list[Case]:
        return self._select("WHERE state = ? ORDER BY opened_at", REMOVING)

    def decided(self, limit: int = 15) -> list[Case]:
        """What a person or the timer settled last, for the review page."""
        return self._select("WHERE state IN (?, ?) OR (state IN (?, ?) AND note != '') "
                            "ORDER BY changed_at DESC LIMIT ?", *DECIDED, *OVER, limit)

    def to_block(self, at: datetime) -> list[Case]:
        return self._select("WHERE state IN (?, ?) AND blocked = ? AND block_next <= ? ORDER BY block_since",
                            *OVER, WAITING, iso(at))

    def count(self, state: str) -> int:
        with self._state._lock, self._state._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM cases WHERE state = ?", (state,)).fetchone()[0])

    def next_due(self, watching: bool = False, dry_run: bool = False) -> str | None:
        """When the next case wants a scan; None when nothing is waiting."""
        found = []
        with self._state._lock, self._state._conn() as conn:
            def earliest(column, where, *args):
                found.append(conn.execute(f"SELECT MIN({column}) FROM cases WHERE {where}", args).fetchone()[0])
            if not dry_run:
                earliest("expires_at", "state = ?", HELD)
            if not watching and not dry_run:
                earliest("COALESCE(next_try, changed_at)", "state = ?", REMOVING)
                earliest("block_next", "blocked = ? AND state IN (?, ?)", WAITING, *OVER)
        return min((f for f in found if f), default=None)

    def prune(self, retention_days: int, present: set[str]) -> None:
        """Forget old finished cases. A decision is kept for as long as its
        torrent is still in the client, however old it is."""
        cutoff = iso(now() - timedelta(days=max(retention_days, KEEP_DAYS)))
        old = self._select("WHERE changed_at < ? AND state NOT IN (?, ?) AND COALESCE(blocked, '') != ?",
                           cutoff, HELD, REMOVING, WAITING)
        for case in old:
            if case.hash not in present:
                self.drop(case.hash)

    def _select(self, rest: str, *args) -> list[Case]:
        with self._state._lock, self._state._conn() as conn:
            rows = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM cases {rest}", args).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["bad_files"] = json.loads(d["bad_files"] or "[]")
            d["paused"] = None if d["paused"] is None else bool(d["paused"])
            out.append(Case(**d))
        return out


# --- coming from version 3 ---------------------------------------------------------------

def import_from_v3(state, store: CaseStore) -> int:
    """
    Move what version 3 had open or decided into cases. Once; the old tables
    are left as they are. Returns how many were moved.
    """
    flag = "cases_imported"
    if state.get_app_state(flag):
        return 0
    moved = 0
    with state._lock, state._conn() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

        def rows(table, where="1"):
            return [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE {where}")] if table in tables else []
        waiting = rows("pending_blocklists")
        retries = rows("retry_queue", "resolved = 0")
        holds = rows("quarantine", "status IN ('held', 'released', 'kept')")
        apps = {r[0]: r[1] for r in conn.execute("SELECT torrent_hash, arr_app FROM inspections "
                                                 "WHERE arr_app IS NOT NULL ORDER BY created_at")}
    for r in waiting:
        store.save(Case(r["hash"], REMOVED, name=r["torrent_name"] or "", app=r["arr_app"], blocked=WAITING,
                        block_attempts=r["attempts"], block_next=r["next_attempt"], block_since=r["created_at"],
                        last_error=r["last_error"]))
        moved += 1
    for r in retries:
        store.save(Case(r["hash"], REMOVING, name=r["torrent_name"] or "", category=r["category"] or "",
                        rule=r["rule_name"] or "", app=apps.get(r["hash"]) or "sonarr",
                        attempts=r["attempt_count"] or 0, next_try=r["next_attempt"],
                        last_error=r["failure_reason"]))
        moved += 1
    for r in holds:
        # Let go because it had left the client, or because Watch only holds
        # nothing: nobody decided anything about the release itself.
        if r["status"] == "released" and r["resolution"] in (
                "torrent no longer present in the client", "let go because Watch only holds nothing"):
            continue
        case = store.save(Case(
            r["hash"], {"held": HELD, "released": ALLOWED, "kept": KEPT}[r["status"]],
            name=r["torrent_name"] or "", category=r["category"] or "", rule=r["rule_name"] or "",
            app=r["arr_app"] or "sonarr", risk_level=r["risk_level"], risk_score=r["risk_score"],
            bad_files=json.loads(r["bad_files"] or "[]"), inspection_id=r["inspection_id"],
            note=r["resolution"] or "", expires_at=r["expires_at"] if r["status"] == "held" else None,
            paused=None if r["paused_ok"] is None else bool(r["paused_ok"]), opened_at=r["quarantined_at"]))
        if r["resolved_at"]:
            with state._lock, state._conn() as conn:
                conn.execute("UPDATE cases SET changed_at = ? WHERE hash = ?", (r["resolved_at"], case.hash))
                conn.commit()
        moved += 1
    state.set_app_state(flag, iso(now()))
    if moved:
        log.info(f"Moved {moved} open or decided torrent(s) from version 3")
    return moved
