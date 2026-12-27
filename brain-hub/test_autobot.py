"""Run: python -m unittest test_autobot   (from brain-hub)"""
import json
import os
import random
import tempfile
import unittest
from datetime import datetime

import autobot as ab

TZ = ab.et_zone()
DAY = "2026-12-28"
T0 = int(datetime(2026, 12, 28, 9, 30, tzinfo=TZ).timestamp())


def bar(i, o, h, l, c, v=10000):
    return {"t": T0 + 60 * i, "o": o, "h": h, "l": l, "c": c, "v": v}


def breakout(base=5.0, n=12):
    """Quiet bars, then a high-volume new high on the last one."""
    out = [bar(i, base, base + .03, base - .03, base) for i in range(n - 1)]
    return out + [bar(n - 1, base, base + .11, base - .02, base + .10, 60000)]


def scan(at, *syms, score=4, session="REG", **kw):
    row = {"score": score, "rvol": 8.0, "float_m": 10.0, "chg": 20.0, "news": {"title": "x"}, "pillars": {"price": True, "change": True}}
    row.update(kw)
    return {"at": datetime.fromtimestamp(at, TZ).isoformat(), "session": session, "error": None, "rows": [dict(row, ticker=s) for s in syms]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.e = self.engine()

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, **rules):
        e = ab.Engine(self.tmp.name, ab.load_rules(rules), TZ)
        e.roll_day(DAY)
        return e

    def run_sym(self, after, e=None, sym="AAA", base=5.0, seen=T0 - 60, **kw):
        e = e or self.e
        e.see(scan(seen, sym, **kw), seen + 1)
        bars = breakout(base)
        n = len(bars)
        bars += [bar(n + k, *x) for k, x in enumerate(after)]
        e.step({sym: bars})
        return e


class Trades(Base):
    def test_target(self):
        st = self.run_sym([(5.10, 5.12, 5.09, 5.11), (5.11, 6.0, 5.10, 5.9)]).st
        c = st["closed"][0]
        self.assertEqual(c["reason"], "target")
        self.assertGreater(c["net"], 0)
        self.assertAlmostEqual(st["cash"], ab.START_CASH + c["net"], places=1)

    def test_limits_hold(self):
        p = self.run_sym([(5.10, 5.12, 5.09, 5.11)]).st["open"][0]
        self.assertLessEqual((p["entry"] - p["stop"]) * p["qty"], ab.MAX_RISK + .01)
        self.assertLessEqual(p["entry"] * p["qty"], ab.MAX_POSITION + .01)
        self.assertGreater(p["entry"], 5.10)  # slippage was charged

    def test_stop_wins_when_bar_touches_both(self):
        c = self.run_sym([(5.10, 5.12, 5.09, 5.11), (5.11, 9.0, 4.0, 5.0)]).st["closed"][0]
        self.assertEqual(c["reason"], "stop")
        self.assertLess(c["exit"], c["stop"])

    def test_gap_through_stop_fills_at_the_open(self):
        c = self.run_sym([(5.10, 5.12, 5.09, 5.11), (4.0, 4.1, 3.9, 4.0)]).st["closed"][0]
        self.assertLess(c["exit"], 4.0)

    def test_no_target_credit_on_the_entry_bar(self):
        self.assertEqual(len(self.run_sym([(5.10, 9.0, 5.09, 5.11)]).st["open"]), 1)

    def test_price_running_away_is_not_chased(self):
        st = self.run_sym([(5.5, 5.6, 5.4, 5.5)]).st
        self.assertEqual((len(st["open"]), len(st["closed"])), (0, 0))

    def test_halt_after_signal_cancels(self):
        self.e.see(scan(T0 - 60, "AAA"), T0)
        self.e.step({"AAA": breakout() + [bar(30, 5.10, 5.12, 5.09, 5.11)]})
        self.assertEqual(self.e.st["open"], [])

    def test_flat_by_the_close(self):
        e = self.run_sym([(5.10, 5.12, 5.09, 5.11)])
        e.step({"AAA": breakout() + [bar(12, 5.10, 5.12, 5.09, 5.11), bar(380, 5.1, 5.12, 5.09, 5.1)]})
        self.assertEqual(e.st["closed"][0]["reason"], "end of day")

    def test_position_never_carries_to_the_next_day(self):
        e = self.run_sym([(5.10, 5.12, 5.09, 5.11)])
        e.roll_day("2026-12-29")
        self.assertEqual((e.st["open"], e.st["closed"][0]["reason"]), ([], "data ended"))


