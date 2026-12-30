"""
What Inspectarr remembers about a torrent between scans, using the real
Scanner and database with stand-ins for the download client and the arr.

  * A release someone let go (or kept paused) stays decided.
  * A deleted torrent that comes back is checked again.
  * If the arr is down when a torrent is deleted, it is blocklisted later.
  * A torrent whose file list isn't there yet is counted, so it gets another look.
"""
import copy
import logging

import pytest
import requests

from core import scanner as scanner_module
from core.config import _parse_config
from core.scanner import Scanner
from core.state import StateManager
from tests.conftest import BASE_CONFIG
from tests.fakes import FakeTorrentClient

A = "a" * 40
EXE = [{"name": "Show/setup.exe", "size": 1000}]


class Client(FakeTorrentClient):
    def __init__(self):
        super().__init__()
        self.files = {}

    def add(self, h=A, files=None):
        self.torrents.append({"hash": h, "name": "Show", "category": "tv-sonarr", "state": "downloading"})
        self.files[h] = EXE if files is None else files

    def get_torrent_files(self, h):
        return self.files[h]

    def delete_torrent(self, h, **kwargs):
        self.torrents = [t for t in self.torrents if t["hash"] != h]
        return True

    def ensure_deleted(self, h, delete_files=True, **kwargs):
        self.delete_torrent(h)
        return True, "deleted_here"

    def holds(self, h=A):
        return any(t["hash"] == h for t in self.torrents)


class Arr:
    MEDIA_HISTORY_VERIFIED = False

    def __init__(self):
        self.down, self.route, self.blocklisted = False, (True, "history"), []

    def blocklist_with_route(self, h):
        if self.down:
            raise requests.ConnectionError("connection refused")
        self.blocklisted.append(h)
        return self.route


class Notes:
    def __init__(self):
        self.sent = []

    def __getattr__(self, name):
        return lambda *a, **k: self.sent.append((name,) + a)

    def count(self, name):
        return sum(1 for s in self.sent if s[0] == name)


@pytest.fixture
def make(tmp_path, monkeypatch):
    def build(mode="automatic", **remediation):
        raw = copy.deepcopy(BASE_CONFIG)
        raw["prowlarr"]["enabled"] = False
        raw["remediation"].update({"operating_mode": mode, "remediate_at": "LOW", **remediation})
        s = Scanner.__new__(Scanner)
        s.config, s.log, s._scan_id = _parse_config(raw), logging.getLogger("test"), None
        s.state = StateManager(str(tmp_path / "s.db"), str(tmp_path / "l"), 30)
        s.qbit, s.notifier, s.arr = Client(), Notes(), Arr()
        monkeypatch.setattr(scanner_module, "_build_arr_client", lambda app, cfg: s.arr)
        return s
    return build


def _due(s, table, column):
    s.state._db.execute(f"UPDATE {table} SET {column} = '2020-01-01T00:00:00+00:00'")
    s.state._db.commit()


# --- a decision sticks -----------------------------------------------------------

@pytest.mark.parametrize("status", ["released", "kept"])
def test_a_decided_release_is_not_held_again(make, status):
    s = make("quarantine")
    s.qbit.add()
    s.run_scan()
    assert s.state.has_active_quarantine(A)
    s.state.resolve_quarantine(A, status, "by the user")
    for _ in range(3):
        s.run_scan()
    assert not s.state.has_active_quarantine(A)
    assert s.notifier.count("notify_quarantine") == 1


def test_a_hold_released_by_its_timer_stays_released(make):
    s = make("quarantine", quarantine_timeout_minutes=5)
    s.qbit.add()
    s.run_scan()
    _due(s, "quarantine", "expires_at")
    assert s.process_quarantine_timeouts() == 1
    s.run_scan()
    assert not s.state.has_active_quarantine(A)


def test_a_decision_holds_in_automatic_mode_too(make):
    s = make("automatic", remediate_at="CRITICAL", severity_overrides={".exe": "HIGH"})
    s.qbit.add()
    s.run_scan()
    s.state.resolve_quarantine(A, "released", "by the user")
    s.config.remediation.remediate_at = "LOW"
    s.run_scan()
    assert s.qbit.holds()


def test_a_hold_undone_by_watch_only_is_not_a_decision(make):
    # Watch only lets go of holds because it holds nothing, not because anyone
    # looked. Back in automatic, the torrent is judged as usual.
    s = make("quarantine", quarantine_timeout_minutes=5, quarantine_timeout_action="remediate")
    s.qbit.add()
    s.run_scan()
    _due(s, "quarantine", "expires_at")
    s.config.remediation.operating_mode = "monitor"
    s.process_quarantine_timeouts()
    s.config.remediation.operating_mode = "automatic"
    s.run_scan()
    assert not s.qbit.holds()


