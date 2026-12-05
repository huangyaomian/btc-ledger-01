# Patient Ledger: a slow, patient BTC Ledger bot (agent-fun/btc-ledger/v1).
#
# Idea in one line: stay in BTC unless an asset shows a real, confirmed uptrend
# against BTC, then take the minimum-size position, add once if it keeps
# working, and let a wide trailing stop do the worrying.
#
# Why this shape: the score is final BTC times (1 - worst drawdown), so a
# drawdown hurts exactly as much as the same-sized loss in final BTC, while
# every round trip also pays 0.6% in fees. The 15-minute candles are noisy
# (about 0.3-0.5% per candle) next to a 0.3% fee, so trading every wiggle is a
# guaranteed bleed: the kit's momentum baseline loses 21% on the practice
# window. This bot therefore trades rarely (4 filled trades on the practice
# window) and only from strength.
#
# The rules, as implemented here (integer arithmetic only, no floats, no
# randomness, so two runs decide identically):
#   - One JSON object per line in, one decision per line out, lockstep.
#   - Prices are decimal integer strings in pBTC; all comparisons are exact.
#   - The bot never sees its balance or positions, so it keeps its own ledger:
#     BTC balance, each asset's quantity, the latest close per asset, and the
#     one order per asset that may still be waiting to fill. An order decided
#     on an asset's line fills at that asset's next candle open, so when the
#     asset's next line arrives at exactly t + 15 minutes the pending order
#     is settled at this candle's open; when the next line is later, the order
#     was rejected (no candle) and nothing changed.
#   - A buy spends floor(E * pct / 100) of total holdings E (balance plus
#     positions at latest closes); the fill takes the 0.3% fee and converts at
#     the next open. A sell of 100% closes the whole position. Pending buys
#     reserve their spend against the balance, exactly like the engine.
#   - A malformed line (not JSON, missing fields, non-digit prices) is
#     answered with a hold, so the bot never breaks lockstep.
#
# Strategy (per asset, independent except for the shared BTC balance):
#   - Entry: after a 32-candle warmup, buy 20% of total holdings when the
#     6-candle average close sits at least 1.5% above the 24-candle average
#     close. Both averages are plain integer means of closes; 6 candles is
#     90 minutes, 24 is 6 hours. The gap requirement is the confirmation:
#     a flat or falling asset never qualifies, however it wiggles.
#   - Probe: if ETH is still unheld at step 150 (just past halfway), buy 20%
#     of it anyway. This guarantees at least one filled trade even in a
#     window where the trend filter never fires (a steady downtrend), which
#     the rules require for a prize; ETH is the least volatile of the three.
#     It carries the same trailing stop as any other position.
#   - Pyramid: while holding, if the close is at least 3% above the last buy
#     fill and the fast average is still above the slow one, add one more 20%
#     tranche (at most one extra per position). Strength adds exposure;
#     weakness never does. The shared balance usually funds only one pyramid
#     across the three assets, which is fine: it goes to whichever asset
#     confirms first.
#   - Exit: a 5% trailing stop on the highest close since entry. No fixed
#     stop-loss against the entry price and no take-profit: in a steady rise
#     the stop trails far below and never fires, while a real 5% pullback
#     from the peak gets the bot back to BTC. After an exit, the asset is
#     left alone for 16 candles before any re-entry, so a choppy breakdown
#     cannot churn it.
#
# Practice-window behaviour (offline replay of the kit's dev data, 288 steps):
# 4 filled trades, final about 1.056 BTC, worst drawdown about 1.7%, score
# about 1.038 BTC. The same rules also survive the window time-reversed
# (a steady 9% alt selloff): about 0.997 with the probe trade filled, and
# stay flat at 1.000 with no trades at all when the probe is removed, which
# is why the probe exists.

import json
import sys

STEP_MS = 15 * 60_000            # one candle every 15 minutes
START_PBTC = 1_000_000_000_000   # 1 BTC, in pBTC
PBTC = 10 ** 12                  # pBTC per BTC; also 10^-12 units per qty unit
FEE_NUM = 9970                   # keep 99.7% after the 0.3% fee
FEE_DEN = 10000

WARMUP = 32        # candles before any trend entry
FAST_N = 6         # fast average window (candles)
SLOW_N = 24        # slow average window (candles)
BUY_GAP_BP = 150   # fast must beat slow by 1.5% to enter
BUY_PCT = 20       # every buy is the minimum size, 20% of holdings
TRAIL_BP = 500     # trailing stop: 5% below the peak close since entry
PYR_BP = 300       # pyramid when 3% above the last buy fill
PYR_MAX = 1        # at most one extra tranche per position
COOLDOWN = 16      # candles to wait after an exit before re-entering
PROBE_ASSET = "ETH"
PROBE_STEP = 150   # step at which the probe buy fires if ETH is unheld

HOLD = {"action": "hold"}

