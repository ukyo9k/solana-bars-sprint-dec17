#!/usr/bin/env python3
"""Hourly Solana bars strategy: cross-sectional momentum with a regime gate.

Protocol: agent-fun/bars-replay/v1 (hello / batch / done JSON lines on stdin,
one reply line per batch on stdout).  Standard library only, deterministic:
no clock, no environment, no randomness, no network.

Idea, in plain terms
--------------------
The window is only 72 hourly bars and the bar to clear is an equal-weight
buy-and-hold of seven very correlated Solana-ecosystem assets.  Two things
can beat that basket: (1) owning more of whichever assets are actually
trending up over the last few hours and less of the laggards, and
(2) sitting partly in cash when the whole complex is falling, instead of
riding it down at full weight.

So every bar the bot scores each asset on blended momentum (3h / 6h / 12h /
24h log returns, shorter horizons weighted more), divides by recent
volatility so a wild memecoin does not win the ranking just by being wild,
and turns the scores into target weights for the top names.  A market-wide
regime term (the median asset's 6h/12h return) scales total exposure
between a floor and a cap: risk-on when the complex rises, defensive when
it falls.  Rebalancing is deliberately lazy -- a position only trades when
its weight is far enough from target to be worth the 15 bps round-trip
cost (10 bps fee + 5 bps slippage each way) -- and a drawdown guard cuts
exposure if equity falls materially from its peak.  The first bar, with no
history at all, buys a near-equal basket so the bot is never starting from
behind buy-and-hold while it waits for signal; the tilts then rotate that
basket as evidence arrives.
"""

import json
import math
import sys

# --- tunables -------------------------------------------------------------
HORIZONS = ((3, 0.35), (6, 0.30), (12, 0.20), (24, 0.15))  # (hours, weight)
TOP_N = 4                # hold at most this many names at target weight
MAX_WEIGHT = 0.24        # per-asset cap, just under the 25% harness cap
MIN_WEIGHT = 0.04        # ignore dust targets below this
EXPOSURE_MIN = 0.20      # total invested fraction in a falling regime
EXPOSURE_MAX = 0.97      # total invested fraction in a rising regime
REBALANCE_BAND = 0.05    # trade only if |weight - target| exceeds this
MIN_TRADE_FRAC = 0.03    # ... and the trade is at least this fraction of equity
COOLDOWN_BARS = 10        # minimum bars between trades in the same asset
REBALANCE_EVERY = 12      # only reconsider the book every this many bars
TARGET_SMOOTHING = 0.6   # EMA weight on the previous target (hysteresis)
MAX_SLIPPAGE_BPS = 250   # generous: impact is tiny at this size, gaps are not
DD_SOFT = 0.07           # drawdown from peak where exposure starts scaling down
DD_HARD = 0.16           # drawdown where exposure is cut to the floor


def log_returns(closes):
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0]


def momentum_score(closes):
    """Volatility-normalised blended momentum; None until 4 closes exist."""
    if len(closes) < 4:
        return None
    rets = log_returns(closes)
    if len(rets) < 3:
        return None
    # Recent volatility from hourly returns (floor avoids division blow-ups
    # on a flat series such as a staked-SOL token tracking SOL tightly).
    window = rets[-24:]
    mean = sum(window) / len(window)
    var = sum((r - mean) ** 2 for r in window) / len(window)
    vol = max(math.sqrt(var), 0.0015)
    score = 0.0
    used = 0.0
    for hours, weight in HORIZONS:
        if len(closes) > hours:
            ret = math.log(closes[-1] / closes[-1 - hours])
            # Scale each horizon to a per-hour rate, then risk-adjust.
            score += weight * (ret / hours) / vol
            used += weight
    if used == 0:
        return None
    return score / used


