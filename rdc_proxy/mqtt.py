"""MQTT publishing for Home Assistant ingestion."""

from datetime import datetime, timedelta
import json
import os
import re
import threading
import time

from rdc_proxy import history
from rdc_proxy.config import CFG
from rdc_proxy.persist import events_path
from rdc_proxy.wire import PARAM_MAP


FIELD_UNITS = {name: units for name, _transform, units in PARAM_MAP.values()}
HA_UNITS = {
    "C": "\u00b0C",
    "F": "\u00b0F",
    "VAR": "var",
}

_MEAS = {"state_class": "measurement"}
_DIAG = {"entity_category": "diagnostic"}
# Readings that stream continuously while the engine runs and stop when it
# stops: Home Assistant marks them unavailable instead of holding the last one.
_RUN_ONLY = {"expire_after": 120}

FIELD_META = {
    "batteryVoltageV": {"device_class": "voltage", **_MEAS},
    "controllerTempC": {"device_class": "temperature", **_MEAS},
    "lubeOilTempC": {"device_class": "temperature", **_MEAS},
    "engineHeadTempF": {"device_class": "temperature", **_MEAS, **_RUN_ONLY, "name": "Engine Head Temp"},
    "engineCoolantTempC": {"device_class": "temperature", **_MEAS, "enabled_by_default": False},
    "engineCompartmentTempC": {"device_class": "temperature", **_MEAS, "enabled_by_default": False},
    "engineOilPressureKpa": {"device_class": "pressure", **_MEAS, "enabled_by_default": False},
    "lowOilPressureSwitch": dict(_DIAG),
    "engineSpeedRpm": {**_MEAS, "name": "Engine Speed"},
    "engineTargetSpeedRpm": {**_MEAS, "name": "Engine Target Speed"},
    "engineFrequencyHz": {"device_class": "frequency", **_MEAS, "name": "Generator Frequency"},
    "engineFrequencyHz_2": {"device_class": "frequency", **_MEAS,
                            "name": "Generator Frequency at Transfer Switch"},
    "governorPct": {**_MEAS, **_DIAG, **_RUN_ONLY, "name": "Governor"},
    "generatorVoltageV": {"device_class": "voltage", **_MEAS},
    "generatorVoltageV_2": {"device_class": "voltage", **_MEAS, "name": "Generator Voltage Average"},
    "atsGeneratorVoltageV": {"device_class": "voltage", **_MEAS,
                             "name": "Generator Voltage at Transfer Switch"},
    "atsGeneratorVoltageV_B": {"device_class": "voltage", **_MEAS,
                               "name": "Generator Voltage at Transfer Switch Average"},
    "generatorLoadW": {"device_class": "power", **_MEAS, "name": "Generator Load"},
    "generatorLoadL1W": {"device_class": "power", **_MEAS, "name": "Generator Load L1"},
    "generatorLoadPercent": {**_MEAS, "name": "Generator Load Percent"},
    "generatorCurrentA": {"device_class": "current", **_MEAS},
    "generatorPowerFactor": {"device_class": "power_factor", **_MEAS},
    "generatorPowerFactorL1": {"device_class": "power_factor", **_MEAS, **_DIAG},
    "generatorApparentPowerVA": {"device_class": "apparent_power", **_MEAS},
    "generatorApparentPowerL1VA": {"device_class": "apparent_power", **_MEAS, **_DIAG},
    "generatorReactivePowerVAR": {"device_class": "reactive_power", **_MEAS},
    "generatorReactivePowerL1VAR": {"device_class": "reactive_power", **_MEAS, **_DIAG},
    "gensetPowerRatingKw": {"device_class": "power", **_DIAG, "name": "Genset Power Rating"},
    "utilityVoltageV": {"device_class": "voltage", **_MEAS},
    "utilityVoltageV_B": {"device_class": "voltage", **_MEAS, "name": "Utility Voltage Average"},
    "utilityFrequencyHz": {"device_class": "frequency", **_MEAS},
    "atsPosition": {"name": "Transfer Switch Position Code", **_DIAG},
    "atsPosition_2": {"name": "Transfer Switch Position Code 2", **_DIAG},
    "atsSourcesAvailable": {"name": "Sources Available Code", **_DIAG},
    "generatorStatusCode": {"name": "Genset State Code", **_DIAG},
    "gensetState": {"name": "Genset State"},
    "engineRunningOutput": dict(_DIAG),
    "localStartMode": dict(_DIAG),
    "exerciseMode": dict(_DIAG),
    "exerciseInterval": dict(_DIAG),
    "exerciseDurationMin": {"device_class": "duration", **_DIAG, "name": "Exercise Duration"},
    "totalOperationHours": {"device_class": "duration", "state_class": "total_increasing",
                            "name": "Controller Powered Hours"},
    "totalOperationHours_2": {"device_class": "duration", "state_class": "total_increasing", **_DIAG,
                              "name": "Controller Powered Hours 2"},
    "totalRuntimeHours": {"device_class": "duration", "state_class": "total_increasing",
                          "name": "Engine Run Hours"},
    "totalLoadedRuntimeHours": {"device_class": "duration", "state_class": "total_increasing",
                                "name": "Engine Loaded Run Hours"},
    # total_increasing: it climbs with engine hours and drops to zero at a
    # service, which Home Assistant reads as a new cycle. Dropping the state
    # class (0.4.4+mistymoose.10) stopped its long-term statistics.
    "maintHoursSinceLast": {"device_class": "duration", "state_class": "total_increasing",
                            "name": "Run Hours Since Maintenance"},
    "maintenanceDueInHours": {"device_class": "duration", "name": "Run Hours Until Maintenance"},
    "maintenanceDueInS": {"device_class": "duration", **_DIAG, "name": "Maintenance Due In"},
    "maintenancePeriodDays": {"device_class": "duration", **_DIAG, "name": "Maintenance Period"},
    "engineStartCount": {"state_class": "total_increasing", "name": "Engine Starts"},
    "lastMaintenanceTime": {"device_class": "timestamp", "name": "Last Maintenance"},
    "nextMaintenanceTime": {"device_class": "timestamp", "name": "Next Maintenance"},
    "nextExerciseTime": {"device_class": "timestamp", "name": "Next Exercise"},
    "lastEvent": {"name": "Last Event"},
    "lastEventCode": dict(_DIAG),
    "lastEventTime": {"device_class": "timestamp", "name": "Last Event Time"},
    "activeConditionCodes": dict(_DIAG),
    "alternatorPartNumber": dict(_DIAG),
    "controllerSerialNumber": dict(_DIAG),
    "engineModel": dict(_DIAG),
    "engineSerialNumber": dict(_DIAG),
    "timestamp": {
        "device_class": "timestamp",
        "enabled_by_default": False,
        "entity_category": "diagnostic",
    },
}

