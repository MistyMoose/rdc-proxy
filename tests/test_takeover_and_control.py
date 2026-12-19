"""Local takeover when the cloud side fails, and settings sent to the generator."""

import asyncio
import csv
import struct
import time
from datetime import datetime

import pytest

from rdc_proxy import cloudlog, control
from rdc_proxy import proxy as proxy_mod
from rdc_proxy import state as state_mod
from rdc_proxy.state import HANDSHAKE, STATE


def _frame(pid, val):
    body = struct.pack("<HHI", pid, 0x00C0, len(val)) + val + struct.pack("<H", 0)
    return struct.pack("<IHHI", 12 + len(body), 2, 1, 0) + body


class Rdc:
    """A generator: answers the handshake, then plays `script` (bytes to
    send, or a float to pause), then closes."""
    def __init__(self, script):
        self.script, self.sent, self.closed, self.step = list(script), bytearray(), False, 0
    async def read(self, n):
        self.step += 1
        if self.step == 1:
            return b"R" * 576
        while self.script:
            item = self.script.pop(0)
            if isinstance(item, (int, float)):
                await asyncio.sleep(item)
                continue
            return item
        return b""
    def write(self, d): self.sent += d
    async def drain(self): pass
    def close(self): self.closed = True
    async def wait_closed(self): pass
    def get_extra_info(self, *a, **k): return None