class NoPeeking(Base):
    def test_signal_before_the_scanner_saw_it_is_ignored(self):
        st = self.run_sym([(5.10, 5.12, 5.09, 5.11)], seen=T0 + 60 * 20).st
        self.assertEqual((st["open"], st["orders"]), ([], []))

    def test_later_scanner_score_is_not_used(self):
        self.e.see(scan(T0 - 60, "AAA", score=2), T0)
        self.e.see(scan(T0 + 60 * 30, "AAA", score=5), T0 + 60 * 30)
        self.e.step({"AAA": breakout() + [bar(12, 5.10, 5.12, 5.09, 5.11)]})
        self.assertTrue(all(p["shadow"] for p in self.e.st["open"]))

    def test_one_by_one_matches_all_at_once(self):
        """Feeding bars live must give the same trades as feeding the day in one go."""
        rnd, days = random.Random(4), {}
        for s in ("AAA", "BBB", "CCC", "DDD"):
            px, bars = rnd.uniform(3, 15), []
            for i in range(390):
                o, c = px, px * (1 + rnd.gauss(.0004, .008))
                bars.append(bar(i, o, max(o, c) * 1.003, min(o, c) * .997, c, int(rnd.lognormvariate(10, .8))))
                px = c
            days[s] = bars
        res = []
        for chunk in (390, 1, 7):
            with tempfile.TemporaryDirectory() as d:
                e = ab.Engine(d, ab.load_rules(), TZ)
                e.roll_day(DAY)
                e.see(scan(T0 - 60, *days), T0)
                for n in range(chunk, 390 + chunk, chunk):
                    e.step({s: b[:n] for s, b in days.items()})
                res.append((e.st["closed"], e.st["shadow"], round(e.st["cash"], 4)))
        self.assertTrue(res[0][0])
        self.assertEqual(res[0], res[1])
        self.assertEqual(res[0], res[2])


class Limits(Base):
    def lose(self, n):
        for i in range(n):
            self.run_sym([(5.10, 5.12, 5.09, 5.11), (4.9, 4.95, 4.8, 4.9)], sym=f"L{i}")

    def test_three_losses_stop_the_day_and_become_shadow(self):
        self.lose(4)
        self.assertEqual(len(self.e.st["closed"]), 3)
        self.assertEqual(self.e.st["shadow"][0]["skipped"], "3 losses in a row")

    def test_max_open(self):
        for i in range(5):
            self.run_sym([(5.10, 5.12, 5.09, 5.11)], sym=f"S{i}")
        self.assertEqual(sum(not p["shadow"] for p in self.e.st["open"]), ab.MAX_OPEN)

    def test_same_bar_signals_cannot_break_max_open(self):
        syms = [f"S{i}" for i in range(6)]
        self.e.see(scan(T0 - 60, *syms), T0)
        self.e.step({s: breakout() + [bar(12, 5.10, 5.12, 5.09, 5.11)] for s in syms})
        self.assertEqual(sum(not p["shadow"] for p in self.e.st["open"]), ab.MAX_OPEN)

    def test_shadow_never_touches_money(self):
        st = self.run_sym([(5.10, 5.12, 5.09, 5.11), (4.9, 4.95, 4.8, 4.9)], score=3).st
        self.assertEqual((st["cash"], st["closed"], len(st["shadow"]), st["day"]["realized"]), (ab.START_CASH, [], 1, 0.0))

    def test_settings_cannot_loosen_hard_limits(self):
        r = ab.load_rules({"MAX_RISK": 9999, "min_score": -5, "target_r": "nan", "max_stop_pct": 900})
        self.assertEqual((set(r), r["min_score"], r["target_r"], r["max_stop_pct"]), (set(ab.RULES), 2, 2.0, 15.0))


class Files(Base):
    def test_restart_keeps_the_open_trade(self):
        e = self.run_sym([(5.10, 5.12, 5.09, 5.11)])
        e.save()
        e2 = self.engine()
        e2.step({"AAA": breakout() + [bar(12, 5.10, 5.12, 5.09, 5.11), bar(13, 5.11, 6, 5.1, 5.9)]})
        self.assertEqual((len(e2.st["closed"]), e2.st["open"]), (1, []))

    def test_damaged_history_is_not_overwritten(self):
        with open(self.e.path, "w") as f:
            f.write("{broken")
        with self.assertRaises(RuntimeError):
            self.engine()

    def test_nan_from_yahoo_and_summary(self):
        e = self.run_sym([(5.10, 5.12, 5.09, 5.11), (5.11, 6.0, 5.10, 5.9)], rvol=float("nan"))
        e.save()
        s = ab.summary(self.tmp.name)
        json.dumps(s, allow_nan=False)
        self.assertEqual(s["test"]["trades"], 1)
        with open(e.journal_path) as f:
            self.assertEqual([json.loads(x)["event"] for x in f], ["watch", "signal", "enter", "exit"])


class Review(unittest.TestCase):
    def rows(self, n, fn):
        base = {"version": "v", "score": 4, "rvol": 8, "news": True, "minute": 600, "stop_pct": 3, "skipped": ""}
        return [dict(base, opened=i, **fn(i)) for i in range(n)]

    def test_needs_enough_trades(self):
        self.assertIsNone(ab.review(self.rows(59, lambda i: {"r": 1}), [], ab.load_rules(), "v")["suggestion"])

    def test_finds_a_steady_leak(self):
        # Trades after 10:30 lose in both halves.
        c = [dict(x, minute=660 if i % 2 else 600, r=-.8 if i % 2 else .6) for i, x in enumerate(self.rows(100, lambda i: {"r": 0}))]
        s = ab.review(c, [], ab.load_rules(), "v")["suggestion"]
        self.assertEqual((s["rule"], s["to"]), ("entry_end", 630))

    def test_ignores_a_pattern_in_one_half_only(self):
        c = [dict(x, minute=660 if i % 2 else 600, r=(-.8 if i < 50 else .7) if i % 2 else .6) for i, x in enumerate(self.rows(100, lambda i: {"r": 0}))]
        self.assertIsNone(ab.review(c, [], ab.load_rules(), "v")["suggestion"])


if __name__ == "__main__":
    unittest.main()
