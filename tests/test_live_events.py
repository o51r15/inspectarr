"""
Live events are fetched every couple of seconds. They used to be a connection
held open per tab, and four of those took every web worker: the whole app,
webhooks included, stopped answering.
"""
from tests.conftest import read_config   # noqa: F401  (keeps the fixtures importable)


def _write(app, n, level="INFO"):
    for i in range(n):
        app.config["STATE"].write_log({"level": level, "event": f"e{i}"})


def test_no_route_holds_a_connection_open(app):
    assert not [r.rule for r in app.url_map.iter_rules() if "stream" in r.rule]


def test_only_events_after_the_given_one(client, app):
    _write(app, 3)
    start = client.get("/logs/after").get_json()
    assert start["entries"] == [] and start["last_id"] > 0       # nothing old on the first ask
    _write(app, 2, "ERROR")
    _write(app, 1)
    r = client.get(f"/logs/after?id={start['last_id']}&level=ERROR").get_json()
    assert [e["event"] for e in r["entries"]] == ["e0", "e1"]
    r2 = client.get(f"/logs/after?id={r['last_id']}&level=ERROR").get_json()
    assert r2["entries"] == [] and r2["last_id"] >= r["last_id"]


def test_nonsense_ids_are_treated_as_a_first_ask(client):
    for bad in ("x", "-5", "9" * 40):
        assert client.get(f"/logs/after?id={bad}").status_code == 200
