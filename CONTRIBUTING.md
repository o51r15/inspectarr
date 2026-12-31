# Contributing

Inspectarr is a homelab project kept up in spare time. Bug reports, fixes and small improvements are all welcome.

## Reporting a bug

Use the [bug report form](https://github.com/o51r15/inspectarr/issues/new?template=bug_report.yml). The most useful things to include are your Inspectarr version, whether you run it in Docker or from source, and the relevant lines from **System → Events**. Take out API keys, passwords and your own addresses first.

Questions and setup help go in [Discussions](https://github.com/o51r15/inspectarr/discussions), where the answer can help the next person too. Security problems go through a [private advisory](https://github.com/o51r15/inspectarr/security/advisories/new), never a public issue.

## Asking for a feature

Use the [feature request form](https://github.com/o51r15/inspectarr/issues/new?template=feature_request.yml), and describe the problem you're trying to solve, not only the fix you have in mind.

## Working on the code

1. Fork the repo and clone it.
2. Run it from source: `pip install -r requirements.txt && python3 web.py`, then add your connections under **Settings → Connections**. They're kept in `data/inspectarr.db`.
3. Run the tests with `pytest`. Each test gets its own temporary database, so nothing touches your real one.

The dev container works too: open the repo in VS Code with the Dev Containers extension.

## Pull requests

- For a large change, open an issue first so we can agree on the approach.
- Keep each pull request to one fix or feature.
- Follow the existing style (Python, Flask, Jinja2), and add a line under **Unreleased** in `CHANGELOG.md` for anything a user would notice.
- If you change what gets deleted, held or blocked: add the rule to `tests/test_safety.py`, and a way to break it to `tests/break_it.py`. That script breaks the app on purpose and checks that the tests notice.
- With Docker, `tests/containers/run.sh` tries your checkout against real qBittorrent, Transmission, Deluge, Sonarr, Radarr and Prowlarr in throwaway containers, and upgrades from older versions. Takes about 10 minutes.

Be civil. [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) applies here.
