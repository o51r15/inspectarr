"""
Version 4: one case per torrent. What that changed for the user, seen from the
outside, and moving over what version 3 had open.
"""
import json
import sqlite3

import pytest

from core import decide as d
from core.cases import ALLOWED, GONE, HELD, KEPT, NOTED, REMOVED, REMOVING, WAITING, Case
from core.decide import Policy
from tests.conftest import read_config
from tests.world import HOUR, World

BAD, GOOD = "setup.exe", "movie.mkv"
DAY = 24 * HOUR


@pytest.fixture
def world(app, config_path, monkeypatch):
    return World(app, config_path, monkeypatch)


def _case(world, h):
    return world.app.config["STATE"].cases.get(h)


def _history(world, name):
    return [r["action"] for r in world.app.config["STATE"].get_inspections(limit=500) if r["torrent_name"] == name]


# --- 6, 17: one catch, one alert ------------------------------------------------------------

@pytest.mark.parametrize("dry_run", [False, True])
def test_watching_tells_you_once_per_catch(world, dry_run):
    world.mode("automatic" if dry_run else "monitor")
    world.settings(lambda s: s.update(dry_run=dry_run))
    h = world.client.add("Fake.Show", BAD)
    assert world.scan()["flagged"] == 1
    for _ in range(20):
        assert world.scan()["flagged"] == 0
        world.later(HOUR)
    assert len(world.alerts("dry_run")) == 1 and len(_history(world, "Fake.Show")) == 1
    world.client.torrents[h]["files"].append({"name": "Fake.Show/other.exe", "size": 1})
    world.scan(3)                                         # something new about it
    assert len(world.alerts("dry_run")) == 2


def test_two_rules_make_one_catch_filed_under_the_worse(world):
    world.mode("monitor")
    world.settings(lambda s: s.update(rules=[world.rule("Names", bad_filename_patterns=["setup"]), world.rule("Programs")]))
    h = world.client.add("Fake.Show", BAD)
    assert world.scan(2)["torrents_checked"] == 1
    assert len(world.alerts("dry_run")) == 1 and _case(world, h).rule == "Programs"
    reasons = world.app.config["STATE"].get_inspection_reasons(_case(world, h).inspection_id)
    assert {r["signal"] for r in reasons} == {"bad_extension", "bad_filename_pattern"}


def test_a_catch_no_rule_catches_any_more_is_forgotten(world):
    world.mode("monitor")
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    world.settings(lambda s: s.update(rules=[world.rule(bad_extensions=[".scr"])]))
    world.scan()
    assert _case(world, h) is None


def test_what_was_only_noted_is_handled_when_the_mode_allows_it(world):
    world.mode("monitor")
    world.client.add("Fake.Show", BAD)
    world.scan(2)
    world.mode("automatic")
    world.scan()
    assert world.client.names() == []


# --- 7, 8, 16: a deletion that doesn't work ---------------------------------------------------

def test_a_stubborn_torrent_is_never_forgotten(world):
    world.settings(lambda s: s["retry"].update(max_attempts=3, interval_seconds=600))
    world.client.ignores_delete = True
    h = world.client.add("Fake.Show", BAD)
    for _ in range(3):
        world.scan()
        world.later(11)
    assert len(world.alerts("retry_exhausted")) == 1 and len(world.alerts("error")) == 1
    tries = len(world.client.changes)
    for _ in range(12):                                   # half a day: not every scan any more
        world.scan()
        world.later(HOUR)
    assert len(world.client.changes) == tries
    world.later(DAY)
    world.scan()
    assert len(world.client.changes) == tries + 1         # once a day, and no new alerts
    assert len(world.alerts("retry_exhausted")) == 1 and len(world.alerts("error")) == 1
    world.client.ignores_delete = False
    world.later(DAY + 1)
    world.scan()
    assert world.client.names() == [] and _case(world, h).state == REMOVED


def test_one_that_goes_after_all_gives_no_false_alarm(world):
    world.settings(lambda s: s["retry"].update(max_attempts=2))
    world.client.ignores_delete = True
    h = world.client.add("Slow.Show", BAD)
    world.client.add("Real.Show", GOOD)
    world.scan()
    world.client.remove(h, True)                          # the client finished it on its own
    for _ in range(4):
        world.later(11)
        world.scan()
    assert world.alerts("retry_exhausted") == [] and _case(world, h).state == GONE


