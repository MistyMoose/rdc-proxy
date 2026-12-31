"""MQTT publisher config, Home Assistant discovery, and state fanout."""

import json
import struct

from rdc_proxy.mqtt import MqttPublisher, _timestamp_payload, start_mqtt_publisher


class FakeMqttClient:
    def __init__(self):
        self.published = []
        self.connected = None
        self.loop_started = False
        self.username = None
        self.will = None
        self.reconnect_delay = None
        self.on_connect = None

    def username_pw_set(self, username, password=None):
        self.username = (username, password)

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        self.reconnect_delay = (min_delay, max_delay)

    def will_set(self, topic, payload=None, qos=0, retain=False):
        self.will = (topic, payload, qos, retain)

    def connect_async(self, host, port=1883, keepalive=60):
        self.connected = (host, port, keepalive)

    def loop_start(self):
        self.loop_started = True
        if self.on_connect:
            self.on_connect(self, None, None, 0, None)

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))


def _cfg(**overrides):
    cfg = {
        "enabled": True,
        "host": "mqtt.local",
        "port": 1883,
        "client_id": "rdc-proxy",
        "base_topic": "rdc_proxy",
        "discovery_prefix": "homeassistant",
        "device_id": "",
        "device_name": "Generator",
        "retain": True,
        "qos": 0,
        "username": "",
        "password": "",
    }
    cfg.update(overrides)
    return cfg


def test_start_mqtt_publisher_returns_none_when_disabled(fresh_state):
    assert start_mqtt_publisher({"mqtt": {"enabled": False}}, fresh_state) is None


def test_publisher_starts_client_and_registers_listener(fresh_state):
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(username="user", password="secret"), lambda: fake)
    publisher.start(fresh_state)

    assert fake.username == ("user", "secret")
    assert fake.reconnect_delay == (1, 60)
    assert fake.will == ("rdc_proxy/status", "offline", 0, True)
    assert fake.connected == ("mqtt.local", 1883, 60)
    assert fake.loop_started is True
    assert ("rdc_proxy/status", "online", 0, True) in fake.published

    fresh_state.update("engineSpeedRpm", 3600)
    assert ("rdc_proxy/engineSpeedRpm", "3600", 0, True) in fake.published


def test_publish_update_waits_for_serial_before_home_assistant_discovery():
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(), lambda: fake)

    publisher.publish_update("batteryVoltageV", 12.8, 123.0)
    assert not [
        item for item in fake.published
        if item[0].startswith("homeassistant/sensor/")
    ]

    publisher.publish_update("serialNumber", "339TGVKM", 124.0)
    publisher.publish_update("modelCode", "PS-CH740-3345", 124.5)
    publisher.publish_update("batteryVoltageV", 12.9, 124.0)

    assert not [
        item for item in fake.published
        if item[0] in (
            "homeassistant/sensor/339tgvkm/serialNumber/config",
            "homeassistant/sensor/339tgvkm/modelCode/config",
        )
    ]

    discovery = [
        item for item in fake.published
        if item[0] == "homeassistant/sensor/339tgvkm/batteryVoltageV/config"
    ]
    assert len(discovery) == 2

    payload = json.loads(discovery[-1][1])
    assert payload["name"] == "Battery Voltage"
    assert payload["unique_id"] == "generator_339tgvkm_battery_voltage_v"
    assert payload["state_topic"] == "rdc_proxy/batteryVoltageV"
    assert payload["availability_topic"] == "rdc_proxy/status"
    assert payload["unit_of_measurement"] == "V"
    assert payload["device_class"] == "voltage"
    assert payload["state_class"] == "measurement"
    assert payload["device"]["identifiers"] == ["kohler_generator_339tgvkm"]
    assert payload["device"]["name"] == "Generator"
    assert payload["device"]["serial_number"] == "339TGVKM"
    assert payload["device"]["model"] == "PS-CH740-3345"

    assert ("rdc_proxy/batteryVoltageV", "12.8", 0, True) in fake.published
    assert ("rdc_proxy/batteryVoltageV", "12.9", 0, True) in fake.published
    assert ("rdc_proxy/serialNumber", "339TGVKM", 0, True) in fake.published
    assert ("rdc_proxy/modelCode", "PS-CH740-3345", 0, True) in fake.published


def test_configured_device_id_allows_discovery_before_serial():
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="standby-generator"), lambda: fake)

    publisher.publish_update("batteryVoltageV", 12.8, 123.0)

    discovery = [
        item for item in fake.published
        if item[0] == "homeassistant/sensor/standby_generator/batteryVoltageV/config"
    ]
    assert len(discovery) == 1
    payload = json.loads(discovery[0][1])
    assert payload["unique_id"] == "generator_standby_generator_battery_voltage_v"
    assert payload["device"]["identifiers"] == ["rdc_proxy_standby_generator"]


