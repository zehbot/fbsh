#!/usr/bin/env python3
"""SMS-Benachrichtigung ueber seven.io (nur Standardbibliothek)."""
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://gateway.seven.io/api/sms"

_TRANS = {
    "ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue",
    "ß": "ss", "–": "-", "—": "-", "„": '"', "“": '"', "”": '"',
    "’": "'", "‘": "'",
}


def read_secret_file(directory, key):
    """Wert eines Secret-Keys aus einem gemounteten Secret-Verzeichnis."""
    try:
        return (Path(directory) / key).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def parse_numbers(raw):
    """Nummernliste aus Zeilen, Kommas oder Semikolon."""
    return [n.strip() for n in re.split(r"[\s,;]+", raw or "") if n.strip()]


def sms_text(subject, body, limit=160):
    """Kurze ASCII-SMS: Betreff + erste Zeilen des Mailtexts, max. 160 Zeichen."""
    text = "%s: %s" % (subject, " ".join(
        line.strip() for line in (body or "").splitlines() if line.strip()))
    for src, dst in _TRANS.items():
        text = text.replace(src, dst)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit - 3].rstrip() + "..."
    return text


def load_config(directory, position=2):
    """SMS-Konfiguration aus einem Secret-Verzeichnis; None wenn unvollstaendig."""
    url = read_secret_file(directory, "SMS_GATEWAY_URL") or DEFAULT_URL
    api_key = read_secret_file(directory, "SMS_GATEWAY_API_KEY")
    numbers = parse_numbers(read_secret_file(directory, "SMS_GATEWAY_TARGET_NUMBERS"))
    if not api_key or position < 1 or len(numbers) < position:
        return None
    return {"url": url, "api_key": api_key, "to": numbers[position - 1]}


def send_sms(url, api_key, to, text, from_, timeout=20):
    """Sendet eine SMS und prueft die seven.io-Antwort."""
    if not url or not api_key or not to or not text:
        raise ValueError("SMS-Konfiguration unvollstaendig")
    data = urllib.parse.urlencode({"to": to, "from": from_, "text": text}).encode()
    req = urllib.request.Request(url, data=data, headers={
        "X-Api-Key": api_key,
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        result = json.loads(raw)
    except ValueError:
        raise RuntimeError("SMS-Antwort unlesbar: %s" % raw[:120])
    messages = result.get("messages") or []
    if str(result.get("success")) != "100" or not messages or not all(
            m.get("success") for m in messages):
        detail = "; ".join("%s %s" % (m.get("error"), m.get("error_text"))
                           for m in messages)
        raise RuntimeError("SMS-Versand fehlgeschlagen: %s" % (detail or raw[:160]))
    return result
