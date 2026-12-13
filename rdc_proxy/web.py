"""Flask dashboard server."""

import hashlib
import hmac
import os
import time

from flask import Flask, Response, jsonify, render_template, request, send_file
from werkzeug.security import check_password_hash

from rdc_proxy import __version__
from rdc_proxy.config import (
    CFG,
    STALE_THRESHOLDS_DEFAULTS,
    VISIBILITY_DEFAULTS,
    save_config,
)
from rdc_proxy.dashboard import get_dashboard_state, snapshot_decoded
from rdc_proxy.paramlog import param_log_path
from rdc_proxy.state import STATE

_PKG = os.path.dirname(__file__)
app = Flask(
    __name__,
    template_folder=os.path.join(_PKG, "templates"),
    static_folder=os.path.join(_PKG, "static"),
)


# Digests of Authorization headers that already passed the (deliberately
# slow) password-hash check, so the dashboard's 2-second polling doesn't
# re-run it on every request. Keyed with the configured hash, so changing
# the password invalidates the cache.
_auth_ok = set()


@app.before_request
def _access_control():
    """Optional gate for every route: client-address allowlist, then login."""
    allowed = CFG.get("web_allowed_ips") or []
    if allowed and request.remote_addr not in allowed:
        return Response("Forbidden\n", 403, mimetype="text/plain")

    auth_cfg = CFG.get("web_auth") or {}
    user, pw_hash = auth_cfg.get("username"), auth_cfg.get("password_hash")
    if not (user and pw_hash):
        return None
    header = request.headers.get("Authorization", "")
    key = hashlib.sha256((pw_hash + "\0" + user + "\0" + header).encode()).hexdigest()
    if key in _auth_ok:
        return None
    a = request.authorization
    if (
        a is not None and a.type == "basic"
        and hmac.compare_digest((a.username or "").encode(), user.encode())
        and check_password_hash(pw_hash, a.password or "")
    ):
        if len(_auth_ok) > 32:
            _auth_ok.clear()
        _auth_ok.add(key)
        return None
    return Response(
        "Authentication required\n", 401,
        {"WWW-Authenticate": 'Basic realm="rdc-proxy"'}, mimetype="text/plain",
    )


@app.route("/param-log.csv")
def param_log_download():
    """Download the parameter change log (see paramlog)."""
    path = param_log_path(CFG)
    if not os.path.exists(path):
        return Response("param_log is off or nothing has been logged yet\n", 404, mimetype="text/plain")
    return send_file(path, mimetype="text/csv", as_attachment=True, download_name="param-log.csv")


@app.route("/")
def index():
    # dashboard_version is baked into the served HTML. If the user's browser
    # has a stale cached copy, the dashboard version shown in the UI will
    # lag behind the /api/status version — an immediate visible tell.
    return render_template("status.html", dashboard_version=__version__)


@app.route("/api/status")
def api_status():
    snap = STATE.snapshot()
    dash_current, dash_history = get_dashboard_state()
    snap["dash_current"] = dash_current
    snap["dash_history"] = dash_history
    snap["decoded"] = snapshot_decoded()
    snap["version"] = __version__
    return jsonify(snap)


@app.route("/api/unmapped")
def api_unmapped():
    """Parameters the RDC sends that the decoder has no mapping for."""
    params = STATE.get_unmapped()
    return jsonify({"count": len(params), "params": params})


@app.route("/unmapped")
def unmapped_text():
    """Same data as /api/unmapped, as a plain-text table that pastes cleanly."""
    now = time.time()
    lines = [f"{'id':<8}{'len':>4}{'int':>14}{'/10':>12}  {'text':<18}{'count':>8}{'chg':>6}{'age_s':>8}{'chg_age_s':>10}"]
    for r in STATE.get_unmapped():
        lines.append(
            f"{r['id']:<8}{r['vlen']:>4}{str(r.get('int', '')):>14}{str(r.get('div10', '')):>12}  "
            f"{r.get('text', '')[:18]:<18}{r['count']:>8}{r['changes']:>6}"
            f"{int(now - r['last_seen']):>8}{int(now - r['last_changed']):>10}"
        )
    if len(lines) == 1:
        lines.append("(no unmapped parameters seen yet)")
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


@app.route("/api/reset-oil-check", methods=["POST"])
def reset_oil():
    STATE.reset_oil_check()
    return jsonify({"ok": True})