def test_a_new_catch_counts_from_zero(world):
    world.settings(lambda s: s["retry"].update(max_attempts=3))
    world.client.ignores_delete = True
    world.client.add("Fake.Show", BAD)
    for _ in range(2):
        world.scan()
        world.later(11)
    world.client.ignores_delete = False
    world.scan()
    world.client.ignores_delete = True
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    assert _case(world, h).attempts == 1 and world.alerts("retry_exhausted") == []


def test_with_retries_off_every_scan_tries_but_tells_once(world):
    world.settings(lambda s: s["retry"].update(enabled=False))
    world.client.ignores_delete = True
    world.client.add("Fake.Show", BAD)
    world.scan(4)
    assert len(world.client.changes) == 4 and len(world.alerts("error")) == 1


def test_moving_it_to_another_category_calls_it_off(world):
    world.client.ignores_delete = True
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    world.client.ignores_delete = False
    world.client.torrents[h]["category"] = "mine"
    world.later(11)
    world.scan()
    assert world.client.names() == ["Fake.Show"] and _case(world, h) is None


# --- 9, 10: what the arr really did ------------------------------------------------------------

def test_a_release_is_blocked_once_however_often_the_delete_fails(world):
    world.client.ignores_delete = True
    h = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(h, queued=False)
    for _ in range(5):
        world.scan()
        world.later(11)
    assert world.sonarr.blocklist == [h] and world.sonarr.searches == 1


@pytest.mark.parametrize("linked,result", [(True, "Removed and blocklisted"), (False, "Removed")])
def test_blocklisted_is_only_said_when_it_is_true(world, linked, result):
    from ui.overview import outcome_label
    h = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(h, linked=linked)
    world.scan()
    assert world.client.names() == [] and bool(world.sonarr.blocklist) is linked
    row = world.app.config["STATE"].get_inspections(limit=1)[0]
    assert outcome_label(row)[0] == result


def test_the_delete_button_says_what_sonarr_did(world):
    world.mode("quarantine")
    a, b = world.client.add("A.Show", BAD), world.client.add("B.Show", BAD)
    world.scan()
    assert "doesn't know" in world.click(a, "remediate")["message"]
    world.sonarr.down = True
    assert "blocklisted there when it answers" in world.click(b, "remediate")["message"]


# --- the emergency brake ---------------------------------------------------------------------------

def test_too_many_at_once_deletes_none_and_asks(world):
    for i in range(30):
        world.client.add(f"Real.Show.{i:02d}", GOOD)
    world.settings(lambda s: s.update(rules=[world.rule(bad_extensions=[".mkv"])]))         # a mistake
    world.scan(3)
    assert len(world.client.names()) == 30 and {c[0] for c in world.client.changes} == {"stop"}
    assert len(world.waiting_for_review()) == 30
    assert world.alerts("error") == ["Stopped: too many deletions at once"] and world.alerts("quarantine") == []
    assert world.click(world.client.torrents and next(iter(world.client.torrents)), "release")["ok"]


@pytest.mark.parametrize("limit,count,deleted", [(25, 25, True), (25, 26, False), (0, 60, True), (1, 2, False)])
def test_the_limit_is_exact_and_can_be_turned_off(world, limit, count, deleted):
    world.mode("automatic", max_deletions_per_scan=limit)
    for i in range(count):
        world.client.add(f"Fake.{i:02d}", BAD)
    world.scan()
    assert (world.client.names() == []) is deleted


def test_the_timer_does_not_undo_the_brake(world):
    world.mode("automatic", max_deletions_per_scan=2, quarantine_timeout_minutes=5, quarantine_timeout_action="remediate")
    for i in range(3):
        h = world.client.add(f"Real.{i}", BAD)
    world.scan()
    world.click(h, "release")                             # two left: within the limit
    world.later(DAY)
    world.scan()
    assert len(world.client.names()) == 3 and len(world.waiting_for_review()) == 2


