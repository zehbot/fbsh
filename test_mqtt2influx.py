#!/usr/bin/env python3
"""Tests fuer mqtt2influx.py - ohne Broker und ohne InfluxDB."""

import os
import sys
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "mqtt"))

import mqtt2influx as m2i  # noqa: E402

TZ = ZoneInfo("Europe/Berlin")


class TopicTest(unittest.TestCase):
    def test_sensor_topic(self):
        self.assertEqual(m2i.device_from_topic("tele/stromHase10_396D30/SENSOR"),
                         "stromHase10_396D30")

    def test_andere_topics_ignoriert(self):
        self.assertIsNone(m2i.device_from_topic("stat/stromHase10_396D30/LOGGING"))
        self.assertIsNone(m2i.device_from_topic("tele/stromHase10_396D30/STATE"))
        self.assertIsNone(m2i.device_from_topic("tasmota/discovery/ECDA3B396D30/sensors"))


class ParseTimeTest(unittest.TestCase):
    def test_lokale_zeit_wird_utc(self):
        ts = m2i.parse_time("2027-01-01T21:03:17", 0.0)
        expected = int(datetime(2027, 1, 1, 21, 3, 17, tzinfo=TZ).timestamp())
        self.assertEqual(ts, expected)

    def test_sommerzeit(self):
        winter = datetime.fromtimestamp(m2i.parse_time("2027-01-01T12:00:00", 0.0), timezone.utc)
        sommer = datetime.fromtimestamp(m2i.parse_time("2027-07-01T12:00:00", 0.0), timezone.utc)
        # 12:00 lokal ist im Winter 11:00 UTC, im Sommer 10:00 UTC
        self.assertEqual(winter.hour, 11)
        self.assertEqual(sommer.hour, 10)

    def test_unsinn_nimmt_now(self):
        self.assertEqual(m2i.parse_time("gestern", 1234.5), 1234)


class ParsePointsTest(unittest.TestCase):
    def test_power_payload(self):
        payload = '{"Time":"2027-01-01T21:03:17","DWS7612":{"power":4291}}'
        points = m2i.parse_points(payload, now=0.0)
        self.assertEqual(len(points), 1)
        name, value, ts = points[0]
        self.assertEqual(name, "POWER")
        self.assertEqual(value, 4291.0)
        self.assertEqual(ts, int(datetime(2027, 1, 1, 21, 3, 17, tzinfo=TZ).timestamp()))

    def test_total_payload(self):
        payload = ('{"Time":"2027-01-01T20:50:09","DWS7612":'
                   '{"Total_in":20371.2,"Total_out":5211.1,"power":602}}')
        points = m2i.parse_points(payload, now=0.0)
        by_name = {name: value for name, value, _ in points}
        self.assertEqual(by_name, {"Total_In": 20371.2, "Total_Out": 5211.1, "POWER": 602.0})

    def test_flaches_json_und_fremde_felder(self):
        payload = '{"Time":"2027-01-01T21:03:17","power":10,"State":"ON","rssi":-61}'
        points = m2i.parse_points(payload, now=0.0)
        names = sorted(name for name, _, _ in points)
        self.assertEqual(names, ["POWER", "rssi"])

    def test_kaputtes_json(self):
        self.assertEqual(m2i.parse_points("{kaputt", now=0.0), [])
        self.assertEqual(m2i.parse_points("[]", now=0.0), [])

    def test_ohne_time_nimmt_now(self):
        points = m2i.parse_points('{"DWS7612":{"power":1}}', now=1000.7)
        self.assertEqual(points[0][2], 1000)


class LineProtocolTest(unittest.TestCase):
    def test_einfach(self):
        line = m2i.line_protocol("POWER", "stromHase10_396D30", 4291, 1767295397)
        self.assertEqual(line, "POWER,location=stromHase10_396D30 value=4291.0 1767295397")

    def test_escaped(self):
        line = m2i.line_protocol("mess,name", "a b=c", 1.5, 10)
        self.assertEqual(line, "mess\\,name,location=a\\ b\\=c value=1.5 10")


class ThrottleTest(unittest.TestCase):
    def test_power_hoechstens_einmal_pro_minute(self):
        clock = {"t": 1000.0}
        throttle = m2i.Throttle(clock=lambda: clock["t"])
        self.assertTrue(throttle.allow("POWER"))
        clock["t"] = 1030.0
        self.assertFalse(throttle.allow("POWER"))
        clock["t"] = 1060.0
        self.assertTrue(throttle.allow("POWER"))

    def test_totals_ohne_limit(self):
        throttle = m2i.Throttle()
        self.assertTrue(throttle.allow("Total_In"))
        self.assertTrue(throttle.allow("Total_In"))


class WriterStub:
    def __init__(self):
        self.batches = []

    def write(self, lines):
        self.batches.append(list(lines))


class HandleLineTest(unittest.TestCase):
    def test_schreibt_power(self):
        writer = WriterStub()
        throttle = m2i.Throttle(clock=lambda: 1000.0)
        line = ('tele/stromHase10_396D30/SENSOR '
                '{"Time":"2027-01-01T21:03:17","DWS7612":{"power":4291}}')
        written = m2i.handle_line(line, throttle, writer, dry_run=False, now=1000.0)
        self.assertEqual(written, 1)
        self.assertEqual(writer.batches[0][0].split(" ")[0],
                         "POWER,location=stromHase10_396D30")

    def test_throttle_auf_zeilenebene(self):
        writer = WriterStub()
        clock = {"t": 1000.0}
        throttle = m2i.Throttle(clock=lambda: clock["t"])
        line = ('tele/stromHase10_396D30/SENSOR '
                '{"Time":"2027-01-01T21:03:17","DWS7612":{"power":4291}}')
        self.assertEqual(m2i.handle_line(line, throttle, writer, False, 1000.0), 1)
        clock["t"] = 1001.0
        self.assertEqual(m2i.handle_line(line, throttle, writer, False, 1001.0), 0)
        self.assertEqual(len(writer.batches), 1)

    def test_dry_run_schreibt_nicht(self):
        writer = WriterStub()
        throttle = m2i.Throttle(clock=lambda: 1000.0)
        line = ('tele/stromHase10_396D30/SENSOR '
                '{"Time":"2027-01-01T21:03:17","DWS7612":{"power":4291}}')
        logs = []
        n = m2i.handle_line(line, throttle, writer, dry_run=True, now=1000.0, log=logs.append)
        self.assertEqual(n, 1)
        self.assertEqual(writer.batches, [])
        self.assertTrue(logs[0].startswith("DRY-RUN POWER,location=stromHase10_396D30"))

    def test_fremdes_topic_ignoriert(self):
        writer = WriterStub()
        throttle = m2i.Throttle(clock=lambda: 1000.0)
        line = 'stat/stromHase10_396D30/LOGGING 21:03:17.926 MQT: irgendwas'
        self.assertEqual(m2i.handle_line(line, throttle, writer, False, 1000.0), 0)
        self.assertEqual(writer.batches, [])


if __name__ == "__main__":
    unittest.main()
