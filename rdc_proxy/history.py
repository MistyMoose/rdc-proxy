"""Event history and run summaries for the dashboard, read from events.csv."""

import csv
import os
from datetime import datetime, timedelta

from rdc_proxy.persist import events_path

ENGINE_START, ENGINE_STOP = 125, 126
TRANSFER_TO_UTILITY, TRANSFER_TO_GENERATOR = 164, 165
EXERCISE_CODES = {170, 171, 173}
SETTINGS_CHANGED, THRESHOLD = 134, 1

KINDS = ("run", "transfer", "exercise", "settings", "threshold", "other")


def event_kind(code):
    if code in (ENGINE_START, ENGINE_STOP):
        return "run"
    if code in (TRANSFER_TO_UTILITY, TRANSFER_TO_GENERATOR):
        return "transfer"
    if code in EXERCISE_CODES:
        return "exercise"
    if code == SETTINGS_CHANGED:
        return "settings"
    if code == THRESHOLD:
        return "threshold"
    return "other"


def _parse_time(text):
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def load_events(cfg):
    """Every recorded event, oldest first by the controller's own time.
    Each: {time, received, code, label, kind}; time is the controller's
    wall-clock time as an ISO string; rows without one are ignored."""
    path = events_path(cfg)
    if not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                try:
                    code = int(row.get("code", ""))
                except ValueError:
                    continue
                # Rows without the controller's own time were undated slots
                # written by 0.4.4+mistymoose.10/.11 at each connection.
                when = _parse_time(row.get("controller_time", ""))
                if when is None:
                    continue
                out.append({
                    "time": when.isoformat(timespec="seconds"),
                    "received": row.get("received", ""),
                    "code": code,
                    "label": row.get("label", "") or f"Event {code}",
                    "kind": event_kind(code),
                })
    except OSError as e:
        print(f"[history] could not read {path}: {e}", flush=True)
    out.sort(key=lambda e: e["time"])
    return out


def filter_events(events, kind=None, query=None):
    if kind in KINDS:
        events = [e for e in events if e["kind"] == kind]
    if query:
        q = query.lower()
        events = [e for e in events if q in e["label"].lower() or q == str(e["code"]) or q in e["time"]]
    return events


def build_runs(events):
    """Engine runs, oldest first, from start/stop events.

    Each: {start, stop, duration_s, kind, transfer_to_generator,
    transfer_to_utility}. kind is "outage" when the transfer switch moved to
    generator during the run, "exercise" when an exercise event sits at or
    inside it, otherwise "run". A run with no stop event yet has stop None.
    """
    runs, current = [], None
    recent_exercise = None
    for e in events:
        when = datetime.fromisoformat(e["time"])
        code = e["code"]
        if code in (170, 171):
            recent_exercise = when
            if current is not None:
                current["_exercise"] = True
        elif code == ENGINE_START:
            if current is not None:                 # previous run never logged a stop
                runs.append(current)
            current = {"start": e["time"], "stop": None, "duration_s": None,
                       "transfer_to_generator": None, "transfer_to_utility": None,
                       "_exercise": recent_exercise is not None
                       and timedelta(0) <= when - recent_exercise <= timedelta(minutes=2),
                       "_outage": False}
        elif current is not None:
            if code == TRANSFER_TO_GENERATOR:
                current["_outage"] = True
                current["transfer_to_generator"] = current["transfer_to_generator"] or e["time"]
            elif code == TRANSFER_TO_UTILITY:
                current["transfer_to_utility"] = e["time"]
            elif code == 173:
                current["_exercise"] = True
            elif code == ENGINE_STOP:
                current["stop"] = e["time"]
                current["duration_s"] = int((when - datetime.fromisoformat(current["start"])).total_seconds())
                runs.append(current)
                current = None
    if current is not None:
        runs.append(current)
    for r in runs:
        exercise, outage = r.pop("_exercise"), r.pop("_outage")
        if exercise and outage:
            r["kind"] = "loaded exercise"
        elif outage:
            r["kind"] = "outage"
        elif exercise:
            r["kind"] = "exercise"
        else:
            r["kind"] = "run"
    return runs
