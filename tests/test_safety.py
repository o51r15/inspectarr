"""
What Inspectarr may and may not do to your downloads.

Each test is one rule, checked from the outside (see tests/world.py): the
whole app runs, and what counts is what the download client and Sonarr were
told and what is left afterwards. tests/break_it.py proves the tests work by
breaking the app on purpose.
"""
import pytest

from tests.world import HOUR, World

GOOD, BAD, ARCHIVE = "movie.mkv", "setup.exe", "part1.rar"        # .exe is CRITICAL, .rar LOW here
CLIENTS = ["qbittorrent", "transmission", "deluge"]
DELETE = {"qbittorrent": "delete", "transmission": "torrent_remove", "deluge": "remove_torrent"}


@pytest.fixture
def world(app, config_path, monkeypatch):
    return World(app, config_path, monkeypatch)


@pytest.fixture(params=CLIENTS)
def any_client(request, app, config_path, monkeypatch):
    w = World(app, config_path, monkeypatch, request.param)
    w.kind = request.param
    return w


# --- a bad release is removed, and only that one ---------------------------------------

def test_a_bad_release_goes_with_its_data_and_nothing_else_does(any_client):
    w = any_client
    bad = w.client.add("Fake.Show", GOOD, BAD)
    w.client.add("Real.Show", GOOD)
    w.client.add("Holiday.Videos", BAD, category="private")       # no rule for this category
    assert w.scan()["actioned"] == 1
    assert w.client.names() == ["Holiday.Videos", "Real.Show"]
    assert w.client.data_on_disk == {"Holiday.Videos", "Real.Show"}
    assert len(w.client.changes) == 1 and w.client.changes[0][:2] == (DELETE[w.kind], "Fake.Show")
    assert bad and w.alerts("action") == ["Fake.Show"]


def test_every_client_can_hold_and_let_go(any_client):
    w = any_client
    w.mode("quarantine")
    h = w.client.add("Fake.Show", BAD)
    w.scan()
    assert w.client.torrents[h]["state"] == "stoppedDL"
    assert w.click(h, "release")["ok"]
    assert w.client.torrents[h]["state"] == "downloading"


def test_a_clean_download_is_never_touched(world):
    world.client.add("Real.Show", GOOD, ("sample.mkv", 1000), "readme.nfo")
    world.scan(3)
    assert world.told() == [] and world.sent == []


@pytest.mark.parametrize("conditions,files,caught", [
    ({"min_file_size_mb": 50}, [("tiny.mkv", 10 * 2 ** 20)], True),
    ({"min_file_size_mb": 50}, [("movie.mkv", 900 * 2 ** 20), ("sub.srt", 1000)], False),    # the largest file counts
    ({"bad_filename_patterns": [r"^password.*\.txt$"]}, [GOOD, "Password here.txt"], True),
    ({"bad_filename_patterns": [r"^password.*\.txt$"]}, [GOOD, "my password.txt"], False),
    ({"bad_extensions": [".exe"]}, [GOOD, "SETUP.EXE"], True),
    ({"bad_extensions": [".exe"]}, [GOOD, "about.exe.txt"], False),
    ({"bad_extensions": [".exe"], "match_mode": "primary"}, [GOOD, ("tool.exe", 1000)], False),
    ({"bad_extensions": [".exe"], "match_mode": "primary"}, [("movie.exe", 10 ** 10), GOOD], True),
])
def test_what_counts_as_bad(world, conditions, files, caught):
    world.settings(lambda d: d.update(rules=[world.rule(**conditions)]))
    world.client.add("A.Show", *files)
    world.scan()
    assert (world.client.names() == []) is caught


# --- blocking it in Sonarr or Radarr --------------------------------------------------------

def test_the_right_release_is_blocked_and_searched_again(world):
    others = [world.client.add(f"Real.Show.{i}", GOOD) for i in range(120)]    # two pages of queue
    for h in others:
        world.sonarr.grab(h)
    bad = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(bad)
    world.scan()
    assert world.sonarr.blocklist == [bad] and world.sonarr.searches == 1
    assert [c[0] for c in world.sonarr.changes] == ["DELETE"]      # found in the queue, on page two
    assert len(world.client.names()) == 120 and world.radarr.changes == []


