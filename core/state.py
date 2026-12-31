import sqlite3
import json
import logging
import os
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

log = logging.getLogger("inspectarr")


_REBUILD_DDL = """
CREATE TABLE validated_models_rebuild (
    model           TEXT NOT NULL,
    ollama_url      TEXT NOT NULL,
    validated_at    TEXT NOT NULL,
    status          TEXT NOT NULL,
    passed          INTEGER NOT NULL DEFAULT 0,
    indexer_count   INTEGER,
    avg_response_ms INTEGER,
    model_digest    TEXT,
    results_json    TEXT,
    tok_per_s       REAL,
    gpu_offload_pct INTEGER,
    max_safe_batch  INTEGER,
    calibrated      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (model, ollama_url)
)
"""


def normalize_ollama_url(url: str | None) -> str | None:
    """
    Canonical form of an Ollama base URL, for comparing two of them.

    Only trims what is genuinely cosmetic -- surrounding whitespace, a
    trailing slash, and the case of the scheme and host. Deliberately does
    NOT resolve hostnames to addresses: "the name I configured changed" is
    itself worth noticing, and a DNS lookup on a comparison would make the
    check fail whenever the network is down.
    """
    if not url:
        return None
    u = url.strip().rstrip("/")
    if not u:
        return None
    if "://" in u:
        scheme, rest = u.split("://", 1)
        host, sep, path = rest.partition("/")
        return f"{scheme.lower()}://{host.lower()}{sep}{path}"
    return u.lower()


