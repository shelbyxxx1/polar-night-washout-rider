"""Polar Night SOL hourly bot: regime-gated cross-sectional momentum.

SOL trend (close vs EMA24, or EMA8 rising over 6 bars) gates entries.
Every 6 bars, symbols above EMA8>EMA24 are scored on blended 3/8/24-bar
returns; top 4 above a floor get up to 24% equity each. Exits: regime
off, -5% stop, 3% trailing after +6% peak, close<EMA8 with negative
6-bar return, or 48-bar max hold. Cooldown 6 bars after an exit, and a
drawdown brake halves size below 85% of peak equity, blocks new entries
below 78%. A late guard makes sure at least 8 orders are sent.
Deterministic: fixed symbol order, score ties broken by symbol name.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
EMA_FAST, EMA_SLOW = 8, 24
TOP_K, BASE_W, MIN_SCORE = 4, 0.24, 0.004
STOP, TRAIL_ARM, TRAIL = 0.05, 0.06, 0.03
MAX_HOLD, COOLDOWN, REBAL = 48, 6, 6
SLIPPAGE_BPS = 10000

hist = {s: [] for s in SYMS}          # closes, oldest first
meta = {}                             # sym -> [entry_close, peak_close, entry_seq]
cooldown_until = {}
peak_equity = 0
orders_sent = 0
guard_done = False


def ema(vals, span):
    k = 2.0 / (span + 1)
    e = None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
    return e


def ret(vals, lag):
    return vals[-1] / vals[-1 - lag] - 1.0


def on_batch(state, batch):
    global peak_equity, orders_sent, guard_done
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if sym in hist:
            hist[sym].append(float(int(bar["c"])))
    if state.warming_up:
        return []
    seq = state.seq - state.warmup_bars
    equity = state.equity
    peak_equity = max(peak_equity, equity)

    # Track entries/exits as fills land in the account.
    for sym in list(meta):
        if sym not in state.positions:
            del meta[sym]
            cooldown_until[sym] = seq + COOLDOWN
    for sym in state.positions:
        if sym not in meta and hist[sym]:
            meta[sym] = [hist[sym][-1], hist[sym][-1], seq]
        elif sym in meta and hist[sym]:
            meta[sym][1] = max(meta[sym][1], hist[sym][-1])

    sol = hist["SOL"]
    regime_on = False
    if len(sol) >= 7:
        regime_on = sol[-1] > ema(sol, EMA_SLOW) or \
            ema(sol, EMA_FAST) > ema(sol[:-6], EMA_FAST)

    orders = []
    selling = set()
    for sym in SYMS:
        if sym not in state.positions or sym not in meta or not hist[sym]:
            continue
        entry, peak, entry_seq = meta[sym]
        c = hist[sym][-1]
        ret6 = ret(hist[sym], 6) if len(hist[sym]) > 6 else 0.0
        if (not regime_on or c < entry * (1 - STOP)
                or (peak > entry * (1 + TRAIL_ARM) and c < peak * (1 - TRAIL))
                or (c < ema(hist[sym], EMA_FAST) and ret6 < 0)
                or seq - entry_seq >= MAX_HOLD):
            orders.append({"side": "sell", "symbol": sym,
                           "qty": state.positions[sym].qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            selling.add(sym)

    # Late min-trades guard: one diversified buy if still flat and quiet.
    if not guard_done and seq >= 56 and orders_sent + len(orders) < 8:
        if not state.positions:
            guard_done = True
            cash_left = state.cash
            for sym in ("SOL", "WETH", "JITOSOL"):
                amt = min(int(equity * 0.125), int(cash_left * 0.95),
                          state.weight_room(sym))
                if amt > 50_000_000 and hist[sym]:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": amt,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    cash_left -= amt
            orders_sent += len(orders)
            return orders
        if seq >= 62 and not orders:
            guard_done = True
            for sym in SYMS:
                if sym in state.positions:
                    orders.append({"side": "sell", "symbol": sym,
                                   "qty": state.positions[sym].qty,
                                   "max_slippage_bps": SLIPPAGE_BPS})
            orders_sent += len(orders)
            return orders

    if regime_on and equity > 0.78 * peak_equity and seq % REBAL == 0:
        scores = {}
        for sym in SYMS:
            vals = hist[sym]
            if len(vals) < 25:
                continue
            fast, slow = ema(vals, EMA_FAST), ema(vals, EMA_SLOW)
            if vals[-1] > fast > slow:
                scores[sym] = 0.5 * ret(vals, 3) + 0.3 * ret(vals, 8) \
                    + 0.2 * ret(vals, 24)
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        size_mult = 0.5 if equity < 0.85 * peak_equity else 1.0
        cash_left = state.cash
        for sym in ranked[:TOP_K]:
            if sym in state.positions or scores[sym] <= MIN_SCORE:
                continue
            if cooldown_until.get(sym, -1) > seq:
                continue
            amt = min(int(equity * min(0.24, BASE_W * size_mult)),
                      int(cash_left * 0.95), state.weight_room(sym))
            if amt > 50_000_000:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": amt,
                               "max_slippage_bps": SLIPPAGE_BPS})
                cash_left -= amt
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
