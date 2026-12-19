"""Defaults and config loader for rdc-proxy.

Note: load_config MUTATES the module-level CFG dict in place (clear + update)
rather than rebinding it. This is important because other modules do
`from rdc_proxy.config import CFG` — they hold a reference to this dict, and
rebinding would leave them pointing at an empty stale object.
"""

import json
import os

# Per-field, per-mode stale threshold (seconds). snapshot() prunes a field
# when time since its last update exceeds the threshold for the current mode.
# Missing field entry → fall back to stale_seconds. Missing MODE entry inside
# a field → the field is engine-gated / not emitted in that mode → pruned
# from the snapshot regardless of how recent the last value was. Derived
# from real captures on a Kohler RDC2 (see docs/CADENCE-ANALYSIS.md).
# NOTE: the RDC reports a value only when it changes. Fields that are
# meaningful in every mode are therefore sticky (-1): the last reported
# value is shown for as long as we have one, instead of flipping to
# "No Data" whenever the reading holds steady.
STALE_THRESHOLDS_DEFAULTS = {
    # Meaningful in every mode: sticky (the RDC only reports changes).
    "batteryVoltageV": {"standby": -1, "exercise": -1, "running": -1},
    "controllerTempC": {"standby": -1, "exercise": -1, "running": -1},
    "lubeOilTempC": {"standby": -1, "exercise": -1, "running": -1},
    "totalOperationHours": {"standby": -1, "exercise": -1, "running": -1},
    "totalOperationHours_2": {"standby": -1, "exercise": -1, "running": -1},
    "totalRuntimeHours": {"standby": -1, "exercise": -1, "running": -1},
    "totalLoadedRuntimeHours": {"standby": -1, "exercise": -1, "running": -1},
    "maintHoursSinceLast": {"standby": -1, "exercise": -1, "running": -1},
    "maintenanceDueInHours": {"standby": -1, "exercise": -1, "running": -1},
    "maintenanceDueInS": {"standby": -1, "exercise": -1, "running": -1},
    "maintenancePeriodDays": {"standby": -1, "exercise": -1, "running": -1},
    "engineStartCount": {"standby": -1, "exercise": -1, "running": -1},
    "utilityFrequencyHz": {"standby": -1, "exercise": -1, "running": -1},
    "utilityVoltageV": {"standby": -1, "exercise": -1, "running": -1},
    "utilityVoltageV_B": {"standby": -1, "exercise": -1, "running": -1},
    "atsPosition": {"standby": -1, "exercise": -1, "running": -1},
    "atsPosition_2": {"standby": -1, "exercise": -1, "running": -1},
    "atsSourcesAvailable": {"standby": -1, "exercise": -1, "running": -1},
    "generatorStatusCode": {"standby": -1, "exercise": -1, "running": -1},
    "gensetState": {"standby": -1, "exercise": -1, "running": -1},
    "engineRunningOutput": {"standby": -1, "exercise": -1, "running": -1},
    "engineTargetSpeedRpm": {"standby": -1, "exercise": -1, "running": -1},
    "exerciseMode": {"standby": -1, "exercise": -1, "running": -1},
    "exerciseInterval": {"standby": -1, "exercise": -1, "running": -1},
    "exerciseDurationMin": {"standby": -1, "exercise": -1, "running": -1},
    "lowOilPressureSwitch": {"standby": -1, "exercise": -1, "running": -1},
    "localStartMode": {"standby": -1, "exercise": -1, "running": -1},
    "gensetPowerRatingKw": {"standby": -1, "exercise": -1, "running": -1},
    "lastEventCode": {"standby": -1, "exercise": -1, "running": -1},
    "lastEvent": {"standby": -1, "exercise": -1, "running": -1},
    "lastEventTime": {"standby": -1, "exercise": -1, "running": -1},
    "activeConditionCodes": {"standby": -1, "exercise": -1, "running": -1},
    "lastMaintenanceTime": {"standby": -1, "exercise": -1, "running": -1},
    "nextMaintenanceTime": {"standby": -1, "exercise": -1, "running": -1},
    "nextExerciseTime": {"standby": -1, "exercise": -1, "running": -1},
    "alternatorPartNumber": {"standby": -1, "exercise": -1, "running": -1},
    "controllerSerialNumber": {"standby": -1, "exercise": -1, "running": -1},
    "engineModel": {"standby": -1, "exercise": -1, "running": -1},
    "engineSerialNumber": {"standby": -1, "exercise": -1, "running": -1},
    "loadShed_HVAC_A": {"standby": -1, "exercise": -1, "running": -1},
    "loadShed_HVAC_B": {"standby": -1, "exercise": -1, "running": -1},
    "loadShed_Load_A": {"standby": -1, "exercise": -1, "running": -1},
    "loadShed_Load_B": {"standby": -1, "exercise": -1, "running": -1},
    "loadShed_Load_C": {"standby": -1, "exercise": -1, "running": -1},
    "loadShed_Load_D": {"standby": -1, "exercise": -1, "running": -1},
    "modelCode": {"standby": -1, "exercise": -1, "running": -1},
    "serialNumber": {"standby": -1, "exercise": -1, "running": -1},
    # Only reported while the engine runs.
    "engineFrequencyHz": {"exercise": 5, "running": 5},
    "engineFrequencyHz_2": {"exercise": 15, "running": 15},
    "engineSpeedRpm": {"exercise": 5, "running": 5},
    "engineSpeedRpm_2": {"exercise": 5, "running": 5},
    "generatorVoltageV": {"exercise": 30, "running": 30},
    "generatorVoltageV_2": {"exercise": 30, "running": 30},
    "atsGeneratorVoltageV": {"exercise": 15, "running": 15},
    "atsGeneratorVoltageV_B": {"exercise": 15, "running": 15},
    "engineHeadTempF": {"exercise": 30, "running": 30},
    "governorPct": {"exercise": 30, "running": 30},
    "generatorLoadW": {"exercise": 30, "running": 30},
    "generatorLoadL1W": {"exercise": 30, "running": 30},
    "generatorLoadPercent": {"exercise": 30, "running": 30},
    "generatorCurrentA": {"exercise": 30, "running": 30},
    "generatorPowerFactor": {"exercise": 30, "running": 30},
    "generatorPowerFactorL1": {"exercise": 30, "running": 30},
    "generatorApparentPowerVA": {"exercise": 30, "running": 30},
    "generatorApparentPowerL1VA": {"exercise": 30, "running": 30},
    "generatorReactivePowerVAR": {"exercise": 30, "running": 30},
    "generatorReactivePowerL1VAR": {"exercise": 30, "running": 30},
    "engineOilPressureKpa": {"exercise": 30, "running": 30},
    "engineCoolantTempC": {"exercise": 30, "running": 30},
    "engineCompartmentTempC": {"exercise": 30, "running": 30},
    "timestamp": {"standby": 5, "exercise": 5, "running": 5},
}

