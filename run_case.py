"""
run_case.py
===========
Ретроспективен анализ на мъглен случай с исторически ICON-EU данни.
Използва Open-Meteo Historical Forecast API (безплатно, без ключ).

Употреба
--------
python run_case.py --date 2026-07-01 --hour 18                        # всички 5
python run_case.py --date 2026-07-01 --hour 18 --airports LBSF LBGO   # само избрани
python run_case.py --date 2026-07-01 --hour 18                        # всички 5
python run_case.py --date 2026-07-01 --hour 18 --hours 12 --no-nudge
"""

import sys, os, argparse, json, urllib.request, urllib.parse
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
import numpy as np
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(__file__))
from fog_model     import FogModel1D
from icon_reader   import AIRPORT_COORDS, PRESSURE_LEVELS, eps_r
import fog_model    # за set_solar_site — слънчева геометрия по дължина
from metar_parser  import parse_metar, apply_metar_correction
from output        import save_surface_csv, plot_forecast, print_summary_report
import pairing

# gust_regime (v20, 27.07.2026) — кои летища ползват двойния критерий
# вятър+порив при ПОЧАСОВАТА преоценка на режима. Отделен флаг от
# coastal, защото coastal управлява ADVECTIVE режима.
#
# Сух пробег 27.07 (dryrun_gust_regime.py, 264 случая) — дял на
# случаите, засегнати от критерия:
#     LBGO  HIT 0.0 %  FA 14.0 %   → включено
#     LBPD  HIT 0.0 %  FA 10.2 %   → включено
#     LBSF  HIT 10.9 % FA  9.0 %   → ИЗКЛЮЧЕНО
#
# София: решетъчен скан V∈[4..8]kt × Gust∈[8..16]kt показва, че
# LBSF_CLDY_2024-01-19 (реална мъгла, уловена от модела) е засегнат
# във ВСИЧКИТЕ 25 клетки. Праг, който пази HIT и хваща FA, не
# съществува — ICON вятърът в котловината описва слоя НАД инверсията,
# не приземния. Нужен е друг предиктор, не по-висок праг.
AIRPORT_CONFIG = {
    "LBSF": {"coastal": False, "tau_T": 3600,  "tau_qv": 10800},
    "LBWN": {"fix_soil": True, "coastal": True,  "gust_regime": True, "tau_T": 3600,  "tau_qv": 3600},
    "LBBG": {"coastal": True,  "gust_regime": True, "tau_T": 3600,  "tau_qv": 3600},
    # gust_thresholds (V_kt, Gust_kt) — по подразбиране (4.0, 8.0).
    # Механизмът е наличен и тестван; засега никое летище не го
    # предефинира.
    #
    # LBPD БЕЗ gust_regime (v22, 27.07.2026). Опитано и отхвърлено:
    #   v20 (праг 8):  CSI 0.316 → 0.316, MAE_T 2.53 → 2.60, 2 регресии
    #   v21 (праг 12): нула променени случая — критерият действа в две
    #     посоки и вдигането на прага прави ИЗЛИЗАНЕТО по-лесно, а
    #     щетата идваше оттам (2024-11-04, 20 UTC: V=1.0 kt, G=3.7 kt
    #     са под всеки праг → форсира RADIATIVE → MAE_T 1.82 → 4.51)
    #
    # Причината да се махне не са регресиите, а че цели грешната
    # популация. Разбор на 11-те FA по наблюдавана облачност:
    #   6 облачни нощи · 5 ясни (всичките CDRY) · 1-2 вятърни
    "LBPD": {"coastal": False, "tau_T": 3600,  "tau_qv": 10800},
    "LBGO": {"coastal": False, "gust_regime": True, "tau_T": 3600,  "tau_qv": 10800},
}

# МАХНАТО 30.07.2026 — мъртва конфигурация.
# BLACK_SEA_SST / get_sst() бяха дефинирани и НИКОГА не се викаха; същото
# за "sst_month", "N_d" и "sea_sector" в AIRPORT_CONFIG. Записваха се в
# config снимката на всеки базелайн и създаваха впечатление за активни
# настройки, каквито не бяха. N_d в модела е модулна константа 100e6 и се
# ползва само за ефективния радиус при отсядането; lwc_to_visibility не
# зависи от нея изобщо (чист Kunkel).
# Ако SST потрябва при работата по крайбрежните нощи — връща се съзнателно,
# заедно с кода, който я чете.

# ──────────────────────────────────────────────────────────────
# Historical Forecast API
# ──────────────────────────────────────────────────────────────

