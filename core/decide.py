"""
core/decide.py -- what should happen to a torrent.

Pure: files, rules, settings and the case go in, one step comes out. No
network, no database, no clock of its own. Every rule about when something
may be deleted, held or left alone is in this file.
"""
from dataclasses import dataclass, field
from datetime import datetime

from . import severity as sev
from .cases import DECIDED, HELD, REMOVING, Case
from .config import AppConfig, Rule
from .rules import evaluate_rule, findings_to_filenames

# --- the steps --------------------------------------------------------------------
LEAVE = "leave"          # nothing to do
CLEAR = "clear"          # no longer bad by today's rules: forget the case
NOTE = "note"            # write it down, touch nothing
HOLD = "hold"            # pause it and ask a person
REMOVE = "remove"        # block it and delete it
LET_GO = "let_go"        # resume it
STOP_CLOCK = "stop_clock"   # stay held, but until a person decides


@dataclass(frozen=True)
class Policy:
    """The settings that matter for deciding."""
    mode: str = sev.DEFAULT_MODE
    dry_run: bool = False
    floor: str = sev.LOW                 # below this: only written down
    remove_at: str = sev.LOW             # from this: deleted; in between: held
    overrides: dict = field(default_factory=dict)
    timer_action: str = "release"
    limit: int = 0                       # deletions per scan; 0 = no limit

    @classmethod
    def of(cls, config: AppConfig) -> "Policy":
        r = config.remediation
        return cls(mode=r.operating_mode or sev.DEFAULT_MODE, dry_run=bool(config.dry_run),
                   floor=r.min_severity or sev.LOW, remove_at=r.remediate_at or sev.LOW,
                   overrides=r.severity_overrides or {},
                   timer_action=(r.quarantine_timeout_action or "release").lower(),
                   limit=r.max_deletions_per_scan)

    @property
    def watching(self) -> bool:
        return self.dry_run or self.mode == sev.MODE_MONITOR


@dataclass
class Verdict:
    """Why a torrent is bad."""
    rule: Rule
    findings: list
    assessment: dict
    file_count: int
    total_size: int

    @property
    def level(self) -> str:
        return self.assessment["risk_level"]

    @property
    def bad_files(self) -> list[str]:
        return findings_to_filenames(self.findings)


@dataclass
class Decision:
    step: str
    why: str = ""
    wanted: str = ""                     # what the severity alone asks for
    alert: bool = False                  # NOTE only: tell the user what would have happened


def judge(files: list[dict], rules: list[Rule], policy: Policy) -> Verdict | None:
    """
    Hold the files against every rule for this torrent's category; None when
    it is clean. Several rules can catch it: that is still one catch, filed
    under the rule with the worst finding, with the evidence of all.
    """
    caught = []
    for rule in rules:
        bad, findings = evaluate_rule(rule, files)
        if bad:
            caught.append((sev.rank(sev.assess(findings, policy.overrides)["risk_level"]), rule, findings))
    if not caught:
        return None
    worst = max(rank for rank, _, _ in caught)
    rule = next(r for rank, r, _ in caught if rank == worst)
    findings = []
    for _, _, more in caught:
        findings += [f for f in more if f not in findings]
    return Verdict(rule, findings, sev.assess(findings, policy.overrides), len(files),
                   sum(f.get("size", 0) or 0 for f in files))


def needs_a_look(case: Case | None, policy: Policy, at: datetime) -> bool:
    """Is there anything to decide, or is this torrent settled or waiting?"""
    if case is None:
        return True
    if case.state in DECIDED or case.state == HELD:
        return False                     # a person decided, or is asked to
    if case.state == REMOVING:
        return not policy.dry_run and case.due(at)
    return True


def decide(verdict: Verdict | None, policy: Policy) -> Decision:
    """The step for a torrent that needs a look."""
    if verdict is None:
        return Decision(CLEAR)
    wanted = sev.decide(verdict.level, policy.floor, policy.remove_at)
    if wanted == sev.RECORD:
        return Decision(NOTE, "below the floor", wanted)
    if policy.watching:
        return Decision(NOTE, "dry run" if policy.dry_run else f"held by operating_mode={policy.mode}",
                        wanted, alert=True)
    allowed = sev.cap_for_mode(wanted, policy.mode)
    if allowed == sev.REMEDIATE:
        return Decision(REMOVE, "", wanted)
    if allowed == sev.QUARANTINE:
        return Decision(HOLD, "" if allowed == wanted else f"operating_mode={policy.mode}", wanted)
    return Decision(NOTE, f"held by operating_mode={policy.mode}", wanted, alert=True)


def too_many(removals: int, policy: Policy) -> bool:
    """One scan wanting to delete this much points at a rule, not at the
    downloads. Then a person decides about all of them."""
    return bool(policy.limit) and removals > policy.limit


def timer_ran_out(policy: Policy) -> str:
    """
    The step for a hold whose time is up. Nobody looked, which is no proof of
    anything: only an explicit setting lets the timer delete, and never in a
    mode that doesn't delete by itself. (A person clicking Delete is not
    limited by the mode: deciding is what they are asked for.)
    """
    if policy.dry_run:
        return LEAVE                     # letting go changes the client too
    if policy.timer_action != "remediate" or policy.mode == sev.MODE_MONITOR:
        return LET_GO
    return REMOVE if sev.cap_for_mode(sev.REMEDIATE, policy.mode) == sev.REMEDIATE else STOP_CLOCK
