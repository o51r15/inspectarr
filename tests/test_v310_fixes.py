"""Fixes of v3.1.0, by number in the December 2026 audit."""
import copy
import json
import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from core.config import _parse_config
from core.state import StateManager
from tests.conftest import BASE_CONFIG, read_config, write_config


@pytest.fixture
def state(tmp_path):
    return StateManager(str(tmp_path / "s.db"), str(tmp_path / "l"), 30)


# --- 11: the summary counts every scan ------------------------------------------------

def test_the_summary_counts_every_scan_of_the_day(state, monkeypatch):
    from core.summarizer import LogSummarizer
    raw = copy.deepcopy(BASE_CONFIG)
    raw["notifications"]["apprise"] = {"targets": [
        {"id": 1, "service": "ntfy", "fields": {"topic": "t"}, "events": ["summary"], "enabled": True}]}
    now = datetime.now(timezone.utc)
    for i in range(288):
        at = (now - timedelta(minutes=5 * i, seconds=1)).isoformat()
        state._db.execute("INSERT INTO run_history (scan_start, scan_end, duration_seconds, torrents_checked, "
                          "flagged, actioned, error) VALUES (?, ?, 1, 2, ?, 0, ?)",
                          (at, at, int(i == 200), "down" if i == 250 else None))
    state._db.execute("INSERT INTO run_history (scan_start, scan_end, duration_seconds, torrents_checked, flagged, "
                      "actioned) VALUES (?, ?, 1, 999, 9, 9)", ((now - timedelta(days=3)).isoformat(),) * 2)
    state._db.commit()
    s, sent = LogSummarizer(_parse_config(raw)), []
    monkeypatch.setattr(s, "_send", lambda title, body: sent.append(body))
    assert s.generate_and_send(state)
    for line in ("Scans: 288", "Torrents checked: 576", "Flagged: 1", "Errors: 1"):
        assert line in sent[0]


# --- 12, 18: settings edited as text --------------------------------------------------

def test_a_file_type_without_its_dot_still_matches():
    raw = copy.deepcopy(BASE_CONFIG)
    raw["rules"][0]["conditions"]["bad_extensions"] = ["exe", ".SCR", " bat ", "", None]
    assert _parse_config(raw).rules[0].conditions.bad_extensions == [".exe", ".scr", ".bat"]


@pytest.mark.parametrize("path,value,named", [
    (("scanning", "polling", "interval_seconds"), 0, "Polling interval"),
    (("retry", "max_attempts"), "ten", "Retry attempts"),
    (("retry", "enabled"), "maybe", "retry enabled"),
    (("web", "port"), 99999, "Web port"),
    (("logging", "level"), "LOUD", "Log level"),
    (("notifications", "summary", "schedule"), "hourly", "Summary schedule"),
    (("remediation", "severity_overrides"), {".rar": "AWFUL"}, ".rar"),
    (("prowlarr", "base_priority"), 60, "Base priority"),
])
def test_nonsense_in_the_text_editor_is_refused(client, config_path, path, value, named):
    data = read_config(config_path)
    before = copy.deepcopy(data)
    node = data
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value
    html = client.post("/config/save", data={"edit_mode": "yaml", "raw_yaml": json.dumps(data)}).get_data(as_text=True)
    assert "not saved" in html.lower() and named in html
    assert read_config(config_path) == before


def test_empty_values_and_the_normal_file_are_still_accepted(client, config_path):
    data = read_config(config_path)
    data["scanning"]["polling"]["interval_seconds"] = 600
    data["retry"]["max_attempts"] = None                 # "use the default"
    r = client.post("/config/save", data={"edit_mode": "yaml", "raw_yaml": json.dumps(data)})
    assert r.status_code == 302, r.get_data(as_text=True)[:500]


def test_the_shipped_defaults_have_no_problems():
    from core.settings_store import fresh_settings
    from ui.settings_schema import value_problems
    assert value_problems(fresh_settings()) == [] and value_problems(BASE_CONFIG) == []


def test_nonsense_already_stored_does_not_block_the_page(client, config_path):
    data = read_config(config_path)
    data["remediation"]["severity_overrides"] = {".rar": "AWFUL"}
    write_config(config_path, data)
    assert _post(client, _form(client, retry_max_attempts="7")).status_code == 302


def test_an_install_that_already_holds_nonsense_still_starts():
    raw = copy.deepcopy(BASE_CONFIG)
    raw["logging"]["level"] = "LOUD"
    _parse_config(raw)


# --- 21, 30: calibration runs -----------------------------------------------------------

URL = "http://ollama.test:11434"
GOOD = {"passed": True, "quality_score": 90, "tests": []}


