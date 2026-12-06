"""
tests/test_login.py -- the sign-in form, sessions, sign-out, API keys and the
command-line password reset (ui/auth.py, inspectarr.py --reset-password).
"""
import time
from types import SimpleNamespace

from tests.conftest import (PASSWORD, USERNAME, login_csrf, read_config, sign_in,
                            write_config)

PAGE = {"Accept": "text/html"}


def _events(app, name):
    rows, _ = app.config["STATE"].read_events(page=1, page_size=500)
    return [r for r in rows if r.get("event") == name]


# --- the form -------------------------------------------------------------------

def test_login_page_is_a_form_not_a_popup(app, auth_on):
    c = app.test_client()
    resp = c.get("/login")
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "WWW-Authenticate" not in resp.headers
    assert 'autocomplete="current-password"' in html
    assert 'name="remember"' in html


def test_signed_out_api_call_is_json_401_without_popup_header(app, auth_on):
    resp = app.test_client().get("/api/logs")
    assert resp.status_code == 401
    assert "WWW-Authenticate" not in resp.headers
    assert resp.get_json()["signed_in"] is False


def test_page_visit_redirects_to_login_and_back(app, auth_on):
    c = app.test_client()
    resp = c.get("/torrents?x=1", headers=PAGE)
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/login?next=")
    resp = sign_in(c, next_url="/torrents?x=1")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/torrents?x=1"


def test_wrong_password_is_refused_and_logged(app, auth_on):
    c = app.test_client()
    resp = sign_in(c, password="nope")
    assert resp.status_code == 401
    assert "don&#39;t match" in resp.get_data(as_text=True)
    assert c.get("/api/logs").status_code == 401
    assert _events(app, "sign_in_failed")


def test_wrong_username_is_refused(app, auth_on):
    assert sign_in(app.test_client(), username="root").status_code == 401


def test_sign_in_is_logged(app, signed_in):
    assert _events(app, "signed_in")


def test_missing_csrf_is_refused(app, auth_on):
    c = app.test_client()
    c.get("/login")
    resp = c.post("/login", data={"username": USERNAME, "password": PASSWORD})
    assert resp.status_code == 400
    assert c.get("/api/logs").status_code == 401


def test_cross_origin_post_is_refused(app, auth_on):
    c = app.test_client()
    token = login_csrf(c)
    resp = c.post("/login", data={"csrf": token, "username": USERNAME, "password": PASSWORD},
                  headers={"Origin": "http://evil.example"})
    assert resp.status_code == 403


def test_next_only_goes_to_this_site(app, auth_on):
    for bad in ("//evil.example/x", "http://evil.example", "evil", "/\t/evil.example",
                "/\n/evil.example", "/ /evil.example", "\\\\evil.example",
                "javascript:alert(1)"):
        c = app.test_client()
        resp = sign_in(c, next_url=bad)
        assert resp.headers["Location"] == "/", repr(bad)


def test_backslash_tricks_stay_on_this_site():
    from urllib.parse import urlparse
    from ui.auth import _safe_next
    for raw in ("/\\evil.example", "/\\/evil.example", "\\/evil.example"):
        out = _safe_next(raw)
        assert out.startswith("/") and not out.startswith("//"), repr(raw)
        assert not urlparse(out).netloc, repr(raw)


def test_pause_after_repeated_wrong_passwords(app, auth_on):
    c = app.test_client()
    for _ in range(5):
        assert sign_in(c, password="nope").status_code == 401
    # Even the right password waits out the pause.
    resp = sign_in(c)
    assert resp.status_code == 429
    assert "Try again in" in resp.get_data(as_text=True)


def test_login_redirects_home_when_auth_off(client):
    resp = client.get("/login")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"


def test_legacy_plaintext_password_is_upgraded(app, config_path):
    data = read_config(config_path)
    data["web"]["auth"] = {"enabled": True, "username": USERNAME, "password": PASSWORD}
    write_config(config_path, data)
    assert sign_in(app.test_client()).status_code == 302
    stored = read_config(config_path)["web"]["auth"]["password"]
    assert stored.startswith(("pbkdf2:", "scrypt:"))


# --- sessions ---------------------------------------------------------------------

def _cookie(resp):
    return next(v for k, v in resp.headers.items()
                if k == "Set-Cookie" and v.startswith("inspectarr_session="))


def test_session_cookie_flags_and_lifetime(app, auth_on):
    short = _cookie(sign_in(app.test_client()))
    assert "HttpOnly" in short and "SameSite=Lax" in short
    assert "Expires=" not in short          # ends with the browser
    long = _cookie(sign_in(app.test_client(), remember=True))
    assert "Expires=" in long


def test_session_expires(app, signed_in):
    assert signed_in.get("/api/logs").status_code == 200
    with signed_in.session_transaction() as s:
        s["exp"] = time.time() - 1
    assert signed_in.get("/api/logs").status_code == 401


