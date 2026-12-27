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
    # Give controllerTempC explicit per-mode thresholds (the defaults are
    # sticky): standby 1800, exercise 120. Age it to 200s and verify it's
    # kept in standby, pruned in exercise.
    import time
    isolated_cfg["stale_thresholds"] = dict(isolated_cfg["stale_thresholds"])
    isolated_cfg["stale_thresholds"]["controllerTempC"] = {"standby": 1800, "exercise": 120, "running": 120}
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


def test_report_on_change_fields_are_sticky_by_default(fresh_state, isolated_cfg):
    # The RDC only reports changes: a steady reading must not become "No Data".
    import time
    for field, value in (("utilityVoltageV", 248.3), ("batteryVoltageV", 13.3), ("controllerTempC", 21)):
        fresh_state.update(field, value)
        fresh_state.value_timestamps[field] = time.time() - 6 * 3600
    vals = fresh_state.snapshot()["values"]
    assert vals["utilityVoltageV"] == 248.3 and vals["batteryVoltageV"] == 13.3 and "controllerTempF" in vals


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
    assert snap["visibility"].get("generatorVoltageV") is False
    # engine run hours are meaningful in standby now, so not hidden
    assert "totalRuntimeHours" not in snap["visibility"]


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


def _live(state):
    """Mark the RDC link as connected with data just received."""
    import time
    state.rdc_connected = True
    state.last_rx = time.time()


def test_power_source_unknown_until_connected_and_reported(fresh_state, isolated_cfg):
    assert fresh_state.snapshot()["power_source"] == "unknown"       # nothing yet
    fresh_state.update("utilityVoltageV", 248.3)
    assert fresh_state.snapshot()["power_source"] == "unknown"       # RDC not connected
    _live(fresh_state)
    assert fresh_state.snapshot()["power_source"] == "unknown"       # not reported on this connection
    fresh_state.update("utilityVoltageV", 248.3)
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "utility" and snap["utility_age_s"] is not None


def test_connected_but_utility_never_reported_is_unknown(fresh_state, isolated_cfg):
    _live(fresh_state)
    fresh_state.update("batteryVoltageV", 13.3)
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "unknown" and "not reported yet" in snap["power_source_reason"]


def test_steady_utility_reading_stays_valid_while_link_is_alive(fresh_state, isolated_cfg):
    # The RDC reports only changes: a 3-hour-old reading on a live link is
    # still the current value.
    _live(fresh_state)
    fresh_state.update("utilityVoltageV", 248.3)
    fresh_state.value_timestamps["utilityVoltageV"] -= 3 * 3600
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "utility"
    assert "3 h ago" in snap["power_source_reason"] and snap["utility_age_s"] > 10000


def test_power_source_goes_unknown_when_link_goes_silent(fresh_state, isolated_cfg):
    _live(fresh_state)
    fresh_state.update("utilityVoltageV", 248.3)
    fresh_state.last_rx -= 121                                        # nothing at all for > max age
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "unknown" and "no data" in snap["power_source_reason"]


def test_ingesting_any_data_keeps_the_link_alive(fresh_state, isolated_cfg):
    fresh_state.rdc_connected = True
    fresh_state.update("utilityVoltageV", 248.3)
    assert fresh_state.snapshot()["power_source"] == "unknown"       # nothing received on the wire yet
    fresh_state.ingest_buffer(_frame([(0x7777, struct.pack("<i", 1))]))   # an unmapped record counts
    assert fresh_state.snapshot()["power_source"] == "utility"


def test_power_source_generator_needs_engine_running(fresh_state, isolated_cfg):
    _live(fresh_state)
    fresh_state.update("utilityVoltageV", 0.0)
    assert fresh_state.snapshot()["power_source"] == "unknown"       # outage, engine not up
    fresh_state.update("engineSpeedRpm", 3600)
    assert fresh_state.snapshot()["power_source"] == "generator"


def test_engine_running_without_utility_reading_is_unknown(fresh_state, isolated_cfg):
    _live(fresh_state)
    fresh_state.update("engineSpeedRpm", 3600)                        # e.g. an exercise
    assert fresh_state.snapshot()["power_source"] == "unknown"


