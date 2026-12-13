"""TLV wire protocol decoder for the Kohler RDC.

Pure / stateless: takes raw bytes, yields decoded records. Safe to import from
any module without side effects.
"""

import struct

# Names follow the labelled parameter list posted in
# andrewroydshayes/rdc-protocol-research issue #2 (gorlinj) and the findings in
# issue #1 (M1K3SD1), checked against a logged exercise on a 26RCA (fw 4.0.3)
# and Caspian's parameter view. Field names kept from upstream where they
# were right, so existing dashboards and entities carry on.
PARAM_MAP = {
    # ── Engine metering ──
    0x044C: ("engineSpeedRpm",        "raw",   "RPM"),
    0x044D: ("engineTargetSpeedRpm",  "raw",   "RPM"),   # 3600 from start to stop, else 0
    0x044E: ("engineOilPressureKpa",  "raw",   "kPa"),   # always 0 on air-cooled units
    0x044F: ("engineCoolantTempC",    "raw",   "C"),     # always 0 on air-cooled units
    0x0453: ("batteryVoltageV",       "div10", "V"),
    0x045B: ("lubeOilTempC",          "raw",   "C"),
    0x045D: ("controllerTempC",       "raw",   "C"),
    0x0463: ("lowOilPressureSwitch",  "raw",   ""),
    0x0469: ("engineCompartmentTempC", "raw",  "C"),
    # Air-cooled firmware reuses three "personality" slots for live values:
    0x0656: ("engineHeadTempF",       "raw",   "F"),     # -20 when idle; one bogus ~1020 at each start
    0x0661: ("governorPct",           "div100", "%"),
    0x0663: ("engineSpeedRpm_2",      "raw",   "RPM"),   # sticks at the last running speed
    # ── Generator metering (zero on units without current transformers) ──
    0x0519: ("generatorPowerFactorL1",      "raw",   "%"),
    0x051C: ("generatorPowerFactor",        "raw",   "%"),
    0x051D: ("generatorApparentPowerL1VA",  "div10", "VA"),
    0x0523: ("generatorApparentPowerVA",    "div10", "VA"),
    0x0525: ("generatorReactivePowerL1VAR", "div10", "VAR"),
    0x052B: ("generatorReactivePowerVAR",   "div10", "VAR"),
    0x052D: ("generatorLoadL1W",            "div10", "W"),
    0x0533: ("generatorLoadW",              "div10", "W"),   # true total power
    0x0535: ("generatorLoadPercent",        "raw",   "%"),
    0x0536: ("generatorVoltageV",     "div10", "V"),     # L1-L2
    0x053C: ("generatorVoltageV_2",   "div10", "V"),     # average line to line
    0x054C: ("generatorCurrentA",     "div10", "A"),     # average
    0x054E: ("engineFrequencyHz",     "div10", "Hz"),    # generator frequency
    # ── Genset info ──
    0x058D: ("serialNumber",          "str",   ""),
    0x0597: ("alternatorPartNumber",  "str",   ""),
    0x05A1: ("controllerSerialNumber", "str",  ""),
    0x05A3: ("modelCode",             "str",   ""),      # engine part number
    0x05AD: ("engineModel",           "str",   ""),
    0x05B1: ("engineSerialNumber",    "str",   ""),
    0x05BF: ("generatorStatusCode",   "raw",   ""),      # genset state, see GENSET_STATES
    # ── Run time ── (0x05E2/0x05F6 were swapped upstream; on this unit total
    # 35.6 h vs 12.4 h since maintenance, and 0x05F6 + 0x05F2 = the 150 h interval)
    0x05DC: ("timestamp",             "raw",   ""),      # controller clock, ~1 Hz
    0x05E0: ("totalOperationHours",   "div10", "h"),     # controller powered-on hours
    0x05E2: ("totalRuntimeHours",     "div10", "h"),     # engine total run time
    0x05E4: ("totalLoadedRuntimeHours", "div10", "h"),
    0x05E6: ("engineStartCount",      "raw",   ""),
    0x05EC: ("lastMaintenanceTime",   "raw",   ""),
    0x05F2: ("maintenanceDueInHours", "div10", "h"),     # engine run time until maintenance
    0x05F4: ("totalOperationHours_2", "div10", "h"),
    0x05F6: ("maintHoursSinceLast",   "div10", "h"),
    0x0602: ("nextMaintenanceTime",   "raw",   ""),
    0x0606: ("maintenancePeriodDays", "raw",   "d"),
    0x0608: ("maintenanceDueInS",     "raw",   "s"),
    0x06A8: ("gensetPowerRatingKw",   "div10", "kW"),
    0x06AF: ("localStartMode",        "raw",   ""),
    # ── Transfer switch ── (upstream called 0x0960 "engineState")
    0x0960: ("atsPosition",           "raw",   ""),      # contactor position: 1 utility, 2 generator
    0x0961: ("atsSourcesAvailable",   "raw",   ""),      # bit 0 utility, bit 1 generator
    0x0A92: ("atsPosition_2",         "raw",   ""),
    0x09E6: ("utilityVoltageV",       "div10", "V"),     # source 1, L1-L2
    0x09EC: ("utilityVoltageV_B",     "div10", "V"),     # source 1, average
    0x09FE: ("utilityFrequencyHz",    "div10", "Hz"),
    0x0A4A: ("atsGeneratorVoltageV",   "div10", "V"),    # source 2, L1-L2
    0x0A50: ("atsGeneratorVoltageV_B", "div10", "V"),    # source 2, average
    0x0A62: ("engineFrequencyHz_2",   "div10", "Hz"),    # source 2 frequency
    # ── Exercise ──
    0x0E10: ("exerciseInterval",      "raw",   ""),      # 5 weekly, 6 bi-weekly
    0x0E11: ("exerciseDurationMin",   "raw",   "min"),
    0x0E12: ("exerciseMode",          "raw",   ""),      # 0 off, 1 unloaded full speed, 2 unloaded, 3 loaded full speed
    0x0E14: ("nextExerciseTime",      "raw",   ""),
    # ── Digital outputs ──
    0x3750: ("engineRunningOutput",   "raw",   ""),      # output B1 on this unit: 1 while the engine runs
    0x378C: ("loadShed_HVAC_A",       "raw",   ""),      # outputs B7-B12: 1 = circuit shed
    0x3796: ("loadShed_HVAC_B",       "raw",   ""),
    0x37A0: ("loadShed_Load_A",       "raw",   ""),
    0x37AA: ("loadShed_Load_B",       "raw",   ""),
    0x37B4: ("loadShed_Load_C",       "raw",   ""),
    0x37BE: ("loadShed_Load_D",       "raw",   ""),
}