def test_device_metadata_updates_existing_discovery_configs():
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="standby-generator"), lambda: fake)

    publisher.publish_update("batteryVoltageV", 12.8, 123.0)
    publisher.publish_update("serialNumber", "339TGVKM", 124.0)
    publisher.publish_update("modelCode", "PS-CH740-3345", 125.0)

    discovery = [
        json.loads(item[1]) for item in fake.published
        if item[0] == "homeassistant/sensor/standby_generator/batteryVoltageV/config"
    ]
    assert len(discovery) == 3
    assert "serial_number" not in discovery[0]["device"]
    assert discovery[-1]["device"]["serial_number"] == "339TGVKM"
    assert discovery[-1]["device"]["model"] == "PS-CH740-3345"

    assert not [
        item for item in fake.published
        if item[0] in (
            "homeassistant/sensor/standby_generator/serialNumber/config",
            "homeassistant/sensor/standby_generator/modelCode/config",
        )
    ]


def test_timestamp_is_published_as_home_assistant_timestamp():
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="standby-generator"), lambda: fake)

    publisher.publish_update("timestamp", 639136073940000000, 123.0)

    timestamp_publish = [
        item for item in fake.published
        if item[0] == "rdc_proxy/timestamp"
    ][0]
    assert timestamp_publish[1].startswith("2026-05-05T19:49:54")
    assert timestamp_publish[2:] == (0, True)
    assert timestamp_publish[1] != "2026-05-05T19:49:54Z"
    assert (
        timestamp_publish[1].endswith("+00:00")
        or timestamp_publish[1][-6] in ("+", "-")
    )

    discovery = [
        item for item in fake.published
        if item[0] == "homeassistant/sensor/standby_generator/timestamp/config"
    ]
    payload = json.loads(discovery[0][1])
    assert payload["device_class"] == "timestamp"
    assert payload["enabled_by_default"] is False
    assert payload["entity_category"] == "diagnostic"
    assert "unit_of_measurement" not in payload


def test_timestamp_payload_falls_back_to_raw_value():
    payload = _timestamp_payload(639136073940000000)
    assert payload.startswith("2026-05-05T19:49:54")
    assert payload != "2026-05-05T19:49:54Z"


def test_celsius_units_use_home_assistant_temperature_unit():
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="standby-generator"), lambda: fake)

    publisher.publish_update("lubeOilTempC", 11, 123.0)

    discovery = [
        item for item in fake.published
        if item[0] == "homeassistant/sensor/standby_generator/lubeOilTempC/config"
    ]
    payload = json.loads(discovery[0][1])
    assert payload["device_class"] == "temperature"
    assert payload["unit_of_measurement"] == "\u00b0C"


def test_first_update_publishes_online_if_connect_callback_did_not():
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(), lambda: fake)

    publisher.publish_update("batteryVoltageV", 12.8, 123.0)
    publisher.publish_update("utilityVoltageV", 248.3, 124.0)

    online_publishes = [
        item for item in fake.published
        if item == ("rdc_proxy/status", "online", 0, True)
    ]
    assert len(online_publishes) == 1


def _power_source_msgs(client):
    return [(t, p) for t, p, _q, _r in client.published if "powerSource" in t or "power_source" in t]


def test_power_source_is_published_with_discovery_and_reason(fresh_state, isolated_cfg):
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    fresh_state.rdc_connected = True
    fresh_state.last_rx = __import__("time").time()
    fresh_state.update("utilityVoltageV", 248.3)

    assert pub.publish_power_source(fresh_state, now=1000.0) is True
    msgs = dict(_power_source_msgs(client))
    topics = list(msgs)
    cfg_topic = next(t for t in topics if t.endswith("/config"))
    disc = json.loads(msgs[cfg_topic])
    state_topic = disc["state_topic"]
    assert msgs[state_topic] == "utility"
    assert disc["device_class"] == "enum" and disc["options"] == ["utility", "generator", "unknown"]
    assert disc["name"] == "Power Source" and "unit_of_measurement" not in disc
    attrs = json.loads(msgs[disc["json_attributes_topic"]])
    assert "248.3" in attrs["reason"] and attrs["utility_age_s"] is not None


def test_power_source_only_republished_on_change_or_heartbeat(fresh_state, isolated_cfg):
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    fresh_state.rdc_connected = True
    fresh_state.last_rx = __import__("time").time()
    fresh_state.update("utilityVoltageV", 248.3)

    assert pub.publish_power_source(fresh_state, now=1000.0) is True
    assert pub.publish_power_source(fresh_state, now=1005.0) is False          # unchanged
    assert pub.publish_power_source(fresh_state, now=1061.0) is True           # heartbeat

    fresh_state.last_rx -= 500                                                  # link goes silent
    assert pub.publish_power_source(fresh_state, now=1066.0) is True
    states = [p for t, p in _power_source_msgs(client) if t.endswith("powerSource")]
    assert states == ["utility", "utility", "unknown"]


