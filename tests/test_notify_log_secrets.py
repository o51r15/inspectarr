"""
Keys for notification services stay out of the server log.

Apprise writes the whole message it sends, tokens included, to its debug log,
and an address it can't read to its error log. Inspectarr reads that log to
explain a failed send, but none of it may reach `docker logs`: people paste
that into bug reports.
"""
import io
import logging

import pytest
import requests

from core import notify_targets as nt
from core.config import _parse_config
from core.notifier import Notifier

# service -> (fields, the values that must never be logged)
SERVICES = {
    "ntfy": ({"topic": "TOPICsecret1", "server": "https://ntfy.sh", "token": "tk_TOKENsecret2"},
             ["TOPICsecret1", "tk_TOKENsecret2"]),
    "discord": ({"webhook": "https://discord.com/api/webhooks/1234567890/HOOKsecret3"}, ["HOOKsecret3"]),
    "telegram": ({"bot_token": "123456789:BOTsecret4aaaaaaaaaaaaaaaaaaaaaaaaaaa", "chat_id": "42"},
                 ["BOTsecret4"]),
    "gotify": ({"server": "https://gotify.example.com", "app_token": "GOTIFYsecret5"}, ["GOTIFYsecret5"]),
    "pushover": ({"user_key": "u" * 20 + "USERsecre6", "app_token": "a" * 20 + "APPsecret7"},
                 ["USERsecre6", "APPsecret7"]),
    "email": ({"address": "me@example.com", "password": "MAILsecret8", "smtp": "smtp.example.com"},
              ["MAILsecret8"]),
    "apprise": ({"url": "json://user:JSONsecret9@host.example.com/x"}, ["JSONsecret9"]),
}


@pytest.fixture
def server_log():
    """Everything the container would print: the web server puts a handler on
    the root logger, and every library's log flows into it."""
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    root = logging.getLogger()
    root.addHandler(handler)
    yield out
    root.removeHandler(handler)


@pytest.fixture
def answers(monkeypatch):
    """Every web request gets this status instead of using the network."""
    def use(status):
        def send(self, request, **kwargs):
            resp = requests.Response()
            resp.status_code, resp._content = status, b"{}"
            resp.request, resp.url = request, request.url
            return resp
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return use


def test_every_service_is_covered():
    assert set(SERVICES) == set(nt.SERVICES)


@pytest.mark.parametrize("status", [200, 401], ids=["sent", "turned down"])
@pytest.mark.parametrize("service", SERVICES)
def test_sending_logs_no_keys(service, status, server_log, answers):
    fields, secrets = SERVICES[service]
    answers(status)
    nt.send_now(nt.build_url(service, fields), "title", "body")
    logged = server_log.getvalue()
    assert [s for s in secrets if s in logged] == []


@pytest.mark.parametrize("check", [nt.valid_url, lambda url: nt.send_now(url, "t", "b")],
                         ids=["saving", "sending"])
def test_an_address_apprise_cannot_read_is_not_logged(check, server_log):
    check("nosuchservice://user:PASSsecret@host/TOKENsecret")
    assert "secret" not in server_log.getvalue()


def test_a_failed_send_is_still_explained(server_log, answers):
    # The reason comes from Apprise's log, so keeping that log private must
    # not empty it.
    answers(401)
    fields, _ = SERVICES["pushover"]
    ok, problem = nt.send_now(nt.build_url("pushover", fields), "title", "body")
    assert ok is False and "HTTP 401" in problem


@pytest.mark.parametrize("service", SERVICES)
def test_the_failed_notification_line_has_no_keys(service, server_log, answers, base_config):
    fields, secrets = SERVICES[service]
    answers(401)
    base_config["notifications"]["apprise"] = {"targets": [
        {"id": 1, "service": service, "fields": fields, "events": ["error"], "enabled": True}]}
    Notifier(_parse_config(base_config)).notify_error("Something failed", "detail")
    logged = server_log.getvalue()
    assert "Notification to" in logged            # the failure itself is still logged
    assert [s for s in secrets if s in logged] == []