@pytest.mark.parametrize("count,left", [(2, 0), (3, 3)])
def test_timers_that_run_out_together_are_limited_too(world, count, left):
    world.mode("quarantine", max_deletions_per_scan=2, quarantine_timeout_minutes=5, quarantine_timeout_action="remediate")
    for i in range(count):
        world.client.add(f"Held.{i}", BAD)
    world.scan()
    world.mode("automatic")
    world.later(6)
    world.scan(2)
    assert len(world.client.names()) == left == len(world.waiting_for_review())
    assert len(world.alerts("error")) == (1 if left else 0)


@pytest.mark.parametrize("mode,action,text", [
    ("automatic", "remediate", "deleted by itself"), ("automatic", "release", "released by itself"),
    ("quarantine", "remediate", "timer ends")])
def test_the_review_page_says_what_the_timer_will_do(world, mode, action, text):
    world.mode("quarantine", quarantine_timeout_minutes=5, quarantine_timeout_action=action)
    world.client.add("Held", BAD)
    world.scan()
    world.mode(mode)
    page = world.app.test_client().get("/activity/review").get_data(as_text=True)
    assert text in page and ("Nothing here is deleted unless" in page) is (text != "deleted by itself")


def test_deletions_decided_before_do_not_count(world):
    world.mode("automatic", max_deletions_per_scan=2)
    world.client.ignores_delete = True
    for batch in range(3):
        for i in range(2):
            world.client.add(f"Fake.{batch}{i}", BAD)
        world.scan()
    world.client.ignores_delete = False
    world.later(11)
    world.scan()
    assert world.client.names() == []


# --- holds ---------------------------------------------------------------------------------------------

def test_a_held_torrent_deleted_in_the_client_leaves_the_list(world):
    world.mode("quarantine")
    h = world.client.add("Fake.Show", BAD)
    world.client.add("Real.Show", GOOD)
    world.scan()
    world.client.remove(h, True)
    world.scan()
    assert _case(world, h).state == GONE


def test_a_client_that_is_starting_up_does_not_empty_the_list(world):
    world.mode("quarantine")
    h = world.client.add("Fake.Show", BAD)
    world.scan()
    was, world.client.torrents = world.client.torrents, {}
    world.scan(2)
    world.client.torrents = was
    world.scan()
    assert _case(world, h).state == HELD and len(world.alerts("quarantine")) == 1


def test_sonarr_down_with_keep_it_also_stops_the_timer(world):
    world.mode("quarantine", quarantine_timeout_minutes=60, quarantine_timeout_action="remediate")
    world.settings(lambda s: s.update(on_arr_failure="abort"))
    h = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(h)
    world.scan()
    world.mode("automatic")
    world.sonarr.down = True
    world.later(61)
    world.scan()
    assert world.client.names() == ["Fake.Show"] and _case(world, h).state == HELD
    world.sonarr.down = False
    world.later(11)
    world.scan()
    assert world.client.names() == [] and world.sonarr.blocklist == [h]


def test_a_crash_half_way_is_finished_by_the_next_scan(world, monkeypatch):
    from core import actions
    h = world.client.add("Fake.Show", BAD)
    world.sonarr.grab(h, queued=False)

    def crash(*a, **k):
        raise KeyboardInterrupt
    with monkeypatch.context() as broken:                 # the power goes, just before the delete
        broken.setattr(actions, "clear_from_client", crash)
        with pytest.raises(KeyboardInterrupt):
            world.scan()
    assert _case(world, h).state == REMOVING and _case(world, h).blocked == "blocked"
    world.app.config["SCHEDULER"]._scanning = False       # the restart
    world.scan()
    assert world.client.names() == [] and world.sonarr.blocklist == [h]
    assert _case(world, h).state == REMOVED and len(_history(world, "Fake.Show")) == 1


def test_a_decision_outlives_the_clean_up_while_the_torrent_is_there(world):
    world.mode("quarantine")
    h, other = world.client.add("Mine", BAD), world.client.add("Old", BAD)
    world.scan()
    world.click(h, "release")
    world.click(other, "release")
    world.client.remove(other, True)
    world.later(DAY * 800)
    world.scan(2)
    assert _case(world, h).state == ALLOWED and _case(world, other) is None
    assert world.client.torrents[h]["state"] == "downloading"