def fetch_icon_historical(icao: str, date_str: str, hour0: int,
                          forecast_hours: int = 13) -> dict:
    """
    Изтегля исторически ICON-EU профил от Open-Meteo.

    Параметри
    ----------
    icao          : ICAO код
    date_str      : дата 'YYYY-MM-DD'
    hour0         : начален UTC час (0-23)
    forecast_hours: брой часове напред
    """
    coords = AIRPORT_COORDS[icao]
    lat, lon, elev = coords["lat"], coords["lon"], coords["elev"]

    # Нивови променливи
    level_vars = []
    for lev in PRESSURE_LEVELS:
        level_vars += [
            f"temperature_{lev}hPa",
            f"relativehumidity_{lev}hPa",
            f"geopotential_height_{lev}hPa",
            f"windspeed_{lev}hPa",
            f"winddirection_{lev}hPa",
        ]

    surface_vars = [
        "temperature_2m", "dewpoint_2m", "surface_pressure",
        "windspeed_10m",  "winddirection_10m", "relativehumidity_2m",
        "windgusts_10m",
        "soil_temperature_0cm",   # за Force-Restore soil flux
        "cloudcover", "cloudcover_low", "cloudcover_mid", "cloudcover_high",
        "precipitation",
    ]

    # Крайна дата (може да е следващия ден)
    dt_start = datetime.strptime(date_str, "%Y-%m-%d")
    dt_end   = dt_start + timedelta(days=1)
    end_str  = dt_end.strftime("%Y-%m-%d")

    params = {
        "latitude"    : lat,
        "longitude"   : lon,
        "hourly"      : ",".join(surface_vars + level_vars),
        "start_date"  : date_str,
        "end_date"    : end_str,
        "timezone"    : "UTC",
        "models"      : "icon_eu",
    }

    # Historical Forecast API endpoint
    url = ("https://historical-forecast-api.open-meteo.com/v1/forecast?"
           + urllib.parse.urlencode(params))

    print(f"[ICON-EU HIST] {icao} {date_str} {hour0:02d}UTC")
    print(f"[ICON-EU HIST] URL: {url[:80]}...")

    req = urllib.request.Request(url, headers={
        "User-Agent": "fog-model-dprvd/1.0 (aviation-met@bulatsa.bg)"
    })

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Open-Meteo HTTP грешка: {e.code} — "
                           f"Историческите данни може да не са налични за тази дата.")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Мрежова грешка: {e.reason}")

    hourly = data["hourly"]
    times  = hourly["time"]

    # Намери t0 индекса
    t0_str = f"{date_str}T{hour0:02d}:00"
    try:
        t0_idx = times.index(t0_str)
    except ValueError:
        raise RuntimeError(f"Часът {t0_str} не е намерен в данните. "
                           f"Налични часове: {times[:5]}...{times[-3:]}")

    print(f"[ICON-EU HIST] Намерен час: {times[t0_idx]}  (idx={t0_idx})")

    # Извличаме профил за t0
    profile = _extract_single_profile(hourly, times, t0_idx, PRESSURE_LEVELS, elev)
    if profile is None:
        raise RuntimeError("Недостатъчно нива в профила.")

    # Приземна корекция с 2m данни
    T2m  = hourly.get("temperature_2m",    [None]*len(times))[t0_idx]
    Td2m = hourly.get("dewpoint_2m",       [None]*len(times))[t0_idx]
    ws10 = hourly.get("windspeed_10m",     [None]*len(times))[t0_idx]
    wd10 = hourly.get("winddirection_10m", [None]*len(times))[t0_idx]

    z   = profile["z"]
    T   = profile["T"]
    qv  = profile["qv"]
    p   = profile["p"]
    u   = profile["u"]
    v   = profile["v"]

    if T2m is not None:
        w = np.exp(-z / 80.0)
        T += (float(T2m) + 273.15 - T[0]) * w
        print(f"[ICON-EU HIST] T_2m={T2m:.1f}°C")

    if Td2m is not None:
        es_td = 611.2 * np.exp(17.67*float(Td2m)/(float(Td2m)+243.5))
        qv0   = eps_r * es_td / (p[0] - es_td)
        w = np.exp(-z / 80.0)
        qv += (qv0 - qv[0]) * w
        qv  = np.maximum(qv, 1e-8)

    if ws10 is not None and wd10 is not None:
        ws_ms = float(ws10) * (1000/3600)
        u10   = -ws_ms * np.sin(np.deg2rad(float(wd10)))
        v10   = -ws_ms * np.cos(np.deg2rad(float(wd10)))
        w = np.exp(-z / 100.0)
        u += (u10 - u[0]) * w
        v += (v10 - v[0]) * w

    # Почвена температура
    T_soil_val = hourly.get("soil_temperature_0cm", [None]*len(times))[t0_idx]
    T_soil_K   = (float(T_soil_val) + 273.15) if T_soil_val is not None else None
    if T_soil_K:
        print(f"[ICON-EU HIST] T_soil_0cm={T_soil_val:.1f}°C")

    print(f"[ICON-EU HIST] {len(z)} нива  T[0]={T[0]-273.15:.1f}°C  "
          f"qv[0]={qv[0]*1000:.2f} g/kg  p[0]={p[0]/100:.0f} hPa")

    # Hourly профили за nudging
    hourly_profiles = []
    for ti in range(t0_idx, min(t0_idx + forecast_hours + 1, len(times))):
        prof_t = _extract_single_profile(hourly, times, ti, PRESSURE_LEVELS, elev)
        if prof_t:
            # Приземна корекция за всеки час
            T2m_t  = hourly.get("temperature_2m",    [None]*len(times))[ti]
            Td2m_t = hourly.get("dewpoint_2m",       [None]*len(times))[ti]
            ws10_t = hourly.get("windspeed_10m",     [None]*len(times))[ti]
            wd10_t = hourly.get("winddirection_10m", [None]*len(times))[ti]
            gst_t  = hourly.get("windgusts_10m",     [None]*len(times))[ti]
            zt = prof_t["z"]
            if T2m_t is not None:
                wt = np.exp(-zt/80.)
                prof_t["T"] += (float(T2m_t)+273.15 - prof_t["T"][0]) * wt
            if Td2m_t is not None:
                es_t = 611.2*np.exp(17.67*float(Td2m_t)/(float(Td2m_t)+243.5))
                qv0t = eps_r*es_t/(prof_t["p"][0]-es_t)
                wt   = np.exp(-zt/80.)
                prof_t["qv"] += (qv0t - prof_t["qv"][0]) * wt
                prof_t["qv"]  = np.maximum(prof_t["qv"], 1e-8)
            # Приземна корекция на вятъра с ICON 10m продукт — същата
            # схема като при началния профил (t0). Без нея почасовите
            # профили носят чистия вятър от 1000 hPa баричното ниво,
            # който близо до земята се разминава силно с 10m полето
            # (LBWN 24.07.2026: 2.8kt барично срещу 9kt METAR/10m).
            # Това правеше reassessment сляп за реалния вятър, докато
            # началната диагноза (която ползва корекцията) беше вярна.
            if ws10_t is not None and wd10_t is not None:
                ws_ms_t = float(ws10_t) * (1000/3600)
                u10_t   = -ws_ms_t * np.sin(np.deg2rad(float(wd10_t)))
                v10_t   = -ws_ms_t * np.cos(np.deg2rad(float(wd10_t)))
                wtw     = np.exp(-zt/100.)
                prof_t["u"] = prof_t["u"] + (u10_t - prof_t["u"][0]) * wtw
                prof_t["v"] = prof_t["v"] + (v10_t - prof_t["v"][0]) * wtw
            # ICON порив (km/h → kt); None ако липсва
            prof_t["gust10"] = (float(gst_t) / 1.852) if gst_t is not None else None
            hourly_profiles.append(prof_t)

    print(f"[ICON-EU HIST] Nudging профили: {len(hourly_profiles)} часа")

    # Ефективна облачност (0–1) по час — за LW_down в SEB
    # (Crawford & Duchon). Ниските облаци тежат най-много, високите слабо.
    def _cf_at(ti):
        def g(name, scale=100.0):
            arr = hourly.get(name)
            v = arr[ti] if arr is not None and ti < len(arr) else None
            if v is None:
                return None
            return min(max(float(v) / scale, 0.0), 1.0) if scale else float(v)
        lo, mi, hi, tot = (g("cloudcover_low"), g("cloudcover_mid"),
                           g("cloudcover_high"), g("cloudcover"))
        rh2 = g("relativehumidity_2m")
        rh2 = rh2 if rh2 is not None else 0.0
        pr  = g("precipitation", scale=None)   # mm/h, сурова стойност
        pr  = pr if pr is not None else 0.0
        if lo is None and mi is None and hi is None:
            t = tot if tot is not None else 0.0
            return (t, 0.0, 0.0, rh2, pr)
        return (lo or 0.0, mi or 0.0, hi or 0.0, rh2, pr)

    cc_series = [_cf_at(ti)
                 for ti in range(t0_idx,
                                 min(t0_idx + forecast_hours + 1, len(times)))]
    if cc_series:
        _cfp = [1 - (1-l)*(1-0.7*m)*(1-0.25*h) for l, m, h, _r, _p in cc_series]
        _prp = [t[4] for t in cc_series]
        print(f"[ICON-EU HIST] Облачност cf(сурова): старт={_cfp[0]:.2f}  "
              f"мин={min(_cfp):.2f}  макс={max(_cfp):.2f}  "
              f"валеж макс={max(_prp):.1f}mm/h")

    return {
        "z"               : z,
        "T"               : T,
        "qv"              : qv,
        "p"               : p,
        "u"               : u,
        "v"               : v,
        "hour0"           : float(hour0),
        "valid_time"      : t0_str,
        "icao"            : icao,
        "hourly_profiles" : hourly_profiles,
        "T_soil"          : T_soil_K,
        "cc_series"       : cc_series,          # (lo,mid,hi) по час за SEB
    }


