#!/usr/bin/env python3
"""
Zona 3 Bot — cash-and-carry ETH automatizado.
Corre por launchd cada 15 min, muere al terminar. 0 RAM residente.
Máquina de estados: IDLE → ABIERTO → CERRADO → IDLE

Reglas de funding:
  - Solo se acredita un período si su fundingTime > entry_ts (fix fantasma).
  - El nocional usa markPrice del período (no precio spot actual).
  - Backfill al despertar con mismas reglas.

Reintentos DNS:
  - Si falla, reintenta a los 30 s y 60 s.
  - Si ocurre justo al despertar (gap detectado) y el reintento funciona → WAKE_RETRY, no ERROR.
  - --test-wake simula primera llamada fallida con esperas cortas (1 s / 2 s).
"""
import csv, json, math, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from pathlib import Path

# El directorio de datos llega por argumento (o ZONA3_DIR). Permite una sola
# copia del código con varias instancias: zona3/eth, zona3/btc, ...
import os
_args    = [a for a in sys.argv[1:] if not a.startswith("--")]
DATA_DIR = Path(_args[0]) if _args else Path(os.environ.get("ZONA3_DIR", Path(__file__).parent))
BASE       = DATA_DIR
STATE_FILE = BASE / "state.json"
LEDGER     = BASE / "ledger.csv"
ENV_FILE   = BASE / ".env"
CFG_FILE   = BASE / "config.json"

DEFAULT_CFG = {
    "SYMBOL":            "ETHUSDT",
    "MAX_NOTIONAL_USDT": 30.0,
    "LEVERAGE":          1,
    "ENTRY_APR":         5.0,
    "EXIT_APR":          2.0,
    "DRY_RUN":           True,
    "LABEL":             "",
    # Comisiones por lado, en fracción. Binance sin VIP:
    #   spot taker/maker 0.001 (0.00075 pagando con BNB)
    #   perp USDT-M      taker 0.0005 / maker 0.0002
    "FEE_SPOT":          0.001,
    "FEE_PERP":          0.0005,
    # Nº de fundings negativos seguidos que fuerzan el cierre. 0 = no cerrar por esto.
    "EXIT_NEG_STREAK":   2,
}

ST_IDLE   = "IDLE"
ST_OPEN   = "ABIERTO"
ST_CLOSED = "CERRADO"

N_FUNDINGS     = 90
GAP_RECORD_MIN = 45
GAP_ALERT_H    = 20
EXPECTED_DAY   = 96
FUNDING_HOURS  = (0, 8, 16)
FUNDING_WIN    = range(4, 10)
WAKE_DELAYS    = [30, 60]   # s — reintentos al despertar

# ── Helpers ────────────────────────────────────────────────────────────────

def load_env():
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env

def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if CFG_FILE.exists():
        try:
            cfg.update(json.loads(CFG_FILE.read_text()))
        except Exception:
            pass
    return cfg

def load_state():
    default = {
        "status": ST_IDLE,
        "last_close_ts": None,
        "spot_qty": 0.0, "perp_qty": 0.0,
        "entry_price": 0.0, "entry_ts": None,
        "entry_perp": 0.0, "open_commission": 0.0,
        "funding_collected": 0.0,
        "neg_funding_streak": 0,
        "last_funding_ts": None,
        "last_funding_amount": 0.0,
        "last_funding_rate_pct": 0.0,
        "last_run_ts": None,
        "daily_runs": {},
        "daily_gaps": {},
        "last_daily_report_date": None,
    }
    if STATE_FILE.exists():
        try:
            s = json.loads(STATE_FILE.read_text())
            for k, v in default.items():
                s.setdefault(k, v)
            return s
        except Exception:
            pass
    return default

def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2))

def now_utc():
    return datetime.now(timezone.utc)

def ts_str():
    return now_utc().isoformat(timespec="seconds")

def parse_ts(iso_str):
    if not iso_str:
        return None
    dt = datetime.fromisoformat(iso_str)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

def hours_since(iso_str):
    dt = parse_ts(iso_str)
    return 9999.0 if dt is None else (now_utc() - dt).total_seconds() / 3600

