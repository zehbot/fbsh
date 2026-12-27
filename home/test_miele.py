#!/usr/bin/env python3
"""Tests fuer home/miele.py - kein Netz."""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _load():
    spec = importlib.util.spec_from_file_location("home_miele", os.path.join(HERE, "miele.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


miele = _load()

OVEN = {
    "ident": {"type": {"value_localized": "Oven"}, "deviceName": "TestOven",
              "deviceIdentLabel": {"techType": "H7660BP"}},
    "state": {"status": {"value_localized": "In use"},
              "ProgramID": {"value_localized": "Fan cooking"},
              "programPhase": {"value_localized": "Cooking"},
              "remainingTime": [1, 25], "elapsedTime": [0, 35],
              "temperature": [{"value_raw": 180, "value_localized": 180, "unit": "Celsius"}],
              "targetTemperature": [{"value_raw": -32768, "value_localized": None},
                                    {"value_raw": 200, "value_localized": 200}],
              "coreTemperature": [{"value_raw": -32768, "value_localized": None}],
              "signalDoor": False, "signalInfo": False, "signalFailure": True},
}
FRIDGE = {"ident": {"type": {"value_localized": "Refrigerator"}, "deviceName": "Kuehl"},
          "state": {"status": {"value_localized": "Not connected"}}}


class NormalizeTests(unittest.TestCase):
    def test_backofen_felder(self):
        out = miele.normalize_device(OVEN, "000137681537", fetched_at=123.0)
        self.assertTrue(out["available"])
        self.assertEqual(out["name"], "TestOven")
        self.assertEqual(out["model"], "H7660BP")
        self.assertEqual(out["status"], "In use")
        self.assertEqual(out["status_de"], "In Betrieb")
        self.assertEqual(out["program"], "Fan cooking")
        self.assertEqual(out["remaining_min"], 85)
        self.assertEqual(out["elapsed_min"], 35)
        self.assertEqual(out["temperature_c"], 180.0)
        self.assertEqual(out["target_temperature_c"], 200.0)
        self.assertIsNone(out["core_temperature_c"])
        self.assertFalse(out["door_open"])
        self.assertTrue(out["failure"])
        self.assertEqual(out["fetched_at"], 123.0)

    def test_sentinel_ist_keine_temperatur(self):
        dev = {"ident": {"type": {"value_localized": "Oven"}},
               "state": {"status": {"value_localized": "On"},
                         "coreTemperature": [{"value_raw": -3276800, "value_localized": None}],
                         "temperature": []}}
        out = miele.normalize_device(dev, "1")
        self.assertEqual(out["status_de"], "An")
        self.assertIsNone(out["core_temperature_c"])

    def test_status_off_aus(self):
        dev = {"ident": {"type": {"value_localized": "Oven"}},
               "state": {"status": {"value_localized": "Off"}}}
        out = miele.normalize_device(dev, "1")
        self.assertEqual(out["status_de"], "Aus")
        self.assertIsNone(out["program"])
        self.assertIsNone(out["temperature_c"])


class PickTests(unittest.TestCase):
    def test_waehlt_backofen_nicht_kuehlschrank(self):
        devices = {"1": FRIDGE, "2": OVEN}
        did, dev = miele.pick_oven(devices)
        self.assertEqual(did, "2")
        self.assertIs(dev, OVEN)

    def test_device_id_hat_vorrang(self):
        self.assertEqual(miele.pick_oven({"1": FRIDGE, "2": OVEN}, "1")[0], "1")

    def test_ohne_backofen(self):
        with self.assertRaises(LookupError):
            miele.pick_oven({"1": FRIDGE})


if __name__ == "__main__":
    unittest.main()
