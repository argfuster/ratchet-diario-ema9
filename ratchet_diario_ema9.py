"""
Ratchet EMA9 diario -- version simplificada, sin reentrada a un nivel de precio.

Validado el 26-ago-2026 sobre BTC y ETH, 2020-2026, en velas de 1 dia:
    - Regimen: LARGO si el cierre de AYER > EMA9 de ayer; CORTO si <.
    - Entrada: al open del dia, unicamente cuando el regimen cambia respecto a
      la posicion actual (de plano a una direccion, o al invertirse).
    - Stop loss: precio de entrada +/- 75% del rango (high-low) del dia ANTERIOR.
    - Ratchet: cada dia nuevo, el SL se recalcula y se compara contra el vigente
      -- se queda con el mas protector (nunca retrocede) mientras la posicion
      siga abierta en la MISMA direccion.
    - Si el SL toca, cierra la posicion y NO vuelve a abrir hasta que el regimen
      efectivamente cambie de signo (no hay ningun nivel de precio que perseguir
      para reingresar -- por eso este diseño no sufre el problema de "ya
      superado" que encontramos en la version de 4 horas con reentrada).

Resultados de referencia (neto de 0.10% de costo, sin apalancar, 2024+):
    BTC: n=152  WR=74.6%  z=6.48  neto/op=+2.44%  MaxDD=-4.3%
    ETH: n=156  WR=75.6%  z=5.46  neto/op=+3.22%  MaxDD=-4.3%

Recomendacion de la validacion: 3x como techo prudente (peor drawdown historico
real, 2020-2026, fue -30.9%); 5x es tolerable en terminos de riesgo de
liquidacion por operacion individual, pero el peor drawdown historico a 5x
llego a -47.2% (BTC, 2021) -- solo usar si esa caida es psicologica y
financieramente sostenible.
"""

import os
import time
import json
import logging
import threading
import asyncio
from datetime import datetime, timezone

from binance.client import Client
from binance.enums import SIDE_BUY, SIDE_SELL, ORDER_TYPE_MARKET
from binance.exceptions import BinanceAPIException

# ============================================================
# CONFIGURACION
# ============================================================
API_KEY = os.environ.get("BINANCE_API_KEY", "")
API_SECRET = os.environ.get("BINANCE_API_SECRET", "")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