# Genset state (0x05BF). 0-18 from issue #1 (20RCAL, fw 3.4.5); 17 seen here
# on fw 4.0.3 during an unloaded full-speed exercise; 11 in Caspian during a
# loaded one. The value is a speed/phase, not a reason for running.
GENSET_STATES = {
    0: "Off", 1: "Cranking", 4: "Running", 5: "Running to stop", 6: "Stopping",
    7: "Crank on", 10: "Variable-speed exercise", 11: "Loaded exercise",
    15: "Standby", 17: "Unloaded full-speed exercise", 18: "Full-speed diagnostics",
}
GENSET_STATE_OFF = 0
GENSET_STATE_STANDBY = 15
GENSET_EXERCISE_STATES = {10, 11, 17, 18}


def genset_state_label(code):
    return GENSET_STATES.get(code, f"State {code}")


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
    if transform == "div100":
        return round(raw / 100.0, 2)
    return raw


# The session-start dump can carry the whole event history in one record
# (tens of kilobytes), so frames are far larger than the few hundred bytes of
# steady-state telemetry.
MAX_FRAME_LEN = 4 * 1024 * 1024


def _frame_records(body, count):
    """Records of one frame body, or None if it does not parse exactly."""
    off, recs = 0, []
    for _ in range(count):
        if off + 8 > len(body):
            return None
        rid = struct.unpack_from("<H", body, off)[0]
        vlen = struct.unpack_from("<I", body, off + 4)[0]
        if off + 8 + vlen + 2 > len(body):
            return None
        recs.append((rid, vlen, bytes(body[off + 8: off + 8 + vlen])))
        off += 8 + vlen + 2
    return recs if off == len(body) else None


