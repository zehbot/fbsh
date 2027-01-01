# Mosquitto im Namespace fbsh

Broker fuer den Stromzaehler (Tasmota `stromHase10_396D30`). Seit dem
01.01.2027 im Namespace `fbsh`; vorher lief er als `mosquitto-deployment` im
Namespace `default` und wurde dort beim Ausfall auf 0 Replicas gesetzt.

Zustandslos: keine Persistence, keine PVCs. Was nicht abgeholt wird, ist weg -
fuer den Zaehler reicht das, weil er jede Sekunde neu publiziert und der
Abholer (`mqtt2influx`, siehe [howto_mqtt2influx.md](howto_mqtt2influx.md))
die Werte in die InfluxDB schreibt.

## Bausteine

`k8s/mosquitto.yaml` enthaelt

| Objekt | Bemerkung |
|---|---|
| ConfigMap `mosquitto-config` | `mosquitto.conf`: Listener 1883, Listener 9001 `protocol websockets`, `allow_anonymous false`, `password_file /mosquitto/config/pwfile`, `persistence false` |
| Deployment `mosquitto` | `eclipse-mosquitto:2`, 1 Replica, `Recreate`, uid 10001 (Image-Default) |
| Service `mosquitto` | LoadBalancer, `loadBalancerIP: <mqtt-vip>`, Ports 1883 und 9001 |

Das Passwort-File liegt als Secret `mosquitto-pwfile` (Key `pwfile`) im
Namespace; es ist dasselbe wie vorher (Kopie aus dem alten Secret
`mosquitto-pwfile-secret` im `default`).

## Inbetriebnahme

```bash
# einmalig: Passwort-Datei aus dem default herueberziehen
kubectl -n default get secret mosquitto-pwfile-secret \
  -o jsonpath='{.data.pwfile}' | base64 -d > /tmp/pwfile
kubectl -n fbsh create secret generic mosquitto-pwfile --from-file=pwfile=/tmp/pwfile
shred -u /tmp/pwfile

# alten Service (und das Deployment) im default entfernen - er haelt sonst die VIP
kubectl -n default delete service mosquitto-service
kubectl -n default delete deployment mosquitto-deployment

kubectl -n fbsh apply -f k8s/mosquitto.yaml
kubectl -n fbsh get pods -l app=mosquitto        # 1/1 Running
```

Kommt beim ersten Start `Error: Unable to open pwfile`, fehlt das Secret
oder der Key heisst anders als `pwfile`.

## Benutzer / Passwort

- Die `pwfile` enthaelt nur Hashes (`user:$7$101$...`, PBKDF2) - das Passwort
  laesst sich daraus **nicht** zuruecklesen.
- Passwort aendern: mit `mosquitto_passwd -b <datei> <user> '<neu>'` (z. B.
  `docker run --rm -v "$PWD":/w eclipse-mosquitto:2 mosquitto_passwd -b /w/pwfile ...`),
  dann Secret in `fbsh` neu anlegen und die Clients (Tasmota,
  `mqtt2influx`-`MQTT_PASSWORD`) auf das neue Passwort umstellen.
- `allow_anonymous false` - ohne Zugangsdaten kommt niemand hinein, auch
  nicht lokal.

## Pruefen

```bash
# Broker erreichbar? (aus dem Cluster)
nc -z <mqtt-vip> 1883 && echo offen

# Live-Mitschnitt (Topic-Filter des Zaehlers, User/Passwort aus mosquitto-pwfile
# bekannt):
kubectl -n fbsh exec -i deploy/mosquitto -- \
  mosquitto_sub -h 127.0.0.1 -u <user> -P <passwort> -t 'tele/+/SENSOR' -v -W 10

# Log: Verbindungen und Fehler
kubectl -n fbsh logs deploy/mosquitto --tail=50
```

Die Zeilen `New connection from <ip> ... disconnected: connection closed by
client` sind normal, wenn jemand nur einen TCP-Porttest macht oder
`mosquitto_sub -W` ablaeuft.

## Datenfluss

    Tasmota (stromHase10_396D30) --tele/+/SENSOR--> Mosquitto
                         Mosquitto --(mosquitto_sub)--> mqtt2influx --> InfluxDB hase10bucket01

Der Broker allein fuellt noch keine Datenbank: laeuft `mqtt2influx` nicht,
kommen zwar Nachrichten am Broker an, aber in der InfluxDB bleibt es still.

## Betrieb

- Neustart: `kubectl -n fbsh rollout restart deploy/mosquitto`
- Konfigurationsaenderung: ConfigMap anpassen, `kubectl apply -f`, Rollout
- Kein Backup noetig (zustandslos). Historie haengt an der InfluxDB
  ([howto_influxdb.md](howto_influxdb.md)).
- Der alte `mosquitto-deployment`/`mosquitto-service` im `default` ist
  obsolet (0 Replicas) und kann geloescht werden - ebenso ConfigMap
  `mosquitto-config` und das Secret `mosquitto-pwfile-secret` (nachdem die
  Kopie in `fbsh` steht).
