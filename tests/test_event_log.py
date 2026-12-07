"""
The event log (System -> Events) lives in the database's events table:
writing, reading, filtering, the live view, pruning, export, and the one-time
copy of the old inspectarr.log.json.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from core.state import StateManager


def _iso(**ago):
    return (datetime.now(timezone.utc) - timedelta(**ago)).isoformat()


@pytest.fixture
def state(tmp_path):
    s = StateManager(db_path=str(tmp_path / "inspectarr.db"),
                     log_path=str(tmp_path / "inspectarr.log.json"), retention_days=30)
    yield s
    s.close()


def test_events_are_read_back_newest_first_with_a_total(state):
    for i in range(5):
        state.write_log({"level": "INFO", "event": "scan", "n": i})
    entries, total = state.read_events(page=1, page_size=2)
    assert total == 5
    assert [e["n"] for e in entries] == [4, 3]
    assert [e["n"] for e in state.read_events(page=3, page_size=2)[0]] == [0]


def test_every_field_written_survives(state):
    state.write_log({"level": "ACTION", "event": "torrent_deleted", "torrent_name": "x",
                     "bad_files": ["a.exe"], "nested": {"k": 1}})
    entry = state.read_events()[0][0]
    assert entry["bad_files"] == ["a.exe"] and entry["nested"] == {"k": 1}
    assert entry["timestamp"]                          # filled in when missing


def test_level_filter(state):
    state.write_log({"level": "INFO", "event": "a"})
    state.write_log({"level": "ERROR", "event": "b"})
    state.write_log({"level": "ERROR", "event": "c"})
    entries, total = state.read_events(level="error")
    assert total == 2 and [e["event"] for e in entries] == ["c", "b"]
    assert state.read_events(level="ALL")[1] == 3


def test_live_view_gets_only_newer_events(state):
    state.write_log({"level": "INFO", "event": "before"})
    mark = state.last_event_id()
    state.write_log({"level": "INFO", "event": "after-1"})
    state.write_log({"level": "ERROR", "event": "after-2"})
    assert [e["event"] for _, e in state.events_after(mark)] == ["after-1", "after-2"]
    assert [e["event"] for _, e in state.events_after(mark, "ERROR")] == ["after-2"]


def test_events_since_and_limit(state):
    state.write_log({"level": "INFO", "event": "old", "timestamp": _iso(days=3)})
    for i in range(3):
        state.write_log({"level": "INFO", "event": f"new{i}"})
    assert [e["event"] for e in state.events_since(_iso(days=1))] == ["new0", "new1", "new2"]
    assert [e["event"] for e in state.events_since("", limit=2)] == ["new1", "new2"]


def test_pruning_removes_events_past_retention(state):
    state.write_log({"level": "INFO", "event": "ancient", "timestamp": _iso(days=40)})
    state.write_log({"level": "INFO", "event": "recent"})
    state.prune_old_records()
    assert [e["event"] for e in state.read_events()[0]] == ["recent"]


def test_clear_and_count(state):
    state.write_log({"level": "INFO", "event": "a"})
    assert state.count_events() == 1
    state.clear_events()
    assert state.count_events() == 0


# --- the one-time copy of the old file -----------------------------------------

def _old_log(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path.read_bytes()


def test_old_log_is_copied_once_within_retention_and_left_alone(state, tmp_path):
    path = tmp_path / "inspectarr.log.json"
    before = _old_log(path, [
        json.dumps({"timestamp": _iso(days=90), "level": "INFO", "event": "too old"}),
        json.dumps({"timestamp": _iso(days=2), "level": "ACTION", "event": "kept-1"}),
        "not json at all",
        "",
        json.dumps({"timestamp": _iso(days=1), "level": "ERROR", "event": "kept-2"}),
    ])
    state.write_log({"level": "INFO", "event": "written at start-up"})
    assert state.import_log_file(str(path)) == 2
    events = [e["event"] for e in reversed(state.read_events()[0])]
    assert events == ["kept-1", "kept-2", "written at start-up"]   # file's order first
    assert path.read_bytes() == before
    assert state.import_log_file(str(path)) == 0                    # never twice
    assert state.count_events() == 3


def test_no_old_log_is_fine(state, tmp_path):
    assert state.import_log_file(str(tmp_path / "missing.json")) == 0
    assert state.get_app_state("events_imported_from_file") == "no file"


def test_upgrade_copies_the_log_from_its_old_custom_place_then_retires_the_setting(config_path, tmp_path):
    """An imported config.yaml may name its own log file. That location is
    used once, for the copy, and the setting is then removed."""
    from core import settings_store
    from tests.conftest import read_config
    data = read_config(config_path)
    data["logging"]["log_file"] = "./data/custom-events.json"      # relative to the app folder
    data["state"] = {"db_file": "./data/inspectarr.db"}
    settings_store.save(config_path, data, "imported from config.yaml", keep_retired=True)
    _old_log(tmp_path / "data" / "custom-events.json",
             [json.dumps({"timestamp": _iso(hours=2), "level": "ACTION", "event": "from-custom"})])

    from web import create_app
    app = create_app(config_path)
    try:
        events = [e["event"] for e in app.config["STATE"].read_events()[0]]
        assert "from-custom" in events
        # Gone afterwards. (Whichever start-up save comes first drops them:
        # the log location was read when start-up loaded the settings.)
        stored = read_config(config_path)
        assert "log_file" not in stored["logging"] and "state" not in stored
    finally:
        app.config["STATE"].close()


# --- the pages and the API ------------------------------------------------------

def _app_state(app):
    return app.config["STATE"]


def test_events_page_shows_events_from_the_database(client, app):
    _app_state(app).write_log({"level": "ACTION", "event": "torrent_deleted",
                               "torrent_name": "Some.Release.S01E01"})
    html = client.get("/system/events").get_data(as_text=True)
    assert "Some.Release.S01E01" in html
    data = client.get("/logs/data?level=ACTION").get_json()
    assert data["total"] >= 1 and data["entries"][0]["torrent_name"] == "Some.Release.S01E01"


def test_warnings_can_be_filtered(client, app):
    _app_state(app).write_log({"level": "WARNING", "event": "slow_indexer"})
    html = client.get("/system/events?level=WARNING").get_data(as_text=True)
    assert "slow_indexer" in html
    assert client.get("/logs/data?level=WARNING").get_json()["entries"][0]["event"] == "slow_indexer"


def test_export_is_json_lines_oldest_first(client, app):
    st = _app_state(app)
    st.clear_events()
    st.write_log({"level": "INFO", "event": "first"})
    st.write_log({"level": "INFO", "event": "second"})
    resp = client.get("/logs/download")
    assert resp.status_code == 200 and "attachment" in resp.headers["Content-Disposition"]
    lines = [json.loads(l) for l in resp.get_data(as_text=True).splitlines() if l]
    assert [l["event"] for l in lines] == ["first", "second"]


def test_clear_empties_the_event_log(client, app):
    _app_state(app).write_log({"level": "INFO", "event": "x"})
    assert client.post("/logs/clear").status_code == 302
    assert _app_state(app).count_events() == 0


def test_api_logs_returns_the_newest_with_level_and_limit(client, app):
    st = _app_state(app)
    st.clear_events()
    for i in range(4):
        st.write_log({"level": "ERROR" if i % 2 else "INFO", "event": f"e{i}"})
    d = client.get("/api/logs?limit=2").get_json()
    assert [e["event"] for e in d["entries"]] == ["e2", "e3"]
    d = client.get("/api/logs?level=error").get_json()
    assert [e["event"] for e in d["entries"]] == ["e1", "e3"]


def test_system_status_counts_events(client, app):
    st = _app_state(app)
    st.clear_events()
    st.write_log({"level": "INFO", "event": "x"})
    assert "1 events" in client.get("/system/status").get_data(as_text=True)


def test_settings_page_has_no_log_file_box(client):
    assert 'name="log_file"' not in client.get("/config").get_data(as_text=True)


def test_summary_reads_events_from_the_database(state):
    from core.summarizer import LogSummarizer
    state.write_log({"level": "ACTION", "event": "torrent_deleted", "torrent_name": "Bad.Release"})
    reader = LogSummarizer.__new__(LogSummarizer)
    events = reader._read_recent_log(_iso(hours=1), state)
    assert [e["torrent_name"] for e in events] == ["Bad.Release"]
