"""
ui/routes/quarantine.py — the review queue.

A held torrent is paused and waiting on a person. This page exists so that
decision can be made; without it quarantine would be a trap that silently
accumulates paused torrents with no way out short of SQL.

Three outcomes, deliberately distinct:
  release   — resume it, this was a false positive
  remediate — blocklist in the arr and delete, the hold confirmed the catch
  keep      — leave it paused but stop asking
"""
import logging

from flask import Blueprint, current_app, jsonify, redirect, request

from ui.routes._utils import plain_error

log = logging.getLogger("inspectarr")

quarantine_bp = Blueprint("quarantine", __name__)


@quarantine_bp.route("/quarantine")
def quarantine_page():
    # The review queue now lives under Activity. Bookmarks and the links in
    # older notifications keep working through this permanent redirect.
    return redirect("/activity/review", code=301)


@quarantine_bp.route("/quarantine/action", methods=["POST"])
def quarantine_action():
    """A person's decision about a held torrent. The work is done by
    core/actions.py, the same as for a scan."""
    from core.actions import Actions, Refused
    from core.cases import HELD, UNKNOWN, WAITING
    from core.config import load_config
    from core.notifier import Notifier
    from core.torrent_client import build_torrent_client

    data = request.get_json(silent=True) or {}
    hash_ = (data.get("hash") or "").strip()
    action = (data.get("action") or "").strip().lower()
    if not hash_ or action not in ("release", "remediate", "keep"):
        return jsonify({"ok": False, "message": "Bad request"}), 400
    state = current_app.config.get("STATE")
    if not state:
        return jsonify({"ok": False, "message": "State unavailable"}), 503
    case = state.cases.get(hash_)
    if not case or case.state != HELD:
        return jsonify({"ok": False, "message": "Not currently held"}), 404

    try:
        config = load_config(current_app.config["CONFIG_PATH"])
        actions = Actions(config, state, build_torrent_client(config), Notifier(config, state=state))
        if action == "keep":
            actions.keep(case)
            message = f"{case.name} left paused"
        elif action == "release":
            actions.let_go(case, by="person")
            message = f"{case.name} released"
        else:
            actions.remove(case, by="person")
            message = f"{case.name} deleted"
    except Refused as exc:
        return jsonify({"ok": False, "message": exc.args[0]}), 502
    except Exception as exc:
        return jsonify({"ok": False, "message": plain_error(exc)}), 500

    after = state.cases.get(hash_)
    if after and after.state == "gone":
        message = f"{case.name} was no longer in the torrent client"
    elif after and action == "remediate" and after.blocked == WAITING:
        message += f". {after.app.capitalize()} could not be reached; it is blocklisted there when it answers again"
    elif after and action == "remediate" and after.blocked == UNKNOWN:
        message += f". {after.app.capitalize()} doesn't know this release, so there was nothing to blocklist"
    return jsonify({"ok": True, "message": message})
