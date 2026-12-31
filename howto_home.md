# Startseite home.hase10.de

Eine Seite ohne Anmeldung, die alle erreichbaren HTTP(S)-Dienste im Netz
`192.168.181.0/24` auflistet. Sie laeuft als Pod im k3s (Namespace `fbsh`);
davor steht der Apache auf dem Pi.

Stand: 31.12.2026 — Image `inkassodeppen/home:0.1.7`.

## Warum der Umweg ueber den Pi

Der Cluster steht im Heimnetz `192.168.179.0/24` (Nodes 192.168.179.91-93).
Das Zielnetz `192.168.181.0/24` ist vom Heimnetz aus dicht: der Router
laesst nur seine eigene Adresse `192.168.181.1` durch, die Endgeraete
dahinter antworten nicht. Der Pi haengt in beiden Netzen (eth0
192.168.181.13, wlan0 192.168.179.5); `ip_forward` bleibt dort bewusst 0
(siehe 10.12.2026).

Deshalb zwei Wege ueber den Pi, beide auf Anwendungsebene:

- **Hinein** (Besucher): Apache-vhost `home.hase10.de` auf
  `192.168.179.5:443` proxyt auf die k3s-Nodes `:30081` (NodePort).
- **Hinaus** (Scanner): Der Pod schickt seine Proben durch einen
  Forward-Proxy, den derselbe Apache auf `192.168.179.5:3128` anbietet.
  Er darf nur von den drei Node-IPs benutzt werden und nur Ziele in
  `192.168.181.0/24` ansprechen.

## Aufbau

```
Browser (Heimnetz 192.168.179.0/24)
  |  HTTPS, SNI home.hase10.de
  v
Apache auf dem Pi, 192.168.179.5:443    (sites-enabled/030-home.conf)
  |  ProxyPass balancer://k3shome  (192.168.179.91/92/93:30081)
  v
Service home (NodePort 30081)  ->  Pod home:8080 / Namespace fbsh
                                      |
                                      |  HTTP GET durch den Forward-Proxy
                                      v
                        Apache 192.168.179.5:3128
                        (conf-available/lan-scan-proxy.conf)
                                      |
                                      v
                        192.168.181.0/24
                        Ports: 80, 443, 3000, 5000, 8000, 8080,
                               8081, 8082, 8083, 8088, 8443, 9000
```

Der Scan laeuft im Hintergrund alle `SCAN_INTERVAL` Sekunden (600).
Ein toter Host kostet zwei kurze Zeitueberlaeufe; ein lebender antwortet
auf einen geschlossenen Port in Millisekunden ("Host ist da") - daran
erkennt der Scanner, ob er die restlichen Ports noch probieren muss.

## Dateien

| Datei | Inhalt |
| --- | --- |
| `home/app.py` | Webserver + Scanner + /backofen, nur stdlib |
| `home/miele.py` | Miele-Cloud-Client (OAuth-Refresh, /devices, Zustand) |
| `home/test_app.py`, `home/test_miele.py` | Tests (ohne Netz) |
| `Dockerfile.home` | Image fuer den Pod |
| `k8s/home.yaml` | Deployment + Service (NodePort 30081) |
| `howto_home.md` | diese Datei |

Auf dem Pi:

| Datei | Inhalt |
| --- | --- |
| `/etc/apache2/conf-available/lan-scan-proxy.conf` | Forward-Proxy 3128 |
| `/etc/apache2/sites-available/030-home.conf` | vhost home.hase10.de (inkl. `/pi-wlan`) |
| `/usr/lib/cgi-bin/pi-wlan.cgi` | liefert `{"signal_dbm": ...}` von `iw dev wlan0 link` |

## Seite

- `/` — Liste: URL, Status, Titel, ggf. Weiterleitung; aktualisiert
  sich alle 30 s.
- `/api/scan.json` — Rohdaten (dasselbe, was der Scanner findet).
- `/healthz` — `ok` (Probe fuer k3s).
- `/rescan` — stossen einen neuen Scan an (Antwort 303 auf `/`).

Konfiguration ueber Umgebungsvariablen (alle optional):

| Variable | Standard | Bedeutung |
| --- | --- | --- |
| `PROXY` | `192.168.179.5:3128` | Forward-Proxy auf dem Pi |
| `SCAN_NET` | `192.168.181.0/24` | zu scannendes Netz |
| `SCAN_PORTS` | siehe `k8s/home.yaml` | Portliste |
| `SCAN_INTERVAL` | `600` | Pause zwischen Scans (s) |
| `SCAN_WORKERS` | `48` | parallele Proben |
| `PROXY_TIMEOUT` | `2.5` | Zeitlimit einer Probe (s) |
| `PORT` | `8080` | HTTP-Port im Pod |

