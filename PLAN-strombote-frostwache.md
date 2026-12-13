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

### A — Direkt gegen InfluxDB

`http://192.168.179.67:8086` mit einem Read-Token auf `bucket01`.
Genau so arbeitet der fbsh-Collector schon, das Secret existiert also
bereits im Namespace.

- Vorteil: keine Netzwerkfrage, keine Zertifikatsverteilung, weniger Teile
- Nachteil: umgeht die WAF. Der Token liegt als Secret im Cluster und ist
  nur lesend auf `bucket01` gescopet — akzeptabel, wenn man das bewusst
  entscheidet.
- Aufwand: **Code-Aenderung noetig.** `flux_query()` in `strombote.py`
  postet fest auf `/influx/api/v2/query` ueber mTLS und kennt weder
  `INFLUX_URL` noch `INFLUX_TOKEN`. Rund 15 Zeilen plus Tests, in beiden
  Diensten (frostwache importiert dieselbe Funktion).

### B — WAF auf dem Heimnetz mitveroeffentlichen (Empfehlung)

Ein zweiter `VirtualHost 192.168.179.5:443` mit derselben mTLS-Konfiguration.

- Vorteil: WAF bleibt im Datenpfad, ModSecurity weiter aktiv
- Nachteil: die WAF bekommt eine zweite Angriffsflaeche, und `.179.5` ist
  die wlan-Adresse — die ist heute schon instabil (siehe unten)
- Aufwand: **keine Code-Aenderung.** Ein zweiter Vhost auf dem Pi, Kopie
  von `010-waf.conf` mit `192.168.179.5:443` statt `192.168.181.13:443`.
  Die drei Zertifikatsdateien werden als Secret in den Pod gemountet.

### C — Routing zwischen den Netzen freischalten

`ip_forward=1` plus Route.

- Faellt aus: widerspricht der bestehenden Haertungsvorgabe.

**Empfehlung: B.** Sie kostet null Zeilen Code und laesst den Datenpfad
genau so, wie er heute laeuft — der Umzug soll nichts aendern, was man nicht
aendern muss. A bleibt der spaetere Weg, wenn die WAF ohnehin aus dem
Datenpfad soll; dann aber als eigenes Vorhaben mit Tests.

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

1. **Influx-Zugriff**: B (WAF-Vhost auf `.179.5`, empfohlen) oder A (direkt
   mit Token, Code-Aenderung)? Ohne diese Antwort ist der Rest nur Geruest.
2. **Registry**: weiter `inkassodeppen/...` auf Docker Hub, oder lokal in die
   Knoten importieren wie im `container_howto.md` beschrieben?
3. **Cutover-Fenster**: Wann? Beide Dienste verschicken Alarme; ein Fenster
   ohne Ueberwachung sollte kurz und angekuendigt sein.
4. **Frostwache-SMTP**: nutzt denselben Absender wie Strombote — teilen sich
   beide ein Secret oder zwei?
