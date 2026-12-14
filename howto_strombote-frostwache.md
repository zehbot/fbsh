# Strombote und Frostwache im k3s — Runbook

Diese Anleitung wird **von oben nach unten** ausgeführt. Jeder Schritt nennt
den Befehl und was danach zu sehen sein muss. Schritt 5 ist der Punkt, an dem
die Dienste den Besitzer wechseln — bis dahin aendert sich am laufenden
Betrieb nichts.

Ort der Ausfuehrung: dein Rechner im Heimnetz, im fbsh-Repo.
Voraussetzung: `kubectl` zeigt auf den Cluster, und der Tunnel zum Gastnetz
steht (Schritt 1).

---

## Schritt 1 — Tunnel pruefen

cbot15 steht im Gastnetz und ist nur ueber den Pi erreichbar. Der Pi reicht
die Verbindung durch und braucht selbst keine Zugangsdaten.

```bash
ssh -J root@192.168.179.5 root@192.168.181.15 hostname
```

**Erwartet:** `cbot15`.

Kommt `Permission denied`, fehlt dein Schluessel auf cbot15 — dann hier
abbrechen, ohne Tunnel geht weder Secrets noch Cutover.

---

## Schritt 2 — Secrets anlegen

```bash
sh private/watcher-secrets.sh
```

Das Skript liest die `env`-Dateien live von cbot15, ergaenzt `INFLUX_URL` und
`INFLUX_TOKEN` und legt fuenf Secrets an.

**Erwartet:**

```
Token gelesen: 87 Zeichen
Quelle: cbot15 live, ueber den Pi getunnelt
strombote-env
strombote-labels
strombote-smtp
frostwache-env
frostwache-smtp
```

Steht dort `nutze /root/migration auf dem Pi`, hat der Tunnel nicht geklappt —
die Kopien sind aktuell, aber pruefe Schritt 1.

**Noch nichts gestartet.** Secrets allein tun nichts.

---

## Schritt 3 — Konfiguration gegenlesen

Einmal hinschauen, bevor etwas laeuft:

```bash
kubectl -n fbsh get secret strombote-env -o jsonpath='{.data.env}' \
  | base64 -d | grep -E 'INFLUX_URL|INFLUX_TOKEN|MAIL_TO'
```

**Erwartet:** `INFLUX_URL=http://192.168.179.67:8086`, ein Token mit ~87
Zeichen und deine Empfaengerliste.

Fehlt `INFLUX_URL`, wuerde der Dienst weiter ueber die WAF laufen — das
funktioniert aus dem Cluster nicht.

---

## Schritt 4 — Manifeste anwenden

```bash
kubectl apply -f k8s/strombote.yaml -f k8s/frostwache.yaml
kubectl -n fbsh get pvc,pods
```

Die Deployments stehen auf **1 Replica** und starten sofort — \u00fcberfluessig
geworden ist der Schutz nicht: cbot15 ist seit dem Cutover gestoppt, es kann
also nichts doppelt senden.

**Erwartet:** PVCs `Bound`, beide Pods `Running`.

> Beim Cutover selbst stand hier 0: solange cbot15 noch lief, hätte ein
> Start doppelte Meldungen erzeugt. Wer die Dienste spaeter bewusst stilllegen
> will, setzt `--replicas=0`, nicht das Manifest.

## Schritt 5 — Cutover

Der eigentliche Umzug. Das Skript arbeitet in dieser Reihenfolge: Zustand
sichern → Units auf cbot15 stoppen → Manifeste anwenden → hochskalieren →
Zustand in die PVCs kopieren → neu ausrollen.

```bash
sh private/watcher-cutover.sh        # zeigt nur, was passieren wuerde
sh private/watcher-cutover.sh go     # macht es
```

**Erwartet im Verlauf:**

```
== 1. Verbindung pruefen    cbot15
== 2. Zustand sichern       labels.csv, state.json (Groessen > 0)
== 3. Dienste stoppen       inactive
== 4. Manifeste anwenden   persistentvolumeclaim/... deployment/...
== 5. Hochskalieren        successfully rolled out
== 6. Zustand kopieren     ...
== 7. Neu starten          successfully rolled out
== 8. Stand                beide Pods Running
```