def test_a_release_that_had_left_the_client_is_not_a_decision(make):
    s = make("quarantine")
    s.qbit.add()
    s.run_scan()
    s.state.resolve_quarantine(A, "released", s.state.VANISHED)
    s.run_scan()
    assert s.state.has_active_quarantine(A)


# --- a deleted torrent that comes back ----------------------------------------------

def test_a_deleted_torrent_that_comes_back_is_deleted_again(make):
    s = make()
    s.qbit.add()
    assert s.run_scan()["actioned"] == 1
    s.qbit.add()
    assert s.run_scan()["actioned"] == 1
    assert not s.qbit.holds()


def test_a_stale_list_does_not_act_twice_in_one_scan(make):
    s = make()
    s.config.rules.append(copy.deepcopy(s.config.rules[0]))
    s.qbit.add()
    stale = list(s.qbit.torrents)
    s.qbit.get_torrents_by_category = lambda c: stale
    assert s.run_scan()["actioned"] == 1
    assert s.arr.blocklisted == [A]


# --- the arr is down when a torrent is deleted -------------------------------------------

def test_blocklisted_later_when_the_arr_was_down(make):
    s = make()
    s.qbit.add()
    s.arr.down = True
    s.run_scan()
    assert not s.qbit.holds() and s.arr.blocklisted == []
    assert s.state.count_pending_blocklists() == 1

    _due(s, "pending_blocklists", "next_attempt")
    assert s.process_pending_blocklists() == 0          # still down: kept, tried later
    assert s.state.count_pending_blocklists() == 1

    s.arr.down = False
    assert s.process_pending_blocklists() == 0          # not due yet
    _due(s, "pending_blocklists", "next_attempt")
    assert s.process_pending_blocklists() == 1
    assert s.arr.blocklisted == [A]
    assert s.state.count_pending_blocklists() == 0
    row = s.state._db.execute("SELECT arr_success FROM processed_hashes").fetchone()
    assert row["arr_success"] == 1


@pytest.mark.parametrize("route,left", [((True, "untracked"), 0), ((False, "history"), 1)])
def test_only_a_real_blocklist_is_recorded_as_one(make, route, left):
    # The arr doesn't know the release: done, but not "blocklisted".
    # The arr refused: tried again later.
    s = make()
    s.qbit.add()
    s.arr.down = True
    s.run_scan()
    s.arr.down, s.arr.route = False, route
    _due(s, "pending_blocklists", "next_attempt")
    assert s.process_pending_blocklists() == 0
    assert s.state.count_pending_blocklists() == left
    assert s.state._db.execute("SELECT arr_success FROM processed_hashes").fetchone()[0] == 0
    assert not any(e["event"] == "blocklisted_later" for e in s.state.read_events()[0])


def test_nothing_is_blocklisted_while_watching_only(make):
    s = make()
    s.qbit.add()
    s.arr.down = True
    s.run_scan()
    s.arr.down = False
    s.config.remediation.operating_mode = "monitor"
    _due(s, "pending_blocklists", "next_attempt")
    assert s.process_pending_blocklists() == 0
    assert s.arr.blocklisted == [] and s.state.count_pending_blocklists() == 1


def test_a_blocklist_is_given_up_after_a_week_and_says_so(make):
    s = make()
    s.arr.down = True
    s.state.queue_blocklist(A, "Show", "sonarr", "down")
    _due(s, "pending_blocklists", "next_attempt")
    _due(s, "pending_blocklists", "created_at")
    s.process_pending_blocklists()
    assert s.state.count_pending_blocklists() == 0
    assert s.notifier.count("notify_error") == 1


def test_abort_still_keeps_the_torrent_and_queues_a_retry(make):
    s = make()
    s.config.on_arr_failure = "abort"
    s.qbit.add()
    s.arr.down = True
    s.run_scan()
    assert s.qbit.holds() and s.state.has_active_retry(A)
    assert s.state.count_pending_blocklists() == 0


def test_a_timer_deletion_is_blocklisted_later_too(make):
    s = make("quarantine", quarantine_timeout_minutes=5, quarantine_timeout_action="remediate")
    s.qbit.add()
    s.run_scan()
    _due(s, "quarantine", "expires_at")
    s.config.remediation.operating_mode = "automatic"
    s.arr.down = True
    s.process_quarantine_timeouts()
    assert not s.qbit.holds() and s.state.count_pending_blocklists() == 1


# --- no file list yet ---------------------------------------------------------------------

def test_a_torrent_without_a_file_list_is_counted(make):
    s = make()
    s.qbit.add(files=[])
    stats = s.run_scan()
    assert stats["no_file_list"] == 1 and stats["flagged"] == 0
    s.qbit.files[A] = EXE
    stats = s.run_scan()
    assert stats["no_file_list"] == 0 and stats["actioned"] == 1