async def _cloud_server(behaviour):
    async def cloud(reader, writer):
        writer.write(b"G" * 576); await writer.drain()
        await reader.readexactly(576)
        writer.write(b"C" * 36); await writer.drain()
        await behaviour(reader, writer)
    server = await asyncio.start_server(cloud, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.fixture
def session(isolated_cfg, tmp_path, reset_handshake, monkeypatch):
    isolated_cfg["config_dir"] = str(tmp_path)
    isolated_cfg["cloud_dead_after_s"] = 0.2
    isolated_cfg["cloud_return_after_s"] = 0
    cloudlog.start_cloud_log(isolated_cfg)
    HANDSHAKE.update(cloud_greeting=b"G" * 576, rdc_response=b"R" * 576, config_msg=b"C" * 36)
    real = proxy_mod.cloud_watchdog
    monkeypatch.setattr(proxy_mod, "cloud_watchdog", lambda dead, poll_s=5: real(dead, poll_s=0.05))
    STATE.internet_up = True
    yield tmp_path
    cloudlog.LOG = None
    STATE.internet_up = True


def _marks(tmp_path):
    with open(tmp_path / "cloud-log.csv", newline="") as fh:
        return [r["records"] for r in csv.DictReader(fh) if r["direction"] == "session"]


@pytest.mark.asyncio
async def test_dead_cloud_is_taken_over_and_generator_keeps_reporting(session):
    """Friday's failure: internet gone mid-session. The generator must stay
    connected and its later readings must still be taken in."""
    async def silent(reader, writer):
        await asyncio.sleep(30)
    server, port = await _cloud_server(silent)
    batt = _frame(0x0453, struct.pack("<I", 131))            # arrives after the takeover
    rdc = Rdc([_frame(0x0453, struct.pack("<I", 133)), 0.9, batt, 0.1])

    async def go_down():
        await asyncio.sleep(0.2); STATE.internet_up = False
    asyncio.create_task(go_down())
    seen = []
    orig = STATE.ingest_buffer
    STATE.ingest_buffer = lambda d: (seen.append(bytes(d)), orig(d))[1]
    try:
        await asyncio.wait_for(proxy_mod.proxy_mode(rdc, rdc, "127.0.0.1", port), 5)
    finally:
        STATE.ingest_buffer = orig
        server.close()
    assert batt in seen                                         # data after the takeover was ingested
    assert not rdc.closed                                       # proxy_mode never hung up on it
    marks = _marks(session)
    assert marks[1].startswith("cloud side ended: no internet") and "took over" in marks[1]
    assert marks[-1] == "end: generator closed the connection"


@pytest.mark.asyncio
async def test_clean_cloud_close_with_internet_up_is_passed_on(session):
    async def close_now(reader, writer):
        await asyncio.sleep(0.2); writer.close()
    server, port = await _cloud_server(close_now)
    rdc = Rdc([5.0])
    try:
        await asyncio.wait_for(proxy_mod.proxy_mode(rdc, rdc, "127.0.0.1", port), 3)
    finally:
        server.close()
    assert _marks(session)[-1] == "end: cloud closed the connection"


@pytest.mark.asyncio
async def test_generator_leaving_ends_the_session_without_takeover(session):
    async def idle(reader, writer):
        await asyncio.sleep(30)
    server, port = await _cloud_server(idle)
    rdc = Rdc([0.1])
    try:
        await asyncio.wait_for(proxy_mod.proxy_mode(rdc, rdc, "127.0.0.1", port), 3)
    finally:
        server.close()
    assert _marks(session) == [_marks(session)[0], "end: generator closed the connection"]


@pytest.mark.asyncio
async def test_local_session_ends_on_request_and_on_stable_internet(session, isolated_cfg):
    rdc = Rdc([30.0])
    task = asyncio.create_task(proxy_mod.serve_locally(rdc, "test"))
    await asyncio.sleep(0.1)
    assert STATE.proxy_mode == "local" and STATE.local_since
    proxy_mod.request_cloud_return()
    assert await asyncio.wait_for(task, 7) == "return to cloud requested"
    assert STATE.local_since is None

    isolated_cfg["cloud_return_after_s"] = 1
    STATE.internet_stable_since = time.time() - 10
    orig = proxy_mod.check_cloud_reachable
    proxy_mod.check_cloud_reachable = lambda: "198.51.100.7"
    try:
        assert (await asyncio.wait_for(proxy_mod.serve_locally(Rdc([30.0]), "test"), 7)).startswith("internet stable")
    finally:
        proxy_mod.check_cloud_reachable = orig


# ── Controls ───────────────────────────────────────────────────────────────
RECORDED = {   # setting, value -> the exact bytes the Kohler cloud sent on 2026-12-19
    ("exercise_interval", 6): "16000000fe00020001000000100e0400000006000000",
    ("exercise_type", 4): "16000000fe00020001000000120e0400000004000000",
    ("exercise_duration", 15): "16000000fe00020001000000110e040000000f000000",
    ("next_exercise", datetime(2026, 12, 23, 11, 0)): "1a000000fe00020001000000140e08000000007877e3e360df08",
}


class Wire:
    def __init__(self, echo=True):
        self.sent, self.echo = [], echo
    def write(self, msg):
        self.sent.append(bytes(msg))
        if self.echo:                                           # the controller reports the new value back
            pid, vlen = struct.unpack_from("<HI", msg, 12)
            STATE.ingest_buffer(_frame(pid, msg[18:18 + vlen]))


@pytest.fixture
def wire(isolated_cfg):
    isolated_cfg["controller_timezone"] = "America/New_York"
    control.LOG.clear()
    w = Wire()
    control.attach(w)
    yield w
    control.detach(w)


def test_messages_match_what_the_cloud_sent(wire):
    for (setting, value), hexv in RECORDED.items():
        if setting == "next_exercise":
            param, _, _, _ = control.SETTINGS[setting]
            assert control.build_set_message(param, struct.pack("<q", control.to_ticks(value))).hex() == hexv
        else:
            out = control.send(setting, value, timeout=1)
            assert wire.sent[-1].hex() == hexv and out["ok"]
    assert control.from_ticks(control.to_ticks(datetime(2026, 12, 19, 10, 17, 33))) == datetime(2026, 12, 19, 10, 17, 33)


def test_only_values_seen_to_work_are_sent(wire):
    for setting, value in (("exercise_type", 9), ("exercise_interval", 1), ("exercise_duration", 500),
                           ("exercise_type", "x"), ("engine_start", 1), ("next_exercise", datetime(2021, 1, 1))):
        with pytest.raises(control.ControlError):
            control.send(setting, value, timeout=0.2)
    assert wire.sent == []


def test_unconfirmed_and_disconnected_are_reported(wire, monkeypatch):
    wire.echo = False
    monkeypatch.setattr(control, "LATE_CONFIRM_S", 0.4)
    out = control.send("exercise_type", 1, timeout=0.2)
    assert out["ok"] is False and out["pending"] and "waiting" in out["result"]
    time.sleep(0.8)
    assert "did not report" in control.LOG[-1]["result"]         # gave up after the longer wait

    monkeypatch.setattr(control, "LATE_CONFIRM_S", 3)
    out = control.send("exercise_type", 2, timeout=0.2)           # the report arrives late
    assert out["pending"]
    STATE.ingest_buffer(_frame(0x0E12, struct.pack("<I", 2)))
    time.sleep(0.4)
    assert control.LOG[-1]["ok"] and control.LOG[-1]["result"].startswith("confirmed by the controller after")
    control.detach(wire)
    with pytest.raises(control.ControlError):
        control.send("exercise_type", 1, timeout=0.2)
    assert control.LOG[-1]["result"].startswith("not sent")


def test_clock_sync_needs_timezone_and_sets_current_time(wire, isolated_cfg):
    out = control.sync_clock()
    pid, vlen = struct.unpack_from("<HI", wire.sent[-1], 12)
    sent = control.from_ticks(struct.unpack("<q", wire.sent[-1][18:26])[0])
    assert pid == 0x05DC and vlen == 8 and out["ok"]
    assert abs((sent - control.controller_now()).total_seconds()) < 5
    assert abs(control.clock_drift_s()) < 5
    isolated_cfg["controller_timezone"] = ""
    with pytest.raises(control.ControlError):
        control.sync_clock()


def test_api_is_gated_and_works(wire, isolated_cfg, monkeypatch):
    from rdc_proxy import web
    c = web.app.test_client()
    assert c.get("/api/control").get_json()["enabled"] is False
    assert c.post("/api/control/set", json={"setting": "exercise_type", "value": 2}).status_code == 403
    isolated_cfg["controls"] = True
    assert c.post("/api/control/set", json={"setting": "exercise_type", "value": 2}).status_code == 403   # login still off
    assert wire.sent == []
    monkeypatch.setattr(web, "_controls_state", lambda: (True, ""))
    r = c.post("/api/control/set", json={"setting": "exercise_type", "value": 2})
    assert r.status_code == 200 and r.get_json()["ok"] and wire.sent[-1].hex().endswith("120e0400000002000000")
    assert c.post("/api/control/set", json={"setting": "exercise_type", "value": 9}).status_code == 400
    assert c.post("/api/control/set", json={"setting": "clock", "value": 1}).status_code == 400
    assert c.post("/api/control/clock-sync").get_json()["ok"]
    STATE.proxy_mode = "proxy"
    assert c.post("/api/control/cloud-return").status_code == 400                                   # not in local mode
    STATE.proxy_mode = "local"
    assert c.post("/api/control/cloud-return").get_json()["ok"] and STATE.cloud_return_requested
    STATE.cloud_return_requested = False
    STATE.proxy_mode = "proxy"
    info = c.get("/api/control").get_json()
    assert info["exercise_type"] == 2 and info["log"][0]["setting"] == "clock" and info["types"]["4"] == "Eco"


@pytest.mark.asyncio
async def test_requested_return_goes_to_cloud_even_before_the_stability_timer(session, isolated_cfg, monkeypatch):
    """Pressing "Reconnect to Kohler cloud" a minute after a restart used to
    land the generator straight back in a local session."""
    isolated_cfg["internet_stable_before_proxy_s"] = 300
    STATE.internet_stable_since = time.time() - 30              # restarted half a minute ago
    STATE.force_cloud_until = 0
    went = []
    async def fake_proxy(r, w, ip, port=None): went.append("cloud")
    async def fake_local(r, w): went.append("local")
    monkeypatch.setattr(proxy_mod, "proxy_mode", fake_proxy)
    monkeypatch.setattr(proxy_mod, "local_mode", fake_local)
    monkeypatch.setattr(proxy_mod, "check_cloud_reachable", lambda: "198.51.100.7")
    await proxy_mod.handle_rdc_connection(Rdc([]), Rdc([]))
    assert went == ["local"]                                    # without a request: still local
    proxy_mod.request_cloud_return()
    await proxy_mod.handle_rdc_connection(Rdc([]), Rdc([]))
    assert went == ["local", "cloud"]
    await proxy_mod.handle_rdc_connection(Rdc([]), Rdc([]))
    assert went[-1] == "local" and STATE.force_cloud_until == 0  # the request is used once
    STATE.cloud_return_requested = False


def test_return_countdown_only_when_there_is_a_cloud_to_return_to(isolated_cfg):
    from rdc_proxy import web
    STATE.proxy_mode, STATE.local_since = "local", time.time() - 60
    STATE.internet_up, STATE.internet_stable_since = True, time.time() - 100
    isolated_cfg["cloud_return_after_s"] = None
    isolated_cfg["internet_stable_before_proxy_s"] = 300
    try:
        STATE.cloud_reachable_ip = None
        assert web._cloud_return_in() is None                  # cloud blocked: no countdown
        STATE.cloud_reachable_ip = "198.51.100.7"
        assert 195 <= web._cloud_return_in() <= 200
        isolated_cfg["cloud_return_after_s"] = 0
        assert web._cloud_return_in() is None                  # set to never
    finally:
        STATE.proxy_mode, STATE.local_since, STATE.cloud_reachable_ip = "proxy", None, None


def test_clock_set_that_lands_late_is_sent_again(isolated_cfg, monkeypatch):
    """H2, 2026-12-19: the controller applied the clock 9 s after it was sent."""
    from datetime import timedelta
    isolated_cfg["controller_timezone"] = "America/New_York"
    monkeypatch.setattr(control, "CLOCK_RETRY_AFTER_S", 0.5)
    control.LOG.clear()

    class LateWire:
        sent = 0
        def write(self, msg):
            LateWire.sent += 1
            behind = 9 if LateWire.sent == 1 else 0          # first one lands 9 s stale
            now = control.controller_now() - timedelta(seconds=behind)
            STATE.ingest_buffer(_frame(0x05DC, struct.pack("<q", control.to_ticks(now))))
    w = LateWire()
    control.attach(w)
    try:
        out = control.sync_clock()
        assert out["pending"]
        time.sleep(1.2)
        assert LateWire.sent == 2
        assert "set again" in control.LOG[0]["result"] and control.LOG[1]["ok"]
        assert abs(control.clock_drift_s()) < 3
    finally:
        control.detach(w)
