"""Праг на вятъра за DYNAMIC (4.9 kt, 13.12.2026) и среден вятър за последния час."""
from datetime import datetime, timezone
from run_case import diagnose_regime, AIRPORT_CONFIG
from portal_metar import mean_wind_kt

PROF = {"hourly_profiles": []}


def _regime(metar, icao="LBSF"):
    return diagnose_regime(PROF, metar, AIRPORT_CONFIG[icao])[0]


def test_threshold_4p9_kt():
    assert _regime({"wind_speed": 4}) == "radiative"
    assert _regime({"wind_speed": 5}) == "dynamic"


def test_mean_1h_overrides_single_report():
    # LBSF 12.12.2026 18Z: 04 kt в съобщението, 10/9/4 kt за последния час
    assert _regime({"wind_speed": 4, "wind_speed_1h": 23 / 3}) == "dynamic"
    assert _regime({"wind_speed": 8, "wind_speed_1h": 3.0}) == "radiative"


def test_coastal_band_stays_advective():
    assert _regime({"wind_speed": 7}, "LBWN") == "advective"   # 3.6 m/s
    assert _regime({"wind_speed": 5}, "LBWN") == "dynamic"     # 2.6 m/s, над 4.9 kt
    assert _regime({"wind_speed": 9}, "LBWN") == "dynamic"


def test_mean_wind_kt_last_hour():
    now = datetime(2026, 12, 12, 18, 15, tzinfo=timezone.utc)
    data = {"reports": [
        {"id": "LBSF", "time": "2026-12-12T16:30:00Z", "wind_kt": 20},
        {"id": "LBSF", "time": "2026-12-12T17:00:00Z", "wind_kt": 10},
        {"id": "LBSF", "time": "2026-12-12T17:30:00Z", "wind_kt": 9},
        {"id": "LBSF", "time": "2026-12-12T18:00:00Z", "wind_kt": 4},
        {"id": "LBGO", "time": "2026-12-12T18:00:00Z", "wind_kt": None}]}
    w = mean_wind_kt(data, ["LBSF", "LBGO"], now)
    assert set(w) == {"LBSF"}
    assert abs(w["LBSF"] - 23 / 3) < 1e-9
