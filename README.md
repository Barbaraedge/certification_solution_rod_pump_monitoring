# Barbara Certified Solution Builder: Rod Pump Well Monitoring, lab files

Files for the lab of the Barbara certification course **Rod Pump Well Monitoring**.
In the lab you deploy an edge analytics solution for one oil well with a rod
pump: data acquisition over Modbus, fault detection on the node, storage and a
Grafana dashboard, and you inject each pump fault to read the diagnosis.

## Contents

| Folder | What it holds |
|---|---|
| `rod-pump-simulator/` | The Rod Pump Simulator Docker application (`docker-compose.yml`, `imageSource/`, its App Config) |
| `rod-pump-detector/` | The Rod Pump Detector Docker application and its App Config |
| `app-configs/` | App Configs of the Modbus Connector, the MQTT-Influxdb Ingester, Grafana (with the well dashboard) and Ping |

The ZIP archives to upload to the App Library are attached to each
[release](https://github.com/Barbaraedge/certification_solution_rod_pump_monitoring/releases).
To build one yourself, zip `docker-compose.yml` and `imageSource/` of an
application folder.

## Architecture

```
Rod Pump Simulator (Modbus TCP :5020)
      | registers
Modbus Connector --acme/pad01/well01/rodpump/telemetry--> MQTT Broker (mqttbbr:8883)
Rod Pump Simulator --.../dynocard--------------------------^   |
Rod Pump Detector <--telemetry-- ; --status / alarm--> MQTT Broker
MQTT-Influxdb Ingester --> Influxdb (bucket pad01) --> Grafana (:13000)
Ping --> MQTT Broker
```

Default credentials of the Marketplace applications: user `bbruser`, password
`bbrpassword`.

## License

Apache-2.0, see `LICENSE`.
