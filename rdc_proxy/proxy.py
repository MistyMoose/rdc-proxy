"""Transparent TCP proxy + internet/cloud monitoring for rdc-proxy.

Three modes (decided per RDC connection):
- PROXY: pass-through to real cloud, capture handshake, tap telemetry into STATE
- LOCAL: replay captured handshake, ACK telemetry into STATE (no cloud)
- WAITING: no internet + no handshake — hold the RDC connection until internet
"""

import asyncio
import socket
import time

from rdc_proxy import cloudlog, control
from rdc_proxy.config import CFG
from rdc_proxy.state import HANDSHAKE, STATE, have_handshake, save_handshake


# ── Internet & cloud reachability ──────────────────────────────────────────

def check_internet():
    try:
        socket.setdefaulttimeout(3)
        socket.create_connection(("8.8.8.8", 53), timeout=3).close()
        return True
    except OSError:
        return False


def resolve_cloud():
    try:
        results = socket.getaddrinfo(
            CFG["cloud_dns"], CFG["cloud_port"], socket.AF_INET, socket.SOCK_STREAM
        )
        return [r[4][0] for r in results]
    except socket.gaierror:
        return []


def check_cloud_reachable():
    for ip in resolve_cloud()[:3]:
        try:
            s = socket.create_connection((ip, CFG["cloud_port"]), timeout=5)
            s.close()
            return ip
        except OSError:
            continue
    return None


async def internet_monitor():
    interval = CFG.get("internet_check_interval_s", 30)
    loop = asyncio.get_running_loop()
    while True:
        # Run blocking probes in a thread so we don't stall handle_rdc_connection.
        up = await loop.run_in_executor(None, check_internet)
        STATE.internet_up = up
        if up:
            if STATE.internet_stable_since is None:
                STATE.internet_stable_since = time.time()
                print("[internet] connection detected, starting stability timer", flush=True)
            cloud_ip = await loop.run_in_executor(None, check_cloud_reachable)
            STATE.set_cloud_check_result(cloud_ip)
        else:
            if STATE.internet_stable_since is not None:
                print("[internet] connection lost, resetting stability timer", flush=True)
            STATE.internet_stable_since = None
            STATE.set_cloud_check_result(None)
        await asyncio.sleep(interval)


# ── TCP proxy primitives ───────────────────────────────────────────────────

