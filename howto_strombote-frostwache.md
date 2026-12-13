# Strombote und Frostwache im k3s

Beide Dienste laufen als Workloads im Namespace `fbsh`. Sie holen ihre Daten
**direkt** aus der InfluxDB (Read-Token), nicht mehr ueber die WAF auf dem Pi.

## Warum direkt

Die WAF bindet nur auf `192.168.181.13` und `127.0.0.1`. Der Cluster steht in
`192.168.179.0/24`, und die Netze sind dicht — gemessen von cbot15 aus:

```
cbot15 (181.15) -> 192.168.179.91   nicht erreichbar
cbot15 (181.15) -> 192.168.179.67   nicht erreichbar
```

Der Pi ist heute die Bruecke, weil Apache als Proxy arbeitet. Fuer die Pods
waere das nur mit einer zweiten WAF-Adresse oder einem WAF-Container zu haben
— beides Aufwand ohne Gegenwert, denn die InfluxDB steht im selben Netz wie
der Cluster.

**Preis:** ModSecurity und die CN-Pruefung greifen fuer diese Dienste nicht
mehr. Kompensation ist der Token: lesend, nur `bucket01`, nur als Secret.

## Ein Image, drei Aufrufe

`Dockerfile.watcher` baut alle Module in ein Image (`watcher/`), weil
`frostwache.py` das `strombote.py` importiert und `labelctl.py` drei weitere
Module braucht. Drei Images waeren dreimal derselbe Code.

| Aufruf | Wofuer |
|---|---|
| `/app/strombote.py` | Verbrauchswaechter, Loop |
| `/app/frostwache.py` | Stillstandswache, Loop |
| `/app/labelctl.py` | Etiketten aus dem Postfach, oneshot |

Image: `inkassodeppen/watcher:0.1.0` (amd64 + arm64).

Bauen und veroeffentlichen:

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -f Dockerfile.watcher -t inkassodeppen/watcher:0.1.0 --push .
```

Ein amd64-only Image scheitert auf den Pi-Knoten mit `exec format error`.

## Objekte

```bash
kubectl -n fbsh apply -f k8s/strombote.yaml -f k8s/frostwache.yaml
```

Angelegt werden dabei: zwei PVCs, zwei Deployments, ein CronJob.
Die Zugangsdaten kommen **nicht** aus dem Manifest:

| Secret | Datei im Secret | Inhalt |
|---|---|---|
| `strombote-env` | `env` | Schwellen, MAIL_TO, `INFLUX_URL`, `INFLUX_TOKEN` |
| `strombote-smtp` | `smtp.env` | SMTP-Zugang |
| `strombote-labels` | `labels.env` | IMAP-Zugang |
| `frostwache-env` | `env` | dito fuer die Wache |
| `frostwache-smtp` | `smtp.env` | SMTP-Zugang |

Der Token darf nur lesen:

```bash
influx auth create --org <orgID> --read-bucket <bucket-id> \
  --description "strombote/frostwache read"
```

Die Dateien werden **live von cbot15** gelesen — ueber den Pi als Sprungbrett.
Der Pi braucht dafuer keine Zugangsdaten, er reicht nur die TCP-Verbindung
durch:

```bash
ssh -J root@192.168.179.5 root@192.168.181.15 hostname
```

`private/watcher-secrets.sh` macht genau das. Ist der Tunnel nicht da, faellt
es auf die Kopien unter `/root/migration/` auf dem Pi zurueck:

```
/root/migration/strombote-env          vorher /etc/strombote/env
/root/migration/strombote-smtp.env     vorher /etc/strombote/smtp.env
/root/migration/strombote-labels.env   vorher /etc/strombote/labels.env
/root/migration/frostwache-env         vorher /etc/frostwache/env
/root/migration/frostwache-smtp.env    vorher /etc/frostwache/smtp.env
```

Sie werden unveraendert uebernommen, ergaenzt um zwei Zeilen:

```
INFLUX_URL=http://192.168.179.67:8086
INFLUX_TOKEN=<read-token>
```

Ist `INFLUX_URL` leer, laeuft der Dienst weiter ueber die WAF — genau das ist
der Rueckweg waehrend der Migration.

## Cutover

Kein Schritt laesst beide Seiten gleichzeitig Mails schicken.

```bash
# 1. Trockenlauf, ohne zu senden
kubectl -n fbsh create job --from=cronjob/strombote-labels labels-probe

# 2. Frostwache umziehen
ssh root@192.168.181.15 'systemctl stop frostwache'
kubectl -n fbsh cp /var/lib/frostwache/state.json \
  fbsh/frostwache-XXXXX:/var/lib/frostwache/state.json   # oder per Pod kopieren
kubectl -n fbsh rollout status deploy/frostwache

# 3. Strombote umziehen
ssh root@192.168.181.15 'systemctl stop strombote; systemctl disable --now labels.timer'
kubectl -n fbsh rollout status deploy/strombote
```

Vorher sichern: `/var/lib/strombote/{state.json,labels.csv}` und
`/var/lib/frostwache/state.json`. `labels.csv` sind die Eich-Etiketten.

## Pruefen

```bash
kubectl -n fbsh get pods,pvc,cronjob
kubectl -n fbsh logs deploy/strombote --tail=20
kubectl -n fbsh logs deploy/frostwache --tail=20
```

Erwartet: keine Fehler, und im Log des Etiketten-Jobs die Anzahl gelesener
Nachrichten. Ein Alarm-Test laesst sich mit `--once` als einmaliger Job
fahren.

## Rollback

Die Units auf cbot15 bleiben installiert, nur gestoppt. Zurueck:

```bash
kubectl -n fbsh scale deploy/strombote --replicas=0
kubectl -n fbsh scale deploy/frostwache --replicas=0
ssh root@192.168.181.15 'systemctl start frostwache strombote; systemctl enable --now labels.timer'
```

Weil der WAF-Weg im Code erhalten blieb, funktioniert cbot15 ohne Aenderung
weiter.

## Eigenheiten

- **Zeitzone.** Die Pods laufen in UTC. `TZ=Europe/Berlin` ist im Manifest
  gesetzt, sonst kommt der Tagesbericht um 8 Uhr UTC.
- **`strombote-state` ist ReadWriteMany.** Deployment und CronJob greifen
  gleichzeitig zu; mit RWO scheitert der zweite Attach mit
  `Multi-Attach error`.
- **`frostwache-state` ist ReadWriteOnce.** Nur ein Pod.
- **Kein Health-Endpunkt.** Die Dienste sind Loops ohne HTTP. Ein haengender
  Prozess faellt nur durch fehlende Mails auf; der Tagesbericht ist der
  Waechter.
