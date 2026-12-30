"""
ui/routes/logs.py -- System -> Events, read from the database (events table).

The event log used to be a JSON Lines file; it is now a table written by
StateManager.write_log. The download still produces JSON Lines, one event per
line, so anything that read the old file can read the download.
"""
from datetime import datetime

from flask import Blueprint, Response, current_app, jsonify, redirect, render_template, request, url_for

logs_bp = Blueprint("logs", __name__)

PAGE_SIZE = 100
LIVE_LIMIT = 200
LEVELS = ["ALL", "ACTION", "ERROR", "WARNING", "DRY_RUN", "INFO", "DEBUG"]


def _state():
    """The app's StateManager (shared), or a fresh one on the settings database."""
    state = current_app.config.get("STATE")
    if state is not None:
        return state
    import os
    from core.state import StateManager
    db = current_app.config["CONFIG_PATH"]
    return StateManager(db_path=db, log_path=os.path.join(os.path.dirname(db), "inspectarr.log.json"),
                        retention_days=30)


def _level() -> str:
    level = (request.args.get("level") or "ALL").upper()
    return level if level in LEVELS else "ALL"


@logs_bp.route("/logs")
@logs_bp.route("/system/events")
def logs_view():
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    level_filter = _level()
    entries, total = _state().read_events(page, level_filter, PAGE_SIZE)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    return render_template("logs.html",
        entries=entries,
        page=page,
        total_pages=total_pages,
        total=total,
        level_filter=level_filter,
        levels=LEVELS,
    )


@logs_bp.route("/logs/data")
def logs_data():
    """JSON endpoint polled by auto-refresh."""
    entries, total = _state().read_events(1, _level(), PAGE_SIZE)
    return jsonify({"entries": entries, "total": total})


@logs_bp.route("/logs/clear", methods=["POST"])
def logs_clear():
    _state().clear_events()
    return redirect(url_for("logs.logs_view"))


@logs_bp.route("/logs/download")
def logs_download():
    """Every event as JSON Lines (one event per line), oldest first."""
    state = _state()

    def generate():
        for data in state.iter_all_events():
            yield data + "\n"

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return Response(generate(), mimetype="application/json",
                    headers={"Content-Disposition":
                             f'attachment; filename="inspectarr-events-{stamp}.jsonl"'})


@logs_bp.route("/logs/after")
def logs_after():
    """Events newer than ?id=, for the live view, which asks every few seconds.
    Without an id: no events, only where to start from.

    This replaced a stream that kept one web worker busy per open tab: four
    tabs stopped the whole app, webhooks included."""
    state = _state()
    newest = state.last_event_id()          # read first, so nothing falls in between
    try:
        after = int(request.args.get("id", ""))
    except ValueError:
        after = -1
    if not 0 <= after <= newest:
        return jsonify({"entries": [], "last_id": newest})
    new = state.events_after(after, _level(), LIVE_LIMIT)
    last = new[-1][0] if len(new) == LIVE_LIMIT else newest
    return jsonify({"entries": [entry for _, entry in new], "last_id": last})
