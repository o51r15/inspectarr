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
TESTS = ["tests/test_safety.py", "tests/test_torrent_decisions.py", "tests/test_auto_disable_floor.py"]

# What breaks for the user, the file, the code, and the broken code.
BREAKS = [
    ("Watch only deletes", "core/scanner.py",
     "decision = sev.cap_for_mode(raw_decision, mode)\n\n        if decision != raw_decision",
     "decision = raw_decision\n\n        if decision != raw_decision"),
    ("Dry run deletes", "core/scanner.py",
     "        if self.config.dry_run:\n            # Checked before", "        if False:\n            # Checked before"),
    ("Dry run carries out waiting retries", "core/scanner.py",
     "        if self.config.dry_run:\n            # A retry", "        if False:\n            # A retry"),
    ("Dry run lets the hold timer act", "core/scanner.py",
     "        if self.config.dry_run:\n            # Letting go", "        if False:\n            # Letting go"),
    ("Dry run blocklists", "core/scanner.py",
     "if self.config.dry_run or mode == sev.MODE_MONITOR:", "if False:"),
    ("Held torrents are handled again every scan", "core/scanner.py",
     "if self.state.has_active_quarantine(h):", "if False:"),
    ("Your release or keep is forgotten", "core/scanner.py", "if self.state.is_decided(h):", "if False:"),
    ("A failed delete is reported as done", "core/scanner.py", "        if not qbit_ok:", "        if False:"),
    ("'Keep it if Sonarr is down' is ignored", "core/scanner.py",
     'if self.config.on_arr_failure == "abort":', "if False:"),
    ("A retry ignores the mode and deletes", "core/scanner.py",
     'if decision != sev.REMEDIATE:\n            self.log.info(\n                f"  Retry',
     'if False:\n            self.log.info(\n                f"  Retry'),
    ("The hold timer deletes in review mode", "core/scanner.py",
     "if permitted != sev.REMEDIATE:", "if False:"),
    ("One torrent is handled twice in a scan", "core/scanner.py",
     'if h in getattr(self, "_acted_on", ()):', "if False:"),
    ("A release missed by Sonarr is never blocked", "core/scanner.py",
     "        if arr_error:\n            # Deleted, but", "        if False:\n            # Deleted, but"),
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