def _extract_single_profile(hourly, times, ti, levels, elev):
    """Извлича вертикален профил за един времеви индекс."""
    z_l, T_l, p_l, u_l, v_l, qv_l = [], [], [], [], [], []
    sfc_p = (hourly.get("surface_pressure", [1013]*len(times))[ti] or 1013)

    for lev in levels:
        if lev > sfc_p + 5:
            continue
        T_C = hourly.get(f"temperature_{lev}hPa",       [None]*len(times))[ti]
        rh  = hourly.get(f"relativehumidity_{lev}hPa",  [None]*len(times))[ti]
        z_m = hourly.get(f"geopotential_height_{lev}hPa",[None]*len(times))[ti]
        ws  = hourly.get(f"windspeed_{lev}hPa",         [None]*len(times))[ti]
        wd  = hourly.get(f"winddirection_{lev}hPa",     [None]*len(times))[ti]

        if None in (T_C, rh, z_m):
            continue

        T_K  = float(T_C) + 273.15
        rh_f = np.clip(float(rh)/100., 0., 1.)
        p_Pa = lev * 100.
        es   = 611.2 * np.exp(17.67*(T_K-273.15)/(T_K-273.15+243.5))
        qv   = max(eps_r * rh_f * es / (p_Pa - rh_f*es), 1e-8)
        ws_ms = float(ws or 0) * (1000/3600)
        wd_f  = float(wd or 0)
        z_agl = max(float(z_m) - elev, 2.)

        z_l.append(z_agl); T_l.append(T_K); p_l.append(p_Pa)
        qv_l.append(qv)
        u_l.append(-ws_ms * np.sin(np.deg2rad(wd_f)))
        v_l.append(-ws_ms * np.cos(np.deg2rad(wd_f)))

    if len(z_l) < 3:
        return None

    idx = np.argsort(z_l)
    return {
        "time": times[ti],
        "z"   : np.array(z_l)[idx],
        "T"   : np.array(T_l)[idx],
        "qv"  : np.array(qv_l)[idx],
        "p"   : np.array(p_l)[idx],
        "u"   : np.array(u_l)[idx],
        "v"   : np.array(v_l)[idx],
    }


# ──────────────────────────────────────────────────────────────
# Исторически METAR
# ──────────────────────────────────────────────────────────────

def fetch_metar_historical(icao_list: list, hours_back: int = 14) -> dict:
    """
    Изтегля METAR за последните hours_back часа.
    Връща dict {icao: [raw_str, ...]} — всички наблюдения.
    """
    ids_str = ",".join(icao_list)
    url = (f"https://aviationweather.gov/api/data/metar?"
           f"ids={ids_str}&format=json&hours={hours_back}")

    print(f"\n[METAR HIST] Изтегляне за {ids_str} (последните {hours_back}h)...")
    req = urllib.request.Request(url, headers={
        "User-Agent": "fog-model-dprvd/1.0",
        "Accept"    : "application/json",
    })

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        print(f"[METAR HIST] Грешка: {e}")
        return {}

    # Групираме по ICAO, сортирани по време
    result = {}
    for rec in data:
        icao = rec.get("icaoId") or rec.get("station_id", "")
        raw  = rec.get("rawOb")  or rec.get("raw_text", "")
        t    = rec.get("reportTime") or rec.get("obsTime", "")
        if icao and raw:
            result.setdefault(icao, []).append({"raw": raw, "time": str(t)})

    for icao in icao_list:
        obs = result.get(icao, [])
        print(f"[METAR HIST] {icao}: {len(obs)} наблюдения")
        for o in obs[:3]:   # покажи първите 3
            print(f"    {o['time']}  {o['raw']}")

    return result


def find_metar_at(all_obs: dict, icao: str, target_hour: int,
                  target_date: str) -> tuple:
    """
    Намира METAR най-близо до target_hour UTC на target_date.

    Връща: (raw_metar: str | None, actual_hour: int, actual_minute: int)
    — реалният час на намерения METAR, за да стартираме модела от него.
    """
    import re
    obs = all_obs.get(icao, [])
    target_min_total = target_hour * 60
    best_raw  = None
    best_diff = 91   # максимален прозорец ±90 мин
    best_h, best_mn = target_hour, 0

    for o in obs:
        t = o["time"]
        if target_date not in t:
            continue
        m = re.search(r'T(\d{2}):(\d{2})', t)
        if not m:
            continue
        h, mn = int(m[1]), int(m[2])
        diff = abs(h * 60 + mn - target_min_total)
        if diff < best_diff:
            best_diff = diff
            best_raw  = o["raw"]
            best_h, best_mn = h, mn

    if best_raw:
        print(f"[METAR] Намерен @ {best_h:02d}:{best_mn:02d} UTC  "
              f"(±{best_diff}min от заявения {target_hour:02d}:00)")
    return best_raw, best_h, best_mn



# ──────────────────────────────────────────────────────────────
# Диагностика на синоптичния режим
# ──────────────────────────────────────────────────────────────

def compute_forecast_changes(hourly_profiles: list, hours: int = 6) -> tuple:
    """
    Изчислява максималните промени в следващите `hours` часа
    от hourly ICON профилите.

    Връща: (dT850, dV_wind, dT_col, dqv_sfc)
      dT850   : макс. промяна на T @ ~850 hPa [K]
      dV_wind : макс. промяна на приземния вятър [m/s]
      dT_col  : макс. средна промяна на цялата колона [K]
      dqv_sfc : макс. промяна на qv @ z=0 [g/kg]
    """
    if not hourly_profiles:
        return 0.0, 0.0, 0.0, 0.0

    n = min(hours, len(hourly_profiles) - 1)
    p0 = hourly_profiles[0]

    dT850_max  = 0.0
    dV_max     = 0.0
    dT_col_max = 0.0
    dqv_max    = 0.0

    # Намираме индекса на ~850 hPa в профила (z ~ 1500m AGL)
    z0 = p0["z"]
    idx_850 = int(np.searchsorted(z0, 1500))
    idx_850 = min(idx_850, len(z0) - 1)

    # Приземен вятър от t=0
    ws0 = np.sqrt(p0["u"][0]**2 + p0["v"][0]**2)
    T850_0  = p0["T"][idx_850]
    T_col_0 = np.mean(p0["T"])
    qv0     = p0["qv"][0] * 1000.0   # g/kg

    for i in range(1, n + 1):
        pi = hourly_profiles[i]

        # Интерполираме на същата мрежа ако нивата се различават
        zi = pi["z"]
        idx_850i = min(int(np.searchsorted(zi, 1500)), len(zi)-1)

        dT850  = abs(float(pi["T"][idx_850i]) - float(T850_0))
        ws_i   = np.sqrt(pi["u"][0]**2 + pi["v"][0]**2)
        dV     = abs(float(ws_i) - float(ws0))
        dT_col = abs(float(np.mean(pi["T"])) - float(T_col_0))
        dqv    = abs(float(pi["qv"][0]) * 1000.0 - float(qv0))

        dT850_max  = max(dT850_max,  dT850)
        dV_max     = max(dV_max,     dV)
        dT_col_max = max(dT_col_max, dT_col)
        dqv_max    = max(dqv_max,    dqv)

    return dT850_max, dV_max, dT_col_max, dqv_max


# Праг на приземния вятър (kt) за DYNAMIC при диагнозата на режима.
# 13.12.2026 (Илиан): динамиката е над 4.9 kt (до тогава 4 m/s ≈ 7.8 kt).
DYN_WIND_KT = 4.9