# Per-field, per-mode visibility. False → the dashboard hides the element
# entirely (no gauge, no No-Data overlay) because the field is genuinely not
# meaningful in that mode. True (or absent) → show the element; if the value
# is stale/missing, the No-Data overlay applies. Defaults below hide engine-
# gated fields in standby — they're physically not emitted, so showing a
# perpetual No-Data is noise, not information.
VISIBILITY_DEFAULTS = {
    "standby": {f: False for f in (
        "engineSpeedRpm", "engineSpeedRpm_2", "engineFrequencyHz", "engineFrequencyHz_2",
        "generatorVoltageV", "generatorVoltageV_2", "atsGeneratorVoltageV", "atsGeneratorVoltageV_B",
    )},
    "exercise": {},
    "running": {},
}

DEFAULT_CONFIG = {
    "web_listen_addr": "0.0.0.0",
    "web_port": 80,
    "proxy_listen_addr": "0.0.0.0",
    "proxy_port": 5253,
    "rdc_ip": "10.0.0.50",
    "cloud_dns": "devices.kohler.com",
    "cloud_port": 5253,
    "internet_check_interval_s": 30,
    "internet_stable_before_proxy_s": 300,
    "oil_check_runtime_hours": 24,
    "stale_seconds": 45,
    # How long the RDC link may be completely silent before the power
    # source is reported as "unknown". (Not the age of the utility reading:
    # the RDC only reports changes, so a steady reading can be hours old.)
    "power_source_max_age_s": 120,
    # Generator state: an engine-speed report above idle only counts as
    # "running" if it is this recent, and "standby" is only reported after
    # the link has been live this long with no engine activity.
    "engine_fresh_s": 60,
    "standby_settle_s": 60,
    # Save the last reported values to <config_dir>/last-values.json and
    # restore them at startup (the RDC does not repeat them on reconnect).
    # Timezone of the controller's own clock (e.g. "America/New_York"), used
    # to publish its timestamps correctly. Empty = this host's local timezone.
    "controller_timezone": "",
    # Append every controller event to <config_dir>/events.csv.
    "event_log": True,
    "persist_values": True,
    "persist_interval_s": 30,
    "stale_thresholds": STALE_THRESHOLDS_DEFAULTS,
    "visibility": VISIBILITY_DEFAULTS,
    "config_dir": "/etc/rdc-proxy",
    # Write every parameter value change to <config_dir>/param-log.csv
    # (for working out new mappings). Rotated once at param_log_max_mb.
    "param_log": False,
    "param_log_max_mb": 20,
    # Leave out the once-a-second clock and two-value flicker (see paramlog).
    "param_log_thin": True,
    # Record what the cloud sends to the generator in <config_dir>/cloud-log.csv
    # (see cloudlog). Rotated once at cloud_log_max_mb.
    "cloud_log": True,
    "cloud_log_max_mb": 10,
    # Treat the cloud connection as dead after this many seconds without an
    # acknowledgement or without internet, instead of the kernel's ~15 minutes.
    "cloud_dead_after_s": 60,
    # When the cloud side of a session fails, keep the generator connected
    # and receive its data locally instead of hanging up on it.
    "local_takeover": True,
    # A local session is ended, so the generator reconnects through to the
    # cloud, once the internet has been stable this long. None = use
    # internet_stable_before_proxy_s; 0 = never (use the dashboard button).
    "cloud_return_after_s": None,
    # Send settings to the generator from the dashboard (see control). Needs
    # web_login as well. Off by default.
    "controls": False,
    # Set the controller clock every this many hours when it has drifted by
    # 2 s or more (0 = off). Needs controls and controller_timezone.
    "clock_sync_hours": 0,
    # Dashboard access control, both off by default.
    # web_allowed_ips: client addresses that may connect at all (empty = any).
    # web_login: require signing in. The account is created in the browser
    # at /setup using a one-time code printed to the service log, and is
    # stored in <config_dir>/web-auth.json (see rdc_proxy/auth.py).
    "web_allowed_ips": [],
    "web_login": False,
    "web_session_days": 30,
    "mqtt": {
        "enabled": False,
        "host": "homeassistant.local",
        "port": 1883,
        "username": "",
        "password": "",
        "client_id": "rdc-proxy",
        "base_topic": "rdc_proxy",
        "discovery_prefix": "homeassistant",
        "device_id": "",
        "device_name": "Generator",
        "retain": True,
        "qos": 0,
    },
    "gauges": {
        "battery_v": {"min": 10.0, "max": 16.0, "green": [12.0, 14.0], "yellow": [11.5, 14.5], "unit": "V", "label": "Battery Voltage"},
        "utility_v": {"min": 200, "max": 280, "green": [228, 252], "yellow": [216, 264], "unit": "V", "label": "Utility Voltage"},
        "generator_v": {"min": 0, "max": 300, "green": [228, 252], "yellow": [216, 264], "unit": "V", "label": "Generator Voltage"},
        "controller_temp_f": {"min": 30, "max": 220, "green": [30, 120], "yellow": [120, 160], "unit": "\u00b0F", "label": "Controller Temp"},
        "oil_temp_f": {"min": 30, "max": 350, "green": [30, 200], "yellow": [200, 240], "unit": "\u00b0F", "label": "Oil Temp"},
        "rpm": {"min": 0, "max": 4500, "green": [3540, 3660], "yellow": [3400, 3800], "unit": "RPM", "label": "Engine Speed"},
        "frequency_hz": {"green": [59.5, 60.5], "yellow": [59.0, 61.0], "unit": "Hz", "label": "Frequency"},
        "utility_hz": {"green": [59.5, 60.5], "yellow": [59.0, 61.0], "unit": "Hz", "label": "Utility Frequency"},
    },
}