DEVICE_FIELDS = {"modelCode", "serialNumber"}

# Decoded but not published: the secondary engine speed starts at -1024 and
# never returns to 0 after a stop, so it is not a trustworthy reading.
UNPUBLISHED_FIELDS = {"engineSpeedRpm_2"}
# Sensors earlier versions published. Their discovery configs and retained
# states are cleared once, so Home Assistant removes the stale entities.
RETIRED_FIELDS = (
    "engineSpeedRpm_2", "generatorVoltageV_3", "generatorVoltageV_4",
    "engineState", "engineState_2", "engineStateCode",
    "controllerHardwareVersion", "governorPositionPct", "localMode",
    "generatorLoadW_2", "generatorApparentPowerVA_2", "generatorReactivePowerVAR_2",
)

# Derived sensor: what is feeding the house, decided by GeneratorState from
# fresh readings only. Published on change and re-published periodically,
# because it also changes when readings go stale or the RDC disconnects —
# not only when a field updates.
POWER_SOURCE_FIELD = "powerSource"
POWER_SOURCE_OPTIONS = ["utility", "generator", "unknown"]
FIELD_META[POWER_SOURCE_FIELD] = {"device_class": "enum", "options": POWER_SOURCE_OPTIONS}
GENERATOR_STATE_FIELD = "generatorState"
GENERATOR_STATE_OPTIONS = ["standby", "exercise", "running", "off", "unknown"]
FIELD_META[GENERATOR_STATE_FIELD] = {"device_class": "enum", "options": GENERATOR_STATE_OPTIONS}
# From the recorded event history, name and time in one message: sent as two,
# Home Assistant briefly pairs a new event with the previous one's time.
LAST_EVENT_FIELD = "lastEvent"
LAST_RUN_FIELD = "lastRun"
FIELD_META[LAST_RUN_FIELD] = {"name": "Last Run"}
DERIVED_FIELDS = (POWER_SOURCE_FIELD, GENERATOR_STATE_FIELD, LAST_EVENT_FIELD, LAST_RUN_FIELD)

