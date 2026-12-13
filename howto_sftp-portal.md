# Backup-Portal im k3s

Ein Web-Portal fuer den SFTP-Backup-Server: Verzeichnisse browsen, Dateien
suchen und herunterladen. Erreichbar im Heimnetz unter
`https://sftp-backup.hase10.de`.

## Warum nicht `sftp_backup`

Der Name mit Unterstrich ist technisch nicht verwendbar:

- Hostnamen nach RFC 1123 erlauben nur `a-z`, `0-9` und `-`.
- Let's Encrypt stellt fuer Namen mit `_` kein Zertifikat aus.
- TLS-SNI (RFC 6066) kann solche Namen nicht uebertragen.

Deshalb heisst das Portal **`sftp-backup.hase10.de`**. Das vorhandene
Wildcard-Zertifikat `*.hase10.de` deckt den Namen ohne Zusatzaufwand ab.

## Aufbau

```
Browser
  |  HTTPS, Basic Auth (Wildcard *.hase10.de)
  v
Apache auf dem Pi (192.168.179.5:443)     Vhost 030, Terminierung TLS
  |  HTTP, balancer ueber vier k3s-Knoten
  v
NodePort 30080  ->  Pod sftp-portal
                      dufs 0.47  (UI, Suche, Download, Basic Auth)  :8080
                        |
                        v  liest readOnly
                      PVC sftp-portal-data  <--  CronJob sftp-sync (*/5)
                                                    |
                                                    | SFTP
                                                    v
                                          Backup-Server (Port 22)
```

Der Cluster kommt an die Dateien **nur ueber SFTP**. Auf dem Backup-Server
gibt es kein NFS (Port 2049 und 111 sind zu). Der CronJob spiegelt deshalb
den Inhalt per `rclone` in ein PersistentVolume, `dufs` liest von dort.

Ausgeschlossen werden `/.ssh/**` (nie oeffentlich), `/.ash_history` und
`/lost+found/**`.

### Warum dufs und nicht filebrowser

filebrowser war die naheliegende Wahl (schickes UI, Suche), ist aber seit
2026-09-01 **archiviert** und bekommt keine Sicherheitsfixes mehr; in der
aktuellen Version greift ausserdem `--noauth` nicht mehr. `dufs` ist
aktiv gepflegt, ein einzelnes statisches Binary, kann Suche
(`--allow-search`), Basic Auth (`DUFS_AUTH`) und ist standardmaessig
read-only.

Das offizielle `rclone/rclone`-Image ist scratch-basiert — es gibt **kein
`/bin/sh`** darin. Deshalb kein Shell-Loop im Container, sondern ein
CronJob, der `rclone sync` direkt aufruft.

## Installation

Alles in `k8s/sftp-portal.yaml`. Die echten Werte stehen bewusst nicht im
Manifest, sondern werden einmalig angelegt:

```bash
kubectl create namespace sftp-portal --dry-run=client -o yaml | kubectl apply -f -

ssh-keyscan -t ed25519,rsa <sftp-host> > /tmp/known_hosts

kubectl -n sftp-portal create configmap sftp-portal-known-hosts \\
  --from-file=known_hosts=/tmp/known_hosts \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n sftp-portal create configmap sftp-portal-settings \\
  --from-literal=SFTP_HOST=<sftp-host> \\
  --from-literal=SFTP_USER=<sftp-user> \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n sftp-portal create secret generic sftp-portal-key \\
  --from-file=id_rsa=$HOME/.ssh/<key> \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n sftp-portal create secret generic sftp-portal-auth \\
  --from-literal=DUFS_AUTH='<user>:<passwort>@/' \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl apply -f k8s/sftp-portal.yaml
```

Der erste Sync laesst sich sofort ausloesen, statt auf den naechsten
5-Minuten-Takt zu warten:

```bash
kubectl -n sftp-portal create job --from=cronjob/sftp-sync sftp-sync-initial
kubectl -n sftp-portal logs -f job/sftp-sync-initial
```

## Pruefen

```bash
kubectl -n sftp-portal get pods,cronjob,pvc
kubectl -n sftp-portal logs job/sftp-sync-initial --tail=20
kubectl -n sftp-portal exec deploy/sftp-portal -- ls /data | head
kubectl -n sftp-portal get svc sftp-portal
```

Erwartet: PVC `Bound`, Pod `Running`, im Log `Transferred` und
`Errors: 0`, in `/data` die Archive, der Service zeigt `30080:3xxxx/TCP`.

Danach im Heimnetz:

```bash
curl -u <user>:<passwort> -o /dev/null -w "%{http_code}\\n" https://sftp-backup.hase10.de/
```

| Code | Bedeutung |
|---|---|
| `200` | Kette steht |
| `401` | Passwort falsch (Apache oder dufs) |
| `503` | NodePort nicht erreichbar — Service fehlt oder klipper-lb laeuft nicht |

## Apache auf dem Pi

`/etc/apache2/sites-available/030-sftp-backup.conf`, aktiviert mit
`a2ensite 030-sftp-backup`. Nutzt das Wildcard-Zertifikat aus
`/etc/letsencrypt/live/hase10-wildcard/` und verteilt per
`mod_proxy_balancer` auf alle vier Knoten, damit der Neustart eines Knotens
das Portal nicht mitnimmt.

Zwei Passwortschichten mit demselben Benutzer: Apache prueft gegen
`/etc/apache2/sftp-portal.htpasswd`, dufs gegen `DUFS_AUTH`. Der Browser
fragt dadurch nur einmal, weil der `Authorization`-Header durchgereicht
wird — und der NodePort ist auch ohne Apache nicht offen.

## DNS

`sftp-backup.hase10.de  A  192.168.179.5` — die WLAN-Adresse des Pi, wie bei
`cam_videos.hase10.de`. Im Heimnetz aufloesbar; von aussen zeigt der Name
auf eine private Adresse und ist nicht erreichbar.

## Betrieb

| Was | Wo |
|---|---|
| Sync-Takt | `schedule` im CronJob `sftp-sync` |
| Ausschluesse | `args` des CronJob |
| Speicher | PVC `sftp-portal-data`, 3Gi, Default-StorageClass (local-path) |
| Sync-Log | `kubectl -n sftp-portal logs job/<jobname>` |
| Portal-Log | `kubectl -n sftp-portal logs deploy/sftp-portal` |

## Grenzen

- **Die Suche findet Dateinamen, keinen Inhalt.** Die Archive sind
  komprimierte Binaerdateien; Volltextsuche waere nur nach dem Entpacken
  moeglich.
- **Das Portal ist lesend.** Kein Upload, kein Loeschen — ein Fehlklick
  kostet nie ein Backup.
- **Das PVC ist eine Kopie, kein Backup.** Wer das Portal loescht, loescht
  keine Daten, nur den Spiegel im Cluster.
- **Der Sync laeuft alle 5 Minuten**, ein gerade hochgeladenes Archiv ist
  also bis zu 5 Minuten unsichtbar.
