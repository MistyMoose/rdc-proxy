"""Dashboard access control and the parameter change log."""

import csv
import os
import re
import stat
import struct

import pytest

from rdc_proxy import resetlogin, web
from rdc_proxy.auth import Lockout, auth_path
from rdc_proxy.paramlog import ParamLog, param_log_path, start_param_log


def _frame(records):
    body = b"".join(
        struct.pack("<HHI", rid, 0x00C0, len(val)) + val + struct.pack("<H", 0)
        for rid, val in records
    )
    return struct.pack("<IHHI", 12 + len(body), 2, len(records), 0) + body


@pytest.fixture
def client(isolated_cfg, fresh_state, monkeypatch):
    monkeypatch.setattr(web, "STATE", fresh_state)
    monkeypatch.setattr(web, "LOCKOUT", Lockout())
    web.init_auth()                       # web_login is off by default -> AUTH None
    yield web.app.test_client()
    isolated_cfg["web_login"] = False
    web.init_auth()


@pytest.fixture
def login_client(client, isolated_cfg):
    """Login enabled, no account yet. Returns (client, setup_code)."""
    isolated_cfg["web_login"] = True
    auth = web.init_auth()
    return client, auth.setup_code


def _csrf(client, path):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def _setup(client, code, username="admin", password="correct horse"):
    return client.post("/setup", data={"csrf": _csrf(client, "/setup"), "code": code,
                                       "username": username, "password": password, "confirm": password})


def _login(client, username="admin", password="correct horse", nxt="/"):
    return client.post("/login", data={"csrf": _csrf(client, "/login"), "next": nxt,
                                       "username": username, "password": password})


def test_open_by_default(client):
    assert client.get("/unmapped").status_code == 200
    assert client.get("/login").status_code == 302          # nothing to log in to


def test_allowlist_blocks_other_addresses(client, isolated_cfg):
    isolated_cfg["web_allowed_ips"] = ["192.0.2.10"]
    assert client.get("/unmapped").status_code == 403                      # test client is 127.0.0.1
    assert client.get("/api/status").status_code == 403
    assert client.get("/login").status_code == 403
    assert client.get("/unmapped", environ_base={"REMOTE_ADDR": "192.0.2.10"}).status_code == 200


def test_first_run_everything_leads_to_setup(login_client):
    client, code = login_client
    assert re.fullmatch(r"[0-9A-F]{4}-[0-9A-F]{4}", code)
    assert client.get("/").headers["Location"] == "/setup"
    assert client.get("/login").headers["Location"] == "/setup"
    assert client.get("/api/status").status_code == 401
    assert client.get("/setup").status_code == 200


def test_setup_needs_the_code_from_the_log(login_client):
    client, code = login_client
    assert _setup(client, "0000-0000").status_code == 401
    assert web.AUTH.has_user() is False
    r = _setup(client, code.lower())                         # case-insensitive
    assert r.status_code == 302 and r.headers["Location"] == "/"
    assert web.AUTH.has_user() and web.AUTH.username == "admin"
    assert client.get("/api/status").status_code == 200      # signed in straight away
    assert client.get("/setup").headers["Location"] == "/login"   # setup is closed for good
    again = web.app.test_client().post("/setup", data={"code": code, "username": "intruder",
                                                       "password": "another pass", "confirm": "another pass"})
    assert again.headers["Location"] == "/login" and web.AUTH.username == "admin"


def test_setup_rejects_weak_or_mismatched_passwords(login_client):
    client, code = login_client
    assert _setup(client, code, password="short").status_code == 400
    r = client.post("/setup", data={"csrf": _csrf(client, "/setup"), "code": code, "username": "admin",
                                    "password": "long enough pw", "confirm": "different pw"})
    assert r.status_code == 400 and web.AUTH.has_user() is False


def test_account_file_is_private_and_holds_no_plaintext(login_client, isolated_cfg):
    client, code = login_client
    _setup(client, code)
    path = auth_path(isolated_cfg["config_dir"])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    raw = open(path).read()
    assert "correct horse" not in raw and "password_hash" in raw
    assert "password" not in open(os.path.join(isolated_cfg["config_dir"], "config.json")).read() \
        if os.path.exists(os.path.join(isolated_cfg["config_dir"], "config.json")) else True


