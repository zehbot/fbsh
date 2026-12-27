#!/usr/bin/env python3
"""Miele Cloud API (legacy OAuth client) for the Backofen page.

Reads/writes a small JSON state file (client_id, client_secret, tokens,
device_id). No third-party libraries; urllib only.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = "https://api.mcs3.miele.com/v1"
TOKEN_URL = "https://api.mcs3.miele.com/thirdparty/token"
ACCEPT = "application/vnd.miele.v1+json"
REFRESH_MARGIN = 3600

STATUS_DE = {
    "Off": "Aus",
    "On": "An",
    "In use": "In Betrieb",
    "Programmed": "Programmiert",
    "Waiting to start": "Wartet auf Start",
    "Ended": "Beendet",
    "Program finished": "Programm beendet",
    "Failure": "Störung",
    "Not connected": "Nicht verbunden",
    "Idle": "Bereit",
}


def load_state(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_state(path, state):
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, p)


def _request_json(req, timeout=30):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def refresh_tokens(state, timeout=30):
    data = urllib.parse.urlencode({
        "client_id": state.get("client_id", ""),
        "client_secret": state.get("client_secret", ""),
        "grant_type": "refresh_token",
        "refresh_token": state.get("refresh_token", ""),
    }).encode()
    req = urllib.request.Request(
        state.get("token_url") or TOKEN_URL, data=data,
        headers={"Accept": "application/json",
                 "Content-Type": "application/x-www-form-urlencoded"})
    res = _request_json(req, timeout)
    if not res.get("access_token"):
        raise RuntimeError("Miele-Token-Antwort ohne access_token")
    state["access_token"] = res["access_token"]
    if res.get("refresh_token"):
        state["refresh_token"] = res["refresh_token"]
    state["expires_at"] = time.time() + int(res.get("expires_in", 0))
    return state


def _api_get(state, path, timeout=30):
    url = (state.get("api_base") or API_BASE).rstrip("/") + path
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + (state.get("access_token") or ""),
        "Accept": ACCEPT,
    })
    return _request_json(req, timeout)


def fetch_devices(state, now=None, timeout=30):
    now = time.time() if now is None else now
    refreshed = False
    if not state.get("access_token") or now >= float(state.get("expires_at") or 0) - REFRESH_MARGIN:
        refresh_tokens(state, timeout)
        refreshed = True
    try:
        return _api_get(state, "/devices", timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 401 or refreshed:
            raise
        refresh_tokens(state, timeout)
        return _api_get(state, "/devices", timeout)


def pick_oven(devices, device_id=None):
    if not isinstance(devices, dict) or not devices:
        raise RuntimeError("unerwartete Miele-Antwort")
    if device_id and device_id in devices:
        return device_id, devices[device_id]
    for did, dev in devices.items():
        ident = dev.get("ident") or {}
        kind = (ident.get("type") or {}).get("value_localized", "")
        if str(kind).lower() == "oven":
            return did, dev
    raise LookupError("kein Backofen im Miele-Konto gefunden")


def _minutes(pair):
    if isinstance(pair, list) and len(pair) >= 2:
        try:
            return int(pair[0]) * 60 + int(pair[1])
        except (TypeError, ValueError):
            return None
    return None


def _first_temp(items):
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        value = item.get("value_localized")
        if value is None:
            raw = item.get("value_raw")
            # Miele nutzt grosse negative Sentinels (-32768, -3276800) fuer
            # "kein Wert"; echte Temperaturen liegen zwischen -273 und 500.
            if raw is None or not (-273 <= float(raw) <= 500):
                continue
            value = raw
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def normalize_device(dev, device_id=None, fetched_at=None):
    ident = dev.get("ident") or {}
    st = dev.get("state") or {}
    status = str((st.get("status") or {}).get("value_localized") or "")
    label = ident.get("deviceIdentLabel") or {}
    return {
        "available": True,
        "device_id": device_id,
        "name": ident.get("deviceName") or "Backofen",
        "model": label.get("techType") or "",
        "status": status,
        "status_de": STATUS_DE.get(status, status or "Unbekannt"),
        "program": (st.get("ProgramID") or {}).get("value_localized") or None,
        "program_phase": (st.get("programPhase") or {}).get("value_localized") or None,
        "remaining_min": _minutes(st.get("remainingTime")),
        "elapsed_min": _minutes(st.get("elapsedTime")),
        "temperature_c": _first_temp(st.get("temperature")),
        "target_temperature_c": _first_temp(st.get("targetTemperature")),
        "core_temperature_c": _first_temp(st.get("coreTemperature")),
        "door_open": bool(st.get("signalDoor")),
        "notice": bool(st.get("signalInfo")),
        "failure": bool(st.get("signalFailure")),
        "fetched_at": fetched_at if fetched_at is not None else time.time(),
    }


def fetch_status(path, timeout=30):
    """Fetch the oven state, refresh the access token if needed, save state."""
    state = load_state(path)
    if not state:
        raise RuntimeError("Miele-Zugang nicht eingerichtet (%s)" % path)
    devices = fetch_devices(state, timeout=timeout)
    did, dev = pick_oven(devices, state.get("device_id"))
    state["device_id"] = did
    save_state(path, state)
    return normalize_device(dev, did)
