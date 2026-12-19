"""Cloud message recorder and dead-cloud detection."""

import asyncio
import csv
import socket
import struct

import pytest

from rdc_proxy import cloudlog
from rdc_proxy import proxy as proxy_mod
from rdc_proxy import state as state_mod
from rdc_proxy.state import HANDSHAKE


def _frame(pid, val):
    body = struct.pack("<HHI", pid, 0x00C0, len(val)) + val + struct.pack("<H", 0)
    return struct.pack("<IHHI", 12 + len(body), 2, 1, 0) + body


def _rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def test_records_chunks_marks_and_decodes(tmp_path):
    log = cloudlog.CloudLog(str(tmp_path / "cloud-log.csv"), 1 << 20)
    log.mark("start cloud=198.51.100.7:5253")
    log.data("handshake", b"\x01" * 36)
    log.data("cloud->rdc", _frame(0x1234, b"\x05\x00\x00\x00"))
    log.data("cloud->rdc", b"\xde\xad\xbe\xef")                      # not a frame: kept as hex only
    rows = _rows(log.path)
    assert [r["direction"] for r in rows] == ["session", "handshake", "cloud->rdc", "cloud->rdc"]
    assert rows[0]["records"].startswith("start") and rows[1]["bytes"] == "36"
    assert rows[2]["records"] == "0x1234/4" and rows[2]["hex"] == _frame(0x1234, b"\x05\x00\x00\x00").hex()
    assert rows[3]["records"] == "" and rows[3]["hex"] == "deadbeef"


def test_long_chunks_are_cut_and_file_rotates(tmp_path):
    log = cloudlog.CloudLog(str(tmp_path / "cloud-log.csv"), 30_000)
    log.data("cloud->rdc", b"\x00" * (cloudlog.MAX_HEX_BYTES + 10))
    row = _rows(log.path + ".1")[0] if (tmp_path / "cloud-log.csv.1").exists() else _rows(log.path)[0]
    assert row["bytes"] == str(cloudlog.MAX_HEX_BYTES + 10) and row["hex"].endswith("...")
    for _ in range(4):
        log.data("cloud->rdc", b"\x11" * 4000)
    assert (tmp_path / "cloud-log.csv.1").exists()


def test_off_by_config_records_nothing(isolated_cfg, tmp_path):
    isolated_cfg["config_dir"] = str(tmp_path)
    isolated_cfg["cloud_log"] = False
    assert cloudlog.start_cloud_log(isolated_cfg) is None
    cloudlog.record("cloud->rdc", b"abc")
    cloudlog.mark("x")
    assert not (tmp_path / "cloud-log.csv").exists()


def test_download_route(isolated_cfg, tmp_path):
    from rdc_proxy import web
    isolated_cfg["config_dir"] = str(tmp_path)
    client = web.app.test_client()
    assert client.get("/cloud-log.csv").status_code == 404
    cloudlog.start_cloud_log(isolated_cfg)
    cloudlog.record("cloud->rdc", b"\x01\x02")
    r = client.get("/cloud-log.csv")
    assert r.status_code == 200 and b"cloud->rdc" in r.data
    assert client.get("/api/system").get_json()["cloud_log_bytes"] > 0
    cloudlog.LOG = None


def test_harden_cloud_socket_sets_timeouts():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        proxy_mod.harden_cloud_socket(s, 60)
        assert s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 60_000
        if hasattr(socket, "TCP_KEEPIDLE"):
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 20
    finally:
        s.close()
    proxy_mod.harden_cloud_socket(None, 60)          # no socket: nothing to do, no error


@pytest.mark.asyncio
async def test_watchdog_fires_only_after_sustained_outage():
    state_mod.STATE.internet_up = True
    task = asyncio.create_task(proxy_mod.cloud_watchdog(0.15, poll_s=0.02))
    await asyncio.sleep(0.1)
    assert not task.done()                            # internet up: never fires
    state_mod.STATE.internet_up = False
    await asyncio.sleep(0.08)
    state_mod.STATE.internet_up = True                # a blip shorter than the limit resets it
    await asyncio.sleep(0.12)
    assert not task.done()
    state_mod.STATE.internet_up = False
    await asyncio.wait_for(task, 1.0)                 # sustained: fires


@pytest.mark.asyncio
async def test_proxy_session_is_recorded_and_ends_when_internet_stays_down(isolated_cfg, tmp_path, reset_handshake):
    """A fake cloud that goes silent: the session must end by the watchdog,
    not hang, and the cloud's messages must be in the log."""
    isolated_cfg["config_dir"] = str(tmp_path)
    isolated_cfg["cloud_dead_after_s"] = 0.2
    cloudlog.start_cloud_log(isolated_cfg)
    reply = _frame(0x2222, b"\x01\x00\x00\x00")

    async def cloud(reader, writer):
        writer.write(b"G" * 576); await writer.drain()
        await reader.readexactly(576)
        writer.write(b"C" * 36); await writer.drain()
        await reader.read(100)
        writer.write(reply); await writer.drain()
        await asyncio.sleep(30)                       # then silence, connection left open

    server = await asyncio.start_server(cloud, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    HANDSHAKE.update(cloud_greeting=b"G" * 576, rdc_response=b"R" * 576, config_msg=b"C" * 36)

    class Rdc:
        def __init__(self): self.sent, self.step, self.closed = bytearray(), 0, False
        async def read(self, n):
            self.step += 1
            if self.step == 1: return b"R" * 576
            if self.step == 2: return _frame(0x0453, b"\x85\x00\x00\x00")
            await asyncio.sleep(30); return b""
        def write(self, d): self.sent += d
        async def drain(self): pass
        def close(self): self.closed = True
        async def wait_closed(self): pass
        def get_extra_info(self, *a, **k): return None

    rdc = Rdc()
    state_mod.STATE.internet_up = True
    orig_sleep = asyncio.sleep
    async def go_down():
        await orig_sleep(0.3); state_mod.STATE.internet_up = False
    asyncio.create_task(go_down())
    import rdc_proxy.proxy as p
    real = p.cloud_watchdog
    p.cloud_watchdog = lambda dead, poll_s=5: real(dead, poll_s=0.05)
    try:
        await asyncio.wait_for(proxy_mod.proxy_mode(rdc, rdc, "127.0.0.1", port), 5)
    finally:
        p.cloud_watchdog = real
        server.close()
        cloudlog.LOG = None
    rows = _rows(str(tmp_path / "cloud-log.csv"))
    kinds = [r["direction"] for r in rows]
    assert kinds == ["session", "handshake", "handshake", "cloud->rdc", "session"]
    assert rows[3]["records"] == "0x2222/4" and reply in bytes(rdc.sent)
    assert rows[-1]["records"].startswith("end: no internet")
