#!/usr/bin/env python3
"""
Zona 4 — laboratorio de funding en papel. Responde UNA pregunta:

    ¿se puede ganar dinero cobrando el funding de Binance, y con cuánto capital?

Mide tres estrategias a la vez sobre el mismo mercado y el mismo instante, para
que la diferencia entre ellas sea atribuible a la regla y no a la suerte:

  A_HOLD  — entra en los mejores por APR realizado y NO cierra nunca.
            Mide el techo: cuánto paga el funding si solo pagas comisión una vez.
  B_ROTA  — igual, pero rota cuando el APR del que tiene se cae.
            Mide si rotar paga sus propias comisiones.
  C_CTRL  — BTC+ETH con la regla de zona3 (cierra con 2 fundings negativos).
            Es el control: lo que ya veníamos midiendo.
  D_BASE  — BTC+ETH comprados y no soltados, sin umbral de entrada.
            El banco de pruebas pasivo.
  E_PLAZO — compra el spot y vende el futuro CON FECHA de vencimiento.
            A diferencia de las otras, esta no apuesta a que el funding siga
            siendo positivo: el futuro de marzo cotiza hoy con un premio sobre
            el spot, y ese premio se vuelve cero el día de la entrega porque el
            contrato se liquida contra el spot. El premio es el pago, y es
            contractual. No hay funding que cobrar aquí.

Los cuatro juntos separan las dos cosas que estaban mezcladas:
    A - D  =  qué aporta cambiar de universo (alts vs BTC/ETH), misma regla
    C - D  =  qué cuesta cortar la posición en vez de aguantarla, mismo universo
    A - B  =  qué aporta rotar

Contabilidad honesta, las tres cosas que zona3 no medía:
  1. Las DOS comisiones (apertura y cierre), no solo la de cierre.
  2. La base perp-spot, que es del tamaño del PnL de un ciclo entero.
  3. El spread: compra spot al ASK y vende perp al BID; al cerrar, al revés.
     Así el costo de cruzar el libro queda dentro del resultado y no fuera.

Nada de órdenes reales. No hay claves de API en este proceso: solo endpoints
públicos. Es imposible que opere por accidente.
"""
import json, os, sqlite3, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE    = Path(os.environ.get("ZONA4_DIR", Path(__file__).parent))
DB      = BASE / "lab.db"
ENVF    = BASE / ".env"
CFGF    = BASE / "config.json"

DEFAULT_CFG = {
    "NOCIONAL_POR_POS": 500.0,   # nocional por pata, en USDT
    # 8 y no 3: con 8 posiciones la conclusión no depende de 3 símbolos, y como
    # cada posición queda guardada con su APR de entrada, después se puede
    # reconstruir qué habría dado el top 3. Al revés no se puede. Es papel: medir
    # más no cuesta nada.
    "POS_POR_BRAZO":    8,
    "FEE_SPOT":         0.001,   # taker spot Binance sin VIP ni BNB
    "FEE_PERP":         0.0005,  # taker perp USDT-M
    "MIN_VOL_SPOT":     5e6,     # liquidez mínima del spot, 24 h
    "MAX_SPREAD_BPS":   10.0,    # spread máximo del spot para ser elegible
    "ENTRY_APR":        8.0,     # APR realizado 30 d mínimo para A_HOLD y B_ROTA
    # Ordenar solo por APR mete memecoins ilíquidos y deja fuera símbolos con
    # el mismo APR y 10x el volumen. Este filtro descarta a los que cortan mucho.
    "MAX_PCT_NEG":      12.0,
    # Corridas seguidas sin ver un símbolo antes de darlo por deslistado.
    "FALTAS_PARA_CIERRE": 6,
    "ROTA_EXIT_APR":    6.0,     # B_ROTA cierra por debajo de esto
    "CTRL_SYMS":        ["BTCUSDT", "ETHUSDT"],
    # D_BASE entra sin umbral: es el banco pasivo, siempre dentro del mercado.
    # E_PLAZO: cuántos trimestrales tomar, y si prefiere el vencimiento lejano
    # (más premio total, más tiempo inmovilizado) o el cercano.
    "PLAZO_MAX_POS":    4,
    "PLAZO_LEJANO":     True,
    "CTRL_ENTRY_APR":   5.0,
    "CTRL_EXIT_APR":    2.0,
    "CTRL_NEG_STREAK":  2,
    # 12:00 y 00:00 UTC = 07:00 y 19:00 hora Bogotá
    "REPORTE_HORAS_UTC": [0, 12],
}

BRAZOS = ("A_HOLD", "B_ROTA", "C_CTRL", "D_BASE", "E_PLAZO")

# Antes de esto, proyectar al mes es ruido: la posición acaba de pagar
# la comisión de entrada y todavía no ha cobrado un solo funding.
DIAS_MIN_PROYECCION = 3.0