def ts_ms(iso_str):
    """Convierte ISO string a ms epoch. 0 si None."""
    dt = parse_ts(iso_str)
    return int(dt.timestamp() * 1000) if dt else 0

def html_esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text,
                          "parse_mode": "HTML"}).encode()
    req = urllib.request.Request(url, data=payload,
                                  headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())

def _raw_fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())

def append_ledger(row):
    write_header = not LEDGER.exists()
    with open(LEDGER, "a", newline="") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(["timestamp", "accion", "simbolo", "nocional_usdt",
                        "precio", "comision_usdt", "funding_cobrado",
                        "pnl_acum", "modo", "nota",
                        # añadidas 2026-10-09: contabilidad completa
                        "comis_total", "pnl_base", "pnl_real"])
        w.writerow(row)

def pnl_historico():
    """
    Suma el PnL real de todos los ciclos cerrados del ledger.
    Las filas anteriores al 2026-10-09 no traen la columna `pnl_real`; para esas
    se reconstruye como funding - comisiones de apertura y cierre, que es lo que
    la versión vieja omitía. Devuelve (pnl_total, n_ciclos).
    """
    if not LEDGER.exists():
        return 0.0, 0
    total = 0.0
    ciclos = 0
    com_open = 0.0
    with open(LEDGER, newline="") as f:
        for r in csv.DictReader(f):
            accion = r.get("accion")
            if accion == "ABRIR_SPOT+PERP":
                com_open = float(r.get("comision_usdt") or 0)
            elif accion == "CERRAR_PERP+SPOT":
                ciclos += 1
                if r.get("pnl_real"):
                    total += float(r["pnl_real"])
                else:
                    total += (float(r.get("funding_cobrado") or 0)
                              - float(r.get("comision_usdt") or 0) - com_open)
                com_open = 0.0
    return total, ciclos

def purge_old(d, days=8):
    cutoff = (now_utc() - timedelta(days=days)).strftime("%Y-%m-%d")
    return {k: v for k, v in d.items() if k >= cutoff}

