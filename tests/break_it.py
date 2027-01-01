"""
Break the app on purpose, one safety rule at a time, and check that the tests
notice. Tests that pass prove little if they would also pass on broken code.

    python tests/break_it.py            all of them (about a minute)
    python tests/break_it.py timer      only those with "timer" in the name

Not collected by pytest. CI runs it. When a break no longer matches the code
it is reported too: update it, or the rule it guards is no longer checked.
"""
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The tests that guard the rules. Quick, and none of them may need the rest.
TESTS = ["tests/test_safety.py", "tests/test_cases.py", "tests/test_torrent_decisions.py",
         "tests/test_auto_disable_floor.py"]

# What breaks for the user, the file, the code, and the broken code.
BREAKS = [
    ("Watch only deletes", "core/decide.py",
     "return self.dry_run or self.mode == sev.MODE_MONITOR",
     "return self.dry_run"),
    ("Dry run deletes", "core/decide.py",
     "return self.dry_run or self.mode == sev.MODE_MONITOR", "return self.mode == sev.MODE_MONITOR"),
    ("Dry run touches waiting deletions", "core/decide.py",
     "return not policy.dry_run and case.due(at)", "return case.due(at)"),
    ("Dry run lets the hold timer act", "core/decide.py",
     "    if policy.dry_run:\n        return LEAVE", "    if False:\n        return LEAVE"),
    ("Dry run blocklists", "core/actions.py", "if self.policy.watching:", "if False:"),
    ("Review mode deletes", "core/decide.py", "allowed = sev.cap_for_mode(wanted, policy.mode)", "allowed = wanted"),
    ("Held torrents are handled again every scan", "core/decide.py",
     "if case.state in DECIDED or case.state == HELD:", "if case.state in DECIDED:"),
    ("Your release or keep is forgotten", "core/decide.py",
     "if case.state in DECIDED or case.state == HELD:", "if case.state == HELD:"),
    ("Old decisions are cleaned up", "core/cases.py", "if case.hash not in present:", "if True:"),
    ("An empty list from the client counts", "core/scanner.py", "if self._complete and torrents:", "if self._complete:"),
    ("A half list from the client counts", "core/scanner.py", "if self._complete and torrents:", "if torrents:"),
    ("Holds vanish while the client starts up", "core/scanner.py",
     "if not missing or not self.client.get_all_torrents():", "if not missing:"),
    ("A failed delete is reported as done", "core/actions.py", "            if not gone:\n", "            if False:\n"),
    ("A failed delete loses the hold", "core/actions.py",
     "case.state, case.last_error, case.expires_at = c.HELD,", "case.state, case.last_error, case.expires_at = c.GONE,"),
    ("A stubborn torrent is given up", "core/actions.py",
     "iso(c.now() + ONCE_A_DAY) if used_up", "iso(c.now() + 999 * ONCE_A_DAY) if used_up"),
    ("The same failure is told every time", "core/actions.py", "news = problem != case.last_error", "news = True"),
    ("The same catch is told every scan", "core/actions.py",
     "if case.state == c.NOTED and case.told == about:", "if False:"),
    ("'Keep it if Sonarr is down' is ignored", "core/actions.py",
     'if self.config.on_arr_failure == "abort" and by != "person":', "if False:"),
    ("The timer ignores 'keep it if Sonarr is down'", "core/actions.py",
     'self.config.on_arr_failure == "abort" and by != "person"', 'self.config.on_arr_failure == "abort" and by == "rule"'),
    ("The hold timer deletes in review mode", "core/decide.py",
     "return REMOVE if sev.cap_for_mode(sev.REMEDIATE, policy.mode) == sev.REMEDIATE else STOP_CLOCK", "return REMOVE"),
    ("The hold timer deletes without being told to", "core/decide.py",
     'if policy.timer_action != "remediate" or', 'if policy.timer_action == "nothing" or'),
    ("No limit on deletions", "core/decide.py", "removals > policy.limit", "False"),
    ("The limit is one too low", "core/decide.py", "removals > policy.limit", "removals >= policy.limit"),
    ("The limit cannot be turned off", "core/decide.py", "return bool(policy.limit) and removals", "return removals"),
    ("The limit warns but deletes", "core/scanner.py", "if first and stop:", "if False:"),
    ("The timer undoes the limit", "core/actions.py", "if minutes > 0 and not stopped else", "if minutes > 0 else"),
    ("Timers are not limited", "core/scanner.py", "if step == d.REMOVE and d.too_many(", "if False and d.too_many("),
    ("It is blocked again with every try", "core/actions.py",
     "if case.blocked not in (c.BLOCKED, c.UNKNOWN):", "if True:"),
    ("A torrent that left by itself counts as deleted", "core/actions.py",
     "if not asked_arr and self._is_gone(case, blocked_error=error):", "if False:"),
    ("A release missed by Sonarr is never blocked", "core/actions.py",
     "            if error:\n                self._block_later(case, error)", "            if False:\n                pass"),
    ("Only one rule is looked at", "core/decide.py", "    for rule in rules:\n", "    for rule in rules[:1]:\n"),
    ("The mildest rule wins", "core/decide.py", "worst = max(", "worst = min("),
    ("What version 3 held is lost", "core/state.py", "        import_from_v3(self, self.cases)\n", ""),
    ("Nothing is ever blocked in Sonarr", "core/arrs/base.py", '"blocklist": "true"', '"blocklist": "false"'),
    ("No replacement is searched", "core/arrs/base.py", '"skipRedownload": "false"', '"skipRedownload": "true"'),
    ("The wrong release is blocked", "core/arrs/base.py", "== hash_upper", "!= hash_upper"),
    ("Only the first page of the queue is searched", "core/arrs/base.py", "MAX_QUEUE_PAGES = 50", "MAX_QUEUE_PAGES = 1"),
    ("A torrent that wasn't there counts as deleted", "core/torrent_client.py",
     "        if present is False:\n            log.error(", "        if False:\n            log.error("),
    ("A delete is believed without checking", "core/torrent_client.py",
     "still = bool(self.get_all_torrents(hash))", "still = False"),
    ("Data left on disk counts as deleted", "core/torrent_client.py",
     '        if os.path.exists(local):\n            log.error(\n                "torrent %s was removed but',
     '        if False:\n            log.error(\n                "torrent %s was removed but'),
    ("Good files are caught, bad ones pass", "core/rules.py", "if ext in bad_exts:", "if ext not in bad_exts:"),
    ("The size rule is upside down", "core/rules.py", "if size_mb >= min_size_mb:", "if size_mb < min_size_mb:"),
    ("Name patterns depend on upper and lower case", "core/rules.py", "re.compile(p, re.IGNORECASE)", "re.compile(p)"),
    ("The severity bands are upside down", "core/severity.py",
     "if r < rank(remediate_at):", "if r > rank(remediate_at):"),
    ("qBittorrent keeps the bad files", "core/qbit.py",
     '"deleteFiles": str(delete_files).lower()', '"deleteFiles": "false"'),
    ("Transmission keeps the bad files", "core/transmission.py",
     '"delete_local_data": delete_files', '"delete_local_data": False'),
    ("Deluge keeps the bad files", "core/deluge.py",
     '"core.remove_torrent", [hash, delete_files]', '"core.remove_torrent", [hash, False]'),
    ("Deluge looks at every category", "core/deluge.py", '{"label": category}, self', "{}, self"),
    ("Healthy indexers are switched off", "core/indexer_scorer.py",
     'if s["health_score"] < am.disable_threshold and not ai_only_low:',
     'if s["health_score"] > am.disable_threshold:'),
    ("An outage switches off every indexer", "core/indexer_scorer.py",
     "if len(low) * 2 <= len(in_use):", "if True:"),
]


