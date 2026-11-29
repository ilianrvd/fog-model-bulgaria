import json
import datetime as dt

from manifest_json import build_manifest

NOW = dt.datetime(2026, 11, 29, 18, 16, 0, tzinfo=dt.timezone.utc)


def _fog(tmp_path, data):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "fog.json").write_text(json.dumps(data), encoding="utf-8")


def test_manifest(tmp_path):
    _fog(tmp_path, {"created": "2026-11-29T18:15:40Z", "init": "2026-11-29T18:00:00Z",
                    "airports": {"LBSF": {"summary": {}}, "LBGO": {"error": "no METAR"}}})
    m = build_manifest(tmp_path, NOW)
    p = m["products"][0]
    assert m["daily_at_utc"] == "18:15" and m["run"] == {"init": "2026-11-29T18:00:00Z"}
    assert p["generated_at"] == "2026-11-29T18:15:40Z" and p["data_time"] == "2026-11-29T18:00:00Z"
    assert p["airports_ok"] == ["LBSF"] and p["airports_error"] == ["LBGO"]


def test_no_fog_no_manifest(tmp_path):
    assert build_manifest(tmp_path, NOW) is None
