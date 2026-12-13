#!/usr/bin/env python3
"""Etiketten: der Betreiber sagt, was er gestartet hat.

Zweck: die Zuordnung im Strombote (Waschmaschine vs Trockner) gegen die
Wahrheit messen und die Schwellen eichen.

Betreff-Format, tolerant gelesen:

    Trockner start 12.12.2026 15:00 programm extra trocken
    Waschmaschine start 2026-12-12 15:00 programm 30 grad
    Trockner ende 12.12.2026 17:30

Gespeichert wird eine CSV; jede Zeile ist eine Aussage des Betreibers.
"""
import csv
import re
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ["when_utc", "device", "kind", "program", "source", "message_id"]

DEVICES = {"waschmaschine": "wash", "waschmaschine:": "wash",
           "trockner": "dryer", "trockner:": "dryer"}

# Zwei Schreibweisen sind gewachsen: die dokumentierte Kurzform
#   Trockner start 12.12.2026 15:00 programm extra trocken
# und die Form, die der Betreiber tatsaechlich tippt
#   Trockner gestartet 14:55 Programm Baumwolle Extra trocken
# Ohne Datum gilt der Tag der Mail.
SUBJECT_RE = re.compile(
    r"^\s*(?P<device>waschmaschine|trockner)\s+"
    r"(?P<kind>startet|gestartet|start|ende|beendet|fertig)\s+"
    r"(?P<when>(?:\d{1,2}\.\d{1,2}\.\d{4}\s+|\d{4}-\d{2}-\d{2}[T ])?"
    r"\d{1,2}:\d{2}(?::\d{2})?)"
    r"(?:\s*,?\s*programm\s*:?\s*(?P<program>.+))?"
    r"(?:\s+.*)?\s*$",
    re.I,
)

KIND = {"start": "start", "startet": "start", "gestartet": "start",
        "ende": "end", "beendet": "end", "fertig": "end"}


def parse_subject(text, default_date=None):
    """Betreff -> dict oder None. Kein Raten: was nicht passt, passt nicht.

    default_date ist der Empfangszeitpunkt der Mail (Ortszeit): fehlt im
    Betreff das Datum, gilt dessen Tag.
    """
    m = SUBJECT_RE.match(text or "")
    if not m:
        return None
    when = parse_when(m.group("when"), default_date)
    if when is None:
        return None
    return {
        "when_utc": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "device": DEVICES.get(m.group("device").lower(), ""),
        "kind": KIND[m.group("kind").lower()],
        "program": (m.group("program") or "").strip(),
    }


def parse_when(text, default_date=None):
    text = text.strip().replace("T", " ")
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
        except ValueError:
            continue
        # Eingabe ist Ortszeit des Betreibers
        from zoneinfo import ZoneInfo
        return naive.replace(tzinfo=ZoneInfo("Europe/Berlin")).astimezone(timezone.utc)
    # nur Uhrzeit: Datum kommt von der Mail
    if default_date is not None:
        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                part = datetime.strptime(text, fmt)
            except ValueError:
                continue
            local = default_date.replace(hour=part.hour, minute=part.minute,
                                         second=part.second, microsecond=0)
            return local.astimezone(timezone.utc)
    return None


def _mail_date(msg):
    """Empfangszeit der Mail in Ortszeit - Tagesdatum fuer Betreffs ohne Datum."""
    from email.utils import parsedate_to_datetime
    from zoneinfo import ZoneInfo
    try:
        dt = parsedate_to_datetime(msg.get("Date", ""))
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Europe/Berlin"))


def load(path):
    p = Path(path)
    if not p.exists():
        return []
    with p.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def add(path, entry, source="cli", message_id=""):
    """Idempotent ueber message_id, sonst immer anhaengen."""
    rows = load(path)
    if message_id and any(r.get("message_id") == message_id for r in rows):
        return False
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow({"when_utc": entry["when_utc"], "device": entry["device"],
                    "kind": entry["kind"], "program": entry["program"],
                    "source": source, "message_id": message_id})
    return True


SEARCH_TERMS = ("Trockner start", "Trockner gestartet",
                "Waschmaschine start", "Waschmaschine gestartet",
                "Trockner fertig", "Waschmaschine fertig")


def import_imap(path, host, port, user, password, folder="INBOX", limit=200):
    """Liest Betreffzeilen aus einem Ordner, ohne Mails als gelesen zu markieren.

    Gesucht wird nach Betreff, nicht nach "ungelesen": der Mailbote des
    Agenten markiert Mails als gelesen, die Etiketten muessen aber auch dann
    noch ankommen. Doppelte werden ueber die Message-ID aussortiert.
    """
    import imaplib
    import email
    from email.header import decode_header, make_header
    import ssl as _ssl

    conn = imaplib.IMAP4_SSL(host, int(port), ssl_context=_ssl.create_default_context())
    added = 0
    try:
        conn.login(user, password)
        conn.select(folder, readonly=True)
        found = set()
        for term in SEARCH_TERMS:
            typ, data = conn.search(None, "SUBJECT", '"%s"' % term)
            if typ == "OK" and data and data[0]:
                found.update(data[0].split())
        uids = sorted(found, key=lambda b: int(b))[-limit:]
        for uid in uids:
            typ, raw = conn.fetch(uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE MESSAGE-ID)])")
            if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                continue
            msg = email.message_from_bytes(raw[0][1])
            subject = str(make_header(decode_header(msg.get("Subject", ""))))
            parsed = parse_subject(subject, _mail_date(msg))
            if not parsed:
                continue
            if add(path, parsed, source="mail", message_id=(msg.get("Message-ID") or "").strip()):
                added += 1
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return added