# Readings that describe this moment. While the RDC is disconnected they are
# published as unknown; the RDC sends its current values, changed or not, when
# it connects, which fills them in again. Everything else (counters, hours,
# schedules, the last event, part numbers) is a record that stays true, so its
# last value is kept. Fields with expire_after look after themselves.
LIVE_FIELDS = frozenset({
    "batteryVoltageV", "controllerTempC", "lubeOilTempC", "engineCoolantTempC",
    "engineCompartmentTempC", "engineOilPressureKpa", "lowOilPressureSwitch",
    "engineSpeedRpm", "engineTargetSpeedRpm", "engineFrequencyHz", "engineFrequencyHz_2",
    "generatorVoltageV", "generatorVoltageV_2", "atsGeneratorVoltageV", "atsGeneratorVoltageV_B",
    "generatorLoadW", "generatorLoadL1W", "generatorLoadPercent", "generatorCurrentA",
    "generatorPowerFactor", "generatorPowerFactorL1", "generatorApparentPowerVA",
    "generatorApparentPowerL1VA", "generatorReactivePowerVAR", "generatorReactivePowerL1VAR",
    "utilityVoltageV", "utilityVoltageV_B", "utilityFrequencyHz",
    "atsPosition", "atsPosition_2", "atsSourcesAvailable", "generatorStatusCode", "gensetState",
    "engineRunningOutput", "activeConditionCodes",
    "loadShed_HVAC_A", "loadShed_HVAC_B", "loadShed_Load_A", "loadShed_Load_B",
    "loadShed_Load_C", "loadShed_Load_D",
})
# Home Assistant's MQTT sensor reads this payload as "unknown".
UNKNOWN_PAYLOAD = "None"


def _slug(value):
    return re.sub(r"[^a-z0-9_]+", "_", value.lower()).strip("_")


def _field_slug(field):
    return _slug(re.sub(r"(?<!^)(?=[A-Z])", "_", field))


def _friendly_name(field):
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", field).replace("_", " ")
    return (
        words.title()
        .replace(" Voltage V", " Voltage")
        .replace(" Temp C", " Temp")
        .replace(" Frequency Hz", " Frequency")
        .replace(" Rpm", " RPM")
    )


def _topic(*parts):
    return "/".join(str(p).strip("/") for p in parts if str(p).strip("/"))


TIMESTAMP_FIELDS = {
    "timestamp", "lastEventTime", "lastMaintenanceTime", "nextMaintenanceTime", "nextExerciseTime",
}


def _timestamp_payload(value):
    # Controller timestamps are .NET ticks holding its local wall clock time.
    # Attach the controller's timezone (controller_timezone, else this
    # host's) so Home Assistant does not read the wall-clock value as UTC.
    ts = datetime(1, 1, 1) + timedelta(microseconds=int(value) / 10)
    tzname = CFG.get("controller_timezone")
    if tzname:
        try:
            from zoneinfo import ZoneInfo
            return ts.replace(tzinfo=ZoneInfo(tzname)).isoformat()
        except Exception as e:
            print(f"[mqtt] controller_timezone {tzname!r} unusable ({e}); using host timezone", flush=True)
    return ts.astimezone().isoformat()


def _field_payload(field, value):
    if field in TIMESTAMP_FIELDS:
        try:
            return _timestamp_payload(value)
        except (OverflowError, TypeError, ValueError):
            return str(value)
    return str(value)