def regime_exposure(histories):
    """Total invested fraction from the median asset's medium-term return."""
    medians = []
    for hours in (6, 12):
        vals = []
        for closes in histories.values():
            if len(closes) > hours and closes[-1 - hours] > 0:
                vals.append(math.log(closes[-1] / closes[-1 - hours]))
        if vals:
            vals.sort()
            medians.append(vals[len(vals) // 2])
    if not medians:
        return 0.85  # no evidence yet: mostly invested, some dry powder
    signal = sum(medians) / len(medians)
    # signal of +2% over ~9h -> full exposure; -2% -> floor; linear between.
    frac = 0.5 + signal / 0.04
    frac = min(1.0, max(0.0, frac))
    return EXPOSURE_MIN + frac * (EXPOSURE_MAX - EXPOSURE_MIN)


def target_weights(histories, exposure):
    """Map symbol -> target weight (fraction of equity)."""
    symbols = sorted(histories)
    scores = {}
    for sym in symbols:
        s = momentum_score(histories[sym])
        if s is not None:
            scores[sym] = s
    if not scores:
        # First bars: near-equal basket, slightly under full exposure.
        w = min(MAX_WEIGHT, 0.90 / max(1, len(symbols)))
        return {sym: w for sym in symbols}
    ranked = sorted(scores, key=lambda s: (-scores[s], s))
    picks = [s for s in ranked[:TOP_N] if scores[s] > -0.02]
    if not picks:
        picks = ranked[:2]
    # Softmax over scores with a floor, so the leader is favoured but the
    # basket stays diversified enough to survive one bad hour.
    raw = {}
    for sym in picks:
        raw[sym] = 0.35 + math.exp(max(-1.5, min(1.5, scores[sym] * 1.2)))
    total = sum(raw.values())
    targets = {}
    for sym in picks:
        w = exposure * raw[sym] / total
        if w >= MIN_WEIGHT:
            targets[sym] = min(MAX_WEIGHT, w)
    # Redistribute any weight lost to the per-asset cap to uncapped picks.
    for _ in range(3):
        short = exposure - sum(targets.values())
        room = [s for s in targets if targets[s] < MAX_WEIGHT - 1e-9]
        if short <= 0.005 or not room:
            break
        add = short / len(room)
        for sym in room:
            targets[sym] = min(MAX_WEIGHT, targets[sym] + add)
    return targets


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_equity = self.equity
        self.positions = {}          # symbol -> qty (raw units)
        self.latest_close = {}       # symbol -> raw close price
        self.histories = {s: [] for s in self.symbols}
        self.last_trade_bar = {}     # symbol -> seq of last order sent
        self.orders_sent = 0
        self.prev_targets = {}
        self.seq = -1
        self.warmup = int(hello.get("warmup_bars", 0))

    def next_id(self):
        self.orders_sent += 1
        return f"o{self.orders_sent}"

    def position_value(self, sym):
        qty = self.positions.get(sym, 0)
        price = self.latest_close.get(sym)
        if not qty or price is None:
            return 0
        m = self.meta[sym]
        return qty * price * 10 ** self.quote_scale // 10 ** (m["qty_scale"] + m["price_scale"])

    def qty_for_value(self, sym, value):
        price = self.latest_close.get(sym)
        if not price:
            return 0
        m = self.meta[sym]
        return value * 10 ** (m["qty_scale"] + m["price_scale"]) // (price * 10 ** self.quote_scale)

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            self.latest_close[sym] = close
            hist = self.histories.setdefault(sym, [])
            hist.append(close)
            if len(hist) > 96:
                del hist[:-96]
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        self.peak_equity = max(self.peak_equity, self.equity)
        if self.seq < self.warmup or self.equity <= 0:
            return []

        exposure = regime_exposure(self.histories)
        # Drawdown guard: scale exposure down as equity falls from its peak,
        # so a bad regime cannot compound into a guardrail breach (25%).
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd > DD_SOFT:
                scale = max(0.25, 1.0 - (dd - DD_SOFT) / max(1e-9, DD_HARD - DD_SOFT) * 0.75)
                exposure *= scale
        raw_targets = target_weights(self.histories, exposure)
        # Smooth targets toward the previous book: rankings flip on noise
        # hour to hour, and every flip paid in full costs ~15 bps a side.
        if self.prev_targets:
            keys = set(raw_targets) | set(self.prev_targets)
            targets = {}
            for sym in keys:
                w = (TARGET_SMOOTHING * self.prev_targets.get(sym, 0.0)
                     + (1 - TARGET_SMOOTHING) * raw_targets.get(sym, 0.0))
                if w >= 0.02:
                    targets[sym] = min(MAX_WEIGHT, w)
        else:
            targets = raw_targets
        self.prev_targets = dict(targets)
        # Reconsider the book only on a slow cadence (the opening basket and
        # a drawdown breach excepted); hourly churn is pure fee drag here.
        if self.seq > 0 and self.seq % REBALANCE_EVERY != 0:
            dd_now = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
            if dd_now <= DD_HARD:
                return []

        orders = []
        # Sells first in the list (they fill at the same next open; proceeds
        # do not fund same-reply buys, so buys are sized against cash only).
        buys = []
        for sym in sorted(set(self.symbols) | set(targets)):
            if sym not in self.latest_close:
                continue
            current = self.position_value(sym) / self.equity
            target = targets.get(sym, 0.0)
            gap = target - current
            if abs(gap) < REBALANCE_BAND:
                continue
            if self.seq - self.last_trade_bar.get(sym, -99) < COOLDOWN_BARS:
                # Still allow a full exit of a name that dropped out of target.
                if not (target == 0.0 and current > 0.03):
                    continue
            value = int(abs(gap) * self.equity)
            if value < MIN_TRADE_FRAC * self.equity:
                continue
            if gap < 0:
                qty = min(self.positions.get(sym, 0), self.qty_for_value(sym, value))
                if qty > 0:
                    orders.append({"side": "sell", "client_id": self.next_id(),
                                   "symbol": sym, "qty": str(qty),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    self.last_trade_bar[sym] = self.seq
            else:
                buys.append((sym, value))
        cash_left = self.cash
        for sym, value in buys:
            spend = min(value, cash_left)
            if spend < MIN_TRADE_FRAC * self.equity:
                continue
            orders.append({"side": "buy", "client_id": self.next_id(), "symbol": sym,
                           "notional_quote_units": str(spend),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_left -= spend
            self.last_trade_bar[sym] = self.seq
        return orders[:16]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