def test_last_values_survive_a_restart_and_are_flagged(fresh_state, isolated_cfg):
    from rdc_proxy.persist import load_values, save_values, values_path
    from rdc_proxy.state import GeneratorState
    fresh_state.update("utilityVoltageV", 248.3)
    fresh_state.update("serialNumber", "00TESTSN0000")
    save_values(isolated_cfg, fresh_state)

    after = GeneratorState()                                          # the restarted process
    assert load_values(isolated_cfg, after) == 2
    assert after.last_update == 0.0 and after.last_rx == 0.0          # restoring is not "data received"
    assert after.snapshot()["power_source"] == "unknown"              # not connected yet
    _live(after)
    snap = after.snapshot()
    assert snap["power_source"] == "unknown" and "not reported yet" in snap["power_source_reason"]
    assert snap["restored_fields"] == ["serialNumber", "utilityVoltageV"]

    after.update("utilityVoltageV", 0.0)                              # a fresh report replaces it
    after.update("engineSpeedRpm", 3600)
    snap = after.snapshot()
    assert snap["power_source"] == "generator"
    assert snap["restored_fields"] == ["serialNumber"]
    assert open(values_path(isolated_cfg)).read().startswith("{")


def test_missing_or_corrupt_values_file_is_harmless(fresh_state, isolated_cfg):
    from rdc_proxy.persist import load_values, values_path
    assert load_values(isolated_cfg, fresh_state) == 0
    open(values_path(isolated_cfg), "w").write("not json")
    assert load_values(isolated_cfg, fresh_state) == 0
    open(values_path(isolated_cfg), "w").write('{"values": {"utilityVoltageV": [248.3, 5]}}')   # no schema: old version
    assert load_values(isolated_cfg, fresh_state) == 0 and fresh_state.snapshot()["values"] == {}
    open(values_path(isolated_cfg), "w").write('{"schema": 2, "values": {"x": "bad", "y": [1, "nope"], "z": [[1], 5]}}')
    assert load_values(isolated_cfg, fresh_state) == 0 and fresh_state.snapshot()["values"] == {}


# ── Generator state (shown state; may be "unknown") ──────────────────────

def _live_for(state, seconds):
    """Connected `seconds` ago with data just received."""
    import time
    state.rdc_connected = True
    state.rdc_connected_since = time.time() - seconds
    state.last_rx = time.time()


def test_generator_state_unknown_without_a_live_link(fresh_state, isolated_cfg):
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "unknown" and "not connected" in snap["generator_state_reason"]
    _live_for(fresh_state, 300)
    fresh_state.last_rx -= 121
    assert fresh_state.snapshot()["generator_state"] == "unknown"


def test_generator_state_unknown_until_link_has_settled(fresh_state, isolated_cfg):
    _live_for(fresh_state, 10)
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "unknown" and "just connected" in snap["generator_state_reason"]
    _live_for(fresh_state, 61)
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "standby" and "no engine activity" in snap["generator_state_reason"]