# ── Utilidades ─────────────────────────────────────────────────────────────

def cfg_load():
    c = dict(DEFAULT_CFG)
    if CFGF.exists():
        try: c.update(json.loads(CFGF.read_text()))
        except Exception: pass
    return c

def env_load():
    e = {}
    if ENVF.exists():
        for ln in ENVF.read_text().splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, _, v = ln.partition("="); e[k.strip()] = v.strip()
    return e

def now():    return datetime.now(timezone.utc)
def iso():    return now().isoformat(timespec="seconds")
def ms_now(): return int(now().timestamp() * 1000)

def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception:
            if i == tries - 1: raise
            time.sleep(2 + i * 3)

def tg(env, text):
    tok, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        body = json.dumps({"chat_id": chat, "text": text,
                           "parse_mode": "HTML"}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{tok}/sendMessage", data=body,
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:
        print(f"  Telegram error: {e}")

# ── Base de datos ──────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS scan (
  ts TEXT, sym TEXT, apr_30d REAL, apr_inst REAL, rate REAL, int_h REAL,
  vol_spot REAL, vol_perp REAL, spr_spot_bps REAL, spr_perp_bps REAL,
  base_bps REAL, n_periodos INT, pct_neg REAL, elegible INT,
  PRIMARY KEY (ts, sym));

CREATE TABLE IF NOT EXISTS pos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  brazo TEXT, sym TEXT, estado TEXT,
  abierto_ts TEXT, qty REAL, noc_in REAL,
  spot_in REAL, perp_in REAL, base_in_bps REAL, com_in REAL,
  apr_in REAL, fee_total REAL,
  cerrado_ts TEXT, noc_out REAL, spot_out REAL, perp_out REAL,
  base_out_bps REAL, com_out REAL,
  funding REAL DEFAULT 0, pnl_base REAL, pnl_real REAL,
  neg_streak INT DEFAULT 0, last_ft_ms INT DEFAULT 0, motivo TEXT);

CREATE TABLE IF NOT EXISTS fund (
  pos_id INT, ft_ms INT, rate REAL, mark REAL, income REAL,
  PRIMARY KEY (pos_id, ft_ms));

CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

-- Corridas seguidas en las que no se vio el símbolo de una posición abierta.
CREATE TABLE IF NOT EXISTS faltas (pos_id INT PRIMARY KEY, n INT);

