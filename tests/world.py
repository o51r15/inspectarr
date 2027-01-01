"""
tests/world.py -- the outside world, for tests of what Inspectarr DOES.

The whole app runs for real: settings, scheduler, scan, database, pages and
the clients' own HTTP code. Only the other end is made up: a download client
and Sonarr/Radarr that keep state and note every request that changes
something. The tests ask "what was the client told to do, and what is left?",
never "which function was called", so they hold for any way the inside is
built.
"""
import json
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import HTTPAdapter

HOUR = 60


def hash_of(name: str) -> str:
    import hashlib
    return hashlib.sha1(name.encode()).hexdigest()


class QBittorrent:
    HOST = "qbit.test"

    def __init__(self):
        self.torrents, self.changes = {}, []
        self.down = False
        self.ignores_delete = False          # says yes, does nothing
        self.data_on_disk = set()

    def add(self, name, *files, category="tv-sonarr"):
        h = hash_of(name)
        self.torrents[h] = {
            "hash": h, "name": name, "category": category, "state": "downloading", "size": 1, "progress": 0.5,
            "files": [{"name": f"{name}/{f}", "size": size} for f, size in
                      ((f if isinstance(f, tuple) else (f, 10 ** 9)) for f in files)]}
        self.data_on_disk.add(name)
        return h

    def names(self):
        return sorted(t["name"] for t in self.torrents.values())

    def remove(self, h, data):
        t = self.torrents.pop(h, None)
        if t and data:
            self.data_on_disk.discard(t["name"])

    def answer(self, method, path, args, body):
        path = path.replace("/api/v2", "")
        if path == "/auth/login":
            return 200, "Ok."
        if path == "/torrents/info":
            rows = [t for t in self.torrents.values()
                    if ("hashes" not in args or t["hash"] in args["hashes"].split("|"))
                    and ("category" not in args or t["category"] == args["category"])]
            return 200, [{k: v for k, v in t.items() if k != "files"} for t in rows]
        if path == "/torrents/files":
            t = self.torrents.get(args["hash"])
            return (200, t["files"]) if t else (404, "")
        if path == "/torrents/categories":
            return 200, {}
        if method == "GET":
            return 200, []
        act = path.rsplit("/", 1)[1]
        hashes = body["hashes"].split("|")
        self.changes.append((act, self._name(hashes)) + ((body["deleteFiles"],) if act == "delete" else ()))
        for h in hashes:
            if act == "delete" and not self.ignores_delete:
                self.remove(h, body["deleteFiles"] == "true")
            elif act in ("stop", "start") and h in self.torrents:
                self.torrents[h]["state"] = {"stop": "stoppedDL", "start": "downloading"}[act]
        return 200, ""

    def _name(self, hashes):
        if hashes == ["all"]:
            return "EVERYTHING"
        return "+".join(self.torrents[h]["name"] if h in self.torrents else f"?{h[:6]}" for h in hashes)


class Transmission(QBittorrent):
    """Same torrents behind Transmission 4.1's protocol."""
    HOST = "transmission.test"

    def answer(self, method, path, args, body):
        call, p = body["method"], body.get("params") or {}
        ids = p.get("ids")
        if call == "torrent_get":
            result = {"torrents": [
                {"hash_string": t["hash"], "name": t["name"], "total_size": 1, "percent_done": 0.5,
                 "status": 0 if t["state"] == "stoppedDL" else 4, "labels": [t["category"]], "download_dir": "/d",
                 "files": [{"name": f["name"], "length": f["size"]} for f in t["files"]]}
                for t in self.torrents.values() if not ids or t["hash"] in ids]}
        else:
            result = {}
            if call != "session_get":
                data = p.get("delete_local_data")
                self.changes.append((call, self._name(ids)) + ((data,) if call == "torrent_remove" else ()))
                for h in ids:
                    if call == "torrent_remove" and not self.ignores_delete:
                        self.remove(h, bool(data))
                    elif h in self.torrents and call in ("torrent_stop", "torrent_start"):
                        self.torrents[h]["state"] = "stoppedDL" if call == "torrent_stop" else "downloading"
        return 200, {"jsonrpc": "2.0", "id": 1, "result": result}


