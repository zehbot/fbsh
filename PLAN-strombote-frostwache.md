# Plan: Strombote und Frostwache von mailclaw nach fbsh (k3s)

Stand: 2026-12-13. **Nur Plan — nichts umgesetzt.**
Entschieden: Die Dienste greifen **direkt** auf die InfluxDB zu (Variante A).

## 1. Ziel

Beide Dienste laufen heute als systemd-Units auf cbot15 (192.168.181.15) und
sollen als k3s-Workloads in den Namespace `fbsh`.

Nicht-Ziel: die Fachlogik aendern. Die Algorithmen (112 bzw. 26 Tests) bleiben
unangetastet.

## 2. Ist-Zustand

| Unit auf cbot15 | Typ | Takt | Dauerhaft |
|---|---|---|---|
| `strombote.service` | Loop | `POLL_SECONDS=60` | `/var/lib/strombote/{state.json,labels.csv}` |
| `labels.service` + `labels.timer` | oneshot | stuendlich | schreibt `labels.csv` |
| `frostwache.service` | Loop | `POLL_SECONDS=300` | `/var/lib/frostwache/state.json` |

Abhaengigkeiten: InfluxDB (heute ueber die WAF auf dem Pi, mTLS),
SMTP `smtp.ionos.de`, IMAP `imap.ionos.de` (nur `labels.py`).

## 3. Entscheidung: direkter Influx-Zugriff

**Warum nicht ueber die WAF:** Die WAF bindet nur auf
`192.168.181.13:443` und `127.0.0.1:443`. Der Cluster steht in
`192.168.179.0/24`, und die Netze sind dicht — gemessen:

```
cbot15 (181.15) -> 192.168.179.91   NICHT erreichbar
cbot15 (181.15) -> 192.168.179.67   NICHT erreichbar
```

Der Pi ist heute die Bruecke, weil Apache als Proxy arbeitet und in beiden
Netzen ein Bein hat — nicht durch Routing (`ip_forward=0` bleibt Vorgabe).

Die gewaehlte Variante umgeht das Problem, statt es zu verlegen: die Pods
stehen im Heimnetz und die InfluxDB auch.

**Preis, bewusst akzeptiert:** Die WAF faellt fuer diese beiden Dienste aus dem
Datenpfad. ModSecurity und die CN-Pruefung greifen nicht mehr. Kompensation:
ein eigener, auf `bucket01` **lesend** beschraenkter Token, nur als Secret im
Cluster, kein Schreibrecht.

## 4. Code-Aenderung

Eine Stelle, beide Dienste: `flux_query()` in `strombote.py`. Frostwache
nutzt sie ueber `import strombote as sb` mit, es gibt also keinen zweiten
Aufrufpfad.

Heute fest verdrahtet:

```python
conn = http.client.HTTPSConnection(cfg.waf_host, cfg.waf_port, ...)
conn.request("POST", "/influx/api/v2/query?orgID=" + cfg.org, body=body, ...)
```

Neu: zwei Transporte, umschaltbar per Konfiguration. Der WAF-Weg bleibt
erhalten, damit cbot15 bis zum Cutover unveraendert weiterlaeuft und beide
Wege testbar sind.

| Konfiguration | Transport |
|---|---|
| `INFLUX_URL` gesetzt | `HTTPConnection` auf Host/Port der URL, Pfad `/api/v2/query`, Header `Authorization: Token <INFLUX_TOKEN>` |
| `INFLUX_URL` leer | wie bisher: HTTPS + mTLS gegen die WAF |

Betroffene Dateien:

- `deploy/strombote/strombote.py` — `Config` um `influx_url`/`influx_token`
  erweitern, `flux_query()` verzweigt
- `deploy/strombote/env.example`, `deploy/frostwache/env.example` — beide
  Varianten dokumentieren
- Tests: ein Fall mit `INFLUX_URL` gegen einen lokalen `http.server` im Thread
  (stdlib, kein Mock-Framework) prueft Pfad und Authorization-Header; ein
  Fall ohne `INFLUX_URL` prueft, dass weiterhin der WAF-Pfad gebaut wird

## 5. Der Token

`INFLUX_TOKEN` muss **nur lesen** duerfen, beschraenkt auf `bucket01`.

Vor dem Anlegen pruefen, was der heutige WAF-Token darf: die WAF setzt ihn
serverseitig und laesst nur `POST /api/v2/query` durch — moeglich, dass er
ohnehin nur lesend gescopet ist. Dann kann er weiterverwendet werden.

Sonst neu anlegen (auf 192.168.179.67):

```bash
influx auth create --org <orgID> --read-bucket <bucket-id01> \
  --description "strombote/frostwache read"
```

Ablage als Secret `influx-ro` im Namespace `fbsh`, Feld `INFLUX_TOKEN`.
Kein Klartext im ConfigMap, kein Token in Manifesten.

