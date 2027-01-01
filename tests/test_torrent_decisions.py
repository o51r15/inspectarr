"""
What Inspectarr remembers about a torrent between scans.

  * A release someone let go (or kept paused) stays decided.
  * A deleted torrent that comes back is checked again.
  * If the arr is down when a torrent is deleted, it is blocklisted later.
  * A torrent whose file list isn't there yet is counted, so it gets another look.
"""
import pytest

from core.cases import GAVE_UP, REMOVED, UNKNOWN, WAITING
from tests.world import HOUR, World

BAD = "setup.exe"
DAY = 24 * HOUR


@pytest.fixture
def world(app, config_path, monkeypatch):
    return World(app, config_path, monkeypatch)


def _case(world, h):
    return world.app.config["STATE"].cases.get(h)


# --- a decision sticks -----------------------------------------------------------

def test_a_decision_holds_when_the_rules_get_stricter(world):
    world.mode("automatic", remediate_at="CRITICAL")
    world.settings(lambda s: s.update(rules=[world.rule(bad_extensions=[".rar"])]))
    h = world.client.add("Show", "part.rar")
    world.scan()
    world.click(h, "release")
    world.mode("automatic", remediate_at="LOW")
    world.scan(3)
    assert world.client.names() == ["Show"] and world.waiting_for_review() == []


def test_a_hold_undone_by_watch_only_is_not_a_decision(world):
    # Watch only lets go of holds because it holds nothing, not because anyone
    # looked. Back in automatic, the torrent is judged as usual.
    world.mode("quarantine", quarantine_timeout_minutes=5, quarantine_timeout_action="remediate")
    world.client.add("Show", BAD)
    world.scan()
    world.mode("monitor")
    world.later(6)
    world.scan()
    assert world.client.names() == ["Show"] and world.waiting_for_review() == []
    world.mode("automatic")
    world.scan()
    assert world.client.names() == []


def test_releasing_one_that_had_left_the_client_is_not_a_decision(world):
    world.mode("quarantine")
    h = world.client.add("Show", BAD)
    world.scan()
    world.client.remove(h, True)
    assert "no longer" in world.click(h, "release")["message"]
    assert world.client.add("Show", BAD) == h
    world.scan()
    assert world.waiting_for_review() == ["Show"]


# --- the arr is down when a torrent is deleted -------------------------------------------

def _deleted_while_down(world):
    h = world.client.add("Show", BAD)
    world.sonarr.grab(h)
    world.sonarr.down = True
    world.scan()
    assert world.client.names() == [] and world.sonarr.blocklist == []
    assert _case(world, h).blocked == WAITING
    return h


def test_blocklisted_as_soon_as_the_arr_answers_and_the_history_says_so(world):
    h = _deleted_while_down(world)
    world.later(HOUR)
    world.scan()
    assert _case(world, h).blocked == WAITING              # still down: kept
    world.sonarr.down = False
    world.scan()
    assert world.sonarr.blocklist == []                    # not its turn yet
    world.later(6 * HOUR)
    world.scan(2)
    assert world.sonarr.blocklist == [h] and _case(world, h).state == REMOVED
    st = world.app.config["STATE"]
    assert st.get_inspections(limit=1)[0]["arr_success"] == 1
    assert sum(e["event"] == "blocklisted_later" for e in st.read_events()[0]) == 1


def test_only_a_real_blocklist_is_recorded_as_one(world):
    h = _deleted_while_down(world)
    world.sonarr.down = False
    world.sonarr.queue.clear()
    world.sonarr.history.clear()                           # it has forgotten the release
    world.later(6 * HOUR)
    world.scan()
    assert _case(world, h).blocked == UNKNOWN and world.sonarr.blocklist == []
    st = world.app.config["STATE"]
    assert st.get_inspections(limit=1)[0]["arr_success"] != 1
    assert not any(e["event"] == "blocklisted_later" for e in st.read_events()[0])


def test_a_blocklist_is_given_up_after_a_week_and_says_so(world):
    h = _deleted_while_down(world)
    for _ in range(3):
        world.later(8 * DAY)
        world.scan()
    assert _case(world, h).blocked == GAVE_UP
    assert [a for a in world.alerts("error") if "Never" in a] == ["Never blocklisted in sonarr: Show"]


def test_a_timer_deletion_is_blocklisted_later_too(world):
    world.mode("quarantine", quarantine_timeout_minutes=5, quarantine_timeout_action="remediate")
    h = world.client.add("Show", BAD)
    world.sonarr.grab(h)
    world.scan()
    world.mode("automatic")
    world.sonarr.down = True
    world.later(6)
    world.scan()
    assert world.client.names() == [] and _case(world, h).blocked == WAITING


# --- no file list yet ---------------------------------------------------------------------

def test_a_torrent_without_a_file_list_is_counted(world):
    h = world.client.add("Show", BAD)
    files, world.client.torrents[h]["files"] = world.client.torrents[h]["files"], []
    world.settings(lambda s: s["scanning"].update(webhooks={"enabled": True}))
    armed, s = [], world.app.config["SCHEDULER"]
    s._start_timer = armed.append
    world.scan()
    assert world.client.names() == ["Show"] and armed == [120]
    world.client.torrents[h]["files"] = files
    world.scan()
    assert world.client.names() == []
