#!/usr/bin/env python3
"""Strombote - wacht ueber den gemeinsamen Zaehler von Waschmaschine und Trockner.

Die Zuordnung steckt in attribution.py (reine Logik, testbar ohne Netz).
Hier bleibt: Konfiguration lesen, Influx ueber den WAF abfragen, Mails senden,
Zustand speichern.
"""
import argparse
import json
import os
import smtplib
import ssl
import sys
import time
import http.client
from datetime import datetime, timezone
from urllib.parse import urlsplit
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import attribution as at  # noqa: E402
import notify  # noqa: E402

LOCAL = ZoneInfo("Europe/Berlin")
ISO = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------- Konfiguration

def read_env_file(path):
    values = {}
    p = Path(path)
    if not p.exists():
        return values
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip()
    return values


class Config:
    def __init__(self, values, smtp, mail_to):
        self.org = values.get("INFLUX_ORGID", "")
        self.bucket = values.get("INFLUX_BUCKET", "bucket01")
        self.measurement = values.get("MEASUREMENT", "wama_trockner")
        self.field = values.get("FIELD", "consumption")
        # Schwellen aus der Auswertung von 12 Monaten Messdaten
        # Bis hierher gilt ein Lauf als beendet. Standby und Messspitzen im
        # Leerlauf liegen bei 26-240 W, mit 15 W endete ein Lauf nie.
        self.end_w = float(values.get("END_W", "70"))
        # Darunter ist Standby und Messrauschen (2-240 W), keine Grundlast.
        self.noise_w = float(values.get("NOISE_W", "240"))
        self.base_w = float(values.get("BASE_W", "500"))
        self.burst_w = float(values.get("BURST_W", "1800"))
        self.burst_recent_min = int(values.get("BURST_RECENT_MIN", "15"))
        self.quiet = at.timedelta(minutes=int(values.get("STOP_QUIET_MIN", "20")))
        self.stale = at.timedelta(minutes=int(values.get("STALE_AFTER_MIN", "15")))
        self.poll = int(values.get("POLL_SECONDS", "60"))
        # Ab welcher Pause zwischen zwei Messpunkten ein hoher Wert als neuer
        # Lauf gilt. Muss groesser sein als der Takt des Collectors (5 min) -
        # mit 8 war jeder Messpunkt ein neuer Lauf, der Stoss wurde nie fertig.
        self.run_gap = at.timedelta(minutes=int(values.get("RUN_GAP_MIN", "20")))
        self.waf_host = values.get("WAF_HOST", "127.0.0.1")
        self.waf_port = int(values.get("WAF_PORT", "443"))
        self.ca = values.get("WAF_CA", "/etc/strombote/certs/ca.crt")
        self.cert = values.get("WAF_CERT", "/etc/strombote/certs/mailclaw.crt")
        self.key = values.get("WAF_KEY", "/etc/strombote/certs/mailclaw.key")
        # Direkter Zugriff auf die InfluxDB (ohne WAF). Gesetzt = dieser Weg.
        # Leer = wie bisher ueber die WAF mit mTLS.
        self.influx_url = values.get("INFLUX_URL", "").strip()
        self.influx_token = values.get("INFLUX_TOKEN", "").strip()
        self.tz = LOCAL
        self.smtp = smtp
        self.mail_to = mail_to


# --------------------------------------------------------------------- Influx

def tls_context(cfg):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cfg.ca)
    ctx.load_cert_chain(cfg.cert, cfg.key)
    return ctx


