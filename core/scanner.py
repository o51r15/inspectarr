"""
core/scanner.py -- one scan: list, decide, act.

Deciding is core/decide.py, acting core/actions.py, remembering core/cases.py.
"""
import logging
import uuid
from datetime import datetime, timezone

from . import cases as c
from . import decide as d
from . import severity as sev
from .actions import Actions, Refused
from .cases import Case
from .config import AppConfig
from .decide import Policy, Verdict
from .notifier import Notifier
from .state import StateManager
from .torrent_client import TorrentClientError, build_torrent_client


def _get_logger(level: str) -> logging.Logger:
    logger = logging.getLogger("inspectarr")
    if not logger.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(h)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    return logger


class Scanner:
    def __init__(self, config: AppConfig, state: StateManager = None):
        self.config = config
        self.log = _get_logger(config.logging.level)
        self.state = state or StateManager(
            db_path=config.state.db_file, log_path=config.logging.log_file,
            retention_days=config.logging.retention_days)
        self.cases = self.state.cases
        self.policy = Policy.of(config)
        self.client = build_torrent_client(config)
        self.notifier = Notifier(config, state=self.state)
        self.actions = Actions(config, self.state, self.client, self.notifier)

    def startup(self):
        """Once, when the app or the command starts: log it and say so."""
        self.log.info("inspectarr starting up")
        self.log.info(f"Operating mode: {sev.describe_mode(self.policy.mode)}")
        self.state.write_log({
            "level": "INFO", "event": "startup", "dry_run": self.config.dry_run,
            "operating_mode": self.policy.mode, "rules_loaded": len(self.config.rules)})
        self.notifier.notify_startup(len(self.config.rules), self.config.dry_run)

    # --- the scan ------------------------------------------------------------------------
    def run_scan(self, retry_now: bool = False) -> dict:
        """
        Everything that is due, in one go. retry_now: also the deletions that
        are waiting for their next try.
        """
        self.actions.scan_id = str(uuid.uuid4())
        stats = {"torrents_checked": 0, "flagged": 0, "actioned": 0, "last_flagged": None,
                 # No file list yet (a magnet still finding its peers): the
                 # scheduler uses this to look again when nothing else would.
                 "no_file_list": 0, "client_down": False}
        torrents = self._list(stats)
        if not stats["client_down"]:
            self._timers()
            self._check_all(torrents, stats, retry_now)
            self._left(torrents)
        jobs = [self.actions.block_waiting, self.actions.tracking.process_replacement_watches, self._tidy_history]
        if self._complete and torrents:
            # What isn't in the list counts as gone, so only after a whole
            # list. A client that is starting up lists nothing at all.
            jobs.append(lambda: self._tidy(set(torrents)))
        for job in jobs:
            try:
                job()
            except Exception as exc:
                self.log.error(f"After the scan: {exc}")
        self.state.write_log({"level": "INFO", "event": "scan_complete", **stats})
        self.notifier.flush_digest()
        return stats

    def _list(self, stats: dict) -> dict[str, dict]:
        """Every torrent in a category that has a rule, once, by hash."""
        torrents, self._complete = {}, False
        problems = 0
        for category in dict.fromkeys(r.category for r in self.config.rules):
            problem = f"qbit_fetch:{category}"
            try:
                found = self.client.get_torrents_by_category(category)
            except TorrentClientError as exc:
                # It isn't answering at all, and the client code already rode
                # out a short outage. The other categories would fail as well.
                stats["client_down"] = True
                self.log.error(f"Torrent client unreachable, scan skipped: {exc}")
                self.state.write_log({"level": "WARNING", "event": "scan_skipped_client_down",
                                      "client": self.config.torrent_client, "reason": str(exc)})
                self._tell_once("client_down", "Torrent client unreachable -- scan skipped", str(exc))
                return torrents
            except Exception as exc:
                self.log.error(f"Failed to list category '{category}': {exc}")
                self.state.write_log({"level": "ERROR", "event": "qbit_fetch_failed",
                                      "category": category, "reason": str(exc)})
                self._tell_once(problem, f"Category fetch failed: {category}", str(exc))
                problems += 1
                continue
            self.state.set_error_state("client_down", None)
            self.state.set_error_state(problem, None)
            for t in found:
                torrents.setdefault(t["hash"], dict(t, category=category))
        self._complete = not problems
        return torrents

    def _tell_once(self, problem: str, title: str, reason: str) -> None:
        if self.state.get_error_state(problem) != reason:
            self.notifier.notify_error(title, reason)
            self.state.set_error_state(problem, reason)

    def _check_all(self, torrents: dict, stats: dict, retry_now: bool) -> None:
        """Decide about all of them first, then act: only then is it clear
        whether this scan wants to delete too much."""
        known, at, removals = self.cases.all(), c.now(), []
        for h, torrent in torrents.items():
            stats["torrents_checked"] += 1
            name, case = torrent.get("name") or h, known.get(h)
            if case and case.state == c.REMOVING and retry_now:
                case.next_try = None
            if not d.needs_a_look(case, self.policy, at):
                continue
            try:
                files = self.client.get_torrent_files(h)
                if not files:
                    self.log.info(f"  No file list yet, will look again: {name}")
                    stats["no_file_list"] += 1
                    continue
                rules = [r for r in self.config.rules if r.category == torrent["category"]]
                verdict = d.judge(files, rules, self.policy)
                decision = d.decide(verdict, self.policy)
                if verdict is None:
                    if case and case.state in (c.NOTED, c.REMOVING):
                        self.actions.forget(case, "no rule catches it any more")
                    self.actions.tracking.clean(h, name, rules[0].app)
                    continue
                if case is None or case.state in c.OVER:
                    # New, or back after it was gone: counted from zero.
                    case = Case(h, c.NOTED)
                case.name = name
                if decision.step == d.REMOVE:
                    removals.append((case, verdict))
                elif decision.step == d.HOLD:
                    self._caught(case, verdict, stats)
                    self.actions.hold(case, verdict, decision.why)
                elif self.actions.note(case, verdict, decision):
                    self._caught(case, verdict, stats)
            except Exception as exc:
                self._one_failed(name, h, exc)
        self._remove_all(removals, stats)

    def _remove_all(self, removals: list[tuple[Case, Verdict]], stats: dict) -> None:
        fresh = [r for r in removals if r[0].state != c.REMOVING]      # the rest was decided before
        stop = d.too_many(len(fresh), self.policy)
        if stop:
            self._too_many(len(fresh))
        for case, verdict in removals:
            first = case.state != c.REMOVING
            if first:
                self._caught(case, verdict, stats)
            try:
                if first and stop:
                    self.actions.hold(case, verdict, "too many deletions in one scan", stopped=True)
                elif self.actions.remove(case, verdict):
                    stats["actioned"] += 1
            except Exception as exc:
                self._one_failed(case.name, case.hash, exc)

    def _too_many(self, count: int) -> None:
        reason = (f"{count} downloads would have been deleted in one scan; the limit is {self.policy.limit}. "
                  f"That is usually a rule that matches too much. "
                  f"Nothing was deleted: they are paused and wait for your decision.")
        self.log.warning(reason)
        self.state.write_log({"level": "WARNING", "event": "deletion_limit", "reason": reason,
                              "count": count, "limit": self.policy.limit})
        self.notifier.notify_error("Stopped: too many deletions at once", reason)

    def _caught(self, case: Case, verdict: Verdict, stats: dict) -> None:
        """Something new was found (not: the same thing again)."""
        self.log.info(f"FLAGGED [{verdict.rule.name}] {case.name} | bad: {verdict.bad_files} | "
                      f"risk={sev.explain(verdict.level, verdict.assessment['counts'])} | mode={self.policy.mode}")
        stats["flagged"] += 1
        stats["last_flagged"] = {"torrent_name": case.name, "rule": verdict.rule.name,
                                 "timestamp": datetime.now(timezone.utc).isoformat()}
        self.actions.tracking.caught(case.hash, case.name, verdict.rule.name, case.inspection_id)

    def _one_failed(self, name: str, h: str, exc: Exception) -> None:
        """One torrent that goes wrong must not stop the others."""
        self.log.error(f"  Unexpected error with '{name}': {exc}")
        self.state.write_log({"level": "ERROR", "event": "evaluation_error", "torrent_name": name,
                              "hash": h, "reason": str(exc)})

    # --- what isn't in the list ----------------------------------------------------------
    def _timers(self) -> None:
        step = d.timer_ran_out(self.policy)
        at = c.now()
        expired = [case for case in self.cases.held() if case.expired(at)]
        if step == d.LEAVE or not expired:
            return
        why = f"{self.policy.mode} mode doesn't delete by itself"
        if step == d.REMOVE and d.too_many(len(expired), self.policy):
            step, why = d.STOP_CLOCK, "too many deletions in one scan"
            self._too_many(len(expired))
        for case in expired:
            try:
                if step == d.REMOVE:
                    self.actions.remove(case, by="timer")
                elif step == d.STOP_CLOCK:
                    self.actions.stop_clock(case, why)
                else:
                    self.actions.let_go(case, "watching" if self.policy.watching else "timer")
            except Refused as exc:
                self.log.warning(f"  {case.name}: {exc}")
            except Exception as exc:
                self._one_failed(case.name, case.hash, exc)

    def _left(self, torrents: dict) -> None:
        """Held or waiting for deletion, but not in any category with a rule:
        gone from the client, or moved by hand to another category."""
        if self.policy.dry_run:
            return
        missing = [x for x in self.cases.held() + self.cases.removing() if x.hash not in torrents]
        if not missing or not self.client.get_all_torrents():
            return                       # a client that is starting up lists nothing at all
        for case in missing:
            if not self.client.get_all_torrents(case.hash):
                self.actions.left_by_itself(case)
            elif case.state == c.REMOVING:
                self.actions.forget(case, "moved to a category without a rule")

    def _tidy_history(self) -> None:
        self.state.retention_days = self.config.logging.retention_days
        self.state.prune_old_records()

    def _tidy(self, present: set[str]) -> None:
        self.cases.prune(self.config.logging.retention_days, present)
        self.state.prune_seen(present)