async def read_exactly(reader, n, timeout=30):
    data = b""
    while len(data) < n:
        try:
            chunk = await asyncio.wait_for(reader.read(n - len(data)), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        if not chunk:
            return None
        data += chunk
    return data


async def forward_and_tap(src_reader, dst_writer, tap_fn, label=""):
    """Copy src to dst until one side stops. Returns why: "src_closed" (the
    source ended cleanly), "src_error" or "dst_error"."""
    while True:
        try:
            data = await src_reader.read(8192)
        except asyncio.CancelledError:
            return "cancelled"
        except Exception as e:
            if not isinstance(e, ConnectionError):
                print(f"[forward:{label}] error: {e}", flush=True)
            return "src_error"
        if not data:
            return "src_closed"
        if tap_fn:
            tap_fn(data)
        try:
            dst_writer.write(data)
            await dst_writer.drain()
        except asyncio.CancelledError:
            return "cancelled"
        except Exception as e:
            if not isinstance(e, ConnectionError):
                print(f"[forward:{label}] error: {e}", flush=True)
            return "dst_error"


def harden_cloud_socket(sock, dead_after_s):
    """Make a dead cloud connection fail in about `dead_after_s` seconds.

    Left alone, Linux keeps retransmitting into a vanished connection for
    roughly 15 minutes before reporting an error. All that time the generator
    is talking to nobody. TCP_USER_TIMEOUT bounds how long sent data may go
    unacknowledged; keep-alive probes cover a session with nothing to send.
    """
    if sock is None:
        return
    dead = max(15, int(dead_after_s))
    idle = max(5, dead // 3)
    for level, name, value in (
        (socket.SOL_SOCKET, "SO_KEEPALIVE", 1),
        (socket.IPPROTO_TCP, "TCP_KEEPIDLE", idle),
        (socket.IPPROTO_TCP, "TCP_KEEPINTVL", max(3, idle // 2)),
        (socket.IPPROTO_TCP, "TCP_KEEPCNT", 3),
        (socket.IPPROTO_TCP, "TCP_USER_TIMEOUT", dead * 1000),
    ):
        opt = getattr(socket, name, None)
        if opt is None:
            continue                      # not offered on this platform
        try:
            sock.setsockopt(level, opt, value)
        except OSError as e:
            print(f"[proxy] could not set {name}: {e}", flush=True)


async def cloud_watchdog(dead_after_s, poll_s=5):
    """Return once the internet monitor has reported no connection for
    `dead_after_s` seconds in a row: a second way to notice a dead cloud
    link, for when the socket itself reports nothing."""
    down_since = None
    while True:
        await asyncio.sleep(poll_s)
        if STATE.internet_up:
            down_since = None
        elif down_since is None:
            down_since = time.time()
        elif time.time() - down_since >= dead_after_s:
            return


def request_cloud_return():
    """Ask the current local session to end so the generator reconnects
    through to the cloud (the dashboard's "Reconnect to Kohler cloud")."""
    STATE.cloud_return_requested = True
    # The generator reconnects within seconds. Send that connection to the
    # cloud even if the internet-stability timer has not run out yet (it
    # restarts with the service, so for the first few minutes after a restart
    # a new connection would otherwise be served locally again).
    STATE.force_cloud_until = time.time() + 180


async def serve_locally(rdc_reader, why):
    """Stand in for the cloud on an established session: keep receiving the
    generator's data. The cloud sends nothing during a normal session
    (recorded 2026-12-19), so there is nothing to answer.

    Ends when the generator closes the connection, or when a return to the
    cloud is asked for: by the dashboard button, or automatically once the
    internet has been stable for `cloud_return_after_s` seconds. That
    setting defaults to `internet_stable_before_proxy_s`; 0 means never, and
    the generator then stays on the proxy until it reconnects by itself.
    The automatic return is what has always happened a few minutes after a
    proxy restart, and the generator reconnects within seconds of it.
    Returns the reason."""
    STATE.set_proxy_mode("local")
    STATE.cloud_connected = False
    STATE.cloud_return_requested = False
    STATE.local_since = time.time()
    print(f"[proxy] serving the generator locally ({why})", flush=True)
    try:
        while True:
            try:
                data = await asyncio.wait_for(rdc_reader.read(8192), timeout=5)
            except asyncio.TimeoutError:
                data = None
            except (ConnectionError, OSError):
                return "generator connection lost"
            if data == b"":
                return "generator closed the connection"
            if data:
                STATE.ingest_buffer(data)
            if STATE.cloud_return_requested:
                return "return to cloud requested"
            after = CFG.get("cloud_return_after_s")
            if after is None:
                after = CFG.get("internet_stable_before_proxy_s", 300)
            if (
                after > 0
                and STATE.internet_up
                and STATE.internet_stable_since
                and (time.time() - STATE.internet_stable_since) >= after
                and check_cloud_reachable()
            ):
                return f"internet stable for {after} s"
    finally:
        STATE.cloud_return_requested = False
        STATE.local_since = None


# ── Connection lifecycle / mode dispatch ───────────────────────────────────

def _interface_ips():
    """IPv4 addresses assigned to this host's network interfaces (Linux)."""
    ips = set()
    try:
        import fcntl
        import struct
        SIOCGIFADDR = 0x8915
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for _idx, name in socket.if_nameindex():
                try:
                    req = struct.pack("256s", name[:15].encode())
                    res = fcntl.ioctl(s.fileno(), SIOCGIFADDR, req)
                    ips.add(socket.inet_ntoa(res[20:24]))
                except OSError:
                    continue
        finally:
            s.close()
    except Exception:
        pass
    return ips


def _local_ips():
    """This host's own IPs, for telling a direct connection from a TPROXY one.

    A TPROXY-diverted socket reports the *cloud's* address as its local
    address; a direct connection (DNS-redirect deployments, no bridge)
    reports one of ours. The hostname lookup alone is not enough: on Debian
    the hostname usually maps to 127.0.1.1, so the LAN address was missed and
    the proxy "relayed" to itself in a loop. Interface addresses and the
    configured listen address are therefore included too. Evaluated per
    connection so config and interface changes are picked up.
    """
    ips = {"0.0.0.0", "127.0.0.1", "::1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ips.add(info[4][0])
    except Exception:
        pass
    ips |= _interface_ips()
    listen = CFG.get("proxy_listen_addr")
    if listen:
        ips.add(listen)
    return ips


async def handle_rdc_connection(rdc_reader, rdc_writer):
    peer = rdc_writer.get_extra_info("peername")
    sock = rdc_writer.get_extra_info("socket")

    orig_dst = None
    if sock:
        try:
            orig_dst = sock.getsockname()
            if orig_dst[0] in _local_ips():
                orig_dst = None  # non-TPROXY connect to us directly
        except Exception:
            pass

    print(
        f"[proxy] RDC connected from {peer}"
        + (f" (orig dst {orig_dst[0]}:{orig_dst[1]})" if orig_dst else ""),
        flush=True,
    )
    STATE.rdc_connected = True
    control.attach(rdc_writer)

    try:
        stable_threshold = CFG.get("internet_stable_before_proxy_s", 300)
        internet_stable = (
            STATE.internet_up
            and STATE.internet_stable_since is not None
            and (time.time() - STATE.internet_stable_since) >= stable_threshold
        )

        if not internet_stable and STATE.internet_up and time.time() < STATE.force_cloud_until:
            print("[proxy] return to cloud was requested — connecting through", flush=True)
            internet_stable = True
        STATE.force_cloud_until = 0

        if internet_stable:
            cloud_ip = orig_dst[0] if orig_dst else check_cloud_reachable()
            cloud_port = orig_dst[1] if orig_dst else None
            if cloud_ip:
                await proxy_mode(rdc_reader, rdc_writer, cloud_ip, cloud_port)
                return

        if have_handshake():
            await local_mode(rdc_reader, rdc_writer)
        else:
            STATE.set_proxy_mode("waiting")
            print("[proxy] no handshake + no stable internet — WAITING mode", flush=True)
            while not STATE.internet_up:
                await asyncio.sleep(5)
            cloud_ip = check_cloud_reachable()
            if cloud_ip:
                await proxy_mode(rdc_reader, rdc_writer, cloud_ip)
            else:
                print("[proxy] cloud unreachable despite internet — closing", flush=True)
                rdc_writer.close()
    finally:
        control.detach(rdc_writer)
        STATE.rdc_connected = False
        STATE.cloud_connected = False
        try:
            rdc_writer.close()            # explicit: do not leave it to garbage collection
        except Exception:
            pass
        print("[proxy] RDC connection ended", flush=True)


async def proxy_mode(rdc_reader, rdc_writer, cloud_ip, cloud_port=None):
    """Bidirectional pass-through. Captures handshake on first run."""
    STATE.set_proxy_mode("proxy")
    STATE.cloud_ip = cloud_ip
    cp = cloud_port or CFG["cloud_port"]
    print(f"[proxy] PROXY mode — connecting to cloud {cloud_ip}:{cp}", flush=True)

    try:
        cloud_reader, cloud_writer = await asyncio.open_connection(cloud_ip, cp)
    except OSError as e:
        print(f"[proxy] cloud connect failed: {e}", flush=True)
        if have_handshake():
            await local_mode(rdc_reader, rdc_writer)
        return

    STATE.cloud_connected = True
    dead_after = CFG.get("cloud_dead_after_s", 60)
    harden_cloud_socket(cloud_writer.get_extra_info("socket"), dead_after)
    cloudlog.mark(f"start cloud={cloud_ip}:{cp}")
    ended = "handshake failed"
    takeover = None

    try:
        cloud_greeting = await read_exactly(cloud_reader, 576, timeout=30)
        if not cloud_greeting or len(cloud_greeting) != 576:
            print("[proxy] failed to read cloud greeting", flush=True)
            return
        cloudlog.record("handshake", cloud_greeting)
        rdc_writer.write(cloud_greeting)
        await rdc_writer.drain()

        rdc_response = await read_exactly(rdc_reader, 576, timeout=30)
        if not rdc_response or len(rdc_response) != 576:
            print("[proxy] failed to read RDC response", flush=True)
            return
        cloudlog.record("handshake-rdc", rdc_response)
        cloud_writer.write(rdc_response)
        await cloud_writer.drain()

        config_msg = await read_exactly(cloud_reader, 36, timeout=30)
        if not config_msg or len(config_msg) != 36:
            print("[proxy] failed to read cloud config", flush=True)
            return
        cloudlog.record("handshake", config_msg)
        rdc_writer.write(config_msg)
        await rdc_writer.drain()

        if not have_handshake():
            HANDSHAKE["cloud_greeting"] = cloud_greeting
            HANDSHAKE["rdc_response"] = rdc_response
            HANDSHAKE["config_msg"] = config_msg
            save_handshake()
            print("[proxy] handshake captured and persisted!", flush=True)

        print("[proxy] handshake complete — forwarding data", flush=True)

        rdc_to_cloud = asyncio.create_task(
            forward_and_tap(rdc_reader, cloud_writer, STATE.ingest_buffer, "rdc->cloud")
        )
        cloud_to_rdc = asyncio.create_task(
            forward_and_tap(cloud_reader, rdc_writer,
                            lambda d: cloudlog.record("cloud->rdc", d), "cloud->rdc")
        )
        watchdog = asyncio.create_task(cloud_watchdog(dead_after))

        done, pending = await asyncio.wait(
            [rdc_to_cloud, cloud_to_rdc, watchdog], return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        results = await asyncio.gather(rdc_to_cloud, cloud_to_rdc, watchdog, return_exceptions=True)
        up, down = results[0], results[1]

        # Who ended it? The generator leaving, or the cloud closing cleanly,
        # is passed on as before. A cloud side that failed or went dead is
        # not the generator's problem: keep its connection and stand in.
        if rdc_to_cloud in done and up == "src_closed":
            ended = "generator closed the connection"
        elif rdc_to_cloud in done and up == "src_error":
            ended = "generator connection lost"
        elif cloud_to_rdc in done and down == "dst_error":
            ended = "generator connection lost"
        elif cloud_to_rdc in done and down == "src_closed" and STATE.internet_up:
            ended = "cloud closed the connection"
        else:
            if watchdog in done:
                why = f"no internet for {dead_after} s"
            elif cloud_to_rdc in done and down == "src_closed":
                why = "cloud connection closed while the internet is down"
            else:
                why = "cloud connection failed"
            takeover = why
    except Exception as e:
        print(f"[proxy] proxy_mode error: {e}", flush=True)
        ended = f"error: {e}"
    finally:
        STATE.cloud_connected = False
        try:
            cloud_writer.close()
            await cloud_writer.wait_closed()
        except Exception:
            pass

    if takeover and CFG.get("local_takeover", True):
        cloudlog.mark(f"cloud side ended: {takeover}; proxy took over")
        ended = await serve_locally(rdc_reader, takeover)
    elif takeover:
        ended = takeover
    cloudlog.mark(f"end: {ended}")
    print(f"[proxy] session ended: {ended}", flush=True)


async def local_mode(rdc_reader, rdc_writer):
    """Replay the captured cloud handshake; absorb telemetry."""
    STATE.set_proxy_mode("local")
    STATE.cloud_connected = False
    print("[proxy] LOCAL mode — serving as cloud", flush=True)

    try:
        rdc_writer.write(HANDSHAKE["cloud_greeting"])
        await rdc_writer.drain()

        rdc_response = await read_exactly(rdc_reader, 576, timeout=30)
        if not rdc_response:
            print("[proxy] RDC didn't respond to greeting", flush=True)
            return

        rdc_writer.write(HANDSHAKE["config_msg"])
        await rdc_writer.drain()
        print("[proxy] local handshake complete — ingesting telemetry", flush=True)

        why = await serve_locally(rdc_reader, "session started without the cloud")
        print(f"[proxy] local session ended: {why}", flush=True)

    except (ConnectionError, asyncio.CancelledError):
        pass
    except Exception as e:
        print(f"[proxy] local_mode error: {e}", flush=True)


# ── Server bootstrap ───────────────────────────────────────────────────────

async def start_server():
    proxy_addr = CFG.get("proxy_listen_addr", "0.0.0.0")
    proxy_port = CFG.get("proxy_port", 5253)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        IP_TRANSPARENT = 19
        sock.setsockopt(socket.SOL_IP, IP_TRANSPARENT, 1)
    except OSError:
        print("[proxy] WARNING: IP_TRANSPARENT not available — TPROXY won't work", flush=True)
    sock.bind((proxy_addr, proxy_port))
    sock.listen(32)
    sock.setblocking(False)

    server = await asyncio.start_server(handle_rdc_connection, sock=sock)
    print(f"[proxy] listening on {proxy_addr}:{proxy_port} (TPROXY)", flush=True)
    return server
