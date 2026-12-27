#!/usr/bin/env python3
"""Lueftungswache - Runner. Die Logik steckt in lueftungswache_logic.py.

    lueftungswache.py --once --dry-run     # rechnen, nichts senden
    lueftungswache.py --loop               # Dienstbetrieb (POLL_SECONDS)
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/opt/strombote")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import strombote as sb              # noqa: E402
import lueftungswache_logic as lw   # noqa: E402

STATE = "/var/lib/lueftungswache/state.json"


def load_state(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2))
    p.chmod(0o600)


# Thermostate, exakt die Messnamen in der InfluxDB (Bucket mit Feld temp).
DEFAULT_THERMOSTATS = [
    "Arbeitszimmer01", "BadOben01", "BadUnten01", "Entree", "Esszimmer01",
    "KinderzimmerOst01", "KinderzimmerWest01", "Kueche01", "Schlafzimmer",
    "Wohnzimmer01",
]


def device_config(values):
    raw = values.get("THERMOSTATS", "").strip()
    names = [n.strip() for n in raw.split(",") if n.strip()] if raw else DEFAULT_THERMOSTATS
    return [lw.Device(n) for n in names]


def fetch(cfg, devices, hours):
    """Temperaturreihen aller Thermostate in EINER Abfrage."""
    parts = " or ".join(
        'r._measurement=="%s"' % d.name.replace("\\", "\\\\").replace('"', '\\"')
        for d in devices)
    flux = ('from(bucket:"%s") |> range(start:-%dh) '
            '|> filter(fn:(r)=> r._field=="temp" and (%s)) '
            '|> keep(columns:["_time","_measurement","_value"])') % (cfg.bucket, hours, parts)
    rows = [r for r in sb.parse_rows(sb.flux_query(cfg, flux)) if isinstance(r, dict)]
    out = {}
    for row in rows:
        try:
            ts = lw.strip_z(row["_time"])
            temp = float(row["_value"])
            name = row["_measurement"]
        except (KeyError, ValueError):
            continue
        out.setdefault(name, []).append((ts, temp))
    return out


def cycle(cfg, state_path, values, dry_run=False, log=print):
    now = datetime.now(timezone.utc)
    state = load_state(state_path)
    devices = device_config(values)
    if not devices:
        log("FEHLER: THERMOSTATS ist leer")
        return 0
    drop_c = float(values.get("DROP_C", "3.0"))
    window = timedelta(minutes=int(values.get("WINDOW_MIN", "15")))
    slow_drop_c = float(values.get("SLOW_DROP_C", "5.0"))
    slow_window = timedelta(minutes=int(values.get("SLOW_WINDOW_MIN", "60")))
    stale = timedelta(minutes=int(values.get("STALE_AFTER_MIN", "25")))
    hours = int(values.get("LOOKBACK_HOURS", "2"))
    rows = fetch(cfg, devices, hours)
    sent = 0

    for dev in devices:
        samples = sorted(rows.get(dev.name, []))
        info = lw.analyze(samples, now, drop_c, window, stale,
                          slow_drop_c=slow_drop_c, slow_window=slow_window)
        prev = state.get(dev.name, {})
        action = lw.decide(prev, info, drop_c)
        log("%-20s %-5s temp=%s ref=%s delta=%s%s%s" % (
            dev.name, info["level"],
            lw.fmt_c(info["current"]) if info["current"] is not None else "-",
            lw.fmt_c(info["reference"]) if info["reference"] is not None else "-",
            lw.fmt_c(info["delta"]),
            " alter=%s" % lw.minutes(info["data_age"]) if info["data_age"] is not None else "",
            " rule=%s" % info["rule"] if info.get("rule") else ""))
        entry = state.setdefault(dev.name, {})
        if action == "raised":
            subject = lw.build_subject(dev, info)
            body = lw.build_body(dev, info, now, cfg.tz)
            ok = False
            if dry_run:
                log("  DRY-RUN Mail: %s" % subject)
                log("  " + body.replace("\n", "\n  "))
            else:
                try:
                    sb.send_smtp(cfg, sb.build_mail(cfg, subject, body))
                    ok = True
                    sent += 1
                    log("  MAIL: %s" % subject)
                except Exception as exc:              # noqa: BLE001
                    log("  MAIL FEHLGESCHLAGEN (%s): %s" % (exc, subject))
            if ok:
                entry["alerted"] = True
                entry["alerted_at"] = now.strftime(lw.ISO)
        elif action == "cleared":
            entry["alerted"] = False
            entry["cleared_at"] = now.strftime(lw.ISO)
            log("  wieder normal")
        entry["delta"] = round(info["delta"], 2)

    if not dry_run:
        save_state(state_path, state)
    return sent


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="/etc/lueftungswache/env")
    ap.add_argument("--smtp", default="/etc/lueftungswache/smtp.env")
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    values = sb.read_env_file(args.config)
    # Prozess-Env schlaegt die Datei - der Pod teilt sich die frostwache-env,
    # braucht aber den Temperatur-Bucket statt des Verbrauchs-Buckets.
    for key in ("INFLUX_BUCKET", "THERMOSTATS", "POLL_SECONDS", "WINDOW_MIN",
                "DROP_C", "SLOW_DROP_C", "SLOW_WINDOW_MIN", "STALE_AFTER_MIN",
                "LOOKBACK_HOURS"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    smtp = sb.read_env_file(args.smtp)
    mail_to = [a.strip() for a in values.get("MAIL_TO", "").split(",") if a.strip()]
    cfg = sb.Config(values, smtp, mail_to)

    def log(msg):
        print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)

    if args.once or args.dry_run:
        return 0 if cycle(cfg, args.state, values, args.dry_run, log) >= 0 else 1

    poll = int(values.get("POLL_SECONDS", "300"))
    while True:
        try:
            cycle(cfg, args.state, values, False, log)
        except Exception as exc:                      # noqa: BLE001
            log("FEHLER: %s" % exc)
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())
