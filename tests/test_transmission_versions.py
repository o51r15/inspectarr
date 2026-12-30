"""
Transmission 4.1 speaks JSON-RPC 2.0; everything before it speaks the older
protocol with other names (torrent-get, hashString). Both work, and a server
that answers with neither is reported instead of passing the connection test.
"""
import pytest
import requests
from requests.adapters import BaseAdapter
import json

from core.transmission import TransmissionClient, TransmissionError

H = "c" * 40


class Server(BaseAdapter):
    """new: 4.1+, old: 4.0 and earlier, odd: a web page that isn't Transmission."""

    def __init__(self, kind):
        super().__init__()
        self.kind, self.calls = kind, []

    def close(self):
        pass

    def send(self, request, **kwargs):
        body = json.loads(request.body)
        self.calls.append(body)
        if self.kind == "odd":
            answer = {"hello": "world"}
        elif self.kind == "new":
            answer = {"jsonrpc": "2.0", "id": 1, "result": {"torrents": [
                {"hash_string": H.upper(), "name": "n", "total_size": 5, "percent_done": 1, "status": 6,
                 "labels": ["tv"], "download_dir": "/d", "files": [{"name": "a.exe", "length": 5}]}]}}
        elif "jsonrpc" in body:
            answer = {"arguments": {}, "result": "method name not recognized"}
        elif body["method"] == "torrent-get":
            answer = {"result": "success", "arguments": {"torrents": [
                {"hashString": H.upper(), "name": "n", "totalSize": 5, "percentDone": 1, "status": 6,
                 "labels": ["tv"], "downloadDir": "/d", "files": [{"name": "a.exe", "length": 5}]}]}}
        elif body["method"] in ("session-get", "torrent-stop", "torrent-remove", "torrent-set"):
            answer = {"result": "success", "arguments": {}}
        else:
            answer = {"result": "method name not recognized", "arguments": {}}
        resp = requests.Response()
        resp.status_code, resp._content, resp.request, resp.url = 200, json.dumps(answer).encode(), request, request.url
        return resp


def _client(kind):
    c = TransmissionClient("http://tr.test:9091")
    server = Server(kind)
    c.session.mount("http://", server)
    return c, server


@pytest.mark.parametrize("kind", ["new", "old"])
def test_both_protocols_give_the_same_answers(kind):
    c, _ = _client(kind)
    assert c.test_connection() is True
    t = c.get_torrents_by_category("tv")[0]
    assert (t["hash"], t["size"], t["state"]) == (H, 5, "seeding")
    assert c.get_torrent_files(H) == [{"name": "a.exe", "size": 5}]
    assert c._payload_path(H) == "/d/n"
    assert c.pause_torrent(H) is True


def test_the_old_protocol_uses_its_own_names():
    c, server = _client("old")
    c.get_all_torrents()
    c._rpc("torrent_remove", {"ids": [H], "delete_local_data": True})
    assert server.calls[-1]["method"] == "torrent-remove"
    assert server.calls[-1]["arguments"] == {"ids": [H], "delete-local-data": True}
    assert "hashString" in server.calls[1]["arguments"]["fields"]
    assert sum("jsonrpc" in call for call in server.calls) == 1        # asked once, then remembered


def test_an_old_server_refusing_is_an_error():
    c, _ = _client("old")
    c.get_all_torrents()
    with pytest.raises(TransmissionError, match="not recognized"):
        c._rpc("no_such_thing")


def test_something_else_does_not_pass_the_connection_test():
    c, _ = _client("odd")
    assert c.test_connection() is False
    with pytest.raises(TransmissionError):
        c.get_all_torrents()
