"""
portal_metar.py
===============
METAR на живо от airport-nowcast (собственик от 06.12.2026, docs/ownership.md в ilianrvd.github.io):
https://ilianrvd.github.io/airport-nowcast/obs/metar_latest.json (формат: docs/formats/obs_metar.md там).

latest_metars(icaos, now) -> {icao: raw} само с летищата, чийто най-нов METAR е до MAX_AGE_MIN минути стар.
Липсващо или старо летище не влиза: run_operational.py го допълва от OGIMET, както досега.
"""

import json
import time
import urllib.request
from datetime import datetime, timezone

URL = "https://ilianrvd.github.io/airport-nowcast/obs/metar_latest.json"
MAX_AGE_MIN = 35       # METAR на :00/:30; по-старо -> OGIMET за това летище


def select_latest(data, icaos, now, max_age_min=MAX_AGE_MIN):
    """Най-новото съобщение за всяко летище от obs/metar_latest.json, ако е до max_age_min стар."""
    best = {}
    for r in (data or {}).get("reports", []):
        if r.get("id") not in icaos or not r.get("raw") or not r.get("time"):
            continue
        t = datetime.strptime(r["time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if t > now or (now - t).total_seconds() > max_age_min * 60:
            continue
        if r["id"] not in best or t > best[r["id"]][0]:
            best[r["id"]] = (t, r["raw"])
    return {k: v[1] for k, v in best.items()}


def latest_metars(icaos, now=None, timeout=20):
    now = now or datetime.now(timezone.utc)
    req = urllib.request.Request(f"{URL}?t={int(time.time())}",
                                 headers={"User-Agent": "fog-model-bulgaria", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return select_latest(data, icaos, now)
