import logging
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

# This module used to reach for logging.getLogger inline in one place and
# print() to stderr in others, so half of what the scheduler did never
# reached the log file the UI reads.
log = logging.getLogger("inspectarr")


def _is_unreachable(exc: BaseException) -> bool:
    """Prowlarr could not be reached at all (refused, timed out, no route),
    as opposed to answering with an error. Looks through chained exceptions,
    since scoring code may wrap the requests error in its own."""
    import requests
    seen = 0
    while exc is not None and seen < 6:
        if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


class ProwlarrOutages:
    """
    How long each Prowlarr job has been unable to reach Prowlarr.

    A short outage is normal: the nightly container backup stops Prowlarr for
    a couple of minutes, and so does an update. The jobs run again on the next
    scan anyway, so the first miss is only a warning; an ERROR (which the
    daily summary reports) is logged once if Prowlarr is still unreachable
    after GRACE_S, and a line says when it is back.
    """
    GRACE_S = 10 * 60

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._since: dict[str, float] = {}
        self._reported: set[str] = set()

    def failed(self, job: str) -> tuple[str | None, int]:
        """("warn" | "error" | None, minutes unreachable). None: already
        reported for this outage, nothing more to log."""
        now = self._clock()
        first = self._since.setdefault(job, now)
        minutes = int((now - first) // 60)
        if job in self._reported:
            return None, minutes
        if now - first >= self.GRACE_S:
            self._reported.add(job)
            return "error", minutes
        return "warn", minutes

    def ok(self, job: str) -> bool:
        """The job reached Prowlarr. True when an outage had been reported."""
        self._since.pop(job, None)
        if job in self._reported:
            self._reported.discard(job)
            return True
        return False


class Scheduler:
    """
    Background daemon thread that runs inspectarr scans on a configurable interval.
    Config is reloaded from disk before every scan so UI changes take effect
    immediately without restarting the server.
    """

    def __init__(self, config_path: str):
        self.config_path  = config_path
        self._thread: Optional[threading.Thread] = None
        self._stop_event  = threading.Event()
        self._lock        = threading.Lock()
        self._scanning    = False

        self.running      = False
        self.last_run:    Optional[str] = None
        self.next_run:    Optional[str] = None
        self.last_result: Optional[dict] = None
        self.run_history: list[dict] = []
        self.last_reorder: Optional[datetime] = None
        # Persists the most recent flagged torrent across clean scans and restarts.
        # Never reset to None when a clean scan runs — only updated when flagged > 0.
        self.last_detection: Optional[dict] = None
        # A scan this object arranges for itself when the schedule is off.
        self._follow_up: Optional[threading.Timer] = None
        self._empty_looks = 0                  # scans in a row that left something unseen
        self._notice_waiting = False           # a webhook came in during a scan
        # Prowlarr briefly down (nightly backup, an update): warn, don't alarm.
        self._prowlarr_outages = ProwlarrOutages()

        # Persistent state — best effort; None if config/DB unavailable at startup
        self._state = self._init_state()
        if self._state:
            self.run_history = self._state.get_recent_runs(10)
            if self.run_history:
                self.last_result = self.run_history[0]
            # Recover last_detection — try run_history first, fall back to
            # processed_hashes (survives container recreations).
            self.last_detection = self._state.get_last_detection()
            if not self.last_detection:
                self.last_detection = self._state.get_last_flagged_torrent()

    # ------------------------------------------------------------------
    # Public controls
    # ------------------------------------------------------------------

    def start(self) -> bool:
        """
        Start the scheduler loop. Returns True if the loop is running.

        BUG-11: after stop(), the old thread may still be mid-scan. start()
        used to clear _stop_event immediately, letting the old loop miss the
        stop signal and survive alongside the new one (two loops). Now we wait
        briefly for the old thread to exit and refuse to double-start.
        """
        old = None
        with self._lock:
            if self.running:
                return True
            if self._thread is not None and self._thread.is_alive():
                old = self._thread
        if old is not None:
            old.join(timeout=10)   # never join while holding self._lock
            if old.is_alive():
                return False       # previous loop still finishing a scan
        with self._lock:
            if self.running:
                return True
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="inspectarr-scheduler")
            self._thread.start()
            self.running = True
        return True

    def stop(self):
        self._stop_event.set()
        with self._lock:
            self.running  = False
            self.next_run = None
            if self._follow_up is not None:
                self._follow_up.cancel()
                self._follow_up = None

    def trigger(self, new_grab: bool = False) -> bool:
        """
        Fire an immediate one-shot scan (non-blocking).
        Returns False if a scan is already in flight (BUG-12).
        L-06: set _scanning under lock BEFORE starting thread to close
        the TOCTOU gap that allowed double-trigger.

        new_grab=True (webhooks): the wait between extra looks starts from the
        beginning again, and when a scan is already running another one follows
        it, since that one may have listed the torrents before this arrived.
        """
        with self._lock:
            if new_grab:
                self._empty_looks = 0
            if self._scanning:
                self._notice_waiting = self._notice_waiting or new_grab
                return False
            self._scanning = True
        t = threading.Thread(target=lambda: self._execute_scan(is_first=False, already_claimed=True),
                             daemon=True, name="inspectarr-manual")
        t.start()
        return True

    # ------------------------------------------------------------------
    # Follow-up scans, for when the schedule is off
    # ------------------------------------------------------------------

    FOLLOW_UP_MIN_S, FOLLOW_UP_MAX_S = 60, 3600

    def _arrange_follow_up(self, stats: Optional[dict]) -> None:
        """
        Arrange the next look if something is still open and no schedule will
        do it. With "check on a schedule" off, scans only start when Sonarr or
        Radarr reports a grab, so a torrent whose file list was not there yet,
        a retry or a hold's timer could wait for hours until the next grab.
        """
        if stats is None:
            stats = {"client_down": True}            # the scan itself failed
        with self._lock:
            notice, self._notice_waiting = self._notice_waiting, False
        if self.running and self._is_polling_enabled():
            return
        try:
            if self._state.get_app_state("scheduler_paused") == "1":
                return
        except Exception:
            pass
        waits = [self.FOLLOW_UP_MIN_S] if notice else []
        limits = self._follow_up_settings()
        # Only with webhooks on. Without them and without a schedule, scans
        # are started by hand, and that choice is left alone.
        if limits.pop("webhooks", False) and (stats.get("no_file_list") or stats.get("client_down")):
            # 2, 4, 8... minutes, then hourly.
            waits.append(120 * 2 ** min(self._empty_looks, 10))
            self._empty_looks += 1
        else:
            self._empty_looks = 0
        try:
            due = self._state.next_due(**limits)
        except Exception as exc:
            log.warning("Could not check for waiting retries and timers: %s", exc)
            due = None
        if due:
            left = (datetime.fromisoformat(due) - datetime.now(timezone.utc)).total_seconds()
            # Overdue right after a scan means that scan tried it and failed.
            waits.append(left if left > 0 else 300)
        if waits:
            self._start_timer(int(max(self.FOLLOW_UP_MIN_S, min(min(waits), self.FOLLOW_UP_MAX_S))))

    def resume_follow_ups(self) -> None:
        """At start-up, when no loop runs: with webhooks on, one look at what
        arrived while the app was off; and whatever the last run left open."""
        if self._state is not None:
            self._arrange_follow_up(None)

    def _follow_up_settings(self) -> dict:
        try:
            from core.config import load_config
            cfg = load_config(self.config_path)
            # Watching only: retries and blocklists wait, so no scan for them.
            acting = not cfg.dry_run and cfg.remediation.operating_mode != "monitor"
            return {"webhooks": cfg.scanning.webhooks.enabled,
                    "retries": acting and cfg.retry.enabled,
                    "max_attempts": cfg.retry.max_attempts, "blocklists": acting,
                    "holds": not cfg.dry_run}
        except Exception:
            return {}

    def _start_timer(self, seconds: int) -> None:
        with self._lock:
            if self._follow_up is not None:
                self._follow_up.cancel()
            self._follow_up = threading.Timer(seconds, self.trigger)
            self._follow_up.daemon = True
            self._follow_up.name = "inspectarr-follow-up"
            self._follow_up.start()
        log.info("Something is still open; looking again in %d min", max(1, round(seconds / 60)))

    def is_scanning(self) -> bool:
        with self._lock:
            return self._scanning

    def get_status(self) -> dict:
        totals = self._state.get_total_stats() if self._state else {}
        with self._lock:
            return {
                "running":        self.running,
                "scanning":       self._scanning,
                "last_run":       self.last_run,
                "next_run":       self.next_run,
                "last_result":    self.last_result,
                "last_detection": self.last_detection,
                "run_history":    list(self.run_history),
                "total_flagged":  totals.get("total_flagged", 0),
                "total_actioned": totals.get("total_actioned", 0),
            }


    # ------------------------------------------------------------------
    # Internal loop
    # ------------------------------------------------------------------

    def _init_state(self):
        """
        Instantiate a StateManager from the current config for run_history
        persistence. Returns None on any failure — persistence is best-effort
        and must never prevent the scheduler from starting.
        """
        from core.state import StateManager
        try:
            from core.config import load_config
            config = load_config(self.config_path)
            return StateManager(
                db_path=config.state.db_file,
                log_path=config.logging.log_file,
                retention_days=config.logging.retention_days,
            )
        except Exception:
            pass
        # Settings that do not load yet (a fresh install before Connections
        # is filled in) must not leave the app without its database: when the
        # settings live in the database, that file IS the database.
        try:
            import os
            from core.paths import is_settings_db
            if is_settings_db(self.config_path):
                raw = {}
                try:
                    from core.config import load_raw_config
                    raw = load_raw_config(self.config_path) or {}
                except Exception:
                    pass
                lg = raw.get("logging") or {}
                log_path = lg.get("log_file") or os.path.join(
                    os.path.dirname(os.path.abspath(self.config_path)), "inspectarr.log.json")
                return StateManager(db_path=os.path.abspath(self.config_path), log_path=log_path,
                                    retention_days=int(lg.get("retention_days") or 30))
        except Exception:
            pass
        return None

    def _loop(self):
        first = True
        while not self._stop_event.is_set():
            # Check if polling is enabled (webhooks-only mode skips polling scans)
            polling_enabled = self._is_polling_enabled()
            if first or polling_enabled:
                self._execute_scan(is_first=first)
            first    = False
            interval = self._get_interval()
            next_dt  = datetime.now(timezone.utc) + timedelta(seconds=interval)
            with self._lock:
                self.next_run = next_dt.isoformat() if polling_enabled else None
            # Sleep interruptibly
            self._stop_event.wait(timeout=interval)
        with self._lock:
            self.running  = False
            self.next_run = None

    def _is_polling_enabled(self) -> bool:
        try:
            from core.config import load_config
            config = load_config(self.config_path)
            return config.scanning.polling.enabled
        except Exception:
            return True  # fail-open: poll by default

    def _execute_scan(self, is_first: bool = False, already_claimed: bool = False):
        from core.config import load_config
        from core.scanner import Scanner

        with self._lock:
            if self._scanning and not already_claimed:
                # BUG-12: another scan is already in flight — skip.
                return
            self._scanning = True

        start  = datetime.now(timezone.utc)
        result = {
            "scan_start":       start.isoformat(),
            "scan_end":         None,
            "duration_seconds": 0,
            "torrents_checked": 0,
            "flagged":          0,
            "actioned":         0,
            "last_flagged":     None,
            "error":            None,
        }

        # BUG-01: keep stats separate so result.update() always runs even if
        # an earlier step raises. run_scan() itself now catches per-torrent
        # exceptions internally, so stats should always be returned on a
        # normal scan; this is belt-and-suspenders for config/init failures.
        stats = None
        try:
            config  = load_config(self.config_path)
            # IMP-3: pass shared StateManager to avoid new SQLite connection per cycle
            scanner = Scanner(config, state=self._state)
            if is_first:
                scanner.startup()      # full startup + one notification
            else:
                scanner.prepare()      # prune only, no notification
            if config.retry.enabled:
                # BUG-04 (documented): retries that succeed here do NOT update
                # the originating scan's run_history actioned count — that row
                # permanently shows actioned=0. Expected; see _process_one_retry.
                scanner.process_retries()
            # Runs before the scan so an expired hold is resolved before the
            # same torrent is re-evaluated, and so a release takes effect
            # promptly rather than waiting a full extra cycle.
            try:
                scanner.process_pending_blocklists()
                scanner.process_quarantine_timeouts()
                scanner.process_replacement_watches()
            except Exception as exc:
                # Never let timeout bookkeeping abort the scan itself.
                print(f"Quarantine timeout sweep failed: {exc}",
                      file=sys.stderr)
            stats = scanner.run_scan()
        except Exception as exc:
            result["error"] = str(exc)

        if stats is not None:
            result.update(stats)

        end = datetime.now(timezone.utc)
        result["scan_end"]         = end.isoformat()
        result["duration_seconds"] = round((end - start).total_seconds(), 2)

        with self._lock:
            self._scanning   = False
            self.last_run    = end.isoformat()
            self.last_result = result
            # Only update last_detection when this scan actually flagged something.
            # This preserves the most recent detection across subsequent clean scans.
            if result.get("last_flagged"):
                self.last_detection = result["last_flagged"]
            self.run_history.insert(0, result)
            if len(self.run_history) > 10:
                self.run_history = self.run_history[:10]

        if self._state:
            try:
                self._state.save_run(result)
            except Exception as db_exc:
                print(f"DB logging failed (save_run): {db_exc}", file=sys.stderr)

        # Score once, then act on THAT score.
        #
        # These used to run the other way round and each did its own scoring
        # pass, which produced both of the auto-manage complaints:
        #
        #   * When a reorder was due, the cycle scored twice -- a deterministic
        #     pass for auto-manage and then an AI pass for the reorder. The AI
        #     pass is the one whose numbers appear on the Indexers page, and
        #     nothing evaluated disable/re-enable against it. An indexer could
        #     visibly drop below the threshold and stay enabled until some
        #     later cycle picked it up, which reads as "it disabled itself an
        #     hour after it dipped".
        #   * Two scoring passes in one cycle also meant the consecutive-low
        #     counter could advance twice for one cycle's worth of evidence.
        #
        # _maybe_reorder now hands its scores back, so auto-manage judges the
        # freshest numbers that exist and the counter advances exactly once per
        # cycle. When no reorder is due it returns None and auto-manage does
        # its own cheap deterministic pass, as before.
        scored, ai_rejected = self._maybe_reorder()
        if ai_rejected:
            # The scoring run was thrown out as incoherent. Disabling an
            # indexer needs evidence, and we have just declared this run's
            # evidence untrustworthy -- so no disable or re-enable decision
            # is made at all this cycle.
            #
            # This is the exact sequence that switched off two healthy
            # indexers: a run scored 8 of 37 at zero, and forty minutes later
            # auto-manage acted on it. Deterministic scores are still
            # perfectly good, but acting on them here would quietly convert
            # "the model broke" into "your indexers changed", which is the
            # confusion worth refusing.
            log.warning("Auto-manage skipped: the scoring run was rejected")
        else:
            self._maybe_auto_manage(scored)
        # Check if a periodic log summary is due.
        self._maybe_summary()
        self._arrange_follow_up(stats)

    def _maybe_auto_manage(self, scored=None):
        """
        Run auto-manage after every scan cycle (not gated by reorder interval).

        `scored` is the result of the rescore that just happened, when one did.
        Passing it in matters: it is what makes the disable/re-enable decision
        follow the same numbers the user is looking at, rather than a second
        pass taken moments later. When it is None (no reorder was due) this
        does its own deterministic pass, which reflects any stored AI verdict
        back anyway.

        Best-effort: any failure is logged and never affects the scan loop.
        """
        try:
            from core.config import load_config
            config = load_config(self.config_path)
            if not config.prowlarr.enabled or not config.prowlarr.auto_manage.enabled:
                return

            if self._state is None:
                self._state = self._init_state()
            if self._state is None:
                return

            from core.prowlarr import ProwlarrClient
            from core.indexer_scorer import IndexerScorer
            prowlarr = ProwlarrClient(config.prowlarr.url, config.prowlarr.api_key)
            scorer   = IndexerScorer(prowlarr, self._state, config.prowlarr)
            if scored is None:
                scored = scorer.score_all(skip_ai=True)   # fast deterministic pass
            am_result = scorer.auto_manage(scored)
            self._prowlarr_job_ok("auto_manage")
            if am_result.get("disabled") or am_result.get("re_enabled"):
                self._state.write_log({
                    "level": "INFO", "event": "prowlarr_auto_manage",
                    "disabled": am_result["disabled"],
                    "re_enabled": am_result["re_enabled"],
                })
        except Exception as exc:
            self._prowlarr_job_failed("auto_manage", "prowlarr_auto_manage_failed", exc)

    def _prowlarr_job_ok(self, job: str) -> None:
        if self._prowlarr_outages.ok(job) and self._state:
            try:
                self._state.write_log({"level": "INFO", "event": "prowlarr_reachable_again",
                                       "job": job})
            except Exception as db_exc:
                print(f"DB logging failed ({job}): {db_exc}", file=sys.stderr)

    def _prowlarr_job_failed(self, job: str, error_event: str, exc: Exception) -> None:
        """Log a failed Prowlarr job. Unreachable: a warning first, an ERROR
        only if it lasts (ProwlarrOutages). Anything else: an ERROR now."""
        if not self._state:
            return
        entry = {"level": "ERROR", "event": error_event, "reason": str(exc)}
        if _is_unreachable(exc):
            verdict, minutes = self._prowlarr_outages.failed(job)
            if verdict is None:
                return                      # already reported for this outage
            if verdict == "warn":
                entry = {"level": "WARNING", "event": "prowlarr_unreachable", "job": job,
                         "reason": str(exc),
                         "note": "tried again on the next scan; an error is logged if "
                                 "Prowlarr is still unreachable after "
                                 f"{ProwlarrOutages.GRACE_S // 60} minutes"}
            else:
                entry["reason"] = f"Prowlarr unreachable for {minutes} minutes: {exc}"
        try:
            self._state.write_log(entry)
        except Exception as db_exc:
            print(f"DB logging failed ({job}): {db_exc}", file=sys.stderr)

    def _notify_ai_rejected(self, config, verdict):
        """
        Tell somebody. A rejected run is the one event where staying quiet is
        worst: scoring silently reverts to deterministic, nothing looks
        broken, and the model can keep failing for days unnoticed.
        """
        try:
            from core.notifier import Notifier
            body = ("Scoring run rejected and ignored: %s. Deterministic "
                    "scores were kept and auto-manage was skipped for this "
                    "cycle." % verdict.get("reason"))
            # Recorded as a system notice regardless of whether a push goes
            # out. The push depends on 'error' being in notify_on; the fact
            # that a scoring run was thrown away should not.
            if self._state:
                self._state.record_notice(
                    "system", "ai_scoring_rejected",
                    "AI scoring run rejected", body, "recorded",
                    "mean deviation %s, %s%% scored zero, %s indexers" % (
                        verdict.get("mean_deviation"),
                        round(100 * (verdict.get("zero_fraction") or 0)),
                        verdict.get("n")))
            Notifier(config, state=self._state).notify_error("AI scoring", body)
        except Exception as exc:
            log.warning("Could not send the AI-rejection notification: %s", exc)

    def _maybe_reorder(self):
        """
        If Prowlarr scoring is enabled and reorder_interval_hours has elapsed
        since the last reorder, run one.

        Returns (scored, ai_rejected). `scored` is the scored list when it
        rescored, so the caller can run auto-manage against those numbers
        instead of scoring all over again, or None when no reorder was due or
        something went wrong -- the caller treats None as "score it yourself".
        `ai_rejected` is True when the AI pass ran and was thrown out, which
        means no auto-manage decision should be made from this cycle at all.

        Best-effort: any failure is logged and never affects the scan loop.
        """
        try:
            from core.config import load_config
            config = load_config(self.config_path)
            if not config.prowlarr.enabled:
                return None, False

            # BUG-17: _state can be None (config/DB unavailable at startup).
            # Passing None into IndexerScorer raised AttributeError which was
            # swallowed below with zero trace — reorder just never happened.
            if self._state is None:
                self._state = self._init_state()
            if self._state is None:
                import logging
                logging.getLogger("inspectarr").warning(
                    "Prowlarr auto-reorder skipped — state DB unavailable"
                )
                return None, False

            # BUG-20: recover last_reorder from the DB after a restart so the
            # reorder interval survives process restarts.
            if self.last_reorder is None:
                stored = self._state.get_app_state("last_prowlarr_reorder")
                if stored:
                    try:
                        self.last_reorder = datetime.fromisoformat(stored)
                    except ValueError:
                        pass

            interval_h = config.prowlarr.reorder_interval_hours
            now = datetime.now(timezone.utc)
            if self.last_reorder is not None:
                elapsed_h = (now - self.last_reorder).total_seconds() / 3600.0
                if elapsed_h < interval_h:
                    return None, False

            from core.prowlarr import ProwlarrClient
            from core.indexer_scorer import IndexerScorer
            from core.indexer_jobs import SCORING_LOCK
            # One scoring-and-reorder pass at a time: if "Rescore & reorder"
            # is running, this one waits for the next scan.
            if not SCORING_LOCK.acquire(blocking=False):
                return None, False
            try:
                result = self._reorder_locked(config, now, ProwlarrClient, IndexerScorer)
            finally:
                SCORING_LOCK.release()
            self._prowlarr_job_ok("reorder")
            return result
        except Exception as exc:
            self._prowlarr_job_failed("reorder", "prowlarr_auto_reorder_failed", exc)
        # Nothing usable to hand back -- the caller scores for itself.
        return None, False

    def _reorder_locked(self, config, now, ProwlarrClient, IndexerScorer):
        """The reorder itself, run while holding SCORING_LOCK. Errors go to
        _maybe_reorder, which logs them."""
        prowlarr = ProwlarrClient(config.prowlarr.url, config.prowlarr.api_key)
        scorer   = IndexerScorer(prowlarr, self._state, config.prowlarr)
        scored   = scorer.score_all(skip_ai=False)   # rescore (with AI if configured) before auto-reorder
        verdict  = getattr(scorer, "last_ai_verdict", None)
        rejected = bool(verdict and not verdict.get("accepted"))
        if rejected:
            self._state.write_log({
                "level": "ERROR", "event": "ai_scoring_rejected",
                "reason": verdict.get("reason"),
                "mean_deviation": verdict.get("mean_deviation"),
                "zero_fraction": verdict.get("zero_fraction"),
                "indexers": verdict.get("n"),
            })
            self._notify_ai_rejected(config, verdict)
        # The order comes from this pass's scores, not whatever is stored by
        # the time the reorder runs.
        changed  = scorer.reorder(scored)
        self.last_reorder = now
        self._state.set_app_state("last_prowlarr_reorder", now.isoformat())
        self._state.write_log({
            "level": "INFO", "event": "prowlarr_auto_reorder",
            "indexers_moved": changed,
        })
        return scored, rejected

    def _maybe_summary(self):
        """
        If notifications.summary is enabled and enough time has elapsed since
        the last summary, generate and send one. Best-effort.
        """
        try:
            from core.config import load_config
            config = load_config(self.config_path)
            if not config.notifications.summary.enabled:
                return
            if self._state is None:
                return

            # Check timing — daily = 24h, weekly = 168h
            schedule = config.notifications.summary.schedule
            interval_h = 168 if schedule == "weekly" else 24
            now = datetime.now(timezone.utc)

            stored = self._state.get_app_state("last_log_summary")
            if stored:
                try:
                    last = datetime.fromisoformat(stored)
                    elapsed_h = (now - last).total_seconds() / 3600.0
                    if elapsed_h < interval_h:
                        return
                except ValueError:
                    pass

            from core.summarizer import LogSummarizer
            summarizer = LogSummarizer(config, state=self._state)
            sent = summarizer.generate_and_send(self._state)
            if sent:
                self._state.set_app_state("last_log_summary", now.isoformat())

        except Exception as exc:
            if self._state:
                try:
                    self._state.write_log({
                        "level": "ERROR",
                        "event": "log_summary_failed",
                        "reason": str(exc),
                    })
                except Exception as db_exc:
                    print(f"DB logging failed (log_summary): {db_exc}", file=sys.stderr)

    def _get_interval(self) -> int:
        try:
            from core.config import load_config
            config = load_config(self.config_path)
            return config.scanning.polling.interval_seconds
        except Exception:
            return 300
