"""
Alpaca PAPER connection for autobot.py (standard library only)
==============================================================
Live news, live prices and simulated orders from an Alpaca paper-only account.

Paper only by design: the order address below is fixed to Alpaca's paper server, there is no
setting for the live one, and redirects are refused so keys cannot be sent anywhere else.

Prices: live 1-minute bars come from one exchange (IEX, a few percent of trading). Older bars come
from the full market when the account allows it, otherwise from Yahoo. IEX volume is scaled up
using the minutes both have.

Orders: a limit buy with a stop and a target attached (a bracket). Alpaca only activates those once
the buy is completely filled, so a part-filled buy is cancelled and sold at once.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import autobot as ab

TRADE = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
KEY_FILE = "alpaca.env"

FRESH = 90            # a signal older than this is not traded
ENTRY_WAIT = 90       # cancel a buy that has not filled by then
PART_WAIT = 20        # or this long if only part of it filled
FLAT_BEFORE = 600     # sell everything this long before the market closes
DEFAULT_SCALE = 20.0  # full-market volume per IEX share, until it can be measured
NEWS_KEEP = 24 * 3600
DONE = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced", "suspended"}


class Refused(Exception):
    """Alpaca answered and said no (a 4xx reply). Retrying the same request will not help."""
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def load_keys():
    """(key id, secret) from the NAS secrets folder or the environment, or None."""
    vals = {k: os.environ.get(k, "") for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")}
    folder = os.environ.get("HUB_SECRETS_DIR")
    if folder:
        try:
            with open(os.path.join(folder, KEY_FILE), encoding="utf-8") as f:
                for line in f:
                    k, _, v = line.strip().partition("=")
                    if k in vals:
                        vals[k] = v.strip()
        except OSError:
            pass
    return (vals["ALPACA_KEY_ID"], vals["ALPACA_SECRET_KEY"]) if all(vals.values()) else None


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(s):
    return datetime.fromisoformat(str(s)[:19] + "+00:00").timestamp() if str(s).endswith("Z") else datetime.fromisoformat(s).timestamp()


class Alpaca:
    def __init__(self, keys):
        self.headers = {"APCA-API-KEY-ID": keys[0], "APCA-API-SECRET-KEY": keys[1], "Accept": "application/json"}
        self.opener = urllib.request.build_opener(_NoRedirect)

    def call(self, method, base, path, query=None, body=None):
        url = base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, method=method, headers=dict(self.headers),
                                     data=json.dumps(body).encode() if body is not None else None)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=12) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                raise ConnectionError(f"Alpaca busy ({e.code})") from None
            try:
                msg = json.loads(e.read() or b"{}").get("message", "")
            except Exception:
                msg = ""
            raise Refused(e.code, str(msg)[:160] or "refused") from None
        except (urllib.error.URLError, OSError) as e:
            raise ConnectionError(f"Alpaca not reachable ({type(e).__name__})") from None
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise ConnectionError("Alpaca sent an unreadable reply") from None

    # orders (paper server only)
    def account(self):
        return self.call("GET", TRADE, "/v2/account")

    def clock(self):
        return self.call("GET", TRADE, "/v2/clock")

    def submit(self, body):
        return self.call("POST", TRADE, "/v2/orders", body=body)

    def by_client_id(self, cid):
        """The order with its attached stop and target, or None if Alpaca never received it."""
        try:
            o = self.call("GET", TRADE, "/v2/orders:by_client_order_id", {"client_order_id": cid})
        except Refused as e:
            if e.code == 404:
                return None
            raise
        return self.call("GET", TRADE, "/v2/orders/" + urllib.parse.quote(o["id"]), {"nested": "true"})

    def cancel(self, oid):
        try:
            self.call("DELETE", TRADE, "/v2/orders/" + urllib.parse.quote(oid))
        except Refused:
            pass  # already filled or cancelled; the next check shows which

    def held(self, sym):
        try:
            return float(self.call("GET", TRADE, "/v2/positions/" + urllib.parse.quote(sym)).get("qty") or 0)
        except Refused as e:
            if e.code == 404:
                return 0.0
            raise

    # data
    def bars(self, syms, start, end, feed):
        out, token = {}, None
        for _ in range(12):
            q = {"symbols": ",".join(syms), "timeframe": "1Min", "start": iso(start), "end": iso(end), "feed": feed, "limit": 10000}
            if token:
                q["page_token"] = token
            r = self.call("GET", DATA, "/v2/stocks/bars", q)
            for sym, rows in (r.get("bars") or {}).items():
                out.setdefault(sym, []).extend({"t": int(stamp(b["t"])), "o": float(b["o"]), "h": float(b["h"]),
                                                "l": float(b["l"]), "c": float(b["c"]), "v": float(b["v"])} for b in rows)
            token = r.get("next_page_token")
            if not token:
                break
        return out

    def news(self, since):
        return self.call("GET", DATA, "/v1beta1/news", {"start": iso(since), "sort": "desc", "limit": 50}).get("news") or []

    def snapshots(self, syms):
        r = self.call("GET", DATA, "/v2/stocks/snapshots", {"symbols": ",".join(syms), "feed": "iex"})
        return r.get("snapshots", r) if isinstance(r, dict) else {}


def merge(full, live):
    """Full-market bars, then scaled live bars for the minutes the full feed does not have yet."""
    by_t = {b["t"]: b["v"] for b in full}
    both = [(by_t[b["t"]], b["v"]) for b in live if b["t"] in by_t and b["v"] > 0]
    scale = min(100.0, max(1.0, sum(a for a, _ in both) / sum(b for _, b in both))) if len(both) >= 5 else DEFAULT_SCALE
    last = full[-1]["t"] if full else 0
    return full + [dict(b, v=b["v"] * scale) for b in live if b["t"] > last]


class LiveEngine(ab.Engine):
    """Same decisions and limits as the simulated bot, but orders go to the Alpaca paper account."""

    def __init__(self, folder, rules, tz, broker, clock=time.time):
        super().__init__(folder, rules, tz, tag="-alpaca")
        self.broker, self.now = broker, clock
        self.st.setdefault("live_orders", [])
        self.st.setdefault("news", {})
        self.allow, self.is_open, self.closing_at = False, False, None
        self.full, self.full_at, self.sip, self.snap_at, self.clock_at = {}, 0, True, 0, 0

    # ---- decisions ----
    def block(self, sym, plan, qty):
        waiting = [{"entry": o["limit"], "stop": o["stop"], "qty": o["qty"], "shadow": False} for o in self.st["live_orders"]]
        return ab.risk_block(dict(self.st, open=self.st["open"] + waiting,
                                  cash=self.st["cash"] - sum(w["entry"] * w["qty"] for w in waiting)), sym, plan, qty)

    def place(self, o):
        t = o["plan"]["signal_t"]
        late = self.now() - (t + 60) > FRESH
        limit, stop = round(o["limit"], 2), int(o["stop"] * 100) / 100
        qty = min(o["qty"], ab.size(limit, stop, o["plan"]["bar_volume"]))
        if late or not self.allow or qty < 1:
            return self.skip(t, o["sym"], "late data" if late else "market closed" if not self.allow else "too thin to size",
                             o["plan"], o["scanner"], o["qty"])
        o.update(limit=limit, stop=stop, qty=qty, target=round(limit + self.rules["target_r"] * (limit - stop), 2),
                 cid=f"ab-{self.st['day']['date']}-{o['sym']}-{t}", sent=self.now())
        # Saved before sending: after a crash the bot finds the order again by its own id.
        self.st["live_orders"].append(o)
        self.st["day"]["traded"].append(o["sym"])
        self.save()
        try:
            self.broker.submit({"symbol": o["sym"], "qty": str(qty), "side": "buy", "type": "limit", "limit_price": f"{limit:.2f}",
                                "time_in_force": "day", "order_class": "bracket", "client_order_id": o["cid"],
                                "take_profit": {"limit_price": f"{o['target']:.2f}"}, "stop_loss": {"stop_price": f"{stop:.2f}"}})
        except Refused as e:
            self.st["live_orders"].remove(o)
            self.log("no fill", t, o["sym"], reason=f"Alpaca refused the order ({e})")
        except ConnectionError:
            pass  # it may have arrived; sync() looks it up

    # ---- follow orders ----
    def sync(self):
        self.each(self.follow_entry, self.st["live_orders"])
        self.each(self.follow_exit, [p for p in self.st["open"] if p.get("cid")])

    def each(self, follow, items):
        for item in list(items):
            try:
                follow(item)
            except Refused as e:  # one bad order must not stop the others being looked after
                print("problem with", item["sym"], e, flush=True)

    def follow_entry(self, o):
        got, now = self.broker.by_client_id(o["cid"]), self.now()
        if got is None:
            if now - o["sent"] > 60:
                self.st["live_orders"].remove(o)
                self.log("no fill", now, o["sym"], reason="the order never reached Alpaca")
            return
        filled = int(float(got.get("filled_qty") or 0))
        if got["status"] not in DONE:
            wait = PART_WAIT if filled else ENTRY_WAIT  # part-filled shares have no stop yet
            if now - o["sent"] > wait or self.must_flatten():
                self.broker.cancel(got["id"])
            return
        self.st["live_orders"].remove(o)
        if filled < 1:
            return self.log("no fill", now, o["sym"], reason=f"entry {got['status']}")
        self.enter(o, float(got["filled_avg_price"]), filled, now, exits=[], partial=got["status"] != "filled")

    def follow_exit(self, p):
        now, got = self.now(), self.broker.by_client_id(p["cid"])
        if got is None:
            raise ConnectionError("entry order not found")
        legs, sold, why, active = got.get("legs") or [], [], "", []
        for leg in legs:
            q = float(leg.get("filled_qty") or 0)
            if q:
                sold.append((q, float(leg["filled_avg_price"])))
                why = "target" if leg.get("type") == "limit" else "stop"
            if leg["status"] not in DONE:
                active.append(leg)
        for x in list(p["exits"]):
            e = self.broker.by_client_id(x["cid"])
            if e is None:
                if now - x["sent"] > 30:
                    p["exits"].remove(x)
                else:
                    active.append(None)
                continue
            q = float(e.get("filled_qty") or 0)
            if q:
                sold.append((q, float(e["filled_avg_price"])))
                why = x["why"]
            if e["status"] not in DONE:
                active.append(None)
        done = sum(q for q, _ in sold)
        if done >= p["qty"]:
            return self.close(p, round(sum(q * px for q, px in sold) / done, 4), why, now)
        flat = self.must_flatten() or ab.et(p["t"], self.tz)[0] != ab.et(now, self.tz)[0]
        if active:
            if flat:
                for leg in active:
                    if leg:
                        self.broker.cancel(leg["id"])
            return
        if not legs and not p["partial"] and now - p["t"] < 15:
            return  # the stop and target can take a moment to appear
        # Nothing is protecting these shares: sell them.
        why = "end of day" if flat else "part fill" if p["partial"] else "stop missing"
        x = {"cid": f"{p['cid']}-x{int(now)}", "sent": now, "why": why}
        p["exits"].append(x)
        self.save()
        try:
            self.broker.submit({"symbol": p["sym"], "qty": str(int(p["qty"] - done)), "side": "sell", "type": "market",
                                "time_in_force": "day", "client_order_id": x["cid"]})
        except Refused as e:
            p["exits"].remove(x)
            if self.broker.held(p["sym"]) <= 0:
                return self.close(p, p["last"], "closed outside the bot", now)
            self.log("problem", now, p["sym"], reason=f"sell refused ({e}), will retry")
        except ConnectionError:
            pass

    def must_flatten(self):
        if self.closing_at:
            return self.now() >= self.closing_at - FLAT_BEFORE
        return ab.et(self.now(), self.tz)[1] >= ab.FLAT_AT

    # ---- news ----
    def note_news(self, sym, at, title):
        """A headline counts from the moment the bot saw it, never earlier."""
        self.st["news"][sym] = {"at": at, "title": title}
        w = self.st["watch"].get(sym)
        if w and w["seen"] and not w["seen"][-1][1]["news"]:
            w["seen"].append([at, self.with_news(sym, dict(w["seen"][-1][1]))])
            self.log("news", at, sym, reason=title)

    def with_news(self, sym, snap):
        n = self.st["news"].get(sym)
        if n and not snap["news"]:
            snap.update(news=True, headline=n["title"], score=min(5, snap["score"] + 1))
        return snap

    def check_news(self):
        now = self.now()
        self.st["news"] = {s: n for s, n in self.st["news"].items() if now - n["at"] < NEWS_KEEP}
        for a in reversed(self.broker.news(now - 3600)):
            syms = [s for s in a.get("symbols") or [] if s.isalpha() and len(s) <= 5]
            if not 0 < len(syms) <= 3:
                continue  # round-up stories are not a reason to trade one stock
            for s in syms:
                if s not in self.st["news"]:
                    self.note_news(s, now, str(a.get("headline") or "")[:160])
        if now - self.snap_at < 60 or len(self.st["watch"]) >= ab.MAX_WATCH:
            return
        self.snap_at = now
        fresh = [s for s, n in self.st["news"].items() if now - n["at"] < 1800 and s not in self.st["watch"]][-100:]
        for s, d in (self.broker.snapshots(fresh) if fresh else {}).items():
            try:
                px, prev = float(d["latestTrade"]["p"]), d["prevDailyBar"]
                chg, rvol = (px / float(prev["c"]) - 1) * 100, float(d["dailyBar"]["v"]) / max(1.0, float(prev["v"]))
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            if ab.PRICE_MIN <= px <= ab.PRICE_MAX and chg >= 10:
                self.watch(s, now, {"score": 3 + (rvol >= 5), "rvol": round(rvol, 2), "float_m": None, "chg": round(chg, 2),
                                    "news": True, "headline": self.st["news"][s]["title"]})

    # ---- one pass ----
    def bars(self):
        now = self.now()
        syms = [s for s in self.st["watch"] if s.isalpha() and s.isupper() and len(s) <= 5]  # one odd ticker would fail them all
        if not syms:
            return {}
        start = datetime.fromtimestamp(now, self.tz).replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
        if now < start + 60:
            return {}
        if now - self.full_at > 60 or any(s not in self.full for s in syms):
            self.full_at, self.full = now, self.full_bars(syms, start, now)
        live = self.broker.bars(syms, start, now, "iex")
        return {s: merge(self.full.get(s, []), [b for b in live.get(s, []) if b["t"] + 63 <= now]) for s in syms}

    def full_bars(self, syms, start, now):
        end = now - 16 * 60
        if self.sip:
            try:
                got = self.broker.bars(syms, start, end, "sip") if end > start else {}
                return {s: got.get(s, []) for s in syms}
            except Refused as e:
                if e.code not in (401, 402, 403, 422):
                    raise
                self.sip = False
                print("full-market history is not included in this account; using Yahoo for it", flush=True)
        out, day = {}, ab.et(now, self.tz)[0]
        from orderblocks import fetch_bars
        for s in syms:
            try:
                out[s] = [b for b in ab.completed(fetch_bars(s, "1d", "1m"), now) if ab.et(b["t"], self.tz)[0] == day and b["t"] >= start]
            except Exception:
                out[s] = []
        return out

    def tick(self, gappers):
        """Orders first, so open trades are looked after even if news or prices fail."""
        now = self.now()
        if now - self.clock_at > 60:
            c = self.broker.clock()
            self.clock_at = now
            self.closing_at = stamp(c["next_close"]) if c.get("is_open") else None
            self.is_open = bool(c.get("is_open"))
        self.allow = self.is_open and not self.must_flatten()
        if self.is_open:
            self.sync()
        try:
            self.check_news()
        except (ConnectionError, Refused) as e:
            print("news check failed:", e, flush=True)
        self.see(gappers, now)
        if self.is_open:
            self.step(self.bars())
            self.sync()
