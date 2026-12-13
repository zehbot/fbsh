# Backup-Portal im k3s

Ein Web-Portal fuer den SFTP-Backup-Server: Verzeichnisse browsen, Dateien
suchen und herunterladen. Laeuft als Pod im Heimnetz-Cluster, erreichbar
unter `https://sftp-backup.hase10.de`.

Kein Proxy davor, kein Umweg ueber den Pi — der Service terminiert TLS
selbst.

## Warum nicht `sftp_backup`

Der Name mit Unterstrich ist technisch nicht verwendbar:

- Hostnamen nach RFC 1123 erlauben nur `a-z`, `0-9` und `-`.
- Let's Encrypt stellt fuer Namen mit `_` kein Zertifikat aus.
- TLS-SNI (RFC 6066) kann solche Namen nicht uebertragen.

Deshalb **`sftp-backup.hase10.de`**. Das Wildcard-Zertifikat `*.hase10.de`
deckt den Namen ab.

## Aufbau

```
Browser
  |  HTTPS, Basic Auth
  v
192.168.179.9x:443                 ServiceLB bindet 443 auf jedem Knoten
  |
  v
Service sftp-portal (LoadBalancer)  ->  Pod sftp-portal / Namespace sftp
                                            dufs v0.47 (TLS, Suche, Auth)
                                              |
                                              v  readOnly
                                            PVC sftp-data
                                              ^
                                              |  rclone sync
                                            CronJob sftp-sync (*/5)
                                              |
                                              | SFTP
                                              v
                                    Backup-Server Port 22
```

Der Cluster kommt an die Dateien **nur ueber SFTP**: auf dem Backup-Server
gibt es kein NFS (Port 2049 und 111 sind zu). Der CronJob spiegelt den
Inhalt per `rclone` in ein PersistentVolume, `dufs` liest von dort.

Ausgeschlossen werden `/.ssh/**` (nie oeffentlich), `/.ash_history` und
`/lost+found/**`.

### Hostschluessel: gepinnt, nicht TOFU

`rclone` prueft eine Datei aus `--sftp-known-hosts-file` nicht zuverlaessig
(belegt mit 1.76.1 und 1.62.2) — mit gueltigem Inhalt meldet es `knownhosts: key mismatch`,
ohne die Option prueft es still gar nicht. Beides ist unbrauchbar.

Stattdessen wird der Schluessel **gepinnt**: `SFTP_HOST_KEY` enthaelt
`ssh-ed25519 <base64>`, rclone bekommt ihn als `host_keys`. Bei Abweichung
bricht die Verbindung mit einer klaren Meldung ab. Ein `known_hosts`-File
wird nicht mehr gebraucht.

### Warum dufs und nicht filebrowser

filebrowser war die naheliegende Wahl, ist aber seit 2026-09-01
**archiviert** (keine Sicherheitsfixes) und `--noauth` greift in der
aktuellen Version nicht mehr. `dufs` ist aktiv gepflegt, ein statisches
Binary, kann Suche (`--allow-search`), Basic Auth (`DUFS_AUTH`), TLS
(`--tls-cert`) und ist standardmaessig read-only.

### Warum LoadBalancer und nicht NodePort

Ein NodePort liegt im Bereich 30000–32767, die URL haette also immer einen
Port. `type: LoadBalancer` gibt dem Service eine feste Adresse aus dem
MetalLB-Pool; der Port **443** ist damit von jedem Knoten aus erreichbar — damit geht
`https://sftp-backup.hase10.de` ohne Portangabe, und ein Knotenausfall ist
kein Ausfall des Portals.

Das offizielle `rclone/rclone`-Image ist scratch-basiert — es gibt **kein
`/bin/sh`** darin. Deshalb kein Shell-Loop im Container, sondern ein
CronJob, der `rclone sync` direkt aufruft.

## Installation

Alles in `k8s/sftp-portal.yaml`. Die echten Werte stehen bewusst nicht im
Manifest, sondern werden einmalig angelegt. Der Namespace `sftp` existiert
bereits — dort laeuft der SFTP-Server — und wird nicht mit angelegt.

```bash
ssh-keyscan -t ed25519 <sftp-host> > /tmp/known_hosts
HOST_KEY=$(awk 'NR==1{print $2" "$3}' /tmp/known_hosts)

kubectl -n sftp create configmap sftp-portal-settings \\
  --from-literal=SFTP_HOST=<sftp-host> \\
  --from-literal=SFTP_USER=<sftp-user> \\
  --from-literal=SFTP_HOST_KEY="$HOST_KEY" \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n sftp create secret generic sftp-portal-key \\
  --from-file=id_rsa=$HOME/.ssh/<key> \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n sftp create secret generic sftp-portal-auth \\
  --from-literal=DUFS_AUTH='<user>:<passwort>@/' \\
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n sftp create secret tls sftp-portal-tls \\
  --cert=<fullchain.pem> --key=<privkey.pem>

kubectl apply -f k8s/sftp-portal.yaml
```