def diagnose_regime(profile: dict, metar: dict, cfg: dict) -> tuple:
    """
    Определя синоптичния режим от текущото състояние И прогнозните профили.

    Сигнали (OR логика с йерархия):
      DYNAMIC  : ΔT850 > 2K  OR  ΔV_wind > 5 m/s         (силен)
      DYNAMIC  : ΔT_колона > 1.5K                          (среден)
      MODERATE : Δqv > 1 g/kg  OR  крайбрежно + V > 3m/s  (слаб)
      RADIATIVE: нищо от горните → без nudging

    Връща: (режим: str, tau: int|None, причина: str)
    """
    # Приземен вятър от METAR. При оперативния старт wind_speed_1h е средният
    # вятър от METAR за последния час (portal_metar.mean_wind_kt): единично
    # съобщение със затишие не обявява тиха нощ (LBSF 12.12.2026 18Z: 04 kt
    # между 09–10 kt преди и 08–12 kt след → RADIATIVE цяла нощ, фалшива мъгла).
    V_kt = metar.get("wind_speed_1h")
    if V_kt is None:
        V_kt = metar.get("wind_speed") or 0
    V_sfc = V_kt * 0.5144   # kt → m/s

    # Промени в следващите 6h от ICON
    hourly = profile.get("hourly_profiles", [])
    dT850, dV_wind, dT_col, dqv = compute_forecast_changes(hourly, hours=6)

    print(f"[РЕЖИМ] Сигнали: ΔT850={dT850:.1f}K  ΔV={dV_wind:.1f}m/s  "
          f"V_sfc={V_sfc:.1f}m/s")

    # ── Синоптични сигнали → DYNAMIC ──
    # Само T850 и вятър — надеждни индикатори за синоптична промяна.

    # Текущ вятър над DYN_WIND_KT → динамичен режим
    # (до 13.12.2026 прагът беше 4 m/s ≈ 7.8 kt; решение на Илиан: над 4.9 kt).
    # Крайбрежната лента 3–4 m/s остава за ADVECTIVE по-долу, както досега.
    coastal_band = bool(cfg.get("coastal")) and 3.0 < V_sfc <= 4.0
    if V_kt > DYN_WIND_KT and not coastal_band:
        return "dynamic", 10800, f"Текущ V={V_kt:.1f}kt > {DYN_WIND_KT}kt → динамичен режим"

    # Р3: Decoupling gate — при силна котловинна инверсия ΔT850 не стига долу
    # Инверсията изолира котловината от свободната атмосфера
    # Използваме profile["T"] и profile["z"] — оригиналните ICON нива (преди build_surface_layer)
    inversion_strength = 0.0
    if metar.get("T") is not None:
        T_sfc_metar = float(metar["T"]) + 273.15
        # Вземаме T и z на второто ICON ниво (z[1]) — след build_surface_layer z[0]=2m
        # Търсим ниво над 50m AGL за надежден инверсионен сигнал
        prof_z = profile.get("z", [])
        prof_T = profile.get("T", [])
        # Търсим първото ниво между 100-300m AGL — там инверсията е най-видима
        for iz in range(len(prof_z)):
            if float(prof_z[iz]) > 100.0:
                z_icon_0 = float(prof_z[iz])
                T_icon_0 = float(prof_T[iz])
                inversion_strength = (T_icon_0 - T_sfc_metar) / z_icon_0 * 100  # K/100m
                print(f"[DECOUPLING] T_sfc={T_sfc_metar-273.15:.1f}°C  T_icon={T_icon_0-273.15:.1f}°C  z={z_icon_0:.0f}m  inv={inversion_strength:.1f}K/100m")
                break

    # Ако инверсията е силна (>2K/100m) и вятърът е тих — котловината е откачена
    decoupled = (inversion_strength > 1.0 and V_sfc < 3.0)

    # Адвекция на въздушна маса на 850 hPa — само ако не е decoupled
    if dT850 > 2.0 and not decoupled:
        return "dynamic", 3600, f"ΔT850={dT850:.1f}K > 2K → адвекция на въздушна маса"
    elif dT850 > 2.0 and decoupled:
        print(f"[РЕЖИМ] ΔT850={dT850:.1f}K но инверсия {inversion_strength:.1f}K/100m + V={V_sfc:.1f}m/s → котловината е откачена, RADIATIVE")

    # Засилване на вятъра → ще разбие инверсията
    if dV_wind > 5.0:
        return "dynamic", 3600, f"ΔV={dV_wind:.1f}m/s > 5m/s → засилване на вятъра"

    # ── Крайбрежно с умерен вятър → ADVECTIVE τ=1h ──
    if cfg.get("coastal") and V_sfc > 3.0:
        return "advective", 3600, f"Крайбрежно, V={V_sfc:.1f}m/s → морска адвекция"

    # ── Нищо → RADIATIVE ──
    return "radiative", None, "Стационарна ситуация → радиационен случай, без nudging"

# ──────────────────────────────────────────────────────────────
# Nudging
# ──────────────────────────────────────────────────────────────

def apply_nudging(model, icon_prof, tau_T, tau_qv):
    """Двуканален nudging: T бързо, qv по-бавно."""
    # Защита: icon_prof може да има различен брой нива от model.z
    z_src = np.asarray(icon_prof["z"], dtype=float)
    if len(z_src) < 2:
        return   # недостатъчно нива за интерполация
    # Ограничаваме model.z до диапазона на icon_prof["z"]
    z_clip = np.clip(model.z, z_src[0], z_src[-1])
    T_i  = np.interp(z_clip, z_src, icon_prof["T"])
    qv_i = np.interp(z_clip, z_src, icon_prof["qv"])
    u_i  = np.interp(z_clip, z_src, icon_prof["u"])
    v_i  = np.interp(z_clip, z_src, icon_prof["v"])

    aT  = model.dt / tau_T
    aqv = model.dt / tau_qv

    model.T  += aT  * (T_i  - model.T)
    model.u  += aT  * (u_i  - model.u)
    model.v  += aT  * (v_i  - model.v)
    model.qv += aqv * (qv_i - model.qv)
    model.qv  = np.maximum(model.qv, 1e-8)
    # ql никога не се nudge-ва


# ──────────────────────────────────────────────────────────────
# ОБЩИ ФУНКЦИИ (20.10.2026) — един източник за трите пътя:
# run_case.py, verify_cases.py, run_operational.py
#
# Логиката е ПРЕНЕСЕНА дословно от run_case(). Преди тази дата беше
# написана три пъти; оперативното копие се разминаваше (празно
# наблюдение {}, без двоен критерий, без fix_soil, без cc_series,
# обърнат брояч). Всяка промяна в режимния автомат или в началното
# състояние се прави ТУК — и трите пътя я получават заедно.
# ──────────────────────────────────────────────────────────────

def init_model_state(model, profile: dict, cfg: dict, z_model) -> None:
    """
    Начално състояние на модела след конструктора: облачност за SEB,
    почва (с fix_soil за LBWN) и начална водност ql.
    Дословно от run_case(); verify_cases.run_model() е еднакъв.
    """
    # Облачност за SEB LW_down — (lo,mid,hi,rh2,pr) по час; дискриминацията
    # мъгла-vs-облак става в runtime по собствената приземна RH
    model.cc_series = profile.get("cc_series", [])

    # Почвените температури от ICON
    T_soil_icon = profile.get("T_soil")
    if T_soil_icon is not None:
        model.T_soil = float(T_soil_icon)
        # fix_soil (LBWN): Варна е в процеп между езеро и море — ICON
        # няма наземна клетка там, T_soil идва морска (0-3°C вместо
        # реални 8-14°C), което убива почвения топлинен поток и
        # причинява тежко преохлаждане. Корекция: T_soil = max(ICON,
        # T_air_2m + 2°C) само когато ICON < 5°C (ясен признак за морска
        # клетка). model.T[0] тук е приземното ниво НА МОДЕЛА (от METAR
        # чрез build_surface_layer), не ICON профилното ниво на 229m.
        if cfg.get("fix_soil") and (model.T_soil - 273.15) < 5.0:
            model.T_soil = max(model.T_soil, float(model.T[0]) + 2.0)
        model.T_skin = float(model.T_soil)   # старт: повърхността ≈ почвата
        model.T_skin = min(model.T_skin, model.T[0])  # не по-топла от въздуха

    # ql_init може да има различна дължина от profile["z"] след
    # build_surface_layer. Прилага се само ако има мъгла в METAR.
    ql_init_raw = profile.get("ql_init", None)
    if ql_init_raw is not None and len(ql_init_raw) == len(profile["z"]):
        model.ql = np.interp(z_model, profile["z"], ql_init_raw)
    elif ql_init_raw is not None and np.any(np.array(ql_init_raw) > 0):
        # Мъгла в METAR — инициализираме с малко LWC в долните 50m
        model.ql = np.where(z_model < 50, float(np.max(ql_init_raw)), 0.0)
    else:
        model.ql = np.zeros(len(z_model))


