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


def values_path(cfg):
    return os.path.join(cfg.get("config_dir", "/etc/rdc-proxy"), "last-values.json")


def load_values(cfg, state):
    path = values_path(cfg)
    try:
        with open(path) as f:
            data = json.load(f)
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
        json.dump({"saved_at": time.time(), "values": state.export_values()}, f)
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
