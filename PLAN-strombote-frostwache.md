# Plan: Strombote und Frostwache von mailclaw nach fbsh (k3s)

Stand: 2026-12-13. **Nur Plan — nichts umgesetzt.**

## 1. Ziel

Beide Dienste laufen heute als systemd-Units auf cbot15 (192.168.181.15).
Sie sollen als k3s-Workloads im Cluster laufen (Namespace `fbsh`), weil dort
schon der Collector und die Backups liegen: ein Ort fuer Manifeste, ein
Deployment-Weg, ein Backup.

Nicht-Ziel: die Fachlogik aendern. Die Algorithmen (112 bzw. 26 Tests) bleiben
unangetastet, es geht nur um Verpackung und Betrieb.

## 2. Ist-Zustand

| Unit auf cbot15 | Typ | Takt | Dauerhaft |
|---|---|---|---|
| `strombote.service` | Loop | `POLL_SECONDS=60` | `/var/lib/strombote/{state.json,labels.csv}` |
| `labels.service` + `labels.timer` | oneshot | stuendlich | schreibt `labels.csv` |
| `frostwache.service` | Loop | `POLL_SECONDS=300` | `/var/lib/frostwache/state.json` |

Gemeinsame Abhaengigkeiten:

- **InfluxDB** ueber die WAF auf dem Pi (`WAF_HOST:443`, mTLS mit
  Client-Zertifikat, `/api/v2/query` auf `bucket01`)
- **SMTP** `smtp.ionos.de` (Konto `cbot15@hase10.de`)
- **IMAP** `imap.ionos.de` (nur `labels.py`)
- Konfiguration aus `/etc/<dienst>/env`, Zugangsdaten aus `smtp.env` /
  `labels.env`, Zertifikate aus `/etc/<dienst>/certs`

## 3. Der Knackpunkt: der Weg zur InfluxDB

Das ist die einzige Entscheidung, die den Aufbau wirklich bestimmt.

Die WAF bindet **nur** auf `192.168.181.13:443` und `127.0.0.1:443`
(geprueft mit `apache2ctl -S`). Der Cluster steht im Heimnetz
`192.168.179.0/24`. Zwischen beiden Netzen routet der Pi nicht —
`net.ipv4.ip_forward=0` ist ausdrueckliche Vorgabe. cbot15 kommt heute
zurecht, weil es im selben Netz wie die WAF steht.

Damit gibt es drei Wege:

### Der gemessene Befund

`cbot15` (192.168.181.15) erreicht weder den Cluster (192.168.179.91) noch
die InfluxDB (192.168.179.67) — beide Netze sind gegeneinander dicht. Der Pi
ist heute die Bruecke, weil Apache als Proxy arbeitet und auf beiden
Interfaces ein Bein hat, nicht weil geroutet wird.

Umgekehrt gilt dasselbe: ein Pod im Cluster (179) kommt **nicht** an die WAF
auf `192.168.181.13` (181). Die WAF bindet ausschliesslich auf `.181.13` und
`127.0.0.1` — fuer den Cluster ist sie nicht existent.

Daraus folgen genau drei Moeglichkeiten.

### B — WAF zusaetzlich auf 192.168.179.5 binden (Empfehlung)

Im bestehenden Vhost eine zweite Adresse:

```apache
<VirtualHost 192.168.181.13:443 192.168.179.5:443 127.0.0.1:443>
```

- Vorteil: **eine Zeile**, kein Code, keine neue Komponente. Dieselbe
  WAF-Instanz bedient dann beide Netze. ModSecurity, mTLS und die
  Token-Injektion bleiben unveraendert.
- Nachteil: die WAF haengt weiter am Pi — der bleibt SPOF fuer den Datenpfad.
- Voraussetzung: `SSLVerifyClient require` gilt auch dort; die Pods brauchen
  das Client-Zertifikat als Secret.

### C — WAF als eigener Workload in den k3s (Vorschlag aus der Diskussion)

Klingt verlockend, ist aber **kein reiner IP-Wechsel**:

1. Der Container muss den ganzen Vhost nachbilden: Serverzertifikat,
   Client-CA, `SSLVerifyClient require`, die CN-Pruefung auf `mailclaw`
   (per mod_rewrite, nicht per Require), Token-Injektion aus `apache-influx.conf`,
   die Routen `/influx/api/v2/query` (nur POST), `/influx/health` (nur GET)
   und `/fritz/` (nur lesende SOAP-Actions gegen 192.168.179.1:49000).
2. Die Client-Seite aendert tatsaechlich nur `WAF_HOST` — die Zertifikate
   bleiben gueltig, weil dieselbe CA weiterverwendet wird.
3. **Aber:** damit bricht `mailclaw` auf cbot15. Es steht im Gastnetz und
   kommt nicht an den Cluster. Die WAF muesste also mitwandern, oder mailclaw
   gleich mit — das ist ein eigenes Vorhaben, kein Nebeneffekt.
4. Der Pi bleibt SPOF fuer die Zertifikatserneuerung (certbot/DNS-01).

C lohnt sich, wenn ohnehin alles ins Heimnetz zieht. Fuer den Umzug von
Strombote und Frostwache ist es der falsche Hebel: er koppelt zwei Vorhaben.

### A — Direkt gegen InfluxDB

`http://192.168.179.67:8086` mit Read-Token.

- Aufwand: **Code-Aenderung.** `flux_query()` postet fest auf
  `/influx/api/v2/query` ueber mTLS und kennt weder `INFLUX_URL` noch
  `INFLUX_TOKEN`. Rund 15 Zeilen plus Tests, in beiden Diensten.
