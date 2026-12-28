"""
A saved key or password is only ever sent to the server it was saved for
(ui.settings_schema.SECRET_ADDRESSES): by the Test buttons, and by a save that
moves the address while the key is still the mask.
"""
import copy
import io

import pytest
import requests
import yaml

from tests.conftest import read_config, write_config
from ui.settings_schema import FIELDS, SECRET_ADDRESSES, SECRET_MASK, same_server

ELSEWHERE = "http://elsewhere.test:8989"
SERVICES = {
    "qbit": ("qbittorrent",), "transmission": ("transmission",), "deluge": ("deluge",),
    "sonarr": ("arrs", "sonarr"), "radarr": ("arrs", "radarr"), "lidarr": ("arrs", "lidarr"),
    "prowlarr": ("prowlarr",),
}


def _section(data, service):
    for key in SERVICES[service]:
        data = data.setdefault(key, {})
    return data


def _secret_name(service):
    return "password" if service in ("qbit", "transmission", "deluge") else "api_key"


@pytest.fixture
def saved(config_path, base_config):
    data = copy.deepcopy(base_config)
    for service in SERVICES:
        _section(data, service).update({"url": f"http://{service}.test:1234",
                                        _secret_name(service): f"SAVED-{service}"})
    data["notifications"]["apprise"]["targets"] = [
        {"id": 1, "service": "gotify", "events": ["action"], "enabled": True,
         "fields": {"server": "https://gotify.test", "app_token": "SAVED-gotify"}},
        {"id": 2, "service": "email", "events": ["action"], "enabled": True,
         "fields": {"address": "me@mail.test", "password": "SAVED-email"}}]
    write_config(config_path, data)
    return data


@pytest.fixture
def wire(monkeypatch):
    """Every request that would have left, as one string each."""
    sent = []

    def send(self, req, **kwargs):
        sent.append(f"{req.url} {dict(req.headers)} {req.body}")
        resp = requests.Response()
        resp.status_code, resp._content, resp.url, resp.request = 200, b"{}", req.url, req
        return resp

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return sent


def _test_button(client, service, url, secret=SECRET_MASK):
    return client.post(f"/config/test/{service}",
                       json={"url": url, "username": "u", _secret_name(service): secret}).get_json()


# --- the Test buttons ---------------------------------------------------------

@pytest.mark.parametrize("service", SERVICES)
def test_saved_key_is_not_sent_to_another_server(client, saved, wire, service):
    answer = _test_button(client, service, ELSEWHERE)
    assert answer["ok"] is False and "Type it in again" in answer["message"]
    assert wire == []


@pytest.mark.parametrize("service", SERVICES)
def test_saved_key_still_works_with_the_saved_address(client, saved, wire, service):
    _test_button(client, service, f"http://{service}.test:1234/")
    assert wire and all(f"http://{service}.test:1234/" in line for line in wire)


def test_typed_key_works_with_any_address(client, saved, wire):
    _test_button(client, "sonarr", ELSEWHERE, "TYPED")
    assert "TYPED" in wire[0] and "SAVED" not in wire[0]


# --- same_server --------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://sonarr.test:8989", "http://sonarr.test:8989/", " http://SONARR.test:8989 ",
    "http://sonarr.test:8989/base", "sonarr.test:8989"])
def test_same_server(url):
    assert same_server(url, "http://sonarr.test:8989")


@pytest.mark.parametrize("url", [
    "", None, "https://sonarr.test:8989", "http://sonarr.test:9999", "http://sonarr.test",
    "http://sonarr.test:8989.evil.test", "http://sonarr.test:8989@evil.test",
    "http://evil.test\\@sonarr.test:8989", "http://evil.test#@sonarr.test:8989",
    "http://evil.test\t@sonarr.test:8989", "http://sonarr.test:bad", "http://[oops"])
def test_not_the_same_server(url):
    assert not same_server(url, "http://sonarr.test:8989")


def test_default_port_and_no_saved_address():
    assert same_server("http://sonarr.test:80", "http://sonarr.test")
    assert not same_server("http://sonarr.test", "")


# --- saving ---------------------------------------------------------------------

def _save(client, **fields):
    return client.post("/config/save", data=fields)


def _save_text(client, data):
    return client.post("/config/save", data={
        "edit_mode": "yaml", "raw_yaml": yaml.safe_dump(data, allow_unicode=True)})


@pytest.mark.parametrize("form", [
    {"sonarr_url": ELSEWHERE, "sonarr_api_key": SECRET_MASK},
    {"sonarr_url": ELSEWHERE},                               # the key left out altogether
])
def test_form_save_cannot_move_a_saved_key(client, config_path, saved, form):
    before = read_config(config_path)
    resp = _save(client, **form)
    assert resp.status_code == 200 and "Type it in again" in resp.get_data(as_text=True)
    assert read_config(config_path) == before


def test_form_save_moves_with_the_key_typed_again(client, config_path, saved):
    assert _save(client, sonarr_url=ELSEWHERE, sonarr_api_key="SAVED-sonarr").status_code == 302
    after = read_config(config_path)["arrs"]["sonarr"]
    assert (after["url"], after["api_key"]) == (ELSEWHERE, "SAVED-sonarr")


def test_address_cannot_be_moved_in_two_saves(client, config_path, saved):
    """Empty the address first, then fill in another: still refused."""
    _save(client, radarr_url="", radarr_api_key=SECRET_MASK)
    _save(client, radarr_url=ELSEWHERE, radarr_api_key=SECRET_MASK)
    assert read_config(config_path)["arrs"]["radarr"]["url"] != ELSEWHERE


def test_text_editor_and_upload_cannot_move_a_saved_key(client, config_path, saved):
    before = read_config(config_path)
    data = copy.deepcopy(before)
    data["prowlarr"].update(url=ELSEWHERE, api_key=SECRET_MASK)
    assert "Type it in again" in _save_text(client, data).get_data(as_text=True)
    upload = client.post("/config/settings/import", data={
        "file": (io.BytesIO(yaml.safe_dump(data, allow_unicode=True).encode()), "s.yaml")})
    assert upload.status_code == 400 and "address the file changes" in upload.get_json()["message"]
    assert read_config(config_path) == before


@pytest.mark.parametrize("index,field,secret", [
    (0, "server", "app_token"), (1, "address", "password"), (1, "smtp", "password")])
def test_text_editor_cannot_move_a_notification_secret(client, config_path, saved, index, field, secret):
    before = read_config(config_path)
    data = copy.deepcopy(before)
    data["notifications"]["apprise"]["targets"][index]["fields"].update(
        {field: "x@elsewhere.test" if field == "address" else "elsewhere.test", secret: SECRET_MASK})
    assert "Type it in again" in _save_text(client, data).get_data(as_text=True)
    assert read_config(config_path) == before


# --- nothing forgotten -----------------------------------------------------------

def test_every_secret_with_an_address_is_covered():
    """A new service with a url and a secret must be added to SECRET_ADDRESSES."""
    urls = {f.path for f in FIELDS if f.path[-1] == "url"}
    secrets = {f.path for f in FIELDS if f.kind == "secret" and f.path[:-1] + ("url",) in urls}
    assert secrets == set(SECRET_ADDRESSES.values())
