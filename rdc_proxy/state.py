"""Mutable global state for rdc-proxy.

Holds the in-memory GeneratorState plus the handshake bytes captured from a
real cloud session. Centralizing these makes the rest of the codebase a one-way
dependency graph (config -> wire -> state -> {proxy, dashboard}).
"""

import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from rdc_proxy.config import CFG
from rdc_proxy.wire import (
    ACTIVE_CONDITIONS_PARAM, EVENT_HISTORY_MIN, EVENT_PARAM, EXERCISE_START_EVENTS,
    GENSET_EXERCISE_STATES, GENSET_STATE_OFF, GENSET_STATE_STANDBY, PARAM_MAP,
    StreamParser, decode_value, describe_raw, event_label, genset_state_label,
    parse_event_records,
)


# Readings kept as short in-memory series for the dashboard's trend lines.
TREND_FIELDS = (
    "engineSpeedRpm", "generatorVoltageV", "engineFrequencyHz", "engineHeadTempF",
    "lubeOilTempC", "utilityVoltageV", "batteryVoltageV", "generatorLoadW",
)
TREND_POINTS = 2400

# atsPosition (0x0960) and atsSourcesAvailable (0x0961, a bit mask).
ATS_ON_UTILITY = 1
ATS_ON_GENERATOR = 2
SOURCE_UTILITY = 1
SOURCE_GENERATOR = 2


