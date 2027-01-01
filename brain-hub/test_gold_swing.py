"""Run: python -m unittest test_gold_swing   (from brain-hub)"""
import random
import unittest

import gold_swing as g

T0 = 1_780_000_000


def bar(i, o, h, l, c):
    return {"t": T0 + 3600 * i, "o": o, "h": h, "l": l, "c": c}


def trend(n, start=2000.0, drift=0.6, noise=2.5, seed=1):
    rnd = random.Random(seed)
    out, px = [], start
    for i in range(n):
        o = px
        c = o + drift + rnd.uniform(-noise, noise)
        out.append(bar(i, o, max(o, c) + rnd.uniform(0, 1.5), min(o, c) - rnd.uniform(0, 1.5), c))
        px = c
    return out


class GoldSwing(unittest.TestCase):
    def test_swing_finds_confirmed_pivots_only(self):
        bars = [bar(i, 10, 11, 9, 10) for i in range(10)]
        bars[4] = bar(4, 10, 15, 9, 10)          # pivot high with 3 lower bars either side
        bars[8] = bar(8, 10, 11, 5, 10)          # too recent to be confirmed
        hi, lo = g.swings(bars)
        self.assertEqual(hi, 15)
        self.assertNotEqual(lo, 5)

    def test_runs_and_books_trades_with_consistent_money(self):
        t = g.backtest(trend(1500))
        self.assertGreater(len(t.trades), 5)
        self.assertAlmostEqual(t.equity - g.START_EQUITY, sum(x["pnl"] for x in t.trades), places=1)

    def test_risk_per_trade_is_capped(self):
        t = g.backtest(trend(1500, seed=4))
        worst = min(x["r"] for x in t.trades)
        self.assertGreater(worst, -1.6)           # a stop can slip past 1R, but never far

    def test_stop_wins_when_a_bar_touches_both(self):
        t = g.Test()
        t.pos = {"side": "L", "entry": 100.0, "stop": 99.0, "risk1": 1.0, "risk": 10.0, "qty": 10.0, "t": T0, "target": 102.0}
        t._manage(bar(1, 100, 103, 98, 100), 1.0)
        self.assertEqual(t.trades[0]["why"], "stop")
        self.assertLess(t.trades[0]["pnl"], 0)

    def test_break_even_then_trail_only_tighten(self):
        t = g.Test()
        t.pos = {"side": "L", "entry": 100.0, "stop": 99.0, "risk1": 1.0, "risk": 10.0, "qty": 10.0, "t": T0, "target": 110.0}
        t._manage(bar(1, 100, 101.2, 100.1, 101), 0.5)
        self.assertEqual(t.pos["stop"], 100.0)
        t._manage(bar(2, 101, 102.0, 101, 101.8), 0.5)
        self.assertEqual(t.pos["stop"], 101.5)
        t._manage(bar(3, 101.8, 101.9, 101.6, 101.7), 0.5)
        self.assertEqual(t.pos["stop"], 101.5)    # never loosened

    def test_daily_loss_stop_blocks_new_entries(self):
        t = g.Test()
        t._roll(T0)
        t.day_pnl = -g.START_EQUITY * g.DAY_LOSS_PCT / 100
        self.assertTrue(t.blocked())
        t.day_pnl, t.streak = 0, g.MAX_STREAK
        self.assertTrue(t.blocked())

    def test_summary_handles_no_trades(self):
        self.assertEqual(g.summary(g.Test())["trades"], 0)


if __name__ == "__main__":
    unittest.main()
