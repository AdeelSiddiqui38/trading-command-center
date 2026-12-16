"""
Risk tools for the BRAIN hub (paper trading only)
=================================================
Position sizing and backtest checks, ported to the Python standard library so
hub.py keeps its no-dependency design.

Ported from DipperPol/quant-formulas-trading (MIT License, Copyright (c) 2026
DipperPol), files quantdesk/sizing.py and quantdesk/risk.py:
  - Kelly (Kelly 1956; Merton / Thorp for the continuous case)
  - volatility targeting
  - Probabilistic Sharpe Ratio (Bailey & Lopez de Prado, 2012)
  - Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2014)

Nothing here places orders or touches a broker. Every result is advice for the
paper bots and for reviewing backtests.

Run `python risk_tools.py` to execute the self-test.
"""
import math
from statistics import NormalDist, mean, pstdev, stdev

EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


# ---------- position sizing ----------

def kelly_binary(p: float, b: float) -> float:
    """Kelly fraction for a bet paying `b` per 1 staked, win probability `p`.
    f* = p - (1 - p) / b. A negative result means no edge."""
    if not 0 <= p <= 1 or b <= 0:
        raise ValueError("need 0 <= p <= 1 and b > 0")
    return p - (1 - p) / b


def kelly_continuous(mu: float, r: float, sigma: float) -> float:
    """Kelly leverage for a continuously traded asset: f* = (mu - r) / sigma^2.
    mu, r and sigma are annualised."""
    if sigma <= 0:
        raise ValueError("sigma must be > 0")
    return (mu - r) / sigma ** 2


def fractional_kelly(full_kelly: float, fraction: float = 0.5) -> float:
    """Scale full Kelly down. Half-Kelly keeps about 75% of the growth with
    about half the volatility."""
    return full_kelly * fraction


def vol_target_weight(returns, target_vol: float = 0.10, periods: int = 252,
                      max_leverage: float = 3.0) -> float:
    """Volatility targeting: w = target / realised vol, capped at max_leverage."""
    realised = stdev(returns) * math.sqrt(periods)
    if realised == 0:
        return max_leverage
    return min(target_vol / realised, max_leverage)


def paper_position_size(equity: float, entry: float, stop: float,
                        risk_fraction: float = 0.01) -> int:
    """Shares to buy so that hitting the stop loses `risk_fraction` of equity.
    Returns 0 if the inputs make no sense."""
    per_share_risk = abs(entry - stop)
    if equity <= 0 or per_share_risk <= 0 or not 0 < risk_fraction <= 1:
        return 0
    return int((equity * risk_fraction) // per_share_risk)


# ---------- backtest checks ----------

def _moments(r):
    """Return (sharpe per period, skew, kurtosis) using population moments,
    matching scipy's defaults."""
    m = mean(r)
    s = pstdev(r)
    if s == 0:
        return 0.0, 0.0, 3.0
    z = [(x - m) / s for x in r]
    g3 = mean(v ** 3 for v in z)
    g4 = mean(v ** 4 for v in z)
    return m / stdev(r), g3, g4


def probabilistic_sharpe(returns, sr_benchmark: float = 0.0) -> float:
    """PSR: probability the true Sharpe beats `sr_benchmark`.
    Sharpe values are per period, not annualised."""
    n = len(returns)
    sr, g3, g4 = _moments(returns)
    denom = math.sqrt(1 - g3 * sr + (g4 - 1) / 4 * sr ** 2)
    return _N.cdf((sr - sr_benchmark) * math.sqrt(n - 1) / denom)


def expected_max_sharpe(n_trials: int, sr_variance: float) -> float:
    """Expected best Sharpe out of n_trials when the true Sharpe is zero."""
    if n_trials < 2:
        return 0.0
    return math.sqrt(sr_variance) * (
        (1 - EULER_GAMMA) * _N.inv_cdf(1 - 1 / n_trials)
        + EULER_GAMMA * _N.inv_cdf(1 - 1 / (n_trials * math.e)))


def deflated_sharpe(returns, n_trials: int, sr_variance: float) -> float:
    """DSR: PSR against the best-of-N luck benchmark. Use it when you tested
    many variants and kept the best one. sr_variance is the variance of the
    per-period Sharpe ratios across those trials."""
    return probabilistic_sharpe(returns, expected_max_sharpe(n_trials, sr_variance))


# ---------- self-test ----------

if __name__ == "__main__":
    import random

    assert abs(kelly_binary(0.6, 1.0) - 0.2) < 1e-12
    assert abs(kelly_continuous(0.10, 0.02, 0.20) - 2.0) < 1e-12
    assert vol_target_weight([0.01, -0.01] * 50, 0.10, 252, 3.0) <= 3.0

    random.seed(1)
    zero_edge = [random.gauss(0, 0.01) for _ in range(500)]
    assert abs(probabilistic_sharpe(zero_edge, 0.0) - 0.5) < 0.5  # roughly coin-flip on noise
    sr, _, _ = _moments(zero_edge)
    assert abs(probabilistic_sharpe(zero_edge, sr) - 0.5) < 1e-9  # benchmark = own Sharpe -> 0.5

    assert deflated_sharpe(zero_edge, 1, 0.01) >= 0.0
    assert expected_max_sharpe(1, 0.01) == 0.0

    assert paper_position_size(10_000, 10.0, 9.5, 0.01) == 200  # $100 risk / $0.50 per share
    print("risk_tools self-test passed")
