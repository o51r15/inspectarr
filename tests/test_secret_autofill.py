"""
A browser's password manager filling the Settings page must not be able to
overwrite stored keys (2026-11-28: one saved password was written over the
qBittorrent password and every API key, and every service refused Inspectarr).
"""
import glob
import os
import re

import pytest
from werkzeug.datastructures import MultiDict
from werkzeug.security import generate_password_hash

from ui.settings_schema import SECRET_MASK, FieldError, form_to_updates

FILLED = "n0t-a-real-password!"
STORED = {
    "qbittorrent": {"password": "qbit-secret"},
    "arrs": {"sonarr": {"api_key": "a" * 32}, "radarr": {"api_key": "b" * 32},
             "lidarr": {"api_key": ""}},
    "prowlarr": {"api_key": "c" * 32},
    "web": {"auth": {"username": "admin", "password": generate_password_hash(FILLED)}},
}


def _save(**fields):
    return form_to_updates(MultiDict(fields), STORED)


def test_same_new_value_in_several_secret_boxes_is_refused():
    with pytest.raises(FieldError) as err:
        _save(qbit_password=FILLED + "x", sonarr_api_key=FILLED + "x",
              radarr_api_key=FILLED + "x", prowlarr_api_key=SECRET_MASK)
    msg = str(err.value)
    assert "Nothing was saved" in msg
    assert "qBittorrent password" in msg and "Sonarr API key" in msg and "Radarr API key" in msg
    assert "Prowlarr" not in msg               # left as the mask, so not part of it


def test_the_login_password_in_a_key_box_is_refused():
    with pytest.raises(FieldError) as err:
        _save(sonarr_api_key=FILLED, radarr_api_key=SECRET_MASK)
    assert "Sonarr API key" in str(err.value)
    assert "login password" in str(err.value)


def test_one_new_key_typed_by_hand_is_saved():
    updates = _save(sonarr_api_key="d" * 32, radarr_api_key=SECRET_MASK, prowlarr_api_key=SECRET_MASK)
    assert updates == {"arrs": {"sonarr": {"api_key": "d" * 32}}}


def test_different_new_keys_are_saved():
    updates = _save(sonarr_api_key="d" * 32, radarr_api_key="e" * 32)
    assert updates["arrs"]["sonarr"]["api_key"] == "d" * 32
    assert updates["arrs"]["radarr"]["api_key"] == "e" * 32


def test_clearing_several_secrets_is_allowed():
    updates = _save(sonarr_api_key="", radarr_api_key="")
    assert updates["arrs"]["sonarr"]["api_key"] == ""
    assert updates["arrs"]["radarr"]["api_key"] == ""


def test_masks_everywhere_change_nothing():
    assert _save(qbit_password=SECRET_MASK, sonarr_api_key=SECRET_MASK,
                 radarr_api_key=SECRET_MASK, prowlarr_api_key=SECRET_MASK) == {}


def test_without_a_login_password_only_the_repeat_check_applies():
    stored = {k: v for k, v in STORED.items() if k != "web"}
    updates = form_to_updates(MultiDict({"sonarr_api_key": FILLED}), stored)
    assert updates["arrs"]["sonarr"]["api_key"] == FILLED


def test_every_password_box_on_the_settings_page_is_shielded_from_autofill():
    root = os.path.join(os.path.dirname(__file__), "..", "ui", "templates")
    boxes = []
    for path in glob.glob(os.path.join(root, "**", "*.html"), recursive=True):
        if os.path.basename(path) == "login.html":
            continue    # the one box a password manager SHOULD fill (below)
        text = open(path, encoding="utf-8").read()
        boxes += [(os.path.basename(path), tag) for tag in
                  re.findall(r'<input\s+type="password"[^>]*>', text, flags=re.S)]
    assert boxes, "expected password boxes on the Settings page"
    for name, tag in boxes:
        assert "readonly" in tag and "data-secret" in tag, f"{name}: {tag[:80]}"
        assert 'autocomplete="off"' in tag, f"{name}: {tag[:80]}"


def test_sign_in_box_is_left_open_to_password_managers():
    path = os.path.join(os.path.dirname(__file__), "..", "ui", "templates", "login.html")
    text = open(path, encoding="utf-8").read()
    tags = re.findall(r'<input\s+type="password"[^>]*>', text, flags=re.S)
    assert len(tags) == 1
    assert 'autocomplete="current-password"' in tags[0]
    assert "readonly" not in tags[0] and "data-secret" not in tags[0]
