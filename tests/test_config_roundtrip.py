"""
Settings must not lose data.

The central test: render /config, submit exactly what a browser would send if
the user pressed Save without touching anything, and check that nothing the
form does not own has changed. Every past data-loss bug in this area
(BUG-10/11, B-14, B-21) would have failed it.
"""
import pytest
import yaml

from tests.conftest import read_config, write_config
from tests.formparse import form_fields


def _unchanged_form(client):
    html = client.get("/config").get_data(as_text=True)
    return form_fields(html, form_id="config-form")


def _save(client, fields):
    resp = client.post("/config/save", data=fields)
    if resp.status_code != 302:
        body = resp.get_data(as_text=True)
        start = body.find("alert-error")
        snippet = body[start:start + 400] if start >= 0 else body[:400]
        pytest.fail(f"save did not redirect ({resp.status_code}): {snippet}")
    return resp


def test_unchanged_submit_preserves_config(client, config_path):
    before = read_config(config_path)
    _save(client, _unchanged_form(client))
    after = read_config(config_path)

    # Keys with no form field must survive a form save.
    assert after["prowlarr"]["scoring"]["response_time_weight"] == 0.4
    assert after["prowlarr"]["ollama"]["model"] == "phi4:latest"
    # system_prompt is moved out of config.yaml into a stored prompt at start
    # (core/scoring_prompts.migrate_config_prompt), so it is gone, not lost.
    assert "system_prompt" not in after["prowlarr"]["ollama"]
    assert after["remediation"]["severity_overrides"] == {".rar": "LOW"}
    assert after["remediation"]["track_replacements"] is True

    # Keys the form does own must come back with the same value.
    assert after["remediation"]["operating_mode"] == "monitor"
    assert after["remediation"]["remediate_at"] == "HIGH"
    assert after["scanning"]["polling"]["interval_seconds"] == 900
    assert after["rules"] == before["rules"]
    assert after["arrs"] == before["arrs"]
    assert after["qbittorrent"] == before["qbittorrent"]
    # Notification events now live on each place to send to (notify_targets)
    # and the form no longer owns them, so a form save can't drop one (B-14:
    # it used to strip "quarantine"). test_notify_targets covers the places.
    assert after["notifications"]["apprise"]["targets"] == \
        before["notifications"]["apprise"].get("targets", [])


def test_second_unchanged_save_is_a_no_op(client, config_path):
    """After the first save normalises the file, saving again changes nothing."""
    _save(client, _unchanged_form(client))
    once = read_config(config_path)
    _save(client, _unchanged_form(client))
    assert read_config(config_path) == once


def test_deleting_middle_rule_keeps_later_rules(client, config_path, base_config):
    base_config["rules"] = [
        {"name": n, "category": "tv-sonarr", "app": "sonarr",
         "conditions": {"match_mode": "any", "bad_extensions": [".exe"]}}
        for n in ("first", "middle", "last")
    ]
    write_config(config_path, base_config)
    fields = _unchanged_form(client)
    for key in [k for k in fields.keys() if k.startswith("rule_") and k.endswith("_1")]:
        fields.poplist(key)
    _save(client, fields)
    assert [r["name"] for r in read_config(config_path)["rules"]] == ["first", "last"]


def test_yaml_mode_rejects_empty_document(client, config_path):    # BUG-05
    before = read_config(config_path)
    resp = client.post("/config/save", data={"edit_mode": "yaml", "raw_yaml": ""})
    assert resp.status_code == 200
    assert read_config(config_path) == before


def test_yaml_mode_rejects_misspelled_mode(client, config_path):
    """A typo in the setting that stops deletions must be refused, never absorbed."""
    data = read_config(config_path)
    data["remediation"]["operating_mode"] = "monitr"
    resp = client.post("/config/save",
                       data={"edit_mode": "yaml", "raw_yaml": yaml.safe_dump(data)})
    assert resp.status_code == 200
    assert read_config(config_path)["remediation"]["operating_mode"] == "monitor"


def test_unknown_top_level_key_survives(client, config_path, base_config):    # S2
    base_config["my_note"] = "kept by hand"
    write_config(config_path, base_config)
    _save(client, _unchanged_form(client))
    assert read_config(config_path).get("my_note") == "kept by hand"


# Settings live in the database now (core/settings_store.py), so YAML comments
# are not kept: the text editor shows and saves the settings themselves.

def test_text_editor_shows_the_stored_settings(client, config_path):
    html = client.get("/config").get_data(as_text=True)
    assert "on_arr_failure: delete" in html
    assert "sonarrkey" not in html                       # secrets stay masked


def test_text_editor_save_changes_the_settings_and_adds_a_version(client, config_path):
    from core import settings_store
    before = settings_store.latest_id(config_path)
    data = read_config(config_path)
    data["on_arr_failure"] = "abort"
    data["arrs"]["sonarr"]["api_key"] = "••••••••"      # masked, as the editor shows it
    resp = client.post("/config/save", data={"edit_mode": "yaml", "raw_yaml": yaml.safe_dump(data)})
    assert resp.status_code == 302
    after = read_config(config_path)
    assert after["on_arr_failure"] == "abort"
    assert after["arrs"]["sonarr"]["api_key"] == "sonarrkey"   # the mask restored it
    assert settings_store.latest_id(config_path) == before + 1
    assert settings_store.history(config_path, 1)[0]["source"] == "settings text editor"
