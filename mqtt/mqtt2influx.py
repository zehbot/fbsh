#!/usr/bin/env python3
"""MQTT -> InfluxDB: holt die SENSOR-Nachrichten des Stromzaehlers ab.

Der Zaehler (Tasmota, IR-Lesekopf DWS7612) publiziert jede Sekunde

    tele/stromHase10_396D30/SENSOR {"Time":"2027-01-01T21:03:17","DWS7612":{"power":4291}}

und alle paar Minuten zusaetzlich Total_in/Total_out. Dieses Programm haengt
an mosquitto_sub, wandelt die Zahlen in Line Protocol und schreibt sie in den
Verbrauchs-Bucket.

Aufruf:

    python mqtt2influx.py              # Dauerbetrieb
    python mqtt2influx.py --once       # eine Nachricht lesen und schreiben
    python mqtt2influx.py --dry-run    # nur ausgeben, nichts schreiben

Konfiguration komplett ueber die Umgebung (siehe howto_mqtt2influx.md).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")

# Payload-Schluessel (klein geschrieben) -> Measurement-Name in der InfluxDB.
# Die Namen sind historisch so gewachsen (der alte Abholer schrieb sie so);
# Dashboards und Alarme haengen daran.
MEASUREMENTS = {
    "power": "POWER",
    "total_in": "Total_In",
    "total_out": "Total_Out",
}

# Messungen, die hoechstens alle N Sekunden geschrieben werden. power kommt
# jede Sekunde herein, 60 s reichen fuer den Verlauf.
THROTTLE_S = {"POWER": 60.0}


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def device_from_topic(topic: str) -> str | None:
    """tele/<geraet>/SENSOR -> <geraet>; None, wenn das Topic nicht passt."""
    parts = topic.split("/")
    if len(parts) >= 3 and parts[-1] == "SENSOR":
        return parts[-2]
    return None


def parse_time(value, now: float) -> int:
    """Zeitstempel aus dem Payload (lokale Zeit, Europe/Berlin) als Unixzeit."""
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return int(now)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return int(dt.timestamp())
    return int(now)


def parse_points(payload_text: str, now: float | None = None) -> list[tuple[str, float, int]]:
    """JSON-Payload -> Liste (measurement, wert, unixzeit)."""
    now = time.time() if now is None else now
    try:
        data = json.loads(payload_text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []

    ts = parse_time(data.get("Time"), now)
    points: list[tuple[str, float, int]] = []

    def add(key, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return
        name = MEASUREMENTS.get(str(key).lower(), str(key))
        points.append((name, float(value), ts))

    for key, value in data.items():
        if isinstance(value, dict):
            for subkey, subvalue in value.items():
                add(subkey, subvalue)
        else:
            add(key, value)
    return points


def escape(value: str) -> str:
    """Line-Protocol-Escaping fuer Messnamen/Tagwerte."""
    return (str(value)
            .replace("\\", "\\\\")
            .replace(" ", "\\ ")
            .replace(",", "\\,")
            .replace("=", "\\="))


def line_protocol(measurement: str, location: str, value: float, ts: int) -> str:
    return "%s,location=%s value=%s %d" % (
        escape(measurement), escape(location), repr(float(value)), int(ts))


class Throttle:
    """Merkt sich je Messung, wann sie zuletzt geschrieben wurde."""

    def __init__(self, limits: dict[str, float] | None = None, clock=time.time):
        self.limits = dict(THROTTLE_S if limits is None else limits)
        self.clock = clock
        self.last: dict[str, float] = {}

    def allow(self, measurement: str, ts: int | None = None) -> bool:
        limit = self.limits.get(measurement)
        if limit is None:
            return True
        now = self.clock() if ts is None else float(ts)
        previous = self.last.get(measurement)
        if previous is not None and now - previous < limit:
            return False
        self.last[measurement] = now
        return True


class InfluxWriter:
    def __init__(self, url: str, org: str, bucket: str, token: str, timeout: float = 10.0):
        self.url = url.rstrip("/")
        self.org = org
        self.bucket = bucket
        self.token = token
        self.timeout = timeout

    def write(self, lines: list[str]) -> None:
        if not lines:
            return
        query = urllib.parse.urlencode(
            {"org": self.org, "bucket": self.bucket, "precision": "s"})
        request = urllib.request.Request(
            "%s/api/v2/write?%s" % (self.url, query),
            data=("\n".join(lines) + "\n").encode(),
            headers={"Authorization": "Token " + self.token,
                     "Content-Type": "text/plain; charset=utf-8"},
            method="POST")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            response.read()


def build_sub_command(cfg: dict) -> list[str]:
    cmd = ["mosquitto_sub", "-h", cfg["mqtt_host"], "-p", str(cfg["mqtt_port"]),
           "-t", cfg["mqtt_topic"], "-F", "%t %p"]
    if cfg.get("mqtt_user"):
        cmd += ["-u", cfg["mqtt_user"]]
    if cfg.get("mqtt_password"):
        cmd += ["-P", cfg["mqtt_password"]]
    return cmd


def handle_line(line: str, throttle: Throttle, writer, dry_run: bool,
                now: float | None = None, log=print) -> int:
    """Eine Zeile 'topic payload' verarbeiten; Rueckgabe: geschriebene Punkte."""
    line = line.rstrip("\n")
    if not line or " " not in line:
        return 0
    topic, payload = line.split(" ", 1)
    device = device_from_topic(topic)
    if device is None:
        return 0
    points = parse_points(payload, now=now)
    lines = []
    for measurement, value, ts in points:
        if not throttle.allow(measurement):
            continue
        lines.append(line_protocol(measurement, device, value, ts))
    if not lines:
        return 0
    if dry_run:
        for item in lines:
            log("DRY-RUN " + item)
        return len(lines)
    writer.write(lines)
    # POWER ist die haeufigste Messung und absichtlich gedrosselt; nur die
    # selteneren Werte (Total_In/Total_Out ...) landen im Log - das ist der
    # Herzschlag, an dem man den Betrieb ablesen kann.
    if any(not item.startswith("POWER,") for item in lines):
        log("geschrieben: " + " | ".join(lines))
    return len(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="MQTT (Tasmota SENSOR) -> InfluxDB")
    parser.add_argument("--once", action="store_true", help="nur eine Nachricht verarbeiten")
    parser.add_argument("--dry-run", action="store_true", help="nichts schreiben")
    args = parser.parse_args(argv)

    cfg = {
        "mqtt_host": env("MQTT_HOST", "192.168.179.64"),
        "mqtt_port": int(env("MQTT_PORT", "1883")),
        "mqtt_user": env("MQTT_USER"),
        "mqtt_password": env("MQTT_PASSWORD"),
        "mqtt_topic": env("MQTT_TOPIC", "tele/+/SENSOR"),
        "influx_url": env("INFLUX_URL"),
        "influx_org": env("INFLUX_ORG"),
        "influx_bucket": env("INFLUX_BUCKET"),
        "influx_token": env("INFLUX_TOKEN"),
    }
    missing = [name for name in ("influx_url", "influx_org", "influx_bucket", "influx_token")
               if not cfg[name]]
    if missing:
        print("FEHLER: es fehlen: " + ", ".join(missing), file=sys.stderr)
        return 2

    writer = InfluxWriter(cfg["influx_url"], cfg["influx_org"], cfg["influx_bucket"],
                          cfg["influx_token"])
    throttle = Throttle()

    print("mqtt %s:%s topic=%s -> %s bucket=%s" % (
        cfg["mqtt_host"], cfg["mqtt_port"], cfg["mqtt_topic"],
        cfg["influx_url"], cfg["influx_bucket"]), flush=True)

    stopping = {"flag": False}

    def stop(_signum, _frame):
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    backoff = 2.0
    while not stopping["flag"]:
        cmd = build_sub_command(cfg)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        try:
            for line in proc.stdout:
                try:
                    handle_line(line, throttle, writer, args.dry_run)
                except urllib.error.HTTPError as exc:
                    print("FEHLER Influx: HTTP %s %s" % (
                        exc.code, exc.read().decode()[:200]), flush=True)
                except Exception as exc:  # noqa: BLE001 - Dauerbetrieb
                    print("FEHLER: %s: %s" % (type(exc).__name__, exc), flush=True)
                if args.once:
                    break
                if stopping["flag"]:
                    break
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if args.once or stopping["flag"]:
            break
        print("mosquitto_sub beendet (rc=%s), Neustart in %.0fs" % (proc.returncode, backoff),
              flush=True)
        time.sleep(backoff)
        backoff = min(backoff * 2, 60.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
