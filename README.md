# Ratchet EMA9 diario

Estrategia validada el 26-ago-2026 sobre BTC y ETH, histórico 2020-2026,
velas de 1 día. Ver el docstring completo en `ratchet_diario_ema9.py` para
el mecanismo exacto.

## Por qué es distinto (y más simple) que el bot de 4h anterior

- **Sin reentrada a un nivel de precio.** Cuando el SL toca, el bot queda
  plano y espera a que el régimen (EMA9) cambie de signo — no persigue
  ningún nivel específico. Esto elimina por completo el problema de "ya
  superado" (reentrada a precio de mercado en vez del nivel teórico) que
  encontramos y que terminó destruyendo el margen de la versión de 4h.
- **Sin trailing intra-vela.** El SL se recalcula una sola vez por día,
  no cada 5 minutos — no hace falta, porque el margen por operación acá
  es 20-30 veces más ancho que el costo de comisión.
- **Entrada siempre al open del día** — un precio conocido y ejecutable
  sin ambigüedad, no un nivel a esperar.

## Resultados de referencia (neto de 0.10%, sin apalancar, 2024+)

| | BTC | ETH |
|---|---|---|
| n | 152 | 156 |
| Win rate | 74.6% | 75.6% |
| z-score | 6.48 | 5.46 |
| Neto por operación | +2.44% | +3.22% |
| MaxDD | -4.3% | -4.3% |

## Apalancamiento

- Ninguna operación individual, en el histórico 2020-2026, se acercó a
  liquidación ni a 5x (peor caso: -13.25% de pérdida en una sola operación
  a 5x).
- **Peor drawdown histórico real** (peak-to-trough, no solo "por debajo
  del capital inicial"):
  - A 3x: máximo -30.9% (BTC, 2021).
  - A 5x: máximo -47.2% (BTC, 2021).
- **Peor caída genuina por debajo del capital inicial** (más relevante
  que el drawdown de pico a valle): -27.4% (BTC, 2022, a 5x). La mayoría
  de los años nunca estuvo por debajo del capital inicial, incluso con
  drawdowns de pico a valle grandes.
- Recomendación: **3x como techo prudente**. 5x es tolerable en cuanto a
  riesgo de liquidación por operación, pero exige estar preparado para una
  caída de hasta ~47% en el peor escenario histórico.

## Configuración (variables de entorno)

```
BINANCE_API_KEY=...
BINANCE_API_SECRET=...
TELEGRAM_TOKEN=...
TELEGRAM_CHAT_ID=...
SYMBOL=ETHUSDT
EMA_SPAN=9
SL_FRACTION=0.75
LEVERAGE=3
POSITION_PCT_CAPITAL=0.95
POLL_SECONDS=60
STATE_FILE=/data/ratchet_diario_state.json
DRY_RUN=true
```

**Importante**: `DRY_RUN` arranca en `true` por defecto — cambiarlo
explícitamente a `false` recién cuando se quiera operar con cuenta real,
y solo después de correrlo en simulación unos días para confirmar que el
régimen y los niveles de SL calculados coinciden con lo esperado.

## Pendiente antes de operar en real (no hecho todavía)

- **Reconciliación contra un día real** — a diferencia de la versión de
  4h, esta variante nunca se contrastó contra órdenes reales de Binance.
  El margen es mucho más ancho, así que no se espera que un slippage
  normal la afecte, pero no se confirmó explícitamente.
- Requiere volumen persistente montado en `/data` (igual que el bot
  anterior) para que el estado sobreviva reinicios del contenedor.

## Comportamiento al arrancar

El bot **no abre ninguna posición hasta cruzar la primera medianoche UTC**
después del arranque — si lo desplegás a mitad de día, espera pacientemente
(revisando cada `POLL_SECONDS`, sin operar) hasta el próximo cambio de día,
para que la primera entrada también sea "al open", igual que todas las que
se validaron en el backtest.

## Comandos de Telegram

- `/start`, `/help` — información del bot y lista de comandos.
- `/status` — posición actual, PnL, distancia al SL, o el estado de espera
  correspondiente (esperando primera medianoche, esperando cambio de
  régimen, o pausado).
- `/close` — cierra la posición actual manualmente a mercado.
- `/pause` — no abre posiciones nuevas (una posición ya abierta se sigue
  protegiendo con su SL normalmente).
- `/resume` — reanuda la operativa normal.
- `/balance` — saldo USDT disponible.

# ratchet-diario-ema9
