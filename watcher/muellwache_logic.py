#!/usr/bin/env python3
"""Muellwache: erinnert an Müllabfuhrtermine aus dem ICS-Abfallkalender.

Der Kalender wird als iCalendar exportiert (reso-gmbh.abfallkalender.services).
Geplant ist:
  * taeglich 18:00 Ortszeit: Meldung fuer morgen, wenn morgen Termine sind
  * sonntags 18:00: Wochenuebersicht fuer die naechste Woche (mit morgen-Hinweis)
"""
import re
from datetime import date, datetime, timedelta

WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def unfold(text):
    """ICS-Zeilen zusammenfuehren (CRLF + Leerzeichen/Tab = Fortsetzung)."""
    return (text.replace("\r\n", "\n").replace("\r", "\n")
            .replace("\n ", "").replace("\n\t", ""))


def unescape(value):
    return (value.replace("\\n", " ").replace("\\N", " ")
            .replace("\\,", ",").replace("\\;", ";")
            .replace("\\\\", "\\").strip())


def parse_ics(text):
    """Liefert VEVENTs als dict(date, summary, location), nach Datum sortiert."""
    events = []
    block = None
    for line in unfold(text).splitlines():
        line = line.strip()
        if line == "BEGIN:VEVENT":
            block = []
        elif line == "END:VEVENT":
            if block is not None:
                ev = _parse_event(block)
                if ev is not None:
                    events.append(ev)
            block = None
        elif block is not None:
            block.append(line)
    events.sort(key=lambda e: (e["date"], e["summary"]))
    return events


def _parse_event(lines):
    day = None
    summary = ""
    location = ""
    for line in lines:
        if line.startswith("DTSTART"):
            m = re.search(r":(\d{8})", line)
            if m:
                try:
                    day = datetime.strptime(m.group(1), "%Y%m%d").date()
                except ValueError:
                    day = None
        elif line.startswith("SUMMARY:"):
            summary = unescape(line.split(":", 1)[1])
        elif line.startswith("LOCATION:"):
            location = unescape(line.split(":", 1)[1])
    if day is None or not summary:
        return None
    # Der Kalender schreibt Uhrzeiten wie "09: 00" - fuer die Mail aufraeumen.
    summary = re.sub(r"(\d)\s*:\s*(\d)", r"\1:\2", summary)
    return {"date": day, "summary": summary, "location": location}


def short_name(summary):
    if summary.lower().startswith("sonderabfall"):
        return "Sonderabfall"
    return summary


def fmt_day(day, year=True):
    return "%s, %s" % (WEEKDAYS[day.weekday()],
                       day.strftime("%d.%m.%Y" if year else "%d.%m."))


def events_on(events, day):
    return [e for e in events if e["date"] == day]


def next_week(day):
    """Montag bis Sonntag der Folgewoche."""
    monday = day - timedelta(days=day.weekday()) + timedelta(days=7)
    return monday, monday + timedelta(days=6)


def build_day_mail(events, day):
    """(subject, body) fuer den Abend vorher - oder None, wenn nichts ansteht."""
    hits = events_on(events, day)
    if not hits:
        return None
    names = ", ".join(short_name(e["summary"]) for e in hits)
    subject = "Müllabfuhr morgen: %s" % names
    lines = ["Müllabfuhr morgen (%s):" % fmt_day(day), ""]
    for e in hits:
        lines.append("- %s" % e["summary"])
    if any(not e["summary"].lower().startswith("sonderabfall") for e in hits):
        lines += ["", "Bitte bis 06:00 Uhr bereitstellen."]
    return subject, "\n".join(lines) + "\n"


def build_week_mail(events, today):
    """Wochenuebersicht fuer die kommende Woche (Sonntagslauf)."""
    monday, sunday = next_week(today)
    hits = [e for e in events if monday <= e["date"] <= sunday]
    subject = "Müllabfuhr nächste Woche: %s - %s" % (
        monday.strftime("%d.%m.%Y"), sunday.strftime("%d.%m.%Y"))
    lines = ["Müllabfuhr nächste Woche (%s - %s):" % (
        monday.strftime("%d.%m.%Y"), sunday.strftime("%d.%m.%Y")), ""]
    if not hits:
        lines.append("Keine Abholung in dieser Woche.")
        return subject, "\n".join(lines) + "\n"
    day = monday
    while day <= sunday:
        ev = events_on(hits, day)
        if ev:
            names = ", ".join(short_name(e["summary"]) for e in ev)
            mark = "  (morgen)" if day == today + timedelta(days=1) else ""
            lines.append("%s: %s%s" % (fmt_day(day), names, mark))
        day += timedelta(days=1)
    sonder = [e for e in hits if e["summary"].lower().startswith("sonderabfall")]
    if sonder:
        lines.append("")
        for e in sonder:
            lines.append("%s: %s" % (fmt_day(e["date"]), e["summary"]))
    return subject, "\n".join(lines) + "\n"


def plan_mails(events, today):
    """Welche Mails heute faellig sind: sonntags Wochenuebersicht, sonst Vorabend."""
    if today.weekday() == 6:
        return [build_week_mail(events, today)]
    day_mail = build_day_mail(events, today + timedelta(days=1))
    return [day_mail] if day_mail else []