class Deluge(QBittorrent):
    HOST = "deluge.test"

    def answer(self, method, path, args, body):
        call, p, result = body["method"], body["params"], True
        if call == "web.get_hosts":
            result = []
        elif call == "core.get_torrents_status":
            f = p[0]
            result = {t["hash"]: {"name": t["name"], "label": t["category"], "progress": 50, "save_path": "/d",
                                  "state": "Paused" if t["state"] == "stoppedDL" else "Downloading"}
                      for t in self.torrents.values()
                      if t["hash"] in f.get("id", [t["hash"]]) and t["category"] == f.get("label", t["category"])}
        elif call == "web.get_torrent_files":
            t = self.torrents[p[0]]
            result = {"type": "dir", "contents": {t["name"]: {"type": "dir", "contents": {
                f["name"].split("/", 1)[1]: {"type": "file", "size": f["size"]} for f in t["files"]}}}}
        elif call.startswith("core."):
            hashes = p[0] if isinstance(p[0], list) else [p[0]]
            act = call.split(".")[1]
            self.changes.append((act, self._name(hashes)) + ((p[1],) if act == "remove_torrent" else ()))
            for h in hashes:
                if act == "remove_torrent" and not self.ignores_delete:
                    self.remove(h, p[1])
                elif h in self.torrents and act in ("pause_torrent", "resume_torrent"):
                    self.torrents[h]["state"] = "stoppedDL" if act == "pause_torrent" else "downloading"
        return 200, {"id": body["id"], "result": result, "error": None}


class Arr:
    """Sonarr or Radarr: a queue, a grab history and a blocklist."""

    def __init__(self, host, client):
        self.HOST, self.client = host, client
        self.queue, self.history, self.changes = [], [], []
        self.blocklist = []
        self.searches = 0
        self.down = False
        self.removes_from_client = True

    def grab(self, h, queued=True, linked=True):
        """It grabbed this release; queued=False: it has left the queue again;
        linked=False: in the queue, but it doesn't know which series it is."""
        n = len(self.history) + 101
        self.history.append({"id": n, "downloadId": h.upper(), "eventType": "grabbed",
                             "date": "2026-01-01T00:00:00Z", "data": {}, "episodeId": n, "movieId": n})
        if queued:
            self.queue.append({"id": n + 1000, "downloadId": h.upper(),
                               **({"episodeId": n, "movieId": n} if linked else {})})

    def answer(self, method, path, args, body):
        path = re.sub(r"^/api/v\d", "", path)
        if method == "GET":
            rows = self.queue if path == "/queue" else [
                r for r in self.history if r["downloadId"] == args.get("downloadId", r["downloadId"])]
            size, page = int(args.get("pageSize", 100)), int(args.get("page", 1))
            return 200, {"records": rows[(page - 1) * size:page * size], "totalRecords": len(rows)}
        self.changes.append((method, path) + ((dict(args),) if args else ()))
        n = int(path.rsplit("/", 1)[1])
        if method == "DELETE" and path.startswith("/queue/"):
            item = next(q for q in self.queue if q["id"] == n)
            self.queue.remove(item)
            if args.get("blocklist") == "true" and item.get("episodeId"):     # as the real one
                self._block(item, args.get("skipRedownload") != "true")
            if args.get("removeFromClient") == "true" and self.removes_from_client:
                self.client.remove(item["downloadId"].lower(), True)
            return 200, {}
        if method == "POST" and path.startswith("/history/failed/"):
            self._block(next(r for r in self.history if r["id"] == n), True)
            return 200, {}
        return 404, {}

    def _block(self, item, search):
        self.blocklist.append(item["downloadId"].lower())
        self.searches += search


def build_config(world):
    from core.config import load_config
    return load_config(world.app.config["CONFIG_PATH"])


