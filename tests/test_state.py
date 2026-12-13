"""GeneratorState ingest, snapshot, side channels, and handshake persistence."""

import json
import struct
from pathlib import Path

from rdc_proxy import state as state_mod
from rdc_proxy.state import GeneratorState, HANDSHAKE, handshake_path, load_handshake, save_handshake


def _build_frame_for_rpm(rpm):
    body = struct.pack("<HHI", 0x044C, 0x00C0, 4) + struct.pack("<i", rpm) + struct.pack("<H", 0)
    return struct.pack("<IHHI", 12 + len(body), 2, 1, 0) + body


def test_fresh_state_defaults(fresh_state):
    assert fresh_state.proxy_mode == "startup"
    assert fresh_state.rdc_connected is False
    assert fresh_state.cloud_connected is False
    assert fresh_state.get_side_channels() == {}


def test_ingest_updates_values(fresh_state):
    fresh_state.ingest_buffer(_build_frame_for_rpm(3600))
    snap = fresh_state.snapshot()
    assert snap["values"]["engineSpeedRpm"] == 3600


def test_display_mode_standby(fresh_state):
    fresh_state.update("engineSpeedRpm", 0)
    fresh_state.update("utilityVoltageV", 240.5)
    assert fresh_state.get_display_mode() == "standby"


def test_display_mode_exercise(fresh_state):
    # Engine running AND utility OK => exercise
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.update("utilityVoltageV", 240.5)
    assert fresh_state.get_display_mode() == "exercise"


def test_display_mode_running(fresh_state):
    # Engine running AND utility dead => real outage
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.update("utilityVoltageV", 0)
    assert fresh_state.get_display_mode() == "running"


def test_gen_start_event_on_utility_loss(fresh_state):
    fresh_state.update("utilityVoltageV", 240.5)
    fresh_state.update("utilityVoltageV", 0)
    assert fresh_state.gen_started_at is not None
    events = fresh_state.snapshot()["events"]
    assert any("Utility power lost" in e["msg"] for e in events)


def test_gen_stop_event_on_utility_return(fresh_state):
    fresh_state.update("utilityVoltageV", 240.5)
    fresh_state.update("utilityVoltageV", 0)
    fresh_state.update("utilityVoltageV", 240.5)
    assert fresh_state.gen_started_at is None
    events = fresh_state.snapshot()["events"]
    assert any("Utility restored" in e["msg"] for e in events)


def test_temp_f_derived_from_c(fresh_state):
    fresh_state.update("lubeOilTempC", 100)
    snap = fresh_state.snapshot()
    assert snap["values"]["oilTempF"] == 212.0


def test_side_channel_roundtrip(fresh_state):
    fresh_state.update_side_channel("unifi", {"rx": 123, "tx": 456})
    got = fresh_state.get_side_channels()
    assert got == {"unifi": {"rx": 123, "tx": 456}}


def test_side_channel_is_isolated_from_caller_mutation(fresh_state):
    data = {"rx": 1}
    fresh_state.update_side_channel("s", data)
    data["rx"] = 999
    assert fresh_state.get_side_channels()["s"]["rx"] == 1


def test_snapshot_includes_side_channels(fresh_state):
    fresh_state.update_side_channel("unifi", {"port": 9, "errors": 0})
    snap = fresh_state.snapshot()
    assert snap["side_channels"] == {"unifi": {"port": 9, "errors": 0}}


def test_oil_reset_zeros_counter(fresh_state):
    fresh_state.update("totalRuntimeHours", 100.0)
    fresh_state.reset_oil_check()
    snap = fresh_state.snapshot()
    assert snap["oil_runtime_since_check"] == 0.0
    assert any("Oil check" in e["msg"] for e in snap["events"])


def test_handshake_save_load_roundtrip(tmp_path, monkeypatch, reset_handshake):
    monkeypatch.setitem(state_mod.CFG, "config_dir", str(tmp_path))
    HANDSHAKE["cloud_greeting"] = b"\xde\xad\xbe\xef" * 144
    HANDSHAKE["rdc_response"] = b"\xca\xfe\xba\xbe" * 144
    HANDSHAKE["config_msg"] = bytes(36)
    save_handshake()

    assert Path(handshake_path()).exists()
    HANDSHAKE["cloud_greeting"] = None
    HANDSHAKE["rdc_response"] = None
    HANDSHAKE["config_msg"] = None
    assert load_handshake() is True
    assert HANDSHAKE["cloud_greeting"] == b"\xde\xad\xbe\xef" * 144
    assert HANDSHAKE["config_msg"] == bytes(36)