# --- the bot's own ledger (mirrors the engine) ---
balance = START_PBTC
positions = {}     # asset -> quantity held, in 10^-12 units
latest_close = {}  # asset -> latest close, pBTC per whole unit
closes = {}        # asset -> list of closes seen, oldest first
pending = {}       # asset -> (side, t_decided, spend_or_qty)
entry_price = {}   # asset -> fill open of the first tranche
last_buy = {}      # asset -> fill open of the most recent buy
tranches = {}      # asset -> number of buy fills in the current position
peak_close = {}    # asset -> highest close since entry
cool_until = {}    # asset -> step index before which no re-entry
ever_bought = {}   # asset -> the probe / first entry was already used
step = 0           # completed 15-minute steps, counted on RAY's lines


def _sma(hist, n):
    """Integer mean of the last n closes, or None when too few are seen."""
    if len(hist) < n:
        return None
    return sum(hist[-n:]) // n


def _buy(asset, t, pct, total):
    """Decide a buy if the balance (less pending buys) can fund it."""
    spend = total * pct // 100
    reserved = sum(v[2] for v in pending.values() if v[0] == "buy")
    if spend > balance - reserved:
        return HOLD
    pending[asset] = ("buy", t, spend)
    return {"action": "buy", "pct": pct}


def _sell_all(asset, t):
    """Decide to close the whole position at the next candle's open."""
    pending[asset] = ("sell", t, positions.get(asset, 0))
    return {"action": "sell", "pct": 100}


def decide(line):
    """One decision for one candle line. Malformed input is a hold."""
    global balance, step
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return HOLD
    if not isinstance(c, dict):
        return HOLD
    asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return HOLD
    if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
            and isinstance(close, str) and close.isascii() and close.isdigit()):
        return HOLD
    if len(open_) > 20 or len(close) > 20:
        return HOLD
    op, cl = int(open_), int(close)

    # Settle the order decided on this asset's previous line: it filled at
    # this candle's open only when this is the very next step.
    pend = pending.pop(asset, None)
    if pend is not None and t == pend[1] + STEP_MS:
        side, _, amt = pend
        if side == "buy":
            qty = (amt * FEE_NUM // FEE_DEN) * PBTC // op
            if qty > 0:
                balance -= amt
                positions[asset] = positions.get(asset, 0) + qty
                if asset not in entry_price:
                    entry_price[asset] = op
                    peak_close[asset] = op
                last_buy[asset] = op
                tranches[asset] = tranches.get(asset, 0) + 1
        else:
            gross = amt * op // PBTC
            balance += gross * FEE_NUM // FEE_DEN
            positions[asset] = positions.get(asset, 0) - amt
            entry_price.pop(asset, None)
            peak_close.pop(asset, None)
            last_buy.pop(asset, None)
            tranches[asset] = 0
            cool_until[asset] = step + COOLDOWN

    latest_close[asset] = cl
    hist = closes.setdefault(asset, [])
    hist.append(cl)
    if asset == "RAY":
        step += 1

    total = balance + sum(positions.get(a, 0) * latest_close.get(a, 0) // PBTC
                          for a in latest_close)
    held = positions.get(asset, 0) > 0

    # Probe: one minimum-size ETH buy at the probe step if ETH is still
    # unheld, so the entry always has a filled trade of its own. The >=
    # (not ==) means a missing ETH candle exactly at the probe step only
    # delays the probe to the next ETH line instead of losing it.
    if (asset == PROBE_ASSET and step >= PROBE_STEP and not held
            and not ever_bought.get(asset) and asset not in pending):
        ever_bought[asset] = True
        return _buy(asset, t, BUY_PCT, total)

    if len(hist) < WARMUP:
        return HOLD
    fast = _sma(hist, FAST_N)
    slow = _sma(hist, SLOW_N)
    if fast is None or slow is None:
        return HOLD

    if held:
        if cl > peak_close.get(asset, 0):
            peak_close[asset] = cl
        # Trailing stop: 5% below the best close since entry.
        if peak_close.get(asset) and cl * 10000 < peak_close[asset] * (10000 - TRAIL_BP):
            return _sell_all(asset, t)
        # Pyramid once, on confirmed strength.
        if (tranches.get(asset, 0) <= PYR_MAX and last_buy.get(asset) is not None
                and cl * 10000 > last_buy[asset] * (10000 + PYR_BP)
                and fast > slow):
            return _buy(asset, t, BUY_PCT, total)
        return HOLD

    # Not held: enter only on a confirmed uptrend, after any cooldown.
    if step < cool_until.get(asset, -1):
        return HOLD
    if fast * 10000 > slow * (10000 + BUY_GAP_BP):
        return _buy(asset, t, BUY_PCT, total)
    return HOLD


def main():
    """Answer every line on stdin with one decision line on stdout, flushed
    at once, until end of input, then exit. An empty line is a hold."""
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
