// Research tab logic: SMA-crossover backtest and watchlist screener.
// Uses Wickline's backtest engine and screener functions (MIT, see ../wickline/NOTICE.md).
// Pure functions apart from fetchDailyBars, so they can be tested in Node.

import { runBacktest } from '../wickline/backtest.js';
import { technicals, buildRow, insights } from '../wickline/screener.mjs';

const DAY = 86400;

/** Simple moving average series; null until `len` values exist. */
function smaSeries(values, len) {
  const out = new Array(values.length).fill(null);
  let sum = 0;
  for (let i = 0; i < values.length; i++) {
    sum += values[i];
    if (i >= len) sum -= values[i - len];
    if (i >= len - 1) out[i] = sum / len;
  }
  return out;
}

/**
 * Entry when the fast average crosses above the slow one, exit when it crosses back below.
 * Signals are evaluated on each bar's close; the engine fills them at the next open.
 */
export function smaCrossRules(bars, fast, slow) {
  const closes = bars.map((b) => b.close);
  const f = smaSeries(closes, fast), s = smaSeries(closes, slow);
  const entry = new Array(bars.length).fill(false);
  const exit = new Array(bars.length).fill(false);
  for (let i = 1; i < bars.length; i++) {
    if (f[i] == null || s[i] == null || f[i - 1] == null || s[i - 1] == null) continue;
    if (f[i - 1] <= s[i - 1] && f[i] > s[i]) entry[i] = true;
    if (f[i - 1] >= s[i - 1] && f[i] < s[i]) exit[i] = true;
  }
  return {
    entries: [{ id: 'L', dir: 'long', when: entry, comment: `SMA ${fast}/${slow} cross` }],
    closes: [{ id: 'L', when: exit }],
    exits: [],
  };
}

/** Backtest the SMA crossover on oldest-first daily bars. Returns Wickline's result object. */
export function runSmaBacktest(bars, { fast = 20, slow = 50, capital = 10000, commission = 0, slippage = 0 } = {}) {
  if (!(fast > 0 && slow > fast)) throw new Error('Slow average must be longer than the fast one');
  if (bars.length < slow + 2) throw new Error(`Need at least ${slow + 2} daily bars, got ${bars.length}`);
  return runBacktest(bars, smaCrossRules(bars, fast, slow), {
    initialCapital: capital, sizeType: 'percent', sizeValue: 100, commission, slippage, fillOn: 'open',
  }, null, DAY);
}

/**
 * One screener row per symbol from its daily bars (oldest first).
 * Row fields and signal tags come from Wickline's screener.
 */
export function screenSymbols(barsBySymbol, now = Date.now() / 1000) {
  const rows = [];
  for (const [sym, bars] of Object.entries(barsBySymbol)) {
    if (!bars || !bars.length) continue;
    const last = bars[bars.length - 1];
    const prev = bars.length > 1 ? bars[bars.length - 2] : null;
    const closes = bars.map((b) => b.close);
    const tech = technicals(closes);
    const base = {
      s: sym,
      p: last.close,
      c: prev ? ((last.close - prev.close) / prev.close) * 100 : null,
      v: last.volume || null,
    };
    rows.push(buildRow(base, null, tech, now));
  }
  return { rows, insights: insights(rows) };
}

/**
 * Daily bars from Twelve Data (free key). Returns oldest-first bars with time in seconds.
 * Throws with the provider's message on failure.
 */
export async function fetchDailyBars(symbol, apiKey, outputsize = 300) {
  const url = 'https://api.twelvedata.com/time_series?symbol=' + encodeURIComponent(symbol)
    + '&interval=1day&outputsize=' + outputsize + '&apikey=' + encodeURIComponent(apiKey);
  const r = await fetch(url);
  const j = await r.json();
  if (j.status === 'error' || !Array.isArray(j.values)) throw new Error(j.message || 'No data for ' + symbol);
  return j.values
    .map((v) => ({
      time: Math.floor(Date.parse(v.datetime + 'T00:00:00Z') / 1000),
      open: +v.open, high: +v.high, low: +v.low, close: +v.close, volume: +v.volume || 0,
    }))
    .filter((b) => Number.isFinite(b.close))
    .sort((a, b) => a.time - b.time);
}
