#!/usr/bin/env python3
"""Local replay of main.Bot over kit dev bars (not used by the grader).

Usage: python3 backtest.py <kit_dir> [window_bars]
Simulates next-open fills with 10 bps fee + 5 bps slippage, the 25% weight
cap, end-of-window flattening, and compares rolling windows against an
equal-weight buy-and-hold basket bought on the first bar.
"""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from main import Bot  # noqa: E402

CAPITAL = 10_000_000_000  # 10,000 USDC at 6 decimals
FEE = 0.0010
SLIP = 0.0005


def load(kit):
    manifest = json.load(open(os.path.join(kit, "dataset", "manifest.json")))
    meta = {s["symbol"]: s for s in manifest["symbols"]}
    bars = {}
    for sym, s in meta.items():
        path = os.path.join(kit, "dataset", s["file"])
        rows = [json.loads(l) for l in gzip.open(path, "rt")]
        scale = 10 ** s["price_scale"]
        bars[sym] = [{"t": r["t"], "o": int(r["o"]) / scale, "c": int(r["c"]) / scale,
                      "raw_c": int(r["c"])} for r in rows]
    return meta, bars


def run_window(meta, bars, start, length, strategy=True):
    symbols = sorted(meta)
    hello = {"symbols": [{"symbol": s, "mint": meta[s]["mint"],
                          "price_scale": meta[s]["price_scale"],
                          "qty_scale": meta[s]["qty_scale"]} for s in symbols],
             "capital": {"quote": "USDC", "quote_scale": 6,
                         "quote_units": str(CAPITAL)}}
    bot = Bot(hello) if strategy else None
    cash = float(CAPITAL)
    holdings = {s: 0.0 for s in symbols}  # quote value tracking via units below
    units = {s: 0.0 for s in symbols}
    pending = []
    trades = 0
    peak = float(CAPITAL)
    max_dd = 0.0
    for i in range(length):
        idx = start + i
        # Fill pending orders at this bar's open.
        for order in pending:
            sym = order["symbol"]
            price = bars[sym][idx]["o"]
            if order["side"] == "buy":
                spend = min(float(order["notional_quote_units"]), cash)
                # 25% weight cap against equity at fill (approx, pre-fill).
                equity_now = cash + sum(units[s] * bars[s][idx]["o"] * 1e6 for s in symbols)
                room = 0.25 * equity_now - units[sym] * price * 1e6
                spend = min(spend, max(0.0, room))
                if spend < 1_000_000:
                    continue
                got = spend * (1 - FEE) / (price * (1 + SLIP)) / 1e6
                units[sym] += got
                cash -= spend
                trades += 1
            else:
                m = meta[sym]
                want = int(order["qty"]) / 10 ** m["qty_scale"]
                sell = min(want, units[sym])
                if sell <= 0:
                    continue
                proceeds = sell * price * (1 - SLIP) * (1 - FEE) * 1e6
                if proceeds < 1_000_000 and sell < units[sym]:
                    continue
                units[sym] -= sell
                cash += proceeds
                trades += 1
        pending = []
        equity = cash + sum(units[s] * bars[s][idx]["c"] * 1e6 for s in symbols)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        if i == length - 1:
            break
        if strategy:
            batch = {"seq": i, "t": bars[symbols[0]][idx]["t"],
                     "bars": [{"symbol": s, "c": str(bars[s][idx]["raw_c"])}
                              for s in symbols],
                     "account": {"cash_quote_units": str(int(cash)),
                                 "equity_quote_units": str(int(equity)),
                                 "positions": [
                                     {"symbol": s,
                                      "qty": str(int(units[s] * 10 ** meta[s]["qty_scale"])),
                                      "cost_quote_units": "0"}
                                     for s in symbols if units[s] > 0]}}
            pending = bot.on_batch(batch)
        elif i == 0:
            per = int(CAPITAL * 0.99 / len(symbols))
            pending = [{"side": "buy", "symbol": s,
                        "notional_quote_units": str(per)} for s in symbols]
    # Flatten at final close.
    final = cash
    for s in symbols:
        if units[s] > 0:
            final += units[s] * bars[s][start + length - 1]["c"] * (1 - SLIP) * (1 - FEE) * 1e6
            trades += 1
    return final - CAPITAL, trades, max_dd


def main():
    kit = sys.argv[1]
    window = int(sys.argv[2]) if len(sys.argv) > 2 else 72
    meta, bars = load(kit)
    total = len(next(iter(bars.values())))
    print(f"dev bars={total} window={window}")
    wins = 0
    runs = 0
    for start in range(0, total - window + 1, 8):
        pnl, trades, dd = run_window(meta, bars, start, window, True)
        bh, bh_trades, bh_dd = run_window(meta, bars, start, window, False)
        wins += pnl > bh
        runs += 1
        print(f"start={start:3d} strat PnL={pnl/1e6:9.2f} trades={trades:3d} "
              f"maxDD={dd*100:5.2f}% | buy-hold PnL={bh/1e6:9.2f} "
              f"maxDD={bh_dd*100:5.2f}% | margin={(pnl-bh)/1e6:9.2f}")
    print(f"beat buy-and-hold in {wins}/{runs} windows")


if __name__ == "__main__":
    main()
