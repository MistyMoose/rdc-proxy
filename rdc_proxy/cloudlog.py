"""Append-only CSV log of what the cloud sends to the generator.

The proxy decodes the generator's side of the conversation but used to pass
the cloud's side through unread. This records it, to learn what the cloud
sends during a normal session (acknowledgements, keep-alives, commands) so
the proxy can one day answer in its place. Rows:

  cloud->rdc   every chunk the cloud sends after the handshake
  handshake    the cloud's greeting and config message at session start
  session      start/end markers, with the reason in `records`

The file is <config_dir>/cloud-log.csv, rotated once (to .1) at
`cloud_log_max_mb`. It can contain whatever the cloud uses to identify the
controller, so treat it like the handshake file: keep it private.
"""

import csv
import os
import threading
import time
from datetime import datetime

from rdc_proxy.wire import StreamParser

HEADER = ["time", "epoch", "direction", "bytes", "records", "hex"]
MAX_HEX_BYTES = 8192          # per row; longer chunks are cut and marked
LOG = None                    # the active CloudLog, or None when off


class CloudLog:
    def __init__(self, path, max_bytes):
        self.path = path
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._parser = StreamParser()
        self._fh = None
        self._open()

    def _open(self):
        new = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
        self._fh = open(self.path, "a", newline="", buffering=1)
        self._csv = csv.writer(self._fh)
        if new:
            self._csv.writerow(HEADER)

    def _row(self, direction, nbytes, records, hexv):
        ts = time.time()
        with self._lock:
            try:
                self._csv.writerow([
                    datetime.fromtimestamp(ts).isoformat(timespec="milliseconds"),
                    f"{ts:.3f}", direction, nbytes, records, hexv,
                ])
                if self._fh.tell() >= self.max_bytes:
                    self._fh.close()
                    os.replace(self.path, self.path + ".1")
                    self._open()
            except OSError as e:
                print(f"[cloudlog] write failed: {e}", flush=True)

    def data(self, direction, data):
        """Record one chunk. `records` lists any TLV records found in it as
        param/length pairs; the raw bytes are always kept in `hex`."""
        recs = ""
        if direction == "cloud->rdc":
            try:
                recs = " ".join(f"0x{rid:04X}/{vlen}" for rid, vlen, _ in self._parser.feed(data, time.time()))
            except Exception:
                self._parser.reset()
        hexv = data[:MAX_HEX_BYTES].hex()
        if len(data) > MAX_HEX_BYTES:
            hexv += "..."
        self._row(direction, len(data), recs, hexv)

    def mark(self, note):
        self._parser.reset()
        self._row("session", 0, note, "")


def cloud_log_path(cfg):
    return os.path.join(cfg.get("config_dir", "/etc/rdc-proxy"), "cloud-log.csv")


def start_cloud_log(cfg):
    global LOG
    LOG = None
    if not cfg.get("cloud_log", True):
        return None
    path = cloud_log_path(cfg)
    try:
        LOG = CloudLog(path, int(float(cfg.get("cloud_log_max_mb", 10)) * 1024 * 1024))
    except OSError as e:
        print(f"[cloudlog] cannot open {path}: {e}", flush=True)
        return None
    print(f"[cloudlog] recording cloud messages to {path}", flush=True)
    return LOG


def record(direction, data):
    if LOG is not None and data:
        LOG.data(direction, data)


def mark(note):
    if LOG is not None:
        LOG.mark(note)
