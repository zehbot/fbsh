#!/usr/bin/env python3
"""Frostwache - Runner. Die Logik steckt in frostwache_logic.py.

    frostwache.py --once --dry-run     # rechnen, nichts senden
    frostwache.py --loop               # Dienstbetrieb (POLL_SECONDS)
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/opt/strombote")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import strombote as sb          # noqa: E402
import frostwache_logic as fw   # noqa: E402

STATE = "/var/lib/frostwache/state.json"


def device_config():
    return [
        # name, Label, Einschaltschwelle, Vorwarnung, Alarm
        fw.Device("kuehlschrank_oben", "Kuehlschrank", 5.0, 3, 6),
        fw.Device("gefrierschrank", "Gefrierschrank", 10.0, 3, 5),
    ]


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


def fetch(cfg, measurement, hours=48):
    """Alle Felder einer Messung: consumption, state, present."""
    flux = ('from(bucket:"%s") |> range(start:-%dh) '
            '|> filter(fn:(r)=> r._measurement=="%s") '
            '|> keep(columns:["_time","_field","_value"])') % (cfg.bucket, hours, measurement)
    rows = [r for r in sb.parse_rows(sb.flux_query(cfg, flux)) if isinstance(r, dict)]
    return [(fw.strip_z(r["_time"]), r["_field"], float(r["_value"])) for r in rows]


def split(rows, field):
    return sorted((ts, v) for ts, f, v in rows if f == field)


def latest(series, now, limit=timedelta(minutes=45)):
    """Letzter Wert einer Reihe - nur wenn er frisch genug ist."""
    if not series:
        return None
    ts, value = series[-1]
    return int(value) if now - ts <= limit else None


def cycle(cfg, state_path, dry_run=False, log=print, heartbeat_hour=8, heartbeat=True):
    now = datetime.now(timezone.utc)
    state = load_state(state_path)
    devices = device_config()
    raw = {d.name: fetch(cfg, d.name) for d in devices}
    data = {name: split(rows, cfg.field) for name, rows in raw.items()}
    switches = {name: latest(split(rows, "state"), now) for name, rows in raw.items()}
    presents = {name: latest(split(rows, "present"), now) for name, rows in raw.items()}
    sent = 0
    infos = {}
    stats = {}

    for dev in devices:
        info = fw.analyze(dev, data[dev.name], now,
                          switch=switches.get(dev.name),
                          present=presents.get(dev.name))
        infos[dev.name] = info
        stats[dev.name] = fw.day_stats(data[dev.name], now)
        prev = state.get(dev.name, {})
        prev_level = prev.get("level", "OK")
        action = fw.decide(prev_level, info["level"], now)

        repeat = False
        if info["level"] in ("WARN", "ALARM", "DEAD") and action is None:
            repeat = fw.should_repeat(prev, now)

        log("%-18s %-5s still=%s daten=%s state=%s %s" % (
            dev.name, info["level"],
            fw.hms(info["silence"]) if info["silence"] else "-",
            fw.hms(info["data_age"]) if info["data_age"] else "-",
            switches.get(dev.name), info["reason"]))

        if action == "recovered":
            subject = "%s läuft wieder" % dev.label
            body = ("Der Stillstand ist vorbei.\n\nLetzter Lauf: %s" %
                    (info["last_active"].strftime("%d.%m. %H:%M") if info["last_active"] else "-"))
        elif action == "raised" or repeat:
            subject = fw.build_subject(dev, info["level"], info)
            body = fw.build_body(dev, info["level"], info, now)
        else:
            state.setdefault(dev.name, {}).update({
                "level": info["level"],
                "last_active": info["last_active"].strftime(fw.ISO) if info["last_active"] else None,
            })
            continue

        if dry_run:
            log("  DRY-RUN Mail: %s" % subject)
        else:
            # send_smtp() gibt bei Erfolg None zurueck und wirft bei Fehlern -
            # ein Wahrheitswert taugt hier nicht als Erfolgsprobe.
            try:
                sb.send_smtp(cfg, sb.build_mail(cfg, subject, body))
                sent += 1
                log("  MAIL: %s" % subject)
            except Exception as exc:                  # noqa: BLE001
                log("  MAIL FEHLGESCHLAGEN (%s): %s" % (exc, subject))

        state.setdefault(dev.name, {}).update({
            "level": info["level"],
            "last_active": info["last_active"].strftime(fw.ISO) if info["last_active"] else None,
            "last_mail": now.strftime(fw.ISO),
        })

    # Herzschlag nach Ortszeit, nicht nach UTC: 8 Uhr soll 8 Uhr sein.
    hb_now = now.astimezone(cfg.tz) if hasattr(cfg, "tz") else now
    if heartbeat and fw.heartbeat_due(state, hb_now, heartbeat_hour):
        subject = "Frostwache: Tagesbericht"
        body = fw.build_heartbeat(devices, infos, stats, hb_now)
        if dry_run:
            log("  DRY-RUN Herzschlag: %s" % subject)
        else:
            try:
                sb.send_smtp(cfg, sb.build_mail(cfg, subject, body))
                sent += 1
                log("  MAIL: %s" % subject)
            except Exception as exc:                  # noqa: BLE001
                log("  HERZSCHLAG FEHLGESCHLAGEN (%s)" % exc)
        state["heartbeat_date"] = hb_now.strftime("%Y-%m-%d")
        state["last_heartbeat"] = now.strftime(fw.ISO)

    if not dry_run:
        save_state(state_path, state)
    return sent


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="/etc/frostwache/env")
    ap.add_argument("--smtp", default="/etc/frostwache/smtp.env")
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    values = sb.read_env_file(args.config)
    smtp = sb.read_env_file(args.smtp)
    mail_to = [a.strip() for a in values.get("MAIL_TO", "").split(",") if a.strip()]
    cfg = sb.Config(values, smtp, mail_to)

    def log(msg):
        print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)

    hb_hour = int(values.get("HEARTBEAT_HOUR", "8"))
    hb_on = values.get("HEARTBEAT_ENABLED", "1") not in ("0", "no", "false")

    if args.once or args.dry_run:
        return 0 if cycle(cfg, args.state, args.dry_run, log, hb_hour, hb_on) >= 0 else 1

    poll = int(values.get("POLL_SECONDS", "300"))
    while True:
        try:
            cycle(cfg, args.state, False, log, hb_hour, hb_on)
        except Exception as exc:                      # noqa: BLE001
            log("FEHLER: %s" % exc)
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())