## Image bauen

```
cd ~/fbsh
sg docker -c 'docker buildx build --platform linux/amd64,linux/arm64 \
  -f Dockerfile.home -t inkassodeppen/home:0.1.0 --push .'
```

## Im k3s anwenden

```
kubectl apply -f k8s/home.yaml
kubectl -n fbsh rollout status deploy/home
kubectl -n fbsh get svc home
```

**Hinweis zur openclaw-Rolle:** Sie darf im Namespace `fbsh` derzeit
keine Deployments und keine Services anlegen. Das Manifest muss deshalb
mit Admin-Rechten angewendet werden (wie die RBAC-Datei am 19.12.).

## Auf dem Pi

### Forward-Proxy (`lan-scan-proxy.conf`)

```
a2enmod proxy_connect
a2enconf lan-scan-proxy
systemctl restart apache2          # Listen 3128 -> restart, kein reload
```

Die Datei enthaelt:

- `Listen 192.168.179.5:3128`
- `ProxyRequests On`, `ProxyTimeout 5`,
  `AllowCONNECT 80 443 3000 5000 8000 8080 8081 8082 8083 8088 8443 9000`
- ein `<Proxy "*">` mit `<RequireAll>` und zwei `Require expr`:
  - Client muss `192.168.179.91/92/93` sein (Pod-Verkehr wird auf die
    Node-IP gemasquert),
  - `%{THE_REQUEST}` muss ein Ziel in `192.168.181.0/24` nennen
    (absolute URL oder CONNECT).

Direkt vom Pi (oder aus dem Heimnetz) antwortet der Proxy mit 403 — so
gewollt. `ProxyTimeout` begrenzt nicht das Verbinden (das macht das
ARP-Warten: ~3 s pro totem Host); deshalb der kurze `PROXY_TIMEOUT` im
Scanner.

### vhost (`030-home.conf`)

```
a2enmod lbmethod_byrequests
a2ensite 030-home
apache2ctl configtest && systemctl reload apache2
```

Der vhost nimmt das Wildcard-Zertifikat
`/etc/letsencrypt/live/hase10-wildcard/` (deckt `*.hase10.de` ab), laesst
nur `192.168.179.0/24` zu und proxyt per Balancer auf die drei Node-IPs
`:30081`.

**Wichtig:** `lbmethod_byrequests` muss aktiv sein. Ohne das Modul
startet Apache nach dem reload nicht mehr:
`AH02432: Cannot find LB Method: byrequests`. `configtest` meldet
das nicht.

## Octet-Hosts: <octet>.hase10.de (seit 20.12.2026)

Jeder Host mit Web-Zugriff im 192.168.181.0/24 bekommt einen Namen nach dem
Muster `[4.Octet].hase10.de` — A-Record auf **192.168.179.5** (den Pi,
TTL 300). Der Pi proxyt `<octet>.hase10.de` auf den Dienst im 181er-Netz:

| Name | A-Record | Pi-Upstream |
| --- | --- | --- |
| `2.hase10.de` | 192.168.179.5 | http://192.168.181.2/ (Miele-API, JSON) |
| `8.hase10.de` | 192.168.179.5 | http://192.168.181.8/ (Reolink Web-UI) |
| `78.hase10.de` | 192.168.179.5 | https://192.168.181.78/ (Web-UI, Zertifikat ungeprueft) |

Die Startseite verlinkt die jeweiligen Primaerdienste auf diese Namen
(`home/app.py`, `PI_LINKS`); die rohe IP-URL steht als Hinweis daneben.
`15.hase10.de` gibt es nicht: `.15:8082` (PhotoPrism) laeuft schon unter
`cam-videos.hase10.de` (vhost `020-cam-videos.conf`), die Startseite
verlinkt dorthin. Nebenports (`8:8000` ONVIF/SOAP, `15:8081` miniserve
mit Basic Auth) haben keinen eigenen Namen.

Apache auf dem Pi: `/etc/apache2/sites-available/040-octet-hosts.conf`
(drei vhosts auf 192.168.179.5:443, Wildcard-Zertifikat, `Require ip
192.168.179.0/24`; bei `78.hase10.de` ist `SSLProxyEngine On` und die
Zertifikatspruefung aus).

```
a2ensite 040-octet-hosts && apache2ctl configtest && systemctl reload apache2
curl -sk --resolve 8.hase10.de:443:192.168.179.5 https://8.hase10.de/
```

