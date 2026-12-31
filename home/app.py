#!/usr/bin/env python3
"""home - Startseite fuer 192.168.181.0/24.

Kleiner Webserver (nur stdlib), der die HTTP(S)-Dienste im Netz
192.168.181.0/24 auflistet.

Der k3s-Cluster steht im Heimnetz (192.168.179.0/24) und kommt nicht nach
192.168.181.0/24. Deshalb laeuft der Scan ueber den Forward-Proxy auf dem
Pi (Apache, 192.168.179.5:3128) - der Pi haengt in beiden Netzen.

Aufruf:  python3 app.py            (Konfiguration ueber Umgebungsvariablen)
         python3 app.py --once    (einmal scannen, Ergebnis als JSON)
"""

import html
import http.client
import ipaddress
import json
import os
import re
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import miele  # noqa: E402

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
# Namen, unter denen ein Dienst auf dem Pi per Reverse-Proxy erreichbar ist:
# (Host, Port) -> URL. Die <octet>.hase10.de-Vhosts stehen in 040-octet-hosts.conf;
# .15 (PhotoPrism auf 8082) laeuft unter cam-videos.hase10.de (020-cam-videos.conf).
PI_LINKS = {
    ("192.168.181.2", 80): "https://2.hase10.de/",
    ("192.168.181.8", 80): "https://8.hase10.de/",
    ("192.168.181.15", 8082): "https://cam-videos.hase10.de/",
    ("192.168.181.78", 443): "https://78.hase10.de/",
}
TLS_PORTS = {443, 8443}


def extract_title(body):
    """<title> aus den ersten Bytes der Antwort holen (best effort)."""
    text = body.decode("utf-8", "replace")
    m = TITLE_RE.search(text)
    if not m:
        return ""
    return " ".join(html.unescape(m.group(1)).split())[:120]


def url_for(host, port, scheme):
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return scheme + "://" + host + "/"
    return scheme + "://" + host + ":" + str(port) + "/"


def pi_url(result):
    """Link ueber den Pi-Reverse-Proxy, falls fuer den Dienst einer bekannt ist."""
    return PI_LINKS.get((result["host"], result["port"]), "")


CAM_URL_DEFAULT = "https://home.hase10.de/camsnap"


def fetch_snapshot(url, timeout=10.0):
    """Ein Webcam-JPEG holen. Die URL zeigt auf den Pi-Vhost /camsnap
    (der haelt die Kamerazugangsdaten; der Pod sieht sie nie)."""
    parts = urlsplit(url)
    conn = None
    try:
        conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443,
                                           timeout=timeout)
        conn.request("GET", parts.path or "/")
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()
    if status != 200 or not data.startswith(b"\xff\xd8"):
        return None
    return data


def default_hosts(net="192.168.181.0/24"):
    network = ipaddress.ip_network(net, strict=False)
    return [str(ip) for ip in network.hosts()]


def probe(proxy_host, proxy_port, host, port, timeout=8.0):
    """Ein Probeversuch durch den Proxy.

    Rueckgabe: (ergebnis, dauer). ergebnis ist None oder ein dict.
    """
    scheme = "https" if port in TLS_PORTS else "http"
    t0 = time.monotonic()
    status = 0
    title = ""
    location = ""
    conn = None
    try:
        if scheme == "https":
            ctx = ssl._create_unverified_context()
            conn = http.client.HTTPSConnection(proxy_host, proxy_port,
                                               timeout=timeout, context=ctx)
            conn.set_tunnel(host, port)
            conn.request("GET", "/", headers={"Host": host + ":" + str(port)})
        else:
            conn = http.client.HTTPConnection(proxy_host, proxy_port,
                                              timeout=timeout)
            conn.request("GET", "http://" + host + ":" + str(port) + "/",
                         headers={"Host": host + ":" + str(port)})
        resp = conn.getresponse()
        body = resp.read(8192)
        status = resp.status
        location = resp.getheader("Location") or ""
    except Exception:
        return None, time.monotonic() - t0
    finally:
        if conn is not None:
            conn.close()
    dt = time.monotonic() - t0
    if status in (502, 503, 504):
        # Der Proxy erreicht das Ziel nicht / Port ist zu.
        return None, dt
    title = extract_title(body)
    return {
        "host": host,
        "port": port,
        "url": url_for(host, port, scheme),
        "status": status,
        "title": title,
        "location": location,
    }, dt


