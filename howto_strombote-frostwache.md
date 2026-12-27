# Strombote, Frostwache, Lueftungswache und Muellwache im k3s

Stand: 27.12.2026 — Image `inkassodeppen/watcher:0.1.11`, Namespace `fbsh`.

Die Dienste laufen als Workloads im Cluster und holen ihre Daten **direkt**
aus der InfluxDB (Read-Token). Der Umzug von cbot15 ist abgeschlossen, die
alten systemd-Units sind gestoppt.

---

## 1. Was laeuft

| Objekt | Art | Zweck |
|---|---|---|
| `deploy/strombote` | Deployment, 1 Replica | Verbrauchswaechter, Poll alle 60 s |
| `cronjob/strombote-labels` | CronJob, `:17` stuendlich | Etiketten aus dem Postfach |
| `deploy/frostwache` | Deployment, 1 Replica | Stillstandswache Kuehl-/Gefrierteil |
| Container `lueftungswache` | Sidecar im Pod `frostwache` | Temperaturstuerze an den Thermostaten, Poll alle 5 min |
| `cronjob/muellwache` | CronJob, `0 18 * * *` Europe/Berlin | Müllabfuhr-Erinnerung (siehe `howto_muellwache.md`) |
| `pvc/strombote-state` | ReadWriteMany, 1 Gi | `state.json`, `labels.csv`, `sms/` (SMS-Konfig) |
| `pvc/frostwache-state` | ReadWriteOnce, 1 Gi | `state.json`, `lueftungswache-state.json` |

Ein **Image**, fuenf Aufrufe: `/app/strombote.py`, `/app/frostwache.py`,
`/app/lueftungswache.py`, `/app/muellwache.py`, `/app/labelctl.py`.
`frostwache.py`, `lueftungswache.py` und `muellwache.py` importieren
`strombote.py`, `notify.py` liefert den SMS-Versand (seven.io) fuer
Strombote, `labelctl.py` braucht drei weitere Module — fuenf Images waeren
fuenfmal derselbe Code.

**Lueftungswache als Sidecar:** `lueftungswache` laeuft als zweiter Container
im `frostwache`-Pod. Grund: das Service-Konto darf Deployments, Secrets und
PVCs nur lesen/patchen, nicht anlegen. Der Sidecar nutzt deshalb dieselbe
Environment (`frostwache-env`, `frostwache-smtp`) und dasselbe State-Volume
mit eigener Datei `lueftungswache-state.json`; den Temperatur-Bucket setzt
`INFLUX_BUCKET` in der Container-Env (die geteilte `frostwache-env` zeigt
sonst auf den Verbrauchs-Bucket). `kubectl logs` braucht `-c lueftungswache`.

Secrets: `strombote-env`, `strombote-smtp`, `strombote-labels`,
`frostwache-env`, `frostwache-smtp` (SMS-Konfig liegt im PVC, siehe unten).
Angelegt von
`private/watcher-secrets.sh`, das die Dateien live von cbot15 holt
(`ssh -J root@192.168.179.5 root@192.168.181.15`).

`strombote-state` ist **ReadWriteMany**, weil Deployment und CronJob
gleichzeitig zugreifen. Mit RWO haengt Longhorn das Volume an einen Knoten;
landet der zweite Pod woanders, scheitert der Attach.

---

## 2. Aufbau

```
Pod strombote / frostwache
  |  HTTP + Token  (kein mTLS, keine WAF)
  v
192.168.179.67:8086   InfluxDB, Bucket hase10bucket01/02

  |  SMTP
  v
smtp.ionos.de:465
```

**Warum direkt und nicht ueber die WAF:** Die WAF bindet nur auf
`192.168.181.13`; der Cluster steht in `192.168.179.0/24`, und die Netze sind
dicht (gemessen von cbot15 aus: weder `.91` noch `.67` erreichbar). Der Pi
ist heute die Bruecke, weil Apache proxyt. Fuer die Pods waere das nur mit
einer zweiten WAF-Adresse oder einem WAF-Container zu haben — beides Aufwand
ohne Gegenwert, denn die InfluxDB steht im selben Netz wie der Cluster.