def coverage_today(runs_dict, now):
    today = now.strftime("%Y-%m-%d")
    hoy_runs = runs_dict.get(today, 0)
    esperadas = max(1, now.hour * 4 + now.minute // 15)
    return hoy_runs, esperadas, hoy_runs / esperadas * 100

def gaps_summary(daily_gaps, now):
    today = now.strftime("%Y-%m-%d")
    gaps = daily_gaps.get(today, [])
    if not gaps:
        return "Huecos: ninguno"
    items = ", ".join(f"{g['min']}m a las {g['ts'][11:16]} UTC" for g in gaps)
    return f"Huecos: {len(gaps)} ({items})"

def coverage_str(runs_dict, daily_gaps, now):
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    ayer_runs = runs_dict.get(yesterday, 0)
    hoy_runs, esp_hoy, pct_hoy = coverage_today(runs_dict, now)
    pct_ayer = ayer_runs / EXPECTED_DAY * 100
    return (f"Ayer ({yesterday}): {ayer_runs}/{EXPECTED_DAY} ({pct_ayer:.0f}%)\n"
            f"Hoy  ({today}): {hoy_runs}/{esp_hoy} ({pct_hoy:.0f}%)\n"
            f"{gaps_summary(daily_gaps, now)}")

# ── Datos de mercado con reintentos wake-aware ─────────────────────────────

def get_market_data(sym):
    """
    Devuelve (apr, last_rate, last_ft_ms, last_mark, spot, perp, step).
    last_ft_ms: época ms del último período de funding publicado.
    last_mark:  markPrice en ese momento (0 si no disponible).
    """
    data = _raw_fetch(f"https://fapi.binance.com/fapi/v1/fundingRate"
                      f"?symbol={sym}&limit={N_FUNDINGS}")
    rates = [float(r["fundingRate"]) for r in data]
    last  = data[-1]
    apr       = sum(rates) / len(rates) * 3 * 365 * 100
    last_rate = float(last["fundingRate"])
    last_ft_ms = int(last["fundingTime"])
    last_mark  = float(last.get("markPrice", 0) or 0)
    spot  = float(_raw_fetch(
        f"https://api.binance.com/api/v3/ticker/price?symbol={sym}")["price"])
    perp  = float(_raw_fetch(
        f"https://fapi.binance.com/fapi/v1/ticker/price?symbol={sym}")["price"])
    info  = _raw_fetch("https://fapi.binance.com/fapi/v1/exchangeInfo")
    step  = 0.001
    for s in info["symbols"]:
        if s["symbol"] == sym and s["contractType"] == "PERPETUAL":
            for f in s["filters"]:
                if f["filterType"] == "LOT_SIZE":
                    step = float(f["stepSize"])
                    break
            break
    return apr, last_rate, last_ft_ms, last_mark, spot, perp, step

def fetch_market_data(sym, wake=False, short_delays=False, _fail_first=False):
    """
    Intenta get_market_data con reintentos.
    wake=True     → usa WAKE_DELAYS (30 s / 60 s) o [1 s / 2 s] si short_delays.
    _fail_first   → falla el primer intento (solo para --test-wake).
    Devuelve (datos..., was_retry: bool).
    Lanza excepción si todos los intentos fallan.
    """
    delays = ([1, 2] if short_delays else WAKE_DELAYS) if wake else [3, 3]
    first_attempt = True
    last_exc = None
    fail_once = [_fail_first]
    for pre_wait in [0] + delays:
        if pre_wait:
            print(f"  red no disponible ({last_exc}), reintentando en {pre_wait}s...")
            time.sleep(pre_wait)
        try:
            if fail_once[0]:
                fail_once[0] = False
                raise OSError("TEST: DNS no disponible al despertar (simulado)")
            result = get_market_data(sym)
            return (*result, not first_attempt)
        except Exception as e:
            last_exc = e
            first_attempt = False
    raise last_exc

# ── Backfill ───────────────────────────────────────────────────────────────

def backfill_funding(state, sym, fallback_price, modo):
    """
    Registra como BACKFILL los períodos ocurridos desde last_funding_ts hasta ahora,
    excluyendo cualquier período anterior o igual a entry_ts (fix fantasma).
    Devuelve (n, total_income).
    """
    entry_ms   = ts_ms(state.get("entry_ts"))
    last_ft_ms = ts_ms(state.get("last_funding_ts"))
    start_ms   = last_ft_ms + 1 if last_ft_ms else 0
    end_ms     = int(now_utc().timestamp() * 1000)

    try:
        records = _raw_fetch(
            f"https://fapi.binance.com/fapi/v1/fundingRate"
            f"?symbol={sym}&startTime={start_ms}&endTime={end_ms}&limit=200"
        )
    except Exception as e:
        print(f"  BACKFILL fetch error: {e}")
        return 0, 0.0

    count = 0
    total = 0.0
    neg_streak = state.get("neg_funding_streak", 0)
    for r in records:
        ft_ms = int(r["fundingTime"])
        if ft_ms <= entry_ms:
            print(f"  BACKFILL omitido: período {ft_ms} anterior a entry_ts {entry_ms}")
            continue
        rate = float(r["fundingRate"])
        mark = float(r.get("markPrice", 0) or fallback_price) or fallback_price
        income = state["spot_qty"] * mark * abs(rate)
        if rate < 0:
            income = -income
            neg_streak += 1
        else:
            neg_streak = 0
        state["funding_collected"]     = round(state.get("funding_collected", 0.0) + income, 8)
        ft_dt = datetime.fromtimestamp(ft_ms / 1000, tz=timezone.utc)
        state["last_funding_ts"]       = ft_dt.isoformat(timespec="seconds")
        state["last_funding_amount"]   = income
        state["last_funding_rate_pct"] = rate * 100
        append_ledger([
            ft_dt.isoformat(timespec="seconds"), "BACKFILL", sym,
            f"{state['spot_qty']*mark:.4f}", f"{mark:.4f}",
            0, f"{income:.6f}", f"{state['funding_collected']:.6f}", modo,
            f"rate={rate*100:.5f}% {'NEG' if rate<0 else 'POS'} markPrice={mark:.4f}",
        ])
        sign = "+" if income >= 0 else ""
        print(f"  BACKFILL {ft_dt.strftime('%Y-%m-%dT%H:%M')} UTC  "
              f"rate={rate*100:.5f}%  {sign}${income:.6f}  mark=${mark:.2f}")
        count += 1
        total += income
    state["neg_funding_streak"] = neg_streak
    return count, total

# ── Simulación de órdenes ─────────────────────────────────────────────────

def round_qty(qty, step):
    decimals = max(0, len(f"{step:.10f}".rstrip("0").split(".")[-1]))
    return round(math.floor(qty / step) * step, decimals)

def sim_open(notional, spot_price, step, fee_spot, fee_perp):
    """Compra spot a `spot_price`, vende perp. Devuelve (qty, nocional, comisión)."""
    qty = round_qty(notional / spot_price, step)
    actual = qty * spot_price
    commission = actual * (fee_spot + fee_perp)
    return qty, actual, commission

def sim_close(state, spot_price, perp_price, fee_spot, fee_perp):
    """
    Cierra las dos patas y devuelve (comis_cierre, comis_total, pnl_base, pnl_real).

    FIX 2026-10-09 (dos errores que inflaban el PnL reportado):
      1. Antes solo se restaba la comisión de CIERRE. La de apertura ya estaba
         pagada y nunca entraba al PnL, que salía ~2x optimista.
      2. Antes se cerraban AMBAS patas al precio spot. Es falso: el perp cotiza
         aparte. El resultado de la posición delta-neutral es
             qty * [(perp_in - spot_in) - (perp_out - spot_out)]
         es decir, la base de entrada menos la base de salida. Medida en los logs,
         la base ronda -4,6 bps con dispersión p5-p95 de ~6 bps: del tamaño del
         PnL de un ciclo entero, así que ignorarla no era inocuo.
    """
    qty         = state["spot_qty"]
    com_close   = qty * spot_price * (fee_spot + fee_perp)
    com_open    = state.get("open_commission", 0.0)
    com_total   = com_open + com_close
    base_in     = state.get("entry_perp", 0.0) - state.get("entry_price", 0.0)
    base_out    = perp_price - spot_price
    pnl_base    = qty * (base_in - base_out)
    pnl_real    = state["funding_collected"] + pnl_base - com_total
    return com_close, com_total, pnl_base, pnl_real

# ── Main ───────────────────────────────────────────────────────────────────

def main():
    env   = load_env()
    cfg   = load_cfg()
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat  = env.get("TELEGRAM_CHAT_ID", "")
    dry   = bool(cfg["DRY_RUN"])
    sym   = cfg["SYMBOL"]
    fee_spot = float(cfg.get("FEE_SPOT", 0.001))
    fee_perp = float(cfg.get("FEE_PERP", 0.0005))
    test      = "--test"      in sys.argv
    test_wake = "--test-wake" in sys.argv

    if not token or not chat:
        print("ERROR: falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en .env")
        sys.exit(1)
    if not dry:
        print("ERROR: DRY_RUN=false no implementado — Fase 2 pendiente")
        sys.exit(1)

    label = cfg.get("LABEL", "").strip()

    def tg(text):
        try:
            send_telegram(token, chat, f"{label} {text}" if label else text)
        except Exception as e:
            print(f"  Telegram error: {e}")

    state = load_state()
    modo  = "DRY-RUN"
    now   = now_utc()
    today = now.strftime("%Y-%m-%d")

    is_funding_run = (now.hour in FUNDING_HOURS and now.minute in FUNDING_WIN
                      and not test and not test_wake)

    # ── Detección de huecos ───────────────────────────────────────────────
    last_run_ts = state.get("last_run_ts")
    gap_min     = hours_since(last_run_ts) * 60 if last_run_ts else 0
    gap_detected = (gap_min > GAP_RECORD_MIN and not test) or test_wake

    print(f"[{ts_str()}] Zona3-Bot {modo} | estado={state['status']} | sym={sym}"
          + (" [FUNDING-RUN]" if is_funding_run else "")
          + (" [TEST-WAKE]"   if test_wake else ""))

    if gap_detected:
        gap_str = f"{gap_min/60:.1f}h" if gap_min >= 120 else f"{int(gap_min)}m"
        if test_wake:
            gap_str = "simulado"
        print(f"  HUECO: {gap_str} desde última corrida")
        append_ledger([ts_str(), "HUECO", sym, "", "", "", "", "", modo,
                       f"última corrida hace {gap_str} — servicio caído o sin red"])
        gaps = purge_old(state.get("daily_gaps", {}))
        day_gaps = gaps.get(today, [])
        day_gaps.append({"ts": ts_str(), "min": int(gap_min)})
        gaps[today] = day_gaps
        state["daily_gaps"] = gaps
        if gap_min > GAP_ALERT_H * 60 and not test_wake:
            tg(f"🚨 <b>Zona3-Bot — hueco mayor de {GAP_ALERT_H}h</b>\n"
               f"Última corrida hace {gap_str}.\n"
               f"El servicio lleva mucho tiempo sin correr.\n{ts_str()}")

    # ── Registro de corrida ───────────────────────────────────────────────
    state["last_run_ts"] = ts_str()
    if not is_funding_run:
        runs = purge_old(state.get("daily_runs", {}))
        runs[today] = runs.get(today, 0) + 1
        state["daily_runs"] = runs

    # ── Datos de mercado con reintentos wake-aware ────────────────────────
    fetch_error = None
    was_retry   = False
    try:
        apr, last_rate, last_ft_ms, last_mark, spot_price, perp_price, step, was_retry = \
            fetch_market_data(sym, wake=gap_detected, short_delays=test_wake,
                              _fail_first=test_wake)
    except Exception as e:
        fetch_error = e

    if fetch_error is not None:
        action = "ERROR_FETCH"
        msg    = f"⚠️ <b>Zona3-Bot error</b>\nNo pude leer Binance: {fetch_error}\n{ts_str()}"
        tg(msg)
        print(f"  {action}: {fetch_error}")
        append_ledger([ts_str(), action, sym, "", "", "", "", "", modo, str(fetch_error)[:80]])
        save_state(state)
        sys.exit(1)

    if was_retry and gap_detected:
        note = f"red disponible tras reintento al despertar"
        append_ledger([ts_str(), "WAKE_RETRY", sym, "", "", "", "", "", modo, note])
        print(f"  WAKE_RETRY: {note}")

    print(f"  APR_30d={apr:.3f}%  last_rate={last_rate*100:.5f}%  "
          f"spot=${spot_price:.2f}  perp=${perp_price:.2f}  step={step}"
          + (f"  last_mark=${last_mark:.2f}" if last_mark else ""))

    # ── Precalcular entry_ts_ms para la regla anti-fantasma ───────────────
    entry_ts_ms_val = ts_ms(state.get("entry_ts"))

    status = state["status"]

    # ── IDLE ──────────────────────────────────────────────────────────────
    if status == ST_IDLE:
        cooldown_ok = hours_since(state.get("last_close_ts")) >= 24
        if not cooldown_ok and not test:
            h = hours_since(state.get("last_close_ts"))
            print(f"  Cooldown: {h:.1f}h / 24h — sin acción")
        elif apr >= cfg["ENTRY_APR"] or test:
            # FIX 2026-10-09: el techo de $30 estaba hardcodeado aquí y anulaba
            # MAX_NOTIONAL_USDT del config.
            notional = float(cfg["MAX_NOTIONAL_USDT"])
            qty, actual, commission = sim_open(notional, spot_price, step,
                                               fee_spot, fee_perp)
            # FIX 2026-10-09: con BTC sobre $85k, $85 de nocional no alcanzaban
            # un lote (0.001). El bot "abría" con qty=0 y se quedaba 15 h con una
            # posición vacía. Ahora no abre y dice cuánto haría falta.
            if qty <= 0:
                minimo = step * spot_price
                nota = (f"nocional ${notional:.2f} < lote mínimo "
                        f"{step} x ${spot_price:.2f} = ${minimo:.2f}")
                print(f"  SIN_LOTE: {nota}")
                append_ledger([ts_str(), "SIN_LOTE", sym, f"{notional:.4f}",
                               f"{spot_price:.4f}", "", "", "", modo, nota,
                               "", "", ""])
                if state.get("last_sin_lote_date") != today:
                    tg(f"⚠️ <b>Zona3-Bot — no puedo abrir {sym}</b>\n\n"
                       f"APR {apr:.2f}% da la señal, pero el {nota}.\n"
                       f"Sube MAX_NOTIONAL_USDT a ${minimo*1.1:.0f} o más.\n{ts_str()}")
                    state["last_sin_lote_date"] = today
                save_state(state)
                sys.exit(0)
            print(f"  APR {apr:.2f}% ≥ {cfg['ENTRY_APR']}% → ABRIENDO "
                  f"qty={qty} {sym[:-4]} nocional=${actual:.2f}")
            state.update({
                "status": ST_OPEN,
                "spot_qty": qty, "perp_qty": qty,
                "entry_price": spot_price,
                "entry_perp": perp_price,
                "open_commission": commission,
                "entry_ts": ts_str(),
                "funding_collected": 0.0,
                "neg_funding_streak": 0,
                "last_funding_ts": None,
                "last_funding_amount": 0.0,
                "last_funding_rate_pct": 0.0,
            })
            base_in_bps = (perp_price - spot_price) / spot_price * 10000
            append_ledger([ts_str(), "ABRIR_SPOT+PERP", sym,
                           f"{actual:.4f}", f"{spot_price:.4f}",
                           f"{commission:.6f}", 0, 0, modo,
                           f"SIMULADO qty={qty} step={step} APR={apr:.3f}% "
                           f"perp={perp_price:.4f} base={base_in_bps:+.2f}bps",
                           f"{commission:.6f}", "", ""])
            tg(f"🟢 <b>Zona3-Bot — APERTURA {modo}</b>\n\n"
               f"Símbolo: {sym}\n"
               f"Nocional: ${actual:.2f}\n"
               f"Qty: {qty} {sym[:-4]}\n"
               f"Precio entrada: ${spot_price:.2f}\n"
               f"APR_30d: {apr:.2f}%\n"
               f"Comisión estimada: ${commission:.4f}\n{ts_str()}")
        else:
            print(f"  APR {apr:.2f}% < {cfg['ENTRY_APR']}% — sin apertura")

    # ── ABIERTO ───────────────────────────────────────────────────────────
    elif status == ST_OPEN:

        if gap_detected:
            n_bf, total_bf = backfill_funding(state, sym, spot_price, modo)
            if n_bf:
                sign = "+" if total_bf >= 0 else ""
                print(f"  Backfill: {n_bf} período(s), total={sign}${total_bf:.6f}  "
                      f"acum=${state['funding_collected']:.6f}")
                if state.get("neg_funding_streak", 0) >= 2:
                    tg(f"⚠️ <b>Zona3-Bot — funding negativo (backfill)</b>\n"
                       f"Streak negativos: {state['neg_funding_streak']}\n"
                       f"Funding acum: ${state['funding_collected']:.4f}\n{ts_str()}")
            else:
                print("  Backfill: ningún período nuevo en el hueco")

        else:
            h_since = hours_since(state.get("last_funding_ts"))
            if h_since >= 8 or test:
                # Regla anti-fantasma: el período debe ser posterior a entry_ts
                if last_ft_ms <= entry_ts_ms_val:
                    print(f"  Funding omitido: último período (ms={last_ft_ms}) "
                          f"anterior o igual a entry_ts (ms={entry_ts_ms_val})")
                else:
                    # Fix #3: usar markPrice del período, no spot actual
                    price_for_income = last_mark if last_mark else spot_price
                    income = state["spot_qty"] * price_for_income * abs(last_rate)
                    neg = last_rate < 0
                    if neg:
                        income = -income
                    state["funding_collected"]     = round(
                        state.get("funding_collected", 0.0) + income, 8)
                    state["last_funding_ts"]       = ts_str()
                    state["last_funding_amount"]   = income
                    state["last_funding_rate_pct"] = last_rate * 100
                    state["neg_funding_streak"]    = (
                        state.get("neg_funding_streak", 0) + 1 if neg else 0)
                    append_ledger([ts_str(), "FUNDING", sym,
                                   f"{state['spot_qty']*price_for_income:.4f}",
                                   f"{price_for_income:.4f}", 0,
                                   f"{income:.6f}",
                                   f"{state['funding_collected']:.6f}", modo,
                                   f"rate={last_rate*100:.5f}% {'NEG' if neg else 'POS'}"
                                   f" markPrice={price_for_income:.4f}"])
                    print(f"  Funding {'NEG' if neg else 'POS'}: ${income:.6f}  "
                          f"acum=${state['funding_collected']:.6f}  "
                          f"mark=${price_for_income:.2f}")
                    if neg:
                        tg(f"⚠️ <b>Zona3-Bot — funding negativo</b>\n"
                           f"Rate: {last_rate*100:.5f}%\n"
                           f"Streak negativos: {state['neg_funding_streak']}\n"
                           f"Funding acum: ${state['funding_collected']:.4f}\n{ts_str()}")
            else:
                print(f"  Funding: {h_since:.1f}h desde último cobro (< 8h)")

        price_pct = (perp_price - state["entry_price"]) / state["entry_price"] * 100
        if price_pct >= 40:
            tg(f"🔴 <b>Zona3-Bot — ALERTA precio +{price_pct:.1f}%</b>\n"
               f"Entrada: ${state['entry_price']:.2f}  Ahora: ${perp_price:.2f}\n"
               f"Techo de cierre: +50%.\n{ts_str()}")
            print(f"  ALERTA precio: +{price_pct:.1f}%")

        close_reason = None
        neg_streak_limit = int(cfg.get("EXIT_NEG_STREAK", 2))
        if apr < cfg["EXIT_APR"]:
            close_reason = f"APR_30d {apr:.2f}% por debajo del {cfg['EXIT_APR']}% de salida"
        elif neg_streak_limit > 0 and state.get("neg_funding_streak", 0) >= neg_streak_limit:
            close_reason = f"{neg_streak_limit} períodos negativos consecutivos"
        elif price_pct >= 50:
            close_reason = f"precio +{price_pct:.1f}% sobre entrada (techo 50%)"

        if close_reason:
            com_close, com_total, pnl_base, pnl_real = sim_close(
                state, spot_price, perp_price, fee_spot, fee_perp)
            noc_out      = state["spot_qty"] * spot_price
            dias_pos     = hours_since(state.get("entry_ts")) / 24
            bps          = pnl_real / noc_out * 10000 if noc_out else 0.0
            base_out_bps = (perp_price - spot_price) / spot_price * 10000
            print(f"  CERRANDO ({close_reason}): PnL real=${pnl_real:.4f} "
                  f"({bps:+.1f} bps en {dias_pos:.1f} d)")
            append_ledger([ts_str(), "CERRAR_PERP+SPOT", sym,
                           f"{noc_out:.4f}", f"{spot_price:.4f}",
                           f"{com_close:.6f}",
                           f"{state['funding_collected']:.6f}",
                           f"{pnl_real:.6f}", modo,
                           f"SIMULADO motivo={close_reason} "
                           f"perp={perp_price:.4f} base={base_out_bps:+.2f}bps "
                           f"dias={dias_pos:.2f}",
                           f"{com_total:.6f}", f"{pnl_base:.6f}", f"{pnl_real:.6f}"])
            tg(f"🔴 <b>Zona3-Bot — CIERRE {modo}</b>\n\n"
               f"Motivo: {html_esc(close_reason)}\n"
               f"Días en posición: {dias_pos:.1f}\n\n"
               f"Funding cobrado: ${state['funding_collected']:+.4f}\n"
               f"Resultado de la base: ${pnl_base:+.4f}\n"
               f"Comisiones (apertura+cierre): ${com_total:.4f}\n"
               f"<b>PnL real: ${pnl_real:+.4f} ({bps:+.1f} bps)</b>\n\n"
               f"<i>El PnL ya incluye las dos comisiones y la base.</i>\n{ts_str()}")
            state.update({
                "status": ST_CLOSED,
                "spot_qty": 0.0, "perp_qty": 0.0,
                "entry_perp": 0.0, "open_commission": 0.0,
                "last_close_ts": ts_str(),
            })

    # ── CERRADO ───────────────────────────────────────────────────────────
    elif status == ST_CLOSED:
        h = hours_since(state.get("last_close_ts"))
        if h >= 24:
            state["status"] = ST_IDLE
            print("  Cooldown cumplido → IDLE")
        else:
            print(f"  Cooldown: {h:.1f}h / 24h")

    # ── Informe de funding (00:05, 08:05, 16:05 UTC) ──────────────────────
    if is_funding_run and state["status"] == ST_OPEN:
        hoy_runs, esp_hoy, pct_hoy = coverage_today(state.get("daily_runs", {}), now)
        period_income = state.get("last_funding_amount", 0.0)
        period_rate   = state.get("last_funding_rate_pct", 0.0)
        notional_now  = state["spot_qty"] * spot_price
        signo = "+" if period_income >= 0 else ""
        tg(f"📡 <b>Funding {now.strftime('%H:%M')} UTC — {modo}</b>\n"
           f"Pos: {state['spot_qty']} ETH · ${notional_now:.2f}\n"
           f"Período: {signo}${period_income:.6f} (rate {period_rate:.5f}%)\n"
           f"Acumulado: ${state['funding_collected']:.4f}\n"
           f"APR_30d: {apr:.2f}%\n"
           f"Cobertura hoy: {hoy_runs}/{esp_hoy} ({pct_hoy:.0f}%)")
        print("  Informe de funding enviado.")

    # ── Resumen diario 12:00 UTC ───────────────────────────────────────────
    today_str = now.strftime("%Y-%m-%d")
    if now.hour == 12 and state.get("last_daily_report_date") != today_str:
        cov = coverage_str(state.get("daily_runs", {}),
                           state.get("daily_gaps", {}), now)
        funding_acum = state.get("funding_collected", 0.0)
        pnl_hist, n_ciclos = pnl_historico()
        # En curso: lo que llevaría el ciclo abierto si cerrara ahora.
        if state["status"] == ST_OPEN and state["spot_qty"] > 0:
            _, com_total, pnl_base, pnl_abierto = sim_close(
                state, spot_price, perp_price, fee_spot, fee_perp)
            en_curso = (f"\n<b>Ciclo abierto</b> ({hours_since(state.get('entry_ts'))/24:.1f} d)\n"
                        f"  funding: ${funding_acum:+.4f}\n"
                        f"  base: ${pnl_base:+.4f}\n"
                        f"  comisiones: ${com_total:.4f}\n"
                        f"  si cerrara ahora: ${pnl_abierto:+.4f}\n")
        else:
            en_curso = "\nSin posición abierta.\n"
        tg(f"📊 <b>Zona3-Bot — resumen diario</b>\n\n"
           f"Estado: {state['status']}\n"
           f"APR_30d: {apr:.2f}%\n"
           f"Modo: {modo}\n"
           f"{en_curso}\n"
           f"<b>PnL real cerrado: ${pnl_hist:+.4f}</b> en {n_ciclos} ciclos\n"
           f"<i>(incluye las dos comisiones y la base)</i>\n\n"
           f"<b>Cobertura:</b>\n{cov}\n{ts_str()}")
        state["last_daily_report_date"] = today_str
        print("  Resumen diario enviado.")

    save_state(state)
    print(f"[{ts_str()}] OK")

if __name__ == "__main__":
    main()