class World:
    CLIENTS = {"qbittorrent": QBittorrent, "transmission": Transmission, "deluge": Deluge}

    def __init__(self, app, config_path, monkeypatch, kind="qbittorrent"):
        self.app, self.config_path = app, config_path
        self.client = self.CLIENTS[kind]()
        self.sonarr = Arr("sonarr.test", self.client)
        self.radarr = Arr("radarr.test", self.client)
        self.sent = []                        # (event, title) of each notification
        self._plug_in(monkeypatch)
        self.settings(lambda d: d.update(
            torrent_client=kind,
            rules=[self.rule()],
            transmission={"url": "http://transmission.test:9091"}, deluge={"url": "http://deluge.test:8112", "password": "p"},
            remediation={"operating_mode": "automatic", "min_severity": "LOW", "remediate_at": "LOW",
                         "track_replacements": False}))

    # --- the settings -------------------------------------------------------
    @staticmethod
    def rule(name="TV", category="tv-sonarr", app="sonarr", **conditions):
        conditions = conditions or {"bad_extensions": [".exe"]}
        return {"name": name, "category": category, "app": app, "conditions": {"match_mode": "any", **conditions}}

    def settings(self, change):
        from tests.conftest import read_config, write_config
        data = read_config(self.config_path)
        change(data)
        write_config(self.config_path, data)

    def mode(self, mode, **remediation):
        self.settings(lambda d: d["remediation"].update(operating_mode=mode, **remediation))

    # --- things that happen ---------------------------------------------------
    def scan(self, times=1):
        for _ in range(times):
            s = self.app.config["SCHEDULER"]
            s._execute_scan()
            assert not s.last_result["error"], s.last_result["error"]
        return s.last_result

    def later(self, minutes):
        """Time passes: every timestamp in the database moves into the past.
        Works on any table, so it doesn't care how the state is kept."""
        db = self.app.config["STATE"]._db
        stamp = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                  if not r[0].startswith(("sqlite_", "settings"))]
        for table in tables:
            columns = [c[1] for c in db.execute(f"PRAGMA table_info({table})")]
            for row in db.execute(f"SELECT rowid AS _id, * FROM {table}").fetchall():
                for c in columns:
                    if isinstance(row[c], str) and stamp.match(row[c]):
                        old = datetime.fromisoformat(row[c].replace("Z", "+00:00"))
                        db.execute(f"UPDATE {table} SET {c} = ? WHERE rowid = ?",
                                   ((old - timedelta(minutes=minutes)).isoformat(), row["_id"]))
        db.commit()

    def click(self, h, action):
        r = self.app.test_client().post("/quarantine/action", json={"hash": h, "action": action})
        return r.get_json()

    # --- what can be seen from outside --------------------------------------------
    def waiting_for_review(self):
        html = self.app.test_client().get("/activity/review").get_data(as_text=True)
        waiting = html.split("Recently decided")[0]
        return sorted(t["name"] for t in self.client.torrents.values() if t["name"] in waiting)

    def told(self):
        """Every change asked of anyone."""
        return self.client.changes + self.sonarr.changes + self.radarr.changes

    def alerts(self, event):
        return [title for e, title in self.sent if e == event]

    # --- wiring -----------------------------------------------------------------------
    def _plug_in(self, monkeypatch):
        import core.notifier
        import core.qbit
        import core.torrent_client as tc
        import ui.routes.torrents
        monkeypatch.setattr(tc, "build_torrent_client", REAL_FACTORY)
        monkeypatch.setattr(ui.routes.torrents, "build_torrent_client", REAL_FACTORY)

        class Clock:                              # waiting costs no real time
            now = 0.0

            def monotonic(self):
                return self.now

            def time(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds
        clock = Clock()
        monkeypatch.setattr(tc, "time", clock)
        monkeypatch.setattr(core.qbit, "time", clock)
        services = {s.HOST: s for s in (self.client, self.sonarr, self.radarr)}

        def send(adapter, request, **kwargs):
            url = urlsplit(request.url)
            service = services.get(url.hostname)
            assert service, f"unexpected request to {url.hostname}"
            if service.down:
                raise requests.ConnectionError("connection refused")
            args = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
            text = request.body.decode() if isinstance(request.body, bytes) else request.body or ""
            body = json.loads(text) if text[:1] in "{[" and text else {
                k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}
            status, answer = service.answer(request.method, url.path, args, body)
            r = requests.Response()
            r.status_code, r.request, r.url = status, request, request.url
            r._content = (answer if isinstance(answer, str) else json.dumps(answer)).encode()
            return r
        monkeypatch.setattr(HTTPAdapter, "send", send)

        for name in [n for n in dir(core.notifier.Notifier) if n.startswith("notify_")]:
            monkeypatch.setattr(core.notifier.Notifier, name,
                                lambda s, title="", *a, _n=name[7:], **k: self.sent.append((_n, str(title))))


def _real_factory():
    from core.torrent_client import build_torrent_client
    return build_torrent_client


REAL_FACTORY = _real_factory()                    # before any fixture replaces it