def reassess_regime(current_regime: str, current_tau, pending_regime,
                    pending_count: int, hour_now: float, doy: int,
                    hourly_profs: list, prof_idx: int,
                    metar_dict: dict, cfg: dict) -> dict:
    """
    Почасова преоценка на режима. Вика се в края на всеки цял час.

    Вход
      current_regime, current_tau : текущо състояние
      pending_regime, pending_count: кандидат за смяна и брой поредни часа
      hour_now     : UTC час (0-24) в момента на преоценката
      doy          : ден от годината
      hourly_profs : всички почасови ICON профили от старта
      prof_idx     : индекс на текущия час в hourly_profs
      metar_dict   : СТАРТОВИЯТ METAR (замразен) — никога {}
      cfg          : AIRPORT_CONFIG[icao]

    Изход (dict)
      regime, tau     : режимът след преоценката
      reason          : причината на кандидата
      pending_regime, pending_count : новото pending състояние
      changed         : True ако режимът е сменен в този час
      from_regime     : режимът преди преоценката
    """
    from fog_model import _sin_elevation
    import io as _io, sys as _sys

    hour_next   = (hour_now + 1) % 24
    sin_el      = _sin_elevation(hour_now,  doy)
    sin_el_next = _sin_elevation(hour_next, doy)
    is_sunrise  = sin_el > 0.05 and sin_el_next > sin_el
    is_sunset   = sin_el > 0.05 and sin_el_next < sin_el

    # Диагностика от ICON профилите напред
    remaining_profs = hourly_profs[prof_idx:]
    if len(remaining_profs) < 3:
        remaining_profs = hourly_profs[-3:]

    # D4 FIX / v20: при летищата с gust_regime (LBWN, LBBG, LBGO) се
    # подава текущият ICON приземен вятър през двойния критерий
    # вятър+порив. Останалите (LBSF, LBPD) — замразеният стартов METAR,
    # НЕ празен {} (иначе V_sfc=0 и правилата „V > DYN_WIND_KT → dynamic" и
    # „крайбрежно + V > 3 m/s → advective" никога не се задействат).
    # Историята на решенията — виж коментарите в AIRPORT_CONFIG.
    if cfg.get("gust_regime"):
        #   RADIATIVE/ADVECTIVE → DYNAMIC :  V >= 4kt И Gust >= 8kt
        #   DYNAMIC → RADIATIVE           :  V <  4kt И Gust <  8kt
        #   смесено                       :  запазва текущия режим
        # 20.0 е SENTINEL (> прага DYN_WIND_KT в diagnose_regime),
        # а не измерена стойност — начин да се форсира DYNAMIC; 0.0 —
        # начин да се форсира излизане. Fallback към реалния вятър,
        # ако поривът липсва.
        _cur_wind = hourly_profs[min(prof_idx, len(hourly_profs) - 1)]
        _cur_u = float(_cur_wind["u"][0]) if "u" in _cur_wind else 0.0
        _cur_v = float(_cur_wind["v"][0]) if "v" in _cur_wind else 0.0
        _cur_wspd_kt = float(np.hypot(_cur_u, _cur_v)) / 0.5144
        _gust_kt = _cur_wind.get("gust10")

        _v_thr, _g_thr = cfg.get("gust_thresholds", (4.0, 8.0))

        metar_reassess = dict(metar_dict)
        metar_reassess.pop("wind_speed_1h", None)   # тук решава ICON вятърът
        if _gust_kt is None:
            metar_reassess["wind_speed"] = _cur_wspd_kt
        elif current_regime == "dynamic":
            # Излизане само ако И двете са под праг
            if _cur_wspd_kt < _v_thr and _gust_kt < _g_thr:
                metar_reassess["wind_speed"] = 0.0
            else:
                metar_reassess["wind_speed"] = 20.0
        else:
            # Влизане само ако И двете са над праг
            if _cur_wspd_kt >= _v_thr and _gust_kt >= _g_thr:
                metar_reassess["wind_speed"] = 20.0
            else:
                metar_reassess["wind_speed"] = _cur_wspd_kt
    else:
        metar_reassess = metar_dict

    _old_stdout = _sys.stdout
    _sys.stdout = _io.StringIO()
    try:
        cand_regime, cand_tau, cand_reason = diagnose_regime(
            {"hourly_profiles": remaining_profs}, metar_reassess, cfg)
    finally:
        _sys.stdout = _old_stdout

    # ── Специални правила за изгрев/залез ──
    # Изгрев → RADIATIVE → DYNAMIC (веднага, без изчакване)
    if is_sunrise and current_regime == "radiative":
        cand_regime = "dynamic"
        cand_tau    = 7200
        cand_reason = f"Изгрев (sin_el={sin_el:.2f}↑) → nudging T τ=2h"

    # При изгрев не се връщаме към RADIATIVE
    if current_regime == "dynamic" and cand_regime == "radiative" and is_sunrise:
        cand_regime = "dynamic"
        cand_tau    = current_tau
        cand_reason = "Изгрев продължава — задържаме DYNAMIC"

    # Залез + тихо → DYNAMIC → RADIATIVE позволено (без специално действие)
    if current_regime == "dynamic" and cand_regime == "radiative" and is_sunset:
        pass

    # ── Правило за 2 последователни часа ──
    new_regime, new_tau, changed = current_regime, current_tau, False
    if cand_regime != current_regime:
        if cand_regime == pending_regime:
            pending_count += 1
        else:
            pending_regime = cand_regime
            pending_count  = 1

        # Смяна при 2 последователни часа (или веднага при изгрев)
        threshold = 1 if is_sunrise else 2
        if pending_count >= threshold:
            new_regime, new_tau, changed = cand_regime, cand_tau, True
            pending_regime = None
            pending_count  = 0
    else:
        # Режимът потвърден — нулираме pending
        pending_regime = None
        pending_count  = 0

    return {
        "regime"        : new_regime,
        "tau"           : new_tau,
        "reason"        : cand_reason,
        "pending_regime": pending_regime,
        "pending_count" : pending_count,
        "changed"       : changed,
        "from_regime"   : current_regime,
    }



# ──────────────────────────────────────────────────────────────
# Приземна параметризация (COBEL-ABLE стил)
# ──────────────────────────────────────────────────────────────

