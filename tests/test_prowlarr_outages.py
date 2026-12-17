"""
Prowlarr briefly unreachable (the nightly backup stops it for a couple of
minutes): a warning first, an ERROR (which the daily summary reports) only if
it lasts, and a line when it is back. Other failures are still errors at once.
"""
import pytest
import requests

from tests.conftest import read_config, write_config
from ui.scheduler import ProwlarrOutages, Scheduler, _is_unreachable


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, minutes):
        self.t += minutes * 60


# --- the tracker ---------------------------------------------------------------------

def test_a_short_outage_only_warns_and_a_long_one_errors_once():
    clock = Clock()
    o = ProwlarrOutages(clock)
    assert o.failed("auto_manage") == ("warn", 0)
    clock.advance(5)
    assert o.failed("auto_manage") == ("warn", 5)
    clock.advance(6)
    assert o.failed("auto_manage") == ("error", 11)
    clock.advance(5)
    assert o.failed("auto_manage") == (None, 16)       # reported once, not every scan
    assert o.ok("auto_manage") is True                  # back: say so
    assert o.failed("auto_manage") == ("warn", 0)       # a new outage starts afresh


def test_back_before_the_grace_period_is_silent():
    clock = Clock()
    o = ProwlarrOutages(clock)
    o.failed("reorder")
    clock.advance(3)
    assert o.ok("reorder") is False


def test_jobs_are_tracked_separately():
    clock = Clock()
    o = ProwlarrOutages(clock)
    o.failed("auto_manage")
    clock.advance(11)
    assert o.failed("reorder") == ("warn", 0)
    assert o.failed("auto_manage") == ("error", 11)


# --- what counts as unreachable ------------------------------------------------------------

def test_unreachable_means_no_answer_at_all():
    assert _is_unreachable(requests.ConnectionError("Connection refused"))
    assert _is_unreachable(requests.Timeout("timed out"))
    try:
        try:
            raise requests.ConnectionError("refused")
        except requests.ConnectionError as inner:
            raise RuntimeError("scoring failed") from inner
    except RuntimeError as wrapped:
        assert _is_unreachable(wrapped)                  # wrapped by the scorer
    resp = requests.Response()
    resp.status_code = 401
    assert not _is_unreachable(requests.HTTPError("401 Unauthorized", response=resp))
    assert not _is_unreachable(ValueError("bad data"))


# --- the scheduler ---------------------------------------------------------------------------

class FakeScorer:
    error = None

    def __init__(self, *a, **k):
        pass

    def score_all(self, skip_ai=True):
        if FakeScorer.error:
            raise FakeScorer.error
        return []

    def auto_manage(self, scored):
        return {"disabled": [], "re_enabled": []}


@pytest.fixture
def scheduler(config_path, monkeypatch):
    data = read_config(config_path)
    data["prowlarr"].update({"enabled": True, "url": "http://prowlarr.test:9696", "api_key": "k",
                             "auto_manage": {"enabled": True}})
    write_config(config_path, data)
    import core.indexer_scorer
    monkeypatch.setattr(core.indexer_scorer, "IndexerScorer", FakeScorer)
    FakeScorer.error = None
    s = Scheduler(config_path)
    s._prowlarr_outages = ProwlarrOutages(Clock())
    yield s
    if s._state:
        s._state.close()


def _events(s, name):
    return [e for e in s._state.read_events(page=1, page_size=200)[0] if e.get("event") == name]


def test_backup_window_gives_one_warning_and_no_error(scheduler):
    FakeScorer.error = requests.ConnectionError("Connection refused 192.168.1.192:9696")
    scheduler._maybe_auto_manage()
    assert len(_events(scheduler, "prowlarr_unreachable")) == 1
    assert not _events(scheduler, "prowlarr_auto_manage_failed")
    scheduler._prowlarr_outages._clock.advance(3)
    FakeScorer.error = None                               # backup done, Prowlarr back
    scheduler._maybe_auto_manage()
    assert not _events(scheduler, "prowlarr_auto_manage_failed")
    assert not _events(scheduler, "prowlarr_reachable_again")   # never reported, nothing to undo


def test_a_real_outage_becomes_one_error_then_back_again(scheduler):
    FakeScorer.error = requests.ConnectionError("Connection refused")
    scheduler._maybe_auto_manage()
    scheduler._prowlarr_outages._clock.advance(11)
    scheduler._maybe_auto_manage()
    scheduler._prowlarr_outages._clock.advance(5)
    scheduler._maybe_auto_manage()
    errors = _events(scheduler, "prowlarr_auto_manage_failed")
    assert len(errors) == 1 and "unreachable for 11 minutes" in errors[0]["reason"]
    FakeScorer.error = None
    scheduler._maybe_auto_manage()
    assert len(_events(scheduler, "prowlarr_reachable_again")) == 1


def test_other_failures_are_still_errors_at_once(scheduler):
    resp = requests.Response()
    resp.status_code = 401
    FakeScorer.error = requests.HTTPError("401 Unauthorized", response=resp)
    scheduler._maybe_auto_manage()
    errors = _events(scheduler, "prowlarr_auto_manage_failed")
    assert len(errors) == 1 and "401" in errors[0]["reason"]
    assert not _events(scheduler, "prowlarr_unreachable")