def test_a_release_no_longer_in_the_queue_is_blocked_through_its_history(world):
    other, bad = world.client.add("Real.Show", GOOD), world.client.add("Fake.Show", BAD)
    world.sonarr.grab(other, queued=False)
    world.sonarr.grab(bad, queued=False)
    world.scan()
    assert world.sonarr.blocklist == [bad]
    assert world.client.names() == ["Real.Show"]                  # history can't remove it, so we did


def test_a_release_sonarr_leaves_in_the_client_is_removed_directly(world):
    bad = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(bad)
    world.sonarr.removes_from_client = False
    world.scan()
    assert world.client.names() == [] and world.sonarr.blocklist == [bad]


def test_a_release_added_by_hand_is_removed_without_bothering_sonarr(world):
    world.client.add("Fake.Show", BAD)
    world.scan()
    assert world.client.names() == [] and world.sonarr.changes == []


def test_each_rule_talks_to_its_own_app(world):
    world.settings(lambda d: (d["arrs"]["radarr"].update(enabled=True, url="http://radarr.test:7878", api_key="r"),
                              d.update(rules=[world.rule(), world.rule("Movies", "movies", "radarr")])))
    film = world.client.add("Fake.Movie", BAD, category="movies")
    world.radarr.grab(film)
    world.scan()
    assert world.radarr.blocklist == [film] and world.sonarr.changes == []


def test_two_rules_on_one_category_act_once(world):
    world.settings(lambda d: d.update(rules=[world.rule(), world.rule("Again")]))
    bad = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(bad, queued=False)
    world.scan(2)
    assert world.sonarr.blocklist == [bad] and len(world.client.changes) == 1


# --- watching only ---------------------------------------------------------------------------------

def _watch(world):
    world.mode("monitor")


def _dry_run(world):
    world.settings(lambda d: d.update(dry_run=True))


@pytest.mark.parametrize("only_watch", [_watch, _dry_run])
def test_watching_changes_nothing_anywhere(world, only_watch):
    only_watch(world)
    bad = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(bad)
    for _ in range(3):
        assert world.scan()["actioned"] == 0
        world.later(12 * HOUR)
    assert world.told() == [] and world.client.names() == ["Fake.Show"]
    assert world.alerts("dry_run") and world.alerts("action") == []


@pytest.mark.parametrize("only_watch", [_watch, _dry_run])
def test_switching_to_watching_stops_what_was_under_way(world, only_watch):
    # A failed deletion waits for its retry, and a blocklist for Sonarr.
    world.client.ignores_delete = True
    world.client.add("Stuck.Show", BAD)
    world.scan()
    world.client.ignores_delete = False
    world.sonarr.down = True
    gone = world.client.add("Gone.Show", BAD)
    world.scan()
    world.sonarr.down = False
    only_watch(world)
    before = list(world.told())
    for _ in range(3):
        world.later(7 * HOUR)
        world.scan()
    assert world.told() == before and "Stuck.Show" in world.client.names()
    assert gone not in world.sonarr.blocklist


def test_a_timer_does_nothing_during_a_dry_run(world):
    world.mode("quarantine", quarantine_timeout_minutes=60, quarantine_timeout_action="remediate")
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    world.mode("automatic")
    _dry_run(world)
    before = list(world.told())
    world.later(2 * HOUR)
    world.scan()
    assert world.told() == before and world.client.torrents[h]["state"] == "stoppedDL"
    world.settings(lambda d: d.update(dry_run=False))              # it was only waiting
    world.scan()
    assert world.client.names() == []


@pytest.mark.parametrize("args", [["--dry-run"], ["--dry-run", "--retry-now"]])
def test_a_dry_run_from_the_command_line_deletes_nothing(world, monkeypatch, args):
    import sys

    import inspectarr
    world.client.ignores_delete = True
    world.client.add("Stuck.Show", BAD)
    world.scan()
    world.client.ignores_delete = False
    world.client.add("New.Show", BAD)
    world.later(11)
    before = list(world.told())
    monkeypatch.setattr(sys, "argv", ["inspectarr.py", *args])
    try:
        inspectarr.main()
    except SystemExit as e:
        assert not e.code
    assert world.told() == before and world.client.names() == ["New.Show", "Stuck.Show"]