# Top-level config keys the UI is allowed to change. Anything outside this set
# is ignored on POST so the dashboard can't rewrite ports, config_dir, etc.
_SETTABLE = {
    "internet_stable_before_proxy_s",
    "internet_check_interval_s",
    "oil_check_runtime_hours",
    "stale_seconds",
    "power_source_max_age_s",
    "rdc_ip",
    "cloud_dns",
}

# Per-gauge fields the UI can edit. `min`/`max` are the scale; `green`/`yellow`
# are [lo, hi] bands; `unit`/`label` are cosmetic.
_GAUGE_FIELDS = {"min", "max", "green", "yellow", "unit", "label"}


_MODES = {"standby", "exercise", "running"}


def _merge_field_x_mode(live, patch, *, coerce):
    """Merge {field: {mode: value}} patches into CFG's live dict. `null`
    values *delete* that mode entry — used by the Fields UI to mark a
    field as "not emitted in this mode" (engine-gated). `coerce(v)`
    normalizes user input (int/float for thresholds). Returns merged delta."""
    merged = {}
    for field, per_mode in (patch or {}).items():
        if not isinstance(per_mode, dict):
            continue
        target = live.setdefault(field, {})
        wrote = False
        for mode, val in per_mode.items():
            if mode not in _MODES:
                continue
            if val is None:
                if mode in target:
                    del target[mode]
                    wrote = True
                continue
            try:
                target[mode] = coerce(val)
                wrote = True
            except (TypeError, ValueError):
                continue
        if wrote:
            merged[field] = dict(target)
    return merged


def _merge_mode_x_field(live, patch, *, coerce):
    """Merge {mode: {field: value}} patches (visibility shape). `null`
    deletes the field from that mode's visibility map (falls back to
    default True)."""
    merged = {}
    for mode, fields in (patch or {}).items():
        if mode not in _MODES or not isinstance(fields, dict):
            continue
        target = live.setdefault(mode, {})
        wrote = False
        for field, val in fields.items():
            if val is None:
                if field in target:
                    del target[field]
                    wrote = True
                continue
            try:
                target[field] = coerce(val)
                wrote = True
            except (TypeError, ValueError):
                continue
        if wrote:
            merged[mode] = dict(target)
    return merged


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        out = {k: CFG.get(k) for k in _SETTABLE}
        out["gauges"] = {k: dict(v) for k, v in CFG.get("gauges", {}).items()}
        out["stale_thresholds"] = {
            k: dict(v) for k, v in CFG.get("stale_thresholds", {}).items()
        }
        out["visibility"] = {
            k: dict(v) for k, v in CFG.get("visibility", {}).items()
        }
        out["default_stale_thresholds"] = {
            k: dict(v) for k, v in STALE_THRESHOLDS_DEFAULTS.items()
        }
        out["default_visibility"] = {
            k: dict(v) for k, v in VISIBILITY_DEFAULTS.items()
        }
        return jsonify(out)
    data = request.get_json(silent=True) or {}
    updated = {}
    for k, v in data.items():
        if k == "gauges" and isinstance(v, dict):
            gauges = CFG.setdefault("gauges", {})
            merged = {}
            for gname, gpatch in v.items():
                if not isinstance(gpatch, dict) or gname not in gauges:
                    continue
                wrote = False
                for field, val in gpatch.items():
                    if field in _GAUGE_FIELDS:
                        gauges[gname][field] = val
                        wrote = True
                if wrote:
                    merged[gname] = dict(gauges[gname])
            if merged:
                updated["gauges"] = merged
        elif k == "stale_thresholds" and isinstance(v, dict):
            live = CFG.setdefault("stale_thresholds", {})
            # Accept -1 (sticky sentinel) or a positive second count. Anything
            # else gets clamped to >= 1 to avoid bogus zero-or-negative inputs.
            def _coerce_threshold(x):
                n = int(x)
                return -1 if n == -1 else max(1, n)
            merged = _merge_field_x_mode(live, v, coerce=_coerce_threshold)
            if merged:
                updated["stale_thresholds"] = merged
        elif k == "visibility" and isinstance(v, dict):
            live = CFG.setdefault("visibility", {})
            merged = _merge_mode_x_field(live, v, coerce=bool)
            if merged:
                updated["visibility"] = merged
        elif k in _SETTABLE:
            CFG[k] = v
            updated[k] = v
    if updated:
        save_config()
    return jsonify({"ok": True, "updated": updated})


def run_web():
    app.run(
        host=CFG.get("web_listen_addr", "0.0.0.0"),
        port=CFG.get("web_port", 80),
        threaded=True,
        use_reloader=False,
    )
