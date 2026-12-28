"""The scheduler's form addresses only ever redirect to a page on this site."""
import pathlib

import pytest
import yaml

WORKFLOWS = pathlib.Path(__file__).parent.parent / ".github" / "workflows"


@pytest.fixture(autouse=True)
def no_scan(app, monkeypatch):
    monkeypatch.setattr(app.config["SCHEDULER"], "trigger", lambda *a, **k: True)
    monkeypatch.setattr("ui.routes.scheduler._toggle", lambda: (True, True, "on"))


@pytest.mark.parametrize("path", ["/scheduler/run", "/scheduler/toggle"])
@pytest.mark.parametrize("referer,expected", [
    ("http://localhost/system/tasks?toast=old&x=1", "/system/tasks"),
    ("http://localhost/", "/"),
    (None, "/"),
    ("http://evil.test/page", "/"),
    ("http://localhost//evil.test/page", "/"),
    ("http://localhost/\\evil.test/page", "/evil.test/page"),
    ("javascript:alert(1)", "/"),
])
def test_redirect_stays_here(client, path, referer, expected):
    # Origin is ours, so the cross-site check lets the request through and
    # the redirect itself is what is tested.
    headers = {"Origin": "http://localhost"} | ({"Referer": referer} if referer else {})
    resp = client.post(path, headers=headers)
    page, _, query = resp.headers["Location"].partition("?")
    assert resp.status_code == 302 and page == expected
    assert query.startswith("toast=") and "old" not in query


@pytest.mark.parametrize("workflow", sorted(p.name for p in WORKFLOWS.glob("*.yml")))
def test_every_workflow_job_has_explicit_permissions(workflow):
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    for name, job in data["jobs"].items():
        assert "permissions" in job or "permissions" in data, f"{workflow}: {name}"
