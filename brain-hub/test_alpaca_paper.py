"""Run: python -m unittest test_alpaca_paper   (from brain-hub). Uses a fake Alpaca, never the real one."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import alpaca_paper as ap
import autobot as ab
from test_autobot import DAY, T0, TZ, bar, breakout, scan

SIG = T0 + 60 * 11          # start of the signal bar
CLOSE = T0 + 390 * 60


class Fake:
    """A small paper broker. Prices move only when the test says so."""
    def __init__(self):
        self.orders, self.fail_after_send, self.down, self.refuse = {}, False, False, None
        self.articles, self.snaps, self.pos, self.sent = [], {}, 0, []

    def _up(self):
        if self.down:
            raise ConnectionError("down")

    def submit(self, b):
        self._up()
        self.sent.append(b)
        if self.refuse:
            raise ap.Refused(403, self.refuse)
        cid = b["client_order_id"]
        assert cid not in self.orders, "duplicate order"
        o = {"id": "id-" + cid, "status": "new", "qty": b["qty"], "filled_qty": "0", "filled_avg_price": None, "type": b["type"], "side": b["side"], "legs": None}
        if b.get("order_class") == "bracket":
            o["legs"] = [{"id": "tp-" + cid, "type": "limit", "status": "held", "filled_qty": "0", "filled_avg_price": None},
                         {"id": "sl-" + cid, "type": "stop", "status": "held", "filled_qty": "0", "filled_avg_price": None}]
        self.orders[cid] = o
        if self.fail_after_send:
            self.fail_after_send = False
            raise ConnectionError("reply lost")

    def by_client_id(self, cid):
        self._up()
        return json.loads(json.dumps(self.orders.get(cid)))

    def cancel(self, oid):
        for o in self.orders.values():
            for x in [o] + (o["legs"] or []):
                if x["id"] == oid and x["status"] not in ap.DONE:
                    x["status"] = "canceled"
                    if x is o or x in (o["legs"] or []):
                        for leg in o["legs"] or []:
                            if leg["status"] not in ap.DONE:
                                leg["status"] = "canceled"

    def fill(self, o, px, qty=None):
        full = int(o.get("qty") or 0)
        q = full if qty is None else qty
        o.update(filled_qty=str(q), filled_avg_price=str(px), status="filled" if q == full else "partially_filled")
        self.pos += q if o["side"] == "buy" else -q
        if o["status"] == "filled" and o["legs"]:
            o["legs"][0]["status"] = "new"

    def fill_leg(self, o, i, px):
        o["legs"][i].update(status="filled", filled_qty=o["filled_qty"], filled_avg_price=str(px))
        o["legs"][1 - i]["status"] = "canceled"
        self.pos -= int(o["filled_qty"])

    def held(self, sym):
        return self.pos

    def news(self, since):
        return self.articles

    def snapshots(self, syms):
        return {s: self.snaps[s] for s in syms if s in self.snaps}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b, self.t = Fake(), SIG + 65
        self.e = self.engine()

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self):
        e = ap.LiveEngine(self.tmp.name, ab.load_rules(), TZ, self.b, clock=lambda: self.t)
        e.roll_day(DAY)
        e.is_open = e.allow = True
        e.closing_at = CLOSE
        return e

    def signal(self, sym="AAA"):
        self.e.see(scan(T0 - 60, sym), T0)
        self.e.step({sym: breakout()})
        return self.b.orders.get(f"ab-{DAY}-{sym}-{SIG}")

    def later(self, s):
        self.t += s
        self.e.sync()

    def entry(self, px=5.11):
        o = self.signal()
        self.b.fill(o, px)
        self.later(10)
        return o


class Live(Base):
    def test_order_has_stop_target_and_limits(self):
        self.signal()
        b = self.b.sent[0]
        limit, stop, qty = float(b["limit_price"]), float(b["stop_loss"]["stop_price"]), int(b["qty"])
        self.assertEqual((b["order_class"], b["type"], b["side"]), ("bracket", "limit", "buy"))
        self.assertLessEqual((limit - stop) * qty, ab.MAX_RISK + .01)
        self.assertLessEqual(limit * qty, ab.MAX_POSITION + .01)
        self.assertGreater(float(b["take_profit"]["limit_price"]), limit)

    def test_target_and_stop_exits_use_real_fill_prices(self):
        for leg, px, why in ((0, 5.6, "target"), (1, 4.9, "stop")):
            self.tearDown()
            self.setUp()
            o = self.entry()
            self.b.fill_leg(o, leg, px)
            self.later(10)
            c = self.e.st["closed"][0]
            self.assertEqual((c["entry"], c["exit"], c["reason"], self.b.pos), (5.11, px, why, 0))
            self.assertAlmostEqual(self.e.st["cash"], ab.START_CASH + c["net"], places=1)

    def test_unfilled_buy_is_cancelled(self):
        o = self.signal()
        self.later(ap.ENTRY_WAIT + 5)
        self.later(10)
        self.assertEqual((o["status"], self.e.st["live_orders"], self.e.st["open"]), ("canceled", [], []))

    def test_part_filled_buy_is_sold_at_once(self):
        o = self.signal()
        self.b.fill(o, 5.11, 40)
        self.later(ap.PART_WAIT + 5)    # asks to cancel
        self.later(10)                  # sees 40 shares with no protection, sells them
        sell = self.b.sent[-1]
        self.assertEqual((sell["side"], sell["type"], sell["qty"]), ("sell", "market", "40"))
        self.later(10)
        self.assertEqual(len(self.b.sent), 2)  # not sold twice while the first sale is working
        self.b.fill(self.b.orders[sell["client_order_id"]], 5.05)
        self.later(10)
        self.assertEqual((self.e.st["closed"][0]["reason"], self.b.pos), ("part fill", 0))

    def test_missing_stop_is_noticed(self):
        o = self.entry()
        for leg in o["legs"]:
            leg["status"] = "canceled"
        self.later(10)
        self.assertEqual((self.b.sent[-1]["side"], self.e.st["open"][0]["exits"][0]["why"]), ("sell", "stop missing"))

    def test_flat_before_the_close(self):
        o = self.entry()
        self.t = CLOSE - ap.FLAT_BEFORE + 1
        self.e.sync()                    # cancels the stop and target
        self.assertEqual(o["legs"][1]["status"], "canceled")
        self.later(10)                   # then sells
        self.b.fill(self.b.orders[self.b.sent[-1]["client_order_id"]], 5.2)
        self.later(10)
        self.assertEqual((self.e.st["closed"][0]["reason"], self.b.pos), ("end of day", 0))

    def test_stop_filling_during_the_cancel_does_not_oversell(self):
        o = self.entry()
        self.t = CLOSE - ap.FLAT_BEFORE + 1
        self.b.cancel = lambda oid: self.b.fill_leg(o, 1, 4.9) if o["legs"][1]["status"] == "held" else None
        self.e.sync()
        self.later(10)
        self.assertEqual((self.b.pos, len(self.b.sent), self.e.st["closed"][0]["reason"]), (0, 1, "stop"))

    def test_lost_reply_does_not_send_twice(self):
        self.b.fail_after_send = True
        o = self.signal()
        self.b.fill(o, 5.11)
        self.later(10)
        self.assertEqual((len(self.b.sent), len(self.e.st["open"])), (1, 1))

    def test_crash_after_sending_recovers_the_trade(self):
        o = self.signal()
        self.b.fill(o, 5.11)
        self.e = self.engine()           # restarted from the saved file
        self.later(10)
        self.assertEqual((len(self.b.sent), self.e.st["open"][0]["entry"]), (1, 5.11))

    def test_order_that_never_arrived_is_dropped(self):
        self.b.down = True
        self.signal()
        self.b.down = False
        self.later(70)
        self.assertEqual((self.e.st["live_orders"], self.e.st["open"]), ([], []))

    def test_refused_order(self):
        self.b.refuse = "asset not tradable"
        self.signal()
        self.assertEqual((self.e.st["live_orders"], self.e.st["open"]), ([], []))

    def test_late_signal_is_only_followed_without_money(self):
        self.t = SIG + 60 + ap.FRESH + 5
        self.signal()
        self.assertEqual((self.b.sent, self.e.st["orders"][0]["skipped"]), ([], "late data"))

    def test_waiting_orders_count_towards_the_limits(self):
        syms = [f"S{c}" for c in "ABCDEF"]
        self.e.see(scan(T0 - 60, *syms), T0)
        self.e.step({s: breakout() for s in syms})
        self.assertEqual(len(self.b.sent), ab.MAX_OPEN)

    def test_new_day_does_not_forget_a_broker_trade(self):
        self.entry()
        self.e.roll_day("2026-12-29")
        self.assertEqual(len(self.e.st["open"]), 1)
        self.t += 86400
        self.e.closing_at += 86400
        self.e.sync()
        self.later(10)
        self.assertEqual(self.b.sent[-1]["side"], "sell")

    def test_position_closed_by_hand(self):
        o = self.entry()
        for leg in o["legs"]:
            leg["status"] = "canceled"
        self.b.pos, self.b.refuse = 0, "insufficient qty"
        self.later(10)
        self.assertEqual(self.e.st["closed"][0]["reason"], "closed outside the bot")


class NewsAndPrices(Base):
    def test_headline_counts_only_from_when_it_was_seen(self):
        self.e.see(scan(T0 - 60, "AAA", score=3, news=None), T0)
        self.b.articles = [{"symbols": ["AAA"], "headline": "Big contract", "created_at": "x"}]
        self.t = T0 + 300
        self.e.check_news()
        self.assertEqual((self.e.row_at("AAA", T0)["score"], self.e.row_at("AAA", T0 + 300)["score"]), (3, 4))

    def test_news_can_find_a_mover_and_ignores_roundups(self):
        snap = {"latestTrade": {"p": 6.0}, "dailyBar": {"v": 900}, "prevDailyBar": {"c": 5.0, "v": 100}}
        self.b.snaps = {"NEW": snap, "LST": snap}
        self.b.articles = [{"symbols": ["NEW"], "headline": "FDA"}, {"symbols": ["LST", "A", "B", "C"], "headline": "Movers"}]
        self.e.check_news()
        self.assertEqual((list(self.e.st["watch"]), self.e.st["watch"]["NEW"]["seen"][0][1]["score"]), (["NEW"], 4))

    def test_merge_scales_live_volume(self):
        full = [bar(i, 5, 5, 5, 5, 1000) for i in range(10)]
        live = [bar(i, 5, 5, 5, 5, 100) for i in range(12)]
        m = ap.merge(full, live)
        self.assertEqual((len(m), m[-1]["v"], m[0]["v"]), (12, 1000, 1000))


class Wire(unittest.TestCase):
    """The real client against a local web server."""
    def setUp(self):
        test = self
        test.seen, test.reply = [], (200, {})

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                test.seen.append((self.command, self.path, self.headers.get("APCA-API-KEY-ID"), self.rfile.read(n)))
                code, body = test.reply(self.path) if callable(test.reply) else test.reply
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", "http://127.0.0.1:9/steal")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
            do_GET = do_POST = do_DELETE = _do
            log_message = lambda *a: None
        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.old = ap.TRADE, ap.DATA
        ap.TRADE = ap.DATA = f"http://127.0.0.1:{self.srv.server_port}"
        self.a = ap.Alpaca(("PKTEST", "secret"))

    def tearDown(self):
        ap.TRADE, ap.DATA = self.old
        self.srv.shutdown()
        self.srv.server_close()

    def test_paper_address_is_fixed(self):
        self.assertEqual(self.old[0], "https://paper-api.alpaca.markets")

    def test_bars_follow_pages(self):
        b = {"t": "2026-12-28T14:30:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 5}
        self.reply = lambda p: (200, {"bars": {"AAA": [b]}, "next_page_token": None if "page_token" in p else "n"})
        out = self.a.bars(["AAA"], T0, T0 + 60, "iex")
        self.assertEqual((len(out["AAA"]), out["AAA"][0]["t"]), (2, T0))

    def test_errors(self):
        self.reply = (404, {"message": "order not found"})
        self.assertIsNone(self.a.by_client_id("x"))
        self.assertEqual(self.a.held("AAA"), 0.0)
        self.reply = (403, {"message": "no"})
        with self.assertRaises(ap.Refused):
            self.a.account()
        for code in (429, 503):
            self.reply = (code, {})
            with self.assertRaises(ConnectionError):
                self.a.account()

    def test_redirect_never_carries_keys_away(self):
        self.reply = (302, {})
        with self.assertRaises(ap.Refused):
            self.a.account()
        self.assertEqual(len(self.seen), 1)


if __name__ == "__main__":
    unittest.main()