def test_every_route_requires_login(login_client):
    client, code = login_client
    _setup(client, code)
    fresh = web.app.test_client()
    for path in ("/", "/unmapped", "/account", "/param-log.csv"):
        r = fresh.get(path)
        assert r.status_code == 302 and r.headers["Location"].startswith("/login"), path
    for path in ("/api/status", "/api/config", "/api/unmapped"):
        assert fresh.get(path).status_code == 401, path
    assert fresh.post("/api/config", json={"stale_seconds": 1}).status_code == 401
    assert fresh.post("/api/reset-oil-check").status_code == 401
    assert fresh.get("/static/chart.min.js").status_code == 200       # no secrets in static files


def test_login_logout_and_redirect_target(login_client):
    client, code = login_client
    _setup(client, code)
    fresh = web.app.test_client()
    assert _login(fresh, password="wrong").status_code == 401
    assert _login(fresh, username="other").status_code == 401
    r = _login(fresh, nxt="/unmapped")
    assert r.status_code == 302 and r.headers["Location"] == "/unmapped"
    assert fresh.get("/api/status").status_code == 200
    assert "Account" in fresh.get("/").get_data(as_text=True)
    r = fresh.post("/logout", data={"csrf": _csrf(fresh, "/account")})
    assert r.headers["Location"] == "/login"
    assert fresh.get("/api/status").status_code == 401


def test_login_never_redirects_off_site(login_client):
    client, code = login_client
    _setup(client, code)
    for evil in ("https://evil.example/", "//evil.example/", "/\\evil.example"):
        fresh = web.app.test_client()
        assert _login(fresh, nxt=evil).headers["Location"] == "/"


def test_forms_need_a_valid_csrf_token(login_client):
    client, code = login_client
    _setup(client, code)
    fresh = web.app.test_client()
    r = fresh.post("/login", data={"username": "admin", "password": "correct horse"})
    assert r.status_code == 400 and fresh.get("/api/status").status_code == 401
    assert client.post("/logout", data={"csrf": "wrong"}).status_code == 400
    assert client.get("/api/status").status_code == 200                # still signed in