## 6. Zielbild

```
Namespace fbsh
├── Deployment strombote          1 Replica, Recreate, Loop
│     └── PVC strombote-state    1Gi, Longhorn RWO  (state.json, labels.csv)
├── CronJob strombote-labels      stuendlich, oneshot, gleiches PVC
├── Deployment frostwache        1 Replica, Recreate, Loop
│     └── PVC frostwache-state   1Gi, Longhorn RWO  (state.json)
├── Secret strombote-smtp        SMTP_HOST/PORT/USER/PASSWORD/FROM
├── Secret strombote-labels-imap IMAP_HOST/PORT/USER/PASSWORD
├── Secret influx-ro             INFLUX_TOKEN (nur lesen, bucket01)
└── ConfigMap strombote-config / frostwache-config
                                 INFLUX_URL, Schwellen, MAIL_TO, POLL
```

Zwei getrennte PVCs: die Dienste haben nichts miteinander zu tun.
`labels.csv` sind Nutzerdaten (Eich-Etiketten) — das einzige, was beim Umzug
wirklich zaehlt. RWO genuegt, weil pro PVC nur ein Pod schreibt.

## 7. Was gebaut werden muss

1. **Zwei Images**, multi-arch (`linux/arm64` + `linux/amd64`). Die Knoten
   sind Raspberry Pi 5 — ein amd64-only Image scheitert wie beim Collector.
   - `python:3.12-slim`, nur stdlib, `USER 10001`
   - `PYTHONUNBUFFERED=1`, `TZ=Europe/Berlin` (sonst laeuft der Tagesbericht
     um 8 Uhr UTC)
2. **Manifeste** unter `fbsh/k8s/`: `strombote.yaml`, `frostwache.yaml`
3. **Doku** `fbsh/howto_strombote-frostwache.md` nach dem Muster von
   `howto_sftp-portal.md`, inklusive Rollback
4. **Tests im Build**: `python -m unittest`, damit ein kaputtes Image gar
   nicht erst entsteht

## 8. Migrationsschritte

Kein Schritt laesst beide Seiten gleichzeitig Mails schicken.

1. **Code-Aenderung**, Tests gruen, beide Transporte belegt.
2. **Images bauen und pushen**, lokal: `--once --dry-run` muss durchlaufen.
3. **Namespace-Objekte** anlegen: ConfigMaps, Secrets, PVCs.
4. **Trockenlauf im Cluster**: einmaliger Job mit `--once --dry-run` gegen das
   echte PVC. Beweist Netzweg (Influx/SMTP) und Rechte, ohne zu senden.
5. **Cutover Frostwache**: `systemctl stop frostwache`, `state.json` ins PVC,
   Deployment starten, `--once` gegen die echte Mail pruefen.
6. **Cutover Strombote**: `systemctl stop strombote`, `labels.timer`
   deaktivieren, `state.json` **und `labels.csv`** ins PVC, Deployment und
   CronJob starten.
7. **Beobachten**: eine Woche, Vergleich mit den alten Protokollen auf cbot15.

## 9. Rollback

Die Units bleiben installiert, nur gestoppt. Zurueck heisst: Deployment
stoppen, State aus dem PVC zurueckkopieren, Units starten. Weil der WAF-Weg im
Code erhalten bleibt, funktioniert cbot15 danach ohne Aenderung weiter.

Vor dem Cutover `/var/lib/strombote` und `/var/lib/frostwache` sichern — das
geht mit dem bestehenden SFTP-Backup.

## 10. Risiken

| Risiko | Wirkung | Gegenmittel |
|---|---|---|
| Doppelte Mails | alles zweimal im Postfach | Cutover nur mit gestoppter Unit |
| arm64 vergessen | `exec format error` | Multi-Arch-Build |
| Zeitzone | Tagesbericht 8 Uhr UTC statt Ortszeit | `TZ=Europe/Berlin` |
| Token zu weit | Schreibzugriff auf die DB | eigener Read-Token, nur `bucket01` |
| Ohne WAF | keine Filterung vor der DB | Token bleibt der einzige Schluessel; Netz bleibt im Heimnetz |
| `labels.csv` verloren | Eich-Etiketten weg | kopieren + Backup vorher |
| Kein Health-Endpunkt | Pod laeuft, Prozess haengt | Liveness per `pgrep`, oder `--once`-Job als Waechter |

## 11. Offene Fragen

1. **Token**: bestehenden WAF-Token weiterverwenden (Rechte pruefen) oder
   neuen Read-Token anlegen?
2. **Registry**: Docker Hub `inkassodeppen/...` oder Import in die Knoten?
3. **Cutover-Fenster**: wann? Beide Dienste verschicken Alarme.
4. **SMTP**: ein gemeinsames Secret fuer beide Dienste oder zwei?
