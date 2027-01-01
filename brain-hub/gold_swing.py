"""
Gold swing test (XAU/USD), PAPER ONLY: simulated fills, no broker, no real orders.
===================================================================================
Idea taken from bots sold as "swing pending-order" gold systems, rebuilt here with open rules and a log you can audit.

Rules (1-hour bars, long and short):
  setup     a confirmed swing high / swing low (SWING bars lower / higher on each side)
  entry     pending buy-stop just above the latest swing high and sell-stop just below the latest swing low;
            each order lives ORDER_BARS bars; when one fills the other is cancelled (OCO)
  filter    trade only in the direction of the 50-bar average (long above it, short below it)
  stop      beyond the opposite side of the entry candle range, at least 1 x ATR(14) away
  target    TARGET_R x the risk
  manage    stop to break-even at 1R, then a trail of 1 x ATR once the trade is 1.5R ahead
  size      RISK_PCT of paper equity per trade; one position at a time
Limits (fixed, not tunable by the test): daily loss stop DAY_LOSS_PCT of equity, MAX_STREAK losses in a row then done for the day.

Pessimistic simulation: a fill on a bar can only be managed from the NEXT bar; slippage and spread cost on every fill;
if a bar touches both the stop and the target the stop counts; gaps fill at the open. Swaps and requotes are not modelled.
Past results, including backtests, do not predict future ones. Use it to see whether the idea deserves a longer paper test.

Use:   python gold_swing.py backtest [bars.csv]      (no file: Twelve Data XAU/USD 1h bars, key in env TWELVEDATA_KEY)
       python gold_swing.py backtest bars.csv   with columns  t,o,h,l,c  (t = unix seconds)
Writes gold_swing_trades.jsonl and prints a summary.
"""
import csv
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

START_EQUITY = 20000.0
RISK_PCT = 0.5            # % of equity risked per trade
DAY_LOSS_PCT = 2.0
MAX_STREAK = 3
SWING = 3
ORDER_BARS = 6
TARGET_R = 2.0
TREND_BARS = 50
ATR_BARS = 14
SLIP = 0.25               # dollars per ounce on every fill (spread plus slippage)
TICK = 0.10               # distance of the pending order beyond the swing level
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "gold_swing_trades.jsonl")


