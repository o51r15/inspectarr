"""
core/actions.py -- the only code that changes anything in a download client or
an arr: pause, resume, delete, block.

The scan, the hold timer and the review page all come through here, so a
deletion takes the same steps whoever asked for it. Each step is stored in the
case before the next one starts; after a crash the next scan carries on.
"""
import logging
import threading
import uuid
from datetime import datetime, timedelta

from . import cases as c
from .arrs import build_arr_client
from .cases import Case, iso
from .decide import Policy, Verdict
from .torrent_client import clear_from_client
from .tracking import Tracking

log = logging.getLogger("inspectarr")

# One action at a time in the whole app. Without this, a click on Release
# could land in the middle of a scan deleting the same torrent.
ACTING = threading.RLock()

ONCE_A_DAY = timedelta(days=1)


class Refused(Exception):
    """It didn't work, and the case is as it was. The text is for the user."""


class Actions:
    def __init__(self, config, state, client, notifier, scan_id: str = None):
        self.config, self.state, self.client, self.notifier = config, state, client, notifier
        self.cases = state.cases
        self.policy = Policy.of(config)
        self.tracking = Tracking(config, state)
        self.scan_id = scan_id

    # --- writing down ------------------------------------------------------------------
    def note(self, case: Case, verdict: Verdict, decision, event: str = None) -> bool:
        """Caught, nothing done. Recorded and told once; again only when what
        was found, or what would be done about it, is different. True if new."""
        about = f"{decision.wanted}|{decision.why}|{'|'.join(sorted(verdict.bad_files))}"
        if case.state == c.NOTED and case.told == about:
            return False
        self._describe(case, verdict)
        case.state, case.told, case.note, case.attempts, case.next_try = c.NOTED, about, "", 0, None
        self.cases.save(case)
        dry = self.policy.dry_run and decision.alert
        self._event("DRY_RUN" if dry else "INFO",
                    "dry_run_flagged" if dry else "capped_by_operating_mode" if decision.alert
                    else "below_severity_floor", case, decision=decision.wanted, operating_mode=self.policy.mode)
        # The Overview and History pages read "(would have been ...)".
        self._inspect(case, verdict, "dry_run" if dry else "recorded",
                      decision.wanted if dry else "record",
                      detail=f"{decision.why} (would have been {decision.wanted})" if decision.alert and not dry
                      else None)
        log.info(f"  Noted, nothing done ({decision.why}): {case.name}")
        if decision.alert:
            self._tell("dry_run", case.name, case.bad_files)
        return True

    # --- holding -------------------------------------------------------------------------
    def hold(self, case: Case, verdict: Verdict, why: str = "", stopped: bool = False) -> None:
        """Pause it and put it on the review page. If the client refuses to
        pause, it goes there all the same, marked as still downloading.
        stopped: held by the deletion limit. Then only a person decides, never
        the timer, and one alert about all of them is sent elsewhere."""
        with ACTING:
            self._describe(case, verdict)
            minutes = self.config.remediation.quarantine_timeout_minutes or 0
            case.state, case.note, case.told = c.HELD, why, ""
            case.attempts, case.next_try, case.last_error, case.paused = 0, None, None, None
            case.expires_at = iso(c.now() + timedelta(minutes=minutes)) if minutes > 0 and not stopped else None
            self.cases.save(case)
            try:
                case.paused = bool(self.client.pause_torrent(case.hash))
            except Exception as exc:
                log.warning(f"  Pause failed: {exc}")
                case.paused = False
            self.cases.save(case)
        self._event("ACTION", "torrent_quarantined", case, paused=case.paused, expires_at=case.expires_at,
                    reason=why or None)
        self._inspect(case, verdict, "quarantined", "quarantine", client_ok=case.paused,
                      detail="; ".join(filter(None, [why, "" if case.paused else "pause failed; held unpaused"])))
        log.info(f"  HELD [{case.risk_level}] {case.name}{'' if case.paused else ' (could not be paused)'}")
        if not stopped:
            self._tell("quarantine", case.name, case.bad_files, case.risk_level, case.paused)

    def let_go(self, case: Case, by: str) -> None:
        """Resume it. by: "person", "timer", or "watching" (Watch only holds
        nothing, which says nothing about the release)."""
        with ACTING:
            case = self._still(case, c.HELD)
            if self._is_gone(case):
                return
            if not self._try(lambda: self.client.resume_torrent(case.hash)):
                raise Refused("The torrent client refused to resume it. It is still held.")
            if by == "watching":
                self.cases.drop(case.hash)           # judged again like any other
            else:
                case.state, case.expires_at = c.ALLOWED, None
                case.note = {"person": "released by you", "timer": "released when its time was up"}[by]
                self.cases.save(case)
        self._event("ACTION", "quarantine_released" if by == "person" else "quarantine_timeout_released", case)
        log.info(f"  Released ({by}): {case.name}")

    def keep(self, case: Case) -> None:
        with ACTING:
            case = self._still(case, c.HELD)
            case.state, case.expires_at, case.note = c.KEPT, None, "kept paused by you"
            self.cases.save(case)
        self._event("ACTION", "quarantine_kept", case)

    def stop_clock(self, case: Case, why: str) -> None:
        """The timer wants to delete and may not: wait for a person."""
        with ACTING:
            case = self._still(case, c.HELD)
            case.expires_at = None
            self.cases.save(case)
        self._event("INFO", "quarantine_timeout_stopped", case, operating_mode=self.policy.mode,
                    reason=why)
        log.info(f"  Time is up, but {why}; waiting for you: {case.name}")

    # --- deleting ---------------------------------------------------------------------------
    def remove(self, case: Case, verdict: Verdict = None, by: str = "rule") -> bool:
        """
        Block the release in the arr and delete the torrent with its data.
        True once the client no longer has it.

        by "rule": a failure is tried again later. by "person" or "timer": it
        goes back to being held, since that is what they still see.
        """
        with ACTING:
            if by != "rule":
                case = self._still(case, c.HELD)
            if verdict:
                self._describe(case, verdict)
            held = case if by != "rule" else None
            expires = case.expires_at
            case.state, case.note = c.REMOVING, ""
            self.cases.save(case)
            served = self.tracking.before_removal(case.hash, case.name, case.app)

            asked_arr, error = False, None
            if case.blocked not in (c.BLOCKED, c.UNKNOWN):     # never a second time for the same catch
                try:
                    case.blocked, asked_arr = build_arr_client(case.app, self.config).block(case.hash)
                except Exception as exc:
                    case.blocked, error = None, str(exc)
                self.cases.save(case)
            if error:
                self._arr_failed(case, error)
                if self.config.on_arr_failure == "abort" and by != "person":
                    problem = f"{case.app} could not block it: {error}"
                    if held:
                        self._back_to_held(case, problem, self._in_a_while())
                        raise Refused(problem)
                    return self._not_removed(case, verdict, problem, told=True)

            # Gone although nobody was asked to remove it just now: it left
            # by itself. Nothing deleted by us, and nothing left to do.
            if not asked_arr and self._is_gone(case, blocked_error=error):
                return False
            try:
                gone, how = clear_from_client(self.client, case.hash, arr_removed=asked_arr)
                problem = "" if gone else f"client delete unconfirmed ({how})"
            except Exception as exc:
                gone, problem = False, str(exc)
            if not gone:
                if held:
                    self._back_to_held(case, problem, expires if by == "person" else self._in_a_while())
                    raise Refused("The torrent client did not delete it. It is still held."
                                  + (f" It is already blocked in {case.app.capitalize()}."
                                     if case.blocked == c.BLOCKED else ""))
                return self._not_removed(case, verdict, problem)

            case.state, case.expires_at, case.last_error = c.REMOVED, None, None
            case.note = {"rule": "", "person": "deleted by you", "timer": "deleted when its time was up"}[by]
            if error:
                self._block_later(case, error)
            self.cases.save(case)
        self._event("ACTION", {"rule": "torrent_deleted", "person": "quarantine_remediated",
                               "timer": "quarantine_timeout_remediated"}[by], case,
                    arr=case.app, arr_blocklisted=case.blocked == c.BLOCKED, arr_result=case.blocked, qbit_deleted=True)
        self._inspect(case, verdict, "deleted", "remediate", client_ok=True, indexer=served["indexer"],
                      detail={c.UNKNOWN: f"{case.app} does not know this release",
                              c.WAITING: f"{case.app} could not be reached; blocked there later"}.get(case.blocked))
        log.info(f"  DELETED: {case.name} ({case.app}: {case.blocked})")
        if by == "rule":
            self._tell("action", case.name, case.bad_files, case.blocked, True, case.app)
        self.tracking.after_removal(case.hash, case.name, served)
        return True

    def _not_removed(self, case: Case, verdict, problem: str, told: bool = False) -> bool:
        """Still there. Say so when it's news, and plan the next try: after the
        normal wait, and once a day when the quick tries are used up. It is
        never dropped: it is still a bad release in the client."""
        news = problem != case.last_error
        retry = self.config.retry
        case.attempts, case.last_error = case.attempts + 1, problem
        used_up = retry.enabled and case.attempts >= retry.max_attempts
        case.next_try = (None if not retry.enabled else iso(c.now() + ONCE_A_DAY) if used_up else self._in_a_while())
        self.cases.save(case)
        log.error(f"  Not deleted: {case.name} ({problem})")
        if news:
            self._event("ERROR", "client_delete_failed", case, reason=problem, attempt=case.attempts)
            self._inspect(case, verdict, "failed", "remediate", client_ok=False, detail=problem)
            if not told:
                self._tell("error", f"Client delete failed: {case.name}", problem)
        if used_up and case.attempts == retry.max_attempts:
            self._event("ERROR", "retry_exhausted", case, attempts=case.attempts)
            self._tell("retry_exhausted", case.name, case.hash, case.attempts)
        return False

    def left_by_itself(self, case: Case) -> None:
        """It is no longer in the client and we didn't delete it. No failure
        and no deletion either, so no alert."""
        was, case.state = case.state, c.GONE
        case.note = "left the download client by itself" if was == c.HELD else ""
        case.expires_at = case.next_try = case.last_error = None
        self.cases.save(case)
        self._event("INFO", "torrent_gone", case, was=was)
        log.info(f"  No longer in the download client: {case.name}")

    def forget(self, case: Case, why: str) -> None:
        log.info(f"  Nothing to do any more ({why}): {case.name}")
        self._event("INFO", "case_closed", case, reason=why)
        self.cases.drop(case.hash)

    # --- telling the arr later -----------------------------------------------------------------
    def block_waiting(self) -> int:
        """Finish blocking what was deleted while its arr was down."""
        done = 0
        if self.policy.watching:
            return 0                                           # they wait, nothing is lost
        for case in self.cases.to_block(c.now()):
            with ACTING:
                try:
                    case.blocked, _ = build_arr_client(case.app, self.config).block(case.hash)
                except Exception as exc:
                    if c.now() - datetime.fromisoformat(case.block_since) < c.GIVE_UP_AFTER:
                        self._block_later(case, str(exc))
                        self.cases.save(case)
                        log.warning(f"  Still can't block in {case.app}: {case.name} ({exc})")
                        continue
                    case.blocked = c.GAVE_UP
                self.cases.save(case)
            if case.blocked == c.GAVE_UP:
                self._event("ERROR", "blocklist_given_up", case, arr=case.app)
                self._tell("error", f"Never blocklisted in {case.app}: {case.name}",
                           f"It was deleted, but {case.app} could not be reached for a week and may grab it again.")
            elif case.blocked == c.UNKNOWN:
                self._event("INFO", "blocklist_not_needed", case, arr=case.app,
                            reason=f"{case.app} does not know this release")
            else:
                self.state.mark_blocked(case.inspection_id)     # History said "not blocklisted"
                self._event("ACTION", "blocklisted_later", case, arr=case.app, attempts=case.block_attempts)
                log.info(f"  Blocked in {case.app}, now that it answers again: {case.name}")
                done += 1
        return done

    def _block_later(self, case: Case, error: str) -> None:
        """After 5, 10, 20... minutes, at most 6 hours apart."""
        wait = min(5 * 2 ** min(case.block_attempts, 10), 360)
        case.blocked, case.block_attempts = c.WAITING, case.block_attempts + 1
        case.block_since = case.block_since or iso(c.now())
        case.block_next, case.last_error = iso(c.now() + timedelta(minutes=wait)), error

    # --- helpers ------------------------------------------------------------------------------
    def _still(self, case: Case, state: str) -> Case:
        """The case as it is now. Someone else may have settled it while we
        waited for our turn."""
        fresh = self.cases.get(case.hash)
        if not fresh or fresh.state != state:
            raise Refused("It was already decided.")
        return fresh

    def _is_gone(self, case: Case, blocked_error: str = None) -> bool:
        """Close the case if the client says it doesn't have this torrent. A
        client that can't be asked is no answer. Clients say yes to resuming
        or deleting a torrent they never heard of, so this is asked first."""
        try:
            if self.client.get_all_torrents(case.hash):
                return False
        except Exception as exc:
            log.debug(f"  Could not look up {case.hash}: {exc}")
            return False
        if blocked_error:
            self._block_later(case, blocked_error)
        self.left_by_itself(case)
        return True

    def _back_to_held(self, case: Case, problem: str, expires_at: str | None) -> None:
        case.state, case.last_error, case.expires_at = c.HELD, problem, expires_at
        self.cases.save(case)
        log.error(f"  Not deleted, still held: {case.name} ({problem})")

    def _in_a_while(self) -> str:
        return iso(c.now() + timedelta(seconds=self.config.retry.interval_seconds))

    def _arr_failed(self, case: Case, error: str) -> None:
        log.error(f"  {case.app} could not block it: {error}")
        if error != case.last_error:
            self._event("ERROR", "arr_failure", case, arr=case.app, reason=error,
                        on_arr_failure=self.config.on_arr_failure)
            self._tell("error", f"Arr failure ({case.app}): {case.name}", error)

    @staticmethod
    def _try(call) -> bool:
        try:
            return bool(call())
        except Exception as exc:
            log.warning(f"  {exc}")
            return False

    @staticmethod
    def _describe(case: Case, v: Verdict) -> None:
        case.rule, case.category, case.app = v.rule.name, v.rule.category, v.rule.app
        case.risk_level, case.risk_score = v.level, v.assessment["risk_score"]
        case.bad_files = v.bad_files

    def _tell(self, kind: str, *args) -> None:
        """A failing notification never stops an action half-way."""
        try:
            getattr(self.notifier, f"notify_{kind}")(*args)
        except Exception as exc:
            log.warning(f"  Notification failed: {exc}")

    def _event(self, level: str, event: str, case: Case, **more) -> None:
        self.state.write_log({
            "level": level, "event": event, "torrent_name": case.name, "hash": case.hash,
            "category": case.category, "rule": case.rule, "risk_level": case.risk_level,
            "inspection_id": case.inspection_id, "bad_files": case.bad_files,
            **{k: v for k, v in more.items() if v is not None}})

    def _inspect(self, case: Case, verdict: Verdict | None, action: str, decision: str,
                 client_ok: bool = None, detail: str = None, indexer: str = None) -> None:
        """One line for History, with the evidence if we have it."""
        case.inspection_id = str(uuid.uuid4())
        self.cases.save(case)
        levels = verdict.assessment["severities"] if verdict else []
        self.state.record_inspection({
            "inspection_id": case.inspection_id, "scan_id": self.scan_id, "operating_mode": self.policy.mode,
            "torrent_hash": case.hash, "torrent_name": case.name, "category": case.category,
            "rule_name": case.rule, "arr_app": case.app, "indexer": indexer, "flagged": 1,
            "file_count": verdict.file_count if verdict else None,
            "total_size": verdict.total_size if verdict else None,
            "risk_level": case.risk_level, "risk_score": case.risk_score, "decision": decision,
            "action": action, "action_detail": detail or None,
            "arr_success": {c.BLOCKED: 1, c.WAITING: 0, c.GAVE_UP: 0}.get(case.blocked),
            "client_success": None if client_ok is None else int(client_ok),
        }, [{"signal": f.signal, "detail": f.detail, "file_path": f.file_path, "file_size": f.file_size,
             "severity": levels[i]} for i, f in enumerate(verdict.findings if verdict else [])])
