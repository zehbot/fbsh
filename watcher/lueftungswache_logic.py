#!/usr/bin/env python3
"""Lueftungswache: meldet Temperaturstuerze an Thermostaten.

Faellt die Temperatur an einem Thermostat innerhalb von 15 Minuten um mehr
als 5 Grad, steckt fast immer ein offenes Fenster dahinter. Die Wache liest
die Messreihen aus der InfluxDB (der Collector schreibt alle 5 Minuten)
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
            stale_after=timedelta(minutes=25), slow_drop_c=None,
            slow_window=None):
    """Temperatursturz eines Thermostats.

    samples: Liste (datetime, celsius).
    Bezugspunkt ist der hoechste Wert im Fenster von `window` vor dem
    JUENGSTEN Messpunkt - nicht vor "jetzt". Der Collector schreibt nur
    alle 5 Minuten; mit "jetzt" wuerde ein Sturz je nach Abfragetakt mal
    erkannt und mal uebersehen.
    Optional (slow_drop_c + slow_window): zweite, langsamere Regel, z. B.
    > 5 Grad in 60 Minuten, fuer langsam offen stehende Fenster.
    level: OK, ALERT, STALE oder NODATA; rule: fast/slow/None.
    """
    def empty(level):
        return {"level": level, "current": None, "reference": None,
                "delta": 0.0, "elapsed": None, "data_age": None,
                "reference_ts": None, "current_ts": None, "rule": None}
    if not samples:
        return empty("NODATA")
    ordered = sorted(samples, key=lambda p: p[0])
    current_ts, current = ordered[-1]
    current = float(current)
    data_age = now - current_ts
    if data_age > stale_after:
        out = empty("STALE")
        out.update({"current": current, "reference": current,
                    "data_age": data_age, "reference_ts": current_ts,
                    "current_ts": current_ts})
        return out

    def max_in(span):
        ref_ts, ref = current_ts, current
        for ts, temp in ordered:
            if ts >= current_ts - span and float(temp) > ref:
                ref_ts, ref = ts, float(temp)
        return ref_ts, ref

    reference_ts, reference = max_in(window)
    delta = reference - current
    fast_delta = delta
    rule = None
    if delta > drop_c:
        rule = "fast"
    elif slow_drop_c is not None and slow_window is not None:
        slow_ts, slow_ref = max_in(slow_window)
        slow_delta = slow_ref - current
        if slow_delta > slow_drop_c:
            reference_ts, reference, delta = slow_ts, slow_ref, slow_delta
            rule = "slow"
    level = "ALERT" if rule else "OK"
    return {"level": level, "current": current, "reference": reference,
            "delta": delta, "elapsed": current_ts - reference_ts,
            "data_age": data_age, "reference_ts": reference_ts,
            "current_ts": current_ts, "rule": rule, "fast_delta": fast_delta}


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
        "Ein solcher Temperaturabfall spricht fuer ein offenes Fenster oder eine",
        "offene Tuer. War das Absicht, ist nichts zu tun. Sonst bitte nachsehen.",
        "",
        "Geprueft: %s" % checked.strftime("%d.%m.%Y %H:%M %Z"),
    ]
    return "\n".join(lines)