def test_handshake_have_requires_greeting_and_config(reset_handshake):
    from rdc_proxy.state import have_handshake
    assert have_handshake() is False
    HANDSHAKE["cloud_greeting"] = b"x" * 576
    assert have_handshake() is False
    HANDSHAKE["config_msg"] = b"y" * 36
    assert have_handshake() is True


# ── Per-mode stale pruning ─────────────────────────────────────────────────

def test_snapshot_uses_per_mode_threshold(fresh_state, isolated_cfg):
    # controllerTempC threshold in standby = 1800; exercise = 120. Age it
    # to 200s and verify it's kept in standby, pruned in exercise.
    import time
    fresh_state.update("controllerTempC", 55.0)
    fresh_state.value_timestamps["controllerTempC"] = time.time() - 200

    # standby mode (engine off, utility OK)
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("engineSpeedRpm", 0)
    assert "controllerTempC" in fresh_state.snapshot()["values"]

    # exercise mode (engine on, utility OK)
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.value_timestamps["controllerTempC"] = time.time() - 200  # re-age after engineSpeedRpm update
    snap = fresh_state.snapshot()
    assert snap["mode"] == "exercise"
    assert "controllerTempC" not in snap["values"]


def test_engine_gated_field_pruned_in_standby(fresh_state, isolated_cfg):
    # engineSpeedRpm has no 'standby' entry in STALE_THRESHOLDS_DEFAULTS.
    # Its value should be pruned in standby regardless of freshness.
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("engineSpeedRpm", 0)  # just updated, but...
    snap = fresh_state.snapshot()
    assert snap["mode"] == "standby"
    assert "engineSpeedRpm" not in snap["values"]


def test_engine_gated_field_visible_in_exercise(fresh_state, isolated_cfg):
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("engineSpeedRpm", 3600)
    snap = fresh_state.snapshot()
    assert snap["mode"] == "exercise"
    assert snap["values"]["engineSpeedRpm"] == 3600


def test_snapshot_exposes_visibility_for_current_mode(fresh_state, isolated_cfg):
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("engineSpeedRpm", 0)
    snap = fresh_state.snapshot()
    # standby hides engine-gated fields by default
    assert snap["visibility"].get("engineSpeedRpm") is False
    # exercise/running defaults not in standby dict → absent here
    assert "totalRuntimeHours" in snap["visibility"]


def test_snapshot_visibility_switches_with_mode(fresh_state, isolated_cfg):
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("engineSpeedRpm", 3600)
    snap = fresh_state.snapshot()
    assert snap["mode"] == "exercise"
    # exercise mode visibility defaults are empty → snapshot exposes empty dict
    assert snap["visibility"] == {}


def test_stale_threshold_fallback_for_unknown_field(fresh_state, isolated_cfg):
    # A field NOT in stale_thresholds → uses global stale_seconds fallback.
    import time
    isolated_cfg["stale_seconds"] = 10
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("someCustomField", 42)
    # 5s old → fresh
    fresh_state.value_timestamps["someCustomField"] = time.time() - 5
    assert "someCustomField" in fresh_state.snapshot()["values"]
    # 20s old → stale
    fresh_state.value_timestamps["someCustomField"] = time.time() - 20
    assert "someCustomField" not in fresh_state.snapshot()["values"]


def test_sticky_threshold_never_prunes(fresh_state, isolated_cfg):
    # modelCode is configured with -1 (sticky) in every mode. Even an
    # hour-old value should still appear in the snapshot.
    import time
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("modelCode", "CH1000")
    fresh_state.value_timestamps["modelCode"] = time.time() - 3600
    snap = fresh_state.snapshot()
    assert snap["values"]["modelCode"] == "CH1000"


def test_sticky_threshold_custom_field(fresh_state, isolated_cfg):
    # User can mark any field as sticky via -1.
    import time
    isolated_cfg["stale_thresholds"]["customStickyField"] = {
        "standby": -1, "exercise": -1, "running": -1,
    }
    fresh_state.update("utilityVoltageV", 240.0)
    fresh_state.update("customStickyField", "once")
    fresh_state.value_timestamps["customStickyField"] = time.time() - 99999
    assert fresh_state.snapshot()["values"]["customStickyField"] == "once"


