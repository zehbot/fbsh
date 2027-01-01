# InfluxDB im Namespace fbsh

Die Datenbank `hase10` laeuft seit dem 01.01.2027 als eigener Workload im
Namespace `fbsh`. Vorher stand sie im Namespace `default` und ist dort bei
einem Node-Aussetzer ausgefallen (Bericht:
`private/2027-01-01-ausfall-und-restore-report.md`).

## Bausteine

| Objekt | Datei | Bemerkung |
|---|---|---|
| PVC `influxdb-data` (30 Gi, longhorn, RWO) | `k8s/influxdb.yaml` | `/var/lib/influxdb2` |
| Deployment `influxdb` (1 Replica, Recreate) | `k8s/influxdb.yaml` | `influxdb:2.8` |
| Service `influxdb` (LoadBalancer) | `k8s/influxdb.yaml` | `loadBalancerIP: <influx-vip>`, Port 8086 |
| Job `influxdb-restore` (einmalig) | `k8s/influxdb-restore.yaml` | Snapshot einspielen |
| Deployment/Service `influxdb01-rescue` | `k8s/influxdb01-rescue.yaml` | temporaer, `default` - Alt-Volume pruefen |

Die Adresse ist absichtlich dieselbe wie vorher (`<influx-vip>:8086`): alles,
was `INFLUX_URL` heisst (Collector `fbsh-env`, Watcher, `mqtt2influx`,
Wetter-Script, Backup-Job), zeigt unveraendert dorthin.

## Konfiguration

Bewusst **keine** `DOCKER_INFLUXDB_INIT_*`-Variablen: die Instanz startet leer,
sonst traegt sie eine eigene Org und `influx restore --full` kann nicht
greifen. Erst der Restore-Job richtet sie ein und ersetzt die KV durch den
Snapshot.

Nach dem Restore gilt:

- Org `hase10` (ID `64a2b23ca781de24`), Buckets `hase10bucket01` ... `05`
  (01 Verbrauch, 02 FRITZ-Sensoren, 03/04 Altbestand, 05 Wetter)
- **alle Tokens aus dem Snapshot** - der Writes-Token in `fbsh-env` und der
  Operator-Token in `influxdb-backup` funktionieren weiter
- Benutzer `bauer` (UI-Login mit dem Passwort von vor dem Ausfall)

| Secret | Schluessel | Rolle |
|---|---|---|
| `fbsh-env` | `INFLUX_URL`, `INFLUX_ORG`, `INFLUX_TOKEN`, `INFLUX_BUCKET*` | Schreiben/Lesen (Collector, `mqtt2influx`, Watcher) |
| `influxdb-backup` | `INFLUX_URL`, `INFLUX_TOKEN` | Operator-Token: Snapshots, `influx org/user/bucket`, Restore |

## Erststart (neue Instanz aus dem Snapshot)

1. `kubectl -n fbsh apply -f k8s/influxdb.yaml`
   (vorher im `default`: Deployment und Service der alten Instanz loeschen -
   der Service haelt sonst die VIP)
2. `kubectl -n fbsh apply -f k8s/influxdb-restore.yaml`
   Der Job wartet auf `/health`, prueft `sha256sum -c` auf
   `influx-backup-a`, richtet die leere Instanz mit einem Wegwerf-Token ein
   und faehrt `influx restore <archiv>/data --full`. Danach listet er Buckets
   und Orgs mit dem Token aus `influxdb-backup`.
3. `kubectl -n fbsh logs job/influxdb-restore -f` - die Zeilen
   `Restoring TSM snapshot for shard N` laufen nicht der Reihe nach; fertig
   ist der Lauf, wenn die Bucket-Liste erscheint.

Der Job bricht ab, wenn die Instanz schon eingerichtet ist (`/api/v2/setup`
meldet nicht mehr `allowed:true`) - Schutz vor einem zweiten, blinden Restore.

Details, Fallstricke und Sizing: **[howto_influx-bkup.md](howto_influx-bkup.md)**,
Abschnitt 7 (Restore) und 11 (Umzug in `fbsh`).

## Pruefen

```bash
kubectl -n fbsh get pods -l app=influxdb        # 1/1 Running
kubectl -n fbsh logs deploy/influxdb --tail=20
curl -s http://<influx-vip>:8086/health         # {"status":"pass", ...}

# Punkte je Messreihe, letzte 15 Minuten (Token aus influxdb-backup):
kubectl -n fbsh run influxcli --rm -it --restart=Never --image=influxdb:2.8 \
  --env INFLUX_TOKEN="$(kubectl -n fbsh get secret influxdb-backup \
       -o jsonpath='{.data.INFLUX_TOKEN}' | base64 -d)" -- \
  influx query --host http://influxdb:8086 --org-id <org-id> --raw \
  'from(bucket:"hase10bucket01") |> range(start:-15m) |> group(columns:["_measurement"]) |> count()'
```

Typische Stolpersteine nach einem `--full`-Restore:

| Symptom | Ursache |
|---|---|
| `401 unauthorized` mit dem alten Token | Restore hat die Tokens ersetzt - der Token muss aus demselben Snapshot kommen |
| `organization name "..." not found` | CLI nimmt Org aus `influx setup` von vorher; `--org-id` benutzen |
| `bucket not found` | `--full` stellt die Originalnamen her, keine Testnamen |
| Setup-Check schlaegt fehl | `/api/v2/setup` liefert JSON mit Leerraum (`"allowed": true`) - vor dem Vergleich normalisieren |

## Tag-2

- **Upgrade:** Image-Tag in `k8s/influxdb.yaml` anheben, `kubectl apply -f`,
  Rollout beobachten; Rollback = alter Tag + `apply`. Vorher einen Snapshot
  ziehen (`kubectl -n fbsh create job --from=cronjob/influxdb-backup ...`).
- **Backup:** CronJob `influxdb-backup` (03:00) schreibt `influxdb-<TS>.tar.gz`
  + `.sha256` nach `influx-backup-a` und `-b`; `sftp-sender` (03:30) laedt
  die Archive zusaetzlich auf den SFTP-Host. Ein Snapshot ist so viel wert wie
  der letzte erfolgreiche Lauf - die Probe dafuer ist ein Klick in
  `kubectl -n fbsh get jobs | grep influxdb-backup` oder ein manueller Lauf.
- **Aufraeumen:** `influx-backup-*` niemals loeschen, solange die Instanz
  nicht nachweislich laeuft; alte PVCs aus dem `default` erst nach einer
  Wartezeit entfernen.
