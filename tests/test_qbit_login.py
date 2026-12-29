"""
Signing in to qBittorrent, which answers differently by version:

    up to 5.1    right password: 200 "Ok."      wrong: 200 "Fails."
    5.2 and up   right password: 204, no body   wrong: 401
"""
import pytest
import requests
from requests.adapters import BaseAdapter

from core.qbit import QBittorrentClient, QBittorrentError

VERSIONS = {
    "up to 5.1": {"right": (200, b"Ok."), "wrong": (200, b"Fails.")},
    "5.2 and up": {"right": (204, b""), "wrong": (401, b"Unauthorized")},
}


class FakeQBittorrent(BaseAdapter):
    """Answers in place of the network; counts the sign-in attempts."""

    def __init__(self, answers):
        super().__init__()
        self.answers, self.logins, self.signed_in = answers, 0, False

    def send(self, request, **kwargs):
        if request.url.endswith("/auth/login"):
            self.logins += 1
            self.signed_in = "password=right" in request.body
            status, body = self.answers["right" if self.signed_in else "wrong"]
        else:
            status, body = (200, b"[]") if self.signed_in else (403, b"Forbidden")
        resp = requests.Response()
        resp.status_code, resp._content = status, body
        resp.request, resp.url = request, request.url
        return resp

    def close(self):
        pass


@pytest.fixture(params=VERSIONS.values(), ids=VERSIONS.keys())
def server(request):
    return FakeQBittorrent(request.param)


def _client(server, password):
    client = QBittorrentClient("http://qbit.test:8080", "u", password)
    client.session.mount("http://", server)
    return client


def test_the_right_password_signs_in(server):
    client = _client(server, "right")
    assert client.test_connection() is True
    assert client.get_all_torrents() == []


def test_a_wrong_password_is_a_client_error_after_one_try(server):
    # QBittorrentError makes a scan stop at the first rule. Any other error
    # moves on to the next rule and signs in again, and qBittorrent bans an
    # address after a few wrong passwords.
    assert _client(server, "nope").test_connection() is False
    server.logins = 0
    with pytest.raises(QBittorrentError, match="Login rejected"):
        _client(server, "nope").get_all_torrents()
    assert server.logins == 1


def test_an_expired_session_signs_in_again(server):
    client = _client(server, "right")
    client.get_all_torrents()
    server.signed_in = False
    assert client.get_all_torrents() == []
    assert server.logins == 2
