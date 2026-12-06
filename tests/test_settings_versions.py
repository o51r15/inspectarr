"""
Settings -> System: earlier versions (the undo), download and upload of all
settings, and the page itself once settings live in the database.
"""
import io

import yaml

from core import settings_store
from tests.conftest import read_config, write_config


def _versions(client):
    d = client.get("/config/settings/versions").get_json()
    assert d["ok"]
    return d["versions"]


def test_versions_list_newest_first_without_values(client, config_path):
    data = read_config(config_path)
    data["arrs"]["sonarr"]["api_key"] = "brand-new-key"
    write_config(config_path, data)
    versions = _versions(client)
    assert versions[0]["current"] is True
    assert "arrs.sonarr.api_key" in versions[0]["changed"]
    assert "brand-new-key" not in repr(versions) and "sonarrkey" not in repr(versions)


def test_restore_brings_an_old_version_back_as_a_new_one(client, config_path):
    first = settings_store.latest_id(config_path)
    data = read_config(config_path)
    data["on_arr_failure"] = "abort"
    write_config(config_path, data)
    resp = client.post("/config/settings/restore", json={"id": first})
    assert resp.status_code == 200 and resp.get_json()["ok"]
    assert read_config(config_path)["on_arr_failure"] == "delete"
    assert _versions(client)[0]["source"] == f"Restored version {first}"


def test_a_version_that_would_not_load_is_not_restored(client, config_path):
    good = read_config(config_path)
    bad = dict(good, qbittorrent={"url": "", "username": "", "password": ""})
    write_config(config_path, bad)
    broken = settings_store.latest_id(config_path)
    write_config(config_path, good)
    resp = client.post("/config/settings/restore", json={"id": broken})
    assert resp.status_code == 400
    assert read_config(config_path) == good


def test_restoring_a_missing_or_bad_id(client, config_path):
    assert client.post("/config/settings/restore", json={"id": 9999}).status_code == 404
    assert client.post("/config/settings/restore", json={"id": "x"}).status_code == 400


def test_download_has_every_setting_with_secrets_masked(client, config_path):
    resp = client.get("/config/settings/export")
    assert resp.status_code == 200
    assert "attachment" in resp.headers["Content-Disposition"]
    text = resp.get_data(as_text=True)
    assert "sonarrkey" not in text
    data = yaml.safe_load(text)
    assert data["arrs"]["sonarr"]["api_key"] == "••••••••"
    assert data["rules"] == read_config(config_path)["rules"]


def _upload(client, text, name="settings.yaml"):
    return client.post("/config/settings/import", content_type="multipart/form-data",
                       data={"file": (io.BytesIO(text.encode("utf-8")), name)})


def test_upload_replaces_settings_and_keeps_masked_secrets(client, config_path):
    text = client.get("/config/settings/export").get_data(as_text=True)
    data = yaml.safe_load(text)
    data["on_arr_failure"] = "abort"
    resp = _upload(client, yaml.safe_dump(data))
    assert resp.status_code == 200 and resp.get_json()["ok"]
    after = read_config(config_path)
    assert after["on_arr_failure"] == "abort"
    assert after["arrs"]["sonarr"]["api_key"] == "sonarrkey"
    assert _versions(client)[0]["source"] == "Uploaded settings file"


def test_bad_uploads_change_nothing(client, config_path):
    before = read_config(config_path)
    assert _upload(client, "a: [unclosed").status_code == 400            # not YAML
    assert _upload(client, "just text").status_code == 400               # not a mapping
    bad = dict(before, qbittorrent={"url": "", "username": "", "password": ""})
    assert _upload(client, yaml.safe_dump(bad)).status_code == 400       # would not load
    assert client.post("/config/settings/import").status_code == 400     # no file
    assert read_config(config_path) == before


def test_a_refused_upload_says_what_is_wrong(client, config_path):
    bad = dict(read_config(config_path), qbittorrent={"url": "", "username": "", "password": ""})
    bad["remediation"] = dict(bad["remediation"], operating_mode="monitr")
    message = _upload(client, yaml.safe_dump(bad)).get_json()["message"]
    assert "qbittorrent.url is required" in message
    assert "operating_mode" in message and "monitr" in message
    assert "Traceback" not in message and "validation failed" not in message


def test_settings_problems_lists_every_problem_without_raising():
    from core.config import settings_problems
    assert settings_problems({"qbittorrent": {"url": "http://q", "username": "", "password": ""}}) == []
    problems = settings_problems({"qbittorrent": {"url": "", "username": "", "password": ""},
                                  "on_arr_failure": "explode"})
    assert any("qbittorrent.url" in p for p in problems)
    assert any("on_arr_failure" in p for p in problems)
    assert settings_problems({"qbittorrent": "not a section"}) == [
        "Some settings are missing or not in the expected form "
        "(for example a section that should be a list is a single value)."]


def test_settings_page_offers_the_new_controls_and_not_the_database_path_field(client, config_path):
    html = client.get("/config").get_data(as_text=True)
    assert "All settings as text" in html and "Earlier versions" in html
    assert "/config/settings/export" in html
    assert 'name="db_file"' not in html


def test_backup_holds_a_consistent_database_and_readable_settings(client, config_path):
    import os
    import sqlite3
    import zipfile
    d = client.post("/config/backups/create").get_json()
    assert d["ok"], d
    name = d["message"].split(": ")[1].split(" ")[0]
    path = os.path.join(os.path.dirname(config_path), "backups", name)
    with zipfile.ZipFile(path) as zf:
        assert sorted(zf.namelist()) == ["inspectarr.db", "settings.yaml"]
        settings = yaml.safe_load(zf.read("settings.yaml"))
        zf.extract("inspectarr.db", os.path.dirname(path))
    assert settings == read_config(config_path)
    conn = sqlite3.connect(os.path.join(os.path.dirname(path), "inspectarr.db"))
    assert conn.execute("SELECT COUNT(*) FROM settings_revisions").fetchone()[0] >= 1
    conn.close()


def test_a_fresh_install_still_gets_its_database(tmp_path, monkeypatch):
    """Settings that do not load yet (no qBittorrent address) must not leave
    the app without its database."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INSPECTARR_DATA_DIR", str(tmp_path / "data"))
    location = settings_store.prepare(announce=None)
    from web import create_app
    app = create_app(location)
    try:
        assert app.config["STATE"] is not None
        client = app.test_client()
        assert client.get("/config").status_code == 200
        assert client.get("/").status_code == 200
    finally:
        app.config["STATE"].close()