class StreamParser:
    """Reassembles TLV frames from a TCP byte stream.

    Data arrives in arbitrary chunks: a frame can straddle two reads, and the
    session-start dump is much larger than one read. Bytes are buffered until
    a whole frame is present. If a would-be frame stays incomplete for
    STALL_S it is treated as a false header and skipped.
    """

    STALL_S = 30

    def __init__(self):
        self.buf = bytearray()
        self._partial_since = None

    def reset(self):
        self.buf.clear()
        self._partial_since = None

    def feed(self, data, now=0.0):
        self.buf += data
        buf, out, i, n = self.buf, [], 0, len(self.buf)
        while n - i >= 12:
            lf = struct.unpack_from("<I", buf, i)[0]
            ver = struct.unpack_from("<H", buf, i + 4)[0]
            if ver != 2 or lf < 14 or lf > MAX_FRAME_LEN:
                i += 1
                continue
            if i + lf > n:
                if self._partial_since is None:
                    self._partial_since = now
                elif now - self._partial_since > self.STALL_S:
                    self._partial_since = None
                    i += 1
                    continue
                break
            count = struct.unpack_from("<H", buf, i + 6)[0]
            recs = _frame_records(memoryview(buf)[i + 12: i + lf], count)
            if recs is None:
                i += 1
                continue
            out.extend(recs)
            i += lf
            self._partial_since = None
        del buf[:i]
        return out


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
        if ver != 2 or lf < 14 or lf > MAX_FRAME_LEN or i + lf > N:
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
# 0x2715 carries the event(s) that just happened and 0x2714 the conditions
# currently active; at session start the controller also sends its whole
# event history in one such record. Layout worked out by M1K3SD1
# (rdc-protocol-research issue #1): a u32 count, then 50-byte entries:
#   0  u16 event code          2  u64 timestamp (.NET ticks, controller local)
#   28 u32 sub-type (28 value dropped, 29 value rose, 31 plain state event)
#   32 u16 related parameter id (0 if none)
EVENT_PARAM = 0x2715
ACTIVE_CONDITIONS_PARAM = 0x2714
EVENT_RECORD_LEN = 50
EVENT_HISTORY_MIN = 16        # more entries than this with timestamps = history dump

EVENT_LABELS = {
    125: "Engine start",                      # 0x7D
    126: "Engine stop",                       # 0x7E
    134: "Settings changed",                  # 0x86
    164: "Utility restored, transfer back",   # 0xA4
    165: "Transfer to generator",             # 0xA5
    170: "Exercise started",                  # seen here on a manually started exercise
    171: "Scheduled exercise started",        # 0xAB
    173: "Exercise complete",                 # 0xAD
}
EXERCISE_START_EVENTS = {170, 171}
THRESHOLD_EVENT = 1


def event_label(code, subtype=None, param=None):
    if code == THRESHOLD_EVENT and param:
        name = PARAM_MAP.get(param, (f"0x{param:04X}",))[0]
        how = {28: "dropped", 29: "rose"}.get(subtype, "changed")
        return f"Threshold: {name} {how}"
    return EVENT_LABELS.get(code, f"Event {code}")


def parse_event_records(val):
    """[(code, ticks_or_None, subtype, param), ...] from a 0x2715 / 0x2714
    value; [] if it is not a whole number of 50-byte entries."""
    if len(val) < 4:
        return []
    count = struct.unpack_from("<I", val, 0)[0]
    if len(val) != 4 + count * EVENT_RECORD_LEN:
        return []
    out = []
    for i in range(count):
        off = 4 + i * EVENT_RECORD_LEN
        code = struct.unpack_from("<H", val, off)[0]
        ticks = struct.unpack_from("<q", val, off + 2)[0]
        subtype = struct.unpack_from("<I", val, off + 28)[0]
        param = struct.unpack_from("<H", val, off + 32)[0]
        out.append((code, ticks if ticks > 0 else None, subtype, param))
    return out
