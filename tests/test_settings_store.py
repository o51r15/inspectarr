"""
Settings kept in the database (core/settings_store.py): every save is a
version, nothing is lost on the way in or out, and an old config.yaml is
imported once and left alone.
"""
import os
import sqlite3

import pytest
import yaml

from core import config_store, settings_store
from core.config import load_config, load_raw_config


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "data" / "inspectarr.db")


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setenv("INSPECTARR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)


def test_empty_database_has_no_settings(db):
    assert settings_store.read(db) == (0, {})
    assert not settings_store.has_settings(db)


def test_save_then_read(db):
    rev = settings_store.save(db, {"a": 1, "b": {"c": [1, 2]}}, "test")
    assert settings_store.read(db) == (rev, {"a": 1, "b": {"c": [1, 2]}})


def test_saving_the_same_settings_adds_no_version(db):
    first = settings_store.save(db, {"a": 1})
    assert settings_store.save(db, {"a": 1}) == first
    assert len(settings_store.history(db)) == 1


def test_history_is_newest_first_and_names_what_changed_without_values(db):
    settings_store.save(db, {"arrs": {"sonarr": {"api_key": "old-secret"}}, "x": 1}, "first")
    settings_store.save(db, {"arrs": {"sonarr": {"api_key": "new-secret"}}, "x": 1, "y": 2}, "second")
    newest, oldest = settings_store.history(db)
    assert (newest["source"], oldest["source"]) == ("second", "first")
    assert sorted(newest["changed"]) == ["arrs.sonarr.api_key", "y"]
    assert oldest["changed"] is None                       # nothing older to compare with
    assert "secret" not in repr(newest)


def test_restore_makes_an_old_version_current_as_a_new_version(db):
    one = settings_store.save(db, {"v": 1})
    settings_store.save(db, {"v": 2})
    rev = settings_store.restore(db, one)
    assert settings_store.read(db) == (rev, {"v": 1})
    assert settings_store.history(db, 1)[0]["source"] == f"restore of version {one}"


def test_restoring_a_missing_version_fails(db):
    settings_store.save(db, {"v": 1})
    with pytest.raises(KeyError):
        settings_store.restore(db, 999)


def test_only_the_newest_versions_are_kept(db, monkeypatch):
    monkeypatch.setattr(settings_store, "KEEP", 3)
    for i in range(6):
        settings_store.save(db, {"v": i})
    assert [h["id"] for h in settings_store.history(db)] == [6, 5, 4]


def test_a_save_from_another_process_is_seen_on_the_next_read(db):
    settings_store.save(db, {"qbittorrent": {"url": "http://a", "username": "", "password": ""}})
    assert load_raw_config(db)["qbittorrent"]["url"] == "http://a"
    # Another process (the CLI) writes directly; this process's cache must notice.
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO settings_revisions (saved_at, source, data) VALUES ('now', 'cli', ?)",
                 ('{"qbittorrent": {"url": "http://b", "username": "", "password": ""}}',))
    conn.commit()
    conn.close()
    assert load_raw_config(db)["qbittorrent"]["url"] == "http://b"


def test_load_config_points_state_at_the_settings_database(db):
    data = settings_store.fresh_settings()
    data["qbittorrent"]["url"] = "http://q"
    data["state"] = {"db_file": "./elsewhere.db"}           # from an old config.yaml
    settings_store.save(db, data, keep_retired=True)        # as the import stores it
    assert load_config(db).state.db_file == db


# --- settings retired in 3.0 (logging.log_file, state.db_file) ---------------------

def _with_retired(db):
    data = settings_store.fresh_settings()
    data["qbittorrent"]["url"] = "http://q"
    data["logging"]["log_file"] = "./data/inspectarr.log.json"
    data["state"] = {"db_file": "./data/inspectarr.db"}
    return data


def test_fresh_install_stores_no_retired_settings(db):
    data = settings_store.fresh_settings()
    assert "log_file" not in data["logging"] and "state" not in data


def test_every_save_drops_retired_settings(db):
    data = _with_retired(db)
    settings_store.save(db, data, "Settings page")
    _, stored = settings_store.read(db)
    assert "log_file" not in stored["logging"] and "state" not in stored
    assert data["state"] == {"db_file": "./data/inspectarr.db"}   # caller's dict untouched


