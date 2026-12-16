"""
Order blocks + paper-trade markers for the Command Center (display / research only)
====================================================================================
Standard library only. Places no orders and touches no broker.

Order block rules (classic, no lookahead):
  bullish OB = the last DOWN candle before a run of at least `n_confirm` UP candles
               whose combined move is at least `min_move_pct`
  bearish OB = the mirror image
  zone       = that candle's high / low
  confirmed  = only known after the run completes (bar index + n_confirm)
  mitigated  = a later bar CLOSES through the zone (below the low for bullish,
               above the high for bearish); the zone then stops extending

collect_trades() gathers the paper bots' buys/sells for one symbol so the dashboard
can draw them on the same chart. backtest() reports honestly how zone retests behaved,
including a no-edge baseline, so you can judge whether the zones add anything.
"""
import json
import os
import re
import threading
import time
import urllib.request
from datetime import datetime

_SYM_RE = re.compile(r"^[A-Z0-9.\-]{1,12}$")
_cache = {}
_lock = threading.Lock()
CACHE_TTL = 60


# ---------- detection ----------

def detect_order_blocks(bars, n_confirm=3, min_move_pct=0.5):
    """bars: list of {t,o,h,l,c}. Returns a list of zones, oldest first."""
    zones, n = [], len(bars)
    i = 0
    while i < n - n_confirm:
        b = bars[i]
        down = b["c"] < b["o"]
        up = b["c"] > b["o"]
        for side, is_base, want_up in (("bull", down, True), ("bear", up, False)):
            if not is_base:
                continue
            run = bars[i + 1:i + 1 + n_confirm]
            if len(run) < n_confirm:
                continue
            ok = all((r["c"] > r["o"]) if want_up else (r["c"] < r["o"]) for r in run)
            if not ok or b["c"] <= 0:
                continue
            move = (run[-1]["c"] - b["c"]) / b["c"] * 100 * (1 if want_up else -1)
            if move < min_move_pct:
                continue
            z = {"side": side, "i": i, "t": b["t"], "top": b["h"], "bottom": b["l"],
                 "confirmed_i": i + n_confirm, "mitigated_i": None, "move_pct": round(move, 2)}
            for j in range(i + n_confirm + 1, n):
                c = bars[j]["c"]
                if (side == "bull" and c < z["bottom"]) or (side == "bear" and c > z["top"]):
                    z["mitigated_i"] = j
                    break
            zones.append(z)
        i += 1
    return zones


def backtest(bars, zones, horizon=12):
    """First retest of each confirmed, still-unmitigated zone, entered at that bar's close: forward
    return over `horizon` bars in the zone's direction, versus the average same-direction return of ALL bars."""
    n = len(bars)
    out = {"bull": [], "bear": []}
    for z in zones:
        start = z["confirmed_i"] + 1
        end = z["mitigated_i"] if z["mitigated_i"] is not None else n
        for j in range(start, end):
            touched = (bars[j]["l"] <= z["top"]) if z["side"] == "bull" else (bars[j]["h"] >= z["bottom"])
            if touched:
                if j + horizon < n:
                    entry = bars[j]["c"]  # close of the retest bar: known at that moment, no fill assumption
                    fwd = (bars[j + horizon]["c"] - entry) / entry * 100
                    out[z["side"]].append(fwd if z["side"] == "bull" else -fwd)
                break
    base = [(bars[k + horizon]["c"] - bars[k]["c"]) / bars[k]["c"] * 100 for k in range(0, n - horizon)]
    base_avg = sum(base) / len(base) if base else 0.0
    res = {}
    for side, vals in out.items():
        b = base_avg if side == "bull" else -base_avg
        res[side] = {"retests": len(vals),
                     "hit_rate_pct": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1) if vals else None,
                     "avg_fwd_pct": round(sum(vals) / len(vals), 3) if vals else None,
                     "baseline_pct": round(b, 3)}
    res["horizon_bars"] = horizon
    res["note"] = ("fewer than 30 retests per side: treat as anecdote, not evidence"
                   if min(len(out["bull"]), len(out["bear"])) < 30 else "")
    return res


# ---------- data ----------

def fetch_bars(sym, rng="5d", interval="5m"):
    """Yahoo chart API (no key). Cached for CACHE_TTL seconds."""
    sym = (sym or "").upper()
    if not _SYM_RE.match(sym):
        raise ValueError("bad symbol")
    key = (sym, rng, interval)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           f"?range={rng}&interval={interval}&includePrePost=false")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as r:
        data = json.load(r)
    res = (data.get("chart", {}).get("result") or [None])[0]
    if not res:
        raise ValueError("no data for " + sym)
    q = res["indicators"]["quote"][0]
    bars = []
    for k, t in enumerate(res.get("timestamp") or []):
        o, h, l, c = q["open"][k], q["high"][k], q["low"][k], q["close"][k]
        if None in (o, h, l, c):
            continue
        bars.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c),
                     "v": q["volume"][k] or 0})
    with _lock:
        _cache[key] = (now, bars)
    return bars


# ---------- paper trade markers ----------