**Preis:** ModSecurity und die CN-Pruefung greifen fuer diese Dienste nicht
mehr. Kompensation ist der Token: lesend, nur `hase10bucket01`, nur als
Secret.

**Zeitzone** ist im Manifest auf `Europe/Berlin` gesetzt — sonst kommt der
Tagesbericht um 8 Uhr UTC.

---

## 3. Betrieb

```bash
kubectl -n fbsh get pods -l 'app in (strombote,frostwache)' -o wide
kubectl -n fbsh logs deploy/strombote --tail=50
kubectl -n fbsh logs deploy/frostwache --tail=50
kubectl -n fbsh logs deploy/frostwache -c lueftungswache --tail=50
kubectl -n fbsh exec deploy/strombote -- cat /var/lib/strombote/state.json
kubectl -n fbsh get cronjob muellwache
kubectl -n fbsh logs deploy/strombote --tail=50   # MAIL ... / SMS ...
```

**Achtung beim Lesen des Logs:** Strombote schreibt nur bei Ereignissen
(`MAIL …`, `keine Daten…`, `Datenlage unklar…`). Ein leeres Log heisst
„laeuft, nichts passiert" — nicht „kaputt".

Zustand im PVC:

| Datei | Inhalt |
|---|---|
| `state.json` | Zustandsautomat (IDLE/WASH/DRYER/BOTH), Puffer, Laufbeginn |
| `labels.csv` | Eich-Etiketten aus dem Postfach — **Nutzerdaten** |
| `sms/` | seven.io-Konfig fuer Strombote (`SMS_GATEWAY_URL`, `SMS_GATEWAY_API_KEY`, `SMS_GATEWAY_TARGET_NUMBERS`), 600 — **Klartext-Geheimnis** |

Neustart / Stilllegen:

```bash
kubectl -n fbsh rollout restart deploy/strombote deploy/frostwache
kubectl -n fbsh scale deploy/strombote --replicas=0     # bewusst aus
kubectl -n fbsh scale deploy/strombote --replicas=1     # wieder an
```

**Replicas stehen im Manifest auf 1.** Waerend des Cutovers standen sie auf 0
(damit nichts doppelt sendet), und ein spaeteres `apply` setzte den Dienst
prompt wieder auf 0. Wer stilllegen will, nimmt `scale`, nicht das Manifest.