class StateManager:
    """
    Manages SQLite state (processed hashes + retry queue) and the
    JSON Lines action log. Single class owns all persistence.
    """

    def __init__(self, db_path: str, log_path: str, retention_days: int):
        self.db_path = db_path
        self.log_path = log_path
        self.retention_days = retention_days
        self._ensure_dirs()
        # BUG-13: the single shared connection is used from Flask request
        # threads, the scheduler loop, and manual-scan threads. The RLock
        # serializes every multi-statement operation; WAL + busy_timeout
        # (BUG-12) prevent "database is locked" errors across the separate
        # connections still created per Scanner/per request.
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=30000")
        except sqlite3.OperationalError as exc:
            log.warning(f"Could not set SQLite pragmas: {exc}")
        self._init_db()

    def close(self):
        """L-03: explicitly close the SQLite connection."""
        try:
            self._db.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # inspections
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Replacement tracking (ROADMAP item 27)
    # ------------------------------------------------------------------

    def open_replacement_watch(self, record: dict) -> bool:
        """
        Start watching for a replacement after a rejection.

        Idempotent on original_hash: re-scanning or retrying a rejection must
        refresh one watch rather than create a second row that would then be
        resolved twice and double-count in indexer reputation.

        Never raises. Failing to open a watch loses a statistic; letting it
        propagate would fail a remediation that already succeeded.
        """
        try:
            with self._lock, self._conn() as conn:
                cur = conn.execute(
                    "SELECT id FROM replacements WHERE original_hash = ? "
                    "AND status IN ('pending','grabbed')",
                    (record.get("original_hash"),))
                if cur.fetchone():
                    return True
                conn.execute(
                    "INSERT INTO replacements (inspection_id, original_hash, "
                    "original_name, original_indexer, arr_app, media_id, "
                    "media_field, rejected_at, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                    (record.get("inspection_id"), record.get("original_hash"),
                     record.get("original_name"), record.get("original_indexer"),
                     record.get("arr_app"), record.get("media_id"),
                     record.get("media_field"), record.get("rejected_at") or _now_iso()))
            return True
        except Exception as exc:
            log.warning(f"open_replacement_watch failed: {exc}")
            return False

    def get_open_replacements(self, limit: int = 200) -> list[dict]:
        """Watches still awaiting an answer, oldest rejection first."""
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM replacements WHERE status IN "
                    "('pending','grabbed') ORDER BY rejected_at ASC LIMIT ?",
                    (limit,)).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"get_open_replacements failed: {exc}")
            return []

    def update_replacement(self, row_id: int, **fields) -> bool:
        """
        Update one watch. Unknown keys are ignored rather than raising, so a
        caller added by a later change needs no migration here.
        """
        allowed = {
            "replacement_hash", "replacement_name", "replacement_indexer",
            "grabbed_at", "status", "outcome_detail", "last_checked",
            "check_count", "resolved_at",
        }
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return False

        # A watch that has already reached a verdict must not be reopened or
        # overwritten. Three different paths write to this table -- the sweep
        # (from two entry points) and _evaluate_torrent marking a replacement
        # 'rejected' -- so "only one writer" is not a property to rely on.
        #
        # The guard applies only when the status itself is being changed.
        # Bookkeeping columns (last_checked, check_count) stay writable, so a
        # late arrival still records that it looked.
        where = "id = ?"
        params = tuple(sets.values()) + (row_id,)
        if "status" in sets:
            where += " AND status NOT IN ('imported', 'rejected', 'abandoned')"

        try:
            with self._lock, self._conn() as conn:
                cur = conn.execute(
                    "UPDATE replacements SET %s WHERE %s"
                    % (", ".join(f"{k} = ?" for k in sets), where),
                    params)
                changed = cur.rowcount
            if not changed and "status" in sets:
                # Not an error, but never silent: two paths concluding the
                # same watch differently is worth being able to find later.
                log.info(
                    f"update_replacement: watch {row_id} already resolved; "
                    f"refused to overwrite it with {sets['status']!r}")
                return False
            return True
        except Exception as exc:
            log.warning(f"update_replacement failed: {exc}")
            return False

    def find_replacement_by_hash(self, infohash: str) -> dict | None:
        """
        The open watch whose REPLACEMENT is this hash.

        Used when inspectarr flags a torrent: if it is something we were
        watching as a replacement, the rejection cycle repeated and that is
        the single most interesting fact this table can record.
        """
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM replacements WHERE replacement_hash = ? "
                    "AND status = 'grabbed' LIMIT 1",
                    ((infohash or "").upper(),)).fetchone()
            return dict(row) if row else None
        except Exception as exc:
            log.warning(f"find_replacement_by_hash failed: {exc}")
            return None

    def get_replacement_stats(self) -> list[dict]:
        """
        Per-indexer replacement outcomes, for indexer reputation.

        Grouped by the ORIGINAL indexer -- the question is "when this indexer
        serves something bad, does a good replacement follow", which is a
        property of the indexer that failed, not of the one that rescued it.
        """
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute("""
                    SELECT original_indexer AS indexer,
                           COUNT(*)                                        AS rejections,
                           SUM(status = 'imported')                        AS replaced_ok,
                           SUM(status = 'rejected')                        AS replaced_bad,
                           SUM(status = 'abandoned')                       AS never_replaced,
                           SUM(status IN ('pending','grabbed'))            AS open
                      FROM replacements
                     WHERE original_indexer IS NOT NULL
                  GROUP BY original_indexer
                  ORDER BY rejections DESC
                """).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"get_replacement_stats failed: {exc}")
            return []

    def record_inspection(self, record: dict, reasons: list[dict]) -> bool:
        """
        Persist one inspection and its reasons in a single transaction.

        Both tables are written together so a crash can never leave an
        inspection whose evidence is missing -- the record exists to explain
        WHY something was actioned, and half of it is worse than none.

        Unknown keys in `record` are ignored rather than raising, so callers
        added by later ROADMAP items (risk_level, operating_mode, outcome)
        need no change here.

        Returns True on success. Evidence recording must never break a scan,
        so failures are logged and swallowed.
        """
        cols = [
            "inspection_id", "scan_id", "torrent_hash", "torrent_name",
            "category", "rule_name", "arr_app", "indexer", "file_count",
            "total_size", "flagged", "action", "action_detail",
            "arr_success", "client_success", "risk_score", "risk_level",
            "decision", "operating_mode", "replacement_id", "outcome",
            "created_at", "updated_at",
        ]
        row = {c: record.get(c) for c in cols}
        if not row["inspection_id"] or not row["torrent_hash"]:
            log.warning("record_inspection: missing inspection_id or hash")
            return False
        row["created_at"] = row["created_at"] or _now_iso()
        if row["flagged"] is None:
            row["flagged"] = 1

        placeholders = ", ".join("?" for _ in cols)
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    f"INSERT OR REPLACE INTO inspections ({', '.join(cols)}) "
                    f"VALUES ({placeholders})",
                    tuple(row[c] for c in cols),
                )
                for r in reasons:
                    conn.execute(
                        "INSERT INTO inspection_reasons "
                        "(inspection_id, signal, detail, file_path, file_size, severity) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (row["inspection_id"], r.get("signal"), r.get("detail"),
                         r.get("file_path"), r.get("file_size"), r.get("severity")),
                    )
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to record inspection: {exc}")
            return False

    def get_inspections(self, limit: int = 50, torrent_hash: str = None,
                        offset: int = 0, action: str = None) -> list[dict]:
        """
        Recent inspections, newest first.

        torrent_hash narrows to one torrent; action narrows to one outcome
        (e.g. "deleted"). offset pages through History. All values are bound
        parameters; nothing from the request reaches the SQL text.
        """
        where, args = [], []
        if torrent_hash:
            where.append("torrent_hash = ?")
            args.append(torrent_hash)
        if action:
            where.append("action = ?")
            args.append(action)
        sql = "SELECT * FROM inspections"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        args += [max(1, int(limit)), max(0, int(offset))]
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"Failed to read inspections: {exc}")
            return []

    def count_inspections(self, action: str = None, since_iso: str = None) -> int:
        """How many inspections match; used for paging and Overview tiles."""
        where, args = [], []
        if action:
            where.append("action = ?")
            args.append(action)
        if since_iso:
            where.append("created_at >= ?")
            args.append(since_iso)
        sql = "SELECT COUNT(*) FROM inspections"
        if where:
            sql += " WHERE " + " AND ".join(where)
        try:
            with self._lock, self._conn() as conn:
                return int(conn.execute(sql, args).fetchone()[0])
        except Exception as exc:
            log.warning(f"Failed to count inspections: {exc}")
            return 0

    def get_inspection(self, inspection_id: str) -> dict | None:
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM inspections WHERE inspection_id = ?",
                    (inspection_id,)).fetchone()
            return dict(row) if row else None
        except Exception as exc:
            log.warning(f"Failed to read inspection {inspection_id}: {exc}")
            return None

    def count_quarantine_held(self) -> int:
        """
        Releases waiting on a decision; drives the nav badge on every page.

        Uses idx_quarantine_status, so it is an index lookup. Returns 0 on a
        failed read, but logs it, so a broken badge shows up in Events
        instead of silently reading "nothing to review".
        """
        try:
            with self._lock, self._conn() as conn:
                return int(conn.execute(
                    "SELECT COUNT(*) FROM quarantine WHERE status = 'held'"
                ).fetchone()[0])
        except Exception as exc:
            log.warning(f"Failed to count held quarantine: {exc}")
            return 0

    def get_inspection_reasons(self, inspection_id: str) -> list[dict]:
        """Evidence rows for one inspection, in the order they fired."""
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM inspection_reasons WHERE inspection_id = ? "
                    "ORDER BY id", (inspection_id,),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"Failed to read inspection reasons: {exc}")
            return []

    # ------------------------------------------------------------------
    # quarantine
    # ------------------------------------------------------------------

    def add_quarantine(self, record: dict) -> bool:
        """
        Hold a torrent for review.

        INSERT OR REPLACE on the hash: a torrent already held that matches
        again should have its hold refreshed, not duplicated into a second
        row the user must resolve twice.

        Never raises -- a bookkeeping failure must not abort a scan.
        """
        import json as _json
        cols = ["hash", "inspection_id", "torrent_name", "category",
                "rule_name", "arr_app", "risk_level", "risk_score",
                "bad_files", "quarantined_at", "expires_at", "status",
                "resolution", "resolved_at", "paused_ok"]
        row = {c: record.get(c) for c in cols}
        if not row["hash"]:
            log.warning("add_quarantine: missing hash")
            return False
        row["quarantined_at"] = row["quarantined_at"] or _now_iso()
        row["status"] = row["status"] or "held"
        if isinstance(row["bad_files"], (list, tuple)):
            row["bad_files"] = _json.dumps(list(row["bad_files"]))
        if row["paused_ok"] is not None:
            row["paused_ok"] = int(bool(row["paused_ok"]))
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    f"INSERT OR REPLACE INTO quarantine ({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' for _ in cols)})",
                    tuple(row[c] for c in cols),
                )
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to quarantine {row['hash']}: {exc}")
            return False

    def get_quarantine(self, status: str = "held", limit: int = 200) -> list[dict]:
        """Quarantine entries, newest first. status=None returns every row."""
        import json as _json
        try:
            with self._lock, self._conn() as conn:
                if status:
                    rows = conn.execute(
                        "SELECT * FROM quarantine WHERE status = ? "
                        "ORDER BY quarantined_at DESC LIMIT ?",
                        (status, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM quarantine "
                        "ORDER BY quarantined_at DESC LIMIT ?", (limit,),
                    ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["bad_files"] = _json.loads(d.get("bad_files") or "[]")
                except Exception:
                    d["bad_files"] = []
                out.append(d)
            return out
        except Exception as exc:
            log.warning(f"Failed to read quarantine: {exc}")
            return []

    def get_quarantine_entry(self, hash: str) -> dict | None:
        import json as _json
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM quarantine WHERE hash = ?", (hash,)
                ).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["bad_files"] = _json.loads(d.get("bad_files") or "[]")
            except Exception:
                d["bad_files"] = []
            return d
        except Exception as exc:
            log.warning(f"Failed to read quarantine entry {hash}: {exc}")
            return None

    def resolve_quarantine(self, hash: str, status: str,
                           resolution: str = None) -> bool:
        """
        Close out a hold. `status` records the outcome (released, remediated,
        kept, expired) and `resolution` says why, so the row remains a
        readable audit trail rather than just disappearing.
        """
        try:
            with self._lock, self._conn() as conn:
                cur = conn.execute(
                    "UPDATE quarantine SET status = ?, resolution = ?, "
                    "resolved_at = ? WHERE hash = ?",
                    (status, resolution, _now_iso(), hash),
                )
                conn.commit()
            return cur.rowcount > 0
        except Exception as exc:
            log.warning(f"Failed to resolve quarantine {hash}: {exc}")
            return False

    def get_expired_quarantine(self) -> list[dict]:
        """
        Held entries whose expires_at has passed.

        NULL expires_at means hold indefinitely and is never returned -- the
        conservative default must not be swept up by the timeout worker.
        """
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM quarantine WHERE status = 'held' "
                    "AND expires_at IS NOT NULL AND expires_at <= ? "
                    "ORDER BY expires_at", (_now_iso(),),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"Failed to read expired quarantine: {exc}")
            return []

    def clear_quarantine_expiry(self, hash: str) -> bool:
        """
        Keep the hold, drop its timer.

        Needed when the operating mode forbids the deletion a timeout would
        otherwise perform: the entry must stay on the review queue for a
        person, but must stop re-firing the timer on every pass.
        """
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "UPDATE quarantine SET expires_at = NULL "
                    "WHERE hash = ? AND status = 'held'", (hash,))
            return True
        except Exception as exc:
            log.warning(f"clear_quarantine_expiry failed: {exc}")
            return False

    # Why a hold ended when nobody decided anything about the release.
    VANISHED = "torrent no longer present in the client"
    WATCH_ONLY = "let go because Watch only holds nothing"

    def is_decided(self, hash: str) -> bool:
        """
        True once a hold on this torrent was released or kept paused, by a
        person or by the release timer they set. A hash names exact contents,
        so the answer stays right for as long as the torrent exists; without
        this the next scan found the same files and held it all over again.
        """
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT 1 FROM quarantine WHERE hash = ? "
                    "AND status IN ('released', 'kept') "
                    "AND COALESCE(resolution, '') NOT IN (?, ?)",
                    (hash, self.VANISHED, self.WATCH_ONLY)).fetchone()
            return row is not None
        except Exception as exc:
            log.warning(f"is_decided failed for {hash}: {exc}")
            return False

    # ------------------------------------------------------------------
    # pending_blocklists -- deleted while the arr was down, still to be
    # blocklisted there. Kept apart from retry_queue on purpose: a retry owns
    # its torrent and makes the scan skip it, but this torrent is gone, and if
    # it comes back it must be checked like any other.
    # ------------------------------------------------------------------

    BLOCKLIST_GIVE_UP = timedelta(days=7)

    def queue_blocklist(self, hash: str, torrent_name: str, arr_app: str, reason: str) -> None:
        """Try this blocklist again later: after 5, 10, 20... minutes, at most 6 hours apart."""
        now = _now_dt()
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT attempts, created_at FROM pending_blocklists WHERE hash = ?",
                               (hash,)).fetchone()
            attempts = (row["attempts"] + 1) if row else 1
            wait = min(5 * 2 ** min(attempts - 1, 10), 360)
            conn.execute(
                "INSERT OR REPLACE INTO pending_blocklists "
                "(hash, torrent_name, arr_app, attempts, created_at, next_attempt, last_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (hash, torrent_name, arr_app, attempts, row["created_at"] if row else now.isoformat(),
                 (now + timedelta(minutes=wait)).isoformat(), reason))
            conn.commit()

    def get_due_blocklists(self) -> list[dict]:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT * FROM pending_blocklists WHERE next_attempt <= ? "
                                "ORDER BY created_at", (_now_iso(),)).fetchall()
        return [dict(r) for r in rows]

    def count_pending_blocklists(self) -> int:
        with self._lock, self._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM pending_blocklists").fetchone()[0])

    def finish_blocklist(self, hash: str, done: bool) -> None:
        """Take it off the list; `done` also corrects what was recorded for the deletion."""
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM pending_blocklists WHERE hash = ?", (hash,))
            if done:
                conn.execute("UPDATE processed_hashes SET arr_success = 1 WHERE hash = ?", (hash,))
            conn.commit()

    def next_due(self, retries: bool = True, max_attempts: int = 10,
                 blocklists: bool = True, holds: bool = True) -> str | None:
        """When the next open item (retry, hold with a timer, blocklist to
        finish) wants a scan. None when nothing is waiting."""
        with self._lock, self._conn() as conn:
            found = []
            if holds:
                found.append(conn.execute("SELECT MIN(expires_at) FROM quarantine WHERE status = 'held' "
                                  "AND expires_at IS NOT NULL").fetchone()[0])
            if blocklists:
                found.append(conn.execute(
                    "SELECT MIN(next_attempt) FROM pending_blocklists").fetchone()[0])
            if retries:
                found.append(conn.execute(
                    "SELECT MIN(next_attempt) FROM retry_queue WHERE resolved = 0 AND attempt_count < ?",
                    (max_attempts,)).fetchone()[0])
        return min((f for f in found if f), default=None)

    def has_active_quarantine(self, hash: str) -> bool:
        """
        True while a torrent is held.

        The scan loop needs this for the same reason it needs
        has_active_retry(): without it, every pass would re-evaluate and
        re-hold a torrent that is already sitting in the queue awaiting a
        human decision.
        """
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT 1 FROM quarantine WHERE hash = ? AND status = 'held'",
                    (hash,),
                ).fetchone()
            return row is not None
        except Exception as exc:
            log.warning(f"has_active_quarantine failed for {hash}: {exc}")
            return False

    # ------------------------------------------------------------------
    # notices
    # ------------------------------------------------------------------

    NOTICE_KEEP = 2000

    def record_notice(self, channel: str, event: str, title: str,
                      body: str, status: str, detail: str = None) -> bool:
        """
        Record one notification attempt or system notice. Never raises.

        Recording must never be able to break the thing it is recording, so
        every failure here is swallowed with a log line -- a lost audit row
        is a far smaller problem than a scan aborted by its own bookkeeping.
        """
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO notices "
                    "(created_at, channel, event, title, body, status, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (_now_iso(), channel, event, title,
                     (body or "")[:4000], status, detail),
                )
                # Trim in the same transaction rather than on a timer: this
                # table grows with every notification and nothing else would
                # ever prune it.
                conn.execute(
                    "DELETE FROM notices WHERE id NOT IN "
                    "(SELECT id FROM notices ORDER BY id DESC LIMIT ?)",
                    (self.NOTICE_KEEP,),
                )
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to record notice ({event}): {exc}")
            return False

    def get_notices(self, limit: int = 100, offset: int = 0,
                    status: str = None, channel: str = None) -> list[dict]:
        """Most recent first."""
        try:
            sql = "SELECT * FROM notices"
            where, args = [], []
            if status:
                where.append("status = ?")
                args.append(status)
            if channel:
                where.append("channel = ?")
                args.append(channel)
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
            args += [int(limit), int(offset)]
            with self._lock, self._conn() as conn:
                return [dict(r) for r in conn.execute(sql, args).fetchall()]
        except Exception as exc:
            log.warning(f"Failed to read notices: {exc}")
            return []

    def count_notices(self) -> dict:
        """Totals by status, for the summary row."""
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(
                    "SELECT status, COUNT(*) n FROM notices GROUP BY status"
                ).fetchall()
            return {r["status"]: r["n"] for r in rows}
        except Exception as exc:
            log.warning(f"Failed to count notices: {exc}")
            return {}

    # ------------------------------------------------------------------
    # validated_models
    # ------------------------------------------------------------------

    def save_validation(self, model: str, result: dict,
                        digest: str = None, ollama_url: str = None) -> bool:
        """
        Store a validation run. status is 'supported', 'failed' or 'forced'.

        ollama_url records which host the verdict was earned against. It is
        read from the result when not passed explicitly, so a caller that
        already ran validate_model does not have to repeat itself.
        """
        import json as _json
        url = normalize_ollama_url(ollama_url or result.get("ollama_url"))
        if not url:
            # A verdict that cannot say which server earned it would be
            # deleted by the next upgrade anyway; refuse it up front.
            log.warning(f"Not saving validation for {model}: no Ollama URL")
            return False
        try:
            status = "supported" if result.get("passed") else "failed"
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO validated_models "
                    "(model, validated_at, status, passed, indexer_count, "
                    " avg_response_ms, model_digest, results_json, "
                    " ollama_url, tok_per_s, gpu_offload_pct, "
                    " max_safe_batch, calibrated) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (model, _now_iso(), status, 1 if result.get("passed") else 0,
                     result.get("indexer_count"), result.get("avg_response_ms"),
                     digest, _json.dumps(result),
                     url, result.get("tok_per_s"),
                     result.get("gpu_offload_pct"),
                     result.get("max_safe_batch"),
                     1 if result.get("calibrated") else 0),
                )
                conn.execute(
                    "INSERT INTO calibration_history "
                    "(model, ollama_url, run_at, passed, results_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (model, url, _now_iso(), 1 if result.get("passed") else 0,
                     _json.dumps(result)))
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to save validation for {model}: {exc}")
            return False

    def mark_model_forced(self, model: str, digest: str = None,
                          ollama_url: str = None) -> bool:
        """
        Record that a model was applied without passing validation.

        Kept distinct from 'failed' so the UI can say "you chose this
        knowingly" rather than "this is broken", and so a later successful
        validation cleanly overwrites it.
        """
        import json as _json
        url = normalize_ollama_url(ollama_url)
        if not url:
            log.warning(f"Not marking {model} forced: no Ollama URL")
            return False
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO validated_models "
                    "(model, validated_at, status, passed, indexer_count, "
                    " avg_response_ms, model_digest, results_json, ollama_url) "
                    "VALUES (?, ?, 'forced', 0, NULL, NULL, ?, ?, ?)",
                    (model, _now_iso(), digest,
                     _json.dumps({"forced": True}), url),
                )
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to mark {model} forced: {exc}")
            return False

    def get_validations(self, ollama_url: str = None) -> list[dict]:
        """Validations on record, most recent first.

        With ollama_url, only that server's: results from other servers are
        kept, and come back when that server is configured again.
        """
        try:
            with self._lock, self._conn() as conn:
                if ollama_url is None:
                    rows = conn.execute(
                        "SELECT * FROM validated_models ORDER BY validated_at DESC"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM validated_models WHERE ollama_url = ? "
                        "ORDER BY validated_at DESC",
                        (normalize_ollama_url(ollama_url) or "",)).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"Failed to read validations: {exc}")
            return []

    def get_calibration_history(self, model: str, ollama_url: str,
                                limit: int = 10) -> list[dict]:
        """Earlier calibrations of this model on this server, newest first."""
        import json as _json
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(
                    "SELECT run_at, passed, results_json FROM calibration_history "
                    "WHERE model = ? AND ollama_url = ? ORDER BY run_at DESC LIMIT ?",
                    (model, normalize_ollama_url(ollama_url) or "", int(limit))).fetchall()
            out = []
            for r in rows:
                try:
                    res = _json.loads(r["results_json"] or "{}")
                except (TypeError, ValueError):
                    res = {}
                out.append({"run_at": r["run_at"], "passed": bool(r["passed"]),
                            "quality_score": res.get("quality_score"),
                            "quality_runs": res.get("quality_runs"),
                            "total_s": res.get("total_s"),
                            "settings": res.get("settings"),
                            "explanation": res.get("explanation")})
            return out
        except Exception as exc:
            log.warning(f"Failed to read calibration history for {model}: {exc}")
            return []

    # --- scoring prompts ------------------------------------------------------
    def list_scoring_prompts(self) -> list[dict]:
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute("SELECT * FROM scoring_prompts ORDER BY number").fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            log.warning(f"Failed to list scoring prompts: {exc}")
            return []

    def get_scoring_prompt(self, prompt_id: int) -> dict | None:
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute("SELECT * FROM scoring_prompts WHERE id = ?",
                                   (int(prompt_id),)).fetchone()
            return dict(row) if row else None
        except Exception:
            return None

    def create_scoring_prompt(self, text: str, name: str = "") -> int | None:
        """Add a prompt as the lowest free number (keeps the list 1, 2, 3)."""
        now = _now_iso()
        try:
            with self._lock, self._conn() as conn:
                used = {r[0] for r in conn.execute("SELECT number FROM scoring_prompts")}
                number = next(n for n in range(1, len(used) + 2) if n not in used)
                cur = conn.execute(
                    "INSERT INTO scoring_prompts (number, name, text, revision, created_at, updated_at) "
                    "VALUES (?, ?, ?, 1, ?, ?)", (number, (name or "").strip()[:60], text, now, now))
                conn.commit()
                return cur.lastrowid
        except Exception as exc:
            log.warning(f"Failed to create scoring prompt: {exc}")
            return None

    def update_scoring_prompt(self, prompt_id: int, text: str, name: str) -> bool:
        """Change a prompt. Renaming alone keeps the revision, so earlier
        test results only go stale when the instructions change."""
        row = self.get_scoring_prompt(prompt_id)
        if not row:
            return False
        rev = row["revision"] + (1 if text != row["text"] else 0)
        try:
            with self._lock, self._conn() as conn:
                conn.execute("UPDATE scoring_prompts SET text = ?, name = ?, revision = ?, updated_at = ? "
                             "WHERE id = ?", (text, (name or "").strip()[:60], rev, _now_iso(), prompt_id))
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to update scoring prompt {prompt_id}: {exc}")
            return False

    def delete_scoring_prompt(self, prompt_id: int) -> None:
        try:
            with self._lock, self._conn() as conn:
                conn.execute("DELETE FROM scoring_prompts WHERE id = ?", (prompt_id,))
                conn.execute("DELETE FROM prompt_tests WHERE prompt_id = ?", (prompt_id,))
                conn.commit()
        except Exception as exc:
            log.warning(f"Failed to delete scoring prompt {prompt_id}: {exc}")

    # --- notification places ---------------------------------------------------
    def set_notify_status(self, target_id: int, ok: bool, problem: str = "") -> None:
        """A send to one place: success stamps last_ok and clears the error;
        a failure keeps last_ok and records why."""
        now = _now_iso()
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO notify_status (target_id, last_ok, last_error, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(target_id) DO UPDATE SET "
                    "last_ok = COALESCE(excluded.last_ok, notify_status.last_ok), "
                    "last_error = excluded.last_error, updated_at = excluded.updated_at",
                    (int(target_id), now if ok else None, None if ok else (problem or "")[:500], now))
                conn.commit()
        except Exception as exc:
            log.warning(f"Failed to save notification status: {exc}")

    def get_notify_status(self) -> dict[int, dict]:
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute("SELECT * FROM notify_status").fetchall()
            return {r["target_id"]: dict(r) for r in rows}
        except Exception as exc:
            log.warning(f"Failed to read notification status: {exc}")
            return {}

    def clear_notify_status(self, target_id: int) -> None:
        try:
            with self._lock, self._conn() as conn:
                conn.execute("DELETE FROM notify_status WHERE target_id = ?", (int(target_id),))
                conn.commit()
        except Exception as exc:
            log.warning(f"Failed to clear notification status: {exc}")

    def save_prompt_test(self, prompt_id: int, prompt_rev: int, model: str, ollama_url: str,
                         score: float | None, complete: bool, detail: str = "") -> None:
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO prompt_tests (prompt_id, prompt_rev, model, ollama_url, run_at, score, "
                    "complete, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (prompt_id, prompt_rev, model, normalize_ollama_url(ollama_url) or "", _now_iso(),
                     score, 1 if complete else 0, (detail or "")[:500]))
                conn.commit()
        except Exception as exc:
            log.warning(f"Failed to save prompt test: {exc}")

    def get_prompt_tests(self, prompt_id: int, ollama_url: str) -> list[dict]:
        """Latest test of each model with this prompt on this server."""
        try:
            with self._lock, self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM prompt_tests WHERE prompt_id = ? AND ollama_url = ? "
                    "ORDER BY run_at DESC", (prompt_id, normalize_ollama_url(ollama_url) or "")).fetchall()
            latest = {}
            for r in rows:
                latest.setdefault(r["model"], dict(r))
            return list(latest.values())
        except Exception as exc:
            log.warning(f"Failed to read prompt tests: {exc}")
            return []

    # --- calibration runs ---------------------------------------------------
    def create_calibration_run(self, ollama_url: str, models: list[str],
                               start_after: str | None = None, kind: str = "all",
                               prompt_id: int | None = None) -> int | None:
        url = normalize_ollama_url(ollama_url)
        if not url or not models:
            return None
        now = _now_iso()
        try:
            with self._lock, self._conn() as conn:
                cur = conn.execute(
                    "INSERT INTO calibration_runs (ollama_url, created_at, start_after, status, kind, "
                    "prompt_id) VALUES (?, ?, ?, 'waiting', ?, ?)",
                    (url, now, start_after or now, kind, prompt_id))
                run_id = cur.lastrowid
                conn.executemany(
                    "INSERT INTO calibration_run_items (run_id, position, model, status) "
                    "VALUES (?, ?, ?, 'queued')",
                    [(run_id, i, m) for i, m in enumerate(models)])
                conn.commit()
            return run_id
        except Exception as exc:
            log.warning(f"Failed to create calibration run: {exc}")
            return None

    def get_calibration_run(self, run_id: int) -> dict | None:
        try:
            with self._lock, self._conn() as conn:
                run = conn.execute("SELECT * FROM calibration_runs WHERE id = ?", (run_id,)).fetchone()
                if not run:
                    return None
                items = conn.execute(
                    "SELECT * FROM calibration_run_items WHERE run_id = ? ORDER BY position",
                    (run_id,)).fetchall()
            out = dict(run)
            out["items"] = [dict(i) for i in items]
            return out
        except Exception as exc:
            log.warning(f"Failed to read calibration run {run_id}: {exc}")
            return None

    def list_calibration_runs(self, statuses=("waiting", "running", "paused")) -> list[dict]:
        try:
            marks = ",".join("?" * len(statuses))
            with self._lock, self._conn() as conn:
                ids = [r[0] for r in conn.execute(
                    f"SELECT id FROM calibration_runs WHERE status IN ({marks}) "
                    "ORDER BY status = 'waiting', start_after, id", tuple(statuses)).fetchall()]
            return [r for r in (self.get_calibration_run(i) for i in ids) if r]
        except Exception as exc:
            log.warning(f"Failed to list calibration runs: {exc}")
            return []

    def last_calibration_run(self) -> dict | None:
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute("SELECT id FROM calibration_runs ORDER BY id DESC LIMIT 1").fetchone()
            return self.get_calibration_run(row[0]) if row else None
        except Exception:
            return None

    def set_calibration_run(self, run_id: int, status: str, note: str | None = None) -> None:
        finished = _now_iso() if status in ("done", "cancelled") else None
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "UPDATE calibration_runs SET status = ?, note = COALESCE(?, note), "
                    "finished_at = COALESCE(?, finished_at) WHERE id = ?",
                    (status, note, finished, run_id))
                if status == "cancelled":
                    conn.execute("UPDATE calibration_run_items SET status = 'cancelled' "
                                 "WHERE run_id = ? AND status IN ('queued', 'running')", (run_id,))
                conn.commit()
        except Exception as exc:
            log.warning(f"Failed to update calibration run {run_id}: {exc}")

    def postpone_calibration_run(self, run_id: int, start_after: str, note: str) -> None:
        """Back to waiting: what was running or queued is done at `start_after`."""
        with self._lock, self._conn() as conn:
            conn.execute("UPDATE calibration_runs SET status = 'waiting', start_after = ?, note = ? "
                         "WHERE id = ?", (start_after, note, run_id))
            conn.execute("UPDATE calibration_run_items SET status = 'queued' "
                         "WHERE run_id = ? AND status = 'running'", (run_id,))
            conn.commit()

    def set_calibration_item(self, run_id: int, position: int, status: str,
                             score: float | None = None, note: str | None = None) -> None:
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "UPDATE calibration_run_items SET status = ?, score = COALESCE(?, score), "
                    "note = COALESCE(?, note) WHERE run_id = ? AND position = ?",
                    (status, score, note, run_id, position))
                conn.commit()
        except Exception as exc:
            log.warning(f"Failed to update calibration item: {exc}")

    def recover_calibration_runs(self) -> int:
        """After a restart: a run that was mid-way goes back to waiting, and
        the model it was on starts again. Returns how many were recovered."""
        try:
            with self._lock, self._conn() as conn:
                n = conn.execute("UPDATE calibration_runs SET status = 'waiting', "
                                 "note = 'Restarted after Inspectarr restarted' "
                                 "WHERE status = 'running'").rowcount
                conn.execute("UPDATE calibration_run_items SET status = 'queued' "
                             "WHERE status = 'running'")
                conn.commit()
            return n
        except Exception as exc:
            log.warning(f"Failed to recover calibration runs: {exc}")
            return 0

    def delete_validation(self, model: str, ollama_url: str) -> bool:
        """
        Remove a stored validation record.

        Needed because a 'forced' or 'failed' row could otherwise only be
        replaced by a successful re-validation, never cleared -- leaving a
        misleading badge on a model with no way to retract it except SQL.
        """
        try:
            with self._lock, self._conn() as conn:
                conn.execute("DELETE FROM validated_models "
                             "WHERE model = ? AND ollama_url = ?",
                             (model, normalize_ollama_url(ollama_url) or ""))
                conn.commit()
            return True
        except Exception as exc:
            log.warning(f"Failed to delete validation for {model}: {exc}")
            return False

    def get_validation(self, model: str, ollama_url: str) -> dict | None:
        """This model's verdict on this server, or None if it has none here."""
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM validated_models WHERE model = ? AND ollama_url = ?",
                    (model, normalize_ollama_url(ollama_url) or "")).fetchone()
            return dict(row) if row else None
        except Exception as exc:
            log.warning(f"Failed to read validation for {model}: {exc}")
            return None

    # Columns of validated_models, in table order, shared by the rebuild.
    _VALIDATION_COLS = ("model", "ollama_url", "validated_at", "status", "passed",
                        "indexer_count", "avg_response_ms", "model_digest",
                        "results_json", "tok_per_s", "gpu_offload_pct",
                        "max_safe_batch", "calibrated")

    def _migrate_validations_per_server(self):
        """
        Key validated_models by (model, server) instead of by model alone.

        A verdict describes a model ON A SERVER: the same model can pass on a
        GPU host and fail on a CPU one. Keyed by model alone, validating on one
        server overwrote that model's result from every other, so switching
        servers lost history and the UI showed other servers' verdicts.

        Rows with no recorded server (written before servers were tracked)
        cannot be attributed to any server and are deleted, by the owner's
        decision. The pre-upgrade database backup still holds them.

        Runs once: skipped when the primary key already includes ollama_url.
        One explicit transaction, so a failure leaves the old table intact.
        """
        with self._lock, self._conn() as conn:
            info = conn.execute("PRAGMA table_info(validated_models)").fetchall()
            if not info:
                return
            pk = [r["name"] for r in sorted(info, key=lambda r: r["pk"]) if r["pk"]]
            if "ollama_url" in pk:
                return
            have = {r["name"] for r in info}
            cols = [c for c in self._VALIDATION_COLS if c in have]
            col_list = ", ".join(cols)
            try:
                if conn.in_transaction:
                    conn.commit()
                conn.execute("BEGIN")
                total = conn.execute("SELECT COUNT(*) FROM validated_models").fetchone()[0]
                conn.execute("DROP TABLE IF EXISTS validated_models_rebuild")
                conn.execute(_REBUILD_DDL)
                conn.execute(
                    f"INSERT OR REPLACE INTO validated_models_rebuild ({col_list}) "
                    f"SELECT {col_list} FROM validated_models "
                    f"WHERE ollama_url IS NOT NULL AND trim(ollama_url) != ''")
                kept = conn.execute(
                    "SELECT COUNT(*) FROM validated_models_rebuild").fetchone()[0]
                conn.execute("DROP TABLE validated_models")
                conn.execute("ALTER TABLE validated_models_rebuild RENAME TO validated_models")
                conn.commit()
                log.info(f"validated_models now keyed per server: kept {kept} of "
                         f"{total} record(s); removed {total - kept} with no "
                         f"recorded server")
            except Exception as exc:
                conn.rollback()
                log.warning(f"validated_models per-server migration failed; "
                            f"left unchanged: {exc}")

    def ping(self) -> bool:
        """
        Cheap liveness check on the SQLite connection.

        Runs a trivial query under the same lock every other operation uses,
        so it proves the shared connection is genuinely usable rather than
        merely non-None. Returns False instead of raising -- callers are
        health probes that must never themselves be a source of errors.
        """
        try:
            with self._lock:
                self._db.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def __del__(self):
        self.close()

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    def _ensure_dirs(self):
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.log_path).parent.mkdir(parents=True, exist_ok=True)

    def _conn(self) -> sqlite3.Connection:
        """Return the persistent shared connection."""
        return self._db

    def _init_db(self):
        with self._lock, self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS processed_hashes (
                    hash         TEXT PRIMARY KEY,
                    torrent_name TEXT,
                    category     TEXT,
                    rule_name    TEXT,
                    action       TEXT,
                    actioned_at  TEXT,
                    arr_success  INTEGER,
                    qbit_success INTEGER
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS retry_queue (
                    hash           TEXT PRIMARY KEY,
                    torrent_name   TEXT,
                    category       TEXT,
                    rule_name      TEXT,
                    attempt_count  INTEGER DEFAULT 0,
                    last_attempt   TEXT,
                    next_attempt   TEXT,
                    failure_reason TEXT,
                    resolved       INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS run_history (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    scan_start       TEXT,
                    scan_end         TEXT,
                    duration_seconds REAL,
                    torrents_checked INTEGER,
                    flagged          INTEGER,
                    actioned         INTEGER,
                    error            TEXT,
                    last_flagged     TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS error_state (
                    context    TEXT PRIMARY KEY,
                    last_error TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS indexer_stats (
                    indexer_id       INTEGER PRIMARY KEY,
                    indexer_name     TEXT,
                    malicious_hits   INTEGER DEFAULT 0,
                    last_reorder     TEXT,
                    ignored          INTEGER DEFAULT 0,
                    pinned_position  INTEGER,
                    last_scored      TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS seen_torrents (
                    hash         TEXT PRIMARY KEY,
                    indexer_id   INTEGER,
                    indexer_name TEXT,
                    first_seen   TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS app_state (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS score_history (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    indexer_id   INTEGER NOT NULL,
                    health_score REAL NOT NULL,
                    scored_at    TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_score_history_indexer
                ON score_history (indexer_id, scored_at DESC)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS llm_cache (
                    content_hash TEXT PRIMARY KEY,
                    response_json TEXT NOT NULL,
                    scored_at TEXT NOT NULL
                )
            """)
            # inspections -- one durable record per FLAGGED release.
            #
            # Deliberately not one row per torrent per scan: at a 15-minute
            # poll that writes thousands of "still clean, unchanged" rows a
            # day. seen_torrents already handles first-sight dedup and
            # processed_hashes already records terminal outcomes, so nothing
            # is lost by recording only findings.
            #
            # Columns for ROADMAP items 24/25/26/27 exist here from the start
            # and stay NULL until those land. Adding a nullable column later
            # is an ALTER TABLE; reshaping a populated one is a migration.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS inspections (
                    inspection_id  TEXT PRIMARY KEY,
                    scan_id        TEXT,
                    torrent_hash   TEXT NOT NULL,
                    torrent_name   TEXT,
                    category       TEXT,
                    rule_name      TEXT,
                    arr_app        TEXT,
                    indexer        TEXT,
                    file_count     INTEGER,
                    total_size     INTEGER,
                    flagged        INTEGER NOT NULL DEFAULT 1,
                    action         TEXT,
                    action_detail  TEXT,
                    arr_success    INTEGER,
                    client_success INTEGER,
                    risk_score     INTEGER,
                    risk_level     TEXT,
                    decision       TEXT,
                    operating_mode TEXT,
                    replacement_id TEXT,
                    outcome        TEXT,
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT
                )
            """)
            # inspection_reasons -- one row per signal that fired.
            # Normalized rather than a JSON blob because item 24 assigns
            # severity PER SIGNAL, and indexer-level questions ("how often
            # does this indexer trip bad_extension?") are cheap SQL over rows
            # and awkward over JSON.
            # validated_models -- proof that a model can do the scoring job.
            # indexer_count records what it was proven against: "passes" is
            # only meaningful relative to the prompt size it handled.
            # quarantine -- torrents held for review instead of deleted.
            #
            # Keyed on hash, not an id, because a torrent can only be in
            # quarantine once: re-quarantining the same hash should update the
            # existing hold rather than create a second one the user has to
            # resolve twice.
            #
            # paused_ok records whether the pause actually succeeded. If the
            # client refused, the torrent is still downloading and the UI must
            # say so rather than implying it is safely held.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS quarantine (
                    hash           TEXT PRIMARY KEY,
                    inspection_id  TEXT,
                    torrent_name   TEXT,
                    category       TEXT,
                    rule_name      TEXT,
                    arr_app        TEXT,
                    risk_level     TEXT,
                    risk_score     INTEGER,
                    bad_files      TEXT,
                    quarantined_at TEXT NOT NULL,
                    expires_at     TEXT,
                    status         TEXT NOT NULL DEFAULT 'held',
                    resolution     TEXT,
                    resolved_at    TEXT,
                    paused_ok      INTEGER
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_quarantine_status
                ON quarantine (status, quarantined_at DESC)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS validated_models (
                    model           TEXT NOT NULL,
                    ollama_url      TEXT NOT NULL,
                    validated_at    TEXT NOT NULL,
                    status          TEXT NOT NULL,
                    passed          INTEGER NOT NULL DEFAULT 0,
                    indexer_count   INTEGER,
                    avg_response_ms INTEGER,
                    model_digest    TEXT,
                    results_json    TEXT,
                    tok_per_s       REAL,
                    gpu_offload_pct INTEGER,
                    max_safe_batch  INTEGER,
                    calibrated      INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (model, ollama_url)
                )
            """)
            # Every calibration ever run, so Results can show how a model did
            # before (validated_models keeps only the latest per server).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS calibration_history (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    model         TEXT NOT NULL,
                    ollama_url    TEXT NOT NULL,
                    run_at        TEXT NOT NULL,
                    passed        INTEGER NOT NULL DEFAULT 0,
                    results_json  TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_calhist_model
                ON calibration_history (ollama_url, model, run_at DESC)
            """)
            # Calibration runs (Test all, overnight, one model): a list of
            # models to calibrate one after another. Kept in the database so
            # a run carries on after a restart (core/calibration_runs.py).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS calibration_runs (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    ollama_url   TEXT NOT NULL,
                    created_at   TEXT NOT NULL,
                    start_after  TEXT NOT NULL,
                    status       TEXT NOT NULL,      -- waiting|running|paused|done|cancelled
                    kind         TEXT NOT NULL,      -- one|all|new
                    note         TEXT,
                    finished_at  TEXT
                )
            """)
            # Scoring instructions people wrote (core/scoring_prompts.py).
            # The Default is built in and never stored.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS scoring_prompts (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    number      INTEGER NOT NULL,
                    name        TEXT,
                    text        TEXT NOT NULL,
                    revision    INTEGER NOT NULL DEFAULT 1,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                )
            """)
            # "Test this prompt" results: kept per prompt revision, shown only
            # on that prompt's screen (never in the model ranking).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS prompt_tests (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_id   INTEGER NOT NULL,
                    prompt_rev  INTEGER NOT NULL,
                    model       TEXT NOT NULL,
                    ollama_url  TEXT NOT NULL,
                    run_at      TEXT NOT NULL,
                    score       REAL,
                    complete    INTEGER NOT NULL DEFAULT 0,
                    detail      TEXT
                )
            """)
            # Per place to send to (notifications.apprise.targets[].id): when a
            # message last got through and, if the last try failed, why.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notify_status (
                    target_id   INTEGER PRIMARY KEY,
                    last_ok     TEXT,
                    last_error  TEXT,
                    updated_at  TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS calibration_run_items (
                    run_id   INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    model    TEXT NOT NULL,
                    status   TEXT NOT NULL,          -- queued|running|done|failed|cancelled
                    score    REAL,
                    note     TEXT,
                    PRIMARY KEY (run_id, position)
                )
            """)
            # replacements -- did the thing we rejected get replaced, and
            # was the replacement any good? (ROADMAP item 27)
            #
            # One row per REJECTION, created the moment we remediate, not
            # when a replacement appears. A row with replacement_hash NULL
            # is an open question ("we rejected this, nothing has arrived
            # yet"), which is itself the answer worth reporting: an indexer
            # whose bad releases are never replaced is a different problem
            # from one whose replacements are fine.
            #
            # status:  pending   -- watching, nothing grabbed yet
            #          grabbed   -- a replacement was grabbed, outcome unknown
            #          imported  -- the replacement completed and was imported
            #          rejected  -- the replacement was itself flagged by us
            #          abandoned -- watch window expired with no replacement
            conn.execute("""
                CREATE TABLE IF NOT EXISTS replacements (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    inspection_id       TEXT,
                    original_hash       TEXT NOT NULL,
                    original_name       TEXT,
                    original_indexer    TEXT,
                    arr_app             TEXT,
                    media_id            INTEGER,
                    media_field         TEXT,
                    rejected_at         TEXT NOT NULL,
                    replacement_hash    TEXT,
                    replacement_name    TEXT,
                    replacement_indexer TEXT,
                    grabbed_at          TEXT,
                    status              TEXT NOT NULL DEFAULT 'pending',
                    outcome_detail      TEXT,
                    last_checked        TEXT,
                    check_count         INTEGER NOT NULL DEFAULT 0,
                    resolved_at         TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_repl_status
                ON replacements (status, rejected_at DESC)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_repl_orig
                ON replacements (original_hash)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_repl_replacement
                ON replacements (replacement_hash)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS inspection_reasons (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    inspection_id TEXT NOT NULL,
                    signal        TEXT NOT NULL,
                    detail        TEXT,
                    file_path     TEXT,
                    file_size     INTEGER,
                    severity      TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_insp_hash
                ON inspections (torrent_hash, created_at DESC)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_insp_created
                ON inspections (created_at DESC)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_insp_scan
                ON inspections (scan_id)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_reason_insp
                ON inspection_reasons (inspection_id)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS auto_manage_state (
                    indexer_id          INTEGER PRIMARY KEY,
                    consecutive_low     INTEGER DEFAULT 0,
                    disabled_at         TEXT,
                    disabled_by_auto    INTEGER DEFAULT 0
                )
            """)
            # notices -- every notification we tried to send, and every
            # system-level event worth telling somebody about.
            #
            # Apprise is fire-and-forget: once a push leaves, there is no
            # record that it happened, no record of one that FAILED to send,
            # and no record of one suppressed because notifications were off.
            # "Did I get told about that?" was unanswerable.
            #
            # status is the honest part. A row is not proof of delivery --
            # only that Apprise accepted it -- but 'failed' and 'suppressed'
            # are exactly the states that used to vanish.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notices (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    channel    TEXT NOT NULL,
                    event      TEXT,
                    title      TEXT,
                    body       TEXT,
                    status     TEXT NOT NULL,
                    detail     TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_notices_created
                ON notices (created_at DESC)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS llm_scoring_log (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    scored_at           TEXT NOT NULL,
                    indexer_id          INTEGER NOT NULL,
                    indexer_name        TEXT NOT NULL,
                    deterministic_score REAL,
                    ai_score            REAL NOT NULL,
                    ai_reasoning        TEXT NOT NULL DEFAULT '',
                    model_used          TEXT NOT NULL DEFAULT '',
                    cache_hit           INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_llm_log_scored
                ON llm_scoring_log (scored_at DESC)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_llm_log_indexer
                ON llm_scoring_log (indexer_id, scored_at DESC)
            """)
            # events -- the event log (System -> Events), one row per event.
            # `data` is the whole event as written (JSON), so every field a
            # caller logs survives; timestamp, level and event are copied out
            # for filtering and pruning.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp  TEXT NOT NULL,
                    level      TEXT NOT NULL DEFAULT 'INFO',
                    event      TEXT NOT NULL DEFAULT '',
                    data       TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_blocklists (
                    hash         TEXT PRIMARY KEY,
                    torrent_name TEXT,
                    arr_app      TEXT NOT NULL,
                    attempts     INTEGER NOT NULL,
                    created_at   TEXT NOT NULL,
                    next_attempt TEXT NOT NULL,
                    last_error   TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_time ON events (timestamp)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_level ON events (level, id)")
            conn.commit()
        # Migrate indexer_stats to add total_grabs if not present
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "ALTER TABLE indexer_stats ADD COLUMN total_grabs INTEGER DEFAULT 0"
                )
                conn.commit()
        except sqlite3.OperationalError as exc:
            # BUG-16: only "duplicate column" is expected — anything else is a
            # real migration failure and must not be silently swallowed.
            if "duplicate column" not in str(exc).lower():
                log.warning(f"indexer_stats migration failed (total_grabs): {exc}")
        # Migrate indexer_stats to add cached score columns
        for col, default in [
            ("health_score REAL", "NULL"),
            ("ai_scored INTEGER", "0"),
            ("ai_reasoning TEXT", "''"),
        ]:
            try:
                with self._lock, self._conn() as conn:
                    conn.execute(
                        f"ALTER TABLE indexer_stats ADD COLUMN {col} DEFAULT {default}"
                    )
                    conn.commit()
            except sqlite3.OperationalError as exc:
                # BUG-16: see above — log real failures, ignore duplicates.
                if "duplicate column" not in str(exc).lower():
                    log.warning(f"indexer_stats migration failed ({col}): {exc}")

        # Clear bogus model_digest values written before the digest source
        # was fixed. The old helper read `digest` from /api/show -- a key that
        # response does not have -- and fell through to guesses like
        # model_info["general.file_type"] (an int) or details.parent_model.
        # Those stored values ("15", "4", "muse-glimmer") can never match a
        # real digest, so every model would report "changed since validation"
        # forever. A real Ollama digest is 64 hex characters; anything else is
        # not a digest, and NULL correctly reads as "recorded before digests
        # were tracked".
        try:
            with self._lock, self._conn() as conn:
                cur = conn.execute(
                    "UPDATE validated_models SET model_digest = NULL "
                    "WHERE model_digest IS NOT NULL "
                    "AND (length(model_digest) != 64 "
                    "     OR lower(model_digest) GLOB '*[^0-9a-f]*')"
                )
                if cur.rowcount:
                    log.info(f"Cleared {cur.rowcount} bogus model_digest "
                             f"value(s) from validated_models")
                conn.commit()
        except sqlite3.OperationalError as exc:
            # Table may not exist yet on a fresh database -- harmless.
            log.debug(f"model_digest cleanup skipped: {exc}")

        # Migrate validated_models to record WHERE a verdict was earned.
        #
        # A verdict is about a (host, model) pair, not a model. The same
        # phi4:latest scores 39/39 on a GPU host and can drop indexers on a
        # CPU one, and moving prowlarr.ollama.url silently carried every
        # stored verdict across to hardware it was never measured on. That
        # is exactly what happened when this deployment moved from .125 to
        # .97: 33 records, none of which knew which host they described.
        #
        # tok_per_s and gpu_offload_pct come with it because they are what
        # makes a stale calibration DETECTABLE later: if measured throughput
        # has drifted from the recorded value, the hardware changed under us
        # (a GPU coming online, a busier host) and the verdict wants re-running
        # even though host and model both still match.
        #
        # Pre-migration rows get NULL, which reads as "recorded before hosts
        # were tracked" -- the same treatment NULL model_digest already gets,
        # and deliberately NOT as "wrong host". Treating unknown as mismatched
        # would invalidate every existing record on upgrade.
        for _col in ("ollama_url TEXT", "tok_per_s REAL",
                     "gpu_offload_pct INTEGER", "max_safe_batch INTEGER",
                     "calibrated INTEGER NOT NULL DEFAULT 0"):
            try:
                with self._lock, self._conn() as conn:
                    conn.execute(
                        f"ALTER TABLE validated_models ADD COLUMN {_col}")
                    conn.commit()
            except sqlite3.OperationalError as exc:
                # BUG-16: only "duplicate column" is expected here.
                if "duplicate column" not in str(exc).lower():
                    log.warning(
                        f"validated_models migration failed ({_col}): {exc}")

        self._migrate_validations_per_server()

        # A calibration run can be a prompt test: which prompt it tests.
        try:
            with self._lock, self._conn() as conn:
                conn.execute("ALTER TABLE calibration_runs ADD COLUMN prompt_id INTEGER")
                conn.commit()
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                log.warning(f"calibration_runs migration failed (prompt_id): {exc}")

        # Migrate llm_cache to record which model produced each entry.
        # Pre-migration rows get NULL: their model is genuinely unknown, and
        # the new cache key means they can never be hit again anyway.
        try:
            with self._lock, self._conn() as conn:
                conn.execute("ALTER TABLE llm_cache ADD COLUMN model TEXT")
                conn.commit()
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                log.warning(f"llm_cache migration failed (model): {exc}")


    # ------------------------------------------------------------------
    # processed_hashes
    # ------------------------------------------------------------------

    def record_action(
        self, hash: str, torrent_name: str, category: str,
        rule_name: str, action: str, arr_success: bool, qbit_success: bool
    ):
        with self._lock, self._conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO processed_hashes
                    (hash, torrent_name, category, rule_name, action,
                     actioned_at, arr_success, qbit_success)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (hash, torrent_name, category, rule_name, action,
                  _now_iso(), int(arr_success), int(qbit_success)))
            conn.commit()

    # ------------------------------------------------------------------
    # retry_queue
    # ------------------------------------------------------------------

    def queue_retry(
        self, hash: str, torrent_name: str, category: str,
        rule_name: str, failure_reason: str, interval_seconds: int
    ) -> int:
        """Upsert a retry entry. Returns the new attempt_count."""
        with self._lock, self._conn() as conn:
            existing = conn.execute(
                "SELECT attempt_count FROM retry_queue WHERE hash = ?", (hash,)
            ).fetchone()
            count = (existing["attempt_count"] + 1) if existing else 1
            now = _now_dt()
            next_dt = (now + timedelta(seconds=interval_seconds)).isoformat()
            conn.execute("""
                INSERT OR REPLACE INTO retry_queue
                    (hash, torrent_name, category, rule_name, attempt_count,
                     last_attempt, next_attempt, failure_reason, resolved)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """, (hash, torrent_name, category, rule_name, count,
                  now.isoformat(), next_dt, failure_reason))
            conn.commit()
        return count

    def get_due_retries(self, max_attempts: int) -> list[dict]:
        """
        Return retry entries that are due and NOT yet exhausted.
        Exhausted entries (attempt_count >= max_attempts) are excluded so we
        stop hammering them — they remain in the table as a permanent record.
        """
        with self._lock, self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM retry_queue
                WHERE resolved = 0
                  AND next_attempt <= ?
                  AND attempt_count < ?
            """, (_now_iso(), max_attempts)).fetchall()
        return [dict(r) for r in rows]

    def get_all_unresolved_retries(self) -> list[dict]:
        """
        Return ALL unresolved retries regardless of timing or attempt count.
        Used by --retry-now to force-flush everything including exhausted entries.
        """
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM retry_queue WHERE resolved = 0"
            ).fetchall()
        return [dict(r) for r in rows]

    def has_active_retry(self, hash: str) -> bool:
        """
        True if an unresolved retry entry exists for this hash (pending OR
        exhausted). Used so the normal scan skips it and lets the retry queue
        own the timing — preventing reprocessing on every poll cycle.
        """
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM retry_queue WHERE hash = ? AND resolved = 0",
                (hash,)
            ).fetchone()
        return row is not None

    def get_retry_count(self, hash: str) -> int:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT attempt_count FROM retry_queue WHERE hash = ?", (hash,)
            ).fetchone()
        return row["attempt_count"] if row else 0

    def resolve_retry(self, hash: str):
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE retry_queue SET resolved = 1 WHERE hash = ?", (hash,)
            )
            conn.commit()


    # ------------------------------------------------------------------
    # run_history
    # ------------------------------------------------------------------

    def save_run(self, result: dict):
        """Persist a scan result. Keeps the latest 50 rows."""
        lf = result.get("last_flagged")
        with self._lock, self._conn() as conn:
            conn.execute("""
                INSERT INTO run_history
                    (scan_start, scan_end, duration_seconds,
                     torrents_checked, flagged, actioned, error, last_flagged)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                result.get("scan_start"),
                result.get("scan_end"),
                result.get("duration_seconds"),
                result.get("torrents_checked"),
                result.get("flagged"),
                result.get("actioned"),
                result.get("error"),
                json.dumps(lf) if lf else None,
            ))
            # Trim to latest 50
            conn.execute("""
                DELETE FROM run_history
                WHERE id NOT IN (
                    SELECT id FROM run_history ORDER BY id DESC LIMIT 50
                )
            """)
            conn.commit()

    def get_run_totals(self, since_iso: str) -> dict:
        """Every scan since `since_iso`, added up (for the summary)."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS scans, COALESCE(SUM(torrents_checked), 0) AS checked, "
                "COALESCE(SUM(flagged), 0) AS flagged, COALESCE(SUM(actioned), 0) AS actioned, "
                "COALESCE(SUM(error IS NOT NULL AND error != ''), 0) AS errors "
                "FROM run_history WHERE scan_start >= ?", (since_iso,)).fetchone()
        return dict(row)

    def get_recent_runs(self, limit: int = 10) -> list[dict]:
        """Return the most recent scan results, newest first."""
        with self._lock, self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM run_history ORDER BY id DESC LIMIT ?
            """, (limit,)).fetchall()
        results = []
        for row in rows:
            entry = dict(row)
            if entry.get("last_flagged"):
                try:
                    entry["last_flagged"] = json.loads(entry["last_flagged"])
                except (json.JSONDecodeError, TypeError):
                    entry["last_flagged"] = None
            results.append(entry)
        return results

    def get_total_stats(self) -> dict:
        """Return lifetime totals from processed_hashes (canonical record)."""
        with self._lock, self._conn() as conn:
            row = conn.execute("""
                SELECT COUNT(*) AS total FROM processed_hashes
            """).fetchone()
        total = row["total"] if row else 0
        return {"total_flagged": total, "total_actioned": total}

    def get_last_flagged_torrent(self) -> dict | None:
        """Return the most recently flagged torrent from processed_hashes."""
        with self._lock, self._conn() as conn:
            row = conn.execute("""
                SELECT torrent_name, rule_name, actioned_at
                FROM processed_hashes
                ORDER BY actioned_at DESC LIMIT 1
            """).fetchone()
        if not row:
            return None
        return {
            "torrent_name": row["torrent_name"],
            "rule":         row["rule_name"],
            "timestamp":    row["actioned_at"],
        }

    def get_flagged_history(self, limit: int = 50) -> list[dict]:
        """Return the most recent flagged torrents from processed_hashes."""
        with self._lock, self._conn() as conn:
            rows = conn.execute("""
                SELECT torrent_name, rule_name, actioned_at
                FROM processed_hashes
                ORDER BY actioned_at DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get_last_detection(self) -> dict | None:
        """
        Return the last_flagged dict from the most recent scan that had
        a flagged torrent, regardless of how many clean scans have run since.
        Returns None if no flagged run exists.
        """
        with self._lock, self._conn() as conn:
            row = conn.execute("""
                SELECT last_flagged FROM run_history
                WHERE flagged > 0 AND last_flagged IS NOT NULL
                ORDER BY id DESC LIMIT 1
            """).fetchone()
        if not row or not row["last_flagged"]:
            return None
        try:
            return json.loads(row["last_flagged"])
        except (json.JSONDecodeError, TypeError):
            return None

    # ------------------------------------------------------------------
    # error_state — dedup repeated identical error notifications
    # ------------------------------------------------------------------

    def get_error_state(self, context: str) -> Optional[str]:
        """Return the last recorded error for this context, or None."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT last_error FROM error_state WHERE context = ?", (context,)
            ).fetchone()
        return row["last_error"] if row else None

    def set_error_state(self, context: str, error: Optional[str]):
        """
        Record the current error for this context.
        Pass error=None to clear (e.g. when the operation succeeds again).
        """
        with self._lock, self._conn() as conn:
            if error is None:
                conn.execute(
                    "DELETE FROM error_state WHERE context = ?", (context,)
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO error_state (context, last_error) VALUES (?, ?)",
                    (context, error),
                )
            conn.commit()

    # ------------------------------------------------------------------
    # indexer_stats — Prowlarr indexer health tracking
    # ------------------------------------------------------------------

    def get_all_indexer_stats(self) -> list[dict]:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT * FROM indexer_stats").fetchall()
        return [dict(r) for r in rows]

    def _upsert_indexer(self, conn, indexer_id: int, indexer_name: str):
        """Ensure a row exists for this indexer; update name if it changed."""
        conn.execute(
            "INSERT OR IGNORE INTO indexer_stats (indexer_id, indexer_name) VALUES (?, ?)",
            (indexer_id, indexer_name),
        )
        conn.execute(
            "UPDATE indexer_stats SET indexer_name = ? WHERE indexer_id = ?",
            (indexer_name, indexer_id),
        )

    def increment_malicious_hit(self, indexer_id: int, indexer_name: str) -> int:
        """Increment malicious_hits for this indexer. Returns the new count."""
        with self._lock, self._conn() as conn:
            self._upsert_indexer(conn, indexer_id, indexer_name)
            conn.execute(
                "UPDATE indexer_stats SET malicious_hits = malicious_hits + 1 WHERE indexer_id = ?",
                (indexer_id,),
            )
            row = conn.execute(
                "SELECT malicious_hits FROM indexer_stats WHERE indexer_id = ?",
                (indexer_id,),
            ).fetchone()
            conn.commit()
        return row["malicious_hits"] if row else 1

    def set_indexer_ignored(
        self,
        indexer_id: int,
        indexer_name: str,
        ignored: bool,
        pinned_position: int | None = None,
    ):
        """Set or clear the ignore/pin state for an indexer."""
        with self._lock, self._conn() as conn:
            self._upsert_indexer(conn, indexer_id, indexer_name)
            conn.execute(
                "UPDATE indexer_stats SET ignored = ?, pinned_position = ? WHERE indexer_id = ?",
                (int(ignored), pinned_position, indexer_id),
            )
            conn.commit()

    def update_last_reorder(self, indexer_id: int):
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE indexer_stats SET last_reorder = ? WHERE indexer_id = ?",
                (_now_iso(), indexer_id),
            )
            conn.commit()

    def update_last_scored(self, indexer_id: int):
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE indexer_stats SET last_scored = ? WHERE indexer_id = ?",
                (_now_iso(), indexer_id),
            )
            conn.commit()

    def save_cached_score(
        self,
        indexer_id: int,
        indexer_name: str,
        health_score: float | None,
        ai_scored: bool = False,
        ai_reasoning: str = "",
    ):
        """Persist a health score so reorder can use it without rescoring."""
        with self._lock, self._conn() as conn:
            self._upsert_indexer(conn, indexer_id, indexer_name)
            conn.execute(
                """UPDATE indexer_stats
                   SET health_score = ?, ai_scored = ?, ai_reasoning = ?, last_scored = ?
                   WHERE indexer_id = ?""",
                (health_score, int(ai_scored), ai_reasoning, _now_iso(), indexer_id),
            )
            conn.commit()

    def get_cached_scores(self) -> dict[int, dict]:
        """Return {indexer_id: {health_score, ai_scored, ai_reasoning}} for all scored indexers."""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT indexer_id, health_score, ai_scored, ai_reasoning FROM indexer_stats WHERE health_score IS NOT NULL"
            ).fetchall()
        return {
            r["indexer_id"]: {
                "health_score": r["health_score"],
                "ai_scored": bool(r["ai_scored"]),
                "ai_reasoning": r["ai_reasoning"] or "",
            }
            for r in rows
        }

    def reset_indexer_stats(self, indexer_id: int):
        """
        Reset grab count, malicious hits, and cached health scores for a
        single indexer. Leaves the row in place (preserving ignored/pinned
        state) so the indexer re-enters scoring with a clean slate.
        """
        with self._lock, self._conn() as conn:
            conn.execute(
                """UPDATE indexer_stats
                   SET malicious_hits = 0,
                       total_grabs = 0,
                       health_score = NULL,
                       ai_scored = 0,
                       ai_reasoning = '',
                       last_scored = NULL
                   WHERE indexer_id = ?""",
                (indexer_id,),
            )
            conn.commit()

    def record_score_history(self, indexer_id: int, health_score: float):
        """Append a score snapshot for trend analysis. Keeps last 30 per indexer."""
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO score_history (indexer_id, health_score, scored_at) VALUES (?, ?, ?)",
                (indexer_id, health_score, _now_iso()),
            )
            # Trim to latest 30 per indexer
            conn.execute("""
                DELETE FROM score_history
                WHERE indexer_id = ? AND id NOT IN (
                    SELECT id FROM score_history
                    WHERE indexer_id = ? ORDER BY id DESC LIMIT 30
                )
            """, (indexer_id, indexer_id))
            conn.commit()

    def get_score_trend(self, indexer_id: int, window: int = 5) -> float | None:
        """
        Return a trend factor based on the last `window` score snapshots.
        Positive = improving, negative = declining, None = not enough data.
        Value is the slope of a simple linear regression, scaled to ±10 max.
        """
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT health_score FROM score_history WHERE indexer_id = ? ORDER BY id DESC LIMIT ?",
                (indexer_id, window),
            ).fetchall()
        if len(rows) < 3:
            return None
        scores = [r["health_score"] for r in reversed(rows)]  # oldest first
        n = len(scores)
        x_mean = (n - 1) / 2.0
        y_mean = sum(scores) / n
        num = sum((i - x_mean) * (s - y_mean) for i, s in enumerate(scores))
        den = sum((i - x_mean) ** 2 for i in range(n))
        if den == 0:
            return 0.0
        slope = num / den
        # Clamp to ±10 so trend never dominates the score
        return round(max(-10.0, min(10.0, slope)), 2)

    def get_previous_scores(self) -> dict[int, dict]:
        """Per indexer: its latest recorded score and the last one that was
        different from it (with when), for the up/down arrows on the page.
        Scores are recorded every scan, mostly unchanged, so "the one before"
        would nearly always equal the current one."""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT indexer_id, health_score, scored_at FROM score_history "
                "ORDER BY indexer_id, id DESC").fetchall()
        out: dict[int, dict] = {}
        for r in rows:
            iid = r["indexer_id"]
            entry = out.setdefault(iid, {"latest": r["health_score"], "previous": None, "previous_at": None})
            if entry["previous"] is None and abs(r["health_score"] - entry["latest"]) >= 0.05:
                entry["previous"], entry["previous_at"] = r["health_score"], r["scored_at"]
        return out

    def get_score_history_all(self, limit: int = 30) -> list[dict]:
        """Return the last `limit` score snapshots per indexer, for charting."""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """SELECT sh.indexer_id, ist.indexer_name, sh.health_score, sh.scored_at
                   FROM score_history sh
                   JOIN indexer_stats ist ON ist.indexer_id = sh.indexer_id
                   ORDER BY sh.scored_at ASC""",
            ).fetchall()
        return [dict(r) for r in rows]

    def increment_total_grabs(self, indexer_id: int, indexer_name: str) -> int:
        """Increment total_grabs for this indexer. Returns the new count."""
        with self._lock, self._conn() as conn:
            self._upsert_indexer(conn, indexer_id, indexer_name)
            conn.execute(
                "UPDATE indexer_stats SET total_grabs = total_grabs + 1 WHERE indexer_id = ?",
                (indexer_id,),
            )
            row = conn.execute(
                "SELECT total_grabs FROM indexer_stats WHERE indexer_id = ?",
                (indexer_id,),
            ).fetchone()
            conn.commit()
        return row["total_grabs"] if row else 1

    # ------------------------------------------------------------------
    # seen_torrents — per-torrent indexer attribution (dedup grab counts)
    # ------------------------------------------------------------------

    def get_torrent_seen(self, hash: str) -> dict | None:
        """Return the seen_torrents record for this hash, or None."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM seen_torrents WHERE hash = ?", (hash,)
            ).fetchone()
        return dict(row) if row else None

    def record_torrent_seen(
        self, hash: str, indexer_id: int, indexer_name: str
    ) -> bool:
        """
        Record a torrent as seen (attributed to an indexer).
        Returns True if newly inserted, False if already existed.
        Uses INSERT OR IGNORE so it is safe to call multiple times.
        """
        with self._lock, self._conn() as conn:
            existing = conn.execute(
                "SELECT 1 FROM seen_torrents WHERE hash = ?", (hash,)
            ).fetchone()
            if existing:
                return False
            conn.execute(
                """INSERT INTO seen_torrents
                   (hash, indexer_id, indexer_name, first_seen)
                   VALUES (?, ?, ?, ?)""",
                (hash, indexer_id, indexer_name, _now_iso()),
            )
            conn.commit()
        return True

    # ------------------------------------------------------------------
    # app_state — small persistent key/value store (e.g. last reorder time)
    # ------------------------------------------------------------------

    def get_app_state(self, key: str) -> Optional[str]:
        """Return the stored value for this key, or None."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else None

    def set_app_state(self, key: str, value: str):
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)",
                (key, value),
            )
            conn.commit()

    # ------------------------------------------------------------------
    # LLM cache — content-hash based dedup for AI scoring
    # ------------------------------------------------------------------

    def get_llm_cache(self, content_hash: str, ttl_hours: int = 24) -> str | None:
        """Return cached JSON response if fresh, else None."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT response_json, scored_at FROM llm_cache WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
        if not row:
            return None
        try:
            scored = datetime.fromisoformat(row["scored_at"])
            if (_now_dt() - scored).total_seconds() > ttl_hours * 3600:
                return None
        except (ValueError, TypeError):
            return None
        return row["response_json"]

    def save_llm_cache(self, content_hash: str, response_json: str,
                       model: str | None = None):
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO llm_cache "
                "(content_hash, response_json, scored_at, model) "
                "VALUES (?, ?, ?, ?)",
                (content_hash, response_json, _now_iso(), model),
            )
            conn.commit()

    def get_recent_cache_model(self) -> str | None:
        """
        Return the model that produced the most recent cache entry.

        Used to report model swaps: when a rescore misses the cache, comparing
        this against the configured model distinguishes "the stats changed"
        from "you changed models", which matters when A/B testing models.
        Returns None on any failure -- this is reporting, not control flow.
        """
        try:
            with self._lock, self._conn() as conn:
                row = conn.execute(
                    "SELECT model FROM llm_cache WHERE model IS NOT NULL "
                    "ORDER BY scored_at DESC LIMIT 1"
                ).fetchone()
            return row["model"] if row else None
        except Exception:
            return None

    def prune_llm_cache(self, ttl_hours: int = 24):
        cutoff = (_now_dt() - timedelta(hours=ttl_hours)).isoformat()
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM llm_cache WHERE scored_at < ?", (cutoff,))
            conn.commit()

    # ------------------------------------------------------------------
    # LLM scoring log — per-run record of AI scoring results
    # ------------------------------------------------------------------

    def record_llm_scoring_run(
        self,
        results: list[dict],
        model_used: str,
        cache_hit: bool = False,
    ):
        """
        Record one AI scoring run.  `results` is a list of dicts, each with:
        indexer_id, indexer_name, deterministic_score, ai_score, ai_reasoning.
        """
        now = _now_iso()
        with self._lock, self._conn() as conn:
            for r in results:
                conn.execute(
                    """INSERT INTO llm_scoring_log
                       (scored_at, indexer_id, indexer_name,
                        deterministic_score, ai_score, ai_reasoning,
                        model_used, cache_hit)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        now,
                        r["indexer_id"],
                        r["indexer_name"],
                        r.get("deterministic_score"),
                        r["ai_score"],
                        r.get("ai_reasoning", ""),
                        model_used,
                        int(cache_hit),
                    ),
                )
            conn.commit()

    def get_llm_scoring_runs(self, limit: int = 50) -> list[dict]:
        """
        Return the most recent scoring runs grouped by scored_at timestamp.
        Each entry: {scored_at, model_used, cache_hit, indexers: [{...}]}.
        """
        with self._lock, self._conn() as conn:
            # Get distinct run timestamps
            ts_rows = conn.execute(
                """SELECT DISTINCT scored_at FROM llm_scoring_log
                   ORDER BY scored_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            if not ts_rows:
                return []
            runs = []
            for ts_row in ts_rows:
                ts = ts_row["scored_at"]
                rows = conn.execute(
                    """SELECT indexer_id, indexer_name, deterministic_score,
                              ai_score, ai_reasoning, model_used, cache_hit
                       FROM llm_scoring_log WHERE scored_at = ?
                       ORDER BY indexer_name""",
                    (ts,),
                ).fetchall()
                if rows:
                    runs.append({
                        "scored_at": ts,
                        "model_used": rows[0]["model_used"],
                        "cache_hit": bool(rows[0]["cache_hit"]),
                        "indexers": [dict(r) for r in rows],
                    })
        return runs

    def get_llm_score_history_for_indexer(
        self, indexer_id: int, limit: int = 30,
    ) -> list[dict]:
        """Return AI score history for one indexer, oldest first."""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """SELECT scored_at, deterministic_score, ai_score, ai_reasoning,
                          model_used, cache_hit
                   FROM llm_scoring_log
                   WHERE indexer_id = ?
                   ORDER BY scored_at DESC LIMIT ?""",
                (indexer_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def prune_llm_scoring_log(self, keep_days: int = 30):
        """Remove LLM scoring log entries older than keep_days."""
        cutoff = (_now_dt() - timedelta(days=keep_days)).isoformat()
        with self._lock, self._conn() as conn:
            conn.execute(
                "DELETE FROM llm_scoring_log WHERE scored_at < ?", (cutoff,),
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Auto-manage state — track consecutive low scores for auto-disable
    # ------------------------------------------------------------------

    def get_auto_manage_state(self, indexer_id: int) -> dict:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM auto_manage_state WHERE indexer_id = ?",
                (indexer_id,),
            ).fetchone()
        return dict(row) if row else {"indexer_id": indexer_id, "consecutive_low": 0, "disabled_at": None, "disabled_by_auto": 0}

    def increment_consecutive_low(self, indexer_id: int) -> int:
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO auto_manage_state (indexer_id) VALUES (?)",
                (indexer_id,),
            )
            conn.execute(
                "UPDATE auto_manage_state SET consecutive_low = consecutive_low + 1 WHERE indexer_id = ?",
                (indexer_id,),
            )
            row = conn.execute(
                "SELECT consecutive_low FROM auto_manage_state WHERE indexer_id = ?",
                (indexer_id,),
            ).fetchone()
            conn.commit()
        return row["consecutive_low"] if row else 1

    def reset_consecutive_low(self, indexer_id: int):
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO auto_manage_state (indexer_id) VALUES (?)",
                (indexer_id,),
            )
            conn.execute(
                "UPDATE auto_manage_state SET consecutive_low = 0 WHERE indexer_id = ?",
                (indexer_id,),
            )
            conn.commit()

    def mark_auto_disabled(self, indexer_id: int):
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO auto_manage_state (indexer_id) VALUES (?)",
                (indexer_id,),
            )
            conn.execute(
                "UPDATE auto_manage_state SET disabled_at = ?, disabled_by_auto = 1 WHERE indexer_id = ?",
                (_now_iso(), indexer_id),
            )
            conn.commit()

    def clear_auto_disabled(self, indexer_id: int):
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE auto_manage_state SET disabled_at = NULL, disabled_by_auto = 0, consecutive_low = 0 WHERE indexer_id = ?",
                (indexer_id,),
            )
            conn.commit()

    def get_all_auto_disabled(self) -> list[dict]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM auto_manage_state WHERE disabled_by_auto = 1"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Retention + log
    # ------------------------------------------------------------------

    def prune_old_records(self):
        cutoff = (_now_dt() - timedelta(days=self.retention_days)).isoformat()
        with self._lock, self._conn() as conn:
            conn.execute(
                "DELETE FROM processed_hashes WHERE actioned_at < ?", (cutoff,)
            )
            conn.execute(
                "DELETE FROM retry_queue WHERE last_attempt < ? AND resolved = 1",
                (cutoff,)
            )
            conn.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))
            conn.commit()
        self.prune_llm_scoring_log(self.retention_days)
        self.prune_llm_cache(24 * self.retention_days)     # far beyond any cache lifetime

    # --- the event log (System -> Events) --------------------------------

    def write_log(self, entry: dict):
        """Record one event in the event log."""
        if "timestamp" not in entry:
            entry["timestamp"] = _now_iso()
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO events (timestamp, level, event, data) VALUES (?, ?, ?, ?)",
                (str(entry["timestamp"]), str(entry.get("level") or "INFO"),
                 str(entry.get("event") or ""), json.dumps(entry, default=str)))
            conn.commit()

    @staticmethod
    def _level_clause(level: str | None):
        if level and level.upper() != "ALL":
            return " WHERE level = ?", (level.upper(),)
        return "", ()

    def read_events(self, page: int = 1, level: str | None = None,
                    page_size: int = 100) -> tuple[list[dict], int]:
        """One page of events, newest first, and how many match in all."""
        where, args = self._level_clause(level)
        page = max(1, int(page))
        with self._lock, self._conn() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM events{where}", args).fetchone()[0]
            rows = conn.execute(
                f"SELECT data FROM events{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                args + (int(page_size), (page - 1) * int(page_size))).fetchall()
        return [json.loads(r["data"]) for r in rows], int(total)

    def events_after(self, after_id: int, level: str | None = None,
                     limit: int = 200) -> list[tuple[int, dict]]:
        """(id, event) for events newer than `after_id`, oldest first (live view)."""
        where, args = self._level_clause(level)
        where = (where + " AND id > ?") if where else " WHERE id > ?"
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, data FROM events{where} ORDER BY id LIMIT ?",
                args + (int(after_id), int(limit))).fetchall()
        return [(int(r["id"]), json.loads(r["data"])) for r in rows]

    def last_event_id(self) -> int:
        with self._lock, self._conn() as conn:
            return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])

    def events_since(self, since_iso: str, level: str | None = None,
                     limit: int | None = None) -> list[dict]:
        """Events at or after `since_iso`, oldest first."""
        where, args = self._level_clause(level)
        where = (where + " AND timestamp >= ?") if where else " WHERE timestamp >= ?"
        sql = f"SELECT data FROM events{where} ORDER BY id"
        params = args + (since_iso,)
        if limit:
            sql = f"SELECT data FROM (SELECT id, data FROM events{where} ORDER BY id DESC LIMIT ?) ORDER BY id"
            params = params + (int(limit),)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def iter_all_events(self, batch: int = 2000):
        """Every event, oldest first, in batches (for the download)."""
        last = 0
        while True:
            with self._lock, self._conn() as conn:
                rows = conn.execute("SELECT id, data FROM events WHERE id > ? ORDER BY id LIMIT ?",
                                    (last, batch)).fetchall()
            if not rows:
                return
            for r in rows:
                yield r["data"]
            last = int(rows[-1]["id"])

    def count_events(self) -> int:
        with self._lock, self._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def clear_events(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM events")
            conn.commit()

    def import_log_file(self, path: str | None = None) -> int:
        """Copy an old JSON Lines event log into the events table, once.

        Only events inside the retention window are copied; the file is left
        exactly as it is. Recorded in app_state, so it never runs twice.
        Returns the number of events copied.
        """
        path = path or self.log_path
        if self.get_app_state("events_imported_from_file"):
            return 0
        if not path or not os.path.isfile(path):
            self.set_app_state("events_imported_from_file", "no file")
            return 0
        cutoff = (_now_dt() - timedelta(days=self.retention_days)).isoformat()
        rows = []
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                ts = str(entry.get("timestamp") or "")
                if ts and ts < cutoff:
                    continue
                entry.setdefault("timestamp", _now_iso())
                rows.append((str(entry["timestamp"]), str(entry.get("level") or "INFO"),
                             str(entry.get("event") or ""), json.dumps(entry, default=str)))
        with self._lock, self._conn() as conn:
            # Older events go in first so ids keep the file's order, before
            # anything written since start-up.
            existing = conn.execute("SELECT id, timestamp, level, event, data FROM events ORDER BY id").fetchall()
            if existing:
                conn.execute("DELETE FROM events")
            conn.executemany(
                "INSERT INTO events (timestamp, level, event, data) VALUES (?, ?, ?, ?)", rows)
            conn.executemany(
                "INSERT INTO events (timestamp, level, event, data) VALUES (?, ?, ?, ?)",
                [(r["timestamp"], r["level"], r["event"], r["data"]) for r in existing])
            conn.commit()
        self.set_app_state("events_imported_from_file", f"{len(rows)} from {os.path.basename(path)}")
        return len(rows)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_dt().isoformat()
