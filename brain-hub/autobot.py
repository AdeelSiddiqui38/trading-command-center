"""
Auto bot: autonomous small-cap day-trading bot, PAPER ONLY
==========================================================
Finds, enters and exits simulated trades on its own, and logs every decision so the
results can be studied. With Alpaca paper keys saved, orders go to the Alpaca PAPER account
through alpaca_paper.py. Without keys, fills are simulated here from Yahoo prices. Neither can
place a real order.

Decision (long only), on completed 1-minute bars:
  candidate   from gappers.py (price, change, relative volume, float, news = score out of 5)
  entry       close makes a new high of day, above VWAP, on rising volume, 9:35 to 11:30 ET
  stop        lowest low of the last 3 bars          target   2 x the risk
  exit        stop, target, or 15:50 ET (never held overnight)

Why the simulated results can be trusted (within limits):
  - Prices are Yahoo 1-minute bars and can arrive late, so everything runs on BAR time. A signal
    on one bar can only fill on a later bar, and only scanner data from before that bar is used.
  - Fills are pessimistic: slippage on entry and stop, and if a bar touches both the stop and
    the target, the stop counts.
  - Halts, partial fills and wide spreads are not modelled. Real fills would be worse.

Learning: signals it had to skip are followed as "shadow" trades with no money. review() compares
rule changes on the older and newer half of the trades and only SUGGESTS one. The bot never
changes its own rules or limits. To approve a change, put it under "autobot" in hub_config.json;
that starts a new test version.

Files (in the trading-paperbot folder): autobot_portfolio.json, autobot_journal.jsonl
"""
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone

HUB_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HUB_DIR, "hub_config.json")
GAPPERS = os.path.join(HUB_DIR, "logs", "gappers.json")

# Hard limits. Deliberately not configurable: the review step can never suggest changing them.
START_CASH = 20000.0
MAX_RISK = 100.0        # dollars from entry to stop
MAX_POSITION = 2000.0
DAY_LOSS = 300.0        # closed losses plus open risk may not pass this
MAX_STREAK = 3          # losses in a row, then done for the day
MAX_OPEN = 3
PRICE_MIN, PRICE_MAX = 1.0, 20.0
FLAT_AT = 15 * 60 + 50  # minutes after midnight ET

# Strategy rules: default, lowest and highest value allowed from hub_config.json.
RULES = {
    "min_score": (4, 2, 5),               # scanner pillars met, out of 5
    "require_news": (0, 0, 1),
    "min_rvol": (0.0, 0.0, 50.0),         # 0 = leave it to the score
    "entry_end": (11 * 60 + 30, 9 * 60 + 45, 15 * 60),
    "vol_mult": (1.5, 1.0, 5.0),          # signal bar volume against the previous 10 bars
    "max_stop_pct": (8.0, 1.0, 15.0),
    "target_r": (2.0, 1.0, 5.0),
}
ENTRY_START = 9 * 60 + 35
MIN_STOP_PCT = 1.0
SLIP_PCT = 0.2          # each side, at least one cent
LIMIT_PCT = 0.5         # how far above the signal close it will chase
VOLUME_SHARE = 0.05     # at most 5% of the signal bar's volume
MAX_WATCH = 20
POLL = 60
SCAN_MAX_AGE = 900


def et_zone():
    import zoneinfo
    return zoneinfo.ZoneInfo("America/New_York")


def et(ts, tz):
    d = datetime.fromtimestamp(ts, tz)
    return d.strftime("%Y-%m-%d"), d.hour * 60 + d.minute


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, allow_nan=False)
    os.replace(tmp, path)


def load_rules(user=None):
    """Approved rules, clamped to their allowed range. Unknown keys and hard limits are ignored."""
    out = {}
    for k, (default, lo, hi) in RULES.items():
        try:
            v = float((user or {}).get(k, default))
            out[k] = min(hi, max(lo, v)) if v == v else float(default)
        except (TypeError, ValueError):
            out[k] = float(default)
    return out


def clean(x):
    """A finite number or None (Yahoo can return NaN, which would break the saved file)."""
    return x if isinstance(x, (int, float)) and abs(x) < 1e15 else None


def version_of(rules):
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()[:8]


def fee(qty, px):
    """IBKR Pro fixed: $0.005 a share, $1 minimum, 1% of trade value maximum."""
    return min(max(qty * 0.005, 1.0), max(qty * px * 0.01, 0.35))