Image aktualisieren:

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -f Dockerfile.watcher -t inkassodeppen/watcher:<version> --push .
# Manifest anpassen, dann:
kubectl apply -f k8s/strombote.yaml -f k8s/frostwache.yaml
```

Die Knoten sind Raspberry Pi 5, also **arm64** — ein amd64-only Image
scheitert mit `exec format error`.

---

## 4. Diagnose

```bash
sh watcher-diag.sh
```

Sammelt Pod-, Deployment- und Job-Status, Logs beider Dienste, den Zustand im
PVC, die env-Schluessel (ohne Werte) und testet die Wege zu SMTP und InfluxDB.
Legt alles unter `/root/diag/latest.txt` auf dem Pi ab. Nur lesende Befehle,
keine Geheimnisse. `--local` laesst die Ablage weg.

### Stolpersteine, die schon zugeschlagen haben

| Bild | Ursache | Abhilfe |
|---|---|---|
| Kein Log, keine Mail, `samples` hat immer nur 1 Eintrag | `run_gap` war fest 8 min, Collector schrieb damals alle 10 → jeder Messpunkt galt als neuer Lauf | `RUN_GAP_MIN` (Standard 20) |
| `0/0` Replicas nach `apply` | Manifest stand auf `replicas: 0` | Manifest auf 1, siehe oben |
| Laufbeginn in der Mail ist Stunden alt | `state.json` mit altem `start` uebernommen | `state.json` vor dem Neustart loeschen |
| Laufzeit 39 h in der Endmail | einzelner Ausschlag ueber Schwelle, dann Leerlauf - `start` blieb liegen (behoben 0.1.2) | Update auf 0.1.2 |
| Startmail mit alter Startzeit ("Startzeit: 12:10") | `BOTH -> IDLE` raeumte `start` und Puffer nicht auf; der naechste Ausschlag erbte den alten Lauf (behoben 0.1.3) | Update auf 0.1.3, `state.json` pruefen (`start` muss `null` sein) |
| Verbrauch zu niedrig (z. B. 0.29 statt 1.15 kWh) | `_account` rechnete mit 300 s pro Messpunkt, der Collector schrieb damals (13.–24.12.) alle 10 min; ausserdem fehlten die Proben bis zum erkannten Laufbeginn (inkl. erstem Heizstoss) (behoben 0.1.4) | Update auf 0.1.4 |
| Pods ewig `ContainerCreating` | Job-Template zeigt noch auf ein geloeschtes Volume | Live-Objekt pruefen, Jobs neu erzeugen |
| `exec format error` | amd64-Image auf arm64-Knoten | Multi-Arch-Build |
| `SMS aus: Konfiguration fehlt in /var/lib/strombote/sms` | drei Dateien in `/var/lib/strombote/sms/` fehlen/unvollstaendig | `SMS_GATEWAY_URL`, `SMS_GATEWAY_API_KEY`, `SMS_GATEWAY_TARGET_NUMBERS` anlegen (Modus 600) |
| `ModuleNotFoundError: No module named 'notify'` | Pod lief beim Rollout noch mit altem Image | Image 0.1.10+ / Rollout abwarten |
| `FEHLER: THERMOSTATS ist leer` | Image ohne Default-Liste und keine `THERMOSTATS` in der Env | `THERMOSTATS` in der Container-Env setzen (kommagetrennt) |

`private/watcher-enable.sh` macht die Reihenfolge nach einem Update:
Image pruefen, hochskalieren, `state.json` entfernen, neu starten.

---

## 5. Was der Automat erkennt

Aus einem Jahr Messdaten abgeleitet (`STRATEGIE.md`):

- **Trockner** — Dauerlaeufer ab `BASE_W=400` (`~700 W`, konstant)
- **Waschmaschine** — Heizstoss ab `BURST_W=1800` (`~2200 W`), dazwischen `~100 W`

Der Automat urteilt fruehestens nach **zwei** Messpunkten ueber der Schwelle.
Bei 5-Minuten-Takt heisst das: Startmail 5–10 Minuten nach dem Einschalten,
Fertig-Mail 20 Minuten nachdem die Leistung unter `END_W=70` gefallen ist.

Beispiel 14.12.2026: Waschmaschine 09:30–11:30 (2221 W Stoss), Trockner
21:10–… — die Waschmaschine blieb unerkannt (Fehlerbild oben), der Trockner
lief nach dem Fix durch.

---

### Lueftungswache

Meldet per Mail, wenn die Temperatur an einem Thermostat **um mehr als
`DROP_C=3,0 °C` innerhalb von `WINDOW_MIN=15` Minuten** faellt **oder**
**um mehr als `SLOW_DROP_C=5,0 °C` innerhalb von `SLOW_WINDOW_MIN=60`
Minuten** (zwei Regeln: schneller Sturz plus langsam offen stehendes Fenster).
Gelesen wird der
Temperatur-Bucket (Feld `temp`), Poll alle `POLL_SECONDS=300` (3 Zyklen =
15 min). Bezugspunkt ist der hoechste Wert im Fenster vor dem juengsten
Messpunkt, nicht vor „jetzt" — der Collector schreibt alle 5 Minuten,
sonst wuerde ein Sturz je nach Abfragetakt mal erkannt und mal uebersehen.
Die Thermostatliste steht als `DEFAULT_THERMOSTATS` in
`watcher/lueftungswache.py` und laesst sich per `THERMOSTATS` ueberschreiben.
Pro Sturz gibt es eine Mail; zurueckgesetzt wird erst bei 1 °C Huellkurve
(`DROP_C - 1,0`). Veraltete Daten (`STALE_AFTER_MIN=25`) oder fehlende Daten
alarmieren nicht. Beispiel 27.12.2026: Schlafzimmer 18,5 °C (10:00) →
13,0 °C (11:00) → 10,0 °C (11:45) — im 15-Min-Fenster max. 2,5 °C, aber
> 5 °C in 60 Minuten, also `ALERT` ueber die Slow-Regel.

### SMS-Benachrichtigung (Strombote)

Zusaetzlich zur Mail schickt Strombote bei jeder Waschmaschinen-/Trockner-Meldung
eine kurze SMS ueber seven.io (`gateway.seven.io/api/sms`) an die **zweite**
Nummer aus `SMS_GATEWAY_TARGET_NUMBERS` (`SMS_TARGET_POSITION=2` im Manifest).
Die SMS-Konfiguration liegt im State-PVC unter `/var/lib/strombote/sms/`
(`SMS_GATEWAY_URL`, `SMS_GATEWAY_API_KEY`, `SMS_GATEWAY_TARGET_NUMBERS`);
das Service-Konto kann das Secret `fbsh-env` nicht patchen, deshalb PVC.
Absender ist `Strombote` (max. 11 Zeichen); der Text wird auf 160 Zeichen
ASCII gekuerzt (`notify.sms_text`). SMS-Fehler werden nur geloggt, die Mail
bleibt der fuehrende Kanal. Modul: `watcher/notify.py` (im Image, importiert
von `strombote.py`).

Die drei Dateien in `/var/lib/strombote/sms/` sind Modus 600 (Verzeichnis 700)
und entsprechen den Werten aus `private/secrets-fbsh-2026-12-24.yaml`
(`SMS_GATEWAY_*`). Zum Aendern z. B.:

```bash
kubectl -n fbsh exec -i deploy/strombote -- sh -c 'cat > /var/lib/strombote/sms/SMS_GATEWAY_API_KEY' <<<'neuer-key'
```

Pruefen, ob Strombote die Konfiguration liest:

```bash
kubectl -n fbsh exec deploy/strombote -- python3 -c "import sys; sys.path.insert(0,'/app'); import notify; print(notify.load_config('/var/lib/strombote/sms',2))"
```

Im Log erscheint je Ereignis `SMS <Betreff> gesendet` bzw.
`SMS fehlgeschlagen (<Betreff>): <Ursache>`. Der Versand kostet 0,075 €/SMS
(seven.io, Stand 24.12.2026); Sender-/Zielnummern stehen in
`SMS_GATEWAY_TARGET_NUMBERS` (2. Eintrag = Ziel, `SMS_TARGET_POSITION=2`).
Fuer Muellwache/Frostwache/Lueftungswache ist noch kein SMS-Versand
eingerichtet (nur E-Mail).

## 6. Cutover (geschichtlich)

Der Umzug ist gelaufen; die Anleitung bleibt fuer den Fall, dass er wiederholt
werden muss.

1. Tunnel pruefen — `ssh -J root@192.168.179.5 root@192.168.181.15 hostname`
2. Secrets anlegen — `sh private/watcher-secrets.sh`
3. Konfiguration gegenlesen — `INFLUX_URL` und `INFLUX_TOKEN` im Secret
4. Manifeste anwenden
5. Cutover — `sh private/watcher-cutover.sh go` (sichert Zustand, stoppt die
   Units, skaliert hoch, kopiert `state.json` und `labels.csv`, startet neu)
6. Verifizieren — Logs, CronJob
7. Aufraeumen — Units deaktivieren, `/root/migration/` shreddern
8. Rueckweg — Deployments auf 0, Units auf cbot15 starten

### Regeln, die in welcher Reihenfolge gelten

| Regel | Warum |
|---|---|
| Secrets **vor** den Manifesten | Sonst `CreateContainerConfigError` |
| Tunnel **vor** den Secrets | Konfiguration wird live von cbot15 gelesen |
| Stoppen **vor** dem Start der Pods | Sonst senden beide Seiten |
| Zustand kopieren **nach** dem Stopp | Sonst schreibt cbot15 weiter |
| `labels.csv` mitnehmen | Eich-Etiketten, sonst weg |

---

## 7. Rollback

Die Units auf cbot15 bleiben installiert, nur gestoppt. Zurueck:

```bash
kubectl -n fbsh scale deploy/strombote --replicas=0
kubectl -n fbsh scale deploy/frostwache --replicas=0
ssh -J root@192.168.179.5 root@192.168.181.15 \
  'systemctl start frostwache strombote; systemctl enable --now labels.timer'
```

Weil der WAF-Weg im Code erhalten blieb, funktioniert cbot15 ohne Aenderung
weiter. Die Zustandsdateien liegen gesichert unter `/tmp/watcher-cutover/`.