SYMBOL = os.environ.get("SYMBOL", "ETHUSDT")
EMA_SPAN = int(os.environ.get("EMA_SPAN", "9"))
SL_FRACTION = float(os.environ.get("SL_FRACTION", "0.75"))
LEVERAGE = int(os.environ.get("LEVERAGE", "3"))
POSITION_PCT_CAPITAL = float(os.environ.get("POSITION_PCT_CAPITAL", "0.95"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
STATE_FILE = os.environ.get("STATE_FILE", "/data/ratchet_diario_state.json")
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"  # arranca en DRY_RUN por defecto -- cambiar explicitamente para operar real

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ratchet_diario")

client = Client(API_KEY, API_SECRET)

if DRY_RUN:
    log.warning("DRY_RUN activo: no se van a enviar ordenes reales, solo se simula la logica.")

# ============================================================
# ESTADO PERSISTENTE
# ============================================================
def estado_default():
    return {
        "position": None,       # None | "LONG" | "SHORT"
        "entry_price": None,
        "sl_price": None,
        "current_day": None,    # fecha (YYYY-MM-DD) del dia en curso, para detectar cambio de dia
        "esperando_cambio_regimen": False,
        "direccion_bloqueada": None,  # direccion que quedo bloqueada tras el ultimo SL, hasta que el regimen cambie
        "paused": False,        # si True, no abre posiciones nuevas (pero sigue protegiendo una posicion ya abierta)
    }

def cargar_estado():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return estado_default()

def guardar_estado(estado):
    with open(STATE_FILE, "w") as f:
        json.dump(estado, f, indent=2)

estado = cargar_estado()
estado_lock = threading.Lock()

# ============================================================
# TELEGRAM
# ============================================================
def notify(msg, level="info"):
    log.info(f"[NOTIFY] {msg}")
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    import requests
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": f"[RatchetDiario {SYMBOL}]\n{msg}"},
            timeout=10,
        )
    except Exception as e:
        log.warning(f"No se pudo notificar por Telegram: {e}")

# ============================================================
# DATOS DE MERCADO
# ============================================================
def obtener_velas_diarias(symbol, limit=100):
    """Trae velas de 1 dia. limit=100 da mas que suficiente warmup para EMA9
    (converge razonablemente en ~3-5x el span, o sea ~30-45 dias)."""
    raw = client.futures_klines(symbol=symbol, interval="1d", limit=limit)
    velas = []
    for k in raw:
        velas.append({
            "open_time": k[0], "open": float(k[1]), "high": float(k[2]),
            "low": float(k[3]), "close": float(k[4]), "close_time": k[6],
        })
    return velas

def calcular_ema(closes, span):
    alpha = 2 / (span + 1)
    ema = [closes[0]]
    for c in closes[1:]:
        ema.append(alpha * c + (1 - alpha) * ema[-1])
    return ema

def calcular_regimen_y_rango_previo(velas):
    """
    Replica exacto la logica del backtest validado:
    - regimen = 1 (largo) si cierre del dia anterior > EMA9 de ayer; -1 si <
    - rango_previo = rango (high-low) del dia anterior YA CERRADO (para el SL
      del dia en curso, que es el ULTIMO elemento de 'velas', aun sin cerrar)
    Devuelve: (regimen, rango_previo, vela_actual_en_curso)
    """
    closes = [v["close"] for v in velas]
    ema = calcular_ema(closes, EMA_SPAN)

    # el dia "actual" (en curso) es el ultimo de la lista; el "anterior" (ya
    # cerrado, usado para definir el regimen y el rango) es el anteultimo
    vela_anterior = velas[-2]
    vela_actual = velas[-1]

    regimen = 1 if vela_anterior["close"] > ema[-2] else (-1 if vela_anterior["close"] < ema[-2] else 0)
    rango_previo = vela_anterior["high"] - vela_anterior["low"]
    return regimen, rango_previo, vela_actual, vela_anterior

def obtener_precio_actual(symbol):
    return float(client.futures_mark_price(symbol=symbol)["markPrice"])

# ============================================================
# INFO DEL SIMBOLO Y CALCULO DE CANTIDAD
# ============================================================
_symbol_info_cache = {}

def obtener_info_simbolo(symbol):
    if symbol in _symbol_info_cache:
        return _symbol_info_cache[symbol]
    info = client.futures_exchange_info()
    for s in info["symbols"]:
        if s["symbol"] == symbol:
            qty_precision = s["quantityPrecision"]
            price_precision = s["pricePrecision"]
            _symbol_info_cache[symbol] = (qty_precision, price_precision)
            return qty_precision, price_precision
    raise ValueError(f"Simbolo {symbol} no encontrado")

def redondear_qty(symbol, qty):
    qty_precision, _ = obtener_info_simbolo(symbol)
    return round(qty, qty_precision)

def redondear_precio(symbol, precio):
    _, price_precision = obtener_info_simbolo(symbol)
    return round(precio, price_precision)

def obtener_capital_disponible():
    balances = client.futures_account_balance()
    for b in balances:
        if b["asset"] == "USDT":
            return float(b["balance"])
    return 0.0

def calcular_cantidad(symbol, precio_referencia, pct_capital, leverage):
    capital = obtener_capital_disponible()
    notional = capital * pct_capital * leverage
    qty = notional / precio_referencia
    return redondear_qty(symbol, qty)

def configurar_leverage(symbol, leverage):
    if DRY_RUN:
        log.info(f"[DRY_RUN] Configuraria leverage {leverage}x para {symbol}")
        return
    client.futures_change_leverage(symbol=symbol, leverage=leverage)

# ============================================================
# ORDENES
# ============================================================
def posicion_abierta(symbol):
    """Devuelve la cantidad neta de la posicion actual en el exchange (0 si esta plana)."""
    posiciones = client.futures_position_information(symbol=symbol)
    for p in posiciones:
        if p["symbol"] == symbol:
            return float(p["positionAmt"])
    return 0.0

def entry_price_real(symbol):
    """Precio de entrada real segun el exchange (no aproximado)."""
    posiciones = client.futures_position_information(symbol=symbol)
    for p in posiciones:
        if p["symbol"] == symbol:
            return float(p["entryPrice"])
    return None

def abrir_posicion_mercado(symbol, direccion, precio_referencia):
    side = SIDE_BUY if direccion == "LONG" else SIDE_SELL
    qty = calcular_cantidad(symbol, precio_referencia, POSITION_PCT_CAPITAL, LEVERAGE)
    if DRY_RUN:
        log.info(f"[DRY_RUN] Abriria {direccion} {qty} {symbol} a mercado (precio ref {precio_referencia})")
        return {"avgPrice": precio_referencia, "executedQty": qty}
    orden = client.futures_create_order(symbol=symbol, side=side, type=ORDER_TYPE_MARKET, quantity=qty)
    log.info(f"{direccion} abierto a mercado: {qty} {symbol} (precio ref {precio_referencia})")
    return orden

def cerrar_posicion_mercado(symbol, direccion):
    """Cierra la posicion actual a mercado (side opuesto a la direccion)."""
    qty = abs(posicion_abierta(symbol))
    if qty == 0:
        return
    side = SIDE_SELL if direccion == "LONG" else SIDE_BUY
    if DRY_RUN:
        log.info(f"[DRY_RUN] Cerraria {direccion} {qty} {symbol} a mercado")
        return
    client.futures_create_order(symbol=symbol, side=side, type=ORDER_TYPE_MARKET, quantity=qty, reduceOnly=True)
    log.info(f"{direccion} cerrado a mercado: {qty} {symbol}")

def cancelar_sl_existente(symbol):
    if DRY_RUN:
        return
    try:
        ordenes = client.futures_get_open_algo_orders(symbol=symbol)
        lista = ordenes.get("orders", ordenes) if isinstance(ordenes, dict) else ordenes
        for o in lista:
            if (o.get("orderType") or o.get("type")) == "STOP_MARKET":
                client.futures_cancel_algo_order(symbol=symbol, algoId=o["algoId"])
    except BinanceAPIException as e:
        log.warning(f"No se pudo cancelar SL existente: {e}")

def colocar_sl(symbol, direccion, sl_price, qty):
    """Coloca el SL como algo-order STOP_MARKET. Cancela cualquier SL previo antes."""
    sl_price = redondear_precio(symbol, sl_price)
    side = SIDE_SELL if direccion == "LONG" else SIDE_BUY
    if DRY_RUN:
        log.info(f"[DRY_RUN] Colocaria SL {direccion} a {sl_price} ({qty} {symbol})")
        return None
    cancelar_sl_existente(symbol)
    orden = client.futures_create_algo_order(
        symbol=symbol, side=side, type="STOP_MARKET", quantity=qty,
        triggerPrice=sl_price, reduceOnly=True,
    )
    log.info(f"SL colocado ({direccion}) a {sl_price}")
    return orden

# ============================================================
# CICLO PRINCIPAL
# ============================================================
def dia_actual_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def ciclo():
    global estado

    hoy = dia_actual_utc()

    if estado.get("paused"):
        log.info("Bot pausado -- no se abren posiciones nuevas (una posicion ya abierta se sigue protegiendo).")
        # igual se deja seguir el flujo normal si hay una posicion abierta, para no dejarla sin SL

    velas = obtener_velas_diarias(SYMBOL, limit=100)
    if len(velas) < EMA_SPAN * 3:
        log.warning("Warmup insuficiente para EMA9, esperando mas datos")
        return

    regimen, rango_previo, vela_actual, vela_anterior = calcular_regimen_y_rango_previo(velas)
    if regimen == 0:
        return

    nuevo_dia = estado.get("current_day") != hoy

    direccion_regimen = "LONG" if regimen == 1 else "SHORT"

    # --- Caso 1: sin posicion ---
    if estado["position"] is None:
        if estado.get("paused"):
            if nuevo_dia:
                estado["current_day"] = hoy
                guardar_estado(estado)
            return
        if estado["esperando_cambio_regimen"] and direccion_regimen == estado["direccion_bloqueada"]:
            # el regimen todavia no cambio -- seguir esperando, sin operar
            if nuevo_dia:
                estado["current_day"] = hoy
                guardar_estado(estado)
            return

        # el regimen cambio (o es la primera vez) -- abrir fresco
        estado["esperando_cambio_regimen"] = False
        estado["direccion_bloqueada"] = None
        precio_actual = obtener_precio_actual(SYMBOL)
        configurar_leverage(SYMBOL, LEVERAGE)

        try:
            orden = abrir_posicion_mercado(SYMBOL, direccion_regimen, precio_actual)
        except Exception as e:
            notify(f"⚠️ ALERTA: fallo al abrir posicion: {e}. Se reintentara el proximo ciclo.", level="error")
            return

        entry_price = entry_price_real(SYMBOL) if not DRY_RUN else precio_actual
        sl_natural = vela_actual["open"] - SL_FRACTION * rango_previo if regimen == 1 else vela_actual["open"] + SL_FRACTION * rango_previo

        qty = abs(posicion_abierta(SYMBOL)) if not DRY_RUN else float(orden["executedQty"])
        try:
            colocar_sl(SYMBOL, direccion_regimen, sl_natural, qty)
        except Exception as e:
            notify(f"⚠️ ALERTA: posicion abierta pero el SL fallo: {e}. Se reintentara el proximo ciclo.", level="error")

        estado["position"] = direccion_regimen
        estado["entry_price"] = entry_price
        estado["sl_price"] = redondear_precio(SYMBOL, sl_natural)
        estado["current_day"] = hoy
        guardar_estado(estado)

        notify(
            f"⚡ ENTRADA RATCHET DIARIO\n"
            f"Dir: {'🟢' if direccion_regimen=='LONG' else '🔴'} {direccion_regimen}\n"
            f"Entry: {entry_price:,.2f}\n"
            f"SL: {estado['sl_price']:,.2f} (-{SL_FRACTION*100:.0f}% del rango de ayer)\n"
            f"Régimen: EMA{EMA_SPAN}"
        )
        return

    # --- Caso 2: posicion abierta -- ratchet diario ---
    if nuevo_dia:
        sl_natural_hoy = (
            vela_actual["open"] - SL_FRACTION * rango_previo if estado["position"] == "LONG"
            else vela_actual["open"] + SL_FRACTION * rango_previo
        )
        sl_anterior = estado["sl_price"]
        sl_nuevo = max(sl_natural_hoy, sl_anterior) if estado["position"] == "LONG" else min(sl_natural_hoy, sl_anterior)

        if sl_nuevo != sl_anterior:
            qty = abs(posicion_abierta(SYMBOL)) if not DRY_RUN else calcular_cantidad(SYMBOL, estado["entry_price"], POSITION_PCT_CAPITAL, LEVERAGE)
            try:
                colocar_sl(SYMBOL, estado["position"], sl_nuevo, qty)
                estado["sl_price"] = redondear_precio(SYMBOL, sl_nuevo)
                log.info(f"Ratchet diario: SL actualizado {sl_anterior:.2f} -> {estado['sl_price']:.2f}")
            except Exception as e:
                notify(f"⚠️ ALERTA: fallo al actualizar el SL diario: {e}. Se reintentara el proximo ciclo.", level="error")

        estado["current_day"] = hoy
        guardar_estado(estado)

    # verificar si el SL ya se toco (posicion cerrada por el exchange)
    if not DRY_RUN:
        qty_actual = posicion_abierta(SYMBOL)
        if qty_actual == 0:
            # el SL se disparo -- registrar el cierre y bloquear reentrada hasta cambio de regimen
            precio_cierre = estado["sl_price"]
            ret_pct = (precio_cierre / estado["entry_price"] - 1) * 100 * (1 if estado["position"] == "LONG" else -1)
            notify(
                f"🛑 SL tocado\n"
                f"Dir: {estado['position']}\n"
                f"Entry: {estado['entry_price']:,.2f}\n"
                f"Exit: {precio_cierre:,.2f}\n"
                f"PnL: {ret_pct:+.3f}% (precio) / {ret_pct*LEVERAGE:+.3f}% ({LEVERAGE}x capital)\n"
                f"Esperando cambio de régimen para volver a operar."
            )
            estado["esperando_cambio_regimen"] = True
            estado["direccion_bloqueada"] = estado["position"]
            estado["position"] = None
            estado["entry_price"] = None
            estado["sl_price"] = None
            guardar_estado(estado)

# ============================================================
# COMANDOS INTERACTIVOS DE TELEGRAM
# ============================================================
def iniciar_telegram_bot():
    if not TELEGRAM_TOKEN:
        log.warning("TELEGRAM_TOKEN no configurado -- comandos interactivos deshabilitados.")
        return

    from telegram import Update
    from telegram.ext import Application, CommandHandler, ContextTypes

    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            f"🤖 RatchetDiario {SYMBOL}\n"
            f"EMA{EMA_SPAN} diario, SL={SL_FRACTION*100:.0f}% del rango anterior, {LEVERAGE}x\n"
            f"Modo: {'🧪 DRY RUN' if DRY_RUN else '💰 CUENTA REAL'}\n\n"
            f"/status - posicion actual\n"
            f"/close - cerrar posicion (espera cambio de régimen para reabrir, como un SL real)\n"
            f"/reset - borrón y cuenta nueva (sin esperar cambio de régimen -- uso puntual)\n"
            f"/pause - pausar (no abrir nuevas)\n"
            f"/resume - reanudar\n"
            f"/balance - saldo USDT\n"
            f"/help - esta ayuda"
        )

    async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await cmd_start(update, context)

    async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
        with estado_lock:
            snap = dict(estado)
        if snap["position"] is None:
            if snap["esperando_cambio_regimen"]:
                await update.message.reply_text(
                    f"⏳ Sin posicion. Esperando a que el regimen cambie de {snap['direccion_bloqueada']}."
                )
            else:
                estado_txt = "⏸️ Pausado" if snap.get("paused") else "Sin posicion, esperando señal"
                await update.message.reply_text(f"📊 {estado_txt}")
            return
        try:
            mark = obtener_precio_actual(SYMBOL)
            dirn_num = 1 if snap["position"] == "LONG" else -1
            pnl = (mark - snap["entry_price"]) * dirn_num / snap["entry_price"] * 100
        except Exception:
            mark = pnl = 0
        dist_sl = abs(snap["sl_price"] - snap["entry_price"]) / snap["entry_price"] * 100 if snap["sl_price"] else 0
        await update.message.reply_text(
            f"📊 Posición activa\n"
            f"Dir:    {'🟢' if snap['position']=='LONG' else '🔴'} {snap['position']}\n"
            f"Entry:  {snap['entry_price']:,.2f}\n"
            f"Mark:   {mark:,.2f}\n"
            f"PnL:    {pnl:+.2f}% (precio) / {pnl*LEVERAGE:+.2f}% ({LEVERAGE}x)\n"
            f"SL:     {snap['sl_price']:,.2f} (-{dist_sl:.2f}%)\n"
            f"{'⏸️ Pausado (no reabre tras cerrar)' if snap.get('paused') else ''}"
        )

    async def cmd_close(update: Update, context: ContextTypes.DEFAULT_TYPE):
        with estado_lock:
            snap = dict(estado)
        if snap["position"] is None:
            await update.message.reply_text("No hay posicion abierta para cerrar.")
            return
        try:
            cerrar_posicion_mercado(SYMBOL, snap["position"])
            cancelar_sl_existente(SYMBOL)
        except Exception as e:
            await update.message.reply_text(f"⚠️ Error al cerrar: {e}")
            return
        with estado_lock:
            estado["esperando_cambio_regimen"] = True
            estado["direccion_bloqueada"] = estado["position"]
            estado["position"] = None
            estado["entry_price"] = None
            estado["sl_price"] = None
            guardar_estado(estado)
        await update.message.reply_text(
            "✋ Posición cerrada manualmente. El bot esperará a que el régimen (EMA9) cambie de signo "
            "antes de volver a operar -- igual que si el SL se hubiera tocado."
        )

    async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Deja el estado completamente en blanco -- sin posicion y SIN bloqueo de
        reentrada, listo para abrir fresco en el proximo ciclo segun el regimen
        actual. Pensado para reiniciar tras pruebas (ej. pasar de DRY_RUN a cuenta
        real), NO para uso rutinario -- para eso usar /close, que preserva la
        espera de cambio de regimen como un stop real."""
        with estado_lock:
            snap = dict(estado)
        if snap["position"] is not None:
            try:
                cerrar_posicion_mercado(SYMBOL, snap["position"])
                cancelar_sl_existente(SYMBOL)
            except Exception as e:
                await update.message.reply_text(f"⚠️ Error al cerrar antes de resetear: {e}")
                return
        with estado_lock:
            estado["position"] = None
            estado["entry_price"] = None
            estado["sl_price"] = None
            estado["esperando_cambio_regimen"] = False
            estado["direccion_bloqueada"] = None
            guardar_estado(estado)
        await update.message.reply_text(
            "🔄 Estado reseteado por completo. El bot va a abrir una posición fresca "
            "en el próximo ciclo, según el régimen actual (sin esperar ningún cambio)."
        )

    async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
        with estado_lock:
            estado["paused"] = True
            guardar_estado(estado)
        await update.message.reply_text("⏸️ Pausado. No se abrirán posiciones nuevas (una posición ya abierta se sigue protegiendo con su SL).")

    async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
        with estado_lock:
            estado["paused"] = False
            guardar_estado(estado)
        await update.message.reply_text("▶️ Reanudado.")

    async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
        try:
            capital = obtener_capital_disponible()
            await update.message.reply_text(f"💰 Balance USDT: {capital:,.2f}")
        except Exception as e:
            await update.message.reply_text(f"⚠️ Error al consultar balance: {e}")

    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("close", cmd_close))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("balance", cmd_balance))

    def correr_polling():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        app.run_polling(stop_signals=None)

    hilo = threading.Thread(target=correr_polling, daemon=True)
    hilo.start()
    log.info("Bot de comandos de Telegram iniciado en hilo de fondo.")

def main():
    notify(f"🚀 Bot iniciado ({'DRY RUN' if DRY_RUN else 'CUENTA REAL'}) -- {SYMBOL}, EMA{EMA_SPAN} diario, SL={SL_FRACTION*100:.0f}%, {LEVERAGE}x")
    iniciar_telegram_bot()
    while True:
        try:
            with estado_lock:
                ciclo()
        except Exception as e:
            log.exception(f"Error en el ciclo principal: {e}")
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
