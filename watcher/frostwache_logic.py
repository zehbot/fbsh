#!/usr/bin/env python3
"""Frostwache: erkennt Stillstand an Kuehl- und Gefriergeraeten.

Ein Kuehlschrank ist im Normalbetrieb stundenweise still - "kein Verbrauch"
allein ist kein Fehler. Die Wache misst deshalb die laengste Pause zwischen
zwei Kompressorlaeufen und vergleicht sie mit dem, was das Geraet in 90 Tagen
Messdaten nie ueberschritten hat.
"""
from datetime import datetime, timedelta, timezone

ISO = "%Y-%m-%dT%H:%M:%SZ"


def strip_z(text):
    t = str(text).strip().rstrip("Z").split(".")[0]
    return datetime.strptime(t, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def hms(delta):
    total = int(delta.total_seconds())
    return "%dh %02dmin" % (total // 3600, (total % 3600) // 60)


class Device:
    def __init__(self, name, label, on_w, warn_h, alarm_h):
        self.name = name
        self.label = label
        self.on_w = on_w
        self.warn = timedelta(hours=warn_h)
        self.alarm = timedelta(hours=alarm_h)


def analyze(device, samples, now, stale_after=timedelta(minutes=45),
            switch=None, present=None):
    """Zustand eines Geraets aus Messpunkten und Schaltzustand.

    samples: Liste (datetime, watt), aufsteigend.
    switch:  1 = Steckdose an, 0 = aus, None = unbekannt
    present: 1 = Geraet erreichbar, 0 = nicht, None = unbekannt
    Rueckgabe: dict(level, silence, data_age, last_active, reason)
    """
    if not samples:
        return {"level": "DEAD", "silence": None, "data_age": None,
                "last_active": None, "reason": "keine Daten"}
    last_ts = samples[-1][0]
    data_age = now - last_ts
    active = [ts for ts, w in samples if w > device.on_w]
    last_active = active[-1] if active else None
    silence = now - last_active if last_active else None

    if data_age > stale_after:
        return {"level": "DEAD", "silence": silence, "data_age": data_age,
                "last_active": last_active, "reason": "keine Messwerte"}
    # Schaltzustand schlaegt Raten: ausgeschaltet ist eindeutig, nicht still.
    if present == 0:
        return {"level": "DEAD", "silence": silence, "data_age": data_age,
                "last_active": last_active, "reason": "Steckdose nicht erreichbar"}
    if switch == 0:
        return {"level": "OFF", "silence": silence, "data_age": data_age,
                "last_active": last_active, "reason": "Steckdose ausgeschaltet"}
    if silence is None:
        return {"level": "ALARM", "silence": None, "data_age": data_age,
                "last_active": None, "reason": "nie gelaufen"}
    if silence >= device.alarm:
        level = "ALARM"
    elif silence >= device.warn:
        level = "WARN"
    else:
        level = "OK"
    return {"level": level, "silence": silence, "data_age": data_age,
            "last_active": last_active, "reason": ""}


def decide(previous, current, now, repeat_after=timedelta(hours=12)):
    """Soll eine Mail raus? previous/current: level-Strings."""
    order = {"OK": 0, "WARN": 1, "OFF": 2, "ALARM": 3, "DEAD": 4}
    if current == "OK":
        return "recovered" if order.get(previous, 0) >= 1 else None
    if current != previous:
        return "raised"
    return None


def should_repeat(state, now, repeat_after=timedelta(hours=12)):
    last = state.get("last_mail")
    if not last:
        return True
    return now - strip_z(last) >= repeat_after


def build_subject(device, level, info):
    if level == "OFF":
        return "%s: Steckdose ist ausgeschaltet" % device.label
    if level == "DEAD":
        return "%s: keine Messwerte" % device.label
    if level == "WARN":
        return "%s laeuft seit %s nicht" % (device.label, hms(info["silence"]))
    return "%s steht seit %s still" % (device.label, hms(info["silence"]))


def build_body(device, level, info, now):
    lines = []
    if level == "OFF":
        lines.append("Die Steckdose meldet sich, ist aber ausgeschaltet.")
        lines.append("")
        lines.append("War das Absicht, ist nichts zu tun. Sonst laeuft das")
        lines.append("Geraet seit dem Ausschalten ohne Kuehlung.")
    elif level == "DEAD":
        lines.append("Seit %s kommen keine Messwerte mehr fuer %s."
                     % (hms(info["data_age"]), device.label))
        lines.append("")
        lines.append("Moegliche Ursachen: Steckdose ohne Strom, Messsteckdose")
        lines.append("offline, oder die Abfrage kommt nicht durch.")
    else:
        lines.append("Letzter Kompressorlauf: %s" %
                     (info["last_active"].strftime("%d.%m. %H:%M") if info["last_active"] else "unbekannt"))
        lines.append("Stillstand: %s" % hms(info["silence"]))
        lines.append("")
        if level == "WARN":
            lines.append("Noch kein Alarm - aber laenger als ueblich. Bei")
            lines.append("Kuehlgeraeten ist nach etwa vier Stunden ohne")
            lines.append("Kuehlung mit Verlust zu rechnen.")
        else:
            lines.append("Der Stillstand liegt ueber allem, was dieses Geraet in")
            lines.append("90 Tagen Messdaten gezeigt hat. Bitte nachsehen:")
            lines.append("Stecker, Sicherung, Tuer geschlossen?")
    lines.append("")
    lines.append("Geprueft: %s" % now.strftime("%d.%m.%Y %H:%M UTC"))
    return "\n".join(lines)


def heartbeat_due(state, now, hour):
    """Einmal pro Tag zur eingestellten Stunde - auch nachgeholt.

    Faellt der Dienst zur Herzschlag-Stunde aus, wird beim naechsten
    Durchlauf nachgeholt, sofern der letzte Herzschlag mehr als 20 Stunden
    her ist. Ohne das waere ein Neustart um 9 Uhr ein stiller Tag.
    """
    last = state.get("heartbeat_date")
    today = now.strftime("%Y-%m-%d")
    if last == today:
        return False
    if now.hour < hour:
        return False
    return True


def day_stats(samples, now):
    """Verbrauch und Laufzeit der letzten 24 Stunden."""
    cutoff = now - timedelta(hours=24)
    recent = [(ts, w) for ts, w in samples if ts >= cutoff]
    kwh = sum(w for _, w in recent) * 5 / 60 / 1000
    runs = 0
    prev = False
    for _, w in recent:
        on = w > 5
        if on and not prev:
            runs += 1
        prev = on
    return {"kwh": kwh, "runs": runs, "points": len(recent)}


def build_heartbeat(devices, infos, stats, now):
    """Tagesbericht: was die Wache gesehen hat und dass sie lebt."""
    lines = ["Tagesbericht der Frostwache.", ""]
    for dev in devices:
        info = infos[dev.name]
        st = stats[dev.name]
        if info["silence"] is not None:
            still = "letzter Lauf vor %s" % hms(info["silence"])
        else:
            still = "kein Lauf gesehen"
        lines.append("%s: %s, %s" % (dev.label, info["level"], still))
        lines.append("  %d Laeufe, %.2f kWh in 24 h, %d Messpunkte"
                     % (st["runs"], st["kwh"], st["points"]))
    lines.append("")
    lines.append("Diese Mail kommt einmal am Tag. Bleibt sie aus, hat die")
    lines.append("Wache selbst ein Problem - dann im k3s nachsehen (Namespace fbsh):")
    lines.append("kubectl -n fbsh logs deploy/frostwache --tail=50")
    lines.append("kubectl -n fbsh get pods -l app=frostwache")
    lines.append("")
    lines.append("Stand: %s" % now.strftime("%d.%m.%Y %H:%M UTC"))
    return "\n".join(lines)