def build_surface_layer(profile: dict, metar: dict, doy: int) -> dict:
    """
    Конструира реалистичен приземен слой (0-300m AGL) от METAR
    и го залепя към ICON профила отгоре.

    Физика:
    - T при z=2m = METAR T
    - Td при z=2m = METAR Td → qv приземно
    - Температурен профил в инверсионния слой (0-150m):
        при стабилна нощ: +0.5 K/100m (слаба инверсия)
        при неутрален:     -0.65 K/100m (сух адиабат)
    - Преход към ICON профила между 150-300m AGL
    - Долните нива на ICON се заменят, горните остават

    Параметри
    ----------
    profile : dict от fetch_icon_historical
    metar   : dict от parse_metar
    doy     : ден от годината

    Връща обновен profile dict
    """
    import numpy as np
    from fog_model import sat_vapor_pressure, eps_r, Rd, g

    if metar.get("T") is None:
        return profile   # без METAR данни — оставяме ICON

    T_sfc  = metar["T"]  + 273.15   # K
    Td_sfc = (metar["Td"] + 273.15) if metar.get("Td") is not None else T_sfc - 3.0

    # Нощен час → инверсия; дневен → неутрален
    hour = metar.get("hour", 0) or 0
    is_night = (hour >= 18 or hour <= 8)

    # Вертикален температурен градиент в приземния слой
    # Приоритет: изчисляваме от METAR (2m) и първото ICON ниво
    # Това улавя реалната инверсия вместо да предполагаме фиксирана
    z_icon_0 = float(profile["z"][0]) if len(profile["z"]) > 0 else 200.0
    T_icon_0 = float(profile["T"][0]) if len(profile["T"]) > 0 else T_sfc + 2.0

    if z_icon_0 > 10.0:
        # Реален градиент от METAR до първото ICON ниво
        dT_dz_real = (T_icon_0 - T_sfc) / z_icon_0   # K/m
        # Физически граници: -10 K/km (суперадиабат) до +30 K/km (силна инверсия)
        dT_dz = float(np.clip(dT_dz_real, -10.0/1000.0, 30.0/1000.0))
        source = f"METAR→ICON ({z_icon_0:.0f}m): {dT_dz*1000:.1f} K/km"
    else:
        # Fallback при липса на ICON нива
        if is_night:
            dT_dz = +3.0 / 1000.0
        else:
            dT_dz = -6.5 / 1000.0
        source = "фиксиран fallback"

    # Строим нива 2-300m с 10m стъпка
    z_sfc   = np.arange(2, 302, 10, dtype=float)   # 30 нива
    T_sfc_v = T_sfc + dT_dz * z_sfc                # линеен профил в долния слой
    print(f"[SFC LAYER] dT/dz={dT_dz*1000:+.1f} K/km  ({source})")

    # qv от Td (приземно), намалява с височина
    es_sfc  = sat_vapor_pressure(Td_sfc)
    p_sfc   = profile["p"][0] if len(profile["p"]) > 0 else 95000.0
    qv_sfc  = eps_r * es_sfc / (p_sfc - es_sfc)
    # qv намалява бавно с exp скала ~800m (почти постоянна в PBL)
    qv_sfc_v = qv_sfc * np.exp(-z_sfc / 800.0) + 1e-8

    # Налягане по хидростатика
    rho_sfc = p_sfc / (Rd * T_sfc)
    p_sfc_v = p_sfc * np.exp(-g * z_sfc / (Rd * T_sfc))

    # Вятър: интерполираме от METAR приземен вятър към ICON
    if metar.get("wind_speed") is not None:
        ws_ms = metar["wind_speed"] * 0.5144
        wd    = metar.get("wind_dir") or 0
        u_sfc = -ws_ms * np.sin(np.deg2rad(wd))
        v_sfc = -ws_ms * np.cos(np.deg2rad(wd))
    else:
        u_sfc = profile["u"][0]
        v_sfc = profile["v"][0]

    # Вятърът нараства логаритмично с z (log-law)
    z0 = 0.1   # аеродинамична грапавост [m]
    log_fac = np.log(np.maximum(z_sfc, 1.0) / z0) / np.log(10.0 / z0)
    log_fac = np.clip(log_fac, 0.0, 1.5)
    u_sfc_v  = u_sfc * log_fac
    v_sfc_v  = v_sfc * log_fac

    # ── Залепване към ICON профила ──
    # Намираме индекса в ICON където z > 300m
    z_icon = profile["z"]
    idx_join = np.searchsorted(z_icon, 300.0)
    idx_join = max(idx_join, 1)   # поне 1 ниво от ICON

    # Преходна зона: blending между 150-300m
    z_icon_upper = z_icon[idx_join:]
    T_icon_upper = profile["T"][idx_join:]
    qv_icon_upper = profile["qv"][idx_join:]
    p_icon_upper  = profile["p"][idx_join:]
    u_icon_upper  = profile["u"][idx_join:]
    v_icon_upper  = profile["v"][idx_join:]

    # Обединен профил
    z_new  = np.concatenate([z_sfc,       z_icon_upper])
    T_new  = np.concatenate([T_sfc_v,     T_icon_upper])
    qv_new = np.concatenate([qv_sfc_v,    qv_icon_upper])
    p_new  = np.concatenate([p_sfc_v,     p_icon_upper])
    u_new  = np.concatenate([u_sfc_v,     u_icon_upper])
    v_new  = np.concatenate([v_sfc_v,     v_icon_upper])

    # Сортиране по z и премахване на дубликати
    idx = np.argsort(z_new)
    z_new  = z_new[idx];  T_new  = T_new[idx]
    qv_new = qv_new[idx]; p_new  = p_new[idx]
    u_new  = u_new[idx];  v_new  = v_new[idx]

    # Премахваме дублирани z стойности (могат да се появят при залепването)
    _, unique_idx = np.unique(z_new, return_index=True)
    z_new  = z_new[unique_idx];  T_new  = T_new[unique_idx]
    qv_new = qv_new[unique_idx]; p_new  = p_new[unique_idx]
    u_new  = u_new[unique_idx];  v_new  = v_new[unique_idx]

    print(f"[SFC LAYER] Построен от METAR: T={T_sfc-273.15:.1f}°C  "
          f"Td={Td_sfc-273.15:.1f}°C  {'инверсия' if is_night else 'неутрален'}")
    print(f"[SFC LAYER] {len(z_new)} нива  "
          f"z=[{z_new[0]:.0f}–{z_new[-1]:.0f}m]  "
          f"T[0]={T_new[0]-273.15:.1f}°C  T[5]={T_new[5]-273.15:.1f}°C")

    prof = dict(profile)
    prof["z"]  = z_new
    prof["T"]  = T_new
    prof["qv"] = np.maximum(qv_new, 1e-8)
    prof["p"]  = p_new
    prof["u"]  = u_new
    prof["v"]  = v_new
    return prof

# ──────────────────────────────────────────────────────────────
# Основна функция
# ──────────────────────────────────────────────────────────────