def test_power_source_reports_generator_and_disconnect(fresh_state, isolated_cfg):
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    fresh_state.rdc_connected = True
    fresh_state.last_rx = __import__("time").time()
    fresh_state.update("utilityVoltageV", 0.0)
    fresh_state.update("engineSpeedRpm", 3600)
    pub.publish_power_source(fresh_state, now=1000.0)
    fresh_state.rdc_connected = False
    pub.publish_power_source(fresh_state, now=1005.0)
    states = [p for t, p in _power_source_msgs(client) if t.endswith("powerSource")]
    assert states == ["generator", "unknown"]


def test_generator_state_is_published_as_enum_with_reason(fresh_state, isolated_cfg):
    import time
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    pub.publish_power_source(fresh_state, now=1000.0)                  # not connected yet

    fresh_state.rdc_connected = True
    fresh_state.rdc_connected_since = time.time() - 300
    fresh_state.last_rx = time.time()
    pub.publish_power_source(fresh_state, now=1005.0)

    msgs = [(t, p) for t, p, _q, _r in client.published]
    disc = json.loads(next(p for t, p in msgs if t.endswith("generatorState/config")))
    assert disc["name"] == "Generator State" and disc["device_class"] == "enum"
    assert disc["options"] == ["standby", "exercise", "running", "off", "unknown"]
    states = [p for t, p in msgs if t == disc["state_topic"]]
    assert states == ["unknown", "standby"]
    attrs = [json.loads(p) for t, p in msgs if t == disc["json_attributes_topic"]]
    assert "not connected" in attrs[0]["reason"] and "no engine activity" in attrs[1]["reason"]


def test_unreliable_and_retired_sensors_are_removed_from_home_assistant():
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    pub.publish_update("engineSpeedRpm_2", 3601, 0)                    # decoded, never published
    assert client.published == []
    pub.publish_update("atsGeneratorVoltageV", 244.1, 0)
    msgs = {t: p for t, p, _q, _r in client.published}
    for old in ("engineSpeedRpm_2", "generatorVoltageV_3", "generatorVoltageV_4"):
        assert msgs[f"homeassistant/sensor/gen1/{old}/config"] == ""   # empty config = delete entity
        assert msgs[f"rdc_proxy/{old}"] == ""
    disc = json.loads(msgs["homeassistant/sensor/gen1/atsGeneratorVoltageV/config"])
    assert disc["name"] == "Generator Voltage at Transfer Switch" and disc["device_class"] == "voltage"
    n = len(client.published)
    pub.publish_update("batteryVoltageV", 13.3, 0)
    assert sum(1 for t, p, *_ in client.published[n:] if p == "") == 0  # cleared once only


def test_controller_timestamps_use_the_configured_timezone(isolated_cfg):
    ticks = 639327711012500000                                         # 2026-12-13 15:05:01.25 wall clock
    isolated_cfg["controller_timezone"] = "America/New_York"
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    pub.publish_update("lastEventTime", ticks, 0)
    msgs = {t: p for t, p, _q, _r in client.published}
    assert msgs["rdc_proxy/lastEventTime"] == "2026-12-13T15:05:01.250000-05:00"
    disc = json.loads(msgs["homeassistant/sensor/gen1/lastEventTime/config"])
    assert disc["device_class"] == "timestamp" and disc["name"] == "Last Event Time"
    isolated_cfg["controller_timezone"] = "Not/AZone"                  # falls back, does not crash
    pub.publish_update("lastEventTime", ticks, 0)


def test_power_sensors_get_home_assistant_classes():
    client = FakeMqttClient()
    pub = MqttPublisher(_cfg(device_id="gen1"), client_factory=lambda: client)
    pub.publish_update("generatorLoadW", 5200.0, 0)
    pub.publish_update("generatorReactivePowerVAR", 310.0, 0)
    msgs = {t: p for t, p, _q, _r in client.published}
    load = json.loads(msgs["homeassistant/sensor/gen1/generatorLoadW/config"])
    var = json.loads(msgs["homeassistant/sensor/gen1/generatorReactivePowerVAR/config"])
    assert load["device_class"] == "power" and load["unit_of_measurement"] == "W"
    assert var["device_class"] == "reactive_power" and var["unit_of_measurement"] == "var"