def scan(proxy_host, proxy_port, hosts, ports, workers=12, timeout=5.0):
    """Alle Hosts/Ports abklappern.

    Ein toter Host kostet zwei Zeitueberlaeufe (die erste Antwort kommt erst
    nach rund 3 s ARP-Wartezeit), ein lebender Host antwortet auf einen
    geschlossenen Port in Millisekunden ("Host ist da"). Nach zwei stillen
    Proben wird der Host uebersprungen.
    """
    # Apache antwortet auf einen toten Host erst nach der ARP-Wartezeit (~3 s);
    # ein lebender Host mit geschlossenem Port antwortet in Millisekunden.
    # Der Pi laeuft mit MaxRequestWorkers 16 - mehr als ~12 Proben gleichzeitig
    # wuerden die Warteschlange verstopfen und alle Antworten in den Timeout
    # laufen lassen.
    slow_after = 2.0

    def scan_host(host):
        found = []
        misses = 0
        alive = False
        for port in ports:
            res, dt = probe(proxy_host, proxy_port, host, port, timeout)
            if res is not None:
                alive = True
                found.append(res)
            elif dt >= slow_after:
                misses += 1
                if not alive and misses >= 2:
                    return found          # Host ist nicht da: Rest sparen
            else:
                alive = True
        return found

    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for part in pool.map(scan_host, hosts):
            results.extend(part)
    results.sort(key=lambda r: ([int(x) for x in r["host"].split(".")], r["port"]))
    return results


def config_from_env(env=None):
    env = os.environ if env is None else env
    proxy = env.get("PROXY", "192.168.179.5:3128")
    if ":" in proxy:
        proxy_host, proxy_port = proxy.rsplit(":", 1)
        proxy_port = int(proxy_port)
    else:
        proxy_host, proxy_port = proxy, 3128
    ports = [int(p) for p in env.get("SCAN_PORTS",
             "80,443,3000,5000,8000,8080,8081,8082,8083,8088,8443,9000").split(",") if p.strip()]
    return {
        "proxy_host": proxy_host,
        "proxy_port": proxy_port,
        "hosts": default_hosts(env.get("SCAN_NET", "192.168.181.0/24")),
        "ports": ports,
        "interval": int(env.get("SCAN_INTERVAL", "600")),
        "workers": int(env.get("SCAN_WORKERS", "12")),
        "timeout": float(env.get("PROXY_TIMEOUT", "5")),
        "listen_port": int(env.get("PORT", "8080")),
        "cam_url": env.get("CAM_URL", CAM_URL_DEFAULT),
        "miele_state": env.get("MIELE_STATE", "/var/lib/miele/miele.json"),
        "miele_interval": int(env.get("MIELE_POLL_SECONDS", "60")),
    }


class State:
    """Was der Letzte Scan gefunden hat (fuer die Weboberflaeche)."""
    def __init__(self):
        self.lock = threading.Lock()
        self.results = []
        self.scanning = False
        self.started = None      # epoch des laufenden/letzten Scans
        self.finished = None
        self.duration = None
        self.wake = threading.Event()

    def snapshot(self):
        with self.lock:
            return {
                "results": list(self.results),
                "scanning": self.scanning,
                "started": self.started,
                "finished": self.finished,
                "duration": self.duration,
            }


