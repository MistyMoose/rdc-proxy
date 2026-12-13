"""TLV wire protocol decoder for the Kohler RDC.

Pure / stateless: takes raw bytes, yields decoded records. Safe to import from
any module without side effects.
"""

import struct

PARAM_MAP = {
    0x044C: ("engineSpeedRpm",        "raw",   "RPM"),
    0x0663: ("engineSpeedRpm_2",      "raw",   "RPM"),
    0x054E: ("engineFrequencyHz",     "div10", "Hz"),
    0x0A62: ("engineFrequencyHz_2",   "div10", "Hz"),
    0x0536: ("generatorVoltageV",     "div10", "V"),
    0x053C: ("generatorVoltageV_2",   "div10", "V"),
    # Generator-side voltage as measured at the transfer switch: moves in the
    # same coarse steps as utility voltage and is 0 when the engine is off.
    # (Upstream called these generatorVoltageV_3/_4.)
    0x0A4A: ("atsGeneratorVoltageV",   "div10", "V"),
    0x0A50: ("atsGeneratorVoltageV_B", "div10", "V"),
    0x09E6: ("utilityVoltageV",       "div10", "V"),
    0x09EC: ("utilityVoltageV_B",     "div10", "V"),
    0x09FE: ("utilityFrequencyHz",    "div10", "Hz"),
    0x0453: ("batteryVoltageV",       "div10", "V"),
    0x045B: ("lubeOilTempC",          "raw",   "C"),
    0x045D: ("controllerTempC",       "raw",   "C"),
    0x05E0: ("totalOperationHours",   "div10", "h"),
    0x05F4: ("totalOperationHours_2", "div10", "h"),
    0x05F6: ("totalRuntimeHours",     "div10", "h"),
    0x05E2: ("maintHoursSinceLast",   "div10", "h"),
    0x05DC: ("timestamp",             "raw",   ""),
    0x058D: ("serialNumber",          "str",   ""),
    0x0597: ("controllerHardwareVersion", "str", ""),    # e.g. "GC118668-1" (from dgrnbrg/rdc-proxy)
    0x05AD: ("engineModel",           "str",   ""),      # e.g. "CH-1006"
    0x05A3: ("modelCode",             "str",   ""),
    # Controller dates, as .NET ticks in the controller's local time.
    0x05EC: ("lastMaintenanceTime",   "raw",   ""),
    0x0602: ("nextMaintenanceTime",   "raw",   ""),
    0x0E14: ("nextExerciseTime",      "raw",   ""),
    # AC power telemetry, mappings taken from dgrnbrg/rdc-proxy. Caspian's
    # parameter view of a 26RCA in a loaded exercise agrees on 0x0533 (true W,
    # /10), 0x0535 (% rated) and 0x054C (average amps, /10). An unloaded
    # exercise never reports them.
    0x052D: ("generatorLoadW",              "div10", "W"),
    0x0533: ("generatorLoadW_2",            "div10", "W"),
    0x0535: ("generatorLoadPercent",        "raw",   "%"),
    0x054C: ("generatorCurrentA",           "div10", "A"),
    0x0519: ("generatorPowerFactor",        "raw",   "%"),
    0x051D: ("generatorApparentPowerVA",    "div10", "VA"),
    0x0523: ("generatorApparentPowerVA_2",  "div10", "VA"),
    0x0525: ("generatorReactivePowerVAR",   "div10", "VAR"),
    0x052B: ("generatorReactivePowerVAR_2", "div10", "VAR"),
    # Transfer switch. Upstream called 0x0960 "engineState" (1 standby,
    # 2 running) from outage captures; Caspian's parameter view labels it
    # "ATS Pos" (2 = Generator) and 0x0961 "ATS Src" (3 = Source 1 + Source 2).
    # A logged unloaded exercise on a 26RCA agrees: 0x0961 went 1 -> 3 when
    # generator output came up and back to 1 when it dropped, and 0x0960
    # never changed.
    0x0960: ("atsPosition",           "raw",   ""),      # 1 utility, 2 generator
    0x0961: ("atsSourcesAvailable",   "raw",   ""),      # bit 0 utility, bit 1 generator
    0x0E12: ("exerciseMode",          "raw",   ""),      # 3 loaded full speed (per Caspian)
    0x0463: ("lowOilPressureSwitch",  "raw",   ""),      # per Caspian ("LOP Sw")
    0x06AF: ("localMode",             "raw",   ""),      # per Caspian ("Local Mode")
    0x044D: ("engineTargetSpeedRpm",  "raw",   "RPM"),   # 3600 from start to stop, else 0
    0x3750: ("engineRunningOutput",   "raw",   ""),      # 1 while the engine runs
    0x05BF: ("generatorStatusCode",   "raw",   ""),      # "Genset State": 1 start, 17 unloaded run, 11 loaded exercise, 4/6 stopping, 15 idle
    0x0608: ("maintenanceDueInS",     "raw",   "s"),     # counts down to the next-maintenance date
    # Unconfirmed readings of what was observed:
    0x0656: ("governorPositionPct",   "div10", "%"),     # ~102 at crank, 31-34 running, -2 at stop
    0x05E6: ("engineStartCount",      "raw",   ""),      # reported once, shortly after start
    0x0A92: ("atsPosition_2",         "raw",   ""),      # mirror of 0x0960
    0x378C: ("loadShed_HVAC_A",       "raw",   ""),
    0x3796: ("loadShed_HVAC_B",       "raw",   ""),
    0x37A0: ("loadShed_Load_A",       "raw",   ""),
    0x37AA: ("loadShed_Load_B",       "raw",   ""),
    0x37B4: ("loadShed_Load_C",       "raw",   ""),
    0x37BE: ("loadShed_Load_D",       "raw",   ""),
}