# --- how bad is bad enough ---------------------------------------------------------------------------

@pytest.mark.parametrize("floor,delete_from,exe,rar", [
    ("LOW", "LOW", "gone", "gone"),
    ("LOW", "HIGH", "gone", "held"),
    ("MEDIUM", "HIGH", "gone", "left"),
    ("MEDIUM", "CRITICAL", "gone", "left"),
])
def test_the_severity_bands(world, floor, delete_from, exe, rar):
    world.settings(lambda d: d.update(rules=[world.rule(bad_extensions=[".exe", ".rar"])]))
    world.mode("automatic", min_severity=floor, remediate_at=delete_from, severity_overrides={".rar": "LOW"})
    world.client.add("With.Exe", GOOD, BAD)
    world.client.add("With.Rar", GOOD, ARCHIVE)
    world.scan(2)
    held = world.waiting_for_review()

    def fate(name):
        return "gone" if name not in world.client.names() else "held" if name in held else "left"
    assert (fate("With.Exe"), fate("With.Rar")) == (exe, rar)
    assert sorted(c[0] for c in world.client.changes) == ["delete"] * (exe, rar).count("gone") + ["stop"] * (rar == "held")


# --- holding for review ----------------------------------------------------------------------------------

@pytest.fixture
def held(world):
    world.mode("quarantine")
    world.hash = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(world.hash)
    world.scan()
    assert world.client.torrents[world.hash]["state"] == "stoppedDL"
    return world


def test_a_hold_is_made_once_and_deletes_nothing(held):
    held.scan(3)
    assert held.client.changes == [("stop", "Fake.Show")]
    assert held.sonarr.changes == [] and len(held.alerts("quarantine")) == 1
    assert held.waiting_for_review() == ["Fake.Show"]


def test_a_hold_stays_when_the_mode_changes_to_automatic(held):
    held.mode("automatic")
    held.scan(2)
    assert held.client.names() == ["Fake.Show"] and held.waiting_for_review() == ["Fake.Show"]


@pytest.mark.parametrize("action,state", [("release", "downloading"), ("keep", "stoppedDL")])
@pytest.mark.parametrize("mode", ["quarantine", "automatic"])
def test_your_decision_sticks(held, action, state, mode):
    assert held.click(held.hash, action)["ok"]
    held.mode(mode)
    for _ in range(3):
        held.later(24 * HOUR)
        held.scan()
    assert held.client.torrents[held.hash]["state"] == state
    assert held.waiting_for_review() == [] and held.sonarr.blocklist == []


def test_your_delete_click_blocks_and_removes(held):
    assert held.click(held.hash, "remediate")["ok"]
    assert held.client.names() == [] and held.sonarr.blocklist == [held.hash]
    assert held.waiting_for_review() == []


def test_a_click_that_did_not_work_keeps_the_hold(held):
    held.sonarr.queue.clear()
    held.client.ignores_delete = True
    assert not held.click(held.hash, "remediate")["ok"]
    assert held.waiting_for_review() == ["Fake.Show"]
    held.client.down = True
    assert not held.click(held.hash, "release")["ok"]
    held.client.down = False
    assert held.waiting_for_review() == ["Fake.Show"]


@pytest.mark.parametrize("mode,action,fate", [
    ("quarantine", "release", "downloading"),
    ("quarantine", "remediate", "stoppedDL"),         # this mode never deletes, not even by timer
    ("automatic", "release", "downloading"),
    ("automatic", "remediate", None),
    ("monitor", "remediate", "downloading"),          # watching only holds nothing
    ("quarantine", "nonsense", "downloading"),
])
def test_when_the_timer_runs_out(world, mode, action, fate):
    world.mode("quarantine", quarantine_timeout_minutes=60)
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    world.later(59)
    world.scan()
    assert world.client.torrents[h]["state"] == "stoppedDL"       # not a minute early
    from core import scanner
    world.settings(lambda d: d["remediation"].update(operating_mode=mode))
    real = scanner.Scanner.__init__

    def with_action(self, config, *a, **k):                       # "nonsense" can't be saved any more
        config.remediation.quarantine_timeout_action = action
        real(self, config, *a, **k)
    scanner.Scanner.__init__ = with_action
    try:
        world.later(2)
        world.scan()
        world.later(24 * HOUR)
        world.scan()
    finally:
        scanner.Scanner.__init__ = real
    assert (world.client.torrents.get(h) or {}).get("state") == fate
    assert (h in world.sonarr.blocklist) is False


