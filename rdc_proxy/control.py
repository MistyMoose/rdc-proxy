"""Send settings to the generator, the way the Kohler cloud does.

Recorded on 2026-12-19 (see cloudlog): when a setting is changed in the Kohler
app, the cloud sends the controller one short message per setting:

    [len u32][0x00FE u16][2 u16][1 u32][param u16][vlen u32][value]

The controller applies it, reports the new value on its normal channel and
(for most settings) logs event 134 "Settings changed". Nothing in the message
is tied to the session, so the proxy can send the same thing.

Only settings whose messages were recorded are offered, and only with values
that were seen to work. Engine start/stop is deliberately absent: what the
cloud sends for those has not been observed.

Off unless `"controls": true` is in the config; the web layer also requires
the dashboard login to be on.
"""

import asyncio
import collections
import struct
import threading
import time
from datetime import datetime, timedelta

from rdc_proxy.config import CFG
from rdc_proxy.state import STATE

SET_MARKER = 0x00FE
_EPOCH = datetime(1, 1, 1)

# name: (param id, state field, value bytes, allowed values or None)
SETTINGS = {
    "exercise_type":     (0x0E12, "exerciseMode",        4, {0, 1, 2, 3, 4}),
    "exercise_interval": (0x0E10, "exerciseInterval",    4, {5, 6, 7}),
    "exercise_duration": (0x0E11, "exerciseDurationMin", 4, {15, 20}),
    "next_exercise":     (0x0E14, "nextExerciseTime",    8, None),
    "clock":             (0x05DC, "timestamp",           8, None),
}
EXERCISE_TYPES = {0: "None (no scheduled exercise)", 1: "Unloaded, full speed", 2: "Unloaded cycle",
                  3: "Loaded, full speed", 4: "Eco"}
EXERCISE_INTERVALS = {5: "Weekly", 6: "Every two weeks", 7: "Monthly"}

_session = {"writer": None, "loop": None, "since": 0.0}
SETTLE_S = 120               # a controller that has just connected is busy sending its history
_lock = threading.Lock()
LOG = collections.deque(maxlen=30)        # newest last
clock_sync = {"last_check": None, "last_sync": None, "last_result": ""}


class ControlError(Exception):
    pass


def build_set_message(param, value):
    return struct.pack("<IHHI", 18 + len(value), SET_MARKER, 2, 1) + struct.pack("<HI", param, len(value)) + value


def to_ticks(dt):
    """Naive wall-clock datetime -> .NET ticks (100 ns since 0001-01-01)."""
    return (dt - _EPOCH) // timedelta(microseconds=1) * 10


def from_ticks(ticks):
    return _EPOCH + timedelta(microseconds=int(ticks) // 10)


def controller_now():
    """Current wall-clock time where the controller is, or None when
    `controller_timezone` is not set (the host clock is usually UTC, which
    would set the controller wrong)."""
    tzname = CFG.get("controller_timezone")
    if not tzname:
        return None
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tzname)).replace(tzinfo=None)
    except Exception:
        return None


def clock_drift_s():
    """Controller clock minus real time, in seconds (positive = fast)."""
    now = controller_now()
    ticks = STATE.values.get("timestamp")
    rx = STATE.value_timestamps.get("timestamp")
    if now is None or not ticks or not rx:
        return None
    try:
        reported = from_ticks(ticks) + timedelta(seconds=time.time() - rx)
    except (OverflowError, ValueError):
        return None
    return round((reported - now).total_seconds(), 1)


def attach(writer):
    _session["writer"] = writer
    _session["since"] = time.time()
    try:
        _session["loop"] = asyncio.get_running_loop()
    except RuntimeError:
        _session["loop"] = None


def detach(writer):
    if _session["writer"] is writer:
        _session["writer"] = None


def connected():
    return _session["writer"] is not None


def _write(message):
    writer, loop = _session["writer"], _session["loop"]
    if writer is None:
        raise ControlError("The generator is not connected.")
    from rdc_proxy import cloudlog
    cloudlog.record("proxy->rdc", message)
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(writer.write, message)
    else:
        writer.write(message)


LATE_CONFIRM_S = 90          # keep watching this long after the request has returned


def _matches(field, want, started):
    """Has the controller reported `want` for `field` since `started`?"""
    if STATE.value_timestamps.get(field, 0) < started:
        return False
    got = STATE.values.get(field)
    if field == "timestamp":
        # The clock keeps running, so compare what it reads now with real time
        # now, not with the instant that was sent.
        drift = clock_drift_s()
        return drift is not None and abs(drift) <= 3
    return got == want


def _confirmed(field, want, started, timeout):
    deadline = time.time() + timeout
    while True:
        if _matches(field, want, started):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.1)


CLOCK_RETRY_AFTER_S = 20     # a clock set that landed late leaves the clock behind; set it once more


