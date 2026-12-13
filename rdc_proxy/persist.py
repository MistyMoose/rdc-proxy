"""Keep the last reported values across restarts.

The RDC reports a value only when it changes and does not repeat it on
reconnect, so after a restart a steady reading (utility voltage, most
obviously) would stay unknown until it next moved — possibly for hours.
With `persist_values` on (the default), the last reported values are saved
to <config_dir>/last-values.json and restored at startup, flagged as
restored until the RDC reports them again.
"""

import json
import os
import threading
import time


# Bumped whenever a field changes meaning, so values saved under the old
# meaning are not restored (2: 0x05E2/0x05F6 run-hour counters un-swapped).
VALUES_SCHEMA = 2


def values_path(cfg):
    return os.path.join(cfg.get("config_dir", "/etc/rdc-proxy"), "last-values.json")


def load_values(cfg, state):
    path = values_path(cfg)
    try:
        with open(path) as f:
            data = json.load(f)
        if data.get("schema") != VALUES_SCHEMA:
            print(f"[persist] ignoring {path}: saved by an older version", flush=True)
            return 0
        n = state.restore_values(data.get("values", {}))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, AttributeError) as e:
        print(f"[persist] could not read {path}: {e}", flush=True)
        return 0
    print(f"[persist] restored {n} last-reported values from {path}", flush=True)
    return n


def save_values(cfg, state):
    path = values_path(cfg)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"schema": VALUES_SCHEMA, "saved_at": time.time(), "values": state.export_values()}, f)
    os.replace(tmp, path)


def _loop(cfg, state, interval):
    saved_for = None
    while True:
        time.sleep(interval)
        if state.last_update == saved_for:
            continue
        try:
            saved_for = state.last_update
            save_values(cfg, state)
        except OSError as e:
            print(f"[persist] save failed: {e}", flush=True)


def start_value_persistence(cfg, state):
    if not cfg.get("persist_values", True):
        return False
    load_values(cfg, state)
    interval = float(cfg.get("persist_interval_s", 30))
    threading.Thread(target=_loop, args=(cfg, state, interval), daemon=True).start()
    return True


# ── Controller event history ───────────────────────────────────────────────

EVENT_HEADER = "received,controller_time,code,label\n"


def events_path(cfg):
    return os.path.join(cfg.get("config_dir", "/etc/rdc-proxy"), "events.csv")


def start_event_log(cfg, state):
    """Append every controller event to <config_dir>/events.csv: a local run
    history that does not depend on the cloud. The controller re-sends its
    whole history at each connection, so events already in the file (same
    controller time and code) are skipped."""
    if not cfg.get("event_log", True):
        return False
    path = events_path(cfg)
    lock = threading.Lock()
    seen = set()
    try:
        with open(path) as f:
            for line in f.readlines()[1:]:
                parts = line.rstrip("\n").split(",")
                if len(parts) >= 3 and parts[1]:
                    seen.add((parts[1], parts[2]))
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[persist] could not read {path}: {e}", flush=True)

    def write(received_ts, code, label, controller_time):
        from datetime import datetime
        key = (controller_time, str(code))
        with lock:
            if controller_time and key in seen:
                return False
            line = "{},{},{},{}\n".format(
                datetime.fromtimestamp(received_ts).isoformat(timespec="seconds"),
                controller_time, code, label.replace(",", " "))
            try:
                new = not os.path.exists(path) or os.path.getsize(path) == 0
                with open(path, "a") as f:
                    if new:
                        f.write(EVENT_HEADER)
                    f.write(line)
            except OSError as e:
                print(f"[persist] event log write failed: {e}", flush=True)
            if controller_time:
                seen.add(key)
            return True

    state.set_event_sink(write)
    return True
