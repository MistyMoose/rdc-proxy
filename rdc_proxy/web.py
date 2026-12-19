"""Flask dashboard server."""

import hmac
import os
import secrets
import time
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit

from flask import Flask, Response, jsonify, redirect, render_template, request, send_file, session
from flask.sessions import SecureCookieSessionInterface

from rdc_proxy import __version__
from rdc_proxy.auth import MIN_PASSWORD_LEN, AuthStore, Lockout, auth_path, validate_new_credentials
from rdc_proxy.config import (
    CFG,
    STALE_THRESHOLDS_DEFAULTS,
    VISIBILITY_DEFAULTS,
    save_config,
)
from rdc_proxy import control, history
from rdc_proxy.proxy import request_cloud_return
from rdc_proxy.dashboard import get_dashboard_state, pi_health, snapshot_decoded
from rdc_proxy.cloudlog import cloud_log_path
from rdc_proxy.paramlog import param_log_path
from rdc_proxy.persist import events_path
from rdc_proxy.state import STATE

_PKG = os.path.dirname(__file__)
app = Flask(
    __name__,
    template_folder=os.path.join(_PKG, "templates"),
    static_folder=os.path.join(_PKG, "static"),
)


class _SessionInterface(SecureCookieSessionInterface):
    """Mark the session cookie Secure when the browser reached us over HTTPS
    (directly or through a reverse proxy that says so)."""

    def get_cookie_secure(self, app):
        return request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


