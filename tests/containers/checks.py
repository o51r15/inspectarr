"""The checks behind run.sh. Runs inside the Inspectarr image, on the test network."""
import base64
import copy
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time

import requests

logging.disable(logging.CRITICAL)
P = "http://inspectarr-ct-"
KEY, PW = os.environ.get("KEY", ""), os.environ.get("PW", "")
failed = []


def ok(what, passed, detail=""):
    print(f"  {'ok ' if passed else 'BAD'} {what}{'' if passed else f'   got: {detail!r}'[:400]}", flush=True)
    if not passed:
        failed.append(what)


def wait(test, seconds=90):
    """test() until it is true; its last answer, or the error it raised."""
    end, answer = time.time() + seconds, None
    while time.time() < end:
        try:
            answer = test()
            if answer:
                return answer
        except Exception as exc:
            answer = exc
        time.sleep(1)
    return None if isinstance(answer, Exception) else answer


def torrent(name, *files):
    """(infohash, .torrent file) with made-up content."""
    def s(x):
        return b"%d:%s" % (len(x), x)
    listing = b"".join(b"d6:lengthi%de4:pathl%see" % (size, s(f.encode())) for f, size in files)
    pieces = b"x" * 20 * ((sum(size for _, size in files) + 16383) // 16384)
    info = b"d5:filesl" + listing + b"e4:name" + s(name.encode()) + b"12:piece lengthi16384e6:pieces" + s(pieces) + b"e"
    return hashlib.sha1(info).hexdigest(), b"d4:info" + info + b"e"


BAD, BAD_FILE = torrent("Fake.Show.S01E01", ("movie.mkv", 40000), ("setup.exe", 1000))
BAD2, BAD2_FILE = torrent("Fake.Show.S01E02", ("setup.exe", 1000))
GOOD, GOOD_FILE = torrent("Real.Show.S01E01", ("movie.mkv", 5000))


class Quiet:
    """Instead of notifications."""
    def __getattr__(self, name):
        return lambda *a, **k: None


def scanner(settings, db):
    from core.config import _parse_config
    from core.scanner import Scanner
    from core.state import StateManager
    s = Scanner(_parse_config(copy.deepcopy(settings)), StateManager(db, db + ".log", 30))
    s.notifier = Quiet()
    return s


def settings(client, mode, category="tv-sonarr", **arr):
    return {"torrent_client": client,
            "qbittorrent": {"url": P + "qbit:8080", "username": "admin", "password": PW},
            "transmission": {"url": P + "transmission:9091", "username": "u", "password": "p"},
            "deluge": {"url": P + "deluge:8112", "password": "deluge"},
            "arrs": {"sonarr": {"enabled": True, "url": P + "sonarr:8989", "api_key": KEY or "none"}},
            "remediation": {"operating_mode": mode, "min_severity": "LOW", "remediate_at": "LOW"},
            "rules": [{"name": "TV", "category": category, "app": "sonarr",
                       "conditions": {"bad_extensions": [".exe"]}}]}


# --- download clients -------------------------------------------------------------------

def add(kind, c, category="tv"):
    for file, cat in ((BAD_FILE, category), (GOOD_FILE, "music")):
        if kind == "qbittorrent":
            c._req("POST", "/api/v2/torrents/createCategory", data={"category": cat}) if cat == category else None
            c._req("POST", "/api/v2/torrents/add", data={"category": cat}, files={"torrents": ("t.torrent", file)})
        elif kind == "transmission":
            c._rpc("torrent_add", {"metainfo": base64.b64encode(file).decode()})
        else:
            c._rpc("core.add_torrent_file", ["t.torrent", base64.b64encode(file).decode(), {}])
    wait(lambda: len(c.get_all_torrents()) == 2, 20)
    if kind != "qbittorrent":
        c.set_torrent_category(BAD, category)
        c.set_torrent_category(GOOD, "music")
        time.sleep(1)


def client(kind):
    from core.config import _parse_config
    from core.torrent_client import build_torrent_client
    c = build_torrent_client(_parse_config(settings(kind, "automatic")))
    ok("connects", bool(wait(c.test_connection)))
    if kind == "deluge":
        c._rpc("core.enable_plugin", ["Label"])
        for label in ("tv", "music"):
            wait(lambda: c._rpc("label.add", [label]) is None or True, 5)
    add(kind, c)

    def state(h=BAD):
        from core.torrent_client import state_group
        rows = c.get_all_torrents(h)
        return state_group(rows[0]["state"]) if rows else None
    ok("lists both", sorted(t["name"] for t in c.get_all_torrents()) == ["Fake.Show.S01E01", "Real.Show.S01E01"],
       c.get_all_torrents())
    ok("filters by category", [t["hash"] for t in c.get_torrents_by_category("tv")] == [BAD],
       c.get_torrents_by_category("tv"))
    ok("an unknown category is empty", c.get_torrents_by_category("nosuch") == [])
    files = sorted((f["name"].rsplit("/", 1)[-1], f["size"]) for f in c.get_torrent_files(BAD))
    ok("reads the files", files == [("movie.mkv", 40000), ("setup.exe", 1000)], files)

    s = scanner(settings(kind, "monitor", "tv"), "/tmp/a.db")
    ok("Watch only changes nothing", s.run_scan()["flagged"] == 1 and state() not in ("paused", None), state())
    s.config.remediation.operating_mode = "quarantine"
    s.run_scan()
    ok("review mode pauses it", bool(wait(lambda: state() == "paused", 15)), state())
    s.qbit.resume_torrent(BAD)
    s.state.resolve_quarantine(BAD, "released", "test")
    s.run_scan()
    time.sleep(2)
    ok("a release stays released", state() != "paused" and not s.state.has_active_quarantine(BAD), state())

    s = scanner(settings(kind, "automatic", "tv"), "/tmp/b.db")
    s.arr = None
    import core.scanner
    core.scanner._build_arr_client = lambda app, cfg: type("NoArr", (), {
        "MEDIA_HISTORY_VERIFIED": False, "blocklist_with_route": lambda self, h: (True, "untracked")})()
    ok("automatic removes it", s.run_scan()["actioned"] == 1)
    ok("only that one is gone", [t["hash"] for t in c.get_all_torrents()] == [GOOD], c.get_all_torrents())
    ok("deleting what isn't there is not called a success", c.delete_torrent(BAD, verify_timeout=3) is False)


# --- Sonarr -------------------------------------------------------------------------------

S = P + "sonarr:8989/api/v3"
H = {"X-Api-Key": KEY}


def blocklist():
    return requests.get(S + "/blocklist", headers=H, timeout=10).json()["totalRecords"]


def qbit():
    from core.qbit import QBittorrentClient
    return QBittorrentClient(P + "qbit:8080", "admin", PW)


def sonarr(step):
    if step == "seed":
        return seed()
    if step != "down":
        ok("Sonarr answers", bool(wait(lambda: requests.get(S + "/system/status", headers=H, timeout=3).ok, 120)))
    if step == "up":
        return None
    c = qbit()
    s = scanner(settings("qbittorrent", "automatic"), "/w/sonarr-test.db")
    if step == "remove":
        c._req("POST", "/api/v2/torrents/createCategory", data={"category": "tv-sonarr"})
        for file in (BAD_FILE, GOOD_FILE):
            c._req("POST", "/api/v2/torrents/add", data={"category": "tv-sonarr"}, files={"torrents": ("t", file)})
        wait(lambda: len(c.get_all_torrents()) == 2, 20)
        ok("nothing blocked yet", blocklist() == 0, blocklist())
        ok("one removed", s.run_scan()["actioned"] == 1)
        ok("the clean one is still there", [t["hash"] for t in c.get_all_torrents()] == [GOOD], c.get_all_torrents())
        ok("Sonarr has it on its blocklist", bool(wait(lambda: blocklist() == 1, 20)), blocklist())
    if step == "down":
        c._req("POST", "/api/v2/torrents/add", data={"category": "tv-sonarr"}, files={"torrents": ("t", BAD2_FILE)})
        wait(lambda: len(c.get_all_torrents()) == 2, 20)
        ok("removed although Sonarr is down", s.run_scan()["actioned"] == 1)
        ok("noted for later", s.state.count_pending_blocklists() == 1)
    if step == "back":
        s.state._db.execute("UPDATE pending_blocklists SET next_attempt = '2020-01-01T00:00:00+00:00'")
        s.state._db.commit()
        ok("blocked now", s.process_pending_blocklists() == 1 and s.state.count_pending_blocklists() == 0)
        ok("Sonarr has both on its blocklist", bool(wait(lambda: blocklist() == 2, 20)), blocklist())


def seed():
    """A series, two episodes and a grab for each, as if Sonarr had grabbed them."""
    d, now = sqlite3.connect("/w/c/sonarr.db"), "2026-01-01 10:00:00Z"

    def put(table, **values):
        row = {}
        for _, name, kind, required, default, pk in d.execute(f"PRAGMA table_info({table})"):
            if name in values:
                row[name] = values[name]
            elif required and default is None and not pk:
                kind = kind.upper()
                row[name] = now if "DATE" in kind else "[]" if "TEXT" in kind or "CHAR" in kind else 0
        d.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    put("Series", Id=1, TvdbId=1, Title="Fake Show", CleanTitle="fakeshow", TitleSlug="fake-show",
        SortTitle="fake show", Path="/tv/Fake Show", QualityProfileId=1, Ratings="{}", Runtime=30)
    for n, h in enumerate((BAD, BAD2), 1):
        put("Episodes", Id=n, SeriesId=1, SeasonNumber=1, EpisodeNumber=n, Title=f"Part {n}", Ratings="{}")
        put("History", EpisodeId=n, SeriesId=1, SourceTitle=f"Fake.Show.S01E0{n}", Date=now, EventType=1,
            Quality=json.dumps({"quality": 3, "revision": {"version": 1, "real": 0, "isRepack": False}}),
            Languages="[1]", DownloadId=h.upper(), Data=json.dumps({
                "indexer": "x", "torrentInfoHash": h.upper(), "protocol": "1", "size": "1000",
                "publishedDate": "2026-01-01T09:00:00Z"}))
    d.commit()
    d.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    d.execute("PRAGMA journal_mode = DELETE")


# --- Radarr, Prowlarr -------------------------------------------------------------------------

def radarr():
    from core.arrs.radarr import RadarrClient
    from core.arrs.sonarr import SonarrClient
    url = P + "radarr:7878"
    ok("connects", bool(wait(RadarrClient(url, KEY).test_connection, 120)))
    ok("a wrong key fails the test", RadarrClient(url, "wrong").test_connection() is False)
    ok("another app's address fails the test", SonarrClient(url, KEY).test_connection() is False)
    ok("knows when it has never seen a release", RadarrClient(url, KEY).blocklist_with_route(BAD) == (True, "untracked"))


def prowlarr():
    from core.indexer_scorer import IndexerScorer
    from core.prowlarr import ProwlarrClient
    url, api = P + "prowlarr:9696", P + "prowlarr:9696/api/v1"
    p = ProwlarrClient(url, KEY)
    ok("connects", bool(wait(p.test_connection, 120)))
    ok("a wrong key fails the test", ProwlarrClient(url, "wrong").test_connection() is False)
    profile = requests.get(api + "/appprofile", headers=H, timeout=30).json()[0]["id"]
    # Switched off: Prowlarr tests an enabled one, and there is no internet here.
    for schema in requests.get(api + "/indexer/schema", headers=H, timeout=90).json():
        if schema["protocol"] == "torrent":
            requests.post(api + "/indexer?forceSave=true", headers=H, timeout=60, json=dict(
                schema, name="T " + schema["name"], enable=False, priority=25, appProfileId=profile))
    rows = p.get_torrent_indexers(True)
    ok("has indexers to work with", len(rows) >= 2, len(rows))
    limit = IndexerScorer.PRIORITY_MAX
    ok(f"accepts priority {limit}", p.set_indexer_priority(rows[0], limit) is True)
    ok(f"refuses {limit + 1}, the limit the order relies on", p.set_indexer_priority(rows[0], limit + 1) is False)
    ok("the priority is really stored", next(
        r for r in p.get_torrent_indexers(True) if r["id"] == rows[0]["id"])["priority"] == limit)


# --- upgrades ------------------------------------------------------------------------------------

def upgrade(when):
    db, web = "/app/data/inspectarr.db", "http://127.0.0.1:8585"
    d = sqlite3.connect(db)
    if when == "before":
        d.execute("INSERT INTO processed_hashes (hash, torrent_name, category, rule_name, action, actioned_at, "
                  "arr_success, qbit_success) VALUES ('h', 'Old.Release', 'c', 'r', 'deleted', ?, 1, 1)",
                  (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),))
        d.commit()
        return
    import core
    from core.config import load_config
    c = load_config(db)
    health = wait(lambda: requests.get(web + "/api/health", timeout=3).json(), 30)
    ok(f"runs {core.__version__}", bool(health) and health["version"] == core.__version__, health)
    ok("rules kept", [(r.name, r.conditions.bad_extensions, r.conditions.bad_filename_patterns) for r in c.rules]
       == [("TV", [".exe"], ["^x{2,4}$"])], c.rules)
    ok("passwords and keys kept", (c.qbittorrent.password, c.arrs.sonarr.api_key)
       == ("keep-this-password", "keep-this-key"))
    ok("notification place kept", len(c.notifications.apprise.targets) == 1)
    ok("history kept", d.execute("SELECT torrent_name FROM processed_hashes").fetchall() == [("Old.Release",)])
    ok("database is sound", d.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    r = requests.get(web + "/config", allow_redirects=False, headers={"Accept": "text/html"}, timeout=10)
    ok("still asks to sign in", r.status_code == 302, r.status_code)
    s = requests.Session()
    csrf = re.search(r'name="csrf" value="([^"]+)"', s.get(web + "/login", timeout=10).text)
    r = s.post(web + "/login", data={"csrf": csrf and csrf[1], "username": "admin", "password": "old-plain-password"},
               allow_redirects=False, timeout=10)
    ok("the old password still works", r.status_code == 302, r.status_code)
    for page in ("/", "/activity", "/indexers", "/config", "/system/events"):
        r = s.get(web + page, timeout=20)
        ok(f"page {page}", r.status_code == 200 and "/login" not in r.url, (r.status_code, r.url))


if __name__ == "__main__":
    {f.__name__: f for f in (client, sonarr, radarr, prowlarr, upgrade)}[sys.argv[1]](*sys.argv[2:])
    sys.exit(1 if failed else 0)