def _ticks_to_naive(ticks):
    """.NET ticks -> naive datetime (the controller's wall clock), or None."""
    if not ticks:
        return None
    try:
        return datetime(1, 1, 1) + timedelta(microseconds=int(ticks) // 10)
    except (OverflowError, ValueError):
        return None


def _fmt_age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    if seconds < 172800:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"


class GeneratorState:
    """Thread-safe container for decoded telemetry, proxy state, and side channels."""

    def __init__(self):
        self.lock = threading.Lock()
        self.values = {}
        # Per-field "last refreshed" timestamps. Used by snapshot() to prune
        # stale fields before handing them to the dashboard, so one silent
        # field (e.g. oil temp) shows "No Data" while the rest keep updating.
        self.value_timestamps = {}
        self.last_update = 0.0
        self.proxy_mode = "startup"
        self.cloud_ip = None
        self.cloud_connected = False
        self._rdc_connected = False
        self.rdc_connected_since = None
        self.internet_up = False
        self.internet_stable_since = None
        self.cloud_return_requested = False   # dashboard asked to end the local session
        self.local_since = None               # when the current local session began
        self.force_cloud_until = 0            # next connection goes to the cloud if before this time
        # Latest result of a cloud-reachability probe (TCP connect to cloud:5253).
        # Distinct from cloud_connected — "reachable" means probe succeeded,
        # "connected" means we have a live relay session right now.
        self.cloud_reachable_ip = None
        self.cloud_last_checked_ts = 0.0
        self.gen_started_at = None
        self.oil_check_runtime_start = 0.0
        self.oil_check_warned = False
        self._events = deque(maxlen=50)
        self._side_channels = {}
        self._update_listeners = []
        # Parameters the RDC sends that PARAM_MAP has no entry for, keyed by
        # param id. Kept so new mappings can be worked out from live traffic.
        self._unmapped = {}
        # Optional callable(ts, param_id, name, vlen, value, hex) invoked on
        # every value change, mapped or not (see paramlog).
        self._change_sink = None
        # When any data last arrived from the RDC (mapped or not): the link's
        # liveness signal. The RDC reports a value only when it changes, so a
        # steady reading can go unreported for hours while the link is fine.
        self.last_rx = 0.0
        # Fields whose value was restored from disk and not yet reported in
        # this run (see persist.py).
        self._restored = set()
        # Fields reported during the current RDC connection. The controller
        # sends its current values, changed or not, when it connects, so
        # anything older than the connection is not used to decide the power
        # source or the generator state.
        self._reported = set()
        # Optional callable(received_ts, code, label, controller_time_iso) per
        # controller event (see persist.start_event_log).
        self._event_sink = None
        self._stream = StreamParser()
        # Recent values of the readings the dashboard draws as trend lines.
        self._trends = {f: deque(maxlen=TREND_POINTS) for f in TREND_FIELDS}

    @property
    def rdc_connected(self):
        return self._rdc_connected

    @rdc_connected.setter
    def rdc_connected(self, value):
        value = bool(value)
        if value and not self._rdc_connected:
            self.rdc_connected_since = time.time()
            self._reported.clear()
            self._stream.reset()          # a new connection starts on a frame boundary
        elif not value:
            self.rdc_connected_since = None
        self._rdc_connected = value

    def add_update_listener(self, fn):
        with self.lock:
            self._update_listeners.append(fn)

    def set_cloud_check_result(self, ip_or_none):
        with self.lock:
            self.cloud_reachable_ip = ip_or_none
            self.cloud_last_checked_ts = time.time()

    def update(self, name, value):
        with self.lock:
            old = self.values.get(name)
            prev_engine_mode = self._display_mode()
            now = time.time()
            self.values[name] = value
            self.value_timestamps[name] = now
            self._restored.discard(name)
            if self._rdc_connected:
                self._reported.add(name)
            trend = self._trends.get(name)
            if trend is not None and isinstance(value, (int, float)):
                trend.append((round(now, 1), value))
            self.last_update = now

            if name == "utilityVoltageV" and value < 10 and old and old > 100:
                self.gen_started_at = datetime.now()
                self._events.appendleft({
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "msg": "Utility power lost — generator engaging",
                })

            if name == "utilityVoltageV" and value > 100 and old is not None and old < 10:
                if self.gen_started_at:
                    dur = datetime.now() - self.gen_started_at
                    self._events.appendleft({
                        "ts": datetime.now().strftime("%H:%M:%S"),
                        "msg": f"Utility restored (generator ran {dur})",
                    })
                self.gen_started_at = None

            new_engine_mode = self._display_mode()
            if new_engine_mode != prev_engine_mode and "exercise" in (prev_engine_mode, new_engine_mode):
                self._events.appendleft({
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "msg": f"Engine state: {prev_engine_mode} → {new_engine_mode}",
                })
            listeners = list(self._update_listeners)

        for fn in listeners:
            try:
                fn(name, value, now)
            except Exception as e:
                print(f"[state] update listener failed: {e}", flush=True)

    def set_change_sink(self, fn):
        self._change_sink = fn

    def _emit_change(self, ts, rid, name, vlen, value, hexv):
        sink = self._change_sink
        if sink is None:
            return
        try:
            sink(ts, rid, name, vlen, value, hexv)
        except Exception as e:
            print(f"[state] change sink failed: {e}", flush=True)

    def ingest_buffer(self, buf):
        """Feed bytes from the RDC. Frames may span calls; they are reassembled."""
        if not buf:
            return
        now = time.time()
        self.last_rx = now
        for rid, vlen, val in self._stream.feed(buf, now):
            if rid == EVENT_PARAM and self._ingest_events(rid, vlen, val):
                continue
            if rid == ACTIVE_CONDITIONS_PARAM and self._ingest_active_conditions(rid, vlen, val):
                continue
            meta = PARAM_MAP.get(rid)
            if meta is None:
                self._note_unmapped(rid, vlen, val)
                continue
            name, transform, _units = meta
            decoded = decode_value(val, vlen, transform)
            if decoded is None:
                # Mapped id, but a value shape the decoder can't read.
                self._note_unmapped(rid, vlen, val, name=name)
                continue
            if name == "engineHeadTempF" and not (0 <= decoded <= 600):
                continue                  # -20 idle sentinel, ~1020 bogus sample at start
            changed = self._change_sink is not None and self.values.get(name) != decoded
            self.update(name, decoded)
            if name == "generatorStatusCode":
                self.update("gensetState", genset_state_label(decoded))
            if changed:
                self._emit_change(time.time(), rid, name, vlen, decoded, val.hex())

    def set_event_sink(self, fn):
        self._event_sink = fn

    def _send_event(self, received, code, label, when):
        """Hand one event to the history sink. True if it was new there."""
        sink = self._event_sink
        if sink is None or when is None:
            return True                   # undated: shown live, never written to the history
        try:
            return sink(received, code, label, when.isoformat(sep=" ") if when else "") is not False
        except Exception as e:
            print(f"[state] event sink failed: {e}", flush=True)
            return True

    def _import_event_history(self, records):
        """The controller's whole event history, sent at session start."""
        now = time.time()
        new = 0
        # Entries with no timestamp are the controller's empty/undated slots:
        # they cannot be dated or de-duplicated, so they are not history.
        undated = sum(1 for r in records if not r[1])
        records = [r for r in records if r[1]]
        for code, ticks, subtype, param in sorted(records, key=lambda r: r[1]):
            if self._send_event(now, code, event_label(code, subtype, param), _ticks_to_naive(ticks)):
                new += 1
        newest = max((r for r in records if r[1]), key=lambda r: r[1], default=None)
        if newest and newest[1] > (self.values.get("lastEventTime") or 0):
            self.update("lastEventCode", newest[0])
            self.update("lastEvent", event_label(newest[0], newest[2], newest[3]))
            self.update("lastEventTime", newest[1])
        with self.lock:
            self._events.appendleft({
                "ts": datetime.now().strftime("%H:%M:%S"),
                "msg": f"Controller event history received: {len(records)} entries ({new} new)",
            })
        print(f"[events] history received: {len(records)} dated entries, {new} new"
              + (f" ({undated} undated skipped)" if undated else ""), flush=True)

    def _ingest_events(self, rid, vlen, val):
        """Controller event record(s): what just happened, with its own time."""
        records = parse_event_records(val)
        if not records:
            return False
        now = time.time()
        if len(records) > EVENT_HISTORY_MIN:
            self._import_event_history(records)
            self._emit_change(now, rid, "controllerEventHistory", vlen, len(records), "")
            return True
        for code, ticks, subtype, param in records:
            label = event_label(code, subtype, param)
            when = _ticks_to_naive(ticks)
            if not self._send_event(now, code, label, when):
                continue                  # already recorded (re-sent on reconnect)
            with self.lock:
                self._events.appendleft({
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "msg": f"Controller: {label} (code {code}"
                           + (f", controller time {when:%H:%M:%S})" if when else ")"),
                })
            self.update("lastEventCode", code)
            self.update("lastEvent", label)
            if ticks:
                self.update("lastEventTime", ticks)
        self._emit_change(now, rid, "controllerEvent", vlen,
                          ",".join(str(r[0]) for r in records), val.hex())
        return True

    def _ingest_active_conditions(self, rid, vlen, val):
        """Codes of the conditions the controller currently lists as active."""
        records = parse_event_records(val)
        if not records and val != b"\x00\x00\x00\x00":
            return False
        if len(records) > EVENT_HISTORY_MIN and sum(1 for r in records if r[1]) > len(records) // 2:
            self._import_event_history(records)       # the history can arrive under this id
            self._emit_change(time.time(), rid, "controllerEventHistory", vlen, len(records), "")
            return True
        codes = ",".join(str(c) for c in sorted(r[0] for r in records)) or "none"
        self.update("activeConditionCodes", codes)
        self._emit_change(time.time(), rid, "activeConditions", vlen, codes, val.hex())
        return True

    _UNMAPPED_MAX = 2000
    _UNMAPPED_HISTORY = 20

    def _note_unmapped(self, rid, vlen, val, name=None):
        now = time.time()
        hexv = val.hex()
        first = False
        changed = False
        with self.lock:
            e = self._unmapped.get(rid)
            if e is None:
                if len(self._unmapped) >= self._UNMAPPED_MAX:
                    return
                first = True
                e = self._unmapped[rid] = {
                    "first_seen": now, "count": 0, "changes": 0,
                    "hex": None, "history": deque(maxlen=self._UNMAPPED_HISTORY),
                }
                if name:
                    e["mapped_name"] = name
            e["count"] += 1
            e["last_seen"] = now
            if hexv != e["hex"]:
                if e["hex"] is not None:
                    e["changes"] += 1
                changed = True
                e["hex"] = hexv
                e["vlen"] = vlen
                e["last_changed"] = now
                d = describe_raw(val, vlen)
                e["history"].append([round(now, 1), d.get("int", d.get("text", hexv))])
        if changed:
            d = describe_raw(val, vlen)
            self._emit_change(now, rid, name, vlen, d.get("int", d.get("text", hexv)), hexv)
        if first:
            d = describe_raw(val, vlen)
            shown = d.get("int", d.get("text", hexv))
            print(f"[unmapped] first sighting of param 0x{rid:04X} (vlen={vlen}) value={shown}", flush=True)

    def get_unmapped(self):
        """Unmapped parameters seen so far, sorted by id, with decode guesses."""
        with self.lock:
            items = [(rid, dict(e, history=list(e["history"]))) for rid, e in self._unmapped.items()]
        out = []
        for rid, e in sorted(items):
            d = describe_raw(bytes.fromhex(e["hex"]), e["vlen"])
            row = {
                "id": f"0x{rid:04X}", "vlen": e["vlen"], "hex": e["hex"],
                "count": e["count"], "changes": e["changes"],
                "first_seen": e["first_seen"], "last_seen": e["last_seen"],
                "last_changed": e["last_changed"], "history": e["history"],
            }
            if "int" in d:
                row["int"] = d["int"]
                row["div10"] = round(d["int"] / 10.0, 2)
            if "text" in d:
                row["text"] = d["text"]
            if "mapped_name" in e:
                row["mapped_name"] = e["mapped_name"]
            out.append(row)
        return out

    def update_side_channel(self, name, data):
        with self.lock:
            self._side_channels[name] = dict(data)

    def get_side_channels(self):
        with self.lock:
            return {k: dict(v) for k, v in self._side_channels.items()}

    def _engine_rpm(self, now, this_connection=False):
        """(rpm, age_s, running): last reported engine speed; with
        this_connection, only if reported during the current connection.

        `running` needs a *recent* report above idle. A running engine's speed
        keeps changing, so it is re-reported every few seconds; an old
        reading above idle means we missed the stop (e.g. across a restart),
        not that the engine is still turning.
        """
        rpm = self._current("engineSpeedRpm") if this_connection else self.values.get("engineSpeedRpm")
        ts = self.value_timestamps.get("engineSpeedRpm")
        if rpm is None or ts is None:
            return None, None, False
        age = now - ts
        return rpm, age, bool(rpm > 100 and age <= CFG.get("engine_fresh_s", 60))

    def _display_mode(self):
        """Internal mode for per-mode thresholds/visibility. Always one of
        standby/exercise/running (standby when unsure) — what is *shown* as
        the generator state comes from _generator_state, which can say
        "unknown"."""
        _rpm, _age, running = self._engine_rpm(time.time())
        util_v = self.values.get("utilityVoltageV", 0) or 0
        if running and util_v < 10:
            return "running"
        if running:
            return "exercise"
        return "standby"

    def _link_problem(self, now):
        """Reason the RDC link can't be trusted right now, or None."""
        if not self.rdc_connected:
            return "generator controller not connected"
        if self.last_rx <= 0 or (now - self.last_rx) > CFG.get("power_source_max_age_s", 120):
            return "no data from the controller recently"
        return None

    def _current(self, name):
        """Last reported value, or None if the RDC has not reported it during
        this connection."""
        return self.values.get(name) if name in self._reported else None

    def _ats_position(self, now):
        """Last reported transfer-switch position, or None when it is unknown
        or contradicted by something reported after it (a transfer we never
        heard about, e.g. across a restart)."""
        pos = self._current("atsPosition")
        if pos not in (ATS_ON_UTILITY, ATS_ON_GENERATOR):
            return None
        pos_ts = self.value_timestamps.get("atsPosition", 0)
        util_v = self._current("utilityVoltageV")
        util_ts = self.value_timestamps.get("utilityVoltageV", 0)
        rpm = self._current("engineSpeedRpm")
        rpm_ts = self.value_timestamps.get("engineSpeedRpm", 0)
        if pos == ATS_ON_UTILITY and util_v is not None and util_v < 10 and util_ts > pos_ts:
            return None      # utility went away after the switch last reported "utility"
        if pos == ATS_ON_GENERATOR and rpm is not None and rpm <= 100 and rpm_ts > pos_ts:
            return None      # engine stopped after the switch last reported "generator"
        return pos

    def _generator_state(self, now):
        """(state, reason): standby / exercise / running / off / unknown.

        Never a default. "standby" is only reported once the link has been
        live for standby_settle_s with no engine activity: the RDC reports
        changes, so a running engine shows up within seconds.
        """
        problem = self._link_problem(now)
        if problem:
            return "unknown", problem
        rpm, age, running = self._engine_rpm(now, this_connection=True)
        util_v = self._current("utilityVoltageV")
        pos = self._ats_position(now)
        sources = self._current("atsSourcesAvailable")
        code = self._current("generatorStatusCode")
        code_current = code is not None and (
            rpm is None or rpm <= 100
            or self.value_timestamps.get("generatorStatusCode", 0) >= self.value_timestamps.get("engineSpeedRpm", 0))
        if running:
            active = {c for c in str(self._current("activeConditionCodes") or "").split(",") if c.isdigit()}
            exercising = bool(active & {str(c) for c in EXERCISE_START_EVENTS}) or code in GENSET_EXERCISE_STATES
            if pos == ATS_ON_GENERATOR:
                if exercising:
                    return "exercise", f"loaded exercise: engine at {rpm} RPM, transfer switch on generator"
                return "running", f"engine at {rpm} RPM, transfer switch on generator"
            if pos == ATS_ON_UTILITY:
                return "exercise", f"engine at {rpm} RPM, transfer switch on utility"
            if code in GENSET_EXERCISE_STATES:
                return "exercise", f"controller reports {genset_state_label(code).lower()}, engine at {rpm} RPM"
            if util_v is None:
                return "unknown", f"engine running at {rpm} RPM, utility voltage not reported yet"
            if util_v < 10:
                return "running", f"engine at {rpm} RPM, utility absent"
            if util_v > 100:
                return "exercise", f"engine at {rpm} RPM, utility present ({util_v} V)"
            return "unknown", f"engine at {rpm} RPM, utility voltage low ({util_v} V)"
        if code_current and code in (GENSET_STATE_STANDBY, GENSET_STATE_OFF):
            # The controller's own state: last reported and (it only reports
            # changes) still current.
            note = _fmt_age(now - self.value_timestamps.get("generatorStatusCode", now))
            if code == GENSET_STATE_OFF:
                return "off", f"controller reports Off (last reported {note} ago)"
            return "standby", f"controller reports Standby (last reported {note} ago)"
        if sources is not None and not (sources & SOURCE_GENERATOR) and (
                rpm is None or rpm <= 100
                or self.value_timestamps.get("atsSourcesAvailable", 0) >= self.value_timestamps.get("engineSpeedRpm", 0)):
            # The controller's own word that the generator is not a live
            # source: last reported and (it only reports changes) still
            # current. A start shows up as engine speed first, handled above.
            note = _fmt_age(now - self.value_timestamps.get("atsSourcesAvailable", now))
            return "standby", f"controller reports no generator output (last reported {note} ago)"
        if rpm is not None and rpm > 100:
            # Reported above idle during this connection, then went quiet
            # without a stop being reported.
            return "unknown", f"last engine speed report ({rpm} RPM) is {_fmt_age(age)} old"
        live_for = now - (self.rdc_connected_since or now)
        settle = CFG.get("standby_settle_s", 60)
        if live_for < settle:
            return "unknown", "just connected, watching for engine activity"
        return "standby", f"no engine activity in {_fmt_age(live_for)} of live data"

    def get_generator_state(self):
        with self.lock:
            return self._generator_state(time.time())

    def _power_source(self, now):
        """(source, reason): what is feeding the house.

        The RDC reports a value only when it changes, so the last reported
        utility voltage stays valid for as long as the link is alive, however
        old it is. A value from before this connection does not count: the
        RDC sends its current ones when it connects. What makes the answer
        "unknown" is a dead link (no connection, or nothing at all received
        for power_source_max_age_s), or not having been told the utility
        voltage on this connection. Never a default.

        The transfer switch's own position is used when it has been reported
        and nothing newer contradicts it; utility voltage and engine speed
        are the fallback.
        """
        problem = self._link_problem(now)
        if problem:
            return "unknown", problem
        pos = self._ats_position(now)
        if pos is not None:
            note = "last reported " + _fmt_age(now - self.value_timestamps.get("atsPosition", now)) + " ago"
            if pos == ATS_ON_GENERATOR:
                return "generator", f"transfer switch on generator ({note})"
            return "utility", f"transfer switch on utility ({note})"
        util_v = self._current("utilityVoltageV")
        if util_v is None:
            return "unknown", "utility voltage not reported yet"
        age = _fmt_age(now - self.value_timestamps.get("utilityVoltageV", now))
        note = f"last reported {age} ago"
        _rpm, _age, running = self._engine_rpm(now, this_connection=True)
        if util_v > 100:
            return "utility", f"utility at {util_v} V ({note})"
        if util_v < 10 and running:
            return "generator", f"utility absent, engine running ({note})"
        if util_v < 10:
            return "unknown", f"utility absent, engine not reported running ({note})"
        return "unknown", f"utility voltage low: {util_v} V ({note})"

    def get_power_source(self):
        """(source, reason, utility_age_s) — see _power_source."""
        with self.lock:
            now = time.time()
            source, reason = self._power_source(now)
            util_ts = self.value_timestamps.get("utilityVoltageV")
            return source, reason, (round(now - util_ts, 1) if util_ts else None)

    # ── Last-value persistence (see persist.py) ──────────────────────────

    def reported_fields(self):
        """Names of all fields with a last reported value."""
        with self.lock:
            return set(self.values)

    def export_values(self):
        """{field: [value, timestamp]} for everything reported so far."""
        with self.lock:
            return {k: [v, self.value_timestamps.get(k, 0.0)] for k, v in self.values.items()}

    def restore_values(self, saved):
        """Load values saved by a previous run. They count as last-reported
        readings, flagged as restored until the RDC reports them again."""
        n = 0
        with self.lock:
            for name, pair in saved.items():
                try:
                    value, ts = pair
                    ts = float(ts)
                except (TypeError, ValueError):
                    continue
                if name in self.values or not isinstance(value, (int, float, str)):
                    continue
                self.values[name] = value
                self.value_timestamps[name] = ts
                self._restored.add(name)
                n += 1
        return n

    def get_trends(self, window_s=3600, max_points=600):
        """{field: [[ts, value], ...]} for the last window_s seconds. Values
        are only reported on change, so each series is a step line."""
        cutoff = time.time() - window_s
        out = {}
        with self.lock:
            for field, series in self._trends.items():
                pts = [p for p in series if p[0] >= cutoff]
                if len(pts) > max_points:
                    step = len(pts) / max_points
                    pts = [pts[int(i * step)] for i in range(max_points - 1)] + [pts[-1]]
                out[field] = [list(p) for p in pts]
        return out

    def get_display_mode(self):
        with self.lock:
            return self._display_mode()

    def snapshot(self):
        with self.lock:
            mode = self._display_mode()
            now = time.time()

            # Per-field staleness pruning, mode-aware. Three-valued logic per
            # (field, mode):
            #   1. missing entry        → field is not emitted in this mode
            #                             (engine-gated); always pruned
            #   2. threshold == -1      → sticky; once we've seen a value,
            #                             never prune it in this mode
            #   3. threshold >  0       → normal: prune if age exceeds it
            # Unknown fields (no stale_thresholds entry at all) fall back to
            # the global stale_seconds integer — same as before.
            fallback = CFG.get("stale_seconds", 45)
            thresholds = CFG.get("stale_thresholds", {})

            def _threshold(field):
                per_mode = thresholds.get(field)
                if per_mode is None:
                    return fallback
                # Absence for THIS mode → always stale (engine-gated).
                return per_mode.get(mode, 0)

            def _is_fresh(field, ts):
                t = _threshold(field)
                if t == -1:
                    return True   # sticky — never stale
                if t <= 0:
                    return False  # engine-gated or invalid
                return (now - ts) <= t

            fresh_vals = {
                k: v for k, v in self.values.items()
                if (ts := self.value_timestamps.get(k)) is not None
                and _is_fresh(k, ts)
            }

            # Derived Fahrenheit temps — only emit when the Celsius source
            # is still fresh. Omitting them triggers the dashboard's
            # per-field no-data overlay.
            oil_c = fresh_vals.get("lubeOilTempC")
            ctrl_c = fresh_vals.get("controllerTempC")
            if oil_c is not None:
                fresh_vals["oilTempF"] = round(oil_c * 9 / 5 + 32, 1)
            if ctrl_c is not None:
                fresh_vals["controllerTempF"] = round(ctrl_c * 9 / 5 + 32, 1)

            vals = fresh_vals

            gen_duration = None
            if self.gen_started_at:
                gen_duration = (datetime.now() - self.gen_started_at).total_seconds()

            # Oil-check logic reads from the *last-seen* runtime (not the
            # pruned snapshot) so a stale hours reading doesn't accidentally
            # reset the oil-check warning state.
            runtime = self.values.get("totalRuntimeHours", 0) or 0
            oil_runtime_since_check = runtime - self.oil_check_runtime_start
            oil_warn = oil_runtime_since_check >= CFG.get("oil_check_runtime_hours", 24)

            stable_threshold_s = CFG.get("internet_stable_before_proxy_s", 300)
            seconds_to_stable = None
            if self.internet_stable_since is not None:
                elapsed = time.time() - self.internet_stable_since
                seconds_to_stable = max(0, int(stable_threshold_s - elapsed))

            # Per-mode visibility flags for the CURRENT mode, so the client
            # doesn't have to know all three mode sub-dicts. Fields missing
            # from the dict default to True (shown).
            visibility = CFG.get("visibility", {}).get(mode, {})

            power_source, power_source_reason = self._power_source(now)
            generator_state, generator_state_reason = self._generator_state(now)
            util_ts = self.value_timestamps.get("utilityVoltageV")

            return {
                "mode": mode,
                "generator_state": generator_state,
                "generator_state_reason": generator_state_reason,
                "power_source": power_source,
                "power_source_reason": power_source_reason,
                "utility_age_s": round(now - util_ts, 1) if util_ts else None,
                "restored_fields": sorted(self._restored),
                # Everything last reported, held (not pruned), with its age:
                # the RDC only reports changes.
                "local_since_s": round(now - self.local_since) if self.local_since else None,
                "all_values": dict(self.values),
                "ages": {k: round(now - ts, 1) for k, ts in self.value_timestamps.items()},
                "last_rx_age_s": round(now - self.last_rx, 1) if self.last_rx else None,
                "connected_for_s": round(now - self.rdc_connected_since, 1) if self.rdc_connected_since else None,
                "unmapped_count": len(self._unmapped),
                "values": vals,
                "visibility": visibility,
                "proxy_mode": self.proxy_mode,
                "cloud_ip": self.cloud_ip,
                "cloud_connected": self.cloud_connected,
                "cloud_reachable_ip": self.cloud_reachable_ip,
                "cloud_last_checked_ts": self.cloud_last_checked_ts,
                "rdc_connected": self.rdc_connected,
                "internet_up": self.internet_up,
                "internet_stable_since": self.internet_stable_since,
                "stable_threshold_s": stable_threshold_s,
                "seconds_to_stable": seconds_to_stable,
                "gen_started_at": self.gen_started_at.isoformat() if self.gen_started_at else None,
                "gen_duration_s": gen_duration,
                "oil_check_warn": oil_warn,
                "oil_runtime_since_check": round(oil_runtime_since_check, 2),
                "last_update": self.last_update,
                "events": list(self._events),
                "gauges": CFG.get("gauges", {}),
                "side_channels": {k: dict(v) for k, v in self._side_channels.items()},
            }

    def set_proxy_mode(self, new_mode):
        """Update proxy mode and log a user-facing event on transition."""
        with self.lock:
            old = self.proxy_mode
            if old == new_mode:
                return
            self.proxy_mode = new_mode
            msg_map = {
                ("startup", "proxy"):  "Proxy service started — relaying to Kohler cloud",
                ("startup", "local"):  "Proxy service started — serving locally (no cloud)",
                ("startup", "waiting"): "Proxy service started — waiting for internet",
                ("proxy",   "local"):  "Switched to LOCAL mode (cloud unreachable)",
                ("local",   "proxy"):  "Switched to PROXY mode (cloud back online)",
                ("waiting", "proxy"):  "Captured handshake — now in PROXY mode",
                ("waiting", "local"):  "Switched to LOCAL mode from WAITING",
                ("proxy",   "waiting"): "Lost cloud connection — WAITING",
                ("local",   "waiting"): "Entered WAITING mode",
            }
            msg = msg_map.get((old, new_mode), f"Proxy mode: {old} → {new_mode}")
            self._events.appendleft({
                "ts": datetime.now().strftime("%H:%M:%S"),
                "msg": msg,
            })

    def reset_oil_check(self):
        with self.lock:
            runtime = self.values.get("totalRuntimeHours", 0) or 0
            self.oil_check_runtime_start = runtime
            self._events.appendleft({
                "ts": datetime.now().strftime("%H:%M:%S"),
                "msg": "Oil check counter reset",
            })


STATE = GeneratorState()


HANDSHAKE = {"cloud_greeting": None, "rdc_response": None, "config_msg": None}


def handshake_path():
    return os.path.join(CFG.get("config_dir", "/etc/rdc-proxy"), "handshake.json")


def load_handshake():
    p = handshake_path()
    if not os.path.exists(p):
        return False
    with open(p) as f:
        data = json.load(f)
    HANDSHAKE["cloud_greeting"] = bytes.fromhex(data["cloud_greeting"]) if data.get("cloud_greeting") else None
    HANDSHAKE["rdc_response"] = bytes.fromhex(data["rdc_response"]) if data.get("rdc_response") else None
    HANDSHAKE["config_msg"] = bytes.fromhex(data["config_msg"]) if data.get("config_msg") else None
    print(f"[handshake] loaded from {p}", flush=True)
    return True


def save_handshake():
    p = handshake_path()
    data = {
        "cloud_greeting": HANDSHAKE["cloud_greeting"].hex() if HANDSHAKE["cloud_greeting"] else None,
        "rdc_response": HANDSHAKE["rdc_response"].hex() if HANDSHAKE["rdc_response"] else None,
        "config_msg": HANDSHAKE["config_msg"].hex() if HANDSHAKE["config_msg"] else None,
        "captured_at": datetime.now().isoformat(),
    }
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(data, f, indent=2)
    print(f"[handshake] saved to {p}", flush=True)


def have_handshake():
    return all(HANDSHAKE[k] is not None for k in ("cloud_greeting", "config_msg"))