def test_a_scan_that_could_not_list_everything_forgets_nothing(world):
    world.mode("quarantine")
    h = world.client.add("Mine", BAD)
    world.scan()
    world.click(h, "release")
    world.later(DAY * 800)
    world.client.down = True
    world.scan()
    assert _case(world, h).state == ALLOWED


# --- the decision by itself --------------------------------------------------------------------------------

@pytest.mark.parametrize("policy,step", [
    (Policy(timer_action="release"), d.LET_GO),
    (Policy(timer_action="remediate"), d.REMOVE),
    (Policy(timer_action="remediate", mode="quarantine"), d.STOP_CLOCK),
    (Policy(timer_action="remediate", mode="monitor"), d.LET_GO),
    (Policy(timer_action="remediate", dry_run=True), d.LEAVE),
    (Policy(timer_action="release", dry_run=True), d.LEAVE),
    (Policy(timer_action="nonsense"), d.LET_GO),
])
def test_what_a_timer_may_do(policy, step):
    assert d.timer_ran_out(policy) == step


# --- coming from version 3 ------------------------------------------------------------------------------------

V3 = """
CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE retry_queue (hash TEXT PRIMARY KEY, torrent_name TEXT, category TEXT, rule_name TEXT,
    attempt_count INTEGER DEFAULT 0, last_attempt TEXT, next_attempt TEXT, failure_reason TEXT, resolved INTEGER DEFAULT 0);
CREATE TABLE quarantine (hash TEXT PRIMARY KEY, inspection_id TEXT, torrent_name TEXT, category TEXT, rule_name TEXT,
    arr_app TEXT, risk_level TEXT, risk_score INTEGER, bad_files TEXT, quarantined_at TEXT NOT NULL, expires_at TEXT,
    status TEXT NOT NULL DEFAULT 'held', resolution TEXT, resolved_at TEXT, paused_ok INTEGER);
CREATE TABLE pending_blocklists (hash TEXT PRIMARY KEY, torrent_name TEXT, arr_app TEXT NOT NULL, attempts INTEGER NOT NULL,
    created_at TEXT NOT NULL, next_attempt TEXT NOT NULL, last_error TEXT);
"""
T = "2026-12-30T10:00:00+00:00"


def test_what_version_3_had_open_is_carried_over(tmp_path):
    from core.state import StateManager
    path = tmp_path / "v3.db"
    db = sqlite3.connect(path)
    db.executescript(V3)
    hold = "INSERT INTO quarantine VALUES (?, 'i', ?, 'tv', 'TV', 'radarr', 'HIGH', 60, '[\"a.exe\"]', ?, ?, ?, ?, ?, 1)"
    for h, status, expires, why, resolved in (
            ("held", "held", T, None, None), ("rel", "released", T, "released by user; resumed", T),
            ("kept", "kept", None, "kept paused by user decision", T), ("del", "remediated", None, "x", T),
            ("van", "released", None, "torrent no longer present in the client", T),
            ("watch", "released", None, "let go because Watch only holds nothing", T)):
        db.execute(hold, (h, h.title(), T, expires, status, why, resolved))
    db.execute("INSERT INTO retry_queue VALUES ('try', 'Try', 'tv', 'TV', 4, ?, ?, 'refused', 0)", (T, T))
    db.execute("INSERT INTO retry_queue VALUES ('done', 'Done', 'tv', 'TV', 2, ?, ?, 'refused', 1)", (T, T))
    db.execute("INSERT INTO pending_blocklists VALUES ('wait', 'Wait', 'sonarr', 3, ?, ?, 'down')", (T, T))
    db.commit()
    db.close()
    st = StateManager(str(path), str(tmp_path / "l"), 30)
    cases = st.cases.all()
    assert {h: x.state for h, x in cases.items()} == {
        "held": HELD, "rel": ALLOWED, "kept": KEPT, "try": REMOVING, "wait": REMOVED}
    held = cases["held"]
    assert (held.expires_at, held.app, held.bad_files, held.paused, held.opened_at) == (T, "radarr", ["a.exe"], True, T)
    assert (cases["try"].attempts, cases["try"].next_try) == (4, T)
    assert (cases["wait"].blocked, cases["wait"].block_attempts) == (WAITING, 3)
    st.cases.drop("held")
    st.close()
    st = StateManager(str(path), str(tmp_path / "l"), 30)          # only once
    assert st.cases.get("held") is None
    assert st._db.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 6     # left as it was
    st.close()