def slip(px):
    return max(0.01, px * SLIP_PCT / 100)


# ---------- decisions (pure functions) ----------

def signal(bars, rules, tz):
    """Look at the last completed bar. Returns (plan or None, reason)."""
    if len(bars) < 11:
        return None, "warming up"
    b, prev = bars[-1], bars[:-1]
    if b["c"] <= max(x["h"] for x in prev):
        return None, "no new high"
    vol = sum(x["v"] for x in bars)
    vwap = sum((x["h"] + x["l"] + x["c"]) / 3 * x["v"] for x in bars) / vol if vol else None
    if vwap is None or b["c"] <= vwap:
        return None, "below VWAP"
    avg = sum(x["v"] for x in prev[-10:]) / 10
    if avg <= 0 or b["v"] < rules["vol_mult"] * avg:
        return None, "volume too low"
    limit = round(b["c"] * (1 + LIMIT_PCT / 100), 4)
    stop = round(min(x["l"] for x in bars[-3:]) - 0.01, 4)
    dist = (limit - stop) / limit * 100
    if stop <= 0 or dist < MIN_STOP_PCT:
        return None, "stop too close"
    if dist > rules["max_stop_pct"]:
        return None, "stop too far"
    minute = et(b["t"], tz)[1]
    return {"limit": limit, "stop": stop, "signal_t": b["t"], "signal_px": b["c"], "minute": minute,
            "stop_pct": round(dist, 2), "vol_x": round(b["v"] / avg, 2), "bar_volume": b["v"],
            "above_vwap_pct": round((b["c"] / vwap - 1) * 100, 2)}, "new high of day above VWAP on volume"


def size(limit, stop, bar_volume):
    if limit <= stop:
        return 0
    return int(min(MAX_RISK / (limit - stop), MAX_POSITION / limit, bar_volume * VOLUME_SHARE) + 1e-9)


def strategy_block(row, plan, rules):
    """Rule-based reasons to skip. These are the ones the review can suggest changing."""
    if row.get("score", 0) < rules["min_score"]:
        return "score"
    if rules["require_news"] and not row.get("news"):
        return "no news"
    if (row.get("rvol") or 0) < rules["min_rvol"]:
        return "relative volume"
    return ""


def risk_block(st, sym, plan, qty):
    """Hard-limit reasons to skip."""
    day, live = st["day"], [p for p in st["open"] if not p["shadow"]]
    if sym in day["traded"]:
        return "already traded today"
    if day["realized"] <= -DAY_LOSS:
        return "daily stop"
    if day["streak"] >= MAX_STREAK:
        return "3 losses in a row"
    if len(live) >= MAX_OPEN:
        return "too many open trades"
    if not PRICE_MIN <= plan["limit"] <= PRICE_MAX:
        return "price range"
    if qty < 1:
        return "too thin to size"
    open_risk = sum((p["entry"] - p["stop"]) * p["qty"] for p in live)
    if day["realized"] - open_risk - (plan["limit"] - plan["stop"]) * qty < -DAY_LOSS - 0.01:
        return "daily risk used up"
    if plan["limit"] * qty > st["cash"] - 0.1 * START_CASH:
        return "cash buffer"
    return ""


def try_fill(order, bar):
    """Buy limit on the bar after the signal. Returns the fill price or None."""
    px = bar["o"] + slip(bar["o"])
    if px > order["limit"]:
        if bar["l"] > order["limit"] - 0.01:
            return None
        px = order["limit"]
    return round(px, 4) if px > order["stop"] else None


def try_exit(pos, bar, minute, entry_bar=False):
    """(price, reason) or None. The stop is checked first."""
    if bar["l"] <= pos["stop"]:
        px = min(bar["o"], pos["stop"]) if not entry_bar else pos["stop"]
        return round(max(px - slip(px), 0.0001), 4), "stop"
    if entry_bar:
        return None  # the order of prices inside the entry bar is unknown, so no target credit
    if bar["h"] >= pos["target"]:
        return pos["target"], "target"
    if minute >= FLAT_AT:
        return round(bar["c"] - slip(bar["c"]), 4), "end of day"
    return None


# ---------- engine ----------

def new_state():
    return {"cash": START_CASH, "starting_cash": START_CASH, "open": [], "orders": [], "closed": [], "shadow": [],
            "day": {"date": "", "realized": 0.0, "streak": 0, "traded": [], "skips": {}}, "watch": {}}


