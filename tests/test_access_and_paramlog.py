"""Dashboard access control and the parameter change log."""

import base64
import csv
import struct

import pytest
from werkzeug.security import generate_password_hash

from rdc_proxy import web
from rdc_proxy.paramlog import ParamLog, param_log_path, start_param_log


def _frame(records):
    body = b"".join(
        struct.pack("<HHI", rid, 0x00C0, len(val)) + val + struct.pack("<H", 0)
        for rid, val in records
    )
    return struct.pack("<IHHI", 12 + len(body), 2, len(records), 0) + body


def _basic(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


@pytest.fixture
def client(isolated_cfg, fresh_state, monkeypatch):
    monkeypatch.setattr(web, "STATE", fresh_state)
    web._auth_ok.clear()
    return web.app.test_client()


def test_open_by_default(client):
    assert client.get("/unmapped").status_code == 200


def test_allowlist_blocks_other_addresses(client, isolated_cfg):
    isolated_cfg["web_allowed_ips"] = ["192.0.2.10"]
    assert client.get("/unmapped").status_code == 403                      # test client is 127.0.0.1
    assert client.get("/api/status").status_code == 403
    assert client.get("/unmapped", environ_base={"REMOTE_ADDR": "192.0.2.10"}).status_code == 200


def test_login_required_on_every_route(client, isolated_cfg):
    isolated_cfg["web_auth"] = {"username": "admin", "password_hash": generate_password_hash("s3cret")}
    for path in ("/", "/api/status", "/api/config", "/unmapped", "/api/unmapped", "/param-log.csv"):
        r = client.get(path)
        assert r.status_code == 401 and "Basic" in r.headers["WWW-Authenticate"], path
    assert client.post("/api/config", json={"stale_seconds": 1}).status_code == 401
    assert client.get("/unmapped", headers=_basic("admin", "wrong")).status_code == 401
    assert client.get("/unmapped", headers=_basic("other", "s3cret")).status_code == 401
    assert client.get("/unmapped", headers=_basic("admin", "s3cret")).status_code == 200
    assert client.get("/unmapped", headers=_basic("admin", "s3cret")).status_code == 200   # cached path


def test_changing_password_invalidates_cached_login(client, isolated_cfg):
    isolated_cfg["web_auth"] = {"username": "admin", "password_hash": generate_password_hash("old")}
    assert client.get("/unmapped", headers=_basic("admin", "old")).status_code == 200
    isolated_cfg["web_auth"] = {"username": "admin", "password_hash": generate_password_hash("new")}
    assert client.get("/unmapped", headers=_basic("admin", "old")).status_code == 401


def test_auth_settings_not_changeable_or_readable_from_dashboard(client, isolated_cfg):
    client.post("/api/config", json={"web_allowed_ips": ["1.2.3.4"], "web_auth": {"username": "x"}, "param_log": True})
    assert isolated_cfg["web_allowed_ips"] == [] and isolated_cfg["web_auth"]["username"] == ""
    assert isolated_cfg["param_log"] is False
    body = client.get("/api/config").get_data(as_text=True)
    assert "web_auth" not in body and "password_hash" not in body


def test_param_log_records_changes_only(fresh_state, isolated_cfg):
    isolated_cfg["param_log"] = True
    assert start_param_log(isolated_cfg, fresh_state) is not None
    for rpm, raw in ((0, 5), (0, 5), (3600, 9)):
        fresh_state.ingest_buffer(_frame([
            (0x044C, struct.pack("<i", rpm)),      # mapped: engineSpeedRpm
            (0x7777, struct.pack("<i", raw)),      # unmapped
        ]))
    rows = list(csv.DictReader(open(param_log_path(isolated_cfg))))
    got = [(r["param"], r["name"], r["value"]) for r in rows]
    assert got == [
        ("0x044C", "engineSpeedRpm", "0"), ("0x7777", "", "5"),
        ("0x044C", "engineSpeedRpm", "3600"), ("0x7777", "", "9"),
    ]
    assert float(rows[0]["epoch"]) > 0 and rows[1]["hex"] == "05000000"


def test_param_log_off_by_default(fresh_state, isolated_cfg):
    assert start_param_log(isolated_cfg, fresh_state) is None
    fresh_state.ingest_buffer(_frame([(0x7777, struct.pack("<i", 1))]))
    import os
    assert not os.path.exists(param_log_path(isolated_cfg))


def test_param_log_rotates(tmp_path):
    p = str(tmp_path / "param-log.csv")
    log = ParamLog(p, max_bytes=400)
    for i in range(40):
        log.write(1.0 + i, 0x7777, None, 4, i, "00")
    import os
    assert os.path.exists(p + ".1") and os.path.getsize(p) < 800
    assert open(p).readline().startswith("time,epoch,param")


def test_param_log_download(client, fresh_state, isolated_cfg):
    assert client.get("/param-log.csv").status_code == 404
    isolated_cfg["param_log"] = True
    start_param_log(isolated_cfg, fresh_state)
    fresh_state.ingest_buffer(_frame([(0x7777, struct.pack("<i", 1))]))
    r = client.get("/param-log.csv")
    assert r.status_code == 200 and b"0x7777" in r.data
