"""
Behind a reverse proxy (INSPECTARR_TRUSTED_PROXIES): the visitor's own
address, not the proxy's, is what the wrong-password pause and the event log
see. Off by default, because without a proxy those headers can be faked.
"""
import pytest

from tests.conftest import PASSWORD, USERNAME, login_csrf


def _build(config_path, monkeypatch, fake_client, hops):
    import core.torrent_client
    import ui.routes.torrents
    factory = lambda cfg: fake_client  # noqa: E731
    monkeypatch.setattr(core.torrent_client, "build_torrent_client", factory)
    monkeypatch.setattr(ui.routes.torrents, "build_torrent_client", factory)
    if hops is None:
        monkeypatch.delenv("INSPECTARR_TRUSTED_PROXIES", raising=False)
    else:
        monkeypatch.setenv("INSPECTARR_TRUSTED_PROXIES", hops)
    from web import create_app
    app = create_app(config_path)
    app.config["TESTING"] = True
    return app


PROXY = {"REMOTE_ADDR": "172.17.0.1"}      # every request arrives from the proxy


def _try(app, visitor, password):
    c = app.test_client()
    token = login_csrf(c)
    return c.post("/login", data={"csrf": token, "username": USERNAME, "password": password},
                  headers={"X-Forwarded-For": visitor}, environ_base=PROXY)


@pytest.fixture
def close_after():
    apps = []
    yield apps.append
    for a in apps:
        a.config["STATE"].close()


def test_behind_a_trusted_proxy_one_visitor_cannot_lock_out_another(
        config_path, monkeypatch, fake_client, auth_on, close_after):
    app = _build(config_path, monkeypatch, fake_client, "1")
    close_after(app)
    for _ in range(5):
        assert _try(app, "203.0.113.9", "wrong").status_code == 401
    assert _try(app, "203.0.113.9", PASSWORD).status_code == 429       # that visitor waits
    assert _try(app, "198.51.100.7", PASSWORD).status_code == 302      # everyone else doesn't
    failed = [e for e in app.config["STATE"].read_events(page_size=50)[0]
              if e.get("event") == "sign_in_failed"]
    assert failed and failed[0]["ip"] == "203.0.113.9"                 # the visitor, not the proxy


def test_without_the_setting_forwarded_headers_are_ignored(
        config_path, monkeypatch, fake_client, auth_on, close_after):
    app = _build(config_path, monkeypatch, fake_client, None)
    close_after(app)
    for _ in range(5):
        _try(app, "203.0.113.9", "wrong")
    # a made-up header does not get round the pause
    assert _try(app, "198.51.100.7", PASSWORD).status_code == 429


def test_a_proxy_that_rewrites_host_does_not_break_saving(
        config_path, monkeypatch, fake_client, close_after):
    """nginx's default sends Host: <the upstream>. The browser's Origin is the
    public name, so the cross-site check needs X-Forwarded-Host to match."""
    browser = {"Origin": "https://ia.example.net", "X-Forwarded-Host": "ia.example.net",
               "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"}
    app = _build(config_path, monkeypatch, fake_client, None)
    close_after(app)
    r = app.test_client().post("/logs/clear", headers={**browser, "Host": "inspectarr:8585"},
                               environ_base=PROXY)
    assert r.status_code == 403                    # without the setting: refused
    app = _build(config_path, monkeypatch, fake_client, "1")
    close_after(app)
    r = app.test_client().post("/logs/clear", headers={**browser, "Host": "inspectarr:8585"},
                               environ_base=PROXY)
    assert r.status_code == 302                    # with it: the public name is used


@pytest.mark.parametrize("value,hops", [("", 0), ("0", 0), ("no", 0), ("1", 1), ("true", 1),
                                        ("2", 2), ("abc", 0), ("9", 0), ("-1", 0)])
def test_setting_values(monkeypatch, value, hops):
    from web import trusted_proxy_hops
    monkeypatch.setenv("INSPECTARR_TRUSTED_PROXIES", value)
    assert trusted_proxy_hops() == hops
