"""
What each Settings form field is, and where it lives in the settings.

One row per field replaces the old _form_to_config(), which rebuilt the whole
file from the form and so dropped anything it did not know about (S2) or
forgot to carry over (BUG-10/11, B-14). form_to_updates() returns ONLY the
keys the submitted form actually contains; core.config_store merges those
into the document and leaves everything else -- unknown keys, comments,
fields with no form control -- exactly as it was.

The one subtlety is checkboxes. A browser sends nothing for an unticked
box, which looks the same as "this pane was not on the page". So every pane
also sends a hidden `_rendered` field naming each checkbox (and each
multi-value list) it contains:

    {{ rendered("sonarr_enabled") }}  ->  <input type="hidden" name="_rendered" value="sonarr_enabled">

    named in _rendered, absent from the form  ->  unticked: write False
    not named in _rendered                    ->  not on the page: leave alone
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

from werkzeug.security import generate_password_hash


RENDERED = "_rendered"

# Form names that are not settings: the mode switch, the raw YAML text, the
# _rendered markers, and the dynamic rule_* fields (handled by _rules_from_form).
NOT_FIELDS = {"edit_mode", "raw_yaml", "settings_version", RENDERED}
RULE_PREFIX = "rule_"


class FieldError(ValueError):
    """A submitted value that cannot be saved. The message is user-facing."""


class _Keep:
    """Sentinel: leave the stored value as it is."""
    def __repr__(self):
        return "KEEP"


KEEP = _Keep()


@dataclass(frozen=True)
class Field:
    name: str                         # form field name
    path: tuple                       # where it lives in the settings
    kind: str                         # str | int | float | bool | lines | list | secret | secret_lines | password
    label: str = ""                   # for error messages
    choices: tuple = ()
    lo: Optional[float] = None
    hi: Optional[float] = None
    clamp: bool = False               # out of range: clamp silently instead of refusing
    clean: Optional[Callable] = None  # extra normalisation applied after coercion
    keep_if_blank: bool = False       # "" means "unchanged" (e.g. operating_mode)

    @property
    def title(self) -> str:
        return self.label or self.name.replace("_", " ")


def _upper(v):
    return v.upper()


def _lower(v):
    return v.lower()


def _think(v):
    """Form value -> stored think value. "" = recommended (null)."""
    v = (v or "").strip().lower()
    if v in ("", "recommended", "auto"):
        return None
    if v in ("off", "false"):
        return False
    if v in ("on", "true"):
        return True
    if v in ("low", "medium", "high"):
        return v
    raise FieldError("How the model thinks: choose recommended, off, on, low, medium or high")


def _url_tidy(v):
    # A trailing slash turns f"{url}/api/tags" into a 404.
    return v.strip().rstrip("/")


F = Field
FIELDS: list[Field] = [
    # --- Connections --------------------------------------------------------
    F("torrent_client", ("torrent_client",), "str"),
    F("qbit_url", ("qbittorrent", "url"), "str"),
    F("qbit_username", ("qbittorrent", "username"), "str"),
    F("qbit_password", ("qbittorrent", "password"), "secret", label="qBittorrent password"),
    F("transmission_url", ("transmission", "url"), "str"),
    F("transmission_username", ("transmission", "username"), "str"),
    F("transmission_password", ("transmission", "password"), "secret", label="Transmission password"),
    F("deluge_url", ("deluge", "url"), "str"),
    F("deluge_password", ("deluge", "password"), "secret", label="Deluge password"),
    *[row for app in ("sonarr", "radarr", "lidarr") for row in (
        F(f"{app}_enabled", ("arrs", app, "enabled"), "bool"),
        F(f"{app}_url", ("arrs", app, "url"), "str"),
        F(f"{app}_api_key", ("arrs", app, "api_key"), "secret", label=f"{app.title()} API key"),
    )],
    # --- Protection ---------------------------------------------------------
    F("on_arr_failure", ("on_arr_failure",), "str"),
    F("dry_run", ("dry_run",), "bool"),
    F("remediation_min_severity", ("remediation", "min_severity"), "str", clean=_upper),
    F("remediation_remediate_at", ("remediation", "remediate_at"), "str", clean=_upper),
    F("remediation_quarantine_timeout", ("remediation", "quarantine_timeout_minutes"), "int",
      label="Quarantine timeout (minutes)", lo=0),
    F("remediation_max_deletions", ("remediation", "max_deletions_per_scan"), "int",
      label="Most deletions in one scan", lo=0, hi=10000),
    F("remediation_timeout_action", ("remediation", "quarantine_timeout_action"), "str", clean=_lower),
    # Blank keeps the stored mode, never "automatic": a POST that omits it
    # must not silently promote a monitor-mode install to full deletion.
    F("remediation_operating_mode", ("remediation", "operating_mode"), "str",
      clean=lambda v: v.strip().lower(), keep_if_blank=True),
    # --- Scanning -----------------------------------------------------------
    F("polling_enabled", ("scanning", "polling", "enabled"), "bool"),
    F("polling_interval_seconds", ("scanning", "polling", "interval_seconds"), "int",
      label="Polling interval (seconds)", lo=1),
    F("webhooks_enabled", ("scanning", "webhooks", "enabled"), "bool"),
    F("webhooks_secret", ("scanning", "webhooks", "secret"), "secret", label="Webhook secret"),
    F("webhooks_scan_delay", ("scanning", "webhooks", "scan_delay_seconds"), "int",
      label="Webhook scan delay (seconds)", lo=0),
    F("retry_enabled", ("retry", "enabled"), "bool"),
    F("retry_max_attempts", ("retry", "max_attempts"), "int", label="Retry attempts", lo=0),
    F("retry_interval_seconds", ("retry", "interval_seconds"), "int", label="Retry interval (seconds)", lo=1),
    # --- Notifications ------------------------------------------------------
    # Where to send, and what, is per place (notifications.apprise.targets),
    # saved by its own endpoints (/config/notify/...), not by this form. The
    # summary is on when any place asked for it.
    F("digest_enabled", ("notifications", "digest", "enabled"), "bool"),
    F("digest_use_ollama", ("notifications", "digest", "use_ollama"), "bool"),
    F("summary_schedule", ("notifications", "summary", "schedule"), "str"),
    F("summary_use_ollama", ("notifications", "summary", "use_ollama"), "bool"),
    # --- Indexers (Prowlarr) ------------------------------------------------
    F("prowlarr_enabled", ("prowlarr", "enabled"), "bool"),
    F("prowlarr_url", ("prowlarr", "url"), "str"),
    F("prowlarr_api_key", ("prowlarr", "api_key"), "secret", label="Prowlarr API key"),
    F("prowlarr_base_priority", ("prowlarr", "base_priority"), "int", label="Base priority", lo=1, hi=50),
    F("prowlarr_reorder_interval", ("prowlarr", "reorder_interval_hours"), "int",
      label="Reorder interval (hours)", lo=1),
    F("prowlarr_history_window", ("prowlarr", "history_window_days"), "int",
      label="History window (days)", lo=1),
    F("prowlarr_min_grabs", ("prowlarr", "min_grabs_before_scoring"), "int",
      label="Minimum grabs before scoring", lo=0),
    *[F(f"scoring_{key}", ("prowlarr", "scoring", key), "float", label=key.replace("_", " "))
      for key in ("response_time_weight", "failure_rate_weight", "malicious_weight",
                  "grab_success_weight", "backoff_penalty", "malicious_penalty_per_hit",
                  "auth_failure_mult", "grab_failure_mult", "query_failure_mult",
                  "rss_failure_mult")],
    F("prowlarr_auto_manage_enabled", ("prowlarr", "auto_manage", "enabled"), "bool"),
    F("prowlarr_auto_manage_threshold", ("prowlarr", "auto_manage", "disable_threshold"), "float",
      label="Auto-disable threshold"),
    F("prowlarr_auto_manage_runs", ("prowlarr", "auto_manage", "consecutive_runs"), "int",
      label="Consecutive runs", lo=1),
    F("prowlarr_auto_manage_cooldown", ("prowlarr", "auto_manage", "cooldown_hours"), "int",
      label="Cooldown (hours)", lo=0),
    # --- AI -----------------------------------------------------------------
    F("ollama_enabled", ("prowlarr", "ollama", "enabled"), "bool"),
    F("ollama_url", ("prowlarr", "ollama", "url"), "str", clean=_url_tidy),
    F("ollama_timeout", ("prowlarr", "ollama", "timeout"), "int", label="AI timeout (seconds)", lo=1),
    F("ollama_cache_ttl_hours", ("prowlarr", "ollama", "cache_ttl_hours"), "int",
      label="AI cache (hours)", lo=0),
    F("ollama_update_check_hours", ("prowlarr", "ollama", "update_check_hours"), "int",
      label="Model update check (hours)", lo=1),
    # Clamped, not refused: these come from range sliders, and a hand-posted
    # 0 would make batching fall back to "all of them" -- the exact failure
    # calibration exists to prevent.
    F("ollama_max_indexers_per_call", ("prowlarr", "ollama", "max_indexers_per_call"), "int",
      lo=1, hi=100, clamp=True),
    F("ollama_think", ("prowlarr", "ollama", "think"), "str", label="How the model thinks",
      clean=_think),
    F("ollama_calibrate_new_models", ("prowlarr", "ollama", "calibrate_new_models"), "bool"),
    F("ollama_overnight_hour", ("prowlarr", "ollama", "overnight_hour"), "int",
      label="Overnight hour", lo=0, hi=23, clamp=True),
    F("ollama_context_window", ("prowlarr", "ollama", "context_window"), "int",
      lo=512, hi=262144, clamp=True),
    # C-5: never 0 from the form -- 0 would switch the limit off entirely.
    F("ollama_max_adjustment", ("prowlarr", "ollama", "max_adjustment"), "int",
      lo=1, hi=100, clamp=True),
    # --- Interface, security, data -----------------------------------------
    F("web_port", ("web", "port"), "int", label="Web port", lo=1, hi=65535),
    F("scheduler_autostart", ("web", "scheduler_autostart"), "bool"),
    F("auth_enabled", ("web", "auth", "enabled"), "bool"),
    F("auth_username", ("web", "auth", "username"), "str"),
    F("auth_password", ("web", "auth", "password"), "password"),
    F("retention_days", ("logging", "retention_days"), "int", label="Log retention (days)", lo=1),
    F("log_level", ("logging", "level"), "str"),
    # state.db_file is no longer a setting: the database holds the settings,
    # so its location comes from INSPECTARR_DATA_DIR / INSPECTARR_DB.
]
del F

_CHECKED = {f.path for f in FIELDS if f.kind in ("int", "float", "bool")}
FIELDS_BY_NAME = {f.name: f for f in FIELDS}
assert len(FIELDS_BY_NAME) == len(FIELDS), "duplicate form field name in FIELDS"


def _number(f: Field, raw: str, cast):
    text = raw.strip()
    try:
        value = cast(text)
    except (TypeError, ValueError):
        kind = "a whole number" if cast is int else "a number"
        raise FieldError(f"{f.title}: '{raw}' is not {kind}.") from None
    if f.lo is not None and value < f.lo:
        if not f.clamp:
            raise FieldError(f"{f.title}: must be at least {f.lo:g}.")
        value = cast(f.lo)
    if f.hi is not None and value > f.hi:
        if not f.clamp:
            raise FieldError(f"{f.title}: must be at most {f.hi:g}.")
        value = cast(f.hi)
    return value


def _hash_password(raw: str):
    """H-01: store a hash, never the password.

    Blank or the mask means "unchanged" -- the old code hashed the empty
    string, so an accidental clear set the password to nothing. The hash
    itself is never sent to the browser any more (it is masked like every
    other secret); a value that looks like a hash is still kept as-is, for
    anyone posting the form by hand.
    """
    if raw in ("", SECRET_MASK):
        return KEEP
    if raw.startswith(("pbkdf2:", "scrypt:")):
        return raw
    return generate_password_hash(raw)


def coerce(f: Field, values: list, current: dict = None):
    """The value to store for `f`, given every value the form sent for it.

    `current` is the stored config (plain dict), needed to restore masked
    values. Returns KEEP to leave the stored value untouched.
    """
    if f.kind == "list":
        chosen = [v for v in values if v]
        stored = _get(current or {}, f.path)
        # A set of choices (notify_on): the checkboxes render in a fixed order,
        # so the same set ticked in a different order is not a change.
        if isinstance(stored, list) and set(map(str, stored)) == set(chosen):
            return KEEP
        return chosen
    raw = values[-1] if values else ""
    if f.kind == "secret":
        return KEEP if raw == SECRET_MASK else raw
    if f.kind == "secret_lines":
        stored = _get(current or {}, f.path) or []
        return [unmask_url(line.strip(), stored) for line in raw.splitlines() if line.strip()]
    if f.kind == "bool":
        return bool(values) and raw not in ("", "0", "false", "off")
    if f.kind == "lines":
        return [line.strip() for line in raw.splitlines() if line.strip()]
    if f.kind == "password":
        return _hash_password(raw)
    if f.keep_if_blank and not raw.strip():
        return KEEP
    if f.kind == "int":
        value = _number(f, raw, int)
    elif f.kind == "float":
        value = _number(f, raw, float)
    else:
        value = raw
    return f.clean(value) if f.clean else value


def _set(tree: dict, path: tuple, value) -> None:
    node = tree
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value


def form_to_updates(form, current: dict = None, shown: dict = None) -> dict:
    """The config changes a submitted Settings form asks for -- and nothing else.

    `current` is the stored config as a plain dict, used to restore masked
    secrets. `shown` is the config the page was made from: fields still
    holding what it showed are left out, because the stored value may have
    been changed elsewhere since. Raises FieldError (user-facing message) for
    a value that cannot be saved; the caller shows it and writes nothing.
    """
    updates = _collect(form, current)
    if shown:
        _keep_only_edited(updates, _collect(form, shown), shown)
    check_secret_changes(updates, current)
    check_address_changes(updates, current)
    return updates


def _keep_only_edited(updates: dict, asked: dict, shown: dict) -> None:
    """Drop from `updates` every field whose value is the one the page showed.
    `asked` is the same form read against what the page showed: a field
    missing there, or equal to the shown value, was not touched."""
    def edited(path):
        if _absent(asked, path):
            return False
        value, before = _get(asked, path), _get(shown, path)
        if path == ("rules",):
            before = [_rule_as_shown(r) for r in _url_list(before) if isinstance(r, dict)]
        return _absent(shown, path) or not _same_value(value, before)
    for path in [f.path for f in FIELDS] + [("rules",)]:
        if not _absent(updates, path) and not edited(path):
            _remove(updates, path)


def _remove(tree: dict, path: tuple) -> None:
    parent = _get(tree, path[:-1]) if len(path) > 1 else tree
    del parent[path[-1]]
    if not parent and len(path) > 1:
        _remove(tree, path[:-1])


def _rule_as_shown(rule: dict) -> dict:
    """A stored rule as rules_from_form() would read it back from the page."""
    c = rule.get("conditions") or {}
    texts = lambda v: [str(x).strip() for x in _url_list(v) if str(x).strip()]   # noqa: E731
    out = {"match_mode": str(c.get("match_mode") or "any"), "bad_extensions": texts(c.get("bad_extensions"))}
    if texts(c.get("bad_filename_patterns")):
        out["bad_filename_patterns"] = texts(c.get("bad_filename_patterns"))
    if c.get("min_file_size_mb") is not None:
        out["min_file_size_mb"] = c["min_file_size_mb"]
    return {"name": str(rule.get("name") or ""), "category": str(rule.get("category") or ""),
            "app": str(rule.get("app") or "sonarr"), "conditions": out}


def _collect(form, current: dict = None) -> dict:
    """Every setting on the submitted page, except the ones left as stored."""
    rendered = set(form.getlist(RENDERED))
    effective = _effective_config(current)
    updates: dict = {}
    for f in FIELDS:
        multi = f.kind in ("bool", "list")
        if multi and f.name not in rendered and f.name not in form:
            continue                              # not on the page
        if not multi and f.name not in form:
            continue                              # not on the page
        value = coerce(f, form.getlist(f.name), current)
        if value is KEEP:
            continue
        if effective is not None and _absent(current, f.path) \
                and _same_value(value, _effective_value(effective, f)):
            continue                              # would only spell out what is already in effect
        _set(updates, f.path, value)
    if "rules" in rendered:
        rules = rules_from_form(form)
        if not (rules == [] and current is not None and _absent(current, ("rules",))):
            updates["rules"] = rules
    return updates


_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def value_problems(raw: dict) -> list[str]:
    """Values the app could not work with, for settings that don't come from
    the form (the text editor, an uploaded file). The form checks its own.

    Only when saving, never when loading: an install that already holds such a
    value must still start. An empty value means "use the default".
    """
    problems = []
    for f in FIELDS:
        value = _get(raw, f.path)
        if value is None or f.path not in _CHECKED:
            continue
        where = f"{f.title[:1].upper()}{f.title[1:]} ({'.'.join(f.path)})"
        if f.kind == "bool":
            if not isinstance(value, bool) and value not in (0, 1):
                problems.append(f"{f.title} ({'.'.join(f.path)}) must be true or false")
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            problems.append(f"{where} must be a number")
            continue
        try:
            number = float(value)
            if f.kind == "int" and not number.is_integer():      # 30.0 is fine, "1.5" is not
                raise ValueError
        except (ValueError, OverflowError):
            problems.append(f"{where} must be a {'whole ' if f.kind == 'int' else ''}number")
            continue
        if f.clamp:
            continue                     # the form's sliders; 0 has a meaning in the text
        if f.lo is not None and number < f.lo:
            problems.append(f"{where} must be at least {f.lo:g}")
        if f.hi is not None and number > f.hi:
            problems.append(f"{where} must be at most {f.hi:g}")
    level = _get(raw, ("logging", "level"))
    if level is not None and str(level).upper() not in _LEVELS:
        problems.append(f"Log level (logging.level) must be one of {', '.join(_LEVELS)}")
    schedule = _get(raw, ("notifications", "summary", "schedule"))
    if schedule is not None and schedule not in ("daily", "weekly"):
        problems.append("Summary schedule (notifications.summary.schedule) must be daily or weekly")
    from core import severity
    overrides = _get(raw, ("remediation", "severity_overrides"))
    for key, value in (overrides.items() if isinstance(overrides, dict) else ()):
        if not severity.is_valid(str(value)):
            problems.append(f"The severity for {key} (remediation.severity_overrides) must be one of "
                            f"{', '.join(severity.ORDER)}")
    return problems


def check_secret_changes(updates: dict, current: dict = None) -> None:
    """Refuse a save whose new secrets look like a browser filled them in.

    A browser's password manager can replace the mask in every password box on
    the page with the one password it has saved for this address; saving then
    writes that password over every API key, and every service starts refusing
    Inspectarr. Two signs give it away, and neither happens when you type keys
    yourself:

    * the same new value in two or more different secret boxes, and
    * a new value that is Inspectarr's own login password.

    Clearing a secret (an empty value) is always allowed.
    """
    changed = []
    for f in FIELDS:
        if f.kind != "secret":
            continue
        value = _get(updates, f.path)
        if isinstance(value, str) and value:
            changed.append((f, value))
    if not changed:
        return

    by_value: dict = {}
    for f, value in changed:
        by_value.setdefault(value, []).append(f.title)
    repeated = next((titles for titles in by_value.values() if len(titles) > 1), None)
    if repeated:
        raise FieldError(
            f"Nothing was saved: {_join(repeated)} were all given the same new value. "
            "That usually means your browser's password manager filled those boxes in. "
            "Reload the page and enter each key again.")

    stored_login = _get(current or {}, ("web", "auth", "password"))
    if isinstance(stored_login, str) and stored_login.startswith(("pbkdf2:", "scrypt:")):
        from werkzeug.security import check_password_hash
        for f, value in changed:
            try:
                is_login = check_password_hash(stored_login, value)
            except Exception:
                is_login = False
            if is_login:
                raise FieldError(
                    f"Nothing was saved: the {f.title} box holds your Inspectarr login password, "
                    "which usually means your browser's password manager filled it in. "
                    "Reload the page and enter the right value.")


def check_address_changes(updates: dict, current: dict = None) -> None:
    """Refuse a save that moves a service to another server but keeps its
    stored key, which would send that key to the new server. Typing the key
    again (or clearing it) in the same save is what allows the move."""
    for url_path, secret_path in SECRET_ADDRESSES.items():
        if _absent(updates, url_path) or not _absent(updates, secret_path):
            continue                              # address untouched, or key typed/cleared
        if _get(current or {}, secret_path) and _moved(_get(updates, url_path),
                                                       _get(current, url_path)):
            raise FieldError(_retype_message(secret_path))


def _join(titles: list) -> str:
    return titles[0] if len(titles) == 1 else ", ".join(titles[:-1]) + " and " + titles[-1]


def _absent(tree: dict, path: tuple) -> bool:
    node = tree
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return True
        node = node[key]
    return False


def _effective_config(current):
    """What the app makes of the stored file, or None if it cannot say."""
    if current is None:
        return None
    try:
        from core.config import _parse_config
        return _parse_config(copy.deepcopy(current))
    except Exception:
        return None          # unparseable file: write everything the form shows


_UNSET = object()


def _effective_value(cfg, f: Field):
    """The value the app is using right now for `f`'s path.

    A section the parser did not build (no `deluge:` block -> cfg.deluge is
    None) means the field is effectively empty.
    """
    node = cfg
    for key in f.path:
        if node is None:
            return {"str": "", "secret": "", "password": "", "bool": False,
                    "lines": [], "secret_lines": [], "list": []}.get(f.kind, _UNSET)
        if not hasattr(node, key):
            return _UNSET
        node = getattr(node, key)
    return node


def _same_value(value, effective) -> bool:
    if effective is _UNSET:
        return False
    if isinstance(value, bool) or isinstance(effective, bool):
        return type(value) is type(effective) and value == effective
    return value == effective


def _patterns_from_form(form, i: int) -> list:
    """The page sends a JSON list: a regular expression may hold a comma
    ("a{2,4}"), which the older comma-separated field cut in two."""
    text = form.get(f"rule_patterns_json_{i}")
    if text is None:
        parts = form.get(f"rule_patterns_{i}", "").split(",")
    else:
        try:
            parts = json.loads(text or "[]")
        except ValueError:
            parts = None
        if not isinstance(parts, list):
            raise FieldError("The file name patterns could not be read. Reload the page and try again.")
    return [str(p).strip() for p in parts if str(p).strip()]


def rules_from_form(form) -> list:
    """Rules from the dynamic rule_<field>_<index> inputs.

    Indices may be non-contiguous after the user deletes a rule in the UI
    (0, 1, 3), so every present index is collected rather than stopping at
    the first gap -- otherwise rules after a gap would be silently dropped.
    """
    indices = sorted({
        int(k.rsplit("_", 1)[1])
        for k in form.keys()
        if k.startswith("rule_name_") and k.rsplit("_", 1)[1].isdigit()
    })
    rules = []
    for i in indices:
        exts = [e.strip() for e in form.get(f"rule_extensions_{i}", "").split(",") if e.strip()]
        patterns = _patterns_from_form(form, i)
        conditions = {"match_mode": form.get(f"rule_match_mode_{i}", "any"), "bad_extensions": exts}
        if patterns:
            conditions["bad_filename_patterns"] = patterns
        size = form.get(f"rule_min_size_mb_{i}", "").strip()
        if size:
            try:
                conditions["min_file_size_mb"] = int(size)
            except ValueError:
                name = form.get(f"rule_name_{i}", "") or f"#{i + 1}"
                raise FieldError(f"Rule {name}: minimum size '{size}' is not a whole number.") from None
        rules.append({
            "name": form.get(f"rule_name_{i}", ""),
            "category": form.get(f"rule_category_{i}", ""),
            "app": form.get(f"rule_app_{i}", "sonarr"),
            "conditions": conditions,
        })
    return rules


# --- Secrets ------------------------------------------------------------------
#
# The browser only ever holds a mask. A stored secret is rendered as
# SECRET_MASK; posting the mask back means "unchanged", clearing the field
# clears the secret, typing replaces it. The same mask is used in the form,
# in the raw YAML editor and by the Test buttons, so there is one rule to
# get right. (A real password of exactly eight bullet characters cannot be
# saved through the UI; accepted.)
#
# Apprise URLs carry tokens in the URL itself, so each is shown as
# "discord://•••••••• (saved 1)" -- the scheme stays readable, the number says
# which stored URL it stands for. Reordering or deleting lines still works.

SECRET_MASK = "•" * 8
APPRISE_PATH = ("notifications", "apprise", "urls")          # old configs, before targets
TARGETS_PATH = ("notifications", "apprise", "targets")
SECRET_PATHS = tuple(f.path for f in FIELDS if f.kind in ("secret", "password"))
_SCHEME = re.compile(r"[A-Za-z][\w+.-]*")
_MASKED_URL = re.compile(
    r"^(?:[A-Za-z][\w+.-]*://)?" + re.escape(SECRET_MASK) + r" \(saved (\d+)\)$")


# Each stored key or password belongs to the server it was saved with:
# {where the address is: where its secret is}. Every service whose secret is
# sent to an address from Settings must be listed here.
SECRET_ADDRESSES = {
    ("qbittorrent", "url"): ("qbittorrent", "password"),
    ("transmission", "url"): ("transmission", "password"),
    ("deluge", "url"): ("deluge", "password"),
    ("arrs", "sonarr", "url"): ("arrs", "sonarr", "api_key"),
    ("arrs", "radarr", "url"): ("arrs", "radarr", "api_key"),
    ("arrs", "lidarr", "url"): ("arrs", "lidarr", "api_key"),
    ("prowlarr", "url"): ("prowlarr", "api_key"),
}
# The same for places to send notifications to: the fields that decide which
# server gets the secret (an email address picks the mail server).
_TARGET_ADDRESS_FIELDS = {"ntfy": ("server",), "gotify": ("server",), "email": ("address", "smtp")}


def _origin(url: str):
    """(scheme, host, port), or None for an address that is empty or that two
    URL parsers could read differently ("http://evil\\@saved" is `saved` to
    urllib and `evil` to requests). None never matches anything."""
    text = url.strip()
    if "://" not in text:
        text = "http://" + text
    if "\\" in text or "@" in text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    try:
        parts = urlsplit(text)
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:                            # bad port or bad [IPv6]
        return None
    return (parts.scheme, parts.hostname, port) if parts.hostname else None


def same_server(url, saved_url) -> bool:
    """Would a request to `url` go to the server `saved_url` names? The path
    may differ; http and https count as different (http sends the key in clear)."""
    url, saved_url = str(url or "").strip(), str(saved_url or "").strip()
    if not url or not saved_url:
        return False
    if url == saved_url:
        return True
    origin = _origin(url)
    return origin is not None and origin == _origin(saved_url)


def _moved(url, saved_url) -> bool:
    """An emptied address is not a move: nothing is sent anywhere, and filling
    it in again later counts as one."""
    return bool(str(url or "").strip()) and not same_server(url, saved_url)


def _retype_message(secret_path: tuple) -> str:
    title = next(f.title for f in FIELDS if f.path == secret_path)
    return (f"the address changed, so the saved {title} was not used. "
            "Type it in again to use it with the new address.")


def _get(tree, path: tuple):
    node = tree
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _assign(tree, path: tuple, value) -> None:
    """Set a value that already exists. Never creates keys."""
    parent = _get(tree, path[:-1]) if len(path) > 1 else tree
    if isinstance(parent, dict) and path[-1] in parent:
        parent[path[-1]] = value


def _url_list(value) -> list:
    if isinstance(value, list):
        return value
    return [value] if isinstance(value, str) and value else []


def mask_url(url: str, number: int) -> str:
    scheme = url.split("://", 1)[0] if "://" in url else ""
    prefix = f"{scheme}://" if scheme and _SCHEME.fullmatch(scheme) else ""
    return f"{prefix}{SECRET_MASK} (saved {number})"


def unmask_url(line: str, stored) -> str:
    """A masked line back to the stored URL it stands for; anything else as typed."""
    match = _MASKED_URL.match(line)
    if not match:
        return line
    stored = _url_list(stored)
    number = int(match.group(1))
    if 1 <= number <= len(stored) and isinstance(stored[number - 1], str):
        return stored[number - 1]
    raise FieldError(f"Notification URL '{line}' stands for a saved URL that no longer "
                     "exists. Paste the URL in again.")


def mask_secrets(tree) -> None:
    """Replace every stored secret in `tree` with the mask, in place.

    Works on a plain dict or a ruamel document; list items are replaced one
    by one so comments inside the list survive in the YAML view.
    """
    for path in SECRET_PATHS:
        if _get(tree, path):
            _assign(tree, path, SECRET_MASK)
    urls = _get(tree, APPRISE_PATH)
    if isinstance(urls, list):
        for i, url in enumerate(urls):
            if isinstance(url, str) and url:
                urls[i] = mask_url(url, i + 1)
    elif isinstance(urls, str) and urls:
        _assign(tree, APPRISE_PATH, mask_url(urls, 1))
    # Places to send to: each service's secret fields (tokens, passwords,
    # webhook URLs). Matched back by the place's id on save.
    from core.notify_targets import secret_keys
    for target in _get(tree, TARGETS_PATH) or []:
        fields = target.get("fields") if isinstance(target, dict) else None
        if not isinstance(fields, dict):
            continue
        for key in secret_keys(str(target.get("service") or "")):
            if fields.get(key):
                fields[key] = SECRET_MASK


def masked_copy(cfg: dict) -> dict:
    out = copy.deepcopy(cfg)
    mask_secrets(out)
    return out


def restore_secrets(tree, current: dict) -> None:
    """Undo mask_secrets on a submitted document, using the stored values.

    Used by the raw YAML editor: whatever still carries the mask is put back
    to what is stored, so editing the file never leaks or loses a secret.

    A masked key whose server address was changed is refused (FieldError):
    see SECRET_ADDRESSES.
    """
    for url_path, secret_path in SECRET_ADDRESSES.items():
        if (_get(tree, secret_path) == SECRET_MASK and _get(current, secret_path)
                and _moved(_get(tree, url_path), _get(current, url_path))):
            raise FieldError(_retype_message(secret_path))
    for path in SECRET_PATHS:
        if _get(tree, path) == SECRET_MASK:
            _assign(tree, path, _get(current, path) or "")
    urls = _get(tree, APPRISE_PATH)
    stored = _get(current, APPRISE_PATH)
    if isinstance(urls, list):
        for i, url in enumerate(urls):
            if isinstance(url, str):
                urls[i] = unmask_url(url, stored)
    elif isinstance(urls, str):
        _assign(tree, APPRISE_PATH, unmask_url(urls, stored))
    restore_target_secrets(_get(tree, TARGETS_PATH), _get(current, TARGETS_PATH))


def restore_target_secrets(targets, stored_targets) -> None:
    """A masked field of a place to send to gets its stored value back, found
    by the place's id and service. A mask with nothing behind it (the id was
    changed, or the service) is refused rather than saved as bullets."""
    by_id = {}
    for t in stored_targets or []:
        if isinstance(t, dict) and t.get("id") is not None:
            by_id[str(t.get("id"))] = t
    for target in targets or []:
        fields = target.get("fields") if isinstance(target, dict) else None
        if not isinstance(fields, dict):
            continue
        for key, value in list(fields.items()):
            if value != SECRET_MASK:
                continue
            old = by_id.get(str(target.get("id")))
            old_value = ((old or {}).get("fields") or {}).get(key)
            if not old or old.get("service") != target.get("service") or not old_value:
                raise FieldError(f"Notification place {target.get('id')}: '{key}' stands for a saved "
                                 "value that no longer exists. Type it in again.")
            for name in _TARGET_ADDRESS_FIELDS.get(str(target.get("service")), ()):
                if str(fields.get(name) or "") != str(old["fields"].get(name) or ""):
                    raise FieldError(f"Notification place {target.get('id')}: '{name}' changed, so the "
                                     f"saved '{key}' was not used. Type it in again.")
            fields[key] = old_value


def resolve_secret(submitted, path: tuple, url, config_path: str) -> tuple:
    """For the Test buttons: the mask means 'use the stored value'.

    Returns (secret, None), or (None, message) when `url` is not the server
    the stored value was saved for: it is never sent anywhere else."""
    if submitted != SECRET_MASK:
        return submitted or "", None
    from core.config import load_raw_config
    raw = load_raw_config(config_path)
    stored = _get(raw, path) or ""
    url_path = next(u for u, secret in SECRET_ADDRESSES.items() if secret == path)
    if stored and not same_server(url, _get(raw, url_path)):
        message = _retype_message(path)
        return None, message[0].upper() + message[1:]
    return stored, None