def test_password_change_signs_everyone_out(app, config_path, signed_in):
    from werkzeug.security import generate_password_hash
    data = read_config(config_path)
    data["web"]["auth"]["password"] = generate_password_hash("another-pass")
    write_config(config_path, data)
    assert signed_in.get("/api/logs").status_code == 401


def test_forged_cookie_values_do_not_sign_in(app, auth_on):
    c = app.test_client()
    with c.session_transaction() as s:
        s["user"] = USERNAME
        s["exp"] = time.time() + 3600
        s["fp"] = "0" * 24
    assert c.get("/api/logs").status_code == 401


# --- sign-out ----------------------------------------------------------------------

def test_sign_out_needs_post_with_token(app, signed_in):
    resp = signed_in.get("/logout")
    assert resp.status_code == 302
    assert signed_in.get("/api/logs").status_code == 200    # GET did nothing

    signed_in.post("/logout", data={"csrf": "wrong"})
    assert signed_in.get("/api/logs").status_code == 200    # bad token did nothing

    with signed_in.session_transaction() as s:
        token = s["csrf"]
    resp = signed_in.post("/logout", data={"csrf": token})
    assert resp.status_code == 302
    assert "signed_out=1" in resp.headers["Location"]
    assert signed_in.get("/api/logs").status_code == 401
    assert _events(app, "signed_out")


def test_pages_carry_the_sign_out_form(app, signed_in):
    html = signed_in.get("/", headers=PAGE).get_data(as_text=True)
    assert 'action="/logout"' in html and 'name="csrf"' in html


# --- API keys ----------------------------------------------------------------------

def test_api_key_create_use_revoke(app, signed_in):
    assert signed_in.get("/config/api-key").get_json()["exists"] is False
    made = signed_in.post("/config/api-key/new").get_json()
    key = made["key"]
    assert key.startswith("ia_") and made["hint"] == key[-4:]

    script = app.test_client()
    assert script.get("/api/logs", headers={"X-Api-Key": key}).status_code == 200
    assert script.get("/api/logs", headers={"X-Api-Key": key + "x"}).status_code == 401
    # The key opens /api/* only, not the settings pages.
    assert script.get("/config/api-key", headers={"X-Api-Key": key}).status_code == 401

    # Only the hash is stored.
    state = app.config["STATE"]
    assert state.get_app_state("api_key_hash") != key

    signed_in.post("/config/api-key/revoke")
    assert script.get("/api/logs", headers={"X-Api-Key": key}).status_code == 401
    assert _events(app, "api_key_created") and _events(app, "api_key_revoked")


def test_new_api_key_replaces_old(app, signed_in):
    first = signed_in.post("/config/api-key/new").get_json()["key"]
    second = signed_in.post("/config/api-key/new").get_json()["key"]
    script = app.test_client()
    assert script.get("/api/logs", headers={"X-Api-Key": first}).status_code == 401
    assert script.get("/api/logs", headers={"X-Api-Key": second}).status_code == 200


def test_api_key_endpoints_need_sign_in(app, auth_on):
    assert app.test_client().post("/config/api-key/new").status_code == 401


# --- always open / fail closed -----------------------------------------------------

def test_health_and_static_stay_open(app, auth_on):
    c = app.test_client()
    assert c.get("/api/health").status_code in (200, 503)
    assert c.get("/api/health?deps=1").status_code == 401
    assert c.get("/static/css/components.css").status_code == 200


def test_unreadable_settings_fail_closed(app, auth_on, monkeypatch):
    import core.config

    def broken(*a, **k):
        raise OSError("disk gone")
    monkeypatch.setattr(core.config, "load_raw_config", broken)
    resp = app.test_client().get("/api/logs")
    assert resp.status_code == 503
    assert "disk gone" not in resp.get_data(as_text=True)


# --- inspectarr.py --reset-password ---------------------------------------------------

def _answers(*values):
    it = iter(values)
    return lambda prompt="": next(it)


def test_reset_password(app, config_path, auth_on, capsys):
    import inspectarr
    rc = inspectarr._reset_password(SimpleNamespace(config=None),
                                    _answers("brand-new-pass", "brand-new-pass"))
    assert rc == 0
    assert read_config(config_path)["web"]["auth"]["username"] == USERNAME
    assert sign_in(app.test_client()).status_code == 401
    assert sign_in(app.test_client(), password="brand-new-pass").status_code == 302


def test_reset_password_refuses_short_or_mismatched(config_path, auth_on):
    import inspectarr
    before = read_config(config_path)["web"]["auth"]["password"]
    assert inspectarr._reset_password(SimpleNamespace(config=None), _answers("short")) == 1
    assert inspectarr._reset_password(SimpleNamespace(config=None),
                                      _answers("long-enough-1", "long-enough-2")) == 1
    assert read_config(config_path)["web"]["auth"]["password"] == before