def run_case(icao: str, date_str: str, hour0: int,
             metar_raw: str | None, hours: float = 12.0,
             dt: float = 60.0, use_nudging: bool = True,
             out_dir: str = "case_output",
             obs_hourly: list = None) -> list:

    cfg = AIRPORT_CONFIG[icao]
    print(f"\n{'═'*60}")
    print(f"  {icao}  {AIRPORT_COORDS[icao]['name']}  |  {date_str} {hour0:02d} UTC")
    print(f"{'═'*60}")

    # 1. ICON исторически профил
    profile = fetch_icon_historical(icao, date_str, hour0,
                                    forecast_hours=int(hours)+1)

    # 2. METAR корекция
    metar_dict = {}
    if metar_raw:
        metar_dict = parse_metar(metar_raw)
        profile    = apply_metar_correction(profile, metar_dict)
        print(f"[METAR] {metar_raw[:60]}...")
    else:
        profile.setdefault("ql_init", np.zeros_like(profile["T"]))
        print("[METAR] Няма наблюдение — без корекция")

    # 3. Ден от годината (нужен за радиация и приземен слой)
    from datetime import datetime
    doy = datetime.strptime(date_str, "%Y-%m-%d").timetuple().tm_yday

    # 4. Приземна параметризация — COBEL-ABLE стил
    # Строим долния слой от METAR, залепяме към ICON горния
    profile = build_surface_layer(profile, metar_dict, doy)

    # 5. Инициализация на модела
    # Р2: Логаритмична вертикална мрежа (Tardif 2007)
    # Фина при земята (Δz~0.14m @ z=0.5m), груба горе (Δz~100m @ z=2000m)
    # Критично за приземното охлаждане и образуването на мъгла
    z_log   = np.logspace(np.log10(0.5), np.log10(50), 20)
    z_lin   = np.linspace(55, 2000, 20)
    z_model = np.concatenate([z_log, z_lin])
    T_m  = np.interp(z_model, profile["z"], profile["T"])
    qv_m = np.interp(z_model, profile["z"], profile["qv"])
    p_m  = np.interp(z_model, profile["z"], profile["p"])
    u_m  = np.interp(z_model, profile["z"], profile["u"])
    v_m  = np.interp(z_model, profile["z"], profile["v"])

    # Слънчевата геометрия зависи от географската ДЪЛЖИНА (поправка
    # 31.07.2026). Задава се преди пробега — модулните функции в
    # fog_model я четат оттам.
    _c = AIRPORT_COORDS[icao]
    fog_model.set_solar_site(_c["lat"], _c["lon"])

    model = FogModel1D(z_model, T_m, qv_m, p_m, u_m, v_m,
                       hour0=float(hour0), dt=dt, day_of_year=doy)

    # Облачност, почва (fix_soil) и начална водност — общата функция
    init_model_state(model, profile, cfg, z_model)
    T_soil_icon = profile.get("T_soil")
    if T_soil_icon is not None:
        print(f"[SOIL] T_soil от ICON: {T_soil_icon-273.15:.1f}°C  "
              f"(T_air={T_m[0]-273.15:.1f}°C  ΔT={T_m[0]-T_soil_icon:+.1f}K)")
    else:
        print(f"[SOIL] T_soil не е налична — използваме T_air")

    # 5. Диагностика на режима
    regime, tau, reason = diagnose_regime(profile, metar_dict, cfg)
    print(f"[РЕЖИМ] {regime.upper()}  —  {reason}")
    if tau:
        print(f"[РЕЖИМ] τ_relax = {tau//3600}h")
    else:
        print(f"[РЕЖИМ] Без nudging — 1D физика управлява")

    # 6. Интеграция
    steps_total  = int(hours * 3600 / dt)
    steps_per_hr = int(3600 / dt)
    steps_out    = int(pairing.OUTPUT_INTERVAL_MIN * 60 / dt)
    hourly_profs = profile.get("hourly_profiles", [])

    model.diagnose()
    r0 = model.history[-1]
    print(f"\n{'Час UTC':>8} | {'T°C':>6} | {'RH%':>5} | {'LWC g/m³':>9} | {'VIS m':>7} | CAT | {'V_ICON':>8} | {'Gust':>5} | {'cf':>5} | {'V_MET':>5} | {'T_MET':>5}")
    print("-"*101)
    # ICON вятър и cf при старта
    _ip0 = hourly_profs[0] if hourly_profs else {}
    _u0 = float(_ip0.get("u",[0])[0]); _v0 = float(_ip0.get("v",[0])[0])
    _w0_kt = ((_u0**2+_v0**2)**0.5)/0.5144
    _cf0 = float(model.cc_series[0][0]*0.4 + model.cc_series[0][1]*0.7 + model.cc_series[0][2]*0.25) if model.cc_series else 0.0
    _g0 = _ip0.get("gust10") if _ip0 else None
    _g0s = f"{_g0:5.1f}" if _g0 is not None else "   --"
    _v0m = f"{metar_dict.get('wind_speed',0.0):5.1f}" if metar_dict.get('wind_speed') is not None else "   --"
    _t0m = f"{metar_dict.get('T',0.0):5.1f}" if metar_dict.get('T') is not None else "   --"
    print(f"{r0['hour_utc']:8.1f} | {r0['T_sfc']-273.15:6.1f} | "
          f"{r0['rh_sfc']*100:5.1f} | {r0['ql_sfc']*1000:9.4f} | "
          f"{r0['vis_sfc']:7.0f} | {r0['cat']:3} | {_w0_kt:8.1f} | {_g0s:>5} | {_cf0:5.2f} | {_v0m:>5} | {_t0m:>5}")

    # Текущ режим и tau — ще се преоценяват hourly
    current_regime = regime
    current_tau    = tau
    pending_regime = None   # кандидат за смяна (трябва 2 последователни часа)
    pending_count  = 0      # брой последователни часа с новия режим

    for step in range(1, steps_total + 1):
        model.step()

        hour_elapsed = step * dt / 3600.0
        prof_idx     = min(int(hour_elapsed), len(hourly_profs) - 1)

        # ── Hourly reassessment на режима — общата функция ─────────────
        if step % steps_per_hr == 0 and hourly_profs:
            hour_now = (float(hour0) + hour_elapsed) % 24
            ra = reassess_regime(current_regime, current_tau,
                                 pending_regime, pending_count,
                                 hour_now, doy, hourly_profs, prof_idx,
                                 metar_dict, cfg)
            if ra["changed"]:
                print(f"  [РЕЖИМ →] {hour_now:.0f}UTC: "
                      f"{current_regime.upper()} → {ra['regime'].upper()} | {ra['reason']}")
            current_regime = ra["regime"]
            current_tau    = ra["tau"]
            pending_regime = ra["pending_regime"]
            pending_count  = ra["pending_count"]

        # ── Nudging с текущия режим ────────────────────────────────────
        if use_nudging and current_tau and hourly_profs:
            apply_nudging(model, hourly_profs[prof_idx],
                          cfg["tau_T"], current_tau)

        # Снимка на състоянието — на всеки OUTPUT_INTERVAL_MIN минути
        if step % steps_out == 0:
            r = model.diagnose()

        # Операторската таблица остава ЧАСОВА — иначе се удвоява без полза
        if step % steps_per_hr == 0:
            r = model.history[-1]
            # ICON вятър и cf за текущия час
            # V_ICON е на най-ниското ICON барично ниво (~30-100m AGL)
            _pi = hourly_profs[min(prof_idx, len(hourly_profs)-1)] if hourly_profs else {}
            _ui = float(_pi.get("u",[0])[0]); _vi = float(_pi.get("v",[0])[0])
            _wi_kt = ((_ui**2+_vi**2)**0.5)/0.5144
            _gi = _pi.get("gust10") if _pi else None
            _gis = f"{_gi:5.1f}" if _gi is not None else "   --"
            _cci = model.cc_series[min(int(model.time//3600), len(model.cc_series)-1)] if model.cc_series else [0,0,0]
            _cfi = float(_cci[0]*0.4 + _cci[1]*0.7 + _cci[2]*0.25)
            import re as _re
            _vm = '--'; _tm = '--'
            if obs_hourly:
                _th = int(r['hour_utc']) % 24
                for _o in obs_hourly:
                    _rm = _re.search(r'T(\d{2}):\d{2}', _o.get('time',''))
                    if _rm and int(_rm.group(1)) == _th:
                        _pm = parse_metar(_o.get('raw',''))
                        if _pm.get('wind_speed') is not None: _vm = f"{_pm['wind_speed']:.0f}"
                        if _pm.get('T') is not None: _tm = f"{_pm['T']:.1f}"
                        break
            print(f"{r['hour_utc']:8.1f} | {r['T_sfc']-273.15:6.1f} | "
                  f"{r['rh_sfc']*100:5.1f} | {r['ql_sfc']*1000:9.4f} | "
                  f"{r['vis_sfc']:7.0f} | {r['cat']:3} | {_wi_kt:8.1f} | {_gis:>5} | {_cfi:5.2f} | {_vm:>5} | {_tm:>5}")


    # 5. Изход
    os.makedirs(out_dir, exist_ok=True)
    label = f"{icao}_{date_str}_{hour0:02d}UTC"
    save_surface_csv(model.history,
                     out_path=os.path.join(out_dir, f"{label}_forecast.csv"))
    plot_forecast(model.history,
                  out_png=os.path.join(out_dir, f"{label}_forecast.png"))
    print_summary_report(model.history, station=icao)

    return model.history


# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Ретроспективен анализ на мъглен случай — ICON-EU + METAR")
    parser.add_argument("--date",     required=True,
                        help="Дата на инициализацията YYYY-MM-DD")
    parser.add_argument("--hour",     type=int, required=True,
                        help="UTC час на инициализацията (0-23)")
    parser.add_argument("--airports", nargs="*",
                        default=["LBSF", "LBWN", "LBBG", "LBPD", "LBGO"])
    parser.add_argument("--hours",    type=float, default=12.0)
    parser.add_argument("--dt",       type=float, default=60.0)
    parser.add_argument("--no-nudge",     action="store_true")
    parser.add_argument("--metar-source", type=str, default="awc",
                        choices=["awc","iem","ogimet"],
                        help="awc=aviationweather.gov  iem=Iowa State  ogimet=OGIMET (препоръчан за архив)")
    parser.add_argument("--verify",       action="store_true",
                        help="Верификация с реални METAR след прогнозата")
    parser.add_argument("--out",      type=str, default="case_output")
    args = parser.parse_args()

    airports = [a.upper() for a in args.airports]
    valid = ["LBSF", "LBWN", "LBBG", "LBPD", "LBGO"]
    airports = [a for a in airports if a in valid]
    if not airports:
        print(f"[ГРЕШКА] Невалидни ICAO кодове. Налични: {', '.join(valid)}")
        sys.exit(1)

    print(f"\n{'═'*60}")
    print(f"  РЕТРОСПЕКТИВЕН АНАЛИЗ — {args.date} {args.hour:02d} UTC")
    print(f"  Летища: {', '.join(airports)}")
    print(f"  Прогноза: +{args.hours:.0f}h")
    print(f"{'═'*60}")

    # Изтегли METAR — избор на източник
    if args.metar_source == "iem":
        from iem_fetcher import fetch_all_iem
        from datetime import datetime as _dt, timedelta as _td
        print(f"[METAR] Източник: Iowa State IEM архив")
        dt_next = (_dt.strptime(args.date, "%Y-%m-%d") + _td(days=1)).strftime("%Y-%m-%d")
        obs1 = fetch_all_iem(airports, args.date)
        obs2 = fetch_all_iem(airports, dt_next)
        all_metars = {}
        _raw = {}
        for icao in airports:
            combined = obs1.get(icao,[]) + obs2.get(icao,[])
            _raw[icao] = combined
            all_metars[icao] = [{"time": o["time"], "raw": o.get("raw","")} for o in combined]
        all_metars["_raw"] = _raw
    elif args.metar_source == "ogimet":
        from ogimet_fetcher import fetch_all_ogimet
        print(f"[METAR] Източник: OGIMET архив")
        obs_ogimet = fetch_all_ogimet(airports, args.date,
                                       hour0=args.hour, hours=int(args.hours)+4)
        all_metars = {}
        for icao in airports:
            all_metars[icao] = [{"time": o["time"], "raw": o.get("raw","")}
                                  for o in obs_ogimet.get(icao,[])]
        all_metars["_raw"] = obs_ogimet
    else:
        print(f"[METAR] Източник: aviationweather.gov")
        hours_back = int(args.hours) + 4
        all_metars = fetch_metar_historical(airports, hours_back=hours_back)
        all_metars["_raw"] = {}

    # Пусни модела за всяко летище
    all_results = {}
    for icao in airports:
        metar_raw, metar_h, metar_mn = find_metar_at(all_metars, icao, args.hour, args.date)
        # Стартираме от часа на METAR, не от заявения час
        actual_hour = metar_h if metar_raw else args.hour
        if metar_raw:
            print(f"\n[{icao}] METAR @ {metar_h:02d}:{metar_mn:02d}UTC: {metar_raw}")
            if actual_hour != args.hour:
                print(f"[{icao}] Стартираме от {actual_hour:02d}:00 UTC (METAR час)")
        else:
            print(f"\n[{icao}] Няма METAR за {args.hour:02d}UTC")

        try:
            history = run_case(
                icao       = icao,
                date_str   = args.date,
                hour0      = actual_hour,
                metar_raw  = metar_raw,
                hours      = args.hours,
                dt         = args.dt,
                use_nudging= not args.no_nudge,
                out_dir    = args.out,
                obs_hourly = all_metars.get("_raw", {}).get(icao, []),
            )
            all_results[icao] = history
        except Exception as e:
            print(f"\n[ГРЕШКА] {icao}: {e}")
            all_results[icao] = []

    # Обобщена таблица
    SYM = {"LIFR":"█","IFR":"▓","MVFR":"░","VFR":"·"}
    print(f"\n\n{'═'*68}")
    print(f"  ОБОБЩЕНИЕ — {args.date} {args.hour:02d} UTC → +{args.hours:.0f}h  (старт от METAR час)")
    print(f"{'═'*68}")
    print(f"  {'ICAO':<6} {'Летище':<16} {'Мин.VIS':>8} {'@UTC':>5} {'<1000m':>6}   Оценка")
    print(f"  {'-'*64}")

    for icao in airports:
        history = all_results.get(icao, [])
        if not history:
            print(f"  {icao:<6} {'—':16}  {'ГРЕШКА':>8}")
            continue
        name    = AIRPORT_COORDS[icao]["name"]
        min_vis = min(r["vis_sfc"] for r in history)
        min_t   = next(r["hour_utc"] for r in history if r["vis_sfc"] == min_vis)
        # Броят записи вече не е брой часове — history е на
        # OUTPUT_INTERVAL_MIN минути, не на час.
        fog_h   = (sum(1 for r in history if r["vis_sfc"] < 1000)
                   * pairing.OUTPUT_INTERVAL_MIN / 60.0)
        if   min_vis < 200:  rating = "LIFR  ⛔ Силна мъгла"
        elif min_vis < 600:  rating = "IFR   ⚠ Мъгла"
        elif min_vis < 1000: rating = "MVFR  ~ Намалена VIS"
        else:                rating = "VFR   ✓ Ясно"
        print(f"  {icao:<6} {name:<16} {min_vis:>7.0f}m "
              f"{min_t:>5.1f} {fog_h:>4.1f}h  {rating}")

        # Надеждност — не мени прогнозата, казва колко да ѝ се вярва.
        # Измерено на набора; величината rh_early_max е диагностика на
        # модела, тоест е налична и оперативно, веднага след 22 UTC.
        try:
            import reliability
            if reliability.load() is not None:
                rh_e = reliability.rh_early_max_from_history(history)
                a = reliability.assess(icao, min_vis < 1000, rh_e)
                print(f"         {a['line']}")
        except Exception as _e:
            print(f"         [НАДЕЖДНОСТ] недостъпна: {_e}")

    print(f"{'═'*68}")
    print(f"\n  Timeline  (█LIFR  ▓IFR  ░MVFR  ·VFR)")
    for icao in airports:
        history = all_results.get(icao, [])
        if history:
            bar = " ".join(SYM[r["cat"]] for r in history)
            print(f"  {icao:<5}  {bar}")

    # Верификация
    if args.verify:
        if args.metar_source == "ogimet":
            from ogimet_fetcher import verify_forecast
        else:
            from iem_fetcher import verify_forecast
        raw_obs = all_metars.get("_raw", {})
        for icao in airports:
            hist = all_results.get(icao, [])
            if hist and raw_obs.get(icao):
                h0 = int(hist[0]["hour_utc"])
                try:
                    verify_forecast(hist, icao, args.date, h0,
                                    {icao: raw_obs[icao]})
                except Exception as e:
                    print(f"[ВЕРИФИКАЦИЯ] {icao}: {e}")

    print(f"\n[ИЗХОД] Файлове в: {args.out}/")


if __name__ == "__main__":
    main()
