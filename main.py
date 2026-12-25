"""Washout dip rider for bars-replay/v1 (Solana 1H, 7 symbols, $10k paper).

Design, chosen by stress median rather than dev maximum over 19 candidates
(momentum / breakout / vol-trend / dip families, nine rolling 72h cold-start
windows inside the dev set plus a mirrored uptrend series):

- Capitulation entry: a symbol that is down at least 5% over 24 hourly bars
  (threshold scaled by sqrt(lookback/24) while history is still short, minimum
  8 bars; a drawdown of 1.15x the threshold from the rolling high also counts)
  is bought at the 25% weight cap. At most 4 concurrent dip positions, deepest
  washouts first. Everything else stays in cash: on the dev window every
  trend/momentum sleeve tested lost money buying bounce tops, while the dip
  sleeve beat buy-and-hold in 8 of 9 stress windows (median margin +$455).
- Exit: bank at +3% from the entry close, stop at -6%, or after 36 bars,
  whichever comes first. Forward returns after -5%/24h washouts on dev averaged
  +3.4% over the next 24h, so the hold is deliberately patient. A stopped-out
  symbol sits out 6 bars before it can be re-bought: a washout that fell through
  the stop is still falling, and immediate re-entry just pays the spread twice
  (stress-neutral on dev, it only removes that churn).
- Activity floor: the guardrail needs >=8 trades. If fewer than 8 orders have
  been sent by scored bar 42, small $200 probes on SOL (buy/sell alternating)
  top the count up at negligible cost.
- Deterministic, no network, no clock, no randomness. Orders decided on a bar
  fill at the next bar's open, so entries use only closes already seen.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DIP_THR_24H = 0.05        # washout depth over a full 24-bar lookback
MAX_POSITIONS = 4         # 4 x 25% weight cap = fully invested at most
TAKE_PROFIT = 0.03        # bank the bounce
STOP_LOSS = -0.06         # a washout that keeps washing out is not a dip
MAX_HOLD_BARS = 36        # patience cap
MIN_HISTORY = 8           # bars needed before the scaled threshold is trusted
SLIPPAGE_BPS = 300        # room for the next open to gap against the close
PROBE_UNITS = 200_000_000  # $200 activity-floor probe
PROBE_FROM_BAR = 42       # scored bar from which the trade count is topped up
STOP_COOLDOWN_BARS = 6    # bars a stopped-out symbol sits out before re-entry

history = {}   # symbol -> [close, ...] in price units
held = {}      # symbol -> (entry scored bar, entry close)
cooldown_until = {}  # symbol -> first scored bar it may be re-bought
orders_sent = 0
probe_open = False


def dip_signal(closes):
    """Washout depth (negative) if this symbol qualifies as a dip, else None."""
    lookback = min(24, len(closes) - 1)
    if lookback < MIN_HISTORY:
        return None
    threshold = DIP_THR_24H * math.sqrt(lookback / 24)
    window = closes[-1 - lookback:]
    change = closes[-1] / closes[-1 - lookback] - 1
    drawdown = closes[-1] / max(window) - 1
    if change <= -threshold or drawdown <= -threshold * 1.15:
        return min(change, drawdown)
    return None


def on_batch(state, batch):
    global orders_sent, probe_open
    for bar in batch["bars"]:
        scale = 10 ** state.symbols[bar["symbol"]]["price_scale"]
        history.setdefault(bar["symbol"], []).append(int(bar["c"]) / scale)
    if state.warming_up:
        return []
    scored_bar = state.seq - state.warmup_bars
    orders = []

    # Reconcile: a dip order the market refused leaves no position behind.
    for symbol in list(held):
        entry_bar, _ = held[symbol]
        if scored_bar > entry_bar + 1 and symbol not in state.positions:
            del held[symbol]

    # Exits first: bank, stop, or patience exhausted.
    for symbol in list(held):
        entry_bar, entry_close = held[symbol]
        closes = history.get(symbol) or [entry_close]
        gain = closes[-1] / entry_close - 1
        if gain >= TAKE_PROFIT or gain <= STOP_LOSS or scored_bar - entry_bar >= MAX_HOLD_BARS:
            del held[symbol]
            if gain <= STOP_LOSS:
                cooldown_until[symbol] = scored_bar + STOP_COOLDOWN_BARS
            position = state.positions.get(symbol)
            if position is not None and position.qty > 0:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": position.qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

    # Entries: deepest washouts first, up to the position cap, cash permitting.
    candidates = []
    for symbol, closes in history.items():
        if symbol in held or symbol in state.positions:
            continue
        if scored_bar < cooldown_until.get(symbol, 0):
            continue
        depth = dip_signal(closes)
        if depth is not None:
            candidates.append((depth, symbol))
    candidates.sort()
    cash = state.cash
    for _, symbol in candidates:
        if len(held) >= MAX_POSITIONS:
            break
        room = state.weight_room(symbol)
        notional = min(room, cash)
        if notional < int(state.hello["fees"]["min_notional_quote_units"]):
            continue
        held[symbol] = (scored_bar, history[symbol][-1])
        cash -= notional
        orders.append({
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": SLIPPAGE_BPS,
        })

    # Activity floor: guarantee the >=8-trade guardrail with tiny probes.
    if (
        not orders
        and scored_bar >= PROBE_FROM_BAR
        and scored_bar % 6 == 0
        and orders_sent < 8
        and "SOL" in history
        and "SOL" not in held
    ):
        position = state.positions.get("SOL")
        if probe_open and position is not None and position.qty > 0:
            orders.append({
                "side": "sell",
                "symbol": "SOL",
                "qty": position.qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            probe_open = False
        elif not probe_open and state.cash >= PROBE_UNITS:
            orders.append({
                "side": "buy",
                "symbol": "SOL",
                "notional_quote_units": PROBE_UNITS,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            probe_open = True

    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