@pytest.fixture
def runner(state, tmp_path, monkeypatch):
    import core.calibration
    import core.ollama_models
    import core.ollama_registry
    from core.calibration_runs import CalibrationRunner
    r = CalibrationRunner(state, str(tmp_path / "none.db"))
    r.up, r.calls, r.answer = True, [], lambda model: dict(GOOD)
    monkeypatch.setattr(core.ollama_models, "server_answers", lambda url: r.up, raising=False)
    monkeypatch.setattr(core.ollama_models, "unload", lambda *a: None)
    monkeypatch.setattr(core.ollama_registry, "local_digest", lambda *a: None)

    def calibrate(url, model, n, progress=None):
        r.calls.append(model)
        return r.answer(model)
    monkeypatch.setattr(core.calibration, "calibrate", calibrate)
    return r


def _run(state, run_id):
    return state.get_calibration_run(run_id)


def test_ollama_down_keeps_the_run_waiting_and_the_good_results(state, runner):
    state.save_validation("m1", dict(GOOD, ollama_url=URL), ollama_url=URL)
    run_id = state.create_calibration_run(URL, ["m1", "m2"])

    def goes_down(model):
        runner.up = False
        return {"passed": False, "tests": [], "error": "no answer"}
    runner.answer = goes_down
    runner.step()
    run = _run(state, run_id)
    assert run["status"] == "waiting" and "Ollama" in run["note"]
    assert [i["status"] for i in run["items"]] == ["queued", "queued"]
    assert state.get_validation("m1", URL)["status"] == "supported"
    assert runner.calls == ["m1"]
    assert run["start_after"] > datetime.now(timezone.utc).isoformat()

    runner.step()                                         # not due yet
    assert runner.calls == ["m1"]
    runner.up, runner.answer = True, lambda model: dict(GOOD)
    state._db.execute("UPDATE calibration_runs SET start_after = '2020-01-01'")
    runner.step()
    assert _run(state, run_id)["status"] == "done"


def test_a_model_that_keeps_taking_ollama_down_is_given_up(state, runner):
    from core import llm_client
    state.save_validation("m1", dict(GOOD, ollama_url=URL), ollama_url=URL)
    run_id = state.create_calibration_run(URL, ["m1", "m2"])

    def crashes_the_server(model):
        if model == "m1":
            llm_client.connection_failures += 1           # back up a moment later
            return {"passed": False, "tests": []}
        return dict(GOOD)
    runner.answer = crashes_the_server
    for _ in range(3):
        state._db.execute("UPDATE calibration_runs SET start_after = '2020-01-01'")
        runner.step()
    run = _run(state, run_id)
    assert runner.calls == ["m1", "m1", "m1", "m2"]
    assert [i["status"] for i in run["items"]] == ["failed", "done"] and run["status"] == "done"
    assert state.get_validation("m1", URL)["status"] == "supported"      # the good result stays


def test_a_model_that_simply_fails_is_still_marked_failed(state, runner):
    run_id = state.create_calibration_run(URL, ["m1"])
    runner.answer = lambda model: {"passed": False, "tests": []}
    runner.step()
    assert _run(state, run_id)["items"][0]["status"] == "failed"
    assert state.get_validation("m1", URL)["status"] != "supported"


def test_an_unexpected_error_ends_the_run(state, runner):
    run_id = state.create_calibration_run(URL, ["m1"])

    def broken(model):
        raise RuntimeError("bug")
    runner.answer = broken
    runner.step()
    run = _run(state, run_id)
    assert run["status"] == "cancelled" and "unexpected" in run["note"]


# --- 23, 29: saving the Settings page ---------------------------------------------------------

def _form(client, **changes):
    from tests.formparse import form_fields
    fields = list(form_fields(client.get("/config").get_data(as_text=True), "config-form").items(multi=True))
    for name, value in changes.items():
        fields = [(k, v) for k, v in fields if k != name] + ([(name, value)] if value is not None else [])
    return fields


def _post(client, fields, **headers):
    from werkzeug.datastructures import MultiDict
    return client.post("/config/save", data=MultiDict(fields), headers=headers)


def test_the_page_hears_why_a_save_was_refused(client, config_path):
    before = read_config(config_path)
    r = _post(client, _form(client, retry_max_attempts="ten"), Accept="application/json")
    assert r.status_code == 400 and "Retry attempts" in r.get_json()["message"]
    assert read_config(config_path) == before
    r = _post(client, _form(client, retry_max_attempts="7"), Accept="application/json")
    assert r.get_json()["ok"] is True
    assert read_config(config_path)["retry"]["max_attempts"] == 7


