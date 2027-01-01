"""
core/tracking.py -- which indexer served a release, and was it replaced?

Statistics for the Indexers page. Observes only: nothing in here touches a
download, and nothing in here may make a scan or a deletion fail.
"""
import logging
import re
from datetime import datetime, timezone

from .arrs import build_arr_client


def _normalize_indexer_name(name: str) -> str:
    """
    Normalize an indexer name for cross-system matching.

    When Prowlarr syncs an indexer to Sonarr/Radarr/Lidarr, the arr appends
    " (Prowlarr)" to the name. So the arr's grab history shows
    "TorrentProject2 (Prowlarr)" while Prowlarr's own /api/v1/indexer list
    returns "TorrentProject2". Stripping that trailing suffix (and lowercasing)
    lets the two sides match. Documented behaviour — see Servarr wiki.
    """
    return re.sub(r"\s*\(prowlarr\)\s*$", "", name or "", flags=re.IGNORECASE).strip().lower()


class Tracking:
    # A sweep must never become the slow part of a scan. The cap is logged
    # when it bites, so a cut-short sweep is never mistaken for a complete one.
    MAX_REPLACEMENT_CHECKS = 25

    def __init__(self, config, state):
        self.config, self.state = config, state
        self.log = logging.getLogger("inspectarr")

    # --- around a deletion ------------------------------------------------------
    def before_removal(self, hash: str, name: str, app: str) -> dict:
        """Read who served it while the grab is still the newest entry in the
        arr's history: blocking adds entries on top."""
        seen = {"indexer_id": None, "indexer": None, "watch": None}
        try:
            if self.config.prowlarr.enabled:
                seen["indexer_id"], seen["indexer"] = self._record_grab_attribution(hash, name, app)
            if self.config.remediation.track_replacements:
                seen["watch"] = self._capture_replacement_identity(
                    build_arr_client(app, self.config), hash, name, app, seen["indexer"])
        except Exception as exc:
            self.log.debug(f"  Attribution failed for {name}: {exc}")
        return seen

    def after_removal(self, hash: str, name: str, seen: dict) -> None:
        """Only once it is really gone: until then there is nothing to replace."""
        try:
            if seen["watch"]:
                self.state.open_replacement_watch(seen["watch"])
            if not self.config.prowlarr.enabled:
                return
            if seen["indexer_id"]:
                self._record_malicious_hit(hash, name, seen["indexer_id"], seen["indexer"])
            else:
                self.log.warning(f"  Not counted against an indexer, none known for: {name}")
                self.state.write_log({"level": "WARNING", "event": "malicious_hit_skipped", "torrent_name": name,
                                      "hash": hash, "reason": "no indexer known for this release"})
        except Exception as exc:
            self.log.warning(f"  Indexer statistics failed for {name}: {exc}")

    def clean(self, hash: str, name: str, app: str) -> None:
        """A download that passed still counts as a grab of its indexer."""
        if self.config.prowlarr.enabled:
            self._record_grab_attribution(hash, name, app)

    def caught(self, hash: str, name: str, rule: str, inspection_id: str) -> None:
        """Was this the replacement for something removed earlier?"""
        try:
            watched = self.state.find_replacement_by_hash(hash)
            if not watched:
                return
            self.state.update_replacement(
                watched["id"], status="rejected", resolved_at=datetime.now(timezone.utc).isoformat(),
                outcome_detail=f"replacement from {watched.get('replacement_indexer')} "
                               f"was itself flagged by rule '{rule}'")
            self.log.warning(f"  Replacement for '{watched.get('original_name')}' is ALSO bad: "
                             f"{watched.get('original_indexer')} -> {watched.get('replacement_indexer')}")
            self.state.write_log({
                "level": "WARNING", "event": "replacement_rejected", "inspection_id": inspection_id,
                "torrent_name": name, "hash": hash, "rule": rule, "original_name": watched.get("original_name"),
                "original_indexer": watched.get("original_indexer"),
                "replacement_indexer": watched.get("replacement_indexer")})
        except Exception as exc:
            self.log.debug(f"  Replacement lookup failed: {exc}")

    # --- the lookups ---------------------------------------------------------------
    def _capture_replacement_identity(self, arr_client, hash: str, name: str,
                                      arr_app: str,
                                      indexer_name: str = None) -> dict | None:
        """
        Build a watch record, or None if this release cannot be watched.

        Returns None rather than raising for every "cannot": an arr that does
        not support scoped history (Lidarr), a release the arr never knew
        about (a manual client add), or an unreachable arr. None of those are
        reasons to fail a remediation that is otherwise fine.
        """
        try:
            if not getattr(arr_client, "MEDIA_HISTORY_VERIFIED", False):
                return None
            record = arr_client.find_in_history(hash)
            if not record:
                return None
            media_id = arr_client.media_id_of(record)
            if media_id in (None, ""):
                return None
            return {
                "inspection_id":    None,
                "original_hash":    (hash or "").upper(),
                "original_name":    name,
                "original_indexer": indexer_name or arr_client.get_grab_indexer(hash),
                "arr_app":          arr_app,
                "media_id":         media_id,
                "media_field":      arr_client.MEDIA_ID_FIELD,
                "rejected_at":      datetime.now(timezone.utc).isoformat(),
            }
        except Exception as exc:
            self.log.debug(f"  Could not capture replacement identity: {exc}")
            return None

    @staticmethod
    def _replacement_backoff_minutes(check_count: int) -> int:
        """
        How long to wait before re-checking a watch.

        Replacements usually arrive quickly or not at all, so checking often
        at first and rarely later costs very little and still catches the
        slow ones: 10, 20, 40, 80, 160, 320 minutes, then capped at 6 hours.
        A 72-hour window works out at roughly ten checks per rejection rather
        than one per scan cycle, which at a 15-minute poll would be ~288.
        """
        # Clamp the EXPONENT, not the product: check_count keeps growing on
        # a permanently unreachable arr, and 2 ** big is a large-int
        # computation for a number we immediately throw away.
        return min(10 * (2 ** min(max(0, check_count), 6)), 360)

    def process_replacement_watches(self) -> int:
        """
        Advance open replacement watches. Returns how many were resolved.

        Purely observational: this never pauses, deletes or blocklists
        anything. The worst a bug in here can do is record a wrong
        statistic, which is why every arr call is wrapped per-entry -- one
        unreachable arr must not stop the rest of the queue, matching the
        per-torrent isolation in run_scan (BUG-01).
        """
        rem = getattr(self.config, "remediation", None)
        if not getattr(rem, "track_replacements", False):
            return 0

        watches = self.state.get_open_replacements()
        if not watches:
            return 0

        window_hours = int(getattr(rem, "replacement_window_hours", 72) or 72)
        now = datetime.now(timezone.utc)
        resolved = 0
        checked = 0

        for w in watches:
            if checked >= self.MAX_REPLACEMENT_CHECKS:
                self.log.info(
                    f"Replacements: stopping at {self.MAX_REPLACEMENT_CHECKS} "
                    f"checks this pass; {len(watches) - checked} watch(es) "
                    f"deferred to the next scan")
                break
            # Not-yet-due watches are skipped without touching the network,
            # so they must not consume the budget. Counting them did: with
            # more than MAX open watches, the oldest not-yet-due ones ate the
            # whole allowance and due watches further down the list were
            # never reached at all.
            if not self._replacement_watch_is_due(w, now, window_hours):
                continue
            try:
                if self._advance_replacement_watch(w, now, window_hours):
                    resolved += 1
            except Exception as exc:
                self.log.warning(
                    f"Replacement watch {w.get('id')} failed: {exc}")
                self.state.update_replacement(
                    w["id"], last_checked=now.isoformat(),
                    check_count=int(w.get("check_count") or 0) + 1)
            # Counted in BOTH outcomes. A failing check still costs an HTTP
            # round trip, so an unreachable arr must exhaust the budget the
            # same way a working one does -- otherwise the cap stops
            # applying exactly when it matters most.
            checked += 1

        return resolved

    def _replacement_watch_is_due(self, w: dict, now, window_hours: int) -> bool:
        """
        Is this watch worth spending a network call on right now?

        Separate from _advance_replacement_watch so the sweep can ask before
        consuming its per-pass budget. An expired window is always due: it
        resolves locally with no arr call at all.
        """
        try:
            age_h = (now - datetime.fromisoformat(
                w.get("rejected_at") or "")).total_seconds() / 3600
            if age_h > window_hours:
                return True
        except Exception:
            return True     # unparseable: deal with it rather than defer it

        last = w.get("last_checked")
        if not last:
            return True
        try:
            elapsed = (now - datetime.fromisoformat(last)).total_seconds() / 60
            return elapsed >= self._replacement_backoff_minutes(
                int(w.get("check_count") or 0))
        except Exception:
            return True     # unparseable timestamp: check now and overwrite

    def _advance_replacement_watch(self, w: dict, now, window_hours: int) -> bool:
        """One watch. Returns True if it reached a final state."""
        rejected_at = w.get("rejected_at") or ""
        count = int(w.get("check_count") or 0)

        # Window expired.
        try:
            age_h = (now - datetime.fromisoformat(rejected_at)).total_seconds() / 3600
        except Exception:
            age_h = 0
        if age_h > window_hours:
            if w.get("status") == "grabbed":
                # Something was grabbed but never imported and we never
                # flagged it. Unknown is not the same as never replaced, and
                # recording it as the latter would understate the indexer.
                detail = "replacement grabbed but never imported within the window"
                status = "abandoned"
            else:
                detail = f"no replacement grabbed within {window_hours}h"
                status = "abandoned"
            self.state.update_replacement(
                w["id"], status=status, outcome_detail=detail,
                resolved_at=now.isoformat(), last_checked=now.isoformat(),
                check_count=count + 1)
            self.state.write_log({
                "level": "INFO", "event": "replacement_abandoned",
                "torrent_name": w.get("original_name"),
                "hash": w.get("original_hash"),
                "indexer": w.get("original_indexer"),
                "arr": w.get("arr_app"), "reason": detail,
            })
            return True

        arr_client = build_arr_client(w["arr_app"], self.config)
        media_id = w.get("media_id")

        if w.get("status") == "pending":
            found = arr_client.find_replacement_grab(
                media_id, rejected_at, exclude_hash=w.get("original_hash"))
            if not found:
                self.state.update_replacement(
                    w["id"], last_checked=now.isoformat(), check_count=count + 1)
                return False
            self.state.update_replacement(
                w["id"], status="grabbed",
                replacement_hash=found.get("hash"),
                replacement_name=found.get("title"),
                replacement_indexer=found.get("indexer"),
                grabbed_at=found.get("grabbed_at"),
                last_checked=now.isoformat(), check_count=count + 1)
            self.log.info(
                f"Replacement grabbed for {w.get('original_name')} "
                f"from {found.get('indexer')}")
            self.state.write_log({
                "level": "INFO", "event": "replacement_grabbed",
                "torrent_name": w.get("original_name"),
                "hash": w.get("original_hash"),
                "original_indexer": w.get("original_indexer"),
                "replacement_indexer": found.get("indexer"),
                "replacement_name": found.get("title"),
                "arr": w.get("arr_app"),
            })
            w = dict(w, status="grabbed", grabbed_at=found.get("grabbed_at"),
                     replacement_hash=found.get("hash"),
                     replacement_indexer=found.get("indexer"))
            count += 1

        if w.get("status") == "grabbed":
            # Success is the arr importing it. Inspectarr only records
            # inspections for FLAGGED releases, so a clean replacement leaves
            # no evidence of its own -- the import is the observable proof it
            # downloaded and passed. The rejected case is handled elsewhere,
            # at the moment we flag it.
            if arr_client.was_imported(media_id, w.get("grabbed_at") or rejected_at,
                                       w.get("replacement_hash")):
                self.state.update_replacement(
                    w["id"], status="imported",
                    outcome_detail=f"replacement from "
                                   f"{w.get('replacement_indexer')} imported cleanly",
                    resolved_at=now.isoformat(), last_checked=now.isoformat(),
                    check_count=count + 1)
                self.state.write_log({
                    "level": "INFO", "event": "replacement_imported",
                    "torrent_name": w.get("original_name"),
                    "hash": w.get("original_hash"),
                    "original_indexer": w.get("original_indexer"),
                    "replacement_indexer": w.get("replacement_indexer"),
                    "arr": w.get("arr_app"),
                })
                return True
            self.state.update_replacement(
                w["id"], last_checked=now.isoformat(), check_count=count + 1)

        return False

    def _record_grab_attribution(
        self, torrent_hash: str, name: str, app: str
    ) -> tuple[int | None, str | None]:
        """
        Look up which Prowlarr indexer served this torrent via *arr grab history
        and record it. Increments total_grabs on first sight only (deduped via
        seen_torrents table). Returns (indexer_id, indexer_name) or (None, None).

        Must be called BEFORE blocklisting so the original grabbed event is still
        records[0] in arr history (blocklisting adds a new event that would hide it).
        Non-fatal — all failures are logged at DEBUG only.
        """
        # Return cached result if we've already attributed this torrent
        seen = self.state.get_torrent_seen(torrent_hash)
        if seen:
            return seen.get("indexer_id"), seen.get("indexer_name")

        try:
            arr_client   = build_arr_client(app, self.config)
            indexer_name = arr_client.get_grab_indexer(torrent_hash)
            if not indexer_name:
                self.log.debug(
                    f"No indexer found in {app} history for {torrent_hash} — "
                    f"skipping grab attribution"
                )
                return None, None

            from .prowlarr import ProwlarrClient
            prowlarr = ProwlarrClient(
                self.config.prowlarr.url,
                self.config.prowlarr.api_key,
            )
            indexers = prowlarr.get_torrent_indexers()
            target   = _normalize_indexer_name(indexer_name)
            match = next(
                (i for i in indexers if _normalize_indexer_name(i["name"]) == target),
                None,
            )
            if not match:
                available = ", ".join(i["name"] for i in indexers) or "(none)"
                self.log.warning(
                    f"Indexer '{indexer_name}' from {app} history did not match "
                    f"any Prowlarr torrent indexer. Available: {available}"
                )
                self.state.write_log({
                    "level":            "WARNING",
                    "event":            "grab_attribution_no_match",
                    "torrent_name":     name,
                    "hash":             torrent_hash,
                    "arr_indexer_name": indexer_name,
                    "available":        [i["name"] for i in indexers],
                })
                return None, None

            iid   = match["id"]
            iname = match["name"]  # canonical name from Prowlarr

            is_new = self.state.record_torrent_seen(torrent_hash, iid, iname)
            if is_new:
                count = self.state.increment_total_grabs(iid, iname)
                self.log.info(
                    f"Grab attributed — indexer: '{iname}' "
                    f"(total grabs: {count})"
                )
                self.state.write_log({
                    "level":        "INFO",
                    "event":        "grab_attributed",
                    "torrent_name": name,
                    "hash":         torrent_hash,
                    "indexer":      iname,
                    "indexer_id":   iid,
                    "total_grabs":  count,
                })

            return iid, iname

        except Exception as exc:
            self.log.warning(f"Could not attribute grab for '{name}': {exc}")
            self.state.write_log({
                "level":        "WARNING",
                "event":        "grab_attribution_error",
                "torrent_name": name,
                "hash":         torrent_hash,
                "reason":       str(exc),
            })
            return None, None

    def _record_malicious_hit(
        self, torrent_hash: str, name: str, indexer_id: int, indexer_name: str
    ):
        """
        Record a malicious hit against the given indexer.
        indexer_id and indexer_name come from _record_grab_attribution so no
        additional API calls are needed here.
        Non-fatal — all failures are logged at DEBUG only.
        """
        try:
            count = self.state.increment_malicious_hit(indexer_id, indexer_name)
            self.log.info(
                f"Malicious hit recorded — indexer: '{indexer_name}' "
                f"(total: {count})"
            )
            self.state.write_log({
                "level":        "INFO",
                "event":        "malicious_hit_recorded",
                "torrent_name": name,
                "hash":         torrent_hash,
                "indexer":      indexer_name,
                "indexer_id":   indexer_id,
                "total_hits":   count,
            })
        except Exception as exc:
            self.log.debug(f"Could not record malicious hit for '{name}': {exc}")
