"""
ui/auth.py -- sign-in for the web UI, and API keys for scripts.

When web.auth.enabled is on:

  * browsers sign in on /login and get a signed session cookie (HttpOnly,
    SameSite=Lax). A session lasts 12 hours, or 30 days with "Keep me signed
    in". Changing the username or password signs every session out.
  * page visits without a session are sent to /login (and back afterwards);
    background requests and scripts get a JSON 401 -- never a
    WWW-Authenticate header, which is what made browsers show the old pop-up.
  * /api/* also accepts an API key (X-Api-Key header) created in
    Settings -> System. Only its SHA-256 is stored.
  * repeated wrong passwords from one address get a growing pause.

Always open: /login, /static/*, /webhook/* (their own secret) and the bare
/api/health probe (Docker's healthcheck).

Fails closed: if the settings cannot be read, every protected page answers
503 rather than letting anyone in (this replaces the old fail-open SEC-04).

Passwords are stored as werkzeug hashes (H-01); a legacy plaintext password
is upgraded on the first successful sign-in.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from urllib.parse import urlparse

from flask import (Blueprint, Response, current_app, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

log = logging.getLogger("inspectarr")

auth_bp = Blueprint("auth", __name__)

_HASH_PREFIXES = ("pbkdf2:", "scrypt:")
SHORT_SESSION_S = 12 * 3600
LONG_SESSION_S = 30 * 86400

NO_PASSWORD_MESSAGE = ("Sign-in is switched on, but no password has been set, so nobody can "
                       "sign in. Set one on the server with the command below.")

FREE_TRIES = 5            # wrong passwords before the first pause
FIRST_PAUSE_S = 30
MAX_PAUSE_S = 15 * 60


def _is_hashed(value: str) -> bool:
    return isinstance(value, str) and value.startswith(_HASH_PREFIXES)


# --- reading the login settings ----------------------------------------------

class SettingsUnreadable(Exception):
    pass


def read_auth_block(config_path: str) -> dict:
    """The web.auth settings. {} if they cannot be read (for display only:
    check_auth uses _auth_settings, which fails closed)."""
    try:
        return _auth_settings(config_path)
    except SettingsUnreadable:
        return {}


def _auth_settings(config_path: str) -> dict:
    try:
        from core.config import load_raw_config
        raw = load_raw_config(config_path) or {}
        return (raw.get("web") or {}).get("auth") or {}
    except Exception as exc:
        raise SettingsUnreadable() from exc


def _fingerprint(auth: dict, secret_key=None) -> str:
    """Changes whenever the username or password does, ending old sessions.

    The session cookie is signed but readable, so this is keyed with the
    server's secret: the cookie cannot be used to test password guesses
    offline (which matters for a legacy plaintext password)."""
    material = f"{auth.get('username', '')}\0{auth.get('password', '')}".encode("utf-8")
    key = current_app.secret_key if secret_key is None else secret_key
    secret = str(key or "").encode("utf-8")
    return hmac.new(secret, material, hashlib.sha256).hexdigest()[:24]


def _session_valid(auth: dict, user, exp, fp, secret_key=None) -> bool:
    if not user or not isinstance(user, str):
        return False
    try:
        if time.time() > float(exp or 0):
            return False
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(str(fp or ""), _fingerprint(auth, secret_key)):
        return False
    return hmac.compare_digest(user, str(auth.get("username", "")))


def _signed_in(auth: dict) -> bool:
    return _session_valid(auth, session.get("user"), session.get("exp"), session.get("fp"))


def session_guard():
    """For a response that stays open (the live event stream): a function
    that says whether this request's sign-in still holds. The sign-in is
    only checked when a request starts, so without this an open stream would
    keep going after the session ran out or the password was changed."""
    config_path = current_app.config["CONFIG_PATH"]
    secret_key = current_app.secret_key
    user, exp, fp = session.get("user"), session.get("exp"), session.get("fp")

    def still_signed_in() -> bool:
        try:
            auth = _auth_settings(config_path)
        except SettingsUnreadable:
            return False                                   # fail closed, like check_auth
        if not auth.get("enabled", False):
            return True
        return _session_valid(auth, user, exp, fp, secret_key)

    return still_signed_in


# --- API keys -------------------------------------------------------------------

def _state():
    return current_app.config.get("STATE")


def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def api_key_status(state) -> dict:
    if state is None or not state.get_app_state("api_key_hash"):
        return {"exists": False}
    return {"exists": True, "hint": state.get_app_state("api_key_hint") or "",
            "created": state.get_app_state("api_key_created") or ""}


def new_api_key(state) -> str:
    """Make a new key (replacing any old one) and return it. Shown once."""
    from datetime import datetime, timezone
    key = "ia_" + secrets.token_urlsafe(32)
    state.set_app_state("api_key_hash", _key_hash(key))
    state.set_app_state("api_key_hint", key[-4:])
    state.set_app_state("api_key_created", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return key


def revoke_api_key(state) -> None:
    for k in ("api_key_hash", "api_key_hint", "api_key_created"):
        state.set_app_state(k, "")


def _api_key_ok() -> bool:
    key = request.headers.get("X-Api-Key") or ""
    state = _state()
    if not key or state is None:
        return False
    stored = state.get_app_state("api_key_hash") or ""
    return bool(stored) and hmac.compare_digest(stored, _key_hash(key))


# --- the gate on every request ----------------------------------------------------

def _cross_origin_write() -> bool:
    """
    SEC-1 (CSRF): a page on another site can make the browser send forms
    here with the session cookie attached. Browsers send Origin (and/or
    Referer) on such requests -- reject writes whose origin host doesn't
    match our Host. Non-browser clients (curl, scripts) send neither header
    and are allowed (they need an API key on /api/* when sign-in is on).
    """
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return False
    for header in ("Origin", "Referer"):
        val = request.headers.get(header)
        if val:
            host = urlparse(val).netloc
            return bool(host) and host != request.host
    return False


def _wants_page() -> bool:
    """A browser navigating to a page (redirect to /login) rather than a
    script or a background request (JSON 401)."""
    return request.method == "GET" and "text/html" in (request.headers.get("Accept") or "")


def _browser_form_post() -> bool:
    """A page's own <form> submitted by the browser (Settings Save, Clear log),
    as opposed to fetch() or a script: those don't ask for HTML."""
    if request.method == "GET" or request.path.startswith("/api/"):
        return False
    if "text/html" not in (request.headers.get("Accept") or ""):
        return False
    ctype = request.mimetype or ""
    return ctype in ("application/x-www-form-urlencoded", "multipart/form-data")


def _back_to_referring_page() -> str:
    """The page the form was on, if it was on this site; otherwise home."""
    ref = urlparse(request.headers.get("Referer") or "")
    if ref.netloc and ref.netloc != request.host:
        return "/"
    return ref.path + (f"?{ref.query}" if ref.query else "") if ref.path else "/"


def _safe_next(target: str | None) -> str:
    """Only paths on this site: no scheme, no host, no //evil.example.

    Browsers treat a backslash like a slash and silently drop tabs and
    newlines, so "/\\evil" and "/<tab>/evil" would both become //evil."""
    if not target:
        return "/"
    target = target.replace("\\", "")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return "/"
    parts = urlparse(target)
    if (not parts.scheme and not parts.netloc
            and target.startswith("/") and not target.startswith("//")):
        return target
    return "/"


def check_auth(config_path: str):
    """before_request hook. Returns a response to stop the request, or None."""
    path = request.path
    if path.startswith("/static/") or path.startswith("/webhook/"):
        return None
    # The bare health probe stays open for Docker's healthcheck; ?deps=1
    # reaches out to the network, so that variant needs sign-in.
    if path == "/api/health" and not request.args.get("deps"):
        return None

    if _cross_origin_write():
        return Response("Cross-origin request rejected.", 403)

    if path in ("/login", "/logout"):
        return None

    try:
        auth = _auth_settings(config_path)
    except SettingsUnreadable:
        log.error("Sign-in check: the settings could not be read; refusing the request")
        return Response("Inspectarr could not read its settings, so it cannot check who you are. "
                        "See the server log (docker logs inspectarr).", 503,
                        {"Content-Type": "text/plain; charset=utf-8"})

    if not auth.get("enabled", False):
        return None
    if path.startswith("/api/") and _api_key_ok():
        return None
    if _signed_in(auth):
        return None

    if _wants_page():
        nxt = request.full_path if request.query_string else path
        return redirect(url_for("auth.login", next=_safe_next(nxt)))
    if _browser_form_post():
        # The session ended while the page was open. What was typed is lost
        # either way; a sign-in page and the way back beat a screen of JSON.
        return redirect(url_for("auth.login", next=_safe_next(_back_to_referring_page())), 303)
    return jsonify({"ok": False, "message": "Sign in to Inspectarr first.",
                    "signed_in": False}), 401


# --- repeated wrong passwords -----------------------------------------------------

_FAILS: dict = {}
_FAILS_LOCK = threading.Lock()


def _client_ip() -> str:
    return request.remote_addr or "unknown"


def _pause_left(ip: str) -> int:
    with _FAILS_LOCK:
        _, until = _FAILS.get(ip, (0, 0.0))
    return max(0, int(until - time.time() + 0.999))


def _record_failure(ip: str) -> None:
    with _FAILS_LOCK:
        count, _ = _FAILS.get(ip, (0, 0.0))
        count += 1
        pause = 0.0
        if count >= FREE_TRIES:
            pause = min(MAX_PAUSE_S, FIRST_PAUSE_S * 2 ** (count - FREE_TRIES))
        _FAILS[ip] = (count, time.time() + pause)


def _clear_failures(ip: str) -> None:
    with _FAILS_LOCK:
        _FAILS.pop(ip, None)


def reset_failures() -> None:
    """For tests."""
    with _FAILS_LOCK:
        _FAILS.clear()


# --- the sign-in form ------------------------------------------------------------

def csrf_token() -> str:
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        session["csrf"] = token
    return token


def _csrf_ok() -> bool:
    sent = request.form.get("csrf") or ""
    return bool(sent) and hmac.compare_digest(sent, str(session.get("csrf") or ""))


def _event(level: str, event: str, **fields) -> None:
    state = _state()
    if state is None:
        return
    try:
        state.write_log({"level": level, "event": event, "ip": _client_ip(), **fields})
    except Exception:
        log.debug("could not record %s", event, exc_info=True)


def _migrate_password(config_path: str, plaintext: str) -> None:
    """H-01: replace a legacy plaintext password with its hash (best effort)."""
    try:
        from core import config_store
        doc = config_store.load_document(config_path)
        config_store.merge_into(
            doc.data, {"web": {"auth": {"password": generate_password_hash(plaintext)}}})
        config_store.save_document(config_path, doc, "login password upgrade")
        log.info("Password auto-migrated to hash")
    except Exception as exc:
        log.warning(f"Password migration failed (non-fatal): {exc}")


def _render_login(error: str = "", status: int = 200, username: str = ""):
    return render_template("login.html", error=error, username=username,
                           next=_safe_next(request.values.get("next")),
                           signed_out=request.args.get("signed_out") == "1",
                           csrf=csrf_token()), status


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    config_path = current_app.config["CONFIG_PATH"]
    auth = read_auth_block(config_path)
    nxt = _safe_next(request.values.get("next"))
    if not auth.get("enabled"):
        return redirect(nxt)
    if not str(auth.get("password") or ""):
        # Settings refuse to save this, but an older install or a hand-edited
        # backup can still get here. Nobody can sign in; say how to fix it.
        return _render_login(NO_PASSWORD_MESSAGE, 503 if request.method == "POST" else 200)
    if request.method == "GET":
        if _signed_in(auth):
            return redirect(nxt)
        return _render_login()

    ip = _client_ip()
    username = (request.form.get("username") or "").strip()
    if not _csrf_ok():
        return _render_login("Your sign-in page had expired. Please try again.", 400, username)
    wait = _pause_left(ip)
    if wait:
        return _render_login(f"Too many wrong passwords. Try again in {wait} seconds.", 429, username)

    password = request.form.get("password") or ""
    stored = str(auth.get("password", ""))
    user_ok = hmac.compare_digest(username, str(auth.get("username", "")))
    if _is_hashed(stored):
        pass_ok = check_password_hash(stored, password)
    else:
        pass_ok = bool(stored) and hmac.compare_digest(password, stored)

    if not (user_ok and pass_ok):
        _record_failure(ip)
        _event("WARNING", "sign_in_failed", username=username[:64])
        return _render_login("That username and password don't match.", 401, username)

    if not _is_hashed(stored):
        _migrate_password(config_path, password)
        auth = read_auth_block(config_path)

    _clear_failures(ip)
    remember = request.form.get("remember") == "on"
    session.clear()
    session.permanent = remember
    session["user"] = username
    session["fp"] = _fingerprint(auth)
    session["exp"] = time.time() + (LONG_SESSION_S if remember else SHORT_SESSION_S)
    session["csrf"] = secrets.token_urlsafe(24)
    _event("INFO", "signed_in", username=username[:64], remember=remember)
    return redirect(nxt)


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    """Sign out. POST with the form's token; a plain GET (an old bookmark)
    only shows the sign-in page, so another site cannot sign you out."""
    if request.method == "POST" and _csrf_ok():
        if session.get("user"):
            _event("INFO", "signed_out", username=str(session.get("user"))[:64])
        session.clear()
        return redirect(url_for("auth.login", signed_out="1"))
    return redirect(url_for("auth.login"))


# --- the session signing key --------------------------------------------------------

def session_secret(state) -> str:
    """Kept in the database so a restart does not sign everyone out.
    FLASK_SECRET_KEY in the environment still wins."""
    import os
    env = os.environ.get("FLASK_SECRET_KEY")
    if env:
        return env
    if state is None:
        return secrets.token_hex(32)
    key = state.get_app_state("session_secret")
    if not key:
        key = secrets.token_hex(32)
        state.set_app_state("session_secret", key)
    return key
