"""
Auto-disable never switches off most of the indexers at once. When Prowlarr
loses its connection it pauses all of them, every score drops together, and
that says nothing about any one indexer.
"""
import copy

import pytest

from core.config import _parse_config
from core.indexer_scorer import IndexerScorer
from core.state import StateManager
from tests.conftest import BASE_CONFIG


class Prowlarr:
    def __init__(self):
        self.off = []

    def set_indexer_enabled(self, idx, enabled):
        self.off.append((idx["id"], enabled))
        return True


@pytest.fixture
def scorer(tmp_path):
    raw = copy.deepcopy(BASE_CONFIG)
    raw["prowlarr"]["auto_manage"] = {"enabled": True, "disable_threshold": 75,
                                      "consecutive_runs": 1, "cooldown_hours": 24}
    state = StateManager(str(tmp_path / "s.db"), str(tmp_path / "l"), 30)
    return IndexerScorer(Prowlarr(), state, _parse_config(raw).prowlarr)


def _rows(scores, disabled=()):
    return [{"id": i, "name": f"i{i}", "health_score": s, "rule_score": s, "has_enough_data": True,
             "enabled": i not in disabled, "_raw": {"id": i}} for i, s in enumerate(scores, 1)]


def test_an_outage_disables_nothing(scorer):
    r = scorer.auto_manage(_rows([60] * 34))
    assert r["disabled"] == [] and r["held_back"] == 34
    assert scorer.state.get_auto_manage_state(1).get("consecutive_low", 0) == 0


def test_a_few_bad_ones_are_still_disabled(scorer):
    r = scorer.auto_manage(_rows([90, 90, 90, 90, 60, 60]))
    assert r["disabled"] == ["i5", "i6"] and r["held_back"] == 0


def test_the_last_one_is_never_disabled(scorer):
    assert scorer.auto_manage(_rows([60]))["disabled"] == []


def test_ones_already_off_do_not_count(scorer):
    # 4 of 6 are already off; of the 2 still on, 1 is bad: half, not most.
    r = scorer.auto_manage(_rows([60, 60, 60, 60, 60, 90], disabled=(1, 2, 3, 4)))
    assert "i5" in r["disabled"]


def test_recovered_ones_come_back_during_a_held_back_pass(scorer):
    scorer.state.mark_auto_disabled(1)
    scorer.state._db.execute("UPDATE auto_manage_state SET disabled_at = '2020-01-01T00:00:00+00:00'")
    r = scorer.auto_manage(_rows([90, 60, 60, 60], disabled=(1,)))
    assert r["re_enabled"] == ["i1"] and r["disabled"] == []
