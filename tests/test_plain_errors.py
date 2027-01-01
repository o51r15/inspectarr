"""
Unexpected errors reach the browser as sentences Inspectarr wrote, never as
the exception's own text (ui.routes._utils.plain_error).
"""
import logging
import sqlite3

import pytest
import requests

from core.arrs.base import ArrClientError
from core.config import SettingsInvalid
from core.deluge import DelugeError
from core.qbit import QBittorrentError
from tests.conftest import write_config
from ui.routes import _utils
from ui.routes._utils import plain_error

SECRET = "LEAK-/srv/private-http://10.0.0.5-KEY123"
HASH = "a" * 40


def _http(status):
    resp = requests.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(SECRET, response=resp)


def _wrapped(outer, inner):
    try:
        try:
            raise inner
        except Exception as exc:
            raise outer(f"HTTP error: {exc}")
    except Exception as exc:
        return exc


@pytest.mark.parametrize("exc,expected", [
    (requests.exceptions.ConnectTimeout(SECRET), "too long"),
    (requests.exceptions.ReadTimeout(SECRET), "too long"),
    (requests.exceptions.SSLError(SECRET), "secure connection"),
    (requests.exceptions.ConnectionError(SECRET), "Could not connect"),
    (requests.exceptions.InvalidHeader(SECRET), "Enter it again"),
    (requests.exceptions.MissingSchema(SECRET), "not valid"),
    (requests.exceptions.JSONDecodeError(SECRET, "", 0), "could not read"),
    (_http(401), "refused the saved key"), (_http(403), "refused the saved key"),
    (_http(404), "not at this address"), (_http(429), "too many"),
    (_http(502), "error of its own"), (_http(400), "refused the request"),
    (_wrapped(DelugeError, requests.exceptions.ConnectionError(SECRET)), "Could not connect"),
    (_wrapped(QBittorrentError, requests.exceptions.ConnectTimeout(SECRET)), "too long"),
    (QBittorrentError(SECRET), "torrent client refused"),
    (ArrClientError(SECRET), "could not use"),
    (sqlite3.OperationalError(SECRET), "database"),
    (PermissionError(13, SECRET), "file"),
    (SettingsInvalid(SECRET), "settings"),
    (KeyError(SECRET), "Something went wrong"),
])
def test_each_kind_of_error_has_its_own_words(exc, expected):
    message = plain_error(exc)
    assert expected in message and "LEAK" not in message and "KEY123" not in message


def test_the_real_error_is_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="inspectarr"):
        plain_error(KeyError("the-detail"))
        plain_error(requests.exceptions.ConnectionError("host-is-down"))
    assert "the-detail" in caplog.text and "host-is-down" in caplog.text


def test_a_malformed_key_stays_out_of_the_log(caplog):
    with caplog.at_level(logging.DEBUG, logger="inspectarr"):
        plain_error(requests.exceptions.InvalidHeader("... in header value: 'KEY123 '"))
    assert "InvalidHeader" in caplog.text and "KEY123" not in caplog.text


def test_a_loop_in_the_error_chain_ends():
    a, b = ValueError("a"), ValueError("b")
    a.__cause__, b.__cause__ = b, a
    assert len(_utils._chain(a)) == 2


def _boom(*args, **kwargs):
    raise RuntimeError(SECRET)


@pytest.mark.parametrize("method,path,body", [
    ("post", "/torrents/set-category", {"hash": HASH, "category": "x"}),
    ("post", "/torrents/pause", {"hash": HASH}),
    ("post", "/torrents/resume", {"hash": HASH}),
    ("post", "/torrents/delete", {"hash": HASH}),
    ("get", "/torrents", None),
    ("get", f"/torrents/{HASH}", None),
])
def test_torrent_routes_hide_the_error(client, monkeypatch, method, path, body):
    import ui.routes.torrents
    monkeypatch.setattr(ui.routes.torrents, "build_torrent_client", _boom)
    resp = getattr(client, method)(path, **({"json": body} if body else {}))
    text = resp.get_data(as_text=True)
    assert "Something went wrong" in text and "LEAK" not in text and "KEY123" not in text


@pytest.mark.parametrize("method,path", [
    ("post", "/webhook/sonarr"), ("post", "/indexers/rescore-reorder"), ("post", "/indexers/sync-only"),
    ("post", "/indexers/sync"), ("get", "/system/status/data"), ("get", "/system/tasks")])
def test_unreadable_settings_hide_the_error(client, monkeypatch, method, path):
    import core.config
    monkeypatch.setattr(core.config, "load_config", _boom)
    text = getattr(client, method)(path).get_data(as_text=True)
    assert "Something went wrong" in text and "LEAK" not in text and "KEY123" not in text


def test_notification_send_failure_hides_the_error(monkeypatch, caplog):
    import apprise
    from core import notify_targets as nt
    monkeypatch.setattr(apprise.Apprise, "notify", _boom)
    ok, problem = nt.send_now("json://localhost", "t", "b")
    assert ok is False and "Sending failed" in problem
    assert "LEAK" not in problem and "LEAK" not in caplog.text


def test_prompt_problems_keep_their_wording(client):
    short = client.post("/config/ai/prompts", json={"text": "short"})
    assert short.status_code == 400 and "too short" in short.get_json()["message"]
    gone = client.post("/config/ai/prompts/use", json={"id": 999})
    assert gone.status_code == 400 and "doesn't exist" in gone.get_json()["message"]
    bad = client.post("/config/ai/prompts/use", json={"id": "nope"})
    assert bad.status_code == 400 and bad.get_json()["message"] == "Choose a prompt."


def test_no_route_puts_exception_text_in_a_response():
    """New routes must use plain_error too. The three in config.py answer about
    text the person just typed (YAML errors, FieldError), as does notify.py."""
    import pathlib
    import re
    routes = pathlib.Path(_utils.__file__).parent
    found = [f.name for f in sorted(routes.glob("*.py")) for line in f.read_text(encoding="utf-8").splitlines()
             if re.search(r"str\(e(xc)?\)|\{e(xc)?\}", line) and "log" not in line]
    assert found == ["config.py"] * 3 + ["notify.py"]


def test_a_field_error_is_never_built_from_an_exception():
    """The Settings page shows a FieldError's text as it is (config.py), so
    that text must be a sentence written here, never another error's own
    words. Code scanning alert 77 asked exactly this question.

    Two things keep it true: FieldError is only raised in settings_schema.py,
    and no FieldError there is built from an exception that was caught.
    """
    import ast
    import pathlib
    root = pathlib.Path(_utils.__file__).parents[2]
    raised_in = sorted(
        str(f.relative_to(root)).replace("\\", "/")
        for folder in ("ui", "core") for f in (root / folder).rglob("*.py")
        if "raise FieldError(" in f.read_text(encoding="utf-8"))
    assert raised_in == ["ui/settings_schema.py"]

    tree = ast.parse((root / "ui" / "settings_schema.py").read_text(encoding="utf-8"))
    built_from_a_caught_error = []
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler) or not handler.name:
            continue
        for node in ast.walk(handler):
            if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                    and getattr(node.exc.func, "id", "") == "FieldError"
                    and any(isinstance(n, ast.Name) and n.id == handler.name
                            for n in ast.walk(node.exc))):
                built_from_a_caught_error.append(node.lineno)
    assert built_from_a_caught_error == []
