"""Rod-pump anomaly detector (rules + statistics).

It subscribes to the well telemetry (published by the Connector Modbus in
the Barbara Standard Data Model) and publishes the well status in the same
format. Thresholds come from appconfig.json, reloaded on change.

It does not depend on the simulator: it works the same with data from a
real well.
"""
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

APPCONFIG = os.environ.get("APPCONFIG_PATH", "/appconfig/appconfig.json")

DEFAULTS = {
    "mqttHost": "mqttbbr",
    "mqttPort": 8883,
    "telemetryTopic": "acme/pad01/well01/rodpump/telemetry",
    "isa95": {"enterprise": "acme", "site": "pad01", "area": "well01", "line": "rodpump"},
    "statusDevice": "status",
    "alarmDevice": "alarm",
    "reference": {"max_load": 75.0, "flow": 20.0},
    "rules": {
        "rodBreakLoadFactor": 0.6,
        "gasLockFillPct": 40,
        "gasLockFlowFactor": 0.25,
        "fluidPoundFillPct": 70,
        "pumpWearFlowDrop": 0.15,
        "pumpWearMinFillPct": 80,
    },
    "statistics": {
        "variables": ["motor_current", "max_load", "gross_flow", "tubing_pressure"],
        "alpha": 0.05,
        "zMax": 4.0,
        "warmupSamples": 30,
    },
    "persistence": 2,
    "noDataTimeoutS": 15,
    "debugLevel": "info",
}

STATES = {
    "normal": 0,
    "anomaly": 1,
    "pump_wear": 2,
    "fluid_pound": 3,
    "gas_lock": 4,
    "rod_break": 5,
    "no_communication": 6,
}

log = logging.getLogger("rod_pump_detector")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Config:
    def __init__(self, path):
        self.path, self.mtime, self.data = path, None, json.loads(json.dumps(DEFAULTS))

    def reload(self):
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return False
        if mtime == self.mtime:
            return False
        self.mtime = mtime
        try:
            with open(self.path) as f:
                new = json.load(f).get("rodPumpDetector", {})
        except (OSError, ValueError) as e:
            log.error("invalid appconfig, keeping the previous one: %s", e)
            return False
        data = json.loads(json.dumps(DEFAULTS))
        for k, v in new.items():
            if isinstance(v, dict) and isinstance(data.get(k), dict):
                data[k].update(v)
            else:
                data[k] = v
        self.data = data
        logging.getLogger().setLevel(data["debugLevel"].upper())
        log.info("appconfig loaded: rules=%s", data["rules"])
        return True

    def __getitem__(self, k):
        return self.data[k]


class Ewma:
    """Exponentially weighted mean and variance for an online z-score."""

    def __init__(self):
        self.mean, self.var, self.n = None, 0.0, 0

    def update(self, x, alpha):
        if self.mean is None:
            self.mean, self.n = x, 1
            return 0.0
        d = x - self.mean
        sd = math.sqrt(self.var) if self.var > 0 else 0.0
        z = d / sd if sd > 1e-6 else 0.0
        self.mean += alpha * d
        self.var = (1 - alpha) * (self.var + alpha * d * d)
        self.n += 1
        return z