def decode_value(raw_bytes, vlen, transform):
    if transform == "str":
        return raw_bytes.rstrip(b"\x00").decode("ascii", errors="replace")
    if vlen == 4:
        raw = struct.unpack("<i", raw_bytes)[0]
    elif vlen == 8:
        raw = struct.unpack("<q", raw_bytes)[0]
    else:
        return None
    if transform == "div10":
        return round(raw / 10.0, 2)
    return raw


def iter_tlv_records(buf):
    """Yield (param_id, vlen, value_bytes) for EVERY record, mapped or not.

    Format (little-endian throughout):
      Header 12B: [len:u32][ver=2:u16][record_count:u16][rsvd:u32]
      Record:    [param_id:u16][type=0x00c0:u16][vlen:u32][value:vlen][pad=0:u16]
    """
    i, N = 0, len(buf)
    while i + 12 <= N:
        lf = struct.unpack_from("<I", buf, i)[0]
        ver = struct.unpack_from("<H", buf, i + 4)[0]
        if ver != 2 or lf < 14 or lf > 4096 or i + lf > N:
            i += 1
            continue
        count = struct.unpack_from("<H", buf, i + 6)[0]
        body = buf[i + 12: i + lf]
        off = 0
        ok = True
        recs = []
        for _ in range(count):
            if off + 8 > len(body):
                ok = False
                break
            rid = struct.unpack_from("<H", body, off)[0]
            vlen = struct.unpack_from("<I", body, off + 4)[0]
            if off + 8 + vlen + 2 > len(body):
                ok = False
                break
            val = body[off + 8: off + 8 + vlen]
            off += 8 + vlen + 2
            recs.append((rid, vlen, val))
        if not ok or off != len(body):
            i += 1
            continue
        yield from recs
        i += lf


def parse_tlv_records(buf):
    """Yield (param_id, decoded_name, decoded_value, units) for mapped records."""
    for rid, vlen, val in iter_tlv_records(buf):
        meta = PARAM_MAP.get(rid)
        if meta:
            name, transform, units = meta
            decoded = decode_value(val, vlen, transform)
            if decoded is not None:
                yield rid, name, decoded, units


def describe_raw(val, vlen):
    """Best-effort readings of an undecoded value, for parameter discovery."""
    out = {"vlen": vlen, "hex": val.hex()}
    if vlen == 4:
        out["int"] = struct.unpack("<i", val)[0]
    elif vlen == 8:
        out["int"] = struct.unpack("<q", val)[0]
    text = val.rstrip(b"\x00")
    if text and all(32 <= b < 127 for b in text):
        out["text"] = text.decode("ascii")
    return out


# ── Controller events ──────────────────────────────────────────────────────
# 0x2715 carries the event(s) that just happened; 0x2714 lists the conditions
# currently active. Both are a u32 count followed by 50-byte records that
# start with a u16 code; event records also hold a timestamp (.NET ticks,
# controller local time) at record offset 2. Neither is part of the connect
# dump: they are only sent when something happens.
EVENT_PARAM = 0x2715
ACTIVE_CONDITIONS_PARAM = 0x2714
EVENT_RECORD_LEN = 50

# Labels inferred from the timing of one unloaded exercise on a 26RCA; the
# cloud's "last run" time equals the timestamp of event 125.
EVENT_LABELS = {
    170: "Exercise started",
    173: "Exercise ended",
    125: "Engine start",
    126: "Engine stopped",
}


def event_label(code):
    return EVENT_LABELS.get(code, f"Event {code}")


def parse_event_records(val):
    """[(code, ticks_or_None), ...] from a 0x2715 / 0x2714 value; [] if malformed."""
    if len(val) < 4:
        return []
    count = struct.unpack_from("<I", val, 0)[0]
    if count > 64 or len(val) != 4 + count * EVENT_RECORD_LEN:
        return []
    out = []
    for i in range(count):
        off = 4 + i * EVENT_RECORD_LEN
        code = struct.unpack_from("<H", val, off)[0]
        ticks = struct.unpack_from("<q", val, off + 2)[0]
        out.append((code, ticks if ticks > 0 else None))
    return out