def _epoch(ts):
    """ISO string -> epoch seconds. Naive timestamps are the PC's local time (where the bots run)."""
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts))
        return int(d.astimezone().timestamp() if d.tzinfo is None else d.timestamp())
    except Exception:
        return None


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def collect_trades(bot_dir, sym):
    """Buys and sells for `sym` from the equity paper bot and the momentum paper bot."""
    sym = sym.upper()
    marks = []
    for t in _read(os.path.join(bot_dir, "portfolio.json")).get("trades") or []:
        if str(t.get("ticker", "")).upper() == sym and t.get("action") in ("buy", "sell"):
            e = _epoch(t.get("ts"))
            if e:
                marks.append({"t": e, "side": t["action"], "price": t.get("price"), "qty": t.get("qty"),
                              "bot": "equity", "pnl": t.get("pnl")})
    mom = _read(os.path.join(bot_dir, "momentum_portfolio.json"))
    for p in (mom.get("closed_trades") or []) + (mom.get("open_positions") or []):
        if str(p.get("symbol", "")).upper() != sym:
            continue
        e = _epoch(p.get("opened_at"))
        if e:
            marks.append({"t": e, "side": "buy", "price": p.get("entry"), "qty": p.get("qty"),
                          "bot": "momentum", "pnl": None})
        x = _epoch(p.get("closed_at"))
        if x:
            marks.append({"t": x, "side": "sell", "price": p.get("exit"), "qty": p.get("qty"),
                          "bot": "momentum", "pnl": p.get("pnl"), "reason": p.get("close_reason")})
    return sorted(marks, key=lambda m: m["t"])


def traded_symbols(bot_dir):
    out = set()
    for t in _read(os.path.join(bot_dir, "portfolio.json")).get("trades") or []:
        if t.get("ticker"):
            out.add(str(t["ticker"]).upper())
    mom = _read(os.path.join(bot_dir, "momentum_portfolio.json"))
    for p in (mom.get("closed_trades") or []) + (mom.get("open_positions") or []):
        if p.get("symbol"):
            out.add(str(p["symbol"]).upper())
    return sorted(out)


def build(bot_dir, sym, rng="5d", interval="5m", n_confirm=3, min_move_pct=0.5):
    bars = fetch_bars(sym, rng, interval)
    zones = detect_order_blocks(bars, n_confirm, min_move_pct)
    return {"symbol": sym.upper(), "interval": interval, "range": rng, "bars": bars, "zones": zones,
            "trades": collect_trades(bot_dir, sym), "stats": backtest(bars, zones),
            "display_only": True}


# ---------- self-test ----------

if __name__ == "__main__":
    def bar(t, o, c, pad=0.05):
        return {"t": t, "o": o, "h": max(o, c) + pad, "l": min(o, c) - pad, "c": c, "v": 1}

    # down candle, then three up candles (+1.5%): a bullish OB at index 1
    bars = [bar(0, 100, 100.2), bar(1, 100.2, 99.8), bar(2, 99.8, 100.4),
            bar(3, 100.4, 100.9), bar(4, 100.9, 101.4), bar(5, 101.4, 101.2)]
    z = detect_order_blocks(bars, 3, 0.5)
    assert len(z) == 1 and z[0]["side"] == "bull" and z[0]["i"] == 1, z
    assert z[0]["confirmed_i"] == 4 and z[0]["mitigated_i"] is None
    assert abs(z[0]["top"] - 100.25) < 1e-9 and abs(z[0]["bottom"] - 99.75) < 1e-9

    # a later close below the zone mitigates it
    bars2 = bars + [bar(6, 101.2, 99.0)]
    assert detect_order_blocks(bars2, 3, 0.5)[0]["mitigated_i"] == 6

    # a run that is too small is ignored
    assert detect_order_blocks(bars, 3, 5.0) == []

    # bearish mirror
    mirror = [bar(0, 100, 99.8), bar(1, 99.8, 100.2), bar(2, 100.2, 99.6),
              bar(3, 99.6, 99.1), bar(4, 99.1, 98.6), bar(5, 98.6, 98.7)]
    zm = detect_order_blocks(mirror, 3, 0.5)
    assert len(zm) == 1 and zm[0]["side"] == "bear", zm

    # no lookahead: nothing is reported until the run exists
    assert detect_order_blocks(bars[:4], 3, 0.5) == []

    # trade markers: naive timestamps become epoch, sells carry pnl
    import tempfile
    d = tempfile.mkdtemp()
    json.dump({"trades": [{"ts": "2026-10-01T12:43:41", "ticker": "NVDA", "action": "buy", "qty": 6, "price": 231.77},
                          {"ts": "2026-10-01T15:00:00", "ticker": "AAPL", "action": "buy", "qty": 1, "price": 1}]},
              open(os.path.join(d, "portfolio.json"), "w"))
    json.dump({"closed_trades": [{"symbol": "NVDA", "qty": 5, "entry": 230.0, "exit": 232.0,
                                  "opened_at": "2026-10-02T09:35:00-04:00", "closed_at": "2026-10-02T09:50:00-04:00",
                                  "pnl": 9.5, "close_reason": "target"}], "open_positions": []},
              open(os.path.join(d, "momentum_portfolio.json"), "w"))
    m = collect_trades(d, "nvda")
    assert [x["side"] for x in m] == ["buy", "buy", "sell"] and m[2]["pnl"] == 9.5, m
    assert traded_symbols(d) == ["AAPL", "NVDA"]

    # backtest runs and reports a baseline
    import random
    random.seed(2)
    price, rb = 100.0, []
    for k in range(400):
        o = price
        price *= 1 + random.gauss(0, 0.004)
        rb.append(bar(k, o, price, 0.1))
    zs = detect_order_blocks(rb, 3, 0.3)
    st = backtest(rb, zs)
    assert "bull" in st and "baseline_pct" in st["bull"]
    print("orderblocks self-test passed;", len(zs), "zones on 400 random bars;",
          st["bull"]["retests"], "bull /", st["bear"]["retests"], "bear retests")
