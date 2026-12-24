# Müllwache im k3s

Stand: 24.12.2026 — Image `inkassodeppen/watcher:0.1.10`, Namespace `fbsh`.

Erinnert per Mail an die Müllabfuhrtermine (RESO-Abfallkalender,
`reso-gmbh.abfallkalender.services`).

## Quelle

iCalendar-Export per POST auf `/php/Kalender-2-ICS.php` mit
`Ort`, `Ortsteil`, `Jahr`, `art=1`. Ort/Ortsteil stehen als Default in
`watcher/muellwache.py` und lassen sich per `MUELL_ORT` / `MUELL_OT`
überschreiben. Gelesen werden aktuelles und nächstes Jahr. Termine:
Biotonne, Gelber-Sack, Papiertonne, Restmüll und Sonderabfall (Abgabestelle
mit Uhrzeit und Adresse im Summary).

## Ablauf

CronJob `muellwache`, **täglich 18:00 Europe/Berlin** (`timeZone: Europe/Berlin`
im Manifest, k8s 1.30):

- **Sonntags:** Wochenübersicht für die kommende Woche (Mo–So); Termine am
  Montag mit `(morgen)` markiert, Sonderabfall mit Details. Wird auch
  verschickt, wenn nichts ansteht („Keine Abholung in dieser Woche.“).
- **Sonst:** Mail nur, wenn am nächsten Tag Termine sind
  (`Müllabfuhr morgen: …`). Sonderabfall ohne „bitte bis 06:00 bereitstellen“.
- Kein State, kein PVC: ein Lauf pro Tag, `concurrencyPolicy: Forbid`.
- Bei Quellfehler: Job endet mit Fehler (exit 1), sichtbar in
  `kubectl get jobs`.

## Konfiguration

| Was | Quelle |
|---|---|
| `MAIL_TO` | Secret `frostwache-env` (geteilt, read-only gemountet) |
| SMTP-Zugang | Secret `frostwache-smtp` |
| Ort/Ortsteil | Default in `muellwache.py`, Env `MUELL_ORT`/`MUELL_OT` |
| Kalender-URL | Konstante in `muellwache.py` |

Keine neuen Secrets nötig (das Service-Konto darf keine Secrets anlegen).

## Betrieb

```bash
kubectl -n fbsh get cronjob muellwache
kubectl -n fbsh create job --from=cronjob/muellwache muellwache-now
kubectl -n fbsh logs job/muellwache-now
kubectl -n fbsh delete job muellwache-now
```

Dry-Run ohne Mailversand (zeigt nur den Text):

```bash
# aus dem fbsh-Repo, mit Netzwerkzugriff:
T=$(mktemp -d); printf 'MAIL_TO=first@example.org\n' > $T/env
printf 'SMTP_FROM=first@example.org\n' > $T/smtp.env
python3 watcher/muellwache.py --config $T/env --smtp $T/smtp.env \\
  --dry-run --today 2027-01-12
```

## Stolpersteine

- Benachrichtigung ist nur E-Mail; SMS ist bisher nur bei Strombote eingerichtet
  (siehe `howto_strombote-frostwache.md`).

- Sonntag ist die Wochenmail da; es gibt am Sonntag `18:00` **keine**
  zusätzliche „morgen“-Mail. Der Montag-Termin steht mit `(morgen)` in der
  Wochenübersicht.
- Der Kalender kann für das Folgejahr noch leer sein; der Runner lädt es
  trotzdem und ignoriert einen Fehler beim Folgejahr, das laufende Jahr muss
  klappen.
- Ortsteil muss genau `Kortelshütte` (mit ü) sein; der Default steht im Code.