def test_without_a_timer_a_hold_waits_forever(held):
    held.later(24 * HOUR * 20)
    held.scan(2)
    assert held.client.torrents[held.hash]["state"] == "stoppedDL"
    assert held.waiting_for_review() == ["Fake.Show"]


# --- when something doesn't work ------------------------------------------------------------------------------

def test_a_delete_that_did_not_happen_is_not_called_done(any_client):
    w = any_client
    w.client.ignores_delete = True
    w.client.add("Fake.Show", BAD)
    assert w.scan()["actioned"] == 0
    assert w.alerts("action") == [] and w.alerts("error")
    asked = len(w.client.changes)
    w.scan()
    assert len(w.client.changes) == asked                          # not before the retry is due
    w.client.ignores_delete = False
    w.later(11)
    w.scan()
    assert w.client.names() == [] and w.alerts("action") == ["Fake.Show"]


def test_a_retry_follows_the_mode_of_today(world):
    world.client.ignores_delete = True
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    world.client.ignores_delete = False
    world.mode("quarantine")
    world.later(11)
    world.scan()
    assert world.client.torrents[h]["state"] == "stoppedDL" and world.waiting_for_review() == ["Fake.Show"]


def test_a_torrent_that_vanished_is_not_reported_as_deleted(world):
    # It leaves the client between the file check and the delete.
    world.client.add("Fake.Show", BAD)
    real = world.client.answer

    def answer(method, path, args, body):
        reply = real(method, path, args, body)
        if path.endswith("/files"):
            world.client.torrents.clear()
        return reply
    world.client.answer = answer
    assert world.scan()["actioned"] == 0
    assert world.alerts("action") == [] and world.client.changes == []


def test_sonarr_down_deletes_now_and_blocks_later(world):
    bad = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(bad, queued=False)
    world.sonarr.down = True
    world.scan()
    assert world.client.names() == [] and world.sonarr.blocklist == []
    world.later(HOUR)
    world.scan()
    world.sonarr.down = False
    world.later(7 * HOUR)
    world.scan(2)
    assert world.sonarr.blocklist == [bad]


def test_sonarr_down_with_abort_keeps_the_download_until_it_answers(world):
    world.settings(lambda d: d.update(on_arr_failure="abort"))
    bad = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(bad)
    world.sonarr.down = True
    world.scan(2)
    assert world.client.names() == ["Fake.Show"] and world.client.changes == []
    world.sonarr.down = False
    world.later(11)
    world.scan()
    assert world.client.names() == [] and world.sonarr.blocklist == [bad]


def test_nothing_happens_while_the_client_is_down(world):
    world.client.add("Fake.Show", BAD)
    world.client.down = True
    world.scan(2)
    assert world.told() == [] and len(world.alerts("error")) == 1
    world.client.down = False
    world.scan()
    assert world.client.names() == []


def test_a_magnet_is_judged_once_its_files_are_known(world):
    h = world.client.add("Magnet.Show")
    assert world.scan()["no_file_list"] == 1 and world.told() == []
    world.client.torrents[h]["files"] = [{"name": "Magnet.Show/setup.exe", "size": 1}]
    world.scan()
    assert world.client.names() == []


def test_a_deleted_release_that_comes_back_is_removed_again(world):
    world.client.add("Fake.Show", BAD)
    world.scan()
    world.client.add("Fake.Show", BAD)
    world.scan()
    assert world.client.names() == [] and len(world.client.changes) == 2


def test_data_still_on_disk_is_not_called_deleted(world, tmp_path, monkeypatch):
    # With the download folder visible, "gone" is checked on the disk as well.
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "Fake.Show").write_text("x")
    monkeypatch.setenv("INSPECTARR_PATH_MAP", f"/d:{tmp_path}/downloads")
    h = world.client.add("Fake.Show", BAD)
    world.client.torrents[h]["content_path"] = "/d/Fake.Show"
    assert world.scan()["actioned"] == 0 and world.alerts("action") == []
