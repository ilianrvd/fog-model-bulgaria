"""
portal_metar.py
===============
METAR на живо от airport-nowcast (собственик от 06.12.2026, docs/ownership.md в ilianrvd.github.io):
https://ilianrvd.github.io/airport-nowcast/obs/metar_latest.json (формат: docs/formats/obs_metar.md там).

latest_metars(icaos, now) -> {icao: raw} само с летищата, чийто най-нов METAR е до MAX_AGE_MIN минути стар.
latest_metars_and_wind(icaos, now) -> ({icao: raw}, {icao: среден вятър в kt за последния час}).
Липсващо или старо летище не влиза: run_operational.py го допълва от OGIMET, както досега.
"""

import json
import time
import urllib.request
from datetime import datetime, timezone

URL = "https://ilianrvd.github.io/airport-nowcast/obs/metar_latest.json"
MAX_AGE_MIN = 35       # METAR на :00/:30; по-старо -> OGIMET за това летище
WIND_WINDOW_MIN = 60   # прозорец за средния вятър при диагнозата на режима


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


def mean_wind_kt(data, icaos, now, window_min=WIND_WINDOW_MIN):
    """Среден вятър (kt) от съобщенията за последните window_min минути (включително краищата)."""
    acc = {}
    for r in (data or {}).get("reports", []):
        if r.get("id") not in icaos or r.get("wind_kt") is None or not r.get("time"):
            continue
        t = datetime.strptime(r["time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if t > now or (now - t).total_seconds() > (window_min + MAX_AGE_MIN) * 60:
            continue
        acc.setdefault(r["id"], []).append((t, float(r["wind_kt"])))
    out = {}
    for icao, rows in acc.items():
        t_last = max(t for t, _ in rows)
        w = [v for t, v in rows if (t_last - t).total_seconds() <= window_min * 60]
        out[icao] = sum(w) / len(w)
    return out


def _fetch(timeout):
    req = urllib.request.Request(f"{URL}?t={int(time.time())}",
                                 headers={"User-Agent": "fog-model-bulgaria", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def latest_metars_and_wind(icaos, now=None, timeout=20):
    now = now or datetime.now(timezone.utc)
    data = _fetch(timeout)
    raws = select_latest(data, icaos, now)
    winds = {k: v for k, v in mean_wind_kt(data, icaos, now).items() if k in raws}
    return raws, winds


def latest_metars(icaos, now=None, timeout=20):
    now = now or datetime.now(timezone.utc)
    return select_latest(_fetch(timeout), icaos, now)