def atr(bars, n=ATR_BARS):
    if len(bars) <= n:
        return None
    trs = [max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"])) for p, b in zip(bars[-n - 1:-1], bars[-n:])]
    return sum(trs) / n


def swings(bars):
    """Latest confirmed swing high and low (needs SWING bars after the pivot), or None."""
    hi = lo = None
    for i in range(len(bars) - SWING - 1, SWING - 1, -1):
        win = bars[i - SWING:i + SWING + 1]
        if hi is None and bars[i]["h"] == max(b["h"] for b in win):
            hi = bars[i]["h"]
        if lo is None and bars[i]["l"] == min(b["l"] for b in win):
            lo = bars[i]["l"]
        if hi is not None and lo is not None:
            break
    return hi, lo


def day_of(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


class Test:
    def __init__(self, equity=START_EQUITY):
        self.equity = equity
        self.peak = equity
        self.max_dd = 0.0
        self.orders = []      # pending: {side, level, stop, born}
        self.pos = None
        self.trades = []
        self.day = None
        self.day_pnl = 0.0
        self.streak = 0

    def _roll(self, t):
        d = day_of(t)
        if d != self.day:
            self.day, self.day_pnl, self.streak = d, 0.0, 0

    def blocked(self):
        return self.day_pnl <= -self.equity * DAY_LOSS_PCT / 100 or self.streak >= MAX_STREAK

    def _close(self, bar, px, why):
        p = self.pos
        gross = (px - p["entry"]) * p["qty"] * (1 if p["side"] == "L" else -1)
        r = gross / p["risk"] if p["risk"] else 0.0
        self.equity += gross
        self.day_pnl += gross
        self.streak = self.streak + 1 if gross < 0 else 0
        self.peak = max(self.peak, self.equity)
        self.max_dd = max(self.max_dd, self.peak - self.equity)
        self.trades.append({"opened": p["t"], "closed": bar["t"], "side": p["side"], "entry": round(p["entry"], 2), "exit": round(px, 2),
                            "qty": round(p["qty"], 3), "pnl": round(gross, 2), "r": round(r, 2), "why": why})
        self.pos = None

    def _manage(self, bar, a):
        p = self.pos
        long_ = p["side"] == "L"
        hit_stop = bar["l"] <= p["stop"] if long_ else bar["h"] >= p["stop"]
        hit_tgt = bar["h"] >= p["target"] if long_ else bar["l"] <= p["target"]
        if hit_stop:    # the stop wins when a bar touches both
            gap = min(bar["o"], p["stop"]) if long_ else max(bar["o"], p["stop"])
            return self._close(bar, gap - SLIP if long_ else gap + SLIP, "stop" if p["stop"] != p["entry"] else "break-even")
        if hit_tgt:
            return self._close(bar, p["target"] - SLIP if long_ else p["target"] + SLIP, "target")
        moved = (bar["h"] - p["entry"]) if long_ else (p["entry"] - bar["l"])
        if moved >= p["risk1"] and (p["stop"] < p["entry"] if long_ else p["stop"] > p["entry"]):
            p["stop"] = p["entry"]
        if a and moved >= 1.5 * p["risk1"]:
            trail = bar["h"] - a if long_ else bar["l"] + a
            p["stop"] = max(p["stop"], trail) if long_ else min(p["stop"], trail)

    def step(self, hist):
        """hist = completed bars so far; the last one is the bar that just closed."""
        bar = hist[-1]
        self._roll(bar["t"])
        a = atr(hist)
        if self.pos and not self.pos.pop("fresh", False):
            self._manage(bar, a)
        self.orders = [o for o in self.orders if bar["t"] - o["born"] < ORDER_BARS * 3600]
        if not self.pos and self.orders:
            for o in list(self.orders):
                long_ = o["side"] == "L"
                if (bar["h"] >= o["level"]) if long_ else (bar["l"] <= o["level"]):
                    px = (max(o["level"], bar["o"]) + SLIP) if long_ else (min(o["level"], bar["o"]) - SLIP)
                    risk1 = abs(px - o["stop"])
                    if risk1 <= 0 or self.blocked():
                        continue
                    qty = self.equity * RISK_PCT / 100 / risk1
                    self.pos = {"side": o["side"], "entry": px, "stop": o["stop"], "risk1": risk1, "risk": risk1 * qty, "qty": qty, "t": bar["t"],
                                "target": px + TARGET_R * risk1 if long_ else px - TARGET_R * risk1, "fresh": True}
                    self.orders = []
                    break
        if self.pos or self.blocked() or a is None or len(hist) < max(TREND_BARS, 2 * SWING + 2):
            return
        hi, lo = swings(hist)
        avg = sum(b["c"] for b in hist[-TREND_BARS:]) / TREND_BARS
        self.orders = []
        if hi is not None and bar["c"] > avg:
            lvl = hi + TICK
            if lvl > bar["h"]:
                self.orders.append({"side": "L", "level": lvl, "stop": lvl - max(a, lvl - min(b["l"] for b in hist[-SWING - 1:])), "born": bar["t"]})
        if lo is not None and bar["c"] < avg:
            lvl = lo - TICK
            if lvl < bar["l"]:
                self.orders.append({"side": "S", "level": lvl, "stop": lvl + max(a, max(b["h"] for b in hist[-SWING - 1:]) - lvl), "born": bar["t"]})


def backtest(bars):
    t = Test()
    for i in range(len(bars)):
        t.step(bars[:i + 1][-200:])
    return t


def summary(t):
    n = len(t.trades)
    wins = [x for x in t.trades if x["pnl"] > 0]
    gp = sum(x["pnl"] for x in wins)
    gl = -sum(x["pnl"] for x in t.trades if x["pnl"] < 0)
    return {"trades": n, "win_rate_pct": round(100 * len(wins) / n, 1) if n else 0.0, "avg_r": round(sum(x["r"] for x in t.trades) / n, 2) if n else 0.0,
            "profit_factor": round(gp / gl, 2) if gl else None, "net": round(t.equity - START_EQUITY, 2), "max_drawdown": round(t.max_dd, 2),
            "start_equity": START_EQUITY, "end_equity": round(t.equity, 2)}


def load_csv(path):
    with open(path, newline="") as f:
        return [{"t": int(float(r["t"])), "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]), "c": float(r["c"])} for r in csv.DictReader(f)]


def fetch_twelve(key, n=5000):
    q = urllib.parse.urlencode({"symbol": "XAU/USD", "interval": "1h", "outputsize": n, "order": "ASC", "timezone": "UTC", "apikey": key})
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=30) as r:
        j = json.load(r)
    if "values" not in j:
        raise RuntimeError(j.get("message", "no data"))
    return [{"t": int(datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()),
             "o": float(v["open"]), "h": float(v["high"]), "l": float(v["low"]), "c": float(v["close"])} for v in j["values"]]


def main(argv):
    if len(argv) < 2 or argv[1] != "backtest":
        print(__doc__)
        return 1
    if len(argv) > 2:
        bars = load_csv(argv[2])
    else:
        key = os.environ.get("TWELVEDATA_KEY", "")
        if not key:
            print("Set TWELVEDATA_KEY or pass a CSV file (t,o,h,l,c).")
            return 1
        bars = fetch_twelve(key)
    t = backtest(bars)
    with open(OUT, "w", encoding="utf-8") as f:
        for x in t.trades:
            f.write(json.dumps(x) + "\n")
    print(json.dumps(summary(t), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