CFG = {}
CONFIG_FILE = None


def deep_merge_gauges(defaults, user):
    merged = {**defaults}
    for k, v in user.items():
        merged[k] = {**merged[k], **v} if k in merged else v
    return merged


def _deep_merge_per_mode(defaults, user):
    """Merge user overrides into a {field: {mode: value}} dict (stale_thresholds)
    or {mode: {field: value}} dict (visibility). User's inner dict is shallow-
    merged on top of the default's inner dict for each outer key, so a user
    touching one field/mode doesn't wipe out defaults for the others."""
    merged = {**defaults}
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = {**merged[k], **v}
        else:
            merged[k] = v
    return merged


def _install(new_cfg):
    CFG.clear()
    CFG.update(new_cfg)


def load_config(path):
    global CONFIG_FILE
    CONFIG_FILE = path
    if os.path.exists(path):
        with open(path) as f:
            user = json.load(f)
        merged = {**DEFAULT_CONFIG, **user}
        if "mqtt" in user:
            merged["mqtt"] = {**DEFAULT_CONFIG["mqtt"], **user["mqtt"]}
        if "gauges" in user:
            merged["gauges"] = deep_merge_gauges(DEFAULT_CONFIG["gauges"], user["gauges"])
        if "stale_thresholds" in user:
            merged["stale_thresholds"] = _deep_merge_per_mode(
                STALE_THRESHOLDS_DEFAULTS, user["stale_thresholds"]
            )
        if "visibility" in user:
            merged["visibility"] = _deep_merge_per_mode(
                VISIBILITY_DEFAULTS, user["visibility"]
            )
        _install(merged)
        print(f"[config] loaded from {path}", flush=True)
    else:
        _install(DEFAULT_CONFIG)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print(f"[config] generated defaults at {path}", flush=True)
    return CFG


def save_config():
    """Persist the live CFG back to CONFIG_FILE. In-memory updates to CFG
    take effect on the next proxy loop iteration without a service restart."""
    if not CONFIG_FILE:
        raise RuntimeError("save_config called before load_config")
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(CFG, f, indent=2)
    print(f"[config] saved to {CONFIG_FILE}", flush=True)