def _frame(records):
    """records: [(param_id, value_bytes)] -> one TLV frame."""
    body = b"".join(
        struct.pack("<HHI", rid, 0x00C0, len(val)) + val + struct.pack("<H", 0)
        for rid, val in records
    )
    return struct.pack("<IHHI", 12 + len(body), 2, len(records), 0) + body


def test_unmapped_params_are_recorded_and_mapped_still_decode(fresh_state):
    fresh_state.ingest_buffer(_frame([
        (0x044C, struct.pack("<i", 3600)),     # mapped: engineSpeedRpm
        (0x7777, struct.pack("<i", 482)),      # unmapped int
        (0x7778, b"ABC\x00"),                  # unmapped text (also a 4-byte int)
    ]))
    assert fresh_state.snapshot()["values"]["engineSpeedRpm"] == 3600
    rows = {r["id"]: r for r in fresh_state.get_unmapped()}
    assert set(rows) == {"0x7777", "0x7778"}
    assert rows["0x7777"]["int"] == 482 and rows["0x7777"]["div10"] == 48.2
    assert rows["0x7778"]["text"] == "ABC"
    assert rows["0x7777"]["count"] == 1 and rows["0x7777"]["changes"] == 0


def test_unmapped_tracks_changes_and_history(fresh_state):
    for v in (10, 10, 25):
        fresh_state.ingest_buffer(_frame([(0x7777, struct.pack("<i", v))]))
    row = fresh_state.get_unmapped()[0]
    assert row["count"] == 3 and row["changes"] == 1 and row["int"] == 25
    assert [h[1] for h in row["history"]] == [10, 25]


def test_mapped_param_with_unreadable_shape_is_reported(fresh_state):
    fresh_state.ingest_buffer(_frame([(0x044C, b"\x01\x02")]))  # rpm id, 2-byte value
    row = fresh_state.get_unmapped()[0]
    assert row["id"] == "0x044C" and row["mapped_name"] == "engineSpeedRpm"
    assert "engineSpeedRpm" not in fresh_state.snapshot()["values"]


def test_unmapped_web_endpoints(fresh_state, monkeypatch):
    from rdc_proxy import web
    monkeypatch.setattr(web, "STATE", fresh_state)
    client = web.app.test_client()
    assert "no unmapped parameters" in client.get("/unmapped").get_data(as_text=True)
    fresh_state.ingest_buffer(_frame([(0x7777, struct.pack("<i", 482))]))
    data = client.get("/api/unmapped").get_json()
    assert data["count"] == 1 and data["params"][0]["id"] == "0x7777"
    text = client.get("/unmapped").get_data(as_text=True)
    assert "0x7777" in text and "48.2" in text


def test_power_source_unknown_until_connected_and_fresh(fresh_state, isolated_cfg):
    assert fresh_state.snapshot()["power_source"] == "unknown"       # nothing yet
    fresh_state.update("utilityVoltageV", 248.3)
    assert fresh_state.snapshot()["power_source"] == "unknown"       # RDC not connected
    fresh_state.rdc_connected = True
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "utility" and snap["utility_age_s"] is not None


def test_power_source_goes_unknown_when_reading_is_stale(fresh_state, isolated_cfg):
    fresh_state.rdc_connected = True
    fresh_state.update("utilityVoltageV", 248.3)
    fresh_state.value_timestamps["utilityVoltageV"] -= 121            # older than max age
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "unknown"
    assert "utility voltage" in snap["power_source_reason"]


def test_power_source_generator_needs_engine_running(fresh_state, isolated_cfg):
    fresh_state.rdc_connected = True
    fresh_state.update("utilityVoltageV", 0.0)
    assert fresh_state.snapshot()["power_source"] == "unknown"       # outage, engine not up
    fresh_state.update("engineSpeedRpm", 3600)
    assert fresh_state.snapshot()["power_source"] == "generator"


def test_engine_running_without_utility_reading_is_unknown(fresh_state, isolated_cfg):
    fresh_state.rdc_connected = True
    fresh_state.update("engineSpeedRpm", 3600)                        # e.g. an exercise
    assert fresh_state.snapshot()["power_source"] == "unknown"
