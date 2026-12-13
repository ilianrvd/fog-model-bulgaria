"""
run_operational.py
==================
Оперативен скрипт за GitHub Actions.
Пуска 1D модела за 5-те летища с текущи данни (ICON-EU + METAR).
Записва резултатите в results/latest.json и docs/index.html.

Пуска се автоматично от GitHub Actions всеки час 18-23 UTC.
"""

import sys, os, json, numpy as np
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(__file__))
from fog_model      import FogModel1D
from icon_reader    import AIRPORT_COORDS
from metar_fetcher  import fetch_all_airports
from ogimet_fetcher import fetch_metar_ogimet, fetch_all_ogimet_parallel
from metar_parser   import parse_metar, apply_metar_correction
from run_case       import (build_surface_layer, diagnose_regime,
                            apply_nudging, AIRPORT_CONFIG,
                            fetch_icon_historical,
                            init_model_state, reassess_regime)
from verify_cases   import FORECAST_H as _VERIFY_FORECAST_H
# get_sst е премахнат (31.07.2026) заедно с мъртвата конфигурация
# sst_month / sea_sector / N_d — никога не се четяха. Тук беше
# само неизползван импорт.

ALL_AIRPORTS = ["LBSF", "LBWN", "LBBG", "LBPD", "LBGO"]

CAT_COLOR = {
    "LIFR": "#ff4444",
    "IFR":  "#ff8800",
    "MVFR": "#ffcc00",
    "VFR":  "#44cc44",
}
CAT_BG = {
    "LIFR": "#3a0000",
    "IFR":  "#3a1a00",
    "MVFR": "#2a2a00",
    "VFR":  "#003a00",
}

COASTAL_ICAO = {"LBWN", "LBBG"}

# ── Съобщения — текстове ОДОБРЕНИ И ФИКСИРАНИ (сесия по разработка на
# страницата). Не се преформулират тук; промяна на текста минава през
# отделно решение, не през код.
MSG_DYNAMIC = "Динамичен режим. За модела мъглата не е вероятна."
MSG_RADIATIVE_FOG = (
    "Тиха ясна нощ. Сигналът за влажност е верен, но намалението на "
    "видимостта може да е надценено. Възможна е димка или мъгла встрани "
    "от летището. При прогнозирана мъгла минималната температура "
    "вероятно е подценена с около 2 K.")
MSG_HIGH_RH_UNRELIABLE = (
    "При висока вечерна влажност прогнозата за ясно е по-ненадеждна "
    "от обичайното.")
# Съобщение (б) — само LBSF/LBPD (котловинен ефект, известен от
# верификацията). LBGO/LBWN/LBBG нямат тази специфика.
MSG_B_AIRPORTS = {"LBSF", "LBPD"}

# Постоянните станционни съобщения (LBGO/LBWN/LBBG) отпаднаха от
# прогнозите — статична информация, документирана веднъж в модела,
# не по всяка нощ. ЕДИНСТВЕНО изключение: LBBG бележката е ограничение
# на валидността (нула мъглени случая в целия набор — станцията не е
# оценена по основната си задача), не характеристика на прогнозата.
# Премества се при реперните числа — виж LBBG_VALIDITY_NOTE по-долу.
LBBG_VALIDITY_NOTE = ("LBBG: нула мъглени случая в набора — "
                       "моделът не е оценяван там.")


def _rh_threshold():
    """Прагът за 'висока вечерна влажност' — от reliability.json, ако
    е наличен, иначе 0.95 по подразбиране. Един източник на истина."""
    try:
        import reliability
        cal = reliability.load()
        if cal and cal.get("threshold"):
            return float(cal["threshold"])
    except Exception:
        pass
    return 0.95