def test_a_new_install_has_no_old_tables(app):
    db = app.config["STATE"]._db
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    assert "cases" in tables and not tables & {"quarantine", "retry_queue", "processed_hashes", "pending_blocklists"}


def test_a_case_is_stored_as_it_is(app):
    store = app.config["STATE"].cases
    case = store.save(Case("h", NOTED, name="N", bad_files=["a", "b"], paused=False))
    assert store.get("h") == case


# --- the command line ---------------------------------------------------------------------------------------------

def test_the_daemon_reads_the_settings_every_round(world, monkeypatch):
    import sys

    import inspectarr
    world.mode("monitor")
    world.client.add("Fake.Show", BAD)
    rounds = []

    def sleep(seconds):
        rounds.append(seconds)
        if len(rounds) == 1:
            assert world.client.names() == ["Fake.Show"]
            world.mode("automatic")
        if len(rounds) > 130:
            raise SystemExit
    monkeypatch.setattr("time.sleep", sleep)
    monkeypatch.setattr("signal.signal", lambda *a: None)
    world.settings(lambda s: s["scanning"]["polling"].update(interval_seconds=60))
    monkeypatch.setattr(sys, "argv", ["inspectarr.py", "--daemon"])
    with pytest.raises(SystemExit):
        inspectarr.main()
    assert world.client.names() == []
    assert json.dumps(read_config(world.config_path))


# --- the gaps that tests/break_it.py found --------------------------------------------------------------------------

def test_a_dry_run_leaves_waiting_deletions_and_blocks_as_they_are(world):
    gone = world.client.add("Gone.Show", BAD)
    world.sonarr.grab(gone)
    world.sonarr.down = True
    world.scan()                                          # deleted, to be blocked later
    world.sonarr.down, world.client.ignores_delete = False, True
    stuck = world.client.add("Stuck.Show", BAD)
    world.scan()                                          # to be deleted later
    world.settings(lambda s: s.update(dry_run=True))
    world.later(DAY)
    before = (_case(world, gone), _case(world, stuck))
    world.scan(2)
    assert (_case(world, gone), _case(world, stuck)) == before
    assert world.sonarr.blocklist == [] and world.alerts("dry_run") == []


def test_old_decisions_survive_a_client_that_lists_little_or_nothing(world, monkeypatch):
    world.mode("quarantine")
    world.settings(lambda s: s.update(rules=[world.rule(), world.rule("Movies", "radarr")]))
    h = world.client.add("Mine", BAD)
    world.client.add("Other", GOOD, category="radarr")
    world.scan()
    world.click(h, "release")
    world.later(DAY * 800)
    was, world.client.torrents = world.client.torrents, {}
    world.scan()                                          # starting up: nothing at all
    world.client.torrents = was
    assert _case(world, h).state == ALLOWED
    from core.scanner import Scanner
    from tests.world import build_config
    s = Scanner(build_config(world), world.app.config["STATE"])
    real = s.client.get_torrents_by_category

    def half(category):
        if category == "tv-sonarr":
            raise ValueError("half an answer")
        return real(category)
    s.client.get_torrents_by_category = half
    s.run_scan()                                          # one category failed
    assert _case(world, h).state == ALLOWED


def test_one_that_leaves_in_the_middle_of_a_scan_is_no_failure(world):
    h = world.client.add("Fast.Show", BAD)
    look = world.app.config["STATE"].cases.save

    def save(case):                                       # it goes just before we delete it
        if case.state == REMOVING:
            world.client.torrents.pop(h, None)
        return look(case)
    world.app.config["STATE"].cases.save = save
    assert world.scan()["actioned"] == 0
    assert world.told() == [] and world.alerts("error") == [] and _case(world, h).state == GONE


def test_deleting_what_is_not_there_is_not_called_a_success(world):
    from core.torrent_client import build_torrent_client
    from tests.world import build_config
    client = build_torrent_client(build_config(world))
    assert client.delete_torrent("F" * 40) is False