class MieleState:
    """Zuletzt von der Miele-Cloud geholter Backofen-Zustand."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.payload = None

    def refresh(self):
        try:
            out = miele.fetch_status(self.path)
        except Exception as exc:                  # noqa: BLE001
            out = {"available": False, "error": str(exc), "fetched_at": time.time()}
        with self.lock:
            self.payload = out

    def snapshot(self):
        with self.lock:
            if self.payload is None:
                return {"available": False, "error": "noch keine Daten", "fetched_at": None}
            return dict(self.payload)

    def loop(self, interval):
        while True:
            self.refresh()
            time.sleep(max(5, interval))


def scanner_loop(cfg, state):
    while True:
        with state.lock:
            state.scanning = True
            state.started = time.time()
        t0 = time.monotonic()
        try:
            res = scan(cfg["proxy_host"], cfg["proxy_port"], cfg["hosts"],
                       cfg["ports"], cfg["workers"], cfg["timeout"])
        except Exception:
            res = None
        with state.lock:
            if res is not None:
                state.results = res
            state.scanning = False
            state.finished = time.time()
            state.duration = round(time.monotonic() - t0, 1)
        state.wake.wait(cfg["interval"])
        state.wake.clear()


def fmt_time(epoch):
    if not epoch:
        return "-"
    return time.strftime("%d.%m.%Y %H:%M:%S", time.localtime(epoch))


CAM_PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Webcam</title>
<style>
 html, body { margin: 0; height: 100%; background: #000; overflow: hidden; }
 img { width: 100vw; height: 100vh; object-fit: contain; display: block;
       cursor: zoom-in; }
 #tip { position: fixed; left: 12px; bottom: 10px; color: #bbb;
        font: .85rem system-ui, sans-serif; background: rgba(0,0,0,.55);
        padding: 4px 8px; border-radius: 6px; }
 :fullscreen { background: #000; }
</style>
</head>
<body>
<img id="cam" src="/cam.mjpg" alt="Webcam" title="Klick fuer Vollbild">
<div id="tip">Klick ins Bild = Vollbild &middot; Esc beendet</div>
<script>
 (function () {
   var img = document.getElementById("cam");
   var tip = document.getElementById("tip");
   function toggle() {
     if (!document.fullscreenElement) {
       if (tip) tip.style.display = "none";
       (document.documentElement.requestFullscreen ||
        function () {}).call(document.documentElement);
     } else {
       document.exitFullscreen();
     }
   }
   img.addEventListener("click", toggle);
   document.addEventListener("dblclick", toggle);
 })();
</script>
</body>
</html>
"""


