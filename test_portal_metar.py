from datetime import datetime, timezone
from portal_metar import select_latest

NOW = datetime(2026, 12, 6, 18, 16, tzinfo=timezone.utc)
DATA = {"reports": [
    {"id": "LBSF", "time": "2026-12-06T17:30:00Z", "raw": "LBSF 061730Z 00000KT 9999 02/01 Q1030"},
    {"id": "LBSF", "time": "2026-12-06T18:00:00Z", "raw": "LBSF 061800Z 00000KT 4000 BR 01/01 Q1030"},
    {"id": "LBGO", "time": "2026-12-06T17:00:00Z", "raw": "LBGO 061700Z 27005KT 9999 05/01 Q1018"},
    {"id": "XXXX", "time": "2026-12-06T18:00:00Z", "raw": "XXXX 061800Z"}]}


def test_newest_and_fresh_only():
    m = select_latest(DATA, ["LBSF", "LBGO", "LBWN"], NOW)
    assert m == {"LBSF": "LBSF 061800Z 00000KT 4000 BR 01/01 Q1030"}   # LBGO 76 min old -> OGIMET


def test_empty():
    assert select_latest(None, ["LBSF"], NOW) == {}
