# MQTT -> InfluxDB: der Stromzaehler-Abholer

Der Zaehler (Tasmota mit IR-Lesekopf DWS7612) publiziert seine Messwerte per
MQTT. Ein kleiner Dienst holt sie ab und schreibt sie in die InfluxDB.

Der **alte** Abholer (`get-mqtt-data-wr-to-db-deployment-2`, Image
`c0n7z3r0/get_mqtt_data_wr_to_db:k3s-arm64`) lag im Namespace `default`, stand
seit dem Ausfall auf 0 Replicas und das Image ist auf Docker Hub nicht mehr
abrufbar. Deshalb neu geschrieben - gleiche Messreihen, gleiche Namen.

    Tasmota  --tele/.../SENSOR-->  Mosquitto (fbsh, 192.168.179.64:1883)
                                    |
                                    v
                              mqtt2influx (Deployment, fbsh)
                                    |
                                    v
                        InfluxDB hase10bucket01
                        POWER / Total_In / Total_Out, tag location=<geraet>

## Dateien

| Datei | Inhalt |
|---|---|
| `mqtt/mqtt2influx.py` | Programm: liest `mosquitto_sub`, wandelt JSON -> Line Protocol |
| `Dockerfile.mqtt` | Image `inkassodeppen/mqtt2influx` (python:3.12-slim + mosquitto-clients) |
| `k8s/mqtt2influx.yaml` | Deployment, Secret-Referenzen |
| `test_mqtt2influx.py` | Tests ohne Broker (`python3 test_mqtt2influx.py`) |

## Payload

```
tele/stromHase10_396D30/SENSOR {"Time":"2027-01-01T21:03:17","DWS7612":{"power":4291}}
```

jede Sekunde; alle paar Minuten zusaetzlich `Total_in` / `Total_out`
(z. B. `{"Time":"...","DWS7612":{"Total_in":20371.2,"Total_out":5211.1,"power":602}}`).

## Abbildung auf die InfluxDB

| Payload | Measurement | Tag | Field |
|---|---|---|---|
| `power` | `POWER` | `location=<geraet aus Topic>` | `value` |
| `Total_in` | `Total_In` | dito | `value` |
| `Total_out` | `Total_Out` | dito | `value` |
| andere Zahlen | Schluesselname | dito | `value` |

- Geraet = mittleres Topic-Segment (`tele/<geraet>/SENSOR`), hier
  `stromHase10_396D30` - identisch zum bisherigen `location`-Tag.
- Zeitstempel: `Time` aus dem Payload (Ortszeit Europe/Berlin -> UTC), sonst
  die aktuelle Zeit.
- `POWER` wird hoechstens einmal pro Minute geschrieben (`THROTTLE_S`), so wie
  der alte Abholer (1 Punkt/min POWER, alle 5 min Total_In/Total_Out). Alles
  andere wird sofort geschrieben.
- Nicht-numerische Felder und `Time` werden ignoriert.

## Konfiguration (Umgebung)

| Variable | Beispiel | Bedeutung |
|---|---|---|
| `MQTT_HOST` | `192.168.179.64` | Mosquitto (LoadBalancer-Adresse in fbsh) |
| `MQTT_PORT` | `1883` | |
| `MQTT_USER` | | aus Secret `mqtt2influx` |
| `MQTT_PASSWORD` | | aus Secret `mqtt2influx` |
| `MQTT_TOPIC` | `tele/+/SENSOR` | Subscribe-Filter |
| `INFLUX_URL` | `http://192.168.179.67:8086` | aus `fbsh-env` |
| `INFLUX_ORG` | `hase10` | aus `fbsh-env` |
| `INFLUX_BUCKET` | `hase10bucket01` | im Manifest aus `fbsh-env`/`INFLUX_BUCKET_CONSUMPTION` |
| `INFLUX_TOKEN` | | aus `fbsh-env` |

## Inbetriebnahme

```bash
kubectl -n fbsh create secret generic mqtt2influx \
  --from-literal=MQTT_USER='<user>' --from-literal=MQTT_PASSWORD='<passwort>'
kubectl -n fbsh apply -f k8s/mqtt2influx.yaml
kubectl -n fbsh logs deploy/mqtt2influx --tail=20 -f
```

Erwartet im Log: alle paar Minuten eine Zeile `geschrieben: Total_In,... | Total_Out,...`
(das ist der Herzschlag), keine `FEHLER`-Zeilen.

## Pruefen

```bash
# kommen Punkte an?
flux query 'from(bucket:"hase10bucket01") |> range(start:-15m)
  |> filter(fn:(r)=> r._measurement=="POWER") |> count()'

# was der Broker gerade liefert
kubectl -n fbsh exec -i deploy/mosquitto -- \
  mosquitto_sub -h 127.0.0.1 -u <user> -P <pw> -t 'tele/+/SENSOR' -v -W 10
```

## Tests

```bash
python3 test_mqtt2influx.py     # 18 Tests, kein Broker, keine InfluxDB
```
