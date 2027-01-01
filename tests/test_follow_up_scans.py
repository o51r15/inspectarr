"""
With the schedule off, only Sonarr/Radarr notices start a scan. The scheduler
then arranges its own next look whenever something is still open: a torrent
with no file list yet, a retry, a hold with a timer, a blocklist to finish, or
a notice that came in while a scan was running.
"""
from datetime import datetime, timedelta, timezone

import pytest

from ui.scheduler import Scheduler


class State:
    def __init__(self, due=None):
        self.due, self.cases = due, self

    def next_due(self, **limits):
        return self.due


@pytest.fixture
def scheduler(monkeypatch):
    s = Scheduler("/nonexistent.db")
    s._state = State()
    s.armed = []
    monkeypatch.setattr(s, "_start_timer", lambda seconds: s.armed.append(seconds))
    monkeypatch.setattr(s, "_is_polling_enabled", lambda: False)
    monkeypatch.setattr(s, "_follow_up_settings", lambda: {"webhooks": True, "dry_run": False, "watching": False})
    return s


def _in(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def test_nothing_open_means_no_extra_scan(scheduler):
    scheduler._arrange_follow_up({"no_file_list": 0})
    assert scheduler.armed == []


def test_a_missing_file_list_is_looked_at_again_less_and_less_often(scheduler):
    for _ in range(8):
        scheduler._arrange_follow_up({"no_file_list": 1})
    assert scheduler.armed == [120, 240, 480, 960, 1920, 3600, 3600, 3600]
    scheduler._arrange_follow_up({"no_file_list": 0})
    scheduler._arrange_follow_up({"no_file_list": 1})
    assert scheduler.armed[-1] == 120


def test_a_new_grab_starts_the_waits_again(scheduler, monkeypatch):
    for _ in range(4):
        scheduler._arrange_follow_up({"no_file_list": 1})
    scheduler._scanning = True
    scheduler.trigger(new_grab=True)
    scheduler._notice_waiting = False
    scheduler._arrange_follow_up({"no_file_list": 1})
    assert scheduler.armed[-1] == 120


def test_a_retry_or_timer_gets_its_scan(scheduler):
    scheduler._state = State(_in(10))
    scheduler._arrange_follow_up({})
    assert 590 <= scheduler.armed[-1] <= 600


def test_an_overdue_item_waits_five_minutes_and_a_far_one_at_most_an_hour(scheduler):
    scheduler._state = State(_in(-30))
    scheduler._arrange_follow_up({})
    scheduler._state = State(_in(600))
    scheduler._arrange_follow_up({})
    assert scheduler.armed == [300, 3600]


def test_a_notice_during_a_scan_gets_its_own_scan(scheduler):
    scheduler._scanning = True
    assert scheduler.trigger(new_grab=True) is False
    scheduler._arrange_follow_up({})
    assert scheduler.armed == [60]
    scheduler._arrange_follow_up({})
    assert scheduler.armed == [60]                      # once per notice


def test_a_scan_that_could_not_reach_the_client_is_repeated(scheduler):
    scheduler._arrange_follow_up({"client_down": True})
    scheduler._arrange_follow_up(None)                  # it failed outright
    assert scheduler.armed == [120, 240]


def test_someone_who_scans_by_hand_gets_no_extra_looks(scheduler, monkeypatch):
    monkeypatch.setattr(scheduler, "_follow_up_settings", lambda: {"webhooks": False, "dry_run": False, "watching": False})
    scheduler._arrange_follow_up({"no_file_list": 1})
    scheduler._arrange_follow_up(None)
    assert scheduler.armed == []
    scheduler._state = State(_in(10))                   # a hold with a timer still ends on time
    scheduler._arrange_follow_up({})
    assert len(scheduler.armed) == 1


def test_a_real_scan_arranges_the_follow_up(app, config_path, fake_client, monkeypatch):
    """The whole path: settings, scan, count, timer."""
    from tests.conftest import read_config, write_config
    data = read_config(config_path)
    data.setdefault("scanning", {}).update(
        {"polling": {"enabled": False}, "webhooks": {"enabled": True, "scan_delay_seconds": 60}})
    write_config(config_path, data)
    import core.scanner
    monkeypatch.setattr(core.scanner, "build_torrent_client", lambda cfg: fake_client)
    fake_client.torrents = [{"hash": "a" * 40, "name": "n", "category": "tv-sonarr", "state": "metaDL"}]
    monkeypatch.setattr(type(fake_client), "get_torrent_files", lambda self, h: [])
    s, armed = app.config["SCHEDULER"], []
    monkeypatch.setattr(s, "_start_timer", armed.append)
    s._execute_scan()
    assert armed == [120]


def test_nothing_is_arranged_while_paused(scheduler):
    scheduler._state.get_app_state = lambda key: "1"
    scheduler._arrange_follow_up({"no_file_list": 1})
    assert scheduler.armed == []


def test_a_running_schedule_needs_no_follow_ups(scheduler, monkeypatch):
    monkeypatch.setattr(scheduler, "_is_polling_enabled", lambda: True)
    scheduler.running = True
    scheduler._arrange_follow_up({"no_file_list": 3})
    assert scheduler.armed == []


def test_next_due_reads_every_open_item(tmp_path):
    from core.cases import HELD, NOTED, REMOVED, REMOVING, WAITING, Case
    from core.state import StateManager
    cases = StateManager(str(tmp_path / "s.db"), str(tmp_path / "l"), 30).cases
    cases.save(Case("n", NOTED))
    assert cases.next_due() is None
    cases.save(Case("a", REMOVED, blocked=WAITING, block_next=_in(30)))
    cases.save(Case("b", REMOVING, next_try=_in(20)))
    cases.save(Case("c", HELD, expires_at=_in(40)))
    first = cases.next_due()
    assert first == cases.get("b").next_try
    # Watching only: nothing is deleted or blocked, but holds do end.
    assert cases.next_due(watching=True) == cases.get("c").expires_at
    assert cases.next_due(dry_run=True) is None
