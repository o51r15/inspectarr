"""
ui/routes/logs.py -- System -> Events, read from the database (events table).

The event log used to be a JSON Lines file; it is now a table written by
StateManager.write_log. The download still produces JSON Lines, one event per
line, so anything that read the old file can read the download.
"""
import json
import time
from datetime import datetime

from flask import Blueprint, Response, current_app, jsonify, redirect, render_template, request, url_for

logs_bp = Blueprint("logs", __name__)

PAGE_SIZE = 100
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


@logs_bp.route("/logs/stream")
def logs_stream():
    """SSE endpoint -- streams new events as they are recorded."""
    from ui.auth import session_guard
    state = _state()
    level_filter = _level()
    still_signed_in = session_guard()

    def generate():
        # M-04: cap SSE connection lifetime to prevent DoS from idle connections
        MAX_IDLE_SECONDS = 1800  # 30 min without activity -> close
        RECHECK_SECONDS = 5      # sign-in ended (expired, password changed): stop
        idle_seconds = 0
        next_check = time.monotonic() + RECHECK_SECONDS
        last_id = state.last_event_id()           # only events from now on
        while idle_seconds < MAX_IDLE_SECONDS:
            if time.monotonic() >= next_check:
                if not still_signed_in():
                    # The browser reconnects, is refused, and logs.js then
                    # sends it to the sign-in page.
                    return
                next_check = time.monotonic() + RECHECK_SECONDS
            try:
                new = state.events_after(last_id, level_filter)
                for event_id, entry in new:
                    last_id = event_id
                    yield f"data: {json.dumps(entry)}\n\n"
                if new:
                    idle_seconds = 0
                else:
                    time.sleep(1)
                    idle_seconds += 1
                    yield ": heartbeat\n\n"
            except GeneratorExit:
                return
            except Exception:
                time.sleep(2)
                idle_seconds += 2
                yield ": heartbeat\n\n"
        # Connection timed out -- client JS can reconnect automatically
        yield "event: timeout\ndata: {}\n\n"

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
