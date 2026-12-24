#!/usr/bin/env python3
"""Muellwache - Runner (CronJob, einmal taeglich). Logik: muellwache_logic.py.

    muellwache.py --dry-run
    muellwache.py --today 2027-01-12 --dry-run
"""
import argparse
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, "/opt/strombote")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import strombote as sb
import muellwache_logic as mw

URL = "https://reso-gmbh.abfallkalender.services/php/Kalender-2-ICS.php"
DEFAULT_ORT = "Oberzent"
DEFAULT_OT = "Kortelshütte"


def fetch_ics(ort, ot, year, timeout=30):
    data = urllib.parse.urlencode(
        {"Ort": ort, "Ortsteil": ot, "Jahr": str(year), "art": "1"}).encode()
    req = urllib.request.Request(URL, data=data,
                                 headers={"User-Agent": "muellwache/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError("Kalender antwortet HTTP %d" % resp.status)
        return resp.read().decode("utf-8", "replace")


def build_mail(cfg, subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "%s <%s>" % ("Müllwache", cfg.smtp.get("SMTP_FROM", ""))
    msg["To"] = ", ".join(cfg.mail_to)
    msg.set_content(body)
    return msg


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="/etc/muellwache/env")
    ap.add_argument("--smtp", default="/etc/muellwache/smtp.env")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--today")
    args = ap.parse_args(argv)

    def log(msg):
        print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)

    values = sb.read_env_file(args.config)
    smtp = sb.read_env_file(args.smtp)
    ort = os.environ.get("MUELL_ORT") or values.get("MUELL_ORT", DEFAULT_ORT)
    ot = os.environ.get("MUELL_OT") or values.get("MUELL_OT", DEFAULT_OT)
    mail_to = [a.strip() for a in values.get("MAIL_TO", "").split(",") if a.strip()]
    if not mail_to:
        log("FEHLER: MAIL_TO fehlt")
        return 2
    cfg = sb.Config(values, smtp, mail_to)

    today = date.fromisoformat(args.today) if args.today else datetime.now(cfg.tz).date()

    events = []
    for year in (today.year, today.year + 1):
        try:
            got = mw.parse_ics(fetch_ics(ort, ot, year))
            events += got
            log("Kalender %d: %d Termine" % (year, len(got)))
        except Exception as exc:                      # noqa: BLE001
            if year == today.year:
                raise
            log("Kalender %d nicht geladen (%s) - ignoriert" % (year, exc))

    mails = mw.plan_mails(events, today)
    if not mails:
        log("nichts faellig (%s) - keine Mail" % today.isoformat())
        return 0
    for subject, body in mails:
        if args.dry_run:
            log("DRY-RUN: %s" % subject)
            print(body)
            continue
        try:
            sb.send_smtp(cfg, build_mail(cfg, subject, body))
            log("MAIL: %s" % subject)
        except Exception as exc:                      # noqa: BLE001
            log("MAIL FEHLGESCHLAGEN (%s): %s" % (exc, subject))
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                          # noqa: BLE001
        print("FEHLER: %s" % exc, file=sys.stderr)
        sys.exit(1)
