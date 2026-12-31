#!/bin/sh
# WLAN-Pegel des Pi fuer die Startseite (home.hase10.de). Nur lesend.
echo "Content-Type: application/json"
echo "Cache-Control: no-store"
echo
sig=$(/usr/sbin/iw dev wlan0 link 2>/dev/null | sed -n 's/^[[:space:]]*signal: \(-\{0,1\}[0-9][0-9]*\) dBm.*/\1/p' | head -1)
if [ -n "$sig" ]; then
  printf '{"signal_dbm": %s}\n' "$sig"
else
  printf '{"signal_dbm": null}\n'
fi
