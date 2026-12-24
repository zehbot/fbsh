#!/usr/bin/env python3
"""Zuordnung Waschmaschine / Trockner an einem gemeinsamen Zaehler.

Ein Messpunkt sieht die Summe beider Geraete. Die Trennung stuetzt sich auf
zwei Merkmale, die aus einem Jahr Messdaten stammen (siehe STRATEGIE.md):

  base  = 25. Perzentil der Werte unterhalb des Medians  -> Dauerlaeufer
  peak  = Maximum                                        -> Heizstoss

Trockner: konstant ~700 W.  Waschmaschine: Stoesse ~2200 W, dazwischen ~100 W.
Beide: Heizstoss auf der Trocknerlast (Summe ~2900 W).

Die Logik hier ist rein: sie bekommt Zeit und Leistung, gibt Mails zurueck.
Alles Netz- und Mailseitige bleibt beim Aufrufer.
"""
from datetime import datetime, timedelta, timezone

ISO = "%Y-%m-%dT%H:%M:%SZ"

# Dauer eines Messpunkts (s), falls sie nicht aus dem Zeitstempel-Abstand kommt
# (erster Punkt eines Laufs, oder der Collector war lange weg). Der
# fbsh-Collector schreibt seit 24.12.2026 wieder alle 5 Minuten
# (13.12.-24.12.2026: 10 Minuten).
SAMPLE_SECONDS_DEFAULT = 300.0
MAX_SAMPLE_GAP = 1800.0


def strip_z(text):
    t = text.strip().rstrip("Z").split(".")[0]
    return datetime.strptime(t, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def percentile(values, q):
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(int(len(s) * q), len(s) - 1)]


def median(values):
    return percentile(values, 0.5)


def signals(samples, ceiling=None, floor=None):
    """base und peak eines Laufs.

    base ist das 25. Perzentil der Werte zwischen Rauschboden und Stossgrenze.
    Unter der Stossgrenze, weil eine lange Heizphase der Waschmaschine sonst
    als Dauerlaeufer (Trockner) durchginge. Ueber dem Rauschboden, weil
    Standby und Messspitzen (2-240 W) sonst die Grundlast nach unten ziehen
    und ein Trockner mit 574 W nicht mehr als Dauerlaeufer gilt.
    """
    vals = [v for _, v in samples]
    if not vals:
        return 0.0, 0.0
    low = [v for v in vals
           if (ceiling is None or v < ceiling) and (floor is None or v > floor)]
    return (percentile(low, 0.25) if low else 0.0), max(vals)


