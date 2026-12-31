#!/usr/bin/env python3
"""Tests fuer home/app.py - laeuft ohne Netz:  python3 home/test_app.py

Der Proxy wird durch eine Attrappe ersetzt; geprueft werden Titel-Erkennung,
URL-Bildung, das Ueberspringen toter Hosts und die Sortierung der Treffer.
"""

import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _load():
    spec = importlib.util.spec_from_file_location(
        "home_app", os.path.join(HERE, "app.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app = _load()


class TitleTests(unittest.TestCase):
    def test_einfacher_titel(self):
        self.assertEqual(app.extract_title(b"<html><title>Hallo Welt</title>"), "Hallo Welt")

    def test_mehrzeilig_und_entities(self):
        body = b"<title>\n  Waschmaschine &amp; Trockner\n</title>"
        self.assertEqual(app.extract_title(body), "Waschmaschine & Trockner")

    def test_ohne_titel(self):
        self.assertEqual(app.extract_title(b"<html><body>nix</body></html>"), "")

    def test_kein_html(self):
        self.assertEqual(app.extract_title(b"\x00\x01garbage"), "")


class UrlTests(unittest.TestCase):
    def test_standardports(self):
        self.assertEqual(app.url_for("192.168.181.8", 80, "http"), "http://192.168.181.8/")
        self.assertEqual(app.url_for("192.168.181.78", 443, "https"), "https://192.168.181.78/")

    def test_sonstige_ports(self):
        self.assertEqual(app.url_for("192.168.181.15", 8082, "http"), "http://192.168.181.15:8082/")


class PiUrlTests(unittest.TestCase):
    def test_primere_dienste_bekommen_pi_namen(self):
        self.assertEqual(app.pi_url({"host": "192.168.181.8", "port": 80}), "https://8.hase10.de/")
        self.assertEqual(app.pi_url({"host": "192.168.181.15", "port": 8082}), "https://cam-videos.hase10.de/")
        self.assertEqual(app.pi_url({"host": "192.168.181.78", "port": 443}), "https://78.hase10.de/")

    def test_kein_name_fuer_nebenports_und_unbekannte_hosts(self):
        self.assertEqual(app.pi_url({"host": "192.168.181.15", "port": 8081}), "")
        self.assertEqual(app.pi_url({"host": "192.168.181.99", "port": 80}), "")
        self.assertEqual(app.pi_url({"host": "192.168.181.8", "port": 8000}), "")
        self.assertEqual(app.pi_url({"host": "192.168.181.15", "port": 80}), "")


class HostsTests(unittest.TestCase):
    def test_default_hosts_sind_254(self):
        hosts = app.default_hosts("192.168.181.0/24")
        self.assertEqual(len(hosts), 254)
        self.assertEqual(hosts[0], "192.168.181.1")
        self.assertEqual(hosts[-1], "192.168.181.254")


class ScanTests(unittest.TestCase):
    def setUp(self):
        self._orig = app.probe

    def tearDown(self):
        app.probe = self._orig

    def test_toter_host_wird_nach_zwei_proben_uebersprungen(self):
        calls = []

        def fake(ph, pp, host, port, timeout=8.0):
            calls.append((host, port))
            return None, 3.0        # langsam = keine Antwort

        app.probe = fake
        res = app.scan("192.168.181.1", 3128, ["192.168.181.99"], [80, 443, 8000])
        self.assertEqual(res, [])
        self.assertEqual(len(calls), 2)

    def test_treffer_werden_gesammelt_und_sortiert(self):
        def fake(ph, pp, host, port, timeout=8.0):
            if (host, port) == ("192.168.181.9", 8082):
                return {"host": host, "port": port, "url": "http://192.168.181.9:8082/",
                        "status": 200, "title": "Test", "location": ""}, 0.02
            if (host, port) == ("192.168.181.2", 80):
                return {"host": host, "port": port, "url": "http://192.168.181.2/",
                        "status": 404, "title": "", "location": ""}, 0.02
            return None, 0.02       # schnell = Host da, Port zu

        app.probe = fake
        res = app.scan("192.168.181.1", 3128, ["192.168.181.9", "192.168.181.2"], [80, 8082])
        self.assertEqual([r["url"] for r in res],
                         ["http://192.168.181.2/", "http://192.168.181.9:8082/"])

    def test_langsame_einzelprobe_toetet_den_host_nicht(self):
        # Erste Probe haengt (Port gefiltert), dann kommt ein Treffer.
        def fake(ph, pp, host, port, timeout=8.0):
            if port == 80:
                return None, 6.0
            if port == 8081:
                return {"host": host, "port": port, "url": "http://%s:8081/" % host,
                        "status": 401, "title": "", "location": ""}, 0.02
            return None, 0.02

        app.probe = fake
        res = app.scan("192.168.181.1", 3128, ["192.168.181.15"], [80, 8081])
        self.assertEqual(len(res), 1)


class CamTests(unittest.TestCase):
    def test_seite_zeigt_webcam_stream(self):
        snap = {"results": [], "scanning": False, "started": None,
                "finished": None, "duration": None}
        page = app.render_page(snap)
        self.assertIn('src="/cam.mjpg"', page)
        self.assertIn('href="/camsnap"', page)

    def test_vollbildseite_und_link(self):
        self.assertIn('src="/cam.mjpg"', app.CAM_PAGE)
        snap = {"results": [], "scanning": False, "started": None,
                "finished": None, "duration": None}
        self.assertIn('href="/cam"', app.render_page(snap))

    def test_default_cam_url(self):
        cfg = app.config_from_env({})
        self.assertTrue(cfg["cam_url"].endswith("/camsnap"))


class ConfigTests(unittest.TestCase):
    def test_standardwerte(self):
        cfg = app.config_from_env({})
        self.assertEqual(cfg["proxy_host"], "192.168.179.5")
        self.assertEqual(cfg["proxy_port"], 3128)
        self.assertEqual(cfg["listen_port"], 8080)
        self.assertEqual(len(cfg["hosts"]), 254)
        self.assertIn(8082, cfg["ports"])

    def test_eigene_werte(self):
        cfg = app.config_from_env({"PROXY": "192.0.2.5:9999", "PORT": "9000",
                                   "SCAN_PORTS": "80,443", "SCAN_INTERVAL": "60"})
        self.assertEqual((cfg["proxy_host"], cfg["proxy_port"]), ("192.0.2.5", 9999))
        self.assertEqual(cfg["ports"], [80, 443])
        self.assertEqual(cfg["interval"], 60)
        self.assertEqual(cfg["listen_port"], 9000)


class PageTests(unittest.TestCase):
    def test_wlan_badge_und_links(self):
        html = app.render_page({"results": [], "scanning": False, "started": None,
                                "finished": None, "duration": None})
        self.assertIn('id="wlan"', html)
        self.assertIn("/pi-wlan", html)
        self.assertIn('href="/backofen"', html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
