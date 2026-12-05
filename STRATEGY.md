# STRATEGY.md — Patient Ledger

## What the bot does

Patient Ledger trades ETH, SOL and RAY against BTC on 15-minute candles. It
starts with 1 BTC and aims to finish with more BTC while keeping its worst
drawdown shallow, because the score is **final BTC × (1 − worst drawdown)**:
a drawdown costs exactly as much as the same-sized loss in final BTC, and
every round trip also pays 0.6% in fees (0.3% each way). The bot therefore
trades rarely — 4 filled trades on the practice window — and only from
strength.

## Decision logic (per asset, independent except for the shared BTC balance)

1. **Trend entry.** After a 32-candle warmup, buy 20% of total holdings when
   the 6-candle average close (90 minutes) sits at least 1.5% above the
   24-candle average close (6 hours). Both averages are plain integer means
   of closes. The 1.5% gap is the confirmation: a flat or falling asset never
   qualifies, however it wiggles, so the bot stays in BTC through chop and
   downtrends instead of bleeding fees.
2. **Probe.** If ETH is still unheld at step 150 (just past halfway), buy 20%
   of it anyway. This guarantees at least one filled trade even in a window
   where the trend filter never fires (a steady downtrend), which the rules
   require for a prize; ETH is the least volatile of the three assets, and
   the probe carries the same trailing stop as any other position.
3. **Pyramid.** While holding, if the close is at least 3% above the last buy
   fill and the fast average is still above the slow one, add one more 20%
   tranche (at most one extra per position). Strength adds exposure; weakness
   never does. The shared balance usually funds only one pyramid across the
   three assets, and it goes to whichever asset confirms first.
4. **Exit — trailing stop only.** Sell 100% when the close falls 5% below the
   highest close since entry. There is no fixed stop-loss against the entry
   price and no take-profit: in a steady rise the stop trails far below and
   never fires, while a real 5% pullback from the peak gets the bot back to
   BTC. After an exit, the asset is left alone for 16 candles before any
   re-entry, so a choppy breakdown cannot churn it.

## Position management and bookkeeping

The bot never sees its balance or positions, so it keeps its own ledger that
mirrors the engine exactly, in integers only:

- BTC balance, each asset's quantity, the latest close per asset, and the one
  order per asset that may still be waiting to fill.
- An order decided on an asset's line fills at that asset's next candle open:
  when the asset's next line arrives at exactly t + 15 minutes the pending
  order is settled at this candle's open (buy: fee taken, quantity computed
  from the open; sell: proceeds from the open, fee taken); when the next line
  is later, the order was rejected and nothing changed.
- A buy spends floor(total holdings × 20 / 100); pending buys reserve their
  spend against the balance, exactly like the engine, so a buy the engine
  would reject is never sent. A sell of 100% closes the whole position.
- All price comparisons use the integer pBTC strings directly — no floats
  anywhere, no randomness — so two runs decide identically on every line.

## Why this design, and what it does not do

- **Why not trade every candle?** The 15-minute candles move about
  0.3–0.5% per candle next to a 0.3% fee. The kit's momentum baseline, which
  buys up candles and sells down candles, loses 21% on the practice window.
  The 1.5% confirmation gap and the 5% trailing stop are deliberately wide
  compared with that noise.
- **Why 20% positions?** It is the minimum trade size, and it caps the damage
  of any single entry: a position stopped out at −5% costs about 1% of total
  holdings. Three such positions plus one pyramid put at most ~80% of holdings
  at risk, and only after the trend has already confirmed.
- **Why no take-profit?** In the practice window the alts rose ~8–9% against
  BTC in the second half; a take-profit would have cut that ride short. The
  trailing stop is the only exit because it protects the downside without
  capping the upside.
- **What it does not do:** no shorting (impossible in this market), no
  leverage, no volume signal (volume is always 0), no use of high/low except
  through closes, no fitting to the practice window beyond choosing round,
  wide parameters (6/24 candles, 1.5%, 3%, 5%) that behave the same across
  the window's two halves and on the window time-reversed.

## Practice-window results (kit dev data, 288 steps)

- Score **1,038,028,540,605 pBTC** (1.038 BTC), final **1,056,330,396,803
  pBTC** (1.056 BTC), worst drawdown **17,325 ppm** (1.73%), **4 trades**
  (ETH 1, SOL 1, RAY 2), 0 rejected decisions, both runs identical.
- Robustness checks with the same rules: first half only 0.994, second half
  only 1.027, window time-reversed (a steady ~9% alt selloff) 0.997 with the
  probe trade filled, and three shuffled-return windows 0.986–1.012. The
  strategy does not depend on the practice window being an uptrend.