def hms(delta):
    total = int(delta.total_seconds())
    return "%02d:%02d:%02d" % (total // 3600, (total % 3600) // 60, total % 60)


class Attribution:
    """Zustandsautomat ueber vier Zustaende: IDLE, WASH, DRYER, BOTH."""

    def __init__(self, cfg, state, mailer):
        self.cfg = cfg
        self.state = state
        self.mailer = mailer
        self._defaults()

    def _defaults(self):
        st = self.state
        if st.get("state") not in ("IDLE", "WASH", "DRYER", "BOTH"):
            # Altbestand aus frueheren Versionen oder kaputte Datei: sauber
            # anfangen, statt in einem unbekannten Zustand zu haengen.
            st.clear()
        st.setdefault("state", "IDLE")
        st.setdefault("start", None)
        st.setdefault("samples", [])
        st.setdefault("bursts", [])
        st.setdefault("high_streak", 0)
        st.setdefault("run_peak", 0.0)
        st.setdefault("low_since", None)
        st.setdefault("wash_start", None)
        st.setdefault("dryer_start", None)
        st.setdefault("wash_kwh", 0.0)
        st.setdefault("dryer_kwh", 0.0)
        st.setdefault("last_sample", None)
        st.setdefault("last_value", None)
        if st["state"] == "IDLE":
            # Nach einem Neustart im Leerlauf ist ein ALTER Puffer wertlos: er
            # stammt aus einem Lauf von vorgestern. Ein frischer Lauf (Start
            # vor weniger als 30 Minuten) wird behalten, sonst verliert jeder
            # Neustart mitten im Programm den Startzeitpunkt.
            fresh = False
            if st.get("start"):
                try:
                    fresh = (datetime.now(timezone.utc) - strip_z(st["start"])) < timedelta(minutes=30)
                except Exception:
                    fresh = False
            if not fresh:
                st["start"] = None
                st["samples"] = []
                st["bursts"] = []
                st["low_since"] = None
                st["run_peak"] = 0.0
                st["high_streak"] = 0

    def _end_w(self):
        """Bis zu dieser Leistung gilt ein Lauf als beendet.

        Standby der Maschinen und Messspitzen im Leerlauf gehen bis ~240 W;
        mit der alten Grenze von 15 W endete ein Lauf nie, weil fast immer ein
        Sample darueber lag (12.12.: 40 W und 240 W zwischen den Programmen).
        """
        return getattr(self.cfg, "end_w", 100.0)

    def _noise_w(self):
        """Bis hierher ist es Standby und Messrauschen, keine Grundlast."""
        return getattr(self.cfg, "noise_w", 240.0)

    def _run_gap(self):
        """Ab welcher Pause ein hoher Wert als neuer Lauf gilt."""
        return getattr(self.cfg, "run_gap", timedelta(minutes=8))

    # ------------------------------------------------------------- Merkmale
    def _buffer(self):
        return [(strip_z(t), v) for t, v in self.state["samples"]]

    def _classify(self, ts):
        # Nur die letzte Stunde betrachten: ein Trockner, der langsam
        # hochrampt, wuerde sonst erst nach einer Stunde erkannt, weil die
        # alten niedrigen Werte das Perzentil unten halten. Nach Zeit filtern,
        # nicht nach Anzahl - die Messreihe hat keine feste Taktung.
        cutoff = ts - timedelta(minutes=60)
        window = [s for s in self._buffer() if s[0] >= cutoff]
        base, peak = signals(window, ceiling=self.cfg.burst_w,
                            floor=self._noise_w())
        # Ein einzelner Messpunkt ueber der Grundlastschwelle ist noch keine
        # Dauerlast: am 12.12. machte ein 538-W-Sample um 13:00 einen
        # Phantom-Trockner samt "fertig" 50 Minuten spaeter.
        elevated = len([1 for _, v in window if v >= self.cfg.base_w])
        run_minutes = (ts - strip_z(self.state["start"])).total_seconds() / 60.0
        bursts = self.state["bursts"]
        # Startspitzen des Trockners zaehlen nicht: erst nach 30 Minuten oder
        # wenn zwei getrennte Stoesse vorliegen.
        streak = self.state.get("high_streak", 0)
        run_peak = self.state.get("run_peak", 0.0)
        # Ein einzelner Stoss zaehlt erst, wenn er anhaelt: ein 30-Grad-Programm
        # heizt 20 Minuten durch und hat nur eine steigende Flanke. Dann gibt es
        # keine zweite Flanke und ohne Dauer-Kriterium nie eine Startmail.
        qualified = len(bursts) >= 2 or run_minutes >= 30 or streak >= 3
        # Ein Stoss zaehlt nur, wenn er FRISCH ist. Sonst wuerde die
        # Startspitze eines Trockners nach 30 Minuten als Waschheizung gelten,
        # die es laengst nicht mehr gibt.
        recent = self._recent_burst(ts, self.cfg.burst_recent_min)
        return {
            "base": base,
            "peak": peak,
            "continuous": base >= self.cfg.base_w and elevated >= 2,
            # frisch: belegt, dass gerade geheizt wird (fuer BOTH)
            "burst_recent": (peak >= self.cfg.burst_w or run_peak >= self.cfg.burst_w) \
                and qualified and (recent or streak >= 3),
            # irgendwann im Lauf: reicht fuer die Waschmaschine allein.
            # Schnellpfad: Stoss und danach NICHTS - ein Trockner haette
            # spaetestens nach 15 Minuten seine Grundlast aufgebaut.
            "burst": run_peak >= self.cfg.burst_w
                     and (qualified or (run_minutes >= 15 and base < self._noise_w())),
        }

    # ---------------------------------------------------------------- Mails
    def _mail(self, subject, body, events, kind):
        ok = self.mailer(subject, body)
        events.append((kind, ok, body))
        return ok

    def _stamp(self, ts):
        return ts.astimezone(self.cfg.tz).strftime("%d.%m.%Y %H:%M")

    # ------------------------------------------------------------ Beobachtung
    def observe(self, ts, value):
        st = self.state
        events = []
        key = ts.strftime(ISO)
        if st["last_sample"] == key:
            return events          # dasselbe Sample schon verarbeitet
        prev_key = st["last_sample"]
        prev_value = st["last_value"]
        st["last_sample"] = key
        st["last_value"] = value
        dt = self._sample_seconds(prev_key, ts)

        # --- Laufende oder beginnende Aktivitaet
        if value > self._end_w():
            st["low_since"] = None
            # Ein neuer Lauf beginnt, wenn noch keiner laeuft ODER der letzte
            # Messpunkt zu lange her ist. Sonst haengt der Puffer eines alten
            # Laufs am neuen und die Grundlast wird falsch gerechnet (genau das
            # liess am 12.12. den Trockner unerkannt).
            gap = None
            if st["start"] and prev_key:
                gap = ts - strip_z(prev_key)
            # Neuer Lauf, wenn noch keiner laeuft oder die Daten zu weit
            # auseinander liegen. Sonst haengt der Puffer eines alten Laufs am
            # neuen. Standby-Werte sind im Merkmal selbst ausgefiltert.
            if st["state"] == "IDLE" and (st["start"] is None or gap is None
                                          or gap > self._run_gap()):
                st["start"] = key
                st["samples"] = []
                st["bursts"] = []
                st["wash_kwh"] = 0.0
                st["dryer_kwh"] = 0.0
                st["high_streak"] = 0
                st["run_peak"] = 0.0
            self._append(ts, value)
            was_idle = st["state"] == "IDLE"
            if not was_idle:
                self._account(value, dt)
            events += self._transitions(ts)
            if was_idle and st["state"] in ("WASH", "DRYER", "BOTH"):
                # Der Uebergang hat den Lauf erkannt (fruehestens beim zweiten
                # hohen Sample). Die Proben davor - auch der erste Heizstoss -
                # waren noch nicht gebucht und fehlten im Verbrauch
                # (19.12.2026: 0.29 statt 1.15 kWh).
                self._account_backlog()
            return events

        # --- unter der Schwelle
        if st["state"] == "IDLE":
            # Ein einzelner Ausschlag ueber der Schwelle, auf den sofort
            # wieder Leerlauf folgt, wird nie zu einem Lauf. Ohne diese
            # Ruecksetzung bleibt sein Startzeitpunkt liegen, bis Tage spaeter
            # der naechste Lauf beginnt - der erbte die alte Startzeit
            # (19.12.2026: "Laufzeit 39:20:00").
            if st.get("start"):
                st["start"] = None
                st["samples"] = []
                st["bursts"] = []
                st["run_peak"] = 0.0
            return events
        if st["low_since"] is None:
            st["low_since"] = key
            return events
        if ts - strip_z(st["low_since"]) >= self.cfg.quiet:
            events += self._finish(ts)
        return events

    def _append(self, ts, value):
        st = self.state
        st["samples"].append([ts.strftime(ISO), value])
        if len(st["samples"]) > 48:          # 4 h bei 5-Minuten-Takt
            st["samples"].pop(0)
        # Ein "Stoss" ist eine Gruppe zusammenhaengender hoher Werte, nicht
        # jeder einzelne Messpunkt: sonst zaehlen zwei aufeinanderfolgende
        # Startspitzen des Trockners als zwei Stoesse der Waschmaschine.
        if value >= self.cfg.burst_w:
            st["high_streak"] = st.get("high_streak", 0) + 1
        else:
            st["high_streak"] = 0
        # Spitze ueber den ganzen Lauf, nicht nur im Stundenfenster: ein
        # 30-Grad-Programm hat einen einzigen Stoss am Anfang und laeuft
        # danach stundenlang mit 100-160 W weiter.
        st["run_peak"] = max(st.get("run_peak", 0.0), value)
        prev = st["samples"][-2][1] if len(st["samples"]) >= 2 else 0.0
        if value >= self.cfg.burst_w and prev < self.cfg.burst_w:
            st["bursts"].append(ts.strftime(ISO))

    def _sample_seconds(self, prev_key, ts):
        """Dauer (s), fuer die der aktuelle Messwert steht - Abstand der Zeitstempel.

        Nicht fest 300 s: der fbsh-Collector schreibt seit 24.12.2026
        wieder alle 5 Minuten (13.12.-24.12.: 10). Bei einem grossen Loch
        (> MAX_SAMPLE_GAP) oder beim ersten Punkt gilt der Standardwert.
        """
        if prev_key:
            try:
                gap = (ts - strip_z(prev_key)).total_seconds()
            except (TypeError, ValueError):
                gap = 0.0
            if 60 <= gap <= MAX_SAMPLE_GAP:
                return gap
        return SAMPLE_SECONDS_DEFAULT

    def _account_backlog(self):
        """Gepufferte Proben eines frisch erkannten Laufs nachbuchen."""
        prev_key = None
        for ts_str, value in self.state["samples"]:
            dt = SAMPLE_SECONDS_DEFAULT
            if prev_key:
                try:
                    gap = (strip_z(ts_str) - strip_z(prev_key)).total_seconds()
                    if 60 <= gap <= MAX_SAMPLE_GAP:
                        dt = gap
                except (TypeError, ValueError):
                    pass
            self._account(value, dt)
            prev_key = ts_str

    def _account(self, value, dt):
        """Energie grob aufteilen: Grundlast an den Trockner, Rest an die Waschmaschine.

        dt = Dauer (s) fuer den Messwert, siehe _sample_seconds().
        """
        st = self.state
        kwh = value * dt / 3600.0 / 1000.0
        if st["state"] == "BOTH":
            base = signals(self._buffer(), ceiling=self.cfg.burst_w,
                           floor=self._noise_w())[0]
            dryer = min(value, base)
            st["dryer_kwh"] += dryer * dt / 3600.0 / 1000.0
            st["wash_kwh"] += max(0.0, value - dryer) * dt / 3600.0 / 1000.0
        elif st["state"] == "DRYER":
            st["dryer_kwh"] += kwh
        elif st["state"] == "WASH":
            st["wash_kwh"] += kwh

    def _transitions(self, ts):
        st = self.state
        events = []
        if st["state"] == "IDLE":
            # erster Bewertungspunkt: fruehestens nach zwei hohen Samples
            if len(st["samples"]) < 2:
                return events
            c = self._classify(ts)
            if c["continuous"] and c["burst_recent"]:
                st["state"] = "BOTH"
                st["wash_start"] = st["start"]
                st["dryer_start"] = st["start"]
                self._mail("Beide gestartet",
                           "Startzeit: %s\nWaschmaschine und Trockner laufen."
                           % self._stamp(strip_z(st["start"])), events, "start")
            elif c["continuous"]:
                st["state"] = "DRYER"
                st["dryer_start"] = st["start"]
                self._mail("Trockner gestartet",
                           "Startzeit: %s" % self._stamp(strip_z(st["start"])),
                           events, "start")
            elif c["burst"]:
                st["state"] = "WASH"
                st["wash_start"] = st["start"]
                self._mail("Waschmaschine gestartet",
                           "Startzeit: %s" % self._stamp(strip_z(st["start"])),
                           events, "start")
            return events

        c = self._classify(ts)
        if st["state"] == "WASH" and c["continuous"]:
            st["state"] = "BOTH"
            st["dryer_start"] = ts.strftime(ISO)
            self._mail("Trockner zusätzlich gestartet",
                       "Startzeit: %s\nDie Waschmaschine läuft weiter."
                       % self._stamp(ts), events, "add")
        elif st["state"] == "DRYER" and c["burst_recent"]:
            st["state"] = "BOTH"
            st["wash_start"] = ts.strftime(ISO)
            self._mail("Waschmaschine zusätzlich gestartet",
                       "Startzeit: %s\nDer Trockner läuft weiter." % self._stamp(ts),
                       events, "add")
        elif st["state"] == "BOTH":
            near = self._recent_burst(ts)
            if not c["continuous"] and st["dryer_start"]:
                # Grundlast weg: Trockner fertig, Waschmaschine laeuft ggf. weiter
                events += self._finish_one(ts, "dryer", near)
                if near:
                    st["state"] = "WASH"
                else:
                    if st["wash_start"]:
                        # Auch die Waschmaschine ist still - ihr Ende ist der
                        # letzte Heizstoss, nicht dieser Messpunkt.
                        events += self._finish_one(self._last_burst(ts), "wash",
                                                   False, estimated=True)
                    st["state"] = "IDLE"
                    # Den Lauf wirklich abschliessen: sonst blieb `start`
                    # stehen und der naechste Ausschlag erbte die alte
                    # Startzeit (19.12.: Startmail 15:10 mit "Startzeit 12:10").
                    st["start"] = None
                    st["samples"] = []
                    st["bursts"] = []
                    st["low_since"] = None
                    st["wash_start"] = None
                    st["dryer_start"] = None
                    st["wash_kwh"] = 0.0
                    st["dryer_kwh"] = 0.0
                    st["high_streak"] = 0
                    st["run_peak"] = 0.0
        return events

    def _recent_burst(self, ts, minutes=25):
        st = self.state
        if not st["bursts"]:
            return False
        last = strip_z(st["bursts"][-1])
        return ts - last <= timedelta(minutes=minutes)

    def _last_burst(self, fallback):
        st = self.state
        return strip_z(st["bursts"][-1]) if st["bursts"] else fallback

    def _finish_one(self, ts, device, other_running, estimated=False):
        st = self.state
        start = strip_z(st[device + "_start"]) if st[device + "_start"] else strip_z(st["start"])
        dur = ts - start
        kwh = st[device + "_kwh"]
        body = ("Endzeit: %s\nLaufzeit: %s\nVerbrauch: %.2f kWh"
                % (self._stamp(ts), hms(dur), kwh))
        if estimated:
            body += "\nEnde geschätzt aus dem letzten Heizstoß."
        if other_running:
            body += "\nDas andere Gerät läuft noch."
        subject = "Trockner fertig" if device == "dryer" else "Waschmaschine fertig"
        events = []
        ok = self._mail(subject, body, events, "end")
        if ok:
            st[device + "_start"] = None
            st[device + "_kwh"] = 0.0
        return events

    def _finish(self, ts):
        st = self.state
        events = []
        if st["state"] == "BOTH":
            events += self._finish_one(ts, "dryer", False)
            events += self._finish_one(ts, "wash", False)
        elif st["state"] == "DRYER":
            events += self._finish_one(ts, "dryer", False)
        elif st["state"] == "WASH":
            events += self._finish_one(ts, "wash", False)
        st.clear()
        st.update({"state": "IDLE", "start": None, "samples": [], "bursts": [],
                   "low_since": None, "wash_start": None, "dryer_start": None,
                   "wash_kwh": 0.0, "dryer_kwh": 0.0,
                   "last_sample": ts.strftime(ISO), "last_value": st.get("last_value")})
        return events
