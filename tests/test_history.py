"""Event history and run summaries."""

from rdc_proxy import history, web
from rdc_proxy.persist import events_path


def _write(cfg, rows):
    with open(events_path(cfg), "w") as f:
        f.write("received,controller_time,code,label\n")
        for when, code, label in rows:
            f.write(f"2026-12-13T20:00:00,{when},{code},{label}\n")


ROWS = [
    ("2026-12-01 10:00:00", 171, "Scheduled exercise started"),
    ("2026-12-01 10:00:01", 125, "Engine start"),
    ("2026-12-01 10:20:00", 173, "Exercise complete"),
    ("2026-12-01 10:20:08", 126, "Engine stop"),
    ("2026-12-05 02:13:00", 1, "Threshold: utilityVoltageV dropped"),
    ("2026-12-05 02:13:10", 125, "Engine start"),
    ("2026-12-05 02:13:25", 165, "Transfer to generator"),
    ("2026-12-05 06:25:00", 164, "Utility restored transfer back"),
    ("2026-12-05 06:30:10", 126, "Engine stop"),
    ("2026-12-07 09:00:00", 134, "Settings changed"),
    ("2026-12-13 15:05:01", 125, "Engine start"),
]


def test_runs_are_built_and_classified(isolated_cfg):
    _write(isolated_cfg, ROWS)
    runs = history.build_runs(history.load_events(isolated_cfg))
    assert [r["kind"] for r in runs] == ["exercise", "outage", "run"]
    assert runs[0]["duration_s"] == 20 * 60 + 7
    assert runs[1]["transfer_to_generator"] == "2026-12-05T02:13:25" and runs[1]["duration_s"] == 4 * 3600 + 17 * 60
    assert runs[1]["transfer_to_utility"] == "2026-12-05T06:25:00"
    assert runs[2]["stop"] is None and runs[2]["duration_s"] is None      # still running


def test_events_load_sorted_filter_and_tolerate_bad_rows(isolated_cfg):
    _write(isolated_cfg, list(reversed(ROWS)) + [("", "x", "bad code"), ("not a date", 5, "bad time")])
    events = history.load_events(isolated_cfg)
    assert len(events) == len(ROWS) + 1                                    # bad time falls back to received
    assert events[0]["label"] == "Scheduled exercise started" and events[0]["kind"] == "exercise"
    assert [e["code"] for e in history.filter_events(events, kind="transfer")] == [165, 164]
    assert len(history.filter_events(events, query="engine")) == 5
    assert history.load_events({"config_dir": "/nonexistent"}) == []


def test_history_api(isolated_cfg, fresh_state, monkeypatch):
    monkeypatch.setattr(web, "STATE", fresh_state)
    web.init_auth()
    _write(isolated_cfg, ROWS)
    c = web.app.test_client()
    ev = c.get("/api/events?limit=3").get_json()
    assert ev["total"] == len(ROWS) and len(ev["events"]) == 3 and ev["events"][0]["time"].startswith("2026-12-13")
    assert c.get("/api/events?kind=run&q=stop").get_json()["total"] == 2
    runs = c.get("/api/runs").get_json()
    assert runs["total"] == 3 and runs["runs"][0]["stop"] is None and runs["runs"][1]["kind"] == "outage"
    fresh_state.update("engineSpeedRpm", 3600)
    tr = c.get("/api/trends?window=600").get_json()
    assert tr["series"]["engineSpeedRpm"][-1][1] == 3600 and tr["series"]["utilityVoltageV"] == []
    sysinfo = c.get("/api/system").get_json()
    assert sysinfo["event_log_bytes"] > 0 and sysinfo["login_enabled"] is False
    snap = c.get("/api/status").get_json()
    assert snap["all_values"]["engineSpeedRpm"] == 3600 and snap["ages"]["engineSpeedRpm"] < 5
