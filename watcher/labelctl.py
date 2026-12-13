#!/usr/bin/env python3
"""labelctl - Etiketten erfassen und die Zuordnung damit messen.

    labelctl add --device trockner --at "12.12.2026 15:00" --program "extra trocken"
    labelctl imap --folder Labels
    labelctl list
    labelctl eval --history /tmp/wama-history.csv
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import labels as lb  # noqa: E402
import evaluate as ev  # noqa: E402
import strombote as sb  # noqa: E402

LABELS = "/var/lib/strombote/labels.csv"


def cmd_add(args):
    when = lb.parse_when(args.at)
    if when is None:
        print("Zeit nicht lesbar: %r (erwartet z.B. 12.12.2026 15:00)" % args.at)
        return 2
    entry = {"when_utc": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "device": {"trockner": "dryer", "dryer": "dryer",
                        "waschmaschine": "wash", "wash": "wash"}[args.device.lower()],
             "kind": args.kind,
             "program": args.program or ""}
    if lb.add(args.labels, entry, source="cli"):
        print("gespeichert:", entry)
        return 0
    print("schon vorhanden")
    return 0


def cmd_list(args):
    rows = lb.load(args.labels)
    if not rows:
        print("keine Etiketten in", args.labels)
        return 0
    for r in rows:
        print("%s  %-5s %-5s %s" % (r["when_utc"], r["device"], r["kind"], r["program"]))
    return 0


def cmd_imap(args):
    values = sb.read_env_file(args.imap_env)
    need = ("IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD")
    missing = [k for k in need if not values.get(k)]
    if missing:
        print("IMAP-Konfiguration unvollstaendig in %s: %s" % (args.imap_env, ", ".join(missing)))
        return 2
    n = lb.import_imap(args.labels, values["IMAP_HOST"], values["IMAP_PORT"],
                       values["IMAP_USER"], values["IMAP_PASSWORD"],
                       folder=args.folder, limit=args.limit)
    print("%d neue Etiketten aus %s" % (n, args.folder))
    return 0


def cmd_eval(args):
    labels = lb.load(args.labels)
    events = ev.replay(args.history)
    return ev.report(events, labels)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Etiketten und Auswertung")
    ap.add_argument("--labels", default=LABELS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="Etikett von Hand setzen")
    a.add_argument("--device", required=True, choices=["trockner", "dryer", "waschmaschine", "wash"])
    a.add_argument("--at", required=True, help="Ortszeit, z.B. '12.12.2026 15:00'")
    a.add_argument("--program", default="")
    a.add_argument("--kind", default="start", choices=["start", "end"])
    a.set_defaults(func=cmd_add)

    li = sub.add_parser("list", help="Etiketten anzeigen")
    li.set_defaults(func=cmd_list)

    im = sub.add_parser("imap", help="Etiketten aus einem Mailordner lesen")
    im.add_argument("--folder", default="INBOX")
    im.add_argument("--limit", type=int, default=200)
    im.add_argument("--imap-env", default="/etc/mailclaw/env")
    im.set_defaults(func=cmd_imap)

    el = sub.add_parser("eval", help="Messreihe gegen Etiketten auswerten")
    el.add_argument("--history", required=True)
    el.set_defaults(func=cmd_eval)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
