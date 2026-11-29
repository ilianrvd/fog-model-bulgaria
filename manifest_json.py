"""manifest.json for the portal (docs/manifest.md in ilianrvd/ilianrvd.github.io).

Written after run_operational.py, before the commit, so it goes into the same commit as docs/data/fog.json.
If fog.json is missing or has no 'created', nothing is written and the previous manifest stays.
Usage: python manifest_json.py [site_dir]   (default docs)
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = "https://github.com/ilianrvd/fog-model-bulgaria"
Z = "%Y-%m-%dT%H:%M:%SZ"


def _load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def iso_z(ts):
    if not ts:
        return None
    t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime(Z)


def build_manifest(site_dir, now=None):
    site = Path(site_dir)
    now = now or datetime.now(timezone.utc)
    fog = _load(site / "data" / "fog.json")
    if not isinstance(fog, dict) or not fog.get("created"):
        return None
    airports = fog.get("airports") or {}
    product = {"id": "fog", "path": "data/fog.json", "format": "json", "cadence_min": 1440,
               "generated_at": iso_z(fog["created"]), "data_time": iso_z(fog.get("init")),
               "airports_ok": sorted(k for k, v in airports.items() if isinstance(v, dict) and "error" not in v),
               "airports_error": sorted(k for k, v in airports.items() if not isinstance(v, dict) or "error" in v)}
    m = {"schema": "portal.manifest/1.0", "generated_at": now.strftime(Z), "source": "fog-model-bulgaria",
         "id": "fog-model-bulgaria",
         "name": {"bg": "Модел за мъгла", "en": "Fog model"},
         "description": {"bg": "Нощна прогноза за мъгла за петте летища, 18Z → 06Z",
                         "en": "Overnight fog forecast for five airports, 18Z to 06Z"},
         "url": "https://ilianrvd.github.io/fog-model-bulgaria/", "repo": REPO,
         "status": "experimental", "cadence_min": 1440, "daily_at_utc": "18:15"}
    if fog.get("init"):
        m["run"] = {"init": iso_z(fog["init"])}
    m["products"] = [product]
    return m


def main():
    site = Path(sys.argv[1] if len(sys.argv) > 1 else "docs")
    m = build_manifest(site)
    if m is None:
        print("manifest.json: docs/data/fog.json missing or without 'created', not written")
        return
    (site / "manifest.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    p = m["products"][0]
    print(f"manifest.json: fog.json {p['generated_at']}, init {p['data_time']}, errors {p['airports_error']}")


if __name__ == "__main__":
    main()
