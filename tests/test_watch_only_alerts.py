"""
Watch only tells you what it would have done, the same as a dry run: but only
for catches the MODE stopped, never for ones below the severity floor.
"""
import pytest

from tests.world import World


@pytest.fixture
def world(app, config_path, monkeypatch):
    return World(app, config_path, monkeypatch)


def test_watch_only_sends_the_would_have_been_removed_alert(world):
    world.mode("monitor")
    world.client.add("Show.S01E01", "setup.exe")
    assert world.scan()["actioned"] == 0
    assert len(world.alerts("dry_run")) == 1
    assert world.client.changes == []


def test_below_the_floor_stays_silent_in_watch_only(world):
    world.mode("monitor", min_severity="CRITICAL")
    world.settings(lambda s: s.update(rules=[world.rule(bad_extensions=[".rar"])]))
    world.client.add("Show.S01E02", "part.rar")                # HIGH
    assert world.scan()["flagged"] == 1
    assert world.alerts("dry_run") == []
