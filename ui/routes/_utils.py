"""Shared helpers for route modules."""

import logging
import sqlite3

import requests
from flask import has_request_context, jsonify, request

from core.arrs.base import ArrClientError
from core.config import SettingsInvalid
from core.torrent_client import TorrentClientError

log = logging.getLogger("inspectarr")

_SEE_LOG = " The details are in Inspectarr's server log (docker logs inspectarr)."

# First match wins, so a subclass must come before its parent (a requests
# error is also an OSError; a connect timeout is also a ConnectionError).
_NETWORK_PROBLEMS = (
    (requests.exceptions.Timeout, "The service took too long to answer."),
    (requests.exceptions.SSLError,
     "A secure connection to the service failed. Check its certificate, and whether its "
     "address should start with http:// instead of https://."),
    (requests.exceptions.ConnectionError,
     "Could not connect to the service. Check that it is running and that its address is right."),
    (requests.exceptions.InvalidHeader,
     "The saved key has a space or another character that is not allowed. Enter it again."),
    ((requests.exceptions.InvalidURL, requests.exceptions.MissingSchema,
      requests.exceptions.InvalidSchema),
     "The service's address is not valid. It should look like http://192.168.1.100:8989."),
    (requests.exceptions.JSONDecodeError,
     "The service answered with something Inspectarr could not read. Check that its address is right."),
)
_OTHER_PROBLEMS = (
    (SettingsInvalid, "The saved settings have a problem, so Inspectarr can't use them." + _SEE_LOG),
    (TorrentClientError,
     "The torrent client refused the request. Check its username and password." + _SEE_LOG),
    (ArrClientError, "The app gave an answer Inspectarr could not use." + _SEE_LOG),
    (sqlite3.Error, "Inspectarr's database had a problem." + _SEE_LOG),
    (requests.exceptions.RequestException, "The request to the service failed." + _SEE_LOG),
    (OSError, "Inspectarr could not read or write a file it needs." + _SEE_LOG),
)
_UNKNOWN = "Something went wrong." + _SEE_LOG


# What the routes expect under these names in a JSON body. Checked once, for
# every route, instead of each one crashing on .strip() of a number.
_TEXT_KEYS = {"hash", "category", "url", "name", "model", "filename", "service", "text", "api_key",
              "username", "password", "hardware", "indexer_name", "client", "action", "kind", "when"}
_LIST_KEYS = {"models"}
_OBJECT_KEYS = {"fields", "changes"}
_MAX_INT = 2 ** 63 - 1                       # what SQLite can hold


def refuse_malformed():
    """before_request: a JSON body or number no route could use gets a plain
    400 instead of a crash page. What a webhook's object holds is up to the
    app that sends it."""
    if any(isinstance(v, int) and v > _MAX_INT for v in (request.view_args or {}).values()):
        return jsonify({"ok": False, "message": "There is nothing with that number."}), 404
    if not request.is_json:
        return None
    body = request.get_json(silent=True)
    if request.path.startswith("/webhook/") and isinstance(body, dict):
        return None
    if body is None:
        return None                          # empty or not JSON: the route's own defaults apply
    problem = None
    if isinstance(body, dict):
        for key in [k for k in _TEXT_KEYS & body.keys() if body[k] is None]:
            del body[key]                    # null means "not given" (Flask hands out this same dict)
    if not isinstance(body, dict):
        problem = "Send a JSON object."
    else:
        for keys, kind, word in ((_TEXT_KEYS, str, "text"), (_LIST_KEYS, list, "a list"),
                                 (_OBJECT_KEYS, dict, "an object")):
            wrong = sorted(k for k in keys & body.keys() if body[k] is not None and not isinstance(body[k], kind))
            if wrong:
                problem = f"'{wrong[0]}' must be {word}."
                break
        else:
            big = [k for k, v in body.items() if isinstance(v, int) and abs(v) > _MAX_INT]
            if big:
                problem = f"'{str(big[0])[:40]}' is too large."
    return (jsonify({"ok": False, "message": problem, "msg": problem}), 400) if problem else None


def _http_problem(status: int) -> str:
    if status in (401, 403):
        return "The service refused the saved key or password."
    if status == 404:
        return "The service answered, but not at this address. Check the address."
    if status == 429:
        return "The service is getting too many requests. Try again later."
    if status >= 500:
        return "The service had an error of its own. Check its log."
    return "The service refused the request." + _SEE_LOG


def _chain(exc):
    """The exception and what caused it: the clients wrap a requests error in
    one of their own, and the inner one says what actually happened."""
    seen = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return seen


def _network_problem(exc: Exception) -> str | None:
    for link in _chain(exc):
        if isinstance(link, requests.exceptions.HTTPError) and link.response is not None:
            return _http_problem(link.response.status_code)
        for kind, message in _NETWORK_PROBLEMS:
            if isinstance(link, kind):
                return message
    return None


def plain_error(exc: Exception) -> str:
    """What to tell the person about an unexpected error; the error itself
    goes to the server log.

    Every sentence returned is written in this file. Text from the exception
    is never included: it can hold file paths, internal addresses, or a key
    (requests quotes a malformed key back in full).
    """
    where = request.endpoint if has_request_context() else "background job"
    network = _network_problem(exc)
    if network:
        # A service being down is ordinary: one line, no traceback. A
        # malformed key is named by kind only, to keep it out of the log.
        bad_key = any(isinstance(e, requests.exceptions.InvalidHeader) for e in _chain(exc))
        log.warning("%s: %s", where, type(exc).__name__ if bad_key else exc)
        return network
    log.error("%s failed", where, exc_info=exc)
    for kind, message in _OTHER_PROBLEMS:
        if isinstance(exc, kind):
            return message
    return _UNKNOWN