- Nachteil: die WAF faellt aus dem Datenpfad.

**Empfehlung: B.** Eine Zeile Apache gegen null Zeilen Code — und der
Datenpfad bleibt genau der, der heute schon funktioniert.

## 4. Zielbild

```
Namespace fbsh
├── Deployment strombote          1 Replica, Recreate, Loop
│     └── PVC strombote-state    1Gi, Longhorn RWO  (state.json, labels.csv)
├── CronJob strombote-labels      stuendlich, oneshot, gleiches PVC
├── Deployment frostwache        1 Replica, Recreate, Loop
│     └── PVC frostwache-state   1Gi, Longhorn RWO  (state.json)
├── Secret strombote-smtp        SMTP_HOST/PORT/USER/PASSWORD/FROM
├── Secret strombote-labels-imap IMAP_HOST/PORT/USER/PASSWORD
└── ConfigMap strombote-config / frostwache-config   Schwellen, MAIL_TO, POLL
```

Bewusst **zwei** PVCs: die Dienste haben nichts miteinander zu tun, und ein
gemeinsames Volume waere nur eine zusaetzliche Kopplung.

`labels.csv` ist Nutzerdaten (Eich-Etiketten) — das PVC ist damit das
einzige, was beim Umzug wirklich zaehlt.

## 5. Was gebaut werden muss

1. **Zwei Images**, multi-arch (`linux/arm64` + `linux/amd64`). Die Knoten
   sind Raspberry Pi 5, also arm64 — ein amd64-only Image scheitert wie schon
   beim fbsh-Collector.
   - `strombote`: `python:3.12-slim`, nur stdlib, `USER 10001`
   - `frostwache`: dasselbe Muster
   - Beide: `PYTHONUNBUFFERED=1`, `TZ=Europe/Berlin`
2. **Manifeste** unter `fbsh/k8s/`: `strombote.yaml`, `frostwache.yaml`
3. **Doku** `fbsh/howto_strombote-frostwache.md` nach dem Muster von
   `howto_sftp-portal.md`, inklusive Rollback.
4. **Tests im Build**: `python -m unittest` ueber beide Testdateien, damit ein
   kaputtes Image gar nicht erst entsteht.

## 6. Migrationsschritte

Jeder Schritt mit pruefbarem Ergebnis. Kein Schritt laesst beide Seiten
gleichzeitig Mails schicken — das waere der teuerste Fehler.

1. **Images bauen und pushen**, lokal amd64 testen:
   `docker run --rm <image> --once --dry-run` — muss ohne Fehler durchlaufen.
2. **Namespace-Objekte anlegen**: ConfigMaps, Secrets, PVCs. Noch keine
   Deployments.
3. **Trockenlauf im Cluster**: einmaliger Job mit `--once --dry-run` gegen das
   echte PVC. Beweist Netzweg (Influx/SMTP) und Rechte, ohne zu senden.
4. **Cutover Frostwache** (zuerst, weil einfacher):
   `systemctl stop frostwache`, `state.json` ins PVC kopieren,
   Deployment starten, Alarm-Test mit `--once` pruefen.
5. **Cutover Strombote**:
   `systemctl stop strombote`, `labels.service`/`labels.timer` deaktivieren,
   `state.json` **und `labels.csv`** ins PVC kopieren, Deployment + CronJob
   starten.
6. **Beobachten**: eine Woche parallel zu den alten Protokollen auf cbot15.

Das Kopieren der State-Dateien ist der heikle Moment: zwischen `stop` und dem
Start des Pods entstehen keine Daten, aber es darf auch nichts doppelt
geschrieben werden. `labels.csv` wird dabei am besten vorher gesichert.

## 7. Rollback

Die Units auf cbot15 bleiben installiert, nur gestoppt (`systemctl disable`
erst, wenn der Umzug eine Woche stabil war). Zurueck heisst dann:
Deployment stoppen, State aus dem PVC zurueckkopieren, Units starten.

Vor dem Cutover einmal `/var/lib/strombote` und `/var/lib/frostwache`
sichern — das geht mit dem bestehenden SFTP-Backup.

## 8. Risiken

| Risiko | Wirkung | Gegenmittel |
|---|---|---|
| Doppelte Mails | Nutzer bekommt alles zweimal | Cutover nur mit gestoppter Unit, nie parallel |
| arm64 vergessen | `exec format error` im Pod | Multi-Arch-Build wie bei fbsh |
| Zeitzone | Tagesbericht um 8 Uhr UTC statt Ortszeit | `TZ=Europe/Berlin` explizit setzen |
| Influx-Token | Leserecht auf `bucket01` | scoped Token, nur im Secret |
| `labels.csv` verloren | Eich-Etiketten weg | kopieren + Backup vor dem Cutover |
| Kein Health-Endpunkt | Pod laeuft, Prozess haengt | Liveness ueber `pgrep`, oder `--once` Job als Waechter |

## 9. Offene Fragen

1. **Influx-Zugriff**: B (eine Zeile im WAF-Vhost, empfohlen) — oder soll die
   WAF gleich in den Cluster und mailclaw mitwandern (C)? Bei C verschiebt
   sich der Aufwand um Wochen, nicht um Stunden.
2. **Registry**: weiter `inkassodeppen/...` auf Docker Hub, oder lokal in die
   Knoten importieren wie im `container_howto.md` beschrieben?
3. **Cutover-Fenster**: Wann? Beide Dienste verschicken Alarme; ein Fenster
   ohne Ueberwachung sollte kurz und angekuendigt sein.
4. **Frostwache-SMTP**: nutzt denselben Absender wie Strombote — teilen sich
   beide ein Secret oder zwei?