def test_two_settings_tabs_keep_each_others_changes(client, config_path):
    one = _form(client, retry_max_attempts="7")
    two = _form(client, prowlarr_history_window="45", rule_name_0="Renamed")
    assert _post(client, one).status_code == 302
    assert _post(client, two).status_code == 302
    data = read_config(config_path)
    assert data["retry"]["max_attempts"] == 7
    assert data["prowlarr"]["history_window_days"] == 45
    assert data["rules"][0]["name"] == "Renamed"


def test_an_old_tab_does_not_bring_back_old_rules_or_addresses(client, config_path):
    old_tab = _form(client, retry_max_attempts="7")
    data = read_config(config_path)
    data["rules"][0]["conditions"]["bad_extensions"].append(".bat")
    data["arrs"]["sonarr"].update(url="http://moved.test:8989", api_key="newkey")
    data["dry_run"] = True
    write_config(config_path, data)
    r = _post(client, old_tab)
    assert r.status_code == 302, r.get_data(as_text=True)[:300]
    data["retry"]["max_attempts"] = 7
    assert read_config(config_path) == data


def test_saves_at_the_same_moment_do_not_lose_each_other(app, config_path, monkeypatch):
    import time

    from core import config_store
    forms = [_form(app.test_client(), retry_max_attempts="7"),
             _form(app.test_client(), prowlarr_history_window="45")]
    real = config_store.save_document
    monkeypatch.setattr(config_store, "save_document", lambda *a, **k: (time.sleep(0.2), real(*a, **k)))
    threads = [threading.Thread(target=lambda f=f: _post(app.test_client(), f)) for f in forms]
    [t.start() for t in threads]
    [t.join() for t in threads]
    data = read_config(config_path)
    assert (data["retry"]["max_attempts"], data["prowlarr"]["history_window_days"]) == (7, 45)


# --- 37: a filename pattern may hold a comma ------------------------------------------------------

def test_a_pattern_with_a_comma_survives_a_save(client, config_path):
    data = read_config(config_path)
    patterns = [r"^[a-z]{8,12}\.mkv$", "it's \"<b>\""]
    data["rules"][0]["conditions"]["bad_filename_patterns"] = patterns
    write_config(config_path, data)
    assert _post(client, _form(client, rule_name_0="Renamed")).status_code == 302
    rule = read_config(config_path)["rules"][0]
    assert rule["name"] == "Renamed" and rule["conditions"]["bad_filename_patterns"] == patterns


# --- 26: torrent states of every client --------------------------------------------------------------

@pytest.mark.parametrize("state_,group,button", [
    ("stopped", "paused", "torrent-resume"), ("paused", "paused", "torrent-resume"),
    ("stoppedUP", "paused", "torrent-resume"), ("seeding", "seeding", "torrent-pause"),
    ("stalled", "stalled", "torrent-pause"), ("downloading", "downloading", "torrent-pause"),
    ("queued", "queued", "torrent-pause"), ("error", "error", "torrent-pause"),
])
def test_every_clients_states_get_the_right_button_and_filter(client, fake_client, state_, group, button):
    fake_client.torrents = [{"hash": "a" * 40, "name": "n", "state": state_, "category": "", "size": 1,
                             "progress": 0.5, "dlspeed": 0, "upspeed": 0, "ratio": 0, "eta": 0}]
    html = client.get("/torrents").get_data(as_text=True)
    assert f'data-action="{button}"' in html and f'data-group="{group}"' in html
    from core.deluge import _STATE_MAP
    from core.transmission import _STATUS_MAP
    from core.torrent_client import STATE_GROUPS
    known = {s for states in STATE_GROUPS.values() for s in states}
    assert set(_STATE_MAP.values()) | set(_STATUS_MAP.values()) | {"stalled"} <= known


# --- 27, 28: indexer scores and order -----------------------------------------------------------------

class FakeProwlarr:
    def __init__(self, *a, n=60, **k):
        self.rows = [{"id": i, "name": f"i{i}", "priority": 25, "enable": True} for i in range(1, n + 1)]
        self.set = {}

    def get_torrent_indexers(self, include_disabled=False):
        return self.rows

    def get_indexer_status(self):
        return {}

    def get_indexer_stats(self):
        return {r["id"]: {"numberOfQueries": 100, "averageResponseTime": 10 * r["id"]} for r in self.rows}

    def set_indexer_priority(self, raw, priority):
        self.set[raw["id"]] = priority
        return 1 <= priority <= 50                        # as the real one