app.session_interface = _SessionInterface()
app.config.update(
    SESSION_COOKIE_NAME="rdc_proxy_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

AUTH = None            # AuthStore, set by init_auth() when web_login is on
LOCKOUT = Lockout()
_PUBLIC_ENDPOINTS = {"static", "login", "setup"}


def init_auth():
    """Load the account store and signing key. Call after the config is loaded."""
    global AUTH
    if not CFG.get("web_login"):
        AUTH = None
        return None
    AUTH = AuthStore(auth_path(CFG.get("config_dir", "/etc/rdc-proxy")))
    app.secret_key = AUTH.secret_key
    app.permanent_session_lifetime = timedelta(days=float(CFG.get("web_session_days", 30)))
    if not AUTH.has_user():
        code = AUTH.new_setup_code()
        print(f"[auth] no dashboard account yet — open /setup and enter setup code: {code}", flush=True)
    else:
        print(f"[auth] dashboard login enabled (user: {AUTH.username})", flush=True)
    return AUTH


def _logged_in():
    return (
        AUTH is not None and AUTH.has_user()
        and session.get("u") == AUTH.username
        and hmac.compare_digest(str(session.get("v", "")), AUTH.session_tag())
    )


def _csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def _csrf_ok():
    sent = request.form.get("csrf", "")
    return bool(sent) and hmac.compare_digest(sent, str(session.get("csrf", "")))


def _safe_next(target):
    """Only ever redirect to a path on this site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


def _auth_page(page, title, status=200, **ctx):
    resp = Response(
        render_template("auth.html", page=page, title=title, csrf=_csrf_token(),
                        min_len=MIN_PASSWORD_LEN, error=ctx.pop("error", None),
                        notice=ctx.pop("notice", None), **ctx),
        status=status,
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _start_session(username):
    session.clear()
    session.permanent = True
    session["u"] = username
    session["v"] = AUTH.session_tag()
    _csrf_token()


@app.before_request
def _access_control():
    """Gate for every route: client-address allowlist, then login."""
    allowed = CFG.get("web_allowed_ips") or []
    if allowed and request.remote_addr not in allowed:
        return Response("Forbidden\n", 403, mimetype="text/plain")

    # Cross-site POSTs are refused outright (SameSite=Lax already withholds
    # the cookie; this also covers browsers that don't honour it).
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            return Response("Cross-site request refused\n", 403, mimetype="text/plain")

    if AUTH is None or request.endpoint in _PUBLIC_ENDPOINTS:
        return None
    if _logged_in():
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "login required"}), 401
    if not AUTH.has_user():
        return redirect("/setup")
    if request.method != "GET":
        return redirect("/login")
    return redirect("/login?next=" + quote(request.full_path.rstrip("?"), safe="/"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if AUTH is None:
        return redirect("/")
    if not AUTH.has_user():
        return redirect("/setup")
    nxt = _safe_next(request.values.get("next", "/"))
    if request.method == "GET":
        return redirect(nxt) if _logged_in() else _auth_page("login", "Sign in", next=nxt)

    client = request.remote_addr
    wait = LOCKOUT.locked_for(client)
    if wait:
        return _auth_page("login", "Sign in", 429, next=nxt,
                          error=f"Too many failed attempts. Try again in {wait} seconds.")
    if not _csrf_ok():
        return _auth_page("login", "Sign in", 400, next=nxt, error="Form expired. Please try again.")
    if AUTH.verify(request.form.get("username", ""), request.form.get("password", "")):
        LOCKOUT.success(client)
        _start_session(AUTH.username)
        return redirect(nxt)
    LOCKOUT.failure(client)
    print(f"[auth] failed sign-in from {client}", flush=True)
    return _auth_page("login", "Sign in", 401, next=nxt, error="Wrong username or password.")


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if AUTH is None:
        return redirect("/")
    if AUTH.has_user():
        return redirect("/login")
    if request.method == "GET":
        return _auth_page("setup", "Create dashboard account")

    client = request.remote_addr
    wait = LOCKOUT.locked_for(client)
    if wait:
        return _auth_page("setup", "Create dashboard account", 429,
                          error=f"Too many failed attempts. Try again in {wait} seconds.")
    if not _csrf_ok():
        return _auth_page("setup", "Create dashboard account", 400, error="Form expired. Please try again.")
    if not AUTH.check_setup_code(request.form.get("code", "")):
        LOCKOUT.failure(client)
        print(f"[auth] wrong setup code from {client}", flush=True)
        return _auth_page("setup", "Create dashboard account", 401, error="That setup code isn't right.")
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    problem = validate_new_credentials(username, password, request.form.get("confirm", ""))
    if problem:
        return _auth_page("setup", "Create dashboard account", 400, error=problem)
    AUTH.set_user(username, password)
    LOCKOUT.success(client)
    print(f"[auth] dashboard account created (user: {username})", flush=True)
    _start_session(username)
    return redirect("/")


@app.route("/account", methods=["GET", "POST"])
def account():
    if AUTH is None:
        return redirect("/")
    if request.method == "GET":
        return _auth_page("account", "Account", username=AUTH.username)

    client = request.remote_addr
    wait = LOCKOUT.locked_for(client)
    if wait:
        return _auth_page("account", "Account", 429, username=AUTH.username,
                          error=f"Too many failed attempts. Try again in {wait} seconds.")
    if not _csrf_ok():
        return _auth_page("account", "Account", 400, username=AUTH.username,
                          error="Form expired. Please try again.")
    if not AUTH.verify(AUTH.username, request.form.get("current", "")):
        LOCKOUT.failure(client)
        return _auth_page("account", "Account", 401, username=AUTH.username,
                          error="Current password is wrong.")
    password = request.form.get("password", "")
    problem = validate_new_credentials(AUTH.username, password, request.form.get("confirm", ""))
    if problem:
        return _auth_page("account", "Account", 400, username=AUTH.username, error=problem)
    AUTH.set_user(AUTH.username, password)
    print("[auth] dashboard password changed", flush=True)
    _start_session(AUTH.username)      # keep this browser signed in; others are signed out
    return _auth_page("account", "Account", username=AUTH.username, notice="Password changed.")


@app.route("/logout", methods=["POST"])
def logout():
    if AUTH is not None and not _csrf_ok():
        return Response("Form expired\n", 400, mimetype="text/plain")
    session.clear()
    return redirect("/login" if AUTH is not None else "/")


@app.route("/events.csv")
def events_download():
    """Download the controller event history (see persist.start_event_log)."""
    path = events_path(CFG)
    if not os.path.exists(path):
        return Response("no controller events recorded yet\n", 404, mimetype="text/plain")
    return send_file(path, mimetype="text/csv", as_attachment=True, download_name="events.csv")


@app.route("/param-log.csv")
def param_log_download():
    """Download the parameter change log (see paramlog)."""
    path = param_log_path(CFG)
    if not os.path.exists(path):
        return Response("param_log is off or nothing has been logged yet\n", 404, mimetype="text/plain")
    return send_file(path, mimetype="text/csv", as_attachment=True, download_name="param-log.csv")


@app.route("/cloud-log.csv")
def cloud_log_download():
    """Download the record of what the cloud sends the generator (see cloudlog)."""
    path = cloud_log_path(CFG)
    if not os.path.exists(path):
        return Response("cloud_log is off or nothing has been recorded yet\n", 404, mimetype="text/plain")
    return send_file(path, mimetype="text/csv", as_attachment=True, download_name="cloud-log.csv")


@app.route("/")
def index():
    # dashboard_version is baked into the served HTML. If the user's browser
    # has a stale cached copy, the dashboard version shown in the UI will
    # lag behind the /api/status version — an immediate visible tell.
    return render_template("status.html", dashboard_version=__version__, login_enabled=AUTH is not None,
                           device_name=_device_name())


def _device_name():
    """The generator's name: the same `device_name` Home Assistant shows."""
    name = (CFG.get("mqtt") or {}).get("device_name")
    return str(name).strip() if name and str(name).strip() else "Generator"


@app.route("/api/status")
def api_status():
    snap = STATE.snapshot()
    dash_current, dash_history = get_dashboard_state()
    snap["dash_current"] = dash_current
    snap["dash_history"] = dash_history
    snap["decoded"] = snapshot_decoded()
    snap["version"] = __version__
    return jsonify(snap)


@app.route("/api/events")
def api_events():
    """Recorded controller events, newest first. ?kind= ?q= ?limit= ?offset="""
    events = history.filter_events(
        history.load_events(CFG), request.args.get("kind"), request.args.get("q"))
    try:
        limit = max(1, min(500, int(request.args.get("limit", 100))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        limit, offset = 100, 0
    events.reverse()
    return jsonify({"total": len(events), "offset": offset, "events": events[offset:offset + limit]})


@app.route("/api/runs")
def api_runs():
    """Engine runs built from the event history, newest first."""
    runs = history.build_runs(history.load_events(CFG))
    runs.reverse()
    try:
        limit = max(1, min(500, int(request.args.get("limit", 100))))
    except ValueError:
        limit = 100
    return jsonify({"total": len(runs), "runs": runs[:limit]})


@app.route("/api/trends")
def api_trends():
    try:
        window = max(60, min(24 * 3600, int(request.args.get("window", 3600))))
    except ValueError:
        window = 3600
    return jsonify({"window_s": window, "now": time.time(), "series": STATE.get_trends(window)})


@app.route("/api/system")
def api_system():
    """Host health and file sizes for the System tab."""
    def size(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return None
    return jsonify({
        "host": pi_health(),
        "event_log_bytes": size(history.events_path(CFG)),
        "param_log_bytes": size(param_log_path(CFG)),
        "param_log_enabled": bool(CFG.get("param_log")),
        "cloud_log_bytes": size(cloud_log_path(CFG)),
        "cloud_log_enabled": bool(CFG.get("cloud_log", True)),
        "controller_timezone": CFG.get("controller_timezone") or "",
        "login_enabled": AUTH is not None,
        "version": __version__,
    })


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
    "clock_sync_hours",
    "controller_timezone",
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


# ── Controls: settings sent to the generator ──────────────────────────────
def _controls_state():
    """(enabled, reason shown when not)."""
    if not CFG.get("controls"):
        return False, 'Controls are off. Add "controls": true to /etc/rdc-proxy/config.json and restart the service.'
    if AUTH is None:
        return False, 'Controls need the dashboard login. Add "web_login": true to the config and restart.'
    return True, ""


def _cloud_return_in():
    """Seconds until a local session is ended automatically; None when it
    will not be (not local, set to never, or no internet)."""
    if STATE.proxy_mode != "local" or not STATE.local_since:
        return None
    after = CFG.get("cloud_return_after_s")
    if after is None:
        after = CFG.get("internet_stable_before_proxy_s", 300)
    if not after or not STATE.internet_up or not STATE.internet_stable_since:
        return None
    if not getattr(STATE, "cloud_reachable_ip", None):
        return None                           # nothing to return to yet
    return max(0, round(after - (time.time() - STATE.internet_stable_since)))


def _iso(ticks):
    try:
        return control.from_ticks(ticks).isoformat(timespec="seconds") if ticks else None
    except (OverflowError, ValueError, TypeError):
        return None


@app.route("/api/control")
def api_control():
    enabled, reason = _controls_state()
    v = STATE.values
    return jsonify({
        "enabled": enabled, "reason": reason,
        "connected": control.connected(),
        "proxy_mode": STATE.proxy_mode,
        "local_since_s": round(time.time() - STATE.local_since) if STATE.local_since else None,
        "cloud_return_in_s": _cloud_return_in(),
        "internet_up": bool(STATE.internet_up),
        "cloud_reachable": bool(getattr(STATE, "cloud_reachable_ip", None)),
        "cloud_return_auto": (CFG.get("cloud_return_after_s") is None or bool(CFG.get("cloud_return_after_s"))),
        "exercise_type": v.get("exerciseMode"),
        "exercise_interval": v.get("exerciseInterval"),
        "exercise_duration": v.get("exerciseDurationMin"),
        "next_exercise": _iso(v.get("nextExerciseTime")),
        "controller_clock": _iso(v.get("timestamp")),
        "clock_drift_s": control.clock_drift_s(),
        "controller_timezone": CFG.get("controller_timezone") or "",
        "clock_sync_hours": CFG.get("clock_sync_hours") or 0,
        "clock_sync": dict(control.clock_sync),
        "types": control.EXERCISE_TYPES, "intervals": control.EXERCISE_INTERVALS,
        "durations": sorted(control.SETTINGS["exercise_duration"][3]),
        "log": list(control.LOG)[::-1],
    })


def _control_action(fn):
    enabled, reason = _controls_state()
    if not enabled:
        return jsonify({"ok": False, "error": reason}), 403
    try:
        return jsonify(fn())
    except control.ControlError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/control/set", methods=["POST"])
def api_control_set():
    data = request.get_json(silent=True) or {}
    setting, value = data.get("setting"), data.get("value")

    def go():
        if setting == "clock":
            raise control.ControlError("Use the clock sync action.")
        val = value
        if setting == "next_exercise":
            try:
                val = datetime.fromisoformat(str(value))
            except ValueError:
                raise control.ControlError("That is not a date and time.")
        return control.send(setting, val)
    return _control_action(go)


@app.route("/api/control/clock-sync", methods=["POST"])
def api_control_clock_sync():
    return _control_action(control.sync_clock)


@app.route("/api/control/cloud-return", methods=["POST"])
def api_control_cloud_return():
    def go():
        if STATE.proxy_mode != "local" or not control.connected():
            raise control.ControlError("The generator is not being served locally right now.")
        request_cloud_return()
        return {"ok": True}
    return _control_action(go)


def run_web():
    init_auth()
    app.run(
        host=CFG.get("web_listen_addr", "0.0.0.0"),
        port=CFG.get("web_port", 80),
        threaded=True,
        use_reloader=False,
    )
