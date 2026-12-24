#!/usr/bin/env python3
"""Lueftungswache: meldet Temperaturstuerze an Thermostaten.

Faellt die Temperatur an einem Thermostat innerhalb von 15 Minuten um mehr
als 5 Grad, steckt fast immer ein offenes Fenster dahinter. Die Wache liest
die Messreihen aus der InfluxDB (der Collector schreibt alle 10 Minuten)
und schickt einmal pro Sturz eine Mail.
"""
from datetime import datetime, timedelta, timezone

ISO = "%Y-%m-%dT%H:%M:%SZ"


def strip_z(text):
    t = str(text).strip().rstrip("Z").split(".")[0]
    return datetime.strptime(t, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def fmt_c(value):
    """21.5 -> '21,5' (deutsches Komma)."""
    return ("%.1f" % value).replace(".", ",")


def minutes(delta):
    if delta is None:
        return 0
    return int(round(delta.total_seconds() / 60.0))


class Device:
    def __init__(self, name, label=None):
        self.name = name
        self.label = label or name


def analyze(samples, now, drop_c=5.0, window=timedelta(minutes=15),
            stale_after=timedelta(minutes=25)):
    """Temperatursturz eines Thermostats.

    samples: Liste (datetime, celsius).
    Bezugspunkt ist der hoechste Wert im Fenster von `window` vor dem
    JUENGSTEN Messpunkt - nicht vor "jetzt". Der Collector schreibt nur
    alle 10 Minuten; mit "jetzt" wuerde ein Sturz je nach Abfragetakt mal
    erkannt und mal uebersehen.
    Rueckgabe: dict(level, current, reference, delta, elapsed, data_age)
    level: OK, ALERT, STALE oder NODATA.
    """
    if not samples:
        return {"level": "NODATA", "current": None, "reference": None,
                "delta": 0.0, "elapsed": None, "data_age": None,
                "reference_ts": None, "current_ts": None}
    ordered = sorted(samples, key=lambda p: p[0])
    current_ts, current = ordered[-1]
    current = float(current)
    data_age = now - current_ts
    if data_age > stale_after:
        return {"level": "STALE", "current": current, "reference": current,
                "delta": 0.0, "elapsed": None, "data_age": data_age,
                "reference_ts": current_ts, "current_ts": current_ts}
    reference_ts, reference = current_ts, current
    for ts, temp in ordered:
        if ts >= current_ts - window and float(temp) > reference:
            reference_ts, reference = ts, float(temp)
    delta = reference - current
    level = "ALERT" if delta > drop_c else "OK"
    return {"level": level, "current": current, "reference": reference,
            "delta": delta, "elapsed": current_ts - reference_ts,
            "data_age": data_age, "reference_ts": reference_ts,
            "current_ts": current_ts}


def decide(prev, info, drop_c=5.0, reset_margin=1.0):
    """'raised' = Mail schicken, 'cleared' = Alarmzustand loeschen, sonst None.

    Einmal pro Sturz eine Mail. Zurueckgesetzt wird erst, wenn der Abfall
    deutlich unter die Schwelle faellt (Huellkurve), damit ein Wert, der
    knapp um die Schwelle pendelt, nicht mehrfach mailt.
    """
    alerted = bool(prev.get("alerted"))
    if info["level"] == "ALERT":
        return "raised" if not alerted else None
    if alerted and info["level"] == "OK" and info["delta"] <= drop_c - reset_margin:
        return "cleared"
    return None


def build_subject(dev, info):
    return "Lüftungswächter: %s %s °C in %d min" % (
        dev.label, fmt_c(-info["delta"]), minutes(info["elapsed"]))


def build_body(dev, info, now, tz=None):
    def local(ts):
        dt = ts.astimezone(tz) if tz is not None else ts
        return dt.strftime("%d.%m. %H:%M")

    checked = now.astimezone(tz) if tz is not None else now
    lines = [
        "Temperatursturz am Thermostat %s." % dev.label,
        "",
        "Vorher:  %s °C (%s)" % (fmt_c(info["reference"]), local(info["reference_ts"])),
        "Jetzt:   %s °C (%s)" % (fmt_c(info["current"]), local(info["current_ts"])),
        "Abfall:  %s °C in %d min" % (fmt_c(info["delta"]), minutes(info["elapsed"])),
        "",
        "Ein so schneller Abfall spricht fuer ein offenes Fenster oder eine",
        "offene Tuer. War das Absicht, ist nichts zu tun. Sonst bitte nachsehen.",
        "",
        "Geprueft: %s" % checked.strftime("%d.%m.%Y %H:%M %Z"),
    ]
    return "\n".join(lines)