def test_generator_state_exercise_and_running(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("engineSpeedRpm", 3600)
    assert fresh_state.snapshot()["generator_state"] == "unknown"     # utility not reported yet
    fresh_state.update("utilityVoltageV", 248.3)
    assert fresh_state.snapshot()["generator_state"] == "exercise"
    fresh_state.update("utilityVoltageV", 0.0)
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "running" and snap["power_source"] == "generator"
    fresh_state.update("engineSpeedRpm", 0)
    assert fresh_state.snapshot()["generator_state"] == "standby"


def test_engine_speed_that_went_quiet_is_not_trusted(fresh_state, isolated_cfg):
    # Above idle during this connection, then no reports: we missed something.
    _live_for(fresh_state, 600)
    fresh_state.update("utilityVoltageV", 0.0)
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.value_timestamps["engineSpeedRpm"] -= 300
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "unknown" and "5 min old" in snap["generator_state_reason"]
    assert snap["power_source"] == "unknown" and snap["mode"] == "standby"


def test_engine_speed_restored_from_before_a_restart_does_not_mean_running(fresh_state, isolated_cfg):
    import time
    fresh_state.restore_values({"engineSpeedRpm": [3600, time.time() - 7200],
                                "utilityVoltageV": [248.3, time.time() - 7200]})
    _live_for(fresh_state, 120)
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "standby" and snap["power_source"] == "unknown"


def _before_disconnect(state):
    _live_for(state, 300)
    for name, value in (("utilityVoltageV", 248.3), ("atsPosition", 1), ("atsSourcesAvailable", 1),
                        ("generatorStatusCode", 15), ("engineSpeedRpm", 0)):
        state.update(name, value)
    assert (state.get_power_source()[0], state.get_generator_state()[0]) == ("utility", "standby")
    state.rdc_connected = False
    assert (state.get_power_source()[0], state.get_generator_state()[0]) == ("unknown", "unknown")
    _live(state)


def test_reconnect_ignores_values_from_before_it(fresh_state, isolated_cfg):
    _before_disconnect(fresh_state)
    assert (fresh_state.get_power_source()[0], fresh_state.get_generator_state()[0]) == ("unknown", "unknown")
    fresh_state.update("engineSpeedRpm", 3600)                         # utility and switch not reported yet
    assert (fresh_state.get_power_source()[0], fresh_state.get_generator_state()[0]) == ("unknown", "unknown")


def test_reconnect_burst_with_unchanged_values_fills_everything_in(fresh_state, isolated_cfg):
    _before_disconnect(fresh_state)
    fresh_state.ingest_buffer(_frame([(0x0960, struct.pack("<i", 1)), (0x05BF, struct.pack("<i", 15))]))
    assert (fresh_state.get_power_source()[0], fresh_state.get_generator_state()[0]) == ("utility", "standby")


def test_reconnect_burst_during_an_outage(fresh_state, isolated_cfg):
    _before_disconnect(fresh_state)
    fresh_state.ingest_buffer(_frame([
        (0x09E6, struct.pack("<i", 0)), (0x0960, struct.pack("<i", 2)), (0x0961, struct.pack("<i", 2)),
        (0x05BF, struct.pack("<i", 4)), (0x044C, struct.pack("<i", 3600))]))
    assert (fresh_state.get_power_source()[0], fresh_state.get_generator_state()[0]) == ("generator", "running")


def test_connected_since_tracks_the_connection(fresh_state):
    assert fresh_state.rdc_connected is False and fresh_state.rdc_connected_since is None
    fresh_state.rdc_connected = True
    first = fresh_state.rdc_connected_since
    fresh_state.rdc_connected = True                                   # no reset while still connected
    assert fresh_state.rdc_connected_since == first
    fresh_state.rdc_connected = False
    assert fresh_state.rdc_connected_since is None


# ── Transfer switch position (0x0960) and sources available (0x0961) ─────

def test_no_generator_source_gives_standby_without_waiting(fresh_state, isolated_cfg):
    _live_for(fresh_state, 5)                                          # well inside the settle window
    assert fresh_state.snapshot()["generator_state"] == "unknown"
    fresh_state.update("atsSourcesAvailable", 1)                       # utility only
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "standby" and "no generator output" in snap["generator_state_reason"]


def test_both_sources_available_is_not_treated_as_a_state(fresh_state, isolated_cfg):
    # 3 = utility + generator: true in an unloaded exercise, a loaded one, and
    # after utility returns during an outage. It must not decide the state.
    _live_for(fresh_state, 300)
    fresh_state.update("atsSourcesAvailable", 3)
    fresh_state.update("engineSpeedRpm", 3600)
    assert fresh_state.snapshot()["generator_state"] == "unknown"      # utility voltage not reported
    fresh_state.update("utilityVoltageV", 248.3)
    assert fresh_state.snapshot()["generator_state"] == "exercise"


def test_engine_speed_beats_an_old_no_generator_report(fresh_state, isolated_cfg):
    # At a start, speed is reported ~10 s before sources-available changes.
    _live_for(fresh_state, 300)
    fresh_state.update("utilityVoltageV", 248.3)
    fresh_state.update("atsSourcesAvailable", 1)
    fresh_state.update("engineSpeedRpm", 465)
    assert fresh_state.snapshot()["generator_state"] == "exercise"


def test_no_generator_report_after_a_speed_report_that_went_quiet(fresh_state, isolated_cfg):
    _live_for(fresh_state, 600)
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.value_timestamps["engineSpeedRpm"] -= 300              # stop was never reported...
    fresh_state.update("atsSourcesAvailable", 1)                       # ...but the generator source is gone
    assert fresh_state.snapshot()["generator_state"] == "standby"


def test_transfer_switch_position_decides_the_power_source(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("atsPosition", 1)                               # no utility voltage reported at all
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "utility" and "transfer switch on utility" in snap["power_source_reason"]
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.update("atsPosition", 2)
    snap = fresh_state.snapshot()
    assert snap["power_source"] == "generator" and snap["generator_state"] == "running"


def test_loaded_exercise_is_exercise_on_generator_power(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("utilityVoltageV", 250.8)
    fresh_state.update("activeConditionCodes", "9,15,170,228,246")     # 170: exercise in progress
    fresh_state.update("engineSpeedRpm", 3595)
    fresh_state.update("atsPosition", 2)
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "exercise" and "loaded exercise" in snap["generator_state_reason"]
    assert snap["power_source"] == "generator"


def test_engine_on_utility_position_is_an_unloaded_exercise(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("atsPosition", 1)
    fresh_state.update("engineSpeedRpm", 3600)
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "exercise" and snap["power_source"] == "utility"


def test_stale_switch_position_is_dropped_when_newer_readings_contradict_it(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("atsPosition", 1)
    fresh_state.value_timestamps["atsPosition"] -= 3600                # e.g. restored; a transfer was missed
    fresh_state.update("utilityVoltageV", 0.0)
    fresh_state.update("engineSpeedRpm", 3600)
    assert fresh_state.snapshot()["power_source"] == "generator"       # falls back to voltage + engine
    fresh_state.update("atsPosition", 2)
    fresh_state.value_timestamps["atsPosition"] -= 3600
    fresh_state.update("utilityVoltageV", 248.3)
    fresh_state.update("engineSpeedRpm", 0)                            # engine stopped after "on generator"
    assert fresh_state.snapshot()["power_source"] == "utility"


def test_new_parameters_decode(fresh_state):
    fresh_state.ingest_buffer(_frame([
        (0x0961, struct.pack("<i", 3)), (0x044D, struct.pack("<i", 3600)), (0x3750, struct.pack("<i", 1)),
        (0x05BF, struct.pack("<i", 17)), (0x0656, struct.pack("<i", 318)), (0x0661, struct.pack("<i", 9998)),
        (0x0A4A, struct.pack("<i", 2441)), (0x0608, struct.pack("<q", 17264160)),
        (0x05F2, struct.pack("<i", 1378)), (0x05E6, struct.pack("<i", 87)), (0x06A8, struct.pack("<i", 260)),
    ]))
    v = fresh_state.values
    assert (v["atsSourcesAvailable"], v["engineTargetSpeedRpm"], v["engineRunningOutput"]) == (3, 3600, 1)
    assert v["generatorStatusCode"] == 17 and v["gensetState"] == "Unloaded full-speed exercise"
    assert v["engineHeadTempF"] == 318 and v["governorPct"] == 99.98
    assert v["atsGeneratorVoltageV"] == 244.1 and v["maintenanceDueInS"] == 17264160
    assert v["maintenanceDueInHours"] == 137.8 and v["engineStartCount"] == 87 and v["gensetPowerRatingKw"] == 26.0
    assert fresh_state.get_unmapped() == []


def test_runtime_counters_are_the_right_way_round(fresh_state):
    # Upstream had these two swapped. On the logged 26RCA: 35.6 h total,
    # 12.4 h since maintenance, 137.6 h until the next (a 150 h interval).
    fresh_state.ingest_buffer(_frame([(0x05E2, struct.pack("<i", 356)), (0x05F6, struct.pack("<i", 124))]))
    assert fresh_state.values["totalRuntimeHours"] == 35.6 and fresh_state.values["maintHoursSinceLast"] == 12.4


def test_head_temperature_sentinels_are_ignored(fresh_state):
    for raw in (1020, 318, -20):                                       # bogus start sample, real, idle sentinel
        fresh_state.ingest_buffer(_frame([(0x0656, struct.pack("<i", raw))]))
    assert fresh_state.values["engineHeadTempF"] == 318


# ── Stream reassembly ────────────────────────────────────────────────────

def test_frame_split_across_reads_is_reassembled(fresh_state):
    data = _frame([(0x044C, struct.pack("<i", 3600))]) + _frame([(0x0453, struct.pack("<i", 133))])
    for i in range(0, len(data), 7):                                   # arrive 7 bytes at a time
        fresh_state.ingest_buffer(data[i:i + 7])
    assert fresh_state.values["engineSpeedRpm"] == 3600 and fresh_state.values["batteryVoltageV"] == 13.3


def test_large_frame_is_parsed(fresh_state):
    # A session-start dump can hold a record of tens of kilobytes.
    big = bytes(40000)
    data = _frame([(0x7777, big), (0x044C, struct.pack("<i", 3600))])
    for i in range(0, len(data), 8192):
        fresh_state.ingest_buffer(data[i:i + 8192])
    assert fresh_state.values["engineSpeedRpm"] == 3600
    assert fresh_state.get_unmapped()[0]["vlen"] == 40000


def test_garbage_between_frames_is_skipped_and_new_connection_resets(fresh_state):
    good = _frame([(0x044C, struct.pack("<i", 1800))])
    fresh_state.ingest_buffer(b"\x99" * 37 + good)
    assert fresh_state.values["engineSpeedRpm"] == 1800
    fresh_state.rdc_connected = True
    fresh_state.ingest_buffer(good[:10])                               # connection drops mid-frame
    fresh_state.rdc_connected = False
    fresh_state.rdc_connected = True                                   # new connection: fresh buffer
    fresh_state.ingest_buffer(_frame([(0x044C, struct.pack("<i", 3600))]))
    assert fresh_state.values["engineSpeedRpm"] == 3600


def test_stalled_partial_frame_does_not_block_the_stream(fresh_state, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(state_mod.time, "time", lambda: now[0])
    fake = struct.pack("<IHHI", 5000, 2, 1, 0)                         # header promising 5000 bytes that never come
    fresh_state.ingest_buffer(fake)
    good = _frame([(0x044C, struct.pack("<i", 3600))])
    now[0] += 5
    fresh_state.ingest_buffer(good)
    assert "engineSpeedRpm" not in fresh_state.values                  # still waiting for the "frame"
    now[0] += 31
    fresh_state.ingest_buffer(good)
    assert fresh_state.values["engineSpeedRpm"] == 3600


# ── Genset state (0x05BF) ────────────────────────────────────────────────

def test_controller_standby_and_off_states(fresh_state, isolated_cfg):
    _live_for(fresh_state, 5)
    fresh_state.ingest_buffer(_frame([(0x05BF, struct.pack("<i", 15))]))
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "standby" and "controller reports Standby" in snap["generator_state_reason"]
    fresh_state.ingest_buffer(_frame([(0x05BF, struct.pack("<i", 0))]))
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "off" and fresh_state.values["gensetState"] == "Off"


def test_controller_exercise_state_decides_when_the_switch_is_unknown(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("engineSpeedRpm", 3600)
    fresh_state.ingest_buffer(_frame([(0x05BF, struct.pack("<i", 17))]))
    snap = fresh_state.snapshot()
    assert snap["generator_state"] == "exercise" and "unloaded full-speed exercise" in snap["generator_state_reason"]


def test_stale_standby_state_loses_to_a_fresh_engine_speed(fresh_state, isolated_cfg):
    _live_for(fresh_state, 300)
    fresh_state.update("utilityVoltageV", 0.0)
    fresh_state.ingest_buffer(_frame([(0x05BF, struct.pack("<i", 15))]))
    fresh_state.update("engineSpeedRpm", 3600)
    assert fresh_state.snapshot()["generator_state"] == "running"


# ── Controller events (0x2715) and active conditions (0x2714) ────────────
# Real values captured from a 26RCA at the start of an unloaded exercise.
EVENT_125_HEX = "010000007d00808cd0752a59df08001827027d8b0100002495e12701000001001f0000000000fcffffff00000000fcffffff00000000"
ACTIVE_5_HEX = "05000000f60000000000000000000000000000000080000000000000008005001f0000000000fcffffff00000000fcffffff000000000f0000000000000000000000000000000080000000000000008005001f0000000000fcffffff00000000fcffffff00000000aa0000000000000000000000000000000080000000000000008005001f0000000000fcffffff00000000fcffffff00000000e40000000000000000000000000000000080000000000000008005001f0000000000fcffffff00000000fcffffff00000000090000000000000000000000000000000080000000000000008005001f0000000000fcffffff00000000fcffffff00000000"


def test_controller_event_is_decoded_with_its_own_time(fresh_state, isolated_cfg):
    seen = []
    fresh_state.set_event_sink(lambda ts, code, label, when: seen.append((code, label, when)))
    fresh_state.ingest_buffer(_frame([(0x2715, bytes.fromhex(EVENT_125_HEX))]))
    v = fresh_state.values
    assert v["lastEventCode"] == 125 and v["lastEvent"] == "Engine start"
    assert seen[0][:2] == (125, "Engine start") and seen[0][2].startswith("2026-12-13 15:05:01")
    assert any("Engine start" in e["msg"] and "15:05:01" in e["msg"] for e in fresh_state.snapshot()["events"])
    assert fresh_state.get_unmapped() == []


def test_active_conditions_are_listed_as_codes(fresh_state):
    fresh_state.ingest_buffer(_frame([(0x2714, bytes.fromhex(ACTIVE_5_HEX))]))
    assert fresh_state.values["activeConditionCodes"] == "9,15,170,228,246"
    fresh_state.ingest_buffer(_frame([(0x2714, struct.pack("<I", 0))]))
    assert fresh_state.values["activeConditionCodes"] == "none"


def test_malformed_event_value_falls_back_to_unmapped(fresh_state):
    fresh_state.ingest_buffer(_frame([(0x2715, b"\x01\x00\x00\x00garbage")]))
    assert "lastEventCode" not in fresh_state.values
    assert fresh_state.get_unmapped()[0]["id"] == "0x2715"


def _event(code, ticks, subtype=31, param=0):
    e = bytearray(50)
    struct.pack_into("<Hq", e, 0, code, ticks)
    struct.pack_into("<I", e, 28, subtype)
    struct.pack_into("<H", e, 32, param)
    return bytes(e)


def test_threshold_event_names_the_parameter(fresh_state):
    rec = struct.pack("<I", 1) + _event(1, 639327711012500000, subtype=28, param=0x09E6)
    fresh_state.ingest_buffer(_frame([(0x2715, rec)]))
    assert fresh_state.values["lastEvent"] == "Threshold: utilityVoltageV dropped"


def test_event_history_dump_is_imported_once(fresh_state, isolated_cfg):
    from rdc_proxy.persist import events_path, start_event_log
    start_event_log(isolated_cfg, fresh_state)
    base = 639327000000000000
    codes = [125, 165, 164, 126] * 10                                  # 40 entries
    hist = struct.pack("<I", len(codes)) + b"".join(_event(c, base + i * 10_000_000) for i, c in enumerate(codes))
    fresh_state.ingest_buffer(_frame([(0x2715, hist)]))
    lines = open(events_path(isolated_cfg)).read().splitlines()
    assert len(lines) == 1 + 40 and lines[1].endswith(",125,Engine start") and "Transfer to generator" in lines[2]
    assert fresh_state.values["lastEvent"] == "Engine stop"            # the newest entry
    assert sum("Controller:" in e["msg"] for e in fresh_state.snapshot()["events"]) == 0
    assert any("history received: 40 entries (40 new)" in e["msg"] for e in fresh_state.snapshot()["events"])

    fresh_state.ingest_buffer(_frame([(0x2714, hist)]))                # re-sent at the next connection
    assert len(open(events_path(isolated_cfg)).read().splitlines()) == 1 + 40
    assert any("(0 new)" in e["msg"] for e in fresh_state.snapshot()["events"])

    again = GeneratorState()                                           # after a restart: file is the memory
    start_event_log(isolated_cfg, again)
    again.ingest_buffer(_frame([(0x2715, hist + b"")]))
    assert len(open(events_path(isolated_cfg)).read().splitlines()) == 1 + 40


def test_unknown_event_code_gets_a_neutral_label(fresh_state):
    rec = struct.pack("<I", 1) + struct.pack("<Hq", 999, 0) + bytes(40)
    fresh_state.ingest_buffer(_frame([(0x2715, rec)]))
    assert fresh_state.values["lastEvent"] == "Event 999" and "lastEventTime" not in fresh_state.values


def test_event_history_file(fresh_state, isolated_cfg):
    from rdc_proxy.persist import events_path, start_event_log
    assert start_event_log(isolated_cfg, fresh_state) is True
    fresh_state.ingest_buffer(_frame([(0x2715, bytes.fromhex(EVENT_125_HEX))]))
    lines = open(events_path(isolated_cfg)).read().splitlines()
    assert lines[0] == "received,controller_time,code,label"
    assert lines[1].endswith(",125,Engine start") and "2026-12-13 15:05:01" in lines[1]