def influx_connection(cfg):
    """Transport zur InfluxDB: direkt per Token oder ueber die WAF per mTLS."""
    if not cfg.influx_url:
        return http.client.HTTPSConnection(cfg.waf_host, cfg.waf_port,
                                           context=tls_context(cfg), timeout=30)
    parts = urlsplit(cfg.influx_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RuntimeError("INFLUX_URL muss wie http://host:port aussehen")
    if not cfg.influx_token:
        raise RuntimeError("INFLUX_URL ist gesetzt, INFLUX_TOKEN fehlt")
    if parts.scheme == "https":
        return http.client.HTTPSConnection(parts.hostname, parts.port or 443,
                                           timeout=30)
    return http.client.HTTPConnection(parts.hostname, parts.port or 8086,
                                      timeout=30)


def query_endpoint(cfg):
    """Pfad und Kopfzeilen passend zum gewaehlten Transport."""
    if cfg.influx_url:
        return ("/api/v2/query?orgID=" + cfg.org,
                {"Content-Type": "application/json",
                 "Authorization": "Token " + cfg.influx_token})
    return ("/influx/api/v2/query?orgID=" + cfg.org,
            {"Content-Type": "application/json"})


def flux_query(cfg, flux):
    body = json.dumps({"query": flux,
                       "dialect": {"annotations": ["datatype", "group", "default"]},
                       "type": "flux"})
    path, headers = query_endpoint(cfg)
    conn = influx_connection(cfg)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        if resp.status != 200:
            raise RuntimeError("HTTP %d: %s" % (resp.status, raw[:200].strip()))
        return raw
    finally:
        conn.close()


def parse_rows(raw):
    rows, header = [], None
    for line in raw.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        cells = line.split(",")
        if header is None or cells == header:
            header = cells
            continue
        rows.append(dict(zip(header, cells)))
    return rows


def fetch_latest(cfg):
    flux = ('from(bucket:"%s") |> range(start:-2h) '
            '|> filter(fn:(r) => r._measurement == "%s" and r._field == "%s") '
            '|> keep(columns:["_time","_value"]) |> last()'
            % (cfg.bucket, cfg.measurement, cfg.field))
    rows = parse_rows(flux_query(cfg, flux))
    if not rows:
        return None
    row = rows[-1]
    return at.strip_z(row["_time"]), float(row["_value"])


# ---------------------------------------------------------------------- Mails

def build_mail(cfg, subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "%s <%s>" % (cfg.smtp.get("SMTP_FROM_NAME", "Strombote"),
                               cfg.smtp.get("SMTP_FROM", ""))
    msg["To"] = ", ".join(cfg.mail_to)
    msg.set_content(body)
    return msg


def send_smtp(cfg, msg):
    host = cfg.smtp["SMTP_HOST"]
    port = int(cfg.smtp.get("SMTP_PORT", "465"))
    user = cfg.smtp.get("SMTP_USER", "")
    password = cfg.smtp.get("SMTP_PASSWORD", "")
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30,
                                  context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
    try:
        if user:
            server.login(user, password)
        server.send_message(msg)
    finally:
        server.quit()


# ------------------------------------------------------------------ Zustand

def load_state(path):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def save_state(path, state):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def cycle(cfg, att, state_path, log):
    latest = fetch_latest(cfg)
    if latest is None:
        log("keine Daten im Zeitfenster")
        return
    ts, value = latest
    age = datetime.now(timezone.utc) - ts
    if age > cfg.stale:
        log("Datenlage unklar: letztes Sample %s (%s alt)" % (ts.strftime(ISO), age))
        return
    for kind, ok, body in att.observe(ts, value):
        log("MAIL %s gesendet=%s\n%s" % (kind, ok, body))
    save_state(state_path, att.state)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Strombote - Verbrauchswaechter")
    ap.add_argument("--config", default="/etc/strombote/env")
    ap.add_argument("--smtp-env", default="/etc/strombote/smtp.env")
    ap.add_argument("--sms-dir", default="/etc/strombote/sms")
    ap.add_argument("--state", default="/var/lib/strombote/state.json")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--replay", help="CSV 'ts,value' im Zeitraffer abspielen")
    args = ap.parse_args(argv)

    def log(msg):
        print("%s  %s" % (datetime.now(timezone.utc).strftime("%H:%M:%S"), msg),
              flush=True)

    values = read_env_file(args.config)
    smtp = read_env_file(args.smtp_env)
    mail_to = [a.strip() for a in values.get("MAIL_TO", "").split(",") if a.strip()]
    cfg = Config(values, smtp, mail_to)
    if not cfg.org:
        log("INFLUX_ORGID fehlt in %s" % args.config)
        return 2
    if not args.dry_run:
        if not mail_to:
            log("MAIL_TO ist leer in %s" % args.config)
            return 2
        missing = [k for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_FROM") if not smtp.get(k)]
        if missing:
            log("SMTP-Konfiguration unvollstaendig in %s: %s fehlt"
                % (args.smtp_env, ", ".join(missing)))
            return 2

    try:
        sms_pos = int(os.environ.get("SMS_TARGET_POSITION", "2"))
    except ValueError:
        sms_pos = 2
    sms = notify.load_config(args.sms_dir, sms_pos)
    if sms is None:
        log("SMS aus: Konfiguration fehlt in %s" % args.sms_dir)

    def sms_for(subject, body):
        if not sms:
            return
        text = notify.sms_text(subject, body)
        if args.dry_run:
            log("DRY-RUN SMS an %s: %s" % (sms["to"], text))
            return
        try:
            notify.send_sms(sms["url"], sms["api_key"], sms["to"], text,
                            from_="Strombote")
            log("SMS %s gesendet" % subject)
        except Exception as exc:
            log("SMS fehlgeschlagen (%s): %s" % (subject, exc))

    def mailer(subject, body):
        if args.dry_run:
            log("DRY-RUN %r\n%s" % (subject, body))
            sms_for(subject, body)
            return True
        msg = build_mail(cfg, subject, body)
        ok = False
        for attempt in range(3):
            try:
                send_smtp(cfg, msg)
                ok = True
                break
            except Exception as exc:
                log("SMTP-Versuch %d fehlgeschlagen: %s" % (attempt + 1, exc))
                time.sleep(2 * (attempt + 1))
        sms_for(subject, body)
        return ok

    state = load_state(args.state)
    att = at.Attribution(cfg, state, mailer)

    if args.replay:
        for line in Path(args.replay).read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            ts_text, value_text = line.split(",")
            for kind, ok, body in att.observe(at.strip_z(ts_text), float(value_text)):
                log("%s ok=%s %s" % (kind, ok, body.replace("\n", " | ")))
        return 0

    if args.once:
        cycle(cfg, att, args.state, log)
        return 0
    while True:
        try:
            cycle(cfg, att, args.state, log)
        except Exception as exc:
            log("Zyklus fehlgeschlagen: %s" % exc)
        time.sleep(cfg.poll)


if __name__ == "__main__":
    sys.exit(main())