**Hinweis (Stand 20.12. 13:45):** Die autoritativen NS und 1.1.1.1 /
8.8.8.8 / 9.9.9.9 liefern sofort 192.168.179.5. Die FRITZ!Box
(192.168.179.1 und 192.168.181.1) antwortet fuer die neuen Namen aber mit
NODATA (NOERROR, 0 Antworten) - wie fuer `localtest.me` (127.0.0.1).
Das ist ihr DNS-Rebind-Schutz, der Antworten mit privaten IPs schluckt;
die alten hase10.de-Namen gehen durch (stehen wohl in der Ausnahmeliste).
In der FRITZ!Box unter Heimnetz -> Netzwerk -> Netzwerkeinstellungen ->
DNS-Rebind-Schutz die drei Namen 2/8/78 (oder `hase10.de`) als Ausnahme
eintragen, dann `getent hosts 8.hase10.de` auf dem Pi pruefen.

## Webcam-Stream (seit 20.12.2026)

Die Seite zeigt oben einen Live-Blick auf die Reolink-Kamera (192.168.181.8,
RLC-410-5MP). Ziel: die Kamera nur noch lokal zu betreiben (kein Cloud-Zugriff
noetig).

- **Pi** (`030-home.conf`): `/camsnap` holt per
  `RewriteRule ... [P]` einen Schnappschuss von
  `http://192.168.181.8/cgi-bin/api.cgi?cmd=Snap&channel=0&width=1280&height=720&...`.
  Die Kamerazugangsdaten stehen nur dort (auf dem Pi); der Pod sieht sie nie.
  `ProxyPass` mit Query-String hat nicht funktioniert (Kamera antwortete 404),
  deshalb die `RewriteRule`.
- **Pod** (`home/app.py`): `/cam.mjpg` ist ein MJPEG-Stream
  (`multipart/x-mixed-replace`, ~2 Bilder/s): je Bild ein HTTPS-Abruf von
  `https://home.hase10.de/camsnap` (Standard-Zertifikatspruefung, im Pod ok).
  `CAM_URL` aendert die Quelle per Env.