def test_import_keeps_them_until_retired_then_one_version(db, tmp_path):
    import yaml
    old = tmp_path / "config.yaml"
    old.write_text(yaml.safe_dump(_with_retired(db)), encoding="utf-8")
    settings_store.import_yaml(db, str(old))
    _, stored = settings_store.read(db)
    assert stored["logging"]["log_file"] and stored["state"]["db_file"]
    before = settings_store.latest_id(db)
    assert settings_store.retire_old_keys(db) == ["logging.log_file", "state.db_file"]
    rev, stored = settings_store.read(db)
    assert rev == before + 1 and "log_file" not in stored["logging"] and "state" not in stored
    assert "removed settings that no longer apply" in settings_store.history(db, 1)[0]["source"]
    assert settings_store.retire_old_keys(db) == []                 # nothing the second time
    assert settings_store.latest_id(db) == rev


def test_load_config_finds_the_old_event_log_beside_the_database(db):
    settings_store.save(db, _with_retired(db))
    assert load_config(db).logging.log_file == os.path.join(os.path.dirname(db), "inspectarr.log.json")


def test_load_config_without_a_path_reads_the_settings_database(db):
    data = settings_store.fresh_settings()
    data["qbittorrent"]["url"] = "http://default-location"
    settings_store.save(db, data)
    # the autouse fixture points INSPECTARR_DATA_DIR at db's folder
    assert load_raw_config()["qbittorrent"]["url"] == "http://default-location"
    assert load_config().qbittorrent.url == "http://default-location"


def test_document_round_trip_is_lossless(db):
    tricky = {
        "words": ["on", "off", "yes", "no", "y", "n", "null", "~", "true"],
        "numbers_as_text": ["0123", "1e3", "0x10", "1_000", "3.10"],
        "numbers": [0, -7, 0.25, 1e-07, 3.0],
        "flags": [True, False, None],
        "text": ["a: b", "# not a comment", "back\\slash \\d+\\.exe$", "ünïcödé ✓", "", " lead"],
        "nested": {"list": [{"k": [1, {"deep": "x"}]}], "empty": {}, "empty_list": []},
    }
    settings_store.save(db, tricky)
    doc = config_store.load_document(db)
    config_store.save_document(db, doc, "round trip")
    assert settings_store.read(db)[1] == tricky
    assert len(settings_store.history(db)) == 1              # nothing changed, no new version
    assert yaml.safe_load(config_store.dump_text(doc)) == tricky


def test_save_document_records_its_source(db):
    settings_store.save(db, {"a": 1})
    doc = config_store.load_document(db)
    doc.data["a"] = 2
    config_store.save_document(db, doc, "Settings page")
    assert settings_store.history(db, 1)[0]["source"] == "Settings page"


# --- first start ---------------------------------------------------------------

def test_first_start_imports_config_yaml_and_leaves_the_file_alone(db, tmp_path):
    legacy = tmp_path / "config.yaml"
    legacy.write_text("qbittorrent: {url: 'http://q', username: u, password: p}\n"
                      "# my note\nrules: []\n", encoding="utf-8")
    before = legacy.read_bytes()
    message = settings_store.ensure_settings(db, [None, str(legacy)])
    assert "imported" in message
    assert settings_store.read(db)[1] == {"qbittorrent": {"url": "http://q", "username": "u",
                                                          "password": "p"}, "rules": []}
    assert legacy.read_bytes() == before
    assert settings_store.history(db, 1)[0]["source"] == "imported from config.yaml"


def test_once_settings_exist_the_file_is_never_read_again(db, tmp_path):
    settings_store.save(db, {"from": "database"})
    legacy = tmp_path / "config.yaml"
    legacy.write_text("from: file\n", encoding="utf-8")
    settings_store.ensure_settings(db, [str(legacy)])
    assert settings_store.read(db)[1] == {"from": "database"}


def test_a_fresh_install_starts_from_the_defaults(db):
    message = settings_store.ensure_settings(db, ["no-such-file.yaml"])
    assert "defaults" in message
    data = settings_store.read(db)[1]
    assert data["web"]["port"] == 8585
    assert data["qbittorrent"] == {"url": "", "username": "", "password": ""}


def test_prepare_uses_the_data_dir_from_the_environment(tmp_path):
    location = settings_store.prepare(announce=None)
    assert location == str(tmp_path / "data" / "inspectarr.db")
    assert settings_store.has_settings(location)