Ab hier sendet nur noch der Cluster.

---

## Schritt 6 — Verifizieren

```bash
kubectl -n fbsh logs deploy/strombote --tail=20
kubectl -n fbsh logs deploy/frostwache --tail=20
kubectl -n fbsh get cronjob strombote-labels
```

**Erwartet:** keine Fehler, keine `HTTP 401`, kein `Connection refused`.
Frostwache meldet beim Start den Zustand beider Geraete.

Bei Fehlern: Schritt 8 (Rueckweg) — nicht lange debuggen, waehrend die
Ueberwachung steht.

---

## Schritt 7 — Aufraeumen (nach ein paar Tagen)

Erst wenn der Betrieb stabil ist:

```bash
ssh -J root@192.168.179.5 root@192.168.181.15 \
  'systemctl disable frostwache strombote; systemctl status frostwache strombote | head -4'
ssh root@192.168.179.5 'shred -u /root/migration/* 2>/dev/null; ls /root/migration'
```

Die `env`-Dateien auf dem Pi enthalten SMTP- und IMAP-Zugangsdaten im
Klartext — nach dem Umzug braucht sie niemand mehr.

---

## Schritt 8 — Rueckweg

Wenn etwas klemmt:

```bash
kubectl -n fbsh scale deploy/strombote --replicas=0
kubectl -n fbsh scale deploy/frostwache --replicas=0
ssh -J root@192.168.179.5 root@192.168.181.15 \
  'systemctl start frostwache strombote; systemctl enable --now labels.timer'
```

Der Code auf cbot15 ist unveraendert und laeuft weiter ueber die WAF — der
WAF-Weg blieb absichtlich im Code. Die Zustandsdateien liegen gesichert unter
`/tmp/watcher-cutover/`.

---

## Diagnose

Wenn etwas nicht stimmt (keine Mail, Pod unruhig, CronJob still):

```bash
sh watcher-diag.sh
```

Sammelt Pod-, Deployment- und Job-Status, Logs beider Dienste, den Zustand im
PVC, die env-Schluessel (ohne Werte) und testet die Wege zu SMTP und InfluxDB.
Schreibt alles nach `/root/diag/latest.txt` auf dem Pi, von wo es abgeholt
werden kann. Nur lesende Befehle; `--local` laesst die Ablage weg.

## Was in welcher Reihenfolge gelten muss

| Regel | Warum |
|---|---|
| Secrets **vor** den Manifesten | Sonst haengen die Pods in `CreateContainerConfigError` |
| Tunnel **vor** den Secrets | Die Konfiguration wird live von cbot15 gelesen |
| Stoppen **vor** dem Start der Pods | Sonst senden beide Seiten |
| Zustand kopieren **nach** dem Stopp | Sonst schreibt cbot15 weiter und die Kopie ist alt |
| `labels.csv` mitnehmen | Das sind die Eich-Etiketten, sonst weg |

## Aufbau (zum Verstaendnis, nicht zum Abarbeiten)

**Ein Image, drei Aufrufe.** `frostwache.py` importiert `strombote.py`, und
`labelctl.py` braucht drei weitere Module. Drei Images waeren dreimal
derselbe Code, deshalb `inkassodeppen/watcher:0.1.0` (amd64 + arm64).

**Direkter Influx-Zugriff.** Die WAF bindet nur auf `192.168.181.13`; der
Cluster steht in `192.168.179.0/24` und die Netze sind dicht. Deshalb lesen
die Pods mit einem Read-Token direkt — die WAF bleibt fuer mailclaw im
Gastnetz unveraendert.

**`strombote-state` ist ReadWriteMany**, weil Deployment und CronJob
gleichzeitig zugreifen. `frostwache-state` ist RWO, dort schreibt ein Pod.

**Zeitzone** ist im Manifest auf `Europe/Berlin` gesetzt — sonst kommt der
Tagesbericht um 8 Uhr UTC.