- Die Seite bindet `<img src="/cam.mjpg">` ein; `/camsnap` liefert das
  Standbild, `/cam` ist eine eigene Vollbild-Seite (Link "Vollbild in neuem
  Fenster"; Klick ins Bild = requestFullscreen, Esc beendet). Die Bildgroesse ist im Pi-Vhost fest (1280x720, ~88 KB pro Bild).
- **Gastnetz only:** Stream und Standbild laufen komplett im Gastnetz/Pi; eine
  Internetverbindung der Kamera ist dafuer nicht noetig. Der FTP-Upload der
  Kamera auf cbot15 (192.168.181.15) bleibt lokal.

## Backofen (Miele, seit 27.12.2026)

Seite `https://home.hase10.de/backofen` (nur Heimnetz) und JSON unter
`/api/backofen.json`. Angezeigt werden Status, Programm, Phase, Restzeit,
verstrichene Zeit, Temperatur (Ist/Ziel), Kerntemperatur, Tuer, Hinweis und
"zuletzt aktualisiert"; Auto-Refresh alle 15 s.

- **Datenweg:** Miele Cloud API v1 (`https://api.mcs3.miele.com/v1/devices`),
  Hintergrund-Thread im Home-Pod pollt alle `MIELE_POLL_SECONDS=60` s und
  cached den Zustand. Aus den Geraeten wird der Backofen
  (`ident.type.value_localized == "Oven"`, hier `HotRabbit`, H7660BP,
  Device-ID `000137681537`) gewaehlt; der Kuehlschrank im Konto wird ignoriert.
- **OAuth:** Die Developer-Credentials in `private/miele-credentials.yaml`
  gehoeren zum **Legacy-Provider** (`api.mcs3.miele.com/thirdparty/*`); der
  neue Provider (`auth.domestic.miele-iot.com`) antwortet mit "Client not
  found". Der Legacy-Provider wird laut Miele 2026 abgeschaltet — dann muss
  eine neue Developer-App angelegt und der Token-Flow umgestellt werden.
- **Tokens/Config:** `miele.json` liegt im State-PVC unter
  `miele/miele.json` (Client-ID/Secret, access/refresh_token, expires_at,
  device_id; Modus 600), weil das Service-Konto keine Secrets anlegen darf.
  Der Home-Pod mountet das PVC als `/var/lib/miele` (subPath `miele`).
  `home/miele.py` erneuert den Access-Token beim Refresh automatisch
  (Legacy-Refresh liefert neue Tokens) und schreibt `miele.json` zurueck.
- **Konfiguration der Seite:** `k8s/home.yaml` mit `MIELE_STATE` und
  `MIELE_POLL_SECONDS=60`; Mount `strombote-state` subPath `miele`.

Pruefen:

```bash
kubectl -n fbsh exec deploy/home -- python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/api/backofen.json').read().decode())"
ssh root@192.168.181.13 'curl -sk --resolve home.hase10.de:443:192.168.179.5 https://home.hase10.de/api/backofen.json'
```

## WLAN-Pegel des Pi (oben rechts, seit 31.12.2026)

Die Startseite holt per JavaScript `/pi-wlan` (alle 30 s) und zeigt den
WLAN-Pegel des Pi (`wlan0`, SSID `hase10wrt`) oben rechts:

- **gruen** ab `-60 dBm` (gut), **gelb** bis `-75 dBm` (okay), **rot**
  darunter (schlecht); ohne Verbindung `WLAN –`.
- Auf dem Pi liefert `/usr/lib/cgi-bin/pi-wlan.cgi` (CGI, Antwort
  `{"signal_dbm": -74}`) den Wert aus `iw dev wlan0 link`. Apache:
  `a2enmod cgi`, im vhost vor dem Balancer:

  ```
  ProxyPass /pi-wlan !
  ScriptAlias /pi-wlan /usr/lib/cgi-bin/pi-wlan.cgi
  <Location "/pi-wlan">
      Require ip 192.168.179.0/24
  </Location>
  ```

  Der Pfad ist vom Heimnetz erreichbar (gleiche Einschraenkung wie die
  Startseite), damit der Browser ihn same-origin abrufen kann.

## DNS

`home.hase10.de  A  192.168.179.5` — muss im DNS-Zone-Eintrag bei IONOS
angelegt werden (analog `sftp-backup.hase10.de`). Die Agenten-Rolle hat
nur lesende DNS-Rechte; der Eintrag fehlt noch (Stand 19.12.2026).

## Pruefen

```
# Pod
kubectl -n fbsh rollout status deploy/home
kubectl -n fbsh logs deploy/home --tail=20
kubectl -n fbsh exec deploy/home -- python3 /app/app.py --once   # (dauert ~30 s)

# vhost auf dem Pi (DNS noch nicht gesetzt -> --resolve)
curl -sk --resolve home.hase10.de:443:192.168.179.5 https://home.hase10.de/healthz
curl -sk --resolve home.hase10.de:443:192.168.179.5 https://home.hase10.de/api/scan.json

# Tests
python3 home/test_app.py
```

## Grenzen

- **Ein Klick fuehrt nicht zum Ziel.** Die gelisteten Adressen liegen im
  Netz `192.168.181.0/24`; der Router isoliert es gegen das Heimnetz.
  Erreichbar sind sie vom Pi (und aus `192.168.181.0/24`). Einzelne
  Dienste bekommen eigene Pi-vhosts (z. B. `cam_videos.hase10.de`).
- **Keine Anmeldung**, aber nur aus dem Heimnetz
  (`Require ip 192.168.179.0/24` in `030-home.conf`).
- Der Scan ist eine Momentaufnahme (hoechstens 10 min alt). Ein Port,
  der nicht in `SCAN_PORTS` steht, wird nicht gefunden.
- Der Scanner kann nur sehen, was der Pi mit seinem eth0 sieht.

## Fehlerbilder

| Symptom | Ursache | Abhilfe |
| --- | --- | --- |
| Apache startet nach reload nicht mehr, `Cannot find LB Method: byrequests` | `mod_lbmethod_byrequests` fehlt | `a2enmod lbmethod_byrequests`, restart |
| Proxy antwortet 403 auch vom Pod | `Require expr` — Client-IP oder Ziel ausserhalb erlaubter Netze | `tail /var/log/apache2/lan-scan-proxy-error.log` |
| Port 3128 lauscht nach reload nicht | `Listen` wird beim reload nicht neu gebunden | `systemctl restart apache2` |
| `MaxRequestWorkers` im Apache-Log | Scanner hat Verbindungen offen gelassen (frueher) | behoben: `probe()` schliesst im `finally` |
| Scan findet nur 2 Hosts | Verbindung zum Proxy kaputt / Apache down | `systemctl is-active apache2` auf dem Pi, `/api/scan.json` pruefen |
| `--once` dauert ~2 min | `PROXY_TIMEOUT` zu gross oder viele Filter-Ports | Standard 2.5 s; ein toter Host kostet 2 Proben |

Doku der Pi-Konfiguration: dieselben Handgriffe wie beim vhost
`cam_videos.hase10.de` (020-cam-videos.conf).