def test_live_readings_go_unknown_while_disconnected_and_refill_on_reconnect(fresh_state):
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="gen"), lambda: fake)
    fresh_state.add_update_listener(publisher.publish_update)
    fresh_state.rdc_connected = True
    for name, value in (("utilityVoltageV", 248.3), ("gensetState", "Standby"), ("engineStartCount", 90)):
        fresh_state.update(name, value)
    fake.published.clear()

    assert publisher.publish_live_unknown(fresh_state) is False        # connected: nothing to do
    fresh_state.rdc_connected = False
    assert publisher.publish_live_unknown(fresh_state) is True
    assert fake.published == [                                         # the start count is kept
        ("rdc_proxy/gensetState", "None", 0, True), ("rdc_proxy/utilityVoltageV", "None", 0, True)]
    assert publisher.publish_live_unknown(fresh_state) is False        # once per disconnection

    fake.published.clear()
    fresh_state.rdc_connected = True
    fresh_state.update("utilityVoltageV", 248.3)                       # unchanged, still published
    assert ("rdc_proxy/utilityVoltageV", "248.3", 0, True) in fake.published
    fresh_state.rdc_connected = False
    assert publisher.publish_live_unknown(fresh_state) is True         # next disconnection


def test_restored_live_readings_are_unknown_until_the_controller_connects(fresh_state):
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="gen"), lambda: fake)
    fresh_state.restore_values({"utilityVoltageV": [248.3, 1.0], "engineStartCount": [90, 1.0]})
    assert publisher.publish_live_unknown(fresh_state) is True
    assert fake.published == [("rdc_proxy/utilityVoltageV", "None", 0, True)]


def test_live_fields_are_published_fields():
    from rdc_proxy.mqtt import FIELD_META, FIELD_UNITS, LIVE_FIELDS, UNPUBLISHED_FIELDS
    for field in LIVE_FIELDS:
        assert field in FIELD_META or field in FIELD_UNITS
        assert field not in UNPUBLISHED_FIELDS and "expire_after" not in FIELD_META.get(field, {})


def _ticks(text):
    from datetime import datetime
    return int((datetime.fromisoformat(text) - datetime(1, 1, 1)).total_seconds()) * 10**7


def _history_publisher(cfg, state):
    from rdc_proxy.persist import start_event_log
    start_event_log(cfg, state)
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="gen", power_source_interval_s=3600), lambda: fake)
    publisher.start(state)
    return fake, publisher


def _sent(fake, topic):
    return [p for t, p, _q, _r in fake.published if t == topic]


def test_last_event_never_pairs_a_new_event_with_the_old_time(fresh_state, isolated_cfg):
    fake, _publisher = _history_publisher(isolated_cfg, fresh_state)
    fresh_state.rdc_connected = True
    for code, when in ((125, "2026-12-30 10:00:00"), (126, "2026-12-30 10:20:06")):
        rec = struct.pack("<IHq", 1, code, _ticks(when)).ljust(54, b"\0")
        assert fresh_state._ingest_events(0x2715, len(rec), rec)
    assert _sent(fake, "rdc_proxy/lastEvent") == [
        "Engine start, Dec 30, 10:00 AM", "Engine stop, Dec 30, 10:20 AM"]
    assert _sent(fake, "rdc_proxy/lastRun") == [
        "Run, Dec 30, 10:00 AM (running)", "Run, Dec 30, 10:00 AM (20 min)"]
    attributes = json.loads(_sent(fake, "rdc_proxy/lastRun/attributes")[-1])
    assert attributes["duration_s"] == 1206 and attributes["kind"] == "run"
    config = json.loads(_sent(fake, "homeassistant/sensor/gen/lastRun/config")[0])
    assert config["name"] == "Last Run" and config["json_attributes_topic"] == "rdc_proxy/lastRun/attributes"


def test_runs_missed_while_disconnected_are_published_from_the_resent_history(fresh_state, isolated_cfg):
    fake, publisher = _history_publisher(isolated_cfg, fresh_state)
    fresh_state.rdc_connected = True
    fresh_state._import_event_history([
        (171, _ticks("2026-12-23 10:00:00"), 31, 0), (125, _ticks("2026-12-23 10:00:01"), 31, 0),
        (126, _ticks("2026-12-23 10:20:08"), 31, 0), (125, _ticks("2026-12-27 09:12:59"), 31, 0),
        (126, _ticks("2026-12-27 09:13:10"), 31, 0)])
    assert _sent(fake, "rdc_proxy/lastRun")[-1] == "Run, Dec 27, 9:12 AM (11 s)"
    count = len(fake.published)
    assert publisher.publish_history(fresh_state) is True              # unchanged: nothing sent again
    assert len(fake.published) == count


def test_last_event_without_a_history_is_the_bare_name(fresh_state, isolated_cfg):
    fake = FakeMqttClient()
    publisher = MqttPublisher(_cfg(device_id="gen", power_source_interval_s=3600), lambda: fake)
    publisher.start(fresh_state)
    fresh_state.update("lastEvent", "Engine stop")
    assert _sent(fake, "rdc_proxy/lastEvent") == ["Engine stop"]
