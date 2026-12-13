"""Append-only CSV log of every parameter value change, mapped or not.

For working out new parameter mappings: record a whole engine run, then
compare each parameter's values over time with a trusted source. Off unless
`param_log` is true in the config. The file lives in the config dir and is
rotated once (to .1) when it passes `param_log_max_mb`.
"""

import csv
import os
import threading
from datetime import datetime

HEADER = ["time", "epoch", "param", "name", "vlen", "value", "hex"]


class ParamLog:
    def __init__(self, path, max_bytes):
        self.path = path
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._fh = None
        self._open()

    def _open(self):
        new = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
        self._fh = open(self.path, "a", newline="", buffering=1)
        self._csv = csv.writer(self._fh)
        if new:
            self._csv.writerow(HEADER)

    def write(self, ts, rid, name, vlen, value, hexv):
        with self._lock:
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
        log = ParamLog(path, int(float(cfg.get("param_log_max_mb", 20)) * 1024 * 1024))
    except OSError as e:
        print(f"[paramlog] cannot open {path}: {e}", flush=True)
        return None
    state.set_change_sink(log.write)
    print(f"[paramlog] logging parameter changes to {path}", flush=True)
    return log