CREATE INDEX IF NOT EXISTS ix_pos_abierta ON pos(brazo, estado);
"""

def db_open():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c

def meta_get(c, k, d=None):
    r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else d

def meta_set(c, k, v):
    c.execute("INSERT INTO meta(k,v) VALUES(?,?) "
              "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

# ── Escaneo del universo ───────────────────────────────────────────────────

def escanear(cfg):
    """
    Devuelve {sym: dict} del universo arbitrable: perp USDT + par spot + liquidez.
    `apr_30d` es el APR REALIZADO de los últimos 30 días, no el instantáneo:
    el instantáneo casi siempre marca el piso de Binance (0,01%/8 h = 10,95 %)
    y no dice nada sobre si ese nivel aguanta.
    """
    finfo_perp = get("https://fapi.binance.com/fapi/v1/exchangeInfo")
    perps = {s["symbol"]: s for s in finfo_perp["symbols"]
             if s["contractType"] == "PERPETUAL" and s["quoteAsset"] == "USDT"
             and s["status"] == "TRADING"}
    spot_syms = {s["symbol"] for s in get("https://api.binance.com/api/v3/exchangeInfo")["symbols"]
                 if s["status"] == "TRADING"}
    s24 = {t["symbol"]: float(t["quoteVolume"])
           for t in get("https://api.binance.com/api/v3/ticker/24hr")}
    f24 = {t["symbol"]: float(t["quoteVolume"])
           for t in get("https://fapi.binance.com/fapi/v1/ticker/24hr")}
    sbook = {b["symbol"]: b for b in get("https://api.binance.com/api/v3/ticker/bookTicker")}
    fbook = {b["symbol"]: b for b in get("https://fapi.binance.com/fapi/v1/ticker/bookTicker")}
    prem  = {p["symbol"]: p for p in get("https://fapi.binance.com/fapi/v1/premiumIndex")}
    fint  = {f["symbol"]: f for f in get("https://fapi.binance.com/fapi/v1/fundingInfo")}

    # Paso de lote, para no repetir el bug de qty=0 de zona3
    steps = {}
    for sym, s in perps.items():
        for fl in s["filters"]:
            if fl["filterType"] == "LOT_SIZE":
                steps[sym] = float(fl["stepSize"]); break

    # Futuros CON FECHA: no pagan funding, cotizan con premio sobre el spot, y
    # ese premio converge a cero el día de la entrega. Se tratan como símbolos
    # aparte, con su propio spot de referencia.
    trimestrales = {}
    for sy in finfo_perp["symbols"]:
        if sy["contractType"] not in ("CURRENT_QUARTER", "NEXT_QUARTER"): continue
        if sy["status"] != "TRADING": continue
        spot_ref = sy["baseAsset"] + "USDT"
        if spot_ref not in spot_syms: continue
        fb, sb = fbook.get(sy["symbol"]), sbook.get(spot_ref)
        if not fb or not sb: continue
        f_bid, f_ask = float(fb["bidPrice"]), float(fb["askPrice"])
        s_bid, s_ask = float(sb["bidPrice"]), float(sb["askPrice"])
        if min(f_bid, f_ask, s_bid, s_ask) <= 0: continue
        venc = datetime.fromtimestamp(sy["deliveryDate"] / 1000, tz=timezone.utc)
        dias_v = (venc - now()).total_seconds() / 86400
        if dias_v <= 7: continue           # muy cerca de la entrega: no vale entrar
        step = 0.001
        for fl in sy["filters"]:
            if fl["filterType"] == "LOT_SIZE": step = float(fl["stepSize"]); break
        s_mid, f_mid = (s_bid + s_ask) / 2, (f_bid + f_ask) / 2
        premio = (f_mid - s_mid) / s_mid * 100
        trimestrales[sy["symbol"]] = {
            "sym": sy["symbol"], "spot_ref": spot_ref, "step": step,
            "s_bid": s_bid, "s_ask": s_ask, "f_bid": f_bid, "f_ask": f_ask,
            "spr_spot_bps": (s_ask - s_bid) / s_mid * 10000,
            "spr_perp_bps": (f_ask - f_bid) / f_mid * 10000,
            "base_bps": premio * 100, "vol_spot": s24.get(spot_ref, 0),
            "vol_perp": f24.get(sy["symbol"], 0), "int_h": 0.0, "rate": 0.0,
            "es_plazo": True, "dias_venc": dias_v, "premio_pct": premio,
            # El premio anualizado es comparable con el APR del funding.
            "apr_inst": premio * 365 / dias_v, "apr_30d": premio * 365 / dias_v,
            "n_periodos": 0, "pct_neg": 0.0, "elegible": 1,
        }

    base_univ = [s for s in perps
                 if s in spot_syms and s24.get(s, 0) >= cfg["MIN_VOL_SPOT"]]
    out = {}
    for sym in base_univ:
        sb, fb = sbook.get(sym), fbook.get(sym)
        if not sb or not fb: continue
        s_bid, s_ask = float(sb["bidPrice"]), float(sb["askPrice"])
        f_bid, f_ask = float(fb["bidPrice"]), float(fb["askPrice"])
        if min(s_bid, s_ask, f_bid, f_ask) <= 0: continue
        s_mid, f_mid = (s_bid + s_ask) / 2, (f_bid + f_ask) / 2
        int_h = float(fint.get(sym, {}).get("fundingIntervalHours", 8))
        rate  = float(prem.get(sym, {}).get("lastFundingRate", 0) or 0)
        out[sym] = {
            "sym": sym, "step": steps.get(sym, 0.001),
            "s_bid": s_bid, "s_ask": s_ask, "f_bid": f_bid, "f_ask": f_ask,
            "spr_spot_bps": (s_ask - s_bid) / s_mid * 10000,
            "spr_perp_bps": (f_ask - f_bid) / f_mid * 10000,
            "base_bps": (f_mid - s_mid) / s_mid * 10000,
            "vol_spot": s24.get(sym, 0), "vol_perp": f24.get(sym, 0),
            "int_h": int_h, "rate": rate,
            "apr_inst": rate * (24 / int_h) * 365 * 100,
        }

    # APR realizado 30 d: una llamada por símbolo, solo para los que pasan el
    # filtro de liquidez y spread. Es la parte caro del escaneo.
    for sym, d in list(out.items()):
        if d["spr_spot_bps"] > cfg["MAX_SPREAD_BPS"] * 3:
            out.pop(sym); continue
    desde = ms_now() - 30 * 86400 * 1000
    for sym, d in list(out.items()):
        try:
            recs = get(f"https://fapi.binance.com/fapi/v1/fundingRate"
                       f"?symbol={sym}&startTime={desde}&endTime={ms_now()}&limit=1000")
        except Exception:
            out.pop(sym); continue
        rates = [float(r["fundingRate"]) for r in recs]
        if len(rates) < 20:
            out.pop(sym); continue
        d["n_periodos"] = len(rates)
        d["pct_neg"]    = sum(1 for r in rates if r < 0) / len(rates) * 100
        d["apr_30d"]    = sum(rates) * 365 / 30 * 100
        d["elegible"]   = int(d["spr_spot_bps"] <= cfg["MAX_SPREAD_BPS"]
                              and d["vol_spot"] >= cfg["MIN_VOL_SPOT"])
    out.update(trimestrales)
    return out

def guardar_scan(c, ts, univ):
    c.executemany(
        "INSERT OR REPLACE INTO scan VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(ts, d["sym"], d.get("apr_30d"), d["apr_inst"], d["rate"], d["int_h"],
          d["vol_spot"], d["vol_perp"], d["spr_spot_bps"], d["spr_perp_bps"],
          d["base_bps"], d.get("n_periodos"), d.get("pct_neg"), d.get("elegible", 0))
         for d in univ.values()])

# ── Posiciones ─────────────────────────────────────────────────────────────

def redondear(qty, step):
    import math
    dec = max(0, len(f"{step:.10f}".rstrip('0').split('.')[-1]))
    return round(math.floor(qty / step) * step, dec)

def abrir(c, cfg, brazo, d):
    """
    Compra spot al ASK y vende perp al BID: el spread se paga de verdad.
    Devuelve el id, o None si el nocional no alcanza un lote.
    """
    qty = redondear(cfg["NOCIONAL_POR_POS"] / d["s_ask"], d["step"])
    if qty <= 0:
        return None
    noc  = qty * d["s_ask"]
    fee  = cfg["FEE_SPOT"] + cfg["FEE_PERP"]
    com  = noc * fee
    base = (d["f_bid"] - d["s_ask"]) / d["s_ask"] * 10000
    cur = c.execute(
        "INSERT INTO pos (brazo,sym,estado,abierto_ts,qty,noc_in,spot_in,perp_in,"
        "base_in_bps,com_in,apr_in,fee_total,last_ft_ms) "
        "VALUES (?,?,'ABIERTA',?,?,?,?,?,?,?,?,?,?)",
        (brazo, d["sym"], iso(), qty, noc, d["s_ask"], d["f_bid"], base, com,
         d.get("apr_30d"), fee, ms_now()))
    print(f"  [{brazo}] ABRE {d['sym']}: qty={qty} noc=${noc:.2f} "
          f"APR30d={d.get('apr_30d', 0):.2f}% base={base:+.2f}bps com=${com:.4f}")
    return cur.lastrowid

def cerrar(c, cfg, p, d, motivo):
    """Vende spot al BID y recompra perp al ASK. Cierra la cuenta completa."""
    qty  = p["qty"]
    noc  = qty * d["s_bid"]
    com  = noc * p["fee_total"]
    base_out = (d["f_ask"] - d["s_bid"]) / d["s_bid"] * 10000
    # PnL de la posición delta-neutral = base de entrada - base de salida
    pnl_base = qty * ((p["perp_in"] - p["spot_in"]) - (d["f_ask"] - d["s_bid"]))
    pnl_real = p["funding"] + pnl_base - p["com_in"] - com
    c.execute("UPDATE pos SET estado='CERRADA', cerrado_ts=?, noc_out=?, spot_out=?,"
              " perp_out=?, base_out_bps=?, com_out=?, pnl_base=?, pnl_real=?, motivo=?"
              " WHERE id=?",
              (iso(), noc, d["s_bid"], d["f_ask"], base_out, com, pnl_base,
               pnl_real, motivo, p["id"]))
    dias = (now() - datetime.fromisoformat(p["abierto_ts"])).total_seconds() / 86400
    print(f"  [{p['brazo']}] CIERRA {p['sym']} tras {dias:.1f}d ({motivo}): "
          f"funding=${p['funding']:+.4f} base=${pnl_base:+.4f} "
          f"com=${p['com_in']+com:.4f} -> PnL=${pnl_real:+.4f} "
          f"({pnl_real/noc*10000:+.1f}bps)")
    return pnl_real

def cobrar_funding(c, p, d):
    """
    Acredita los períodos nuevos desde last_ft_ms. El ingreso usa el markPrice
    del período, no el precio de ahora.
    """
    try:
        recs = get(f"https://fapi.binance.com/fapi/v1/fundingRate"
                   f"?symbol={p['sym']}&startTime={p['last_ft_ms']+1}"
                   f"&endTime={ms_now()}&limit=200")
    except Exception as e:
        print(f"  funding fetch {p['sym']}: {e}")
        return 0, 0.0
    n = 0; tot = 0.0
    streak = p["neg_streak"]; last = p["last_ft_ms"]
    for r in recs:
        ft = int(r["fundingTime"])
        if ft <= p["last_ft_ms"]:
            continue
        rate = float(r["fundingRate"])
        mark = float(r.get("markPrice", 0) or 0) or d["s_bid"]
        # short perp: cobra cuando el rate es positivo, paga cuando es negativo
        income = p["qty"] * mark * rate
        streak = streak + 1 if rate < 0 else 0
        c.execute("INSERT OR IGNORE INTO fund VALUES (?,?,?,?,?)",
                  (p["id"], ft, rate, mark, income))
        n += 1; tot += income; last = max(last, ft)
    if n:
        c.execute("UPDATE pos SET funding=funding+?, neg_streak=?, last_ft_ms=? WHERE id=?",
                  (tot, streak, last, p["id"]))
        print(f"  [{p['brazo']}] {p['sym']}: {n} funding(s) {tot:+.5f} "
              f"(acum {p['funding']+tot:+.5f}) streak_neg={streak}")
    return n, tot

def abiertas(c, brazo):
    return c.execute("SELECT * FROM pos WHERE brazo=? AND estado='ABIERTA'",
                     (brazo,)).fetchall()

def candidatos(cfg, univ, excluir):
    els = [d for d in univ.values()
           if d.get("elegible") and not d.get("es_plazo")
           and d.get("apr_30d", 0) >= cfg["ENTRY_APR"]
           and d.get("pct_neg", 100) <= cfg["MAX_PCT_NEG"]
           and d["sym"] not in excluir]
    els.sort(key=lambda d: -d["apr_30d"])
    return els

# ── Un ciclo del laboratorio ───────────────────────────────────────────────

def correr():
    cfg, env = cfg_load(), env_load()
    c  = db_open()
    ts = iso()
    print(f"[{ts}] Zona4 — laboratorio de funding (PAPEL)")

    univ = escanear(cfg)
    guardar_scan(c, ts, univ)
    els = [d for d in univ.values() if d.get("elegible")]
    print(f"  universo arbitrable: {len(univ)} | elegibles: {len(els)}")
    if els:
        top = sorted(els, key=lambda d: -d["apr_30d"])[:5]
        print("  top5 APR_30d realizado: " +
              ", ".join(f"{d['sym']} {d['apr_30d']:.1f}%" for d in top))

    # 1. Cobrar funding, y vigilar los símbolos que dejaron de aparecer
    for brazo in BRAZOS:
        for p in abiertas(c, brazo):
            d = univ.get(p["sym"])
            if d:
                if not d.get("es_plazo"):
                    cobrar_funding(c, p, d)
                c.execute("DELETE FROM faltas WHERE pos_id=?", (p["id"],))
                continue
            # No está en el universo: deslistado, sin par spot, o se quedó sin
            # liquidez. Dejarlo colgado falsearía el resultado hacia arriba,
            # porque la posición seguiría contando sin poder cerrarse nunca.
            r = c.execute("SELECT n FROM faltas WHERE pos_id=?", (p["id"],)).fetchone()
            n = (r["n"] if r else 0) + 1
            c.execute("INSERT INTO faltas(pos_id,n) VALUES(?,?) "
                      "ON CONFLICT(pos_id) DO UPDATE SET n=excluded.n", (p["id"], n))
            print(f"  [{p['brazo']}] {p['sym']} no aparece en el universo "
                  f"({n}/{cfg['FALTAS_PARA_CIERRE']})")
            # Un futuro CON FECHA que desaparece no se "dañó": venció. Se
            # liquida contra el spot, así que la base se va a cero y no hay
            # castigo de salida. Tratarlo como deslistado le cobraría 50 bps
            # que en la realidad nadie paga.
            if "_" in p["sym"]:
                spot_ref = p["sym"].split("_")[0]
                ds = univ.get(spot_ref)
                if ds is None and n < cfg["FALTAS_PARA_CIERRE"]:
                    continue
                if ds is not None:
                    px = (ds["s_bid"] + ds["s_ask"]) / 2
                    # Entrega: ambas patas se liquidan al mismo precio.
                    cerrar(c, cfg, p, {"s_bid": px, "f_ask": px},
                           "venció el contrato — liquidado contra el spot")
                    c.execute("DELETE FROM faltas WHERE pos_id=?", (p["id"],))
                    tg(env, f"📅 <b>Venció un contrato a plazo</b>\n\n"
                            f"{p['sym']} llegó a su fecha de entrega. El premio "
                            f"que tenía cuando entré ya quedó cobrado: eso era "
                            f"justo lo que había que comprobar.\n{iso()}")
                    continue
            if n >= cfg["FALTAS_PARA_CIERRE"]:
                ult = c.execute(
                    "SELECT * FROM scan WHERE sym=? ORDER BY ts DESC LIMIT 1",
                    (p["sym"],)).fetchone()
                if ult is None:
                    continue
                # Último precio conocido, castigado con el spread que haría falta
                # para salir de un mercado que ya se secó.
                px = p["spot_in"] * (1 + ult["base_bps"] / 10000)
                castigo = max(ult["spr_spot_bps"] or 0, 50.0) / 10000
                fake = {"s_bid": px * (1 - castigo), "f_ask": px * (1 + castigo)}
                cerrar(c, cfg, p, fake,
                       f"sin mercado {n} corridas — salida castigada "
                       f"{castigo*10000:.0f} bps")
                c.execute("DELETE FROM faltas WHERE pos_id=?", (p["id"],))
                tg(env, f"⚠️ <b>Una moneda se quedó sin compradores</b>\n\n"
                        f"{p['sym']} dejó de existir en Binance o se secó. "
                        f"La saqué al último precio que vi, suponiendo que "
                        f"salir costaría caro (de eso se trata medir: para "
                        f"saber qué pasa cuando algo se daña).\n\n"
                        f"Esto es justo el riesgo de buscar las monedas que más "
                        f"pagan. Queda anotado.\n{iso()}")
    c.commit()

    # 2. Reglas de cierre, por brazo
    for p in abiertas(c, "B_ROTA"):
        d = univ.get(p["sym"])
        if not d: continue
        if d.get("apr_30d", 0) < cfg["ROTA_EXIT_APR"]:
            cerrar(c, cfg, c.execute("SELECT * FROM pos WHERE id=?", (p["id"],)).fetchone(),
                   d, f"APR_30d {d['apr_30d']:.2f}% < {cfg['ROTA_EXIT_APR']}%")
    for p in abiertas(c, "C_CTRL"):
        d = univ.get(p["sym"])
        if not d: continue
        f = c.execute("SELECT * FROM pos WHERE id=?", (p["id"],)).fetchone()
        motivo = None
        if d.get("apr_30d", 0) < cfg["CTRL_EXIT_APR"]:
            motivo = f"APR_30d {d['apr_30d']:.2f}% < {cfg['CTRL_EXIT_APR']}%"
        elif f["neg_streak"] >= cfg["CTRL_NEG_STREAK"]:
            motivo = f"{cfg['CTRL_NEG_STREAK']} fundings negativos seguidos"
        if motivo:
            cerrar(c, cfg, f, d, motivo)
    # A_HOLD no cierra nunca: ese es justamente lo que mide.
    c.commit()

    # 3. Aperturas
    for brazo in ("A_HOLD", "B_ROTA"):
        ab = abiertas(c, brazo)
        libres = cfg["POS_POR_BRAZO"] - len(ab)
        if libres <= 0: continue
        # A_HOLD no vuelve a entrar en un símbolo que ya tuvo: mide el hold puro
        ya = {r["sym"] for r in c.execute(
            "SELECT DISTINCT sym FROM pos WHERE brazo=?", (brazo,))} \
            if brazo == "A_HOLD" else {r["sym"] for r in ab}
        for d in candidatos(cfg, univ, ya)[:libres]:
            abrir(c, cfg, brazo, d)
    ctrl_ab = {r["sym"] for r in abiertas(c, "C_CTRL")}
    for sym in cfg["CTRL_SYMS"]:
        d = univ.get(sym)
        if not d or sym in ctrl_ab: continue
        if d.get("apr_30d", 0) >= cfg["CTRL_ENTRY_APR"]:
            abrir(c, cfg, "C_CTRL", d)
    # D_BASE entra una sola vez por símbolo y no vuelve a tocarse. Sin umbral:
    # si C_CTRL se queda fuera del mercado por falta de señal, D sigue dentro y
    # la comparación no se queda sin referencia.
    d_ya = {r["sym"] for r in c.execute(
        "SELECT DISTINCT sym FROM pos WHERE brazo='D_BASE'")}
    for sym in cfg["CTRL_SYMS"]:
        d = univ.get(sym)
        if d and sym not in d_ya:
            abrir(c, cfg, "D_BASE", d)
    # E_PLAZO: una posición por contrato, y no se suelta. El premio se cobra
    # aguantando hasta la entrega.
    plazo_ya = {r["sym"] for r in c.execute(
        "SELECT DISTINCT sym FROM pos WHERE brazo='E_PLAZO'")}
    plazos = [d for d in univ.values()
              if d.get("es_plazo") and d["sym"] not in plazo_ya]
    plazos.sort(key=lambda d: (-d["dias_venc"] if cfg["PLAZO_LEJANO"]
                               else d["dias_venc"]))
    libres_p = cfg["PLAZO_MAX_POS"] - len(abiertas(c, "E_PLAZO"))
    for d in plazos[:max(0, libres_p)]:
        abrir(c, cfg, "E_PLAZO", d)
    c.commit()

    # 4. Informe: dos veces al día (07:00 y 19:00 Bogotá). Diego no hace nada;
    #    el laboratorio abre, cierra y reporta solo.
    slot = f"{now().strftime('%Y-%m-%d')}-{now().hour}"
    if now().hour in cfg["REPORTE_HORAS_UTC"] and meta_get(c, "last_report") != slot:
        tg(env, informe(c, cfg, univ))
        meta_set(c, "last_report", slot); c.commit()
        print(f"  informe enviado ({slot})")

    meta_set(c, "last_run", ts); c.commit()
    print(f"[{iso()}] OK")

# ── Informe ────────────────────────────────────────────────────────────────

def marcador(c, cfg, univ):
    """Por brazo: PnL cerrado, PnL abierto a precio de ahora, y el total."""
    out = {}
    for brazo in BRAZOS:
        cerr = c.execute("SELECT COALESCE(SUM(pnl_real),0) s, COUNT(*) n "
                         "FROM pos WHERE brazo=? AND estado='CERRADA'",
                         (brazo,)).fetchone()
        # Desglose acumulado de lo cerrado
        dc = c.execute("SELECT COALESCE(SUM(funding),0) f, COALESCE(SUM(pnl_base),0) b,"
                       " COALESCE(SUM(com_in+com_out),0) k"
                       " FROM pos WHERE brazo=? AND estado='CERRADA'", (brazo,)).fetchone()
        funding = dc["f"]; base = dc["b"]; comis = dc["k"]
        abierto = 0.0; n_ab = 0; noc_ab = 0.0
        for p in abiertas(c, brazo):
            n_ab += 1; noc_ab += p["noc_in"]
            funding += p["funding"]; comis += p["com_in"]
            d = univ.get(p["sym"])
            if not d:
                abierto += p["funding"] - p["com_in"]   # sin precio: lo conservador
                continue
            com_out  = p["qty"] * d["s_bid"] * p["fee_total"]
            pnl_base = p["qty"] * ((p["perp_in"] - p["spot_in"]) - (d["f_ask"] - d["s_bid"]))
            comis += com_out; base += pnl_base
            abierto += p["funding"] + pnl_base - p["com_in"] - com_out
        out[brazo] = {"cerrado": cerr["s"], "n_cerr": cerr["n"],
                      "abierto": abierto, "n_ab": n_ab, "noc_ab": noc_ab,
                      "funding": funding, "base": base, "comis": comis,
                      "total": cerr["s"] + abierto}
    return out

# Nombres en español de a pie. Nadie tiene que saber qué es un brazo.
NOMBRES = {
    "A_HOLD": "Monedas que pagan más, sin vender nunca",
    "B_ROTA": "Monedas que pagan más, cambiando a la mejor",
    "C_CTRL": "Bitcoin y Ethereum, con la regla vieja",
    "D_BASE": "Bitcoin y Ethereum, sin vender nunca",
    "E_PLAZO": "Vender a plazo fijo (premio seguro)",
}

FECHA_VEREDICTO = "8 de noviembre"

def plata(x):
    """$1.234,56 al estilo colombiano."""
    e = f"{abs(x):,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")
    return ("-$" if x < 0 else "$") + e

def informe(c, cfg, univ):
    """
    Un mensaje que cualquiera entiende: cuánto se puso, cuánto vale ahora, si
    ganó o perdió, y por qué. Sin bps, sin APR, sin jerga.
    """
    m     = marcador(c, cfg, univ)
    ini   = meta_get(c, "inicio") or iso()
    dias  = max(0.04, (now() - datetime.fromisoformat(ini)).total_seconds() / 86400)
    hora  = "7:00 de la mañana" if now().hour < 6 else "7:00 de la noche"
    otra  = "esta noche a las 7" if now().hour < 6 else "mañana a las 7 de la mañana"

    puesto  = sum(m[b]["noc_ab"] for b in BRAZOS)
    cerrado = sum(m[b]["cerrado"] for b in BRAZOS)
    result  = sum(m[b]["total"]   for b in BRAZOS)
    intereses = sum(m[b]["funding"] for b in BRAZOS)
    comision  = sum(m[b]["comis"]   for b in BRAZOS)
    base      = sum(m[b]["base"]    for b in BRAZOS)
    vale    = puesto + result

    if result > 0.005:   veredicto = f"✅ <b>GANÓ {plata(result)}</b>"
    elif result < -0.005: veredicto = f"🔻 <b>PERDIÓ {plata(abs(result))}</b>"
    else:                 veredicto = "➖ <b>Va empatado</b>"

    edad = ("Recién arrancado" if dias < 1 else f"Día {dias:.0f}")
    L = ["💰 <b>Tu plata de medición</b>",
         f"{edad} · {now().strftime('%d/%m')}, {hora}", "",
         "<i>Es plata de mentiras. No has puesto ni un peso de verdad.</i>", ""]
    # El informe se arma ANTES de registrar esta corrida, así que `last_run` es
    # la corrida anterior. Si pasaron más de 3 h, el laboratorio estuvo caído y
    # la medición tiene un hueco: hay que decirlo, no esconderlo.
    ult = meta_get(c, "last_run")
    if ult:
        h = (now() - datetime.fromisoformat(ult)).total_seconds() / 3600
        if h > 3:
            L += [f"⚠️ <b>Ojo:</b> estuve {h:.0f} horas sin medir "
                  f"(debería ser cada hora). La cuenta de abajo tiene un hueco "
                  f"de ese tamaño.", ""]
    L += [
         f"Puse a trabajar: <b>{plata(puesto)}</b>",
         f"Hoy valdría: <b>{plata(vale)}</b>",
         veredicto, "",
         "<b>¿Por qué?</b>",
         f"  Me pagaron de intereses: {plata(intereses)}",
         f"  Pagué de comisiones: -{plata(comision)}"]
    if abs(base) >= 0.005:
        L.append(f"  Diferencia de precios: {plata(base)}")
    L.append("")

    if dias < DIAS_MIN_PROYECCION:
        L += ["Arranca en rojo y es normal: las comisiones se pagan de una sola "
              "vez al entrar, y los intereses van llegando cada 8 horas. "
              "Hay que esperar a que los intereses alcancen a las comisiones.", ""]

    # Las cuatro formas, de la que mejor va a la que peor
    def entro(b):
        return m[b]["n_ab"] > 0 or m[b]["n_cerr"] > 0
    # Ordenar por dólares absolutos sería injusto: el que puso menos plata pagó
    # menos comisión y parecería el mejor. Se ordena por rendimiento sobre lo
    # puesto, y se muestran los dólares, que es lo que se entiende.
    def rendim(b):
        noc = m[b]["noc_ab"] or m[b]["cerrado"] or 1
        return m[b]["total"] / abs(noc)
    orden = sorted((b for b in BRAZOS if entro(b)), key=lambda b: -rendim(b))
    fuera = [b for b in BRAZOS if not entro(b)]
    L.append(f"<b>Probé {len(BRAZOS)} formas a la vez. Así van:</b>")
    for i, b in enumerate(orden):
        d = m[b]
        medalla = "🥇 " if i == 0 else "  "
        L.append(f"{medalla}{NOMBRES[b]}: <b>{plata(d['total'])}</b>"
                 f"  <i>(puso {plata(d['noc_ab'])})</i>")
    for b in fuera:
        L.append(f"  {NOMBRES[b]}: no entró, no vio buen negocio")
    L.append("")

    # La pregunta que importa
    L.append(f"<b>¿Se puede ganar $30 al mes?</b>")
    if not orden:
        L.append("Nada puesto todavía: ninguna de las 4 formas vio un buen "
                 f"negocio. Te aviso cuando entre.")
        L.append("")
        L.append(f"<i>Te escribo {otra}. No tienes que hacer nada.</i>")
        return "\n".join(L)
    dm = m[orden[0]]
    inv   = dm["noc_ab"] or cfg["NOCIONAL_POR_POS"] * cfg["POS_POR_BRAZO"]
    if dias < DIAS_MIN_PROYECCION:
        L.append(f"Todavía no se sabe, llevo muy poco. "
                 f"Te doy la respuesta el {FECHA_VEREDICTO}.")
    else:
        anual = dm["total"] / inv * 365 / dias * 100
        if anual > 0.5:
            cap = 360 / (anual / 100)
            L.append(f"Al ritmo de ahora, lo mejor rinde "
                     f"<b>{anual:.1f}% al año</b>.")
            L.append(f"Para sacar $30 al mes tendrías que poner "
                     f"<b>{plata(cap*2)}</b> de tu bolsillo.")
            L.append(f"<i>({plata(cap)} en monedas y {plata(cap)} de garantía: "
                     f"esto necesita plata en los dos lados.)</i>")
        else:
            L.append(f"Al ritmo de ahora <b>va perdiendo</b> "
                     f"({anual:.1f}% al año). Así no hay plata que sirva.")
        L.append(f"Respuesta en firme: el {FECHA_VEREDICTO}.")
    L.append("")
    L.append(f"<i>Te escribo {otra}. No tienes que hacer nada.</i>")
    return "\n".join(L)

# ── Entrada ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--informe" in sys.argv:
        cfg = cfg_load(); c = db_open()
        print(informe(c, cfg, escanear(cfg)).replace("<b>", "").replace("</b>", "")
              .replace("<i>", "").replace("</i>", ""))
        sys.exit(0)
    c0 = db_open()
    if not meta_get(c0, "inicio"):
        meta_set(c0, "inicio", iso()); c0.commit()
    c0.close()
    correr()