def build_message(icao, regime_start, forecast_fog, rh_early):
    """
    Условно съобщение — по едно на прогноза, взаимно изключващи се.
    Живото NEAR НЕ участва тук — отпаднало изцяло (измерено и
    затворено: 18.2%, p=0.273, сигналът е несъществен извън LBGO).
    """
    if regime_start == "dynamic" and not forecast_fog:
        return MSG_DYNAMIC
    if (regime_start == "radiative" and forecast_fog
            and icao in MSG_B_AIRPORTS):
        return MSG_RADIATIVE_FOG
    if (regime_start == "radiative" and not forecast_fog
            and icao not in COASTAL_ICAO
            and rh_early is not None and rh_early > _rh_threshold()):
        return MSG_HIGH_RH_UNRELIABLE
    return None



# ── ICON: СЪЩОТО теглене като верификацията (20.10.2026) ──────────
# Преди тази дата оперативният път теглеше ICON през icon_reader
# (fetch_icon_eu_all / fetch_icon_eu) — отделен код без порив, без
# облачност за SEB, без почвена температура (в груповата заявка) и без
# приземната 10m/2m корекция на почасовите профили. Сега се ползва
# run_case.fetch_icon_historical — функцията, с която е изтеглен целият
# верификационен кеш (icon_cache/) за CSI 0.4019.
#
# Броят почасови профили е ЕДНАКЪВ с верификацията (FORECAST_H + 1),
# защото режимната преоценка гледа до 6 часа напред: с по-къса редица
# решенията в последните часове на нощта се разминават.
ICON_FORECAST_HOURS = _VERIFY_FORECAST_H + 1


def fetch_icon_operational(icao, date_str, hour0, attempts=5):
    """run_case.fetch_icon_historical + повторни опити при мрежова
    грешка или 429. Самите данни не се пипат."""
    import time as _t
    last = None
    for k in range(attempts):
        try:
            return fetch_icon_historical(icao, date_str, hour0,
                                         forecast_hours=ICON_FORECAST_HOURS)
        except RuntimeError as e:
            last = e
            wait = 20 * (k + 1)
            print(f"[ICON-EU] {icao}: опит {k+1}/{attempts} неуспешен: {e} "
                  f"— изчаквам {wait}s")
            _t.sleep(wait)
    raise RuntimeError(f"ICON недостъпен за {icao}: {last}")