class Detector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.ewma = {}
        self.candidate, self.repeats = "normal", 0
        self.state = "normal"
        self.last_data = time.time()

    def evaluate(self, d):
        """Return (state, score 0..1, cause) for one reading."""
        ref, r = self.cfg["reference"], self.cfg["rules"]
        load = d.get("max_load")
        fill = d.get("pump_fill_pct")
        flow = d.get("gross_flow")

        if load is not None and load < r["rodBreakLoadFactor"] * ref["max_load"]:
            return ("rod_break", 1.0,
                    f"max load {load:.1f} kN < {r['rodBreakLoadFactor']:.0%} of reference")
        if (fill is not None and flow is not None
                and fill < r["gasLockFillPct"]
                and flow < r["gasLockFlowFactor"] * ref["flow"]):
            return ("gas_lock", 0.9,
                    f"pump fill {fill:.0f}% and flow {flow:.1f} m3/d near zero")
        if fill is not None and fill < r["fluidPoundFillPct"]:
            return ("fluid_pound", 0.7,
                    f"pump fill {fill:.0f}% < {r['fluidPoundFillPct']}%")
        if (flow is not None and fill is not None
                and fill >= r["pumpWearMinFillPct"]
                and flow < (1 - r["pumpWearFlowDrop"]) * ref["flow"]):
            drop = 1 - flow / ref["flow"]
            return ("pump_wear", min(0.4 + drop, 0.9),
                    f"flow {flow:.1f} m3/d, {drop:.0%} below reference with normal fill")

        # Statistics: EWMA z-score per variable. Only from normal or anomaly:
        # when a diagnosed fault clears, the well returns to normal.
        if self.state not in ("normal", "anomaly"):
            return ("normal", 0.0, "")
        e = self.cfg["statistics"]
        worst = (0.0, None)
        for v in e["variables"]:
            if v not in d:
                continue
            z = self.ewma.setdefault(v, Ewma()).update(d[v], e["alpha"])
            if self.ewma[v].n > e["warmupSamples"] and abs(z) > abs(worst[0]):
                worst = (z, v)
        if abs(worst[0]) > e["zMax"]:
            return ("anomaly", min(abs(worst[0]) / (2 * e["zMax"]), 1.0),
                    f"{worst[1]} out of its usual range (z={worst[0]:.1f})")
        return ("normal", 0.0, "")

    def confirm(self, state):
        """Require N consecutive readings to change state (avoids flicker)."""
        if state == self.state:
            self.candidate, self.repeats = state, 0
            return False
        if state == self.candidate:
            self.repeats += 1
        else:
            self.candidate, self.repeats = state, 1
        needed = int(self.cfg["persistence"])
        if state == "anomaly":
            needed *= 3     # statistics need more confirmation than rules
        if self.repeats >= needed:
            self.state = state
            return True
        return False


def message(cfg, device, data):
    i = cfg["isa95"]
    return {
        "deviceDisplayName": device,
        "timestamp": now_iso(),
        "isa95": f'{i["enterprise"]}/{i["site"]}/{i["area"]}/{i["line"]}/{device}',
        "error": False,
        "errorDescription": "",
        "data": data,
    }


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config(APPCONFIG)
    cfg.reload()
    det = Detector(cfg)
    lock = threading.Lock()
    last = {"score": 0.0, "cause": ""}

    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                      client_id=os.environ.get("MQTT_CLIENT_ID", "rod_pump_detector"))
    user = os.environ.get("MQTT_USER")
    if user:
        cli.username_pw_set(user, os.environ.get("MQTT_PASSWORD"))
    cli.reconnect_delay_set(1, 30)

    def publish(state, score, cause, changed):
        data = {"state": state, "code": STATES[state],
                "score": round(score, 3), "cause": cause}
        m = message(cfg, cfg["statusDevice"], data)
        cli.publish(m["isa95"], json.dumps(m))
        if changed:
            log.warning("STATE CHANGE -> %s (%s)", state, cause or "no cause")
            a = message(cfg, cfg["alarmDevice"], dict(data, active=state != "normal"))
            cli.publish(a["isa95"], json.dumps(a), qos=1)

    def on_connect(client, userdata, flags, rc, props=None):
        log.info("MQTT connected (rc=%s); subscribed to %s", rc, cfg["telemetryTopic"])
        client.subscribe(cfg["telemetryTopic"])

    def on_message(client, userdata, msg):
        try:
            m = json.loads(msg.payload)
        except ValueError:
            log.error("non-JSON message on %s", msg.topic)
            return
        with lock:
            det.last_data = time.time()
            if m.get("error"):
                state, score, cause = ("no_communication", 1.0,
                                       m.get("errorDescription") or "read error")
            else:
                d = {k: v for k, v in (m.get("data") or {}).items()
                     if isinstance(v, (int, float)) and not isinstance(v, bool)}
                state, score, cause = det.evaluate(d)
            changed = det.confirm(state)
            if det.state == state:
                last.update(score=score, cause=cause)
            publish(det.state, last["score"], last["cause"], changed)

    cli.on_connect = on_connect
    cli.on_message = on_message
    cli.connect_async(cfg["mqttHost"], int(cfg["mqttPort"]))
    cli.loop_start()

    current_topic = cfg["telemetryTopic"]
    while True:
        time.sleep(1)
        if cfg.reload() and cfg["telemetryTopic"] != current_topic:
            cli.unsubscribe(current_topic)
            current_topic = cfg["telemetryTopic"]
            cli.subscribe(current_topic)
            log.info("subscribed to new topic %s", current_topic)
        with lock:
            no_data = time.time() - det.last_data
            if no_data > float(cfg["noDataTimeoutS"]) and det.state != "no_communication":
                det.state = det.candidate = "no_communication"
                last.update(score=1.0, cause=f"no telemetry for {no_data:.0f} s")
                publish(det.state, 1.0, last["cause"], True)


if __name__ == "__main__":
    main()