def test_cross_site_posts_are_refused(login_client):
    client, code = login_client
    _setup(client, code)
    r = client.post("/api/reset-oil-check", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/reset-oil-check", headers={"Origin": "http://localhost"})
    assert r.status_code == 200


def test_lockout_after_repeated_failures(login_client, monkeypatch):
    client, code = login_client
    _setup(client, code)
    now = [1000.0]
    monkeypatch.setattr(web, "LOCKOUT", Lockout(clock=lambda: now[0]))
    fresh = web.app.test_client()
    for _ in range(5):
        assert _login(fresh, password="wrong").status_code == 401
    r = _login(fresh)                                     # right password, but locked
    assert r.status_code == 429 and "60 seconds" in r.get_data(as_text=True)
    now[0] += 61
    assert _login(fresh).status_code == 302


def test_changing_password_signs_out_other_browsers(login_client):
    client, code = login_client
    _setup(client, code)
    other = web.app.test_client()
    _login(other)
    assert other.get("/api/status").status_code == 200
    bad = client.post("/account", data={"csrf": _csrf(client, "/account"), "current": "nope",
                                        "password": "brand new pass", "confirm": "brand new pass"})
    assert bad.status_code == 401
    ok = client.post("/account", data={"csrf": _csrf(client, "/account"), "current": "correct horse",
                                       "password": "brand new pass", "confirm": "brand new pass"})
    assert ok.status_code == 200 and "Password changed" in ok.get_data(as_text=True)
    assert client.get("/api/status").status_code == 200       # this browser stays signed in
    assert other.get("/api/status").status_code == 401        # the other one is signed out
    fresh = web.app.test_client()
    assert _login(fresh, password="correct horse").status_code == 401
    assert _login(fresh, password="brand new pass").status_code == 302


def test_session_cookie_flags(login_client):
    client, code = login_client
    _setup(client, code)
    fresh = web.app.test_client()
    plain = _login(fresh).headers["Set-Cookie"]
    assert "HttpOnly" in plain and "SameSite=Lax" in plain and "Secure" not in plain
    fresh = web.app.test_client()
    csrf = re.search(r'name="csrf" value="([^"]+)"', fresh.get("/login").get_data(as_text=True)).group(1)
    via_https = fresh.post("/login", headers={"X-Forwarded-Proto": "https"},
                           data={"csrf": csrf, "next": "/", "username": "admin", "password": "correct horse"})
    assert "Secure" in via_https.headers["Set-Cookie"]


def test_reset_command_removes_account_and_ends_sessions(login_client, isolated_cfg, monkeypatch, capsys):
    client, code = login_client
    _setup(client, code)
    monkeypatch.setenv("RDC_PROXY_CONFIG_DIR", isolated_cfg["config_dir"])
    assert resetlogin.main() == 0
    auth = web.init_auth()                                    # what a service restart does
    assert auth.has_user() is False and auth.setup_code and auth.setup_code != code
    assert "setup code" in capsys.readouterr().out
    assert client.get("/api/status").status_code == 401       # old session no longer valid
    assert client.get("/").headers["Location"] == "/setup"


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to change file ownership")
def test_reset_as_root_keeps_the_service_users_ownership(tmp_path):
    from rdc_proxy.auth import AuthStore
    os.chown(tmp_path, 12345, 12345)                          # config dir owned by the service user
    path = str(tmp_path / "web-auth.json")
    store = AuthStore(path)                                   # created by root...
    assert os.stat(path).st_uid == 12345                      # ...but owned like the directory
    store.set_user("admin", "correct horse")
    AuthStore(path).clear_user()                              # what resetlogin does
    st = os.stat(path)
    assert (st.st_uid, st.st_gid) == (12345, 12345) and stat.S_IMODE(st.st_mode) == 0o600


def test_login_settings_not_changeable_or_readable_from_dashboard(client, isolated_cfg):
    client.post("/api/config", json={"web_allowed_ips": ["1.2.3.4"], "web_login": True, "param_log": True})
    assert isolated_cfg["web_allowed_ips"] == [] and isolated_cfg["web_login"] is False
    assert isolated_cfg["param_log"] is False
    body = client.get("/api/config").get_data(as_text=True)
    assert "web_login" not in body and "password" not in body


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


def test_param_log_thins_clock_and_flicker(tmp_path):
    """Replay the shape of a real standby log: 1 Hz clock and a battery
    reading flipping between two values."""
    import csv as _csv
    from rdc_proxy import paramlog as pl
    log = pl.ParamLog(str(tmp_path / "p.csv"), 1 << 30)
    t0, ticks0 = 1_000_000.0, 639_332_756_000_000_000
    for s in range(3600):
        log.write(t0 + s, 0x05DC, "timestamp", 8, ticks0 + s * 10_000_000, "")
        if s % 3 == 0:
            log.write(t0 + s, 0x0453, "batteryVoltageV", 4, 13.3 if (s // 3) % 2 else 13.4, "")
    log.write(t0 + 3600, 0x05DC, "timestamp", 8, ticks0 + 3652 * 10_000_000, "")     # clock set: +52 s
    log.write(t0 + 3601, 0x0453, "batteryVoltageV", 4, 12.1, "")                     # a new value: always kept
    log.write(t0 + 3602, 0x0E12, "exerciseMode", 4, 2, "")
    log.write(t0 + 3603, 0x0E12, "exerciseMode", 4, 3, "")
    log.write(t0 + 3604, 0x0E12, "exerciseMode", 4, 4, "")
    with open(tmp_path / "p.csv", newline="") as fh:
        rows = list(_csv.DictReader(fh))
    clock = [r for r in rows if r["param"] == "0x05DC"]
    batt = [r for r in rows if r["param"] == "0x0453"]
    assert 6 <= len(clock) <= 8 and clock[-1]["value"] == str(ticks0 + 3652 * 10_000_000)
    assert 55 <= len(batt) <= 65 and batt[-1]["value"] == "12.1"
    assert [r["value"] for r in rows if r["param"] == "0x0E12"] == ["2", "3", "4"]

    full = pl.ParamLog(str(tmp_path / "full.csv"), 1 << 30, thin=False)
    for s in range(10):
        full.write(t0 + s, 0x05DC, "timestamp", 8, ticks0 + s * 10_000_000, "")
    with open(tmp_path / "full.csv", newline="") as fh:
        assert len(list(_csv.DictReader(fh))) == 10