def _watch_late(entry, field, want, started):
    """Some reports arrive well after the request has returned. Seen on
    2026-12-19: a controller that had just reconnected applied a clock set
    about 9 s after it was sent, which left its clock 9 s slow. Keep
    watching, update the log entry, and for the clock send once more if it
    is still off."""
    if field == "timestamp" and not _confirmed(field, want, started, CLOCK_RETRY_AFTER_S):
        drift, now = clock_drift_s(), controller_now()
        if drift is not None and now is not None and connected():
            entry["result"] = f"the controller applied it late (clock still {drift:+.0f} s off); set again"
            print(f"[control] {entry['source']}: clock still {drift:+.1f} s off after {CLOCK_RETRY_AFTER_S} s; setting again", flush=True)
            try:
                send("clock", now, source=entry["source"])
            except ControlError as e:
                entry["result"] += f" ({e})"
            return
    if _confirmed(field, want, started, LATE_CONFIRM_S):
        entry["ok"] = True
        entry["result"] = f"confirmed by the controller after {round(time.time() - started)} s"
    else:
        entry["result"] = f"sent, but the controller did not report the new value within {LATE_CONFIRM_S} s"
    print(f"[control] {entry['source']}: {entry['setting']} = {entry['value']} -> {entry['result']}", flush=True)


def send(setting, value, source="dashboard", timeout=6.0):
    """Send one setting and wait for the controller to report it back.
    Returns a dict describing what happened; raises ControlError when the
    request is not one we are prepared to send."""
    if setting not in SETTINGS:
        raise ControlError(f"Unknown setting {setting!r}.")
    param, field, vlen, allowed = SETTINGS[setting]
    if vlen == 4:
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ControlError("Value must be a whole number.")
        if value not in allowed:
            raise ControlError(f"{value} is not a value the Kohler app has been seen to send for this setting.")
        raw, shown = struct.pack("<I", value), str(value)
    else:
        if not isinstance(value, datetime):
            raise ControlError("Value must be a date and time.")
        if not datetime(2020, 1, 1) <= value <= datetime(2100, 1, 1):
            raise ControlError("That date is out of range.")
        if setting == "next_exercise":
            now = controller_now() or datetime.now()
            if value <= now:
                raise ControlError("The next exercise must be in the future.")
            value = value.replace(second=0, microsecond=0)
        ticks = to_ticks(value)
        raw, shown, value = struct.pack("<q", ticks), value.isoformat(sep=" ", timespec="seconds"), ticks

    with _lock:
        started = time.time()
        entry = {"time": started, "setting": setting, "value": shown, "source": source, "result": "sent"}
        try:
            _write(build_set_message(param, raw))
        except ControlError as e:
            entry["result"] = "not sent: " + str(e)
            LOG.append(entry)
            raise
        ok = _confirmed(field, value, started, timeout)
        entry["ok"] = ok
        entry["result"] = "confirmed by the controller" if ok else "sent; waiting for the controller to confirm"
        LOG.append(entry)
        print(f"[control] {source}: {setting} = {shown} -> {entry['result']}", flush=True)
        if not ok:
            threading.Thread(target=_watch_late, args=(entry, field, value, started), daemon=True).start()
        return {**entry, "pending": not ok}


def sync_clock(source="dashboard"):
    now = controller_now()
    if now is None:
        raise ControlError('Set "controller_timezone" (for example America/New_York) before syncing the clock.')
    before = clock_drift_s()
    out = send("clock", now, source=source)
    out["drift_before_s"] = before
    clock_sync["last_sync"] = time.time()
    clock_sync["last_result"] = f"clock set (it was {before:+.1f} s off)" if before is not None else "clock set"
    return out


async def clock_sync_task(poll_s=60, min_drift_s=2.0):
    """Keep the controller clock right: every `clock_sync_hours`, set it if
    it has drifted by `min_drift_s` or more. Off when the setting is 0, when
    controls are off, or while no generator is connected."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(poll_s)
        try:
            hours = float(CFG.get("clock_sync_hours") or 0)
            if hours <= 0 or not CFG.get("controls") or not connected():
                continue
            if time.time() - _session["since"] < SETTLE_S:
                continue                      # just connected: let it settle first
            last = clock_sync["last_check"]
            if last is not None and time.time() - last < hours * 3600:
                continue
            drift = clock_drift_s()
            if drift is None:
                continue                      # no timezone or no clock reading yet
            clock_sync["last_check"] = time.time()
            if abs(drift) < min_drift_s:
                clock_sync["last_result"] = f"checked, {drift:+.1f} s: no change needed"
                continue
            await loop.run_in_executor(None, sync_clock, "auto")
        except ControlError as e:
            clock_sync["last_result"] = str(e)
        except Exception as e:
            print(f"[control] clock sync error: {e}", flush=True)