BACKOFEN_PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Backofen</title>
<style>
 body { font-family: system-ui, sans-serif; margin: 2rem; background: #f6f7f9; color: #1c1c1c; }
 h1 { font-size: 1.4rem; }
 a { color: #0b5cad; }
 .card { background: #fff; border: 1px solid #d9dde3; border-radius: 8px; padding: 1.2rem 1.4rem; max-width: 34rem; }
 .big { font-size: 1.6rem; font-weight: 600; margin: .2rem 0 .4rem; }
 table { border-collapse: collapse; width: 100%; margin-top: 1rem; }
 td { padding: .45rem .2rem; border-top: 1px solid #edf0f3; vertical-align: top; }
 td:first-child { color: #666; width: 45%; }
 .meta { color: #666; font-size: .85rem; margin-top: 1rem; }
 .err { color: #b00020; }
 .ok { color: #1b7f3b; }
 .warn { color: #b06000; }
</style>
</head>
<body>
<p><a href="/">&larr; Startseite</a></p>
<h1>Backofen</h1>
<div class="card">
 <div id="status" class="big">lade ...</div>
 <div id="sub" class="meta"></div>
 <table>
  <tr><td>Programm</td><td id="program">&ndash;</td></tr>
  <tr><td>Phase</td><td id="phase">&ndash;</td></tr>
  <tr><td>Restzeit</td><td id="remaining">&ndash;</td></tr>
  <tr><td>Verstrichen</td><td id="elapsed">&ndash;</td></tr>
  <tr><td>Temperatur</td><td id="temp">&ndash;</td></tr>
  <tr><td>Kerntemperatur</td><td id="core">&ndash;</td></tr>
  <tr><td>T&uuml;r</td><td id="door">&ndash;</td></tr>
  <tr><td>Hinweis</td><td id="notice">&ndash;</td></tr>
 </table>
 <div id="meta" class="meta"></div>
</div>
<script>
(function () {
  function set(id, text) { document.getElementById(id).textContent = text; }
  function mins(m) {
    if (m === null || m === undefined) return "\u2013";
    if (m === 0) return "0 min";
    return Math.floor(m / 60) + " h " + (m % 60) + " min";
  }
  function temp(v) {
    if (v === null || v === undefined) return "\u2013";
    return String(v).replace(".", ",") + " \u00b0C";
  }
  function render(d) {
    var st = document.getElementById("status");
    if (!d.available) {
      st.textContent = "nicht verf\u00fcgbar";
      st.className = "big err";
      set("meta", (d.error || "keine Daten") + (d.fetched_at ? " \u00b7 " + new Date(d.fetched_at * 1000).toLocaleTimeString("de-DE") : ""));
      return;
    }
    st.textContent = d.status_de || d.status || "Unbekannt";
    st.className = "big " + (d.failure ? "err" : (d.status_de === "In Betrieb" ? "warn" : "ok"));
    set("sub", (d.name || "") + (d.model ? " (" + d.model + ")" : ""));
    set("program", d.program || "\u2013");
    set("phase", d.program_phase || "\u2013");
    set("remaining", mins(d.remaining_min));
    set("elapsed", mins(d.elapsed_min));
    set("temp", temp(d.temperature_c) + (d.target_temperature_c !== null && d.target_temperature_c !== undefined ? " (Ziel " + temp(d.target_temperature_c) + ")" : ""));
    set("core", temp(d.core_temperature_c));
    set("door", d.door_open ? "offen" : "geschlossen");
    var n = [];
    if (d.failure) n.push("St\u00f6rung");
    if (d.notice) n.push("Hinweis aktiv");
    set("notice", n.length ? n.join(", ") : "\u2013");
    set("meta", "Zuletzt aktualisiert: " + new Date(d.fetched_at * 1000).toLocaleString("de-DE"));
  }
  function load() {
    fetch("/api/backofen.json", {cache: "no-store"})
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () { render({available: false, error: "Verbindung zur Seite fehlgeschlagen"}); });
  }
  load();
  setInterval(load, 15000);
})();
</script>
</body>
</html>
"""


def render_page(snap):
    rows = []
    for r in snap["results"]:
        title = r.get("title") or "(ohne Titel)"
        loc = r.get("location") or ""
        extra = ""
        if loc:
            extra = " <span class=\"loc\">&#8594; " + html.escape(loc) + "</span>"
        show = pi_url(r) or r["url"]
        hint = ""
        if show != r["url"]:
            hint = " <span class=\"loc\">(" + html.escape(r["url"]) + ")</span>"
        rows.append(
            "<li><a href=\"" + html.escape(show) + "\">"
            + html.escape(show) + "</a> <span class=\"code\">"
            + str(r["status"]) + "</span>" + hint + "<br><span class=\"title\">"
            + html.escape(title) + "</span>" + extra + "</li>")
    if not rows:
        rows.append("<li class=\"none\">Noch keine Dienste gefunden.</li>")
    status = "Scan laeuft ..." if snap["scanning"] else (
        "Zuletzt gescannt: " + fmt_time(snap["finished"])
        + (" (" + str(snap["duration"]) + " s)") if snap["finished"] else "noch nicht gescannt")
    return """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>Home - 192.168.181.0/24</title>
<style>
 body { font-family: system-ui, sans-serif; margin: 2rem; background: #f6f7f9; color: #1c1c1c; }
 h1 { font-size: 1.4rem; }
 h2 { font-size: 1.1rem; margin-top: 1.6rem; }
 .meta { color: #666; margin-bottom: 1.2rem; }
 .cam img { max-width: min(100%, 720px); border: 1px solid #d9dde3;
            border-radius: 6px; background: #000; }
 .cam .hint { color: #666; font-size: .85rem; }
 ul { list-style: none; padding: 0; display: grid; gap: .6rem;
      grid-template-columns: repeat(auto-fill, minmax(22rem, 1fr)); }
 li { background: #fff; border: 1px solid #d9dde3; border-radius: 6px; padding: .7rem .9rem; }
 a { font-family: ui-monospace, monospace; font-size: .98rem; }
 .code { color: #6a737d; font-size: .8rem; }
 .title { color: #333; }
 .loc { color: #6a737d; font-size: .8rem; }
 .none { color: #888; }
 #wlan { position: fixed; top: 1rem; right: 1.2rem; background: #fff;
         border: 1px solid #d9dde3; border-radius: 6px; padding: .35rem .7rem;
         font-size: .9rem; font-variant-numeric: tabular-nums; }
 #wlan.good { color: #1b7f3b; border-color: #9fd3ad; background: #eef8f0; }
 #wlan.okay { color: #8a5a00; border-color: #e6c97a; background: #fff8e5; }
 #wlan.bad  { color: #b00020; border-color: #e7a4ae; background: #fff0f2; }
 footer { margin-top: 1.5rem; color: #666; font-size: .85rem; }
</style>
</head>
<body>
<div id="wlan" title="WLAN-Pegel des Pi">WLAN &hellip;</div>
<h1>Dienste in 192.168.181.0/24</h1>
<p><a href="/backofen">Backofen-Status</a></p>
<div class="meta">""" + html.escape(status) + """</div>
<h2>Webcam (192.168.181.8)</h2>
<p class="cam"><img src="/cam.mjpg" alt="Webcam"><br>
<span class="hint"><a href="/camsnap">Standbild</a> &middot; <a href="/cam" target="_blank" rel="noopener">Vollbild in neuem Fenster</a> &middot; Stream: ~2 Bilder/s ueber den Pi</span></p>
<ul>
""" + "\n".join(rows) + """
</ul>
<footer><a href="/rescan">Jetzt neu scannen</a> &middot; <a href="/api/scan.json">JSON</a></footer>
<script>
(function () {
  var el = document.getElementById("wlan");
  function show(d) {
    if (!d || d.signal_dbm === null || d.signal_dbm === undefined) {
      el.textContent = "WLAN \u2013";
      el.className = "";
      el.title = "WLAN-Pegel des Pi: unbekannt";
      return;
    }
    var s = d.signal_dbm;
    var cls = s >= -60 ? "good" : (s >= -75 ? "okay" : "bad");
    el.textContent = "WLAN " + s + " dBm";
    el.className = cls;
    el.title = "WLAN-Pegel des Pi: " + s + " dBm (" +
      (cls === "good" ? "gut" : cls === "okay" ? "okay" : "schlecht") + ")";
  }
  function load() {
    fetch("/pi-wlan", {cache: "no-store"})
      .then(function (r) { return r.json(); })
      .then(show)
      .catch(function () { show(null); });
  }
  load();
  setInterval(load, 30000);
})();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    state = None
    cfg = None
    miele_state = None

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_cam(self):
        """MJPEG-Stream: laufend Webcam-Schnappschuesse als multipart."""
        url = (self.cfg or {}).get("cam_url") or CAM_URL_DEFAULT
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while True:
                t0 = time.monotonic()
                jpg = fetch_snapshot(url)
                if jpg:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                     b"Content-Length: " + str(len(jpg)).encode()
                                     + b"\r\n\r\n" + jpg + b"\r\n")
                    self.wfile.flush()
                wait = 0.5 - (time.monotonic() - t0)
                if wait > 0:
                    time.sleep(wait)
        except OSError:
            return      # Client hat die Verbindung geschlossen

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, render_page(self.state.snapshot()))
        elif path in ("/api/scan.json", "/scan.json"):
            snap = self.state.snapshot()
            self._send(200, json.dumps(snap, ensure_ascii=False, indent=1),
                       "application/json; charset=utf-8")
        elif path == "/healthz":
            self._send(200, "ok", "text/plain; charset=utf-8")
        elif path == "/cam.mjpg":
            self._serve_cam()
        elif path in ("/cam", "/cam.html"):
            self._send(200, CAM_PAGE)
        elif path in ("/backofen", "/backofen/"):
            self._send(200, BACKOFEN_PAGE)
        elif path == "/api/backofen.json":
            snap = (self.miele_state.snapshot() if self.miele_state
                    else {"available": False, "error": "nicht gestartet"})
            self._send(200, json.dumps(snap, ensure_ascii=False, indent=1),
                       "application/json; charset=utf-8")
        elif path == "/rescan":
            self.state.wake.set()
            self._send(303, "", "text/plain; charset=utf-8",
                       {"Location": "/"})
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")


def main(argv):
    cfg = config_from_env()
    if "--once" in argv:
        t0 = time.monotonic()
        res = scan(cfg["proxy_host"], cfg["proxy_port"], cfg["hosts"],
                   cfg["ports"], cfg["workers"], cfg["timeout"])
        print(json.dumps({"count": len(res), "seconds": round(time.monotonic() - t0, 1),
                          "results": res}, ensure_ascii=False, indent=1))
        return 0
    state = State()
    mstate = MieleState(cfg["miele_state"])
    threading.Thread(target=scanner_loop, args=(cfg, state), daemon=True).start()
    threading.Thread(target=mstate.loop, args=(cfg["miele_interval"],), daemon=True).start()
    Handler.state = state
    Handler.cfg = cfg
    Handler.miele_state = mstate
    srv = ThreadingHTTPServer(("0.0.0.0", cfg["listen_port"]), Handler)
    print("home: http auf :%d, Proxy %s:%d, %d Hosts, %d Ports, alle %ds" % (
        cfg["listen_port"], cfg["proxy_host"], cfg["proxy_port"],
        len(cfg["hosts"]), len(cfg["ports"]), cfg["interval"]), flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
