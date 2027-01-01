# Grafana im Namespace fbsh

Darstellung der InfluxDB-Daten: ein Dashboard **Strom** und ein Dashboard
**Temperatur**, beide per Provisioning aus dem Repository geladen (nichts wird
in der UI geklickt).

## Bausteine (`k8s/grafana.yaml`)

| Objekt | Bemerkung |
|---|---|
| PVC `grafana-data` (5 Gi, longhorn, RWO) | Grafanas eigene DB (Sessions, UI-Zustand) |
| ConfigMap `grafana-datasources` | Datasource *InfluxDB* (Flux, `uid: influxdb`, Org `hase10`, URL `http://influxdb.fbsh.svc.cluster.local:8086`, Token aus `$INFLUX_TOKEN`) |
| ConfigMap `grafana-dashboards-provider` | laedt JSON-Dateien aus `/var/lib/grafana-dashboards` in Ordner `fbsh` |
| ConfigMap `grafana-dashboards` | `strom.json`, `temperatur.json` (Quelle: `grafana/` im Repo) |
| Deployment `grafana` | `grafana/grafana-oss:11.6.5-ubuntu`, uid 472, 1 Replica, Recreate (Tag **ohne** `-ubuntu` ist amd64-only - die Nodes sind aarch64) |
| Service `grafana` | ClusterIP, Port 3000 |
| Ingress `grafana` (`k8s/grafana-ingress.yaml`) | Host `grafana.hase10.de` -> `grafana:3000`, TLS `hase10-de-tls`, `ingressClassName: nginx` |

Der Token wird **nicht** im Manifest abgelegt: das Deployment setzt
`INFLUX_TOKEN` aus Secret `influxdb-backup` (Operator-Token, liest alle
Buckets), die Provisioning-Datei referenziert ihn als `$INFLUX_TOKEN`.

## Inbetriebnahme

```bash
# 1. Admin-Passwort (UI-Login admin / <passwort>)
kubectl -n fbsh create secret generic grafana-env \
  --from-literal=GF_SECURITY_ADMIN_PASSWORD='<passwort>'

# 2. anwenden
kubectl -n fbsh apply -f k8s/grafana.yaml
kubectl -n fbsh get pods -l app=grafana      # 1/1 Running
```

## Zugriff

Im Heimnetz: **https://grafana.hase10.de** (Login `admin` + Passwort aus
Secret `grafana-env`).

Der Weg dorthin: DNS `grafana.hase10.de` -> `192.168.179.60` (LoadBalancer des
`ingress-nginx`-Controllers im Namespace `ingress-nginx`) -> Ingress `grafana`
im Namespace `fbsh` -> Service `grafana:3000`.

Voraussetzungen im Namespace `fbsh`:

- Ingress `grafana` anwenden: `kubectl -n fbsh apply -f k8s/grafana-ingress.yaml`
- TLS-Secret `hase10-de-tls` mit dem Wildcard-Zertifikat `*.hase10.de`;
  Kopie des alten `nginx-tls-cert` aus dem `default`:

```bash
kubectl -n default get secret nginx-tls-cert -o json | python3 -c \
  "import json,sys; s=json.load(sys.stdin); s['metadata']={'name':'hase10-de-tls','namespace':'fbsh'}; print(json.dumps(s))" \
  | kubectl apply -f -
```

- die alte Ingress `grafana-ingress-tls` im `default` muss weg sein (sie zeigte
  auf `grafana-clusterip-service`, den es nicht mehr gibt - daher der 503).

Ohne Ingress (z. B. fuer Debugging):

```bash
kubectl -n fbsh port-forward svc/grafana 3000:3000     # http://localhost:3000
```

## Die Dashboards

| Dashboard | UID | Daten |
|---|---|---|
| Strom | `fbsh-strom` | `hase10bucket01`: `POWER` (Zaehler, W), `Total_In`/`Total_Out` (kWh), `consumption` je Steckdose |
| Temperatur | `fbsh-temperatur` | `hase10bucket02`: `temp` je Raum, `battery`; `hase10bucket05`: `weather.temp` / `windChill` |

Quelle der Dateien: `grafana/strom.json`, `grafana/temperatur.json`. Aenderungen
dort machen, dann `k8s/grafana.yaml` neu erzeugen (oder die ConfigMap direkt
patchen) und `kubectl -n fbsh rollout restart deploy/grafana`; das Provisioning
liest alle 30 s neu.

Jede Abfrage ist Flux in der Form

```flux
from(bucket:"hase10bucket01")
  |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
  |> filter(fn:(r)=> r._measurement == "POWER")
  |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
```

- `range(start: v.timeRangeStart, stop: v.timeRangeStop)` uebernimmt die
  Zeitauswahl der UI, `v.windowPeriod` die Aufloesung (Grafana setzt beides).
- Messwerte der FRITZ-Steckdosen liegen in `hase10bucket02` unter
  `_measurement = Geraetename`, Felder `temp`, `battery`, `present`, `power`,
  `energy_wh`, `volts`, `state`.
- Der Verbrauchs-Bucket `hase10bucket01` hat die Steckdosen unter demselben
  Namen, aber nur die Felder `consumption`, `state`, `present`.
- Der Stromzaehler: `POWER`, `Total_In`, `Total_Out` mit Tag
  `location=stromHase10_396D30`, Feld `value`.

## Pruefen / Stolpersteine

```bash
kubectl -n fbsh logs deploy/grafana --tail=50        # "Finished to provision dashboards"
kubectl -n fbsh exec -it deploy/grafana -- wget -qO- http://127.0.0.1:3000/api/health
```

| Symptom | Ursache |
|---|---|
| Dashboard leer, Panel "No data" | Datasource-Provisioning nicht geladen: Log auf `Failed to provision datasources` pruefen; `$INFLUX_TOKEN` leer, wenn Secret `influxdb-backup` fehlt |
| 401 der Datasource | Token aus einem anderen Snapshot (nach `influx restore --full` muss es der Token aus demselben Snapshot sein) |
| "`organization` not found" | Org in der Provisioning-YAML muss `hase10` sein (nicht der alte Wert aus `.env`) |
| Dashboards doppelt | `grafana-data` PVC geleert oder ueber die UI gespeichert - Provisioning ist die Quelle, `allowUiUpdates: false` |