def run_airport(icao, metar_raw, hours=12, dt=60, profile=None, now=None, wind_1h=None):
    """
    Един оперативен пробег. Начално състояние и режимен автомат —
    ОБЩИТЕ функции от run_case.py, т.е. верифицираният модел.

    profile, now — само за сухия тест (test_operational_regime.py):
    кеширан ICON профил и историческа дата вместо живите.
    """
    cfg = AIRPORT_CONFIG[icao]
    now = now or datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    doy   = now.timetuple().tm_yday
    hour0 = now.hour

    if profile is None:
        profile = fetch_icon_operational(icao, date_str, hour0)

    metar_dict = {}
    if metar_raw:
        metar_dict = parse_metar(metar_raw)
        if wind_1h is not None:
            metar_dict["wind_speed_1h"] = wind_1h   # само за режима (diagnose_regime)
        profile    = apply_metar_correction(profile, metar_dict)
    else:
        profile.setdefault("ql_init", np.zeros_like(profile["T"]))

    profile = build_surface_layer(profile, metar_dict, doy)

    regime, tau, reason = diagnose_regime(profile, metar_dict, cfg)

    # Р2: Логаритмична вертикална мрежа (Tardif 2007)
    z_log   = np.logspace(np.log10(0.5), np.log10(50), 20)
    z_lin   = np.linspace(55, 2000, 20)
    z_model = np.concatenate([z_log, z_lin])
    T_m  = np.interp(z_model, profile["z"], profile["T"])
    qv_m = np.interp(z_model, profile["z"], profile["qv"])
    p_m  = np.interp(z_model, profile["z"], profile["p"])
    u_m  = np.interp(z_model, profile["z"], profile["u"])
    v_m  = np.interp(z_model, profile["z"], profile["v"])

    # Слънчевата геометрия зависи от географската дължина (31.07.2026).
    import fog_model as _fm
    _c = AIRPORT_COORDS[icao]
    _fm.set_solar_site(_c["lat"], _c["lon"])

    model = FogModel1D(z_model, T_m, qv_m, p_m, u_m, v_m,
                       hour0=float(hour0), dt=dt, day_of_year=doy)

    # Облачност, почва (fix_soil) и начална водност — общата функция
    init_model_state(model, profile, cfg, z_model)

    steps_total  = int(hours * 3600 / dt)
    steps_per_hr = int(3600 / dt)
    hourly_profs = profile.get("hourly_profiles", [])

    model.diagnose()

    current_regime = regime
    current_tau    = tau
    pending_regime = None
    pending_count  = 0
    regime_hourly  = [regime]   # подравнено с r0 — снимката преди цикъла
    regime_log     = [{"hour_utc": float(hour0), "regime": regime,
                       "reason": reason}]

    for step in range(1, steps_total + 1):
        model.step()

        hour_elapsed = step * dt / 3600.0
        prof_idx     = min(int(hour_elapsed), max(len(hourly_profs) - 1, 0))

        # Почасова преоценка — общата функция от run_case.py
        if step % steps_per_hr == 0 and hourly_profs:
            hour_now = (float(hour0) + hour_elapsed) % 24
            ra = reassess_regime(current_regime, current_tau,
                                 pending_regime, pending_count,
                                 hour_now, doy, hourly_profs, prof_idx,
                                 metar_dict, cfg)
            if ra["changed"]:
                regime_log.append({"hour_utc": hour_now,
                                   "regime": ra["regime"],
                                   "reason": ra["reason"]})
            current_regime, current_tau = ra["regime"], ra["tau"]
            pending_regime, pending_count = ra["pending_regime"], ra["pending_count"]

        if current_tau and hourly_profs:
            apply_nudging(model, hourly_profs[prof_idx], cfg["tau_T"], current_tau)

        if step % steps_per_hr == 0:
            model.diagnose()
            regime_hourly.append(current_regime)

    run_airport.last_regime_log = regime_log   # за сухия тест
    # За export_fog.py (машинният изход fog.json). Само препратка към
    # вече изчисленото — нищо не се пресмята тук.
    run_airport.last_run = {
        "model"        : model,
        "init"         : now.replace(minute=0, second=0, microsecond=0),
        "regime_hourly": regime_hourly,
    }
    return model.history, regime, reason, regime_hourly


