#!/usr/bin/env python3
"""Auswertung: gemessene Zuordnung gegen die Etiketten des Betreibers."""
import csv
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import attribution as at  # noqa: E402
import labels as lb  # noqa: E402


class Cfg:
    noise_w = 240.0
    base_w = 500.0
    burst_w = 1800.0
    burst_recent_min = 15
    end_w = 70.0
    quiet = timedelta(minutes=20)
    tz = timezone.utc


def replay(csv_path, cfg=None):
    """Spielt eine Messreihe durch die Zuordnung und gibt die Mails zurueck."""
    cfg = cfg or Cfg()
    out = []

    def mailer(subject, body):
        out.append({"subject": subject, "body": body})
        return True

    state = {}
    att = at.Attribution(cfg, state, mailer)
    last_ts = [None]

    def observe(ts, value):
        last_ts[0] = ts
        # Zeitstempel an die Mails haengen
        before = len(out)
        att.observe(ts, value)
        for item in out[before:]:
            item["ts"] = ts

    with open(csv_path, newline="") as fh:
        for row in csv.DictReader(fh):
            observe(at.strip_z(row["ts"]), float(row["w"]))
    return out


def device_of_subject(subject):
    s = subject.lower()
    if "beide" in s:
        return {"wash", "dryer"}
    dev = set()
    if "waschmaschine" in s:
        dev.add("wash")
    if "trockner" in s:
        dev.add("dryer")
    return dev


def evaluate(events, labels, window_before=10, window_after=40):
    """Ordnet jedes Start-Etikett dem naechsten passenden Ereignis zu."""
    starts = [e for e in events if "startet" in e["subject"] or "läuft" in e["subject"]]
    result = []
    for lab in labels:
        if lab.get("kind") != "start":
            continue
        t = at.strip_z(lab["when_utc"])
        lo, hi = t - timedelta(minutes=window_before), t + timedelta(minutes=window_after)
        near = [e for e in starts if lo <= e["ts"] <= hi]
        hit = None
        for e in near:
            if lab["device"] in device_of_subject(e["subject"]):
                hit = e
                break
        result.append({
            "label": lab,
            "matched": hit,
            "candidates": near,
        })
    return result


def report(events, labels, out=sys.stdout):
    res = evaluate(events, labels)
    if not res:
        print("keine Start-Etiketten vorhanden", file=out)
        return 0
    ok = sum(1 for r in res if r["matched"])
    wrong = [r for r in res if not r["matched"] and r["candidates"]]
    missed = [r for r in res if not r["matched"] and not r["candidates"]]
    print("Etiketten (Start): %d | erkannt: %d | falsches Gerät: %d | gar nicht: %d"
          % (len(res), ok, len(wrong), len(missed)), file=out)
    for r in wrong:
        lab = r["label"]
        got = ", ".join(sorted({e["subject"] for e in r["candidates"]}))
        print("  %s %s: erwartet %s, gemeldet %s"
              % (lab["when_utc"], lab["program"] or "-", lab["device"], got), file=out)
    for r in missed:
        lab = r["label"]
        print("  %s %s: erwartet %s, nichts gemeldet"
              % (lab["when_utc"], lab["program"] or "-", lab["device"]), file=out)
    return 0 if ok == len(res) else 1