Der erste Sync laesst sich sofort ausloesen:

```bash
kubectl -n sftp create job --from=cronjob/sftp-sync sftp-sync-initial
kubectl -n sftp logs -f job/sftp-sync-initial
```

## Pruefen

```bash
kubectl -n sftp get pods,svc,cronjob,pvc
kubectl -n sftp logs job/sftp-sync-initial --tail=20
kubectl -n sftp exec deploy/sftp-portal -- ls /data | head
kubectl -n kube-system get pods | grep svclb     # ServiceLB muss laufen
```

Erwartet: PVC `Bound`, Pod `Running`, Service `TYPE LoadBalancer`, im Log
`Transferred` und `Errors: 0`.

Dann:

```bash
curl -u <user>:<passwort> -o /dev/null -w "%{http_code}\\n" https://sftp-backup.hase10.de/
```

| Code | Bedeutung |
|---|---|
| `200` | Kette steht |
| `401` | Passwort falsch (dufs) |
| `000` / Timeout | Port 443 nicht gebunden — ServiceLB pruefen |

## Zertifikat

Das Secret `sftp-portal-tls` enthaelt das Wildcard-Zertifikat, das der Pi
per DNS-01 bei Let's Encrypt holt. Der Pi ist damit **Zertifikatsquelle,
nicht Proxy im Datenpfad** — der HTTP-Verkehr laeuft nie ueber ihn.

Nach jeder Erneuerung (certbot auf dem Pi, ca. alle 90 Tage) muss das Secret
nachgezogen werden:

```bash
sh private/sftp-portal-tls.sh
```

Das Skript holt `fullchain.pem` und `privkey.pem` vom Pi, aktualisiert das
Secret und startet das Deployment neu. Ohne diesen Schritt laeuft das Portal
nach Ablauf des Zertifikats in eine Browser-Warnung.

Der Pi ist nicht immer ueber beide Adressen erreichbar (eth0
`192.168.181.13` faellt gelegentlich aus, wlan0 `192.168.179.5` lief weiter),
deshalb probiert das Skript beide. Ist keine erreichbar, wendet es die
vorbereitete Datei `private/sftp-portal-tls.yaml` an — die enthaelt den
privaten Schluessel und liegt darum unter `private/`.

## DNS

`sftp-backup.hase10.de  A  192.168.179.91` — der Knoten `rabbit91`. Der Cluster
hat genau drei Server (`rabbit91`/`92`/`93`, alle control-plane). Weil
ServiceLB auf **allen** Knoten Port 443 bindet, kann der Record jederzeit auf
`.92` oder `.93` zeigen.

**Nicht** `.90` verwenden: dort antwortet nur Port 6443, das ist eine API-VIP
und kein Knoten — ServiceLB bindet dort nichts.

Im Heimnetz aufloesbar; von aussen zeigt der Name auf eine private Adresse
und ist nicht erreichbar.

## Betrieb

| Was | Wo |
|---|---|
| Sync-Takt | `schedule` im CronJob `sftp-sync` |
| Ausschluesse | `args` des CronJob |
| Speicher | PVC `sftp-data`, 5Gi, StorageClass `longhorn`, **ReadWriteMany** |
| Sync-Log | `kubectl -n sftp logs job/<jobname>` |
| Portal-Log | `kubectl -n sftp logs deploy/sftp-portal` |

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
- **Das PVC braucht ReadWriteMany.** Zwei Pods nutzen es gleichzeitig
  (CronJob schreibt, Portal liest). Mit `ReadWriteOnce` haengt Longhorn das
  Volume an genau einen Knoten; landet der Sync-Job auf einem anderen,
  scheitert der Attach mit `Multi-Attach error` und es wird nie etwas
  kopiert. Longhorn bedient RWX ueber seinen share-manager (NFS).
  `accessModes` sind unveraenderlich — ein vorhandenes RWO-PVC muss geloescht
  und neu angelegt werden (das Volume ist nur der Spiegel).
- **Das Original-Volume wird nicht mitbenutzt.** `sftp-keybased-data-pvc`
  (128Gi, Longhorn) ist `ReadWriteOnce`, also nur von Pods auf **einem**
  Knoten nutzbar. Ein gemeinsames Mounten wuerde das Portal an den Knoten des
  SFTP-Pods ketten — wandert der Pod, haengt das Volume um und das Portal
  scheitert. Die Kopie ist der robustere Weg.
- **Nur Heimnetz.** Fuer Zugriff aus dem Gastnetz (192.168.181.0/24) muesste
  eine Route oder ein zweiter Weg dazukommen — bewusst noch nicht gebaut.
- **Kein HTTP auf Port 80.** Die URL muss mit `https://` aufgerufen werden;
  ein Redirect-Container waere moeglich, ist aber nicht eingebaut.