def main():
    now_utc = datetime.now(timezone.utc)
    run_time = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n[FOG NOWCAST] {run_time}")

    # METAR: от airport-nowcast (собственик на METAR на живо от 06.12.2026, portal_metar.py);
    # летище без свеж METAR там (≤ 35 мин) се допълва от OGIMET, както досега.
    import datetime as _dt_mod
    _now = _dt_mod.datetime.now(_dt_mod.timezone.utc)
    _date = _now.strftime("%Y-%m-%d")
    _hour = _now.hour
    metars, winds_1h = {}, {}
    try:
        from portal_metar import latest_metars_and_wind
        metars, winds_1h = latest_metars_and_wind(ALL_AIRPORTS, _now)
        for icao, raw in metars.items():
            print(f"[METAR airport-nowcast] {icao}: {raw[:60]}  вятър 1 ч {winds_1h.get(icao, float('nan')):.1f} kt")
    except Exception as e:
        print(f"[METAR airport-nowcast] ⚠ {e} — OGIMET за всички летища")
    missing = [icao for icao in ALL_AIRPORTS if icao not in metars]
    if missing:
        # Паралелно изтегляне на METAR (~25s вместо 125s)
        all_obs = fetch_all_ogimet_parallel(missing, _date,
                                             hour0=max(_hour-2, 0), hours=3)
        for icao in missing:
            obs = all_obs.get(icao, [])
            if obs:
                best = min(obs, key=lambda o: abs(int(o["time"][11:13]) - _hour))
                metars[icao] = best.get("raw", "")
                print(f"[METAR OGIMET] {icao}: {metars[icao][:60]}")

    # Модел за всяко летище
    import time as _time_op
    results = {}
    # Входове за export_fog.py — събират се успоредно, без да пипат results
    fog_runs, fog_metar_dicts, fog_errors = {}, {}, {}
    for icao in ALL_AIRPORTS:
        print(f"\n--- {icao} ---")
        try:
            history, regime, reason, regime_hourly = run_airport(icao, metars.get(icao), wind_1h=winds_1h.get(icao))
            min_vis = min(r["vis_sfc"] for r in history)
            min_t   = next(r["hour_utc"] for r in history if r["vis_sfc"] == min_vis)
            fog_h   = sum(1 for r in history if r["vis_sfc"] < 1000)
            cats    = [r["cat"] for r in history]
            hours_utc = [r["hour_utc"] for r in history]
            vis_list  = [r["vis_sfc"] for r in history]
            T_list    = [round(r["T_sfc"] - 273.15, 1) for r in history]
            # RH почасово, успоредно на T — данните вече се пресмятат
            # във всяка model.diagnose() стъпка (fog_model.py), тук само
            # се извличат. Нула нова физика.
            RH_list   = [round(r["rh_sfc"] * 100.0, 0) for r in history]

            if   min_vis < 200:  rating = "LIFR"
            elif min_vis < 600:  rating = "IFR"
            elif min_vis < 1000: rating = "MVFR"
            else:                rating = "VFR"

            # forecast_fog — СЪЩИЯТ критерий, който вече ползва живият
            # флаг за надеждност в run_case.py (min_vis < 1000). Не е
            # епизодният критерий от verify_cases.py (EVENT_VIS=2000 +
            # продължителност) — различен по дизайн, известно от тази
            # сесия, извън обхвата на текущата поправка.
            forecast_fog = min_vis < 1000.0

            rh_early = None
            try:
                import reliability
                rh_early = reliability.rh_early_max_from_history(history)
            except Exception:
                pass

            message = build_message(icao, regime, forecast_fog, rh_early)

            results[icao] = {
                "name"        : AIRPORT_COORDS[icao]["name"],
                "min_vis"     : int(min_vis),
                "min_t_utc"   : float(min_t),
                "fog_hours"   : fog_h,
                "rating"      : rating,
                "regime"      : regime,          # режимът при старт (18 UTC)
                "regime_hourly": regime_hourly,  # режимът на всеки час, подравнен с hours_utc
                "cats"        : cats,
                "hours_utc"   : hours_utc,
                "vis"         : vis_list,
                "T"           : T_list,
                "RH"          : RH_list,
                "forecast_fog": forecast_fog,
                "rh_early_max": rh_early,
                "message"     : message,
            }
            print(f"  Мин.VIS={min_vis:.0f}m  {rating}  Режим={regime}")
            try:
                fog_runs[icao] = run_airport.last_run
                fog_metar_dicts[icao] = parse_metar(metars[icao]) if metars.get(icao) else {}
            except Exception as _e_fog:
                fog_errors[icao] = f"export: {_e_fog}"
        except Exception as e:
            print(f"  ГРЕШКА: {e}")
            results[icao] = {"name": AIRPORT_COORDS[icao]["name"], "error": str(e)}
            fog_errors[icao] = str(e)


    # Запис на JSON
    os.makedirs("results", exist_ok=True)
    payload = {"run_time": run_time, "airports": results}
    with open("results/latest.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("\n[OK] results/latest.json записан")

    # Реперните числа — от baseline.json, писан от verify_cases.py при
    # save_baseline(). Никога не се преизчисляват тук. Ако файлът
    # липсва, страницата казва "репер неизвестен" вместо да пази старо
    # число (урок от 0.359 vs 0.4019, преписвани на няколко места).
    baseline = None
    try:
        with open("baseline.json", encoding="utf-8") as f:
            baseline = json.load(f)
    except (OSError, json.JSONDecodeError):
        print("[ВНИМАНИЕ] baseline.json липсва или е повреден — "
              "страницата ще покаже 'репер неизвестен'")
    payload["baseline"] = baseline

    # Генериране на HTML
    os.makedirs("docs", exist_ok=True)
    html = build_html(payload)
    with open("docs/index.html", "w", encoding="utf-8") as f:
        f.write(html)
    print("[OK] docs/index.html записан")

    # Машинен изход за airport-nowcast. Грешка тук не спира нищо.
    try:
        import export_fog
        fog_payload = export_fog.build_payload(
            fog_runs, metars, fog_metar_dicts, fog_errors, created=now_utc)
        print(f"[OK] {export_fog.write_payload(fog_payload)} записан")
    except Exception as e:
        print(f"[ВНИМАНИЕ] fog.json не е записан: {e}")


def build_html(payload):
    run_time = payload["run_time"]
    airports = payload["airports"]

    SYM = {"LIFR": "█", "IFR": "▓", "MVFR": "░", "VFR": "·"}

    rows = ""
    for icao, d in airports.items():
        if "error" in d:
            rows += f"""
            <tr>
              <td><b>{icao}</b></td>
              <td>{d['name']}</td>
              <td colspan="5" style="color:#ff4444">ГРЕШКА: {d['error']}</td>
            </tr>"""
            continue

        rating  = d["rating"]
        color   = CAT_COLOR.get(rating, "#ffffff")
        bg      = CAT_BG.get(rating, "#111")
        min_vis = d["min_vis"]
        fog_h   = d["fog_hours"]
        regime  = d["regime"].upper()

        # Timeline символи
        timeline = ""
        for cat in d.get("cats", []):
            c = CAT_COLOR.get(cat, "#aaa")
            timeline += f'<span style="color:{c};font-family:monospace">{SYM[cat]}</span>'

        rows += f"""
            <tr style="background:{bg}22">
              <td><b>{icao}</b></td>
              <td>{d['name']}</td>
              <td style="color:{color};font-weight:bold">{rating}</td>
              <td>{min_vis} m</td>
              <td>{fog_h}h</td>
              <td><span style="font-size:11px;color:#aaa">{regime}</span></td>
              <td style="letter-spacing:2px;font-size:14px">{timeline}</td>
            </tr>"""

        # Условно съобщение — веднага под реда му в детайлния блок,
        # не в обобщената таблица (там няма място за пълен текст).


    # Детайлна таблица по часове
    detail = ""
    for icao, d in airports.items():
        if "error" in d or not d.get("cats"):
            continue

        # Условно съобщение — по едно, преди таблицата на летището.
        msg = d.get("message")
        msg_html = (f'<div class="cond-msg">ℹ {msg}</div>' if msg else "")

        RH_row = d.get("RH") or [None] * len(d["hours_utc"])
        regime_row = d.get("regime_hourly") or [None] * len(d["hours_utc"])
        regime_badge = d.get("regime", "").upper()

        detail += f"""
        <div class="detail-block">
          <h3>{icao} — {d['name']}</h3>
          <div class="regime-badge">{regime_badge}</div>
          {msg_html}
          <table class="detail-table">
            <tr><th>UTC</th><th>VIS m</th><th>T °C</th><th>RH %</th><th>CAT</th><th>Режим</th></tr>"""
        for i, (h, vis, T, rh, cat, rg) in enumerate(zip(
                d["hours_utc"], d["vis"], d["T"], RH_row, d["cats"], regime_row)):
            color = CAT_COLOR.get(cat, "#fff")
            rh_txt = f"{rh:.0f}" if rh is not None else "—"
            rg_txt = rg.upper() if rg else "—"
            detail += f"""
            <tr>
              <td>{h:.0f}</td>
              <td>{vis:.0f}</td>
              <td>{T:.1f}</td>
              <td>{rh_txt}</td>
              <td style="color:{color};font-weight:bold">{cat}</td>
              <td style="color:#7a8fa0;font-size:11px">{rg_txt}</td>
            </tr>"""
        detail += "</table></div>"

    # Реперни числа — от baseline.json (четени, не преизчислени тук).
    baseline = payload.get("baseline")
    if baseline and baseline.get("csi") is not None:
        baseline_html = (
            f"CSI {baseline['csi']:.4f} · "
            f"средна грешка по температура {baseline['mae_t']:.3f} °C · "
            f"{baseline['n_evaluated']} нощи"
            + (f" ({baseline['n_excluded']} изключени)"
               if baseline.get("n_excluded") else "")
            + (f" · {baseline['period']}" if baseline.get("period") else "")
            + (f" · репер {baseline['tag']}" if baseline.get("tag") else ""))
    else:
        baseline_html = "репер неизвестен — baseline.json липсва"

    # LBBG — ограничение на валидността, не характеристика на
    # прогнозата. Показва се веднъж, до реперните числа, не по всяка
    # нощ на реда на летището.
    baseline_html += f'<div class="validity-note">{LBBG_VALIDITY_NOTE}</div>'

    return f"""<!DOCTYPE html>
<html lang="bg">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="refresh" content="3600">
  <title>Airport Fog Nowcasting</title>
  <style>
    #content {{ display: none; }}
    #login-overlay {{
      position: fixed; top: 0; left: 0; width: 100%; height: 100%;
      background: #0d1b2a; display: flex; align-items: center;
      justify-content: center; z-index: 9999;
    }}
    #login-box {{
      background: #1a3a5a; padding: 40px; border-radius: 10px;
      text-align: center; min-width: 300px;
      border: 1px solid #2a5a8a;
    }}
    #login-box h2 {{ color: #4fc3f7; margin-bottom: 24px; font-family: Arial; }}
    #login-box input {{
      width: 100%; padding: 10px; margin-bottom: 16px;
      background: #0d1b2a; border: 1px solid #2a5a8a;
      color: #c8d8e8; border-radius: 5px; font-size: 16px;
      box-sizing: border-box;
    }}
    #login-box button {{
      width: 100%; padding: 10px; background: #2e75b6;
      color: white; border: none; border-radius: 5px;
      font-size: 16px; cursor: pointer;
    }}
    #login-box button:hover {{ background: #4fc3f7; color: #0d1b2a; }}
    #login-error {{ color: #ff4444; font-size: 13px; margin-top: 10px; display: none; }}
  </style>
  <script>
    function checkAuth() {{
      if (sessionStorage.getItem('fog_auth') === 'ok') {{
        document.getElementById('login-overlay').style.display = 'none';
        document.getElementById('content').style.display = 'block';
      }}
    }}
    function doLogin() {{
      var pwd = document.getElementById('pwd-input').value;
      if (pwd === 'nowcast2026') {{
        sessionStorage.setItem('fog_auth', 'ok');
        document.getElementById('login-overlay').style.display = 'none';
        document.getElementById('content').style.display = 'block';
      }} else {{
        document.getElementById('login-error').style.display = 'block';
        document.getElementById('pwd-input').value = '';
      }}
    }}
    document.addEventListener('DOMContentLoaded', function() {{
      checkAuth();
      document.getElementById('pwd-input').addEventListener('keydown', function(e) {{
        if (e.key === 'Enter') doLogin();
      }});
    }});
  </script>
  <style>
    body {{
      background: #0d1b2a;
      color: #c8d8e8;
      font-family: 'Segoe UI', Arial, sans-serif;
      max-width: 960px;
      margin: 0 auto;
      padding: 20px;
    }}
    h1 {{ color: #4fc3f7; border-bottom: 2px solid #2a5a8a; padding-bottom: 10px; }}
    h2 {{ color: #7eb8e0; margin-top: 30px; }}
    h3 {{ color: #4fc3f7; }}
    .run-time {{ color: #6a9ab0; font-size: 13px; margin-bottom: 20px; }}
    table {{ border-collapse: collapse; width: 100%; margin-bottom: 20px; }}
    th {{
      background: #1a3a5a;
      color: #7eb8e0;
      padding: 10px 14px;
      text-align: left;
      font-size: 13px;
    }}
    td {{ padding: 10px 14px; border-bottom: 1px solid #1a3a5a; font-size: 14px; }}
    tr:hover {{ background: #1a2a3a44; }}
    .legend {{
      display: flex; gap: 20px; margin: 15px 0;
      font-size: 13px; flex-wrap: wrap;
    }}
    .legend-item {{ display: flex; align-items: center; gap: 6px; }}
    .legend-dot {{
      width: 14px; height: 14px; border-radius: 3px;
    }}
    .detail-block {{
      display: inline-block; vertical-align: top;
      margin: 10px; min-width: 300px;
    }}
    .detail-table td, .detail-table th {{
      padding: 5px 8px; font-size: 12px;
    }}
    .regime-badge {{
      display: inline-block; color: #7a8fa0; font-size: 11px;
      letter-spacing: 1px; margin-bottom: 6px;
    }}
    .cond-msg {{
      background: #f4f6f8; border-left: 3px solid #5a7a9a;
      color: #2a3540; font-size: 12px; padding: 8px 10px 8px 12px;
      border-radius: 2px; margin-bottom: 8px; line-height: 1.4;
    }}
    .baseline-line {{
      color: #6a9ab0; font-size: 12px; margin: 4px 0 16px 0;
    }}
    .validity-note {{
      color: #5a7a9a; font-size: 11px; margin-top: 4px;
    }}
    .footer {{
      margin-top: 40px; color: #456; font-size: 12px;
      border-top: 1px solid #1a3a5a; padding-top: 10px;
    }}
  </style>
</head>
<body>

<div id="login-overlay">
  <div id="login-box">
    <h2>Airport Fog Nowcasting</h2>
    <input type="password" id="pwd-input" placeholder="Password" autofocus>
    <button onclick="doLogin()">Login</button>
    <div id="login-error">Incorrect password</div>
  </div>
</div>

<div id="content">
<h1>Airport Fog Nowcasting</h1>
<div class="run-time">Последен рун: {run_time} | Следващ: автоматично след 1 час</div>
<div class="baseline-line">{baseline_html}</div>

<div class="legend">
  <div class="legend-item">
    <div class="legend-dot" style="background:#ff4444"></div> LIFR &lt;200m
  </div>
  <div class="legend-item">
    <div class="legend-dot" style="background:#ff8800"></div> IFR 200-600m
  </div>
  <div class="legend-item">
    <div class="legend-dot" style="background:#ffcc00"></div> MVFR 600-1000m
  </div>
  <div class="legend-item">
    <div class="legend-dot" style="background:#44cc44"></div> VFR &gt;1000m
  </div>
</div>

<h2>Обобщена прогноза +12h</h2>
<table>
  <tr>
    <th>ICAO</th>
    <th>Летище</th>
    <th>Категория</th>
    <th>Мин. VIS</th>
    <th>Часове &lt;1000m</th>
    <th>Режим</th>
    <th>Timeline (+12h)</th>
  </tr>
  {rows}
</table>

<h2>Прогноза по часове</h2>
{detail}

<div class="footer">
  1D Fog Model (PAFOG-type) |
  Данни: ICON-EU (Open-Meteo) + METAR (OGIMET)
</div>

</div>
</body>
</html>"""


if __name__ == "__main__":
    main()
