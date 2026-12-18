"""Rod-pump well simulator for Barbara.

- Scalar variables: Modbus TCP server (holding registers, IEEE 754 float32,
  high word first). The Marketplace Connector Modbus reads them.
- Dynamometer card: MQTT, Barbara Standard Data Model with sub-devices (one
  sub-device per point), so that the Ingestor MQTT InfluxDB can store it.
- Active fault and the other parameters: appconfig.json, reloaded on change.
"""
import asyncio
import json
import logging
import os
import struct
from datetime import datetime, timezone

import paho.mqtt.client as mqtt
from pymodbus.datastore import (
    ModbusSequentialDataBlock,
    ModbusServerContext,
    ModbusSlaveContext,
)
from pymodbus.server import ModbusTcpServer

import physics

APPCONFIG = os.environ.get("APPCONFIG_PATH", "/appconfig/appconfig.json")

# Fixed register map: variable i -> holding register 2*i (float32)
VARIABLES = [
    "strokes_per_min", "max_load", "min_load", "pump_fill_pct",
    "motor_current", "gearbox_torque", "vfd_frequency",
    "tubing_pressure", "casing_pressure", "wellhead_temp",
    "gross_flow", "water_cut_pct", "power_kw",
]

DEFAULTS = {
    "fault": "normal",
    "strokesPerMin": 9.0,
    "modbusPort": 5020,
    "mqttHost": "mqttbbr",
    "mqttPort": 8883,
    "isa95": {"enterprise": "acme", "site": "pad01", "area": "well01", "line": "rodpump"},
    "cardDevice": "dynocard",
    "reference": {"max_load": 75.0, "min_load": 27.0, "flow": 20.0},
    "fluidPoundFill": 0.6,
    "wearMinutes": 5,
    "debugLevel": "info",
}

log = logging.getLogger("rod_pump_simulator")


class Config:
    """Read appconfig.json and reload it when it changes (mtime)."""

    def __init__(self, path):
        self.path = path
        self.mtime = None
        self.data = dict(DEFAULTS)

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
                new = json.load(f).get("rodPumpSimulator", {})
        except (OSError, ValueError) as e:
            log.error("invalid appconfig, keeping the previous one: %s", e)
            return False
        data = dict(DEFAULTS)
        data.update(new)
        if data["fault"] not in physics.FAULTS:
            log.error("invalid fault '%s' (%s); using 'normal'",
                      data["fault"], ", ".join(physics.FAULTS))
            data["fault"] = "normal"
        self.data = data
        logging.getLogger().setLevel(data["debugLevel"].upper())
        log.info("appconfig loaded: fault=%s strokesPerMin=%s",
                 data["fault"], data["strokesPerMin"])
        return True

    def __getitem__(self, k):
        return self.data[k]


def float_to_registers(value):
    hi, lo = struct.unpack(">HH", struct.pack(">f", float(value)))
    return [hi, lo]


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def card_message(cfg, positions, loads):
    i = cfg["isa95"]
    device = cfg["cardDevice"]
    return {
        "deviceDisplayName": device,
        "timestamp": now_iso(),
        "isa95": f'{i["enterprise"]}/{i["site"]}/{i["area"]}/{i["line"]}/{device}',
        "subDevices": True,
        "error": False,
        "errorDescription": "",
        "data": [
            {"deviceDisplayName": f"p{k:03d}",
             "data": {"position_m": round(p, 4), "load_kN": round(f, 3)},
             "error": False, "errorDescription": ""}
            for k, (p, f) in enumerate(zip(positions, loads))
        ],
    }


def connect_mqtt(cfg):
    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                      client_id=os.environ.get("MQTT_CLIENT_ID", "rod_pump_simulator"))
    user = os.environ.get("MQTT_USER")
    if user:
        cli.username_pw_set(user, os.environ.get("MQTT_PASSWORD"))
    cli.reconnect_delay_set(1, 30)
    cli.connect_async(cfg["mqttHost"], int(cfg["mqttPort"]))
    cli.loop_start()
    return cli


async def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config(APPCONFIG)
    cfg.reload()

    block = ModbusSequentialDataBlock(0, [0] * (2 * len(VARIABLES) + 2))
    slave = ModbusSlaveContext(hr=block, zero_mode=True)
    context = ModbusServerContext(slaves=slave, single=True)

    server = None
    server_task = None

    async def start_modbus():
        nonlocal server, server_task
        server = ModbusTcpServer(context, address=("0.0.0.0", int(cfg["modbusPort"])))
        server_task = asyncio.create_task(server.serve_forever())
        log.info("Modbus TCP server listening on :%s", cfg["modbusPort"])

    async def stop_modbus():
        nonlocal server, server_task
        if server:
            await server.shutdown()
            server, server_task = None, None
            log.warning("comms_loss: Modbus server stopped")

    await start_modbus()
    cli = connect_mqtt(cfg)
    mqtt_host = (cfg["mqttHost"], cfg["mqttPort"])

    wear_start = None
    stroke = 0
    while True:
        if cfg.reload() and (cfg["mqttHost"], cfg["mqttPort"]) != mqtt_host:
            cli.loop_stop()
            cli.disconnect()
            cli = connect_mqtt(cfg)
            mqtt_host = (cfg["mqttHost"], cfg["mqttPort"])

        fault = cfg["fault"]
        spm = float(cfg["strokesPerMin"])
        period = 60.0 / spm

        if fault == "comms_loss":
            await stop_modbus()
            await asyncio.sleep(1)
            continue
        if server is None:
            await start_modbus()

        # Progressive wear from the moment the fault is set
        if fault == "pump_wear":
            if wear_start is None:
                wear_start = asyncio.get_event_loop().time()
            minutes = (asyncio.get_event_loop().time() - wear_start) / 60
            wear = min(minutes / max(float(cfg["wearMinutes"]), 0.1), 1.0)
        else:
            wear_start = None
            wear = 0.0

        ref = cfg["reference"]
        fill = physics.fill_for(fault, cfg.data)
        positions, loads = physics.card(fault, ref, fill, wear)
        values = physics.scalars(fault, ref, fill, wear, spm, loads)

        regs = []
        for v in VARIABLES:
            regs += float_to_registers(values[v])
        context[0].setValues(3, 0, regs)

        stroke += 1
        if cli.is_connected():
            msg = card_message(cfg, positions, loads)
            cli.publish(msg["isa95"], json.dumps(msg))
        else:
            log.warning("MQTT not connected: card %d not published", stroke)
        log.debug("stroke %d fault=%s fill=%.2f flow=%.1f max_load=%.1f",
                  stroke, fault, fill, values["gross_flow"], values["max_load"])

        await asyncio.sleep(period)


if __name__ == "__main__":
    asyncio.run(main())