def check(item):
    name, path, code, broken = item
    with tempfile.TemporaryDirectory(prefix="break_it_") as tmp:
        copy = os.path.join(tmp, "app")
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "data"))
        file = os.path.join(copy, path)
        with open(file, encoding="utf-8") as f:
            text = f.read()
        if text.count(code) != 1:
            return name, f"OUT OF DATE: its code is in {path} {text.count(code)} times"
        with open(file, "w", encoding="utf-8") as f:
            f.write(text.replace(code, broken))
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS],
                             cwd=copy, capture_output=True, text=True)
        # 1 = tests failed. Anything else (0 = passed, 2+ = couldn't run) proves nothing.
        return name, "noticed" if run.returncode == 1 else f"NOT NOTICED (pytest answered {run.returncode})"


def main():
    wanted = [b for b in BREAKS if all(w.lower() in b[0].lower() for w in sys.argv[1:])]
    healthy = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *TESTS],
                             cwd=ROOT, capture_output=True, text=True)
    if healthy.returncode:
        sys.exit("The tests already fail without breaking anything:\n" + healthy.stdout[-2000:])
    with ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        results = list(pool.map(check, wanted))
    for name, result in results:
        print(f"{'ok ' if result == 'noticed' else 'BAD'} {name}: {result}")
    missed = sum(result != "noticed" for _, result in results)
    print(f"\n{len(results) - missed} of {len(results)} breaks noticed")
    return 1 if missed or not results else 0


if __name__ == "__main__":
    sys.exit(main())