class Engine:
    def __init__(self, folder, rules, tz, tag=""):
        self.path = os.path.join(folder, "autobot_portfolio.json")
        self.journal_path = os.path.join(folder, "autobot_journal.jsonl")
        self.rules, self.version, self.tz = rules, version_of(rules) + tag, tz
        self.st = new_state()
        if os.path.exists(self.path):
            saved = read_json(self.path, None)
            if not isinstance(saved, dict) or "watch" not in saved:
                raise RuntimeError(f"cannot read {self.path}; fix or move it (the bot will not overwrite your history)")
            self.st.update(saved)

    def log(self, kind, t, sym, **kw):
        rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "bar": datetime.fromtimestamp(t, self.tz).isoformat(), "event": kind, "symbol": sym,
               "version": self.version, **kw}
        with open(self.journal_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        if not kw.get("shadow"):
            print(kind, sym, kw.get("reason", ""), kw.get("price", ""), flush=True)

    def save(self):
        self.st["version"], self.st["rules"] = self.version, self.rules
        self.st["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        write_json(self.path, self.st)

    def roll_day(self, date):
        if self.st["day"]["date"] == date:
            return
        self.end_simulated()
        self.st["watch"] = {}
        self.st["day"] = {"date": date, "realized": 0.0, "streak": 0, "traded": [], "skips": {}}

    def end_simulated(self):
        """Close simulated trades at the last price seen. Trades held at a broker are not touched."""
        for p in [p for p in self.st["open"] if not p.get("cid")]:
            self.close(p, p.get("last", p["entry"]), "data ended", p.get("last_t", p["t"]))
        self.st["orders"] = []

    def with_news(self, sym, snap):
        return snap

    def watch(self, sym, at, snap):
        """Add a scanner row. Returns False when the watch list is full."""
        w = self.st["watch"].get(sym)
        if w is None:
            if len(self.st["watch"]) >= MAX_WATCH:
                return False
            w = self.st["watch"][sym] = {"seen": [], "last_t": 0}
            self.log("watch", at, sym, reason=f"score {snap['score']}/5", change_pct=snap["chg"])
        if not w["seen"] or w["seen"][-1][0] < at:
            w["seen"].append([at, snap])
            w["seen"] = w["seen"][-400:]
        return True

    def see(self, gappers, now):
        """Remember scanner rows with the time they were seen, so later data never leaks backwards."""
        try:
            at = datetime.fromisoformat(gappers["at"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return
        if gappers.get("error") or gappers.get("session") not in ("PRE", "REG") or not 0 <= now - at + 5 <= SCAN_MAX_AGE:
            return
        for r in gappers.get("rows") or []:
            sym, p = r.get("ticker"), r.get("pillars") or {}
            if not sym or not p.get("price") or not p.get("change"):
                continue
            snap = {"score": r.get("score", 0), "rvol": clean(r.get("rvol")), "float_m": clean(r.get("float_m")),
                    "chg": clean(r.get("chg")), "news": bool(r.get("news")), "headline": (r.get("news") or {}).get("title") if isinstance(r.get("news"), dict) else None}
            self.watch(sym, at, self.with_news(sym, snap))

    def row_at(self, sym, t):
        """Latest scanner row known when the bar that started at t had closed."""
        rows = [r for at, r in self.st["watch"][sym]["seen"] if at <= t + 60]
        return rows[-1] if rows else None

    def skip(self, t, sym, reason, plan, row, qty):
        self.st["day"]["skips"][reason] = self.st["day"]["skips"].get(reason, 0) + 1
        self.log("skip", t, sym, reason=reason, plan=plan, scanner=row)
        if qty >= 1 and not any(o["sym"] == sym and o["shadow"] for o in self.st["orders"] + self.st["open"]) \
                and not any(c["sym"] == sym and c["date"] == self.st["day"]["date"] for c in self.st["shadow"]):
            self.st["orders"].append(self.order(sym, plan, row, qty, reason))

    def order(self, sym, plan, row, qty, skipped=""):
        return {"sym": sym, "qty": qty, "limit": plan["limit"], "stop": plan["stop"], "plan": plan, "scanner": row,
                "shadow": bool(skipped), "skipped": skipped, "version": self.version}

    def on_bar(self, sym, bars):
        """bars: today's completed bars for one symbol, ending with the new one."""
        b = bars[-1]
        minute = et(b["t"], self.tz)[1]
        for o in [o for o in self.st["orders"] if o["sym"] == sym]:
            self.st["orders"].remove(o)
            self.open(o, b, minute)
        for p in [p for p in self.st["open"] if p["sym"] == sym and p["t"] < b["t"]]:
            p["last"], p["last_t"] = b["c"], b["t"]
            p["best_r"] = round(max(p["best_r"], (b["h"] - p["entry"]) / p["r"]), 2)
            if p.get("cid"):
                continue  # the broker decides when this one exits
            hit = try_exit(p, b, minute)
            if hit:
                self.close(p, hit[0], hit[1], b["t"])
        if not ENTRY_START <= minute < self.rules["entry_end"]:
            return
        if any(p["sym"] == sym and not p["shadow"] for p in self.st["open"]):
            return
        row = self.row_at(sym, b["t"])
        if row is None:
            return
        plan, why = signal(bars, self.rules, self.tz)
        if plan is None:
            if why in ("stop too close", "stop too far"):
                self.log("skip", b["t"], sym, reason=why, scanner=row)
            return
        qty = size(plan["limit"], plan["stop"], plan["bar_volume"])
        block = self.block(sym, plan, qty) or strategy_block(row, plan, self.rules)
        if block:
            return self.skip(b["t"], sym, block, plan, row, qty)
        self.log("signal", b["t"], sym, reason=why, qty=qty, plan=plan, scanner=row)
        self.place(self.order(sym, plan, row, qty))

    def block(self, sym, plan, qty):
        return risk_block(self.st, sym, plan, qty)

    def place(self, o):
        self.st["orders"].append(o)

    def open(self, o, b, minute):
        sym, qty = o["sym"], o["qty"]
        if b["t"] - o["plan"]["signal_t"] > 300:
            return self.log("no fill", b["t"], sym, reason="trading gap or halt", shadow=o["shadow"])
        px = try_fill(o, b)
        # Other symbols may have moved the account since the signal, so the limits are checked again.
        block = "" if o["shadow"] else self.block(sym, o["plan"], qty)
        if px is None or block:
            return self.log("no fill", b["t"], sym, reason=block or "price ran past the limit", shadow=o["shadow"])
        p = self.enter(o, px, qty, b["t"], target=round(px + self.rules["target_r"] * (px - o["stop"]), 4), last=b["c"])
        hit = try_exit(p, b, minute, entry_bar=True)
        if hit:
            self.close(p, hit[0], hit[1], b["t"])

    def enter(self, o, px, qty, t, **extra):
        p = dict({**o, "last": px, **extra}, entry=px, qty=qty, r=round(max(0.01, px - o["stop"]), 4), t=t,
                 slippage=round((px - o["plan"]["signal_px"]) * qty, 2), best_r=0.0, last_t=t)
        self.st["open"].append(p)
        if not p["shadow"]:
            self.st["cash"] -= px * qty + fee(qty, px)
            if p["sym"] not in self.st["day"]["traded"]:
                self.st["day"]["traded"].append(p["sym"])
        self.log("enter", t, p["sym"], price=px, qty=qty, stop=p["stop"], target=p["target"], shadow=p["shadow"])
        return p

    def close(self, p, px, reason, t):
        self.st["open"].remove(p)
        fees = fee(p["qty"], p["entry"]) + fee(p["qty"], px)
        net = round((px - p["entry"]) * p["qty"] - fees, 2)
        s, plan = p["scanner"], p["plan"]
        c = {"sym": p["sym"], "date": et(p["t"], self.tz)[0], "opened": p["t"], "closed": t, "qty": p["qty"], "entry": p["entry"],
             "exit": px, "stop": p["stop"], "reason": reason, "net": net, "fees": round(fees, 2),
             "slippage": p["slippage"], "r": round(net / (p["r"] * p["qty"]), 3), "best_r": p["best_r"],
             "skipped": p["skipped"], "version": p["version"], "score": s["score"], "rvol": s["rvol"],
             "float_m": s["float_m"], "news": s["news"], "minute": plan["minute"], "stop_pct": plan["stop_pct"],
             "vol_x": plan["vol_x"]}
        if p["shadow"]:
            self.st["shadow"].append(c)
        else:
            self.st["closed"].append(c)
            self.st["cash"] += px * p["qty"] - fee(p["qty"], px)
            d = self.st["day"]
            d["realized"] = round(d["realized"] + net, 2)
            d["streak"] = d["streak"] + 1 if net < 0 else 0
        self.log("exit", t, p["sym"], price=px, reason=reason, net=net, r=c["r"], best_r=p["best_r"], shadow=p["shadow"])

    def step(self, bars_by_sym):
        """Feed completed bars. New bars from all symbols are handled in time order."""
        date, queue = self.st["day"]["date"], []
        for sym, bars in bars_by_sym.items():
            w = self.st["watch"].get(sym)
            if not w:
                continue
            day = [b for b in bars if et(b["t"], self.tz)[0] == date and 570 <= et(b["t"], self.tz)[1] < 960]
            for i, b in enumerate(day):
                if b["t"] > w["last_t"]:
                    queue.append((b["t"], sym, day[:i + 1]))
        for t, sym, bars in sorted(queue, key=lambda q: (q[0], q[1])):
            self.st["watch"][sym]["last_t"] = t
            self.on_bar(sym, bars)


# ---------- learning ----------

def _avg(rows):
    return sum(x["r"] for x in rows) / len(rows) if rows else 0.0


def review(closed, shadow, rules, version):
    """Suggest at most one rule change. It must hold in both the older and newer half of the data."""
    live = sorted((c for c in closed if c["version"] == version), key=lambda c: c["opened"])
    sh = sorted((c for c in shadow if c["version"] == version), key=lambda c: c["opened"])
    out = {"trades": len(live), "avg_r": round(_avg(live), 3), "suggestion": None,
           "note": "Needs 60 closed trades on the current rules before it suggests anything."}
    if len(live) < 60:
        return out
    out["note"] = "No single change helped in both halves of the data. Keep the current rules."
    halves = lambda rows: (rows[:len(rows) // 2], rows[len(rows) // 2:])
    ideas = []
    tighter = [("min_score", min(5, rules["min_score"] + 1), lambda c, v: c["score"] >= v, "only take higher scores"),
               ("require_news", 1, lambda c, v: c["news"], "only trade with news"),
               ("min_rvol", max(5, rules["min_rvol"] * 2), lambda c, v: (c["rvol"] or 0) >= v, "need more relative volume"),
               ("entry_end", 630, lambda c, v: c["minute"] < v, "stop new entries at 10:30 ET"),
               ("max_stop_pct", 5, lambda c, v: c["stop_pct"] <= v, "skip wide stops")]
    for key, value, keep, text in tighter:
        if value == rules[key] or not RULES[key][1] <= value <= RULES[key][2]:
            continue
        gains = []
        for half in halves(live):
            kept, cut = [c for c in half if keep(c, value)], [c for c in half if not keep(c, value)]
            gains.append(_avg(kept) - _avg(half) if len(cut) >= 10 and len(kept) >= 10 and _avg(cut) < 0 else -1)
        if min(gains) > 0.05:
            ideas.append((min(gains), key, value, text))
    missed = [c for c in sh if c["skipped"] == "score" and c["score"] == rules["min_score"] - 1]
    if len(missed) >= 40 and rules["min_score"] > 2:
        worst = min(_avg(h) for h in halves(missed))
        if worst > max(0.1, _avg(live)):
            ideas.append((worst - max(0.0, _avg(live)), "min_score", rules["min_score"] - 1, "take lower scores too (skipped ones did well)"))
    if ideas:
        gain, key, value, text = max(ideas)
        out["suggestion"] = {"rule": key, "from": rules[key], "to": value, "why": text, "worst_half_gain_r": round(gain, 3)}
        out["note"] = "A suggestion, not proof. Approving it starts a new test version."
    return out


def summary(folder):
    """Read-only view for the dashboard."""
    path = os.path.join(folder or "", "autobot_portfolio.json")
    st = read_json(path, None)
    if not isinstance(st, dict) or "closed" not in st:
        return {"error": "the auto bot has not run yet"}
    version, rules = st.get("version"), st.get("rules") or load_rules()
    now = [c for c in st["closed"] if c["version"] == version]
    wins = [c for c in now if c["net"] > 0]
    days = int((time.time() - min(c["opened"] for c in now)) / 86400) if now else 0
    view = lambda p: {k: p.get(k) for k in ("sym", "qty", "entry", "stop", "target", "last")}
    return {"paper_only": True, "updated": st.get("updated"), "version": version, "rules": rules, "cash": round(st["cash"], 2),
            "test": {"trades": len(now), "days": days, "net": round(sum(c["net"] for c in now), 2), "avg_r": round(_avg(now), 3),
                     "win_rate": round(len(wins) / len(now) * 100) if now else None,
                     "fees": round(sum(c["fees"] for c in now), 2), "slippage": round(sum(c["slippage"] for c in now), 2)},
            "day": st["day"], "broker": st.get("broker"), "waiting": len(st.get("live_orders") or []), "watching": sorted(st["watch"]), "open": [view(p) for p in st["open"] if not p["shadow"]],
            "recent": list(reversed(st["closed"][-20:])),
            "shadow": {"trades": len(st["shadow"]), "avg_r": round(_avg(st["shadow"]), 3)},
            "review": review(st["closed"], st["shadow"], rules, version)}


# ---------- runner ----------

def completed(bars, now):
    """Yahoo's newest bar is usually still forming, even in a delayed feed, so it is always dropped."""
    return [b for b in bars[:-1] if b["t"] + 60 <= now]


def run_alpaca(alpaca_paper, keys, folder, rules, tz):
    """Keys are saved, so Alpaca paper is used. If it fails the bot waits; it never switches source quietly."""
    broker = alpaca_paper.Alpaca(keys)
    eng = alpaca_paper.LiveEngine(folder, rules, tz, broker)
    print(f"auto bot running on ALPACA PAPER, rules {eng.version}", flush=True)
    checked = False
    while True:
        now, wait = time.time(), 60
        date, minute = et(now, tz)
        weekday = datetime.fromtimestamp(now, tz).weekday() < 5
        try:
            if not checked:
                acct = broker.account()
                if acct.get("trading_blocked") or acct.get("account_blocked"):
                    raise alpaca_paper.Refused(403, "the paper account is blocked")
                checked = True
            if weekday and 4 * 60 <= minute < 16 * 60 + 5:
                eng.roll_day(date)
                eng.tick(read_json(GAPPERS, {}) or {})
                wait = 10 if minute >= 9 * 60 + 25 else 30
            elif eng.st["open"] or eng.st["orders"]:
                eng.end_simulated()
            eng.st["broker"] = {"ok": True, "note": "connected"}
        except (ConnectionError, alpaca_paper.Refused) as e:
            eng.st["broker"] = {"ok": False, "note": str(e)}
            print("Alpaca problem:", e, flush=True)
            wait = 15
        eng.save()
        time.sleep(wait)


def main():
    cfg = read_json(CONFIG_PATH, {}) or {}
    folder = cfg.get("bot_dir") or os.path.join(os.path.dirname(HUB_DIR), "trading-paperbot")
    os.makedirs(folder, exist_ok=True)
    tz, rules = et_zone(), load_rules(cfg.get("autobot"))
    import alpaca_paper
    keys = alpaca_paper.load_keys()
    if keys:
        return run_alpaca(alpaca_paper, keys, folder, rules, tz)
    from orderblocks import fetch_bars
    eng = Engine(folder, rules, tz)
    if any(p.get("cid") for p in eng.st["open"]) or eng.st.get("live_orders"):
        raise RuntimeError("trades are still open at Alpaca but its keys are missing; add them on the keys page")
    eng.st["broker"] = None
    print(f"auto bot running, PAPER ONLY, rules {eng.version}", flush=True)
    while True:
        now = time.time()
        date, minute = et(now, tz)
        weekday = datetime.fromtimestamp(now, tz).weekday() < 5
        if weekday and 7 * 60 <= minute < 16 * 60 + 30:
            eng.roll_day(date)
            if minute < 16 * 60:
                eng.see(read_json(GAPPERS, {}) or {}, now)
            data = {}
            if minute >= 9 * 60 + 30:
                for sym in list(eng.st["watch"]):
                    try:
                        data[sym] = completed(fetch_bars(sym, "1d", "1m"), now)
                    except Exception as e:
                        print(f"no bars for {sym}: {type(e).__name__}", flush=True)
                    time.sleep(0.3)
            eng.step(data)
        elif eng.st["open"] or eng.st["orders"]:
            # The day is over and a price feed stopped early: close at the last price seen.
            eng.end_simulated()
        eng.save()
        time.sleep(POLL)


if __name__ == "__main__":
    import autobot  # one shared copy of the module, also used by alpaca_paper
    autobot.main()