class MqttPublisher:
    def __init__(self, cfg, client_factory=None):
        self.cfg = cfg
        self.base_topic = cfg.get("base_topic", "rdc_proxy")
        self.discovery_prefix = cfg.get("discovery_prefix", "homeassistant")
        self.configured_device_id = _slug(cfg.get("device_id", ""))
        self.device_name = cfg.get("device_name", "Generator")
        self.retain = bool(cfg.get("retain", True))
        self.qos = int(cfg.get("qos", 0))
        self.client = self._make_client(client_factory)
        self._discovered = set()
        self._pending_discovery = set()
        self._serial_number = None
        self._model_code = None
        self._availability_online = False
        self._derived_sent = {}      # field -> ((state, attributes to compare), sent_at)
        self._state = None
        self._history_lock = threading.Lock()
        self._history_seen = None    # (mtime, size) of the event history last read
        self._history = (None, None)     # (newest event, newest run)
        self._retired_cleared = False
        self._live_cleared = False   # live readings published as unknown for this disconnection
        self._live_lock = threading.Lock()
        self.power_source_interval = float(cfg.get("power_source_interval_s", 5))
        self.power_source_heartbeat = float(cfg.get("power_source_heartbeat_s", 60))

    def _make_client(self, client_factory):
        if client_factory:
            return client_factory()

        import paho.mqtt.client as mqtt

        client_id = self.cfg.get("client_id", "rdc-proxy")
        if hasattr(mqtt, "CallbackAPIVersion"):
            return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        return mqtt.Client(client_id=client_id)

    def start(self, state):
        self._state = state
        username = self.cfg.get("username")
        password = self.cfg.get("password")
        if username:
            self.client.username_pw_set(username, password or None)
        self.client.on_connect = self._on_connect
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.will_set(
            _topic(self.base_topic, "status"),
            "offline",
            qos=self.qos,
            retain=True,
        )
        self.client.connect_async(
            self.cfg["host"],
            int(self.cfg.get("port", 1883)),
            keepalive=60,
        )
        self.client.loop_start()
        state.add_update_listener(self.publish_update)
        threading.Thread(
            target=self._power_source_loop, args=(state,), daemon=True
        ).start()
        print(
            f"[mqtt] publishing to {self.cfg['host']}:{int(self.cfg.get('port', 1883))}",
            flush=True,
        )

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties=None):
        if reason_code == 0 or str(reason_code) == "Success":
            self.publish_availability(True)

    def _power_source_loop(self, state):
        while True:
            time.sleep(self.power_source_interval)
            try:
                self.publish_power_source(state)
                self.publish_live_unknown(state)
                self.publish_history(state)
            except Exception as e:
                print(f"[mqtt] power source publish failed: {e}", flush=True)

    def publish_live_unknown(self, state):
        """Once per disconnection, publish the live readings as unknown.
        Returns True if anything was sent."""
        with self._live_lock:             # a value arriving meanwhile is published after, not before
            if state.rdc_connected:
                self._live_cleared = False
                return False
            if self._live_cleared:
                return False
            fields = sorted(LIVE_FIELDS & state.reported_fields())
            for field in fields:
                self.client.publish(
                    _topic(self.base_topic, field), UNKNOWN_PAYLOAD, qos=self.qos, retain=self.retain)
            self._live_cleared = True
            return bool(fields)

    def publish_power_source(self, state, now=None):
        """Publish the derived sensors (power source, generator state) that
        changed or whose heartbeat is due. Returns True if anything was sent."""
        now = time.time() if now is None else now
        source, reason, utility_age_s = state.get_power_source()
        gen_state, gen_reason = state.get_generator_state()
        sent = self._publish_derived(
            POWER_SOURCE_FIELD, source, {"reason": reason, "utility_age_s": utility_age_s}, now)
        sent = self._publish_derived(
            GENERATOR_STATE_FIELD, gen_state, {"reason": gen_reason}, now) or sent
        return sent

    def publish_history(self, state, now=None):
        """Publish the last event and the last engine run from the recorded
        event history. Returns False if there is no history."""
        now = time.time() if now is None else now
        with self._history_lock:
            try:
                st = os.stat(events_path(CFG))
            except OSError:
                return False
            seen = (st.st_mtime_ns, st.st_size)
            if seen != self._history_seen:
                events = history.load_events(CFG)
                runs = history.build_runs(events)
                self._history = (events[-1] if events else None, runs[-1] if runs else None)
                self._history_seen = seen
            event, run = self._history
            if event is None:
                return False
            self._publish_derived(
                LAST_EVENT_FIELD, history.event_text(event),
                {"time": event["time"], "event": history.readable_label(event["label"]),
                 "code": event["code"], "kind": event["kind"]}, now)
            if run is not None:
                self._publish_derived(LAST_RUN_FIELD, history.run_text(run, state.rdc_connected), dict(run), now)
            return True

    def _publish_derived(self, field, value, attributes, now):
        # A reason stands for the other attributes, which can be ages that
        # change every time.
        current = (value, attributes.get("reason") or attributes)
        last, sent_at = self._derived_sent.get(field, (None, 0.0))
        if current == last and (now - sent_at) < self.power_source_heartbeat:
            return False
        self._publish_discovery(field)
        self.client.publish(
            _topic(self.base_topic, field, "attributes"),
            json.dumps(attributes, sort_keys=True),
            qos=self.qos,
            retain=self.retain,
        )
        self.client.publish(
            _topic(self.base_topic, field),
            value,
            qos=self.qos,
            retain=self.retain,
        )
        self._derived_sent[field] = (current, now)
        return True

    def publish_availability(self, online):
        payload = "online" if online else "offline"
        self.client.publish(
            _topic(self.base_topic, "status"),
            payload,
            qos=self.qos,
            retain=True,
        )
        self._availability_online = online

    def publish_update(self, field, value, _timestamp):
        if field in UNPUBLISHED_FIELDS:
            return
        if field == LAST_EVENT_FIELD and self._state is not None and CFG.get("event_log", True) \
                and self.publish_history(self._state):
            return                        # published with its time; without a history, the bare name
        if not self._availability_online:
            self.publish_availability(True)
        had_device_id = self._device_id() is not None
        device_metadata_changed = False
        if field == "serialNumber" and value:
            serial_number = str(value)
            device_metadata_changed = serial_number != self._serial_number
            self._serial_number = serial_number
        if field == "modelCode" and value:
            model_code = str(value)
            device_metadata_changed = model_code != self._model_code
            self._model_code = model_code
        if field not in DEVICE_FIELDS:
            self._publish_discovery(field)
        with self._live_lock:
            self._live_cleared = False
            self.client.publish(
                _topic(self.base_topic, field),
                _field_payload(field, value),
                qos=self.qos,
                retain=self.retain,
            )
        if not had_device_id and self._device_id() is not None:
            self._publish_pending_discovery()
        elif device_metadata_changed and self._device_id() is not None:
            self._republish_discovery()

    def _device_id(self):
        if self.configured_device_id:
            return self.configured_device_id
        if self._serial_number:
            return _slug(self._serial_number)
        return None

    def _device_identifier(self):
        if self._serial_number:
            return f"kohler_generator_{_slug(self._serial_number)}"
        return f"rdc_proxy_{self._device_id()}"

    def _publish_pending_discovery(self):
        pending = sorted(self._pending_discovery)
        self._pending_discovery.clear()
        for field in pending:
            self._publish_discovery(field)

    def _republish_discovery(self):
        for field in sorted(self._discovered):
            self._publish_discovery(field, force=True)

    def _publish_discovery(self, field, force=False):
        device_id = self._device_id()
        if device_id is None:
            self._pending_discovery.add(field)
            return
        if not self._retired_cleared:
            self._retired_cleared = True
            for old in RETIRED_FIELDS:
                self.client.publish(
                    _topic(self.discovery_prefix, "sensor", device_id, old, "config"),
                    "", qos=self.qos, retain=True)
                self.client.publish(_topic(self.base_topic, old), "", qos=self.qos, retain=True)
        if field in self._discovered and not force:
            return
        self._discovered.add(field)

        object_id = f"generator_{device_id}_{_field_slug(field)}"
        payload = {
            "name": _friendly_name(field),
            "unique_id": object_id,
            "state_topic": _topic(self.base_topic, field),
            "availability_topic": _topic(self.base_topic, "status"),
            "device": {
                "identifiers": [self._device_identifier()],
                "name": self.device_name,
                "manufacturer": "Kohler",
            },
        }
        if self._serial_number:
            payload["device"]["serial_number"] = self._serial_number
        if self._model_code:
            payload["device"]["model"] = self._model_code
        unit = FIELD_UNITS.get(field)
        if unit:
            payload["unit_of_measurement"] = HA_UNITS.get(unit, unit)
        payload.update(FIELD_META.get(field, {}))
        if field in DERIVED_FIELDS:
            payload["json_attributes_topic"] = _topic(self.base_topic, field, "attributes")

        self.client.publish(
            _topic(self.discovery_prefix, "sensor", device_id, field, "config"),
            json.dumps(payload, sort_keys=True),
            qos=self.qos,
            retain=True,
        )


def start_mqtt_publisher(cfg, state):
    mqtt_cfg = cfg.get("mqtt", {})
    if not mqtt_cfg.get("enabled"):
        return None
    publisher = MqttPublisher(mqtt_cfg)
    publisher.start(state)
    return publisher