def test_opening_the_indexer_pages_changes_no_score(client, app, config_path, monkeypatch):
    import core.prowlarr
    data = read_config(config_path)
    data["prowlarr"].update(enabled=True, url="http://p.test", api_key="k")
    write_config(config_path, data)
    monkeypatch.setattr(core.prowlarr, "ProwlarrClient", lambda *a, **k: FakeProwlarr(n=3))
    rows = lambda: app.config["STATE"]._db.execute("SELECT COUNT(*) FROM score_history").fetchone()[0]  # noqa: E731
    first = client.get("/config/prowlarr/indexers").get_json()["indexers"]
    for _ in range(4):
        client.get("/indexers")
        again = client.get("/config/prowlarr/indexers").get_json()["indexers"]
    assert rows() == 0
    assert [r["health_score"] for r in first] == [r["health_score"] for r in again] and first


@pytest.mark.parametrize("n,base", [(3, 10), (41, 10), (45, 10), (50, 25), (60, 10)])
def test_priorities_stay_within_what_prowlarr_accepts(state, n, base):
    from core.indexer_scorer import IndexerScorer
    raw = copy.deepcopy(BASE_CONFIG)
    raw["prowlarr"]["base_priority"] = base
    p = FakeProwlarr(n=n)
    s = IndexerScorer(p, state, _parse_config(raw).prowlarr)
    s.reorder([{"id": i, "health_score": 100 - i} for i in range(1, n + 1)])
    order = [p.set.get(i, 25) for i in range(1, n + 1)]
    assert order == sorted(order) and 1 <= order[0] and order[-1] <= 50
    assert len(set(order)) == min(n, 50)
    if n <= 51 - base:
        assert order[0] == base


# --- 31: the AI log and cache are cleaned up -------------------------------------------------------------

def test_old_ai_log_and_cache_rows_are_removed(state):
    state.record_llm_scoring_run([{"indexer_id": 1, "indexer_name": "a", "ai_score": 5}], "m", cache_hit=False)
    state.record_llm_scoring_run([{"indexer_id": 2, "indexer_name": "b", "ai_score": 5}], "m", cache_hit=False)
    state._db.execute("UPDATE llm_scoring_log SET scored_at = '2020-01-01' WHERE indexer_id = 1")
    state._db.commit()
    state.prune_old_records()
    assert [r[0] for r in state._db.execute("SELECT indexer_id FROM llm_scoring_log")] == [2]


# --- 32, 33, 34: routes ---------------------------------------------------------------------------------------

def test_unused_routes_are_gone(app):
    rules = {r.rule for r in app.url_map.iter_rules()}
    assert not rules & {"/config/prowlarr/save", "/config/prowlarr/rescore", "/config/prowlarr/indexers/ai",
                        "/logs/data", "/quarantine/data"}


JUNK = [[], [1], "text", 5, True, {k: None for k in ("hash", "url", "model", "name", "filename", "text", "category")}, {"hash": 5, "url": [], "model": {}, "name": 1, "service": [], "text": 7,
                                  "filename": 3, "fields": "x", "events": 5, "changes": [], "models": 4,
                                  "category": {}, "id": {}, "action": 2, "hardware": [], "indexer_id": "x"}]


def test_malformed_requests_get_an_answer_not_a_crash(app):
    app.config["PROPAGATE_EXCEPTIONS"] = False
    app.config["TESTING"] = False
    c = app.test_client()
    logging.disable(logging.CRITICAL)
    try:
        bad = []
        for rule in app.url_map.iter_rules():
            if "POST" not in rule.methods or rule.rule in ("/login", "/logout"):
                continue
            url = rule.rule.replace("<int:prompt_id>", "1").replace("<int:run_id>", "1") \
                .replace("<int:target_id>", "1").replace("<action>", "x")
            for body in JUNK:
                r = c.post(url, json=body)
                if r.status_code >= 500:
                    bad.append((url, body if not isinstance(body, dict) else "{…}", r.status_code))
        assert bad == []
    finally:
        logging.disable(logging.NOTSET)


@pytest.mark.parametrize("url", ["/logs?page=" + "9" * 30, "/system/events?page=" + "9" * 30,
                                 "/api/llm-logs/history/" + "9" * 30])
def test_absurd_numbers_are_not_a_crash(app, url):
    app.config["PROPAGATE_EXCEPTIONS"] = False
    assert app.test_client().get(url).status_code < 500


def test_api_scan_says_when_nothing_was_started(client, app, monkeypatch):
    monkeypatch.setattr(app.config["SCHEDULER"], "trigger", lambda **k: False)
    r = client.post("/api/scan").get_json()
    assert r["ok"] is False and "already running" in r["message"]
    monkeypatch.setattr(app.config["SCHEDULER"], "trigger", lambda **k: True)
    assert client.post("/api/scan").get_json() == {"ok": True, "message": "Scan triggered"}
