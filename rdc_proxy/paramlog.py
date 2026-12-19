"""Append-only CSV log of every parameter value change, mapped or not.

For working out new parameter mappings: record a whole engine run, then
compare each parameter's values over time with a trusted source. Off unless
`param_log` is true in the config. The file lives in the config dir and is
rotated once (to .1) when it passes `param_log_max_mb`.

Two things used to fill the file without telling anyone anything, about
three quarters of it on a generator in standby: the controller clock, which
reports every second, and readings flipping back and forth between the same
two values (battery 13.3/13.4 V). With `param_log_thin` (the default):

  * the clock is logged every CLOCK_EVERY_S, and at once if it jumps (it was
    set) or runs at the wrong rate;
  * a value that only returns to one of its last two values is logged at
    most once per FLICKER_EVERY_S. A value not seen among the last two is
    always logged.
"""

import csv
import os
import threading
from datetime import datetime

HEADER = ["time", "epoch", "param", "name", "vlen", "value", "hex"]
CLOCK_PARAM = 0x05DC
CLOCK_EVERY_S = 600
CLOCK_JUMP_S = 2.0
FLICKER_EVERY_S = 60


class ParamLog:
    def __init__(self, path, max_bytes, thin=True):
        self.path = path
        self.max_bytes = max_bytes
        self.thin = thin
        self._clock = None                # (rx time, ticks) of the last clock report seen
        self._clock_logged = 0.0
        self._recent = {}                 # rid -> [last two distinct values logged, time of last row]
        self._lock = threading.Lock()
        self._fh = None
        self._open()

    def _open(self):
        new = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
        self._fh = open(self.path, "a", newline="", buffering=1)
        self._csv = csv.writer(self._fh)
        if new:
            self._csv.writerow(HEADER)

    def _skip(self, ts, rid, value):
        if rid == CLOCK_PARAM:
            prev, self._clock = self._clock, (ts, value)
            jumped = True
            try:
                if prev is not None:
                    jumped = abs((int(value) - int(prev[1])) / 1e7 - (ts - prev[0])) > CLOCK_JUMP_S
            except (TypeError, ValueError):
                pass
            if jumped or ts - self._clock_logged >= CLOCK_EVERY_S:
                self._clock_logged = ts
                return False
            return True
        seen = self._recent.get(rid)
        if seen is None:
            self._recent[rid] = [[value], ts]
            return False
        values, last = seen
        if value in values and len(values) == 2 and ts - last < FLICKER_EVERY_S:
            return True                   # still flipping between the same two values
        if value in values:
            values.remove(value)
        values.append(value)
        del values[:-2]
        seen[1] = ts
        return False

    def write(self, ts, rid, name, vlen, value, hexv):
        with self._lock:
            if self.thin and self._skip(ts, rid, value):
                return
            try:
                self._csv.writerow([
                    datetime.fromtimestamp(ts).isoformat(timespec="milliseconds"),
                    f"{ts:.3f}", f"0x{rid:04X}", name or "", vlen, value, hexv,
                ])
                if self._fh.tell() >= self.max_bytes:
                    self._fh.close()
                    os.replace(self.path, self.path + ".1")
                    self._open()
            except OSError as e:
                print(f"[paramlog] write failed: {e}", flush=True)


def param_log_path(cfg):
    return os.path.join(cfg.get("config_dir", "/etc/rdc-proxy"), "param-log.csv")


def start_param_log(cfg, state):
    if not cfg.get("param_log"):
        return None
    path = param_log_path(cfg)
    try:
        log = ParamLog(path, int(float(cfg.get("param_log_max_mb", 20)) * 1024 * 1024),
                       thin=bool(cfg.get("param_log_thin", True)))
    except OSError as e:
        print(f"[paramlog] cannot open {path}: {e}", flush=True)
        return None
    state.set_change_sink(log.write)
    print(f"[paramlog] logging parameter changes to {path}", flush=True)
    return log
