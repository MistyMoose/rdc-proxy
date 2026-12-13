# rdc-proxy

Transparent TCP proxy for the **Kohler RDC2 (Blue Board)** generator
controller. Decodes the plaintext TLV wire protocol in real time, survives
Kohler/Rehlko cloud outages by replaying a captured handshake, and serves a
local-only dashboard.

## This fork

Fork of [andrewroydshayes/rdc-proxy](https://github.com/andrewroydshayes/rdc-proxy)
(v0.4.4) for a DNS-redirect deployment with no Pi and no bridge: the RDC's
DNS 1 points at a small DNS server that answers for the cloud hostname with
the proxy's own address, so the RDC connects to the proxy directly.

Changes from upstream:

- **Direct connections are recognised reliably.** Upstream only trusted the
  hostname lookup, which on Debian maps to 127.0.1.1; a connection arriving on
  the LAN address was mistaken for an intercepted one and the proxy relayed to
  itself in a loop. Interface addresses and `proxy_listen_addr` now count as
  local.
- **Unmapped parameters are recorded** instead of dropped: `/unmapped` (plain
  text) and `/api/unmapped` (JSON) list every parameter id the RDC sends that
  `PARAM_MAP` doesn't know, with decode guesses and recent value history.
- **The power-source banner never guesses.** It shows "unknown" with a reason
  unless the last reported utility voltage supports "Utility" or "Generator"
  and the RDC link is alive (connected, and something received within
  `power_source_max_age_s`, default 120). `/api/status` carries
  `power_source`, `power_source_reason` and `utility_age_s`.
- **Values are held, not expired.** The RDC (firmware 4.0.3 at least) reports
  a value only when it changes and does not repeat it on reconnect, so a
  steady utility voltage can go unreported for hours. Fields that are
  meaningful in every mode are therefore sticky by default instead of
  flipping to "No Data", and the last reported values are saved to
  `<config_dir>/last-values.json` and restored at startup
  (`persist_values`, on by default).
- **Generator state never defaults to Standby.** The dashboard pill shows
  `unknown` until the link is live; `standby` only after it has been live for
  `standby_settle_s` (default 60) with no engine activity; `exercise` /
  `running` only on an engine-speed report newer than `engine_fresh_s`
  (default 60). `/api/status` carries `generator_state` and its reason.
- **Power source and generator state over MQTT.** Both derived values are
  published as Home Assistant enum sensors ("Power Source": `utility` /
  `generator` / `unknown`; "Generator State": `standby` / `exercise` /
  `running` / `unknown`) with the reason as an attribute. They
  are re-evaluated every 5 seconds, so it turns `unknown` when readings go
  stale or the RDC disconnects.
- **Transfer switch decoded.** `0x0960` is the transfer-switch position
  (1 utility, 2 generator) and `0x0961` the sources available (bit 0 utility,
  bit 1 generator), per the parameter labels in Caspian's playback view and a
  logged exercise on a 26RCA. Upstream had `0x0960` as "engineState". Power
  source now comes from the switch position when it has been reported and
  nothing newer contradicts it; generator state uses it to tell a loaded
  exercise or an outage (on generator) from an unloaded exercise (on
  utility), and reports standby when the controller says the generator is
  not a live source.
- **More parameters decoded** (26RCA, RDC2 firmware 4.0.3, from a logged
  unloaded exercise, plus labels seen in Caspian): target engine speed
  `0x044D`, engine-running output `0x3750`, genset state code `0x05BF`,
  exercise mode `0x0E12`, low-oil-pressure switch `0x0463`, local mode
  `0x06AF`, seconds until next maintenance `0x0608`, and two unconfirmed
  readings (governor position `0x0656`, engine start count `0x05E6`).
  `0x0A4A`/`0x0A50` are renamed from generatorVoltageV_3/_4 to
  atsGeneratorVoltageV(_B): the generator voltage measured at the transfer
  switch. The secondary engine speed `0x0663` is no longer published (it
  never returns to zero); retired MQTT entities are removed automatically.
- **Controller events.** `0x2715` (the event that just happened, with the
  controller's own timestamp) and `0x2714` (the currently active condition
  codes) are decoded. Events appear in the dashboard's Events panel, as
  "Last Event" / "Last Event Time" sensors, and in `<config_dir>/events.csv`
  (download at `/events.csv`): a run history that does not depend on the
  cloud. Labels exist for codes 170/173 (exercise started/ended) and 125/126
  (engine start/stopped), inferred from one logged exercise; other codes show
  as "Event N". The connect dump carries no event history.
- **Controller dates** (last/next maintenance, next exercise) are published
  as timestamps. Set `controller_timezone` (e.g. `"America/New_York"`) if
  this host's timezone differs from the controller's.
- **AC power telemetry** (load W and %, current, power factor, apparent and
  reactive power) and two identity strings, with mappings taken from
  [dgrnbrg/rdc-proxy](https://github.com/dgrnbrg/rdc-proxy). Caspian's view of
  a 26RCA under load agrees on true power, percent of rated and current.
- **Parameter change log.** With `"param_log": true`, every value change
  (mapped or not) is appended to `<config_dir>/param-log.csv`, rotated once at
  `param_log_max_mb` (default 20), downloadable at `/param-log.csv`.
- **Dashboard access control**, both off by default and not changeable from
  the dashboard itself:
  - `"web_allowed_ips": ["192.0.2.10"]` — only these client addresses may
    connect (e.g. only your HTTPS reverse proxy).
  - `"web_login": true` — every page and API route needs a signed-in session.
    On first start a one-time **setup code** is printed to the service log;
    open the dashboard, enter the code and choose a username and password.
    After that there is a normal sign-in page, an Account page (change
    password, sign out) and a lockout after repeated failures (5 misses lock
    for 60 s, doubling to 15 min). The account lives in
    `<config_dir>/web-auth.json` (mode 600, password stored only as a hash).
    Forgotten password: `python -m rdc_proxy.resetlogin`, restart the
    service, and use the new setup code.

## What it does

- Sits as a Linux L2 bridge between the RDC and your LAN — zero config on the
  RDC side, no cloud account required after initial pairing.
- In **PROXY mode** it relays RDC ↔ Kohler cloud transparently while tapping
  the stream to decode telemetry.
- In **LOCAL mode** (no internet) it replays a captured cloud handshake so the
  RDC keeps streaming to the Pi instead of faulting.
- Serves a dashboard at `http://<pi>/` with engine state, voltages, frequency,
  runtime hours, utility loss events, and interface counters. Every value has
  a per-field **"No Data"** indicator (red X + badge) so zero readings can't
  be confused with "haven't heard yet" — see
  [PI-SETUP §10d](docs/PI-SETUP.md#10d-understanding-the-no-data-indicator)
  for why some fields (RPM, generator voltage) show "No Data" in standby.

## ⚠️ Use at your own risk

This is an **unofficial, community project** — not made, endorsed, or supported
by Kohler or Rehlko. It runs on your hardware, on your network, near your
expensive generator. **You are responsible for your install.** The proxy is
designed to be passive and read-only on the wire, and has done no harm in
testing on the developer's generator, but we can't guarantee nothing odd will
happen on yours. If you're not comfortable tinkering near a generator, don't.

**Nothing leaves your Pi.** No telemetry, no analytics, no phone-home. The
only outbound network traffic is (a) the generator's existing connection to
Kohler's cloud — which is unchanged — and (b) package downloads from apt and
PyPI the first time you install. All decoding, storage, and the dashboard stay
on the Pi.

**The source is open; read it before running it.** MIT-licensed, all three
packages on GitHub ([rdc-proxy](https://github.com/andrewroydshayes/rdc-proxy),
[rdc-proxy-unifi](https://github.com/andrewroydshayes/rdc-proxy-unifi),
[rdc-correlate](https://github.com/andrewroydshayes/rdc-correlate)). The
installer is a ~200-line bash script. If you'd rather not `curl | sudo bash`,
clone the repo, read it, run it yourself.

**No warranty.** Per the MIT license, the software is provided **"AS IS,"
without warranty of any kind**, express or implied — including merchantability,
fitness for a particular purpose, and non-infringement. The authors are not
liable for any claim, damages, or other liability arising from use of this
software. If Kohler changes their wire protocol, this project could break, and
there is no guarantee it will be updated.

**Observing traffic on your own network is your right.** rdc-proxy is a
passive bridge on your LAN between two pieces of hardware you own. Kohler
has no legal standing over packets on your wire. US copyright law
([DMCA §1201(f)](https://www.law.cornell.edu/uscode/text/17/1201)) explicitly
permits reverse engineering for interoperability with equipment you own.
rdc-proxy does **not** use Kohler's cloud API, does **not** access the
service in an automated way, and does **not** share account access — it just
watches packets fly by on your network. If you plan to go further and
automate calls to Kohler's cloud API on top of this, that's a separate
question — see [rdc-correlate](https://github.com/andrewroydshayes/rdc-correlate)
for that discussion.

The full "please read before starting" block is also at the top of
[docs/PI-SETUP.md](docs/PI-SETUP.md#important--please-read-before-starting).

## Quick start (fresh Raspberry Pi)

See **[docs/PI-SETUP.md](docs/PI-SETUP.md)** for the full flash-to-running
walkthrough. The short version once you're SSH'd into the Pi:

```bash
curl -fsSL https://raw.githubusercontent.com/andrewroydshayes/rdc-proxy/main/install/install.sh \
  | sudo RDC_IP=10.0.0.50 bash
```

## Architecture

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for module layout, the
plugin contract, and the TPROXY-on-bridge gotchas.

## Plugins

External integrations live in separate packages that register under the
`rdc_proxy.plugins` entry-point group. Install a plugin with pip after
rdc-proxy is up — it's picked up automatically on next service restart.

## MQTT / Home Assistant

rdc-proxy can publish decoded telemetry to MQTT and advertise sensors through
Home Assistant MQTT discovery. It is disabled by default. Add an `mqtt` block
to `/etc/rdc-proxy/config.json` and restart the service:

```json
{
  "mqtt": {
    "enabled": true,
    "host": "homeassistant.local",
    "port": 1883,
    "username": "mqtt-user",
    "password": "mqtt-password",
    "base_topic": "rdc_proxy",
    "device_name": "Generator",
    "discovery_prefix": "homeassistant"
  }
}
```

Each decoded field is retained at `rdc_proxy/<field>`, with discovery configs
published under `homeassistant/sensor/<serial-number>/<field>/config` once the
controller reports its serial number. Set `device_id` if you want a fixed
discovery identifier instead of the serial number.

## Development

```bash
# Run tests
pip install -e ".[dev]"
pytest

# Run locally (without systemd)
python -m rdc_proxy
```

## Status

Runs in production on a Raspberry Pi 4 monitoring a Kohler 20 kW RDC2
generator. See the
[rdc-protocol-research](https://github.com/andrewroydshayes/rdc-protocol-research)
repo for handshake reverse-engineering notes and the parameter-mapping
registry.

## License

[MIT](LICENSE). Provided "AS IS," without warranty. See the full disclaimer
in the [Use at your own risk](#️-use-at-your-own-risk) section above.
