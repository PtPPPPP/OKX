"""Historical spot factor screen. First run scripts.fetch_factor_panel, then this module."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from scripts.fetch_factor_panel import ASSETS, CACHE, END, ROOT, STAMPS, Array, load_series
from scripts.mine_btc_factors import net_return, rank_ic

OUT = ROOT / "artifacts/spot_factor_screen_20261127"
# All split points are UTC Mondays. A label may end exactly at its split boundary.
TRAIN = datetime(2023, 1, 2, tzinfo=UTC)
VALID = datetime(2025, 8, 18, tzinfo=UTC)
TEST = datetime(2026, 4, 6, tzinfo=UTC)
PERIODS = {"train": (TRAIN, VALID), "validation": (VALID, TEST), "holdout": (TEST, END)}
WEEK = 28  # UTC six-hour bars
TOP = 3
THRESHOLD = 0.00617723192262047  # From the preceding BTC training sample.
FACTORS = (
    "reversal_7d",
    "momentum_28d_skip_7d",
    "low_vol_28d",
    "low_downside_beta_28d",
    "volume_weighted_close_location_7d",
    "relative_quote_volume_7d",
)
BOOTSTRAP_SEED = 20261127


def weekly_scores(history: Array) -> Array:
    """Input axes: 113 *completed* 6H bars, assets, OHLCV/quote volume."""
    high, low, close, quote = (history[:, :, i] for i in (1, 2, 3, 5))
    log_ret = np.diff(np.log(close), axis=0)
    btc = log_ret[:, 0]
    down = btc < 0
    if np.count_nonzero(down) < 2 or np.var(btc[down]) <= 0:
        raise ValueError("Insufficient downside variation for BTC beta")
    market_down = btc[down] - btc[down].mean()
    beta = market_down @ log_ret[down] / (market_down @ market_down)
    span = high[-WEEK:] - low[-WEEK:]
    location = np.divide(
        2 * close[-WEEK:] - high[-WEEK:] - low[-WEEK:],
        span,
        out=np.zeros_like(span),
        where=span > 0,
    )
    recent_quote = quote[-WEEK:]
    older_quote = quote[-4 * WEEK : -WEEK].mean(axis=0)
    if np.any(recent_quote.sum(axis=0) <= 0) or np.any(older_quote <= 0):
        raise ValueError("No volume in factor window")
    return np.array(
        [
            1 - close[-1] / close[-1 - WEEK],
            close[-1 - WEEK] / close[-1 - 4 * WEEK] - 1,
            -log_ret.std(axis=0),
            -beta,
            (location * recent_quote).sum(axis=0) / recent_quote.sum(axis=0),
            recent_quote.mean(axis=0) / older_quote - 1,
        ]
    )


def top_weights(scores: Array) -> Array:
    """Allocate the remaining slots equally among exact ties at the cutoff."""
    cutoff = np.partition(scores, -TOP, axis=1)[:, -TOP, None]
    above, tied = scores > cutoff, scores == cutoff
    slots = TOP - above.sum(axis=1, keepdims=True)
    weights: Array = (above + tied * slots / tied.sum(axis=1, keepdims=True)) / TOP
    return weights


@dataclass
class Replay:
    returns: Array
    traded: float
    legs: int

    @property
    def net(self) -> float:
        return float(np.prod(1 + self.returns) - 1)

    @property
    def drawdown(self) -> float:
        wealth = np.r_[1.0, np.cumprod(1 + self.returns)]
        return float(np.max(1 - wealth / np.maximum.accumulate(wealth)))


def replay(weights: Array, asset_returns: Array, cost_scale: float = 1.0) -> Replay:
    """Self-financing, unlevered target weights, marked at weekly opens; ends in cash."""
    fee, slip = 0.001 * cost_scale, 0.0005 * cost_scale
    buy_cost = (1 + fee) * (1 + slip) - 1
    sell_cost = 1 - (1 - fee) * (1 - slip)
    current = np.zeros(weights.shape[1])
    growth = np.empty(len(weights))
    traded = 0.0
    legs = 0
    for i, (target, future) in enumerate(zip(weights, asset_returns, strict=True)):
        # Target NAV is reduced by the cost of changing the drifted holdings.
        post_cost = 1.0
        for _ in range(8):
            delta = target * post_cost - current
            post_cost = 1 - buy_cost * delta.clip(min=0).sum() + sell_cost * delta.clip(max=0).sum()
        delta = target * post_cost - current
        traded += float(abs(delta).sum())
        legs += int(np.count_nonzero(abs(delta) > 1e-12))
        marked = target * (1 + future)
        market_growth = marked.sum()
        growth[i] = post_cost * market_growth
        current = marked / market_growth
    growth[-1] *= 1 - sell_cost
    return Replay(growth - 1, traded + 1, legs + int(np.count_nonzero(current)))


def block_interval(series: Array) -> list[float]:
    """95% interval on the mean using a paired circular bootstrap, four weeks/block."""
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    n = len(series)
    starts = rng.integers(n, size=(5000, (n + 3) // 4, 1))
    indices = ((starts + np.arange(4)) % n).reshape(5000, -1)[:, :n]
    return [float(x) for x in np.quantile(series[indices].mean(axis=1), [0.025, 0.975])]


@dataclass
class WeeklyPanel:
    entry: list[str]
    end: str
    scores: Array
    returns: Array


def weekly_panel(data: Array, start: datetime, end: datetime) -> WeeklyPanel:
    indices = [
        i
        for i, t in enumerate(STAMPS[:-WEEK])
        if t.weekday() == 0 and t.hour == 0 and start <= t and STAMPS[i + WEEK] <= end
    ]
    scores = np.array([weekly_scores(data[i - 4 * WEEK - 1 : i]) for i in indices])
    opens = data[:, :, 0]
    returns = opens[np.array(indices) + WEEK] / opens[indices] - 1
    return WeeklyPanel(
        [STAMPS[i].isoformat() for i in indices],
        STAMPS[indices[-1] + WEEK].isoformat(),
        scores,
        returns,
    )


def factor_statistics(
    scores: Array, returns: Array, ic: Array, benchmark: Replay, double_benchmark: Replay
) -> dict[str, object]:
    weights = top_weights(scores)
    net = replay(weights, returns)
    active = net.returns - benchmark.returns
    return {
        "ic": float(ic.mean()),
        "ic_ci95": block_interval(ic),
        "mean_active_weekly": float(active.mean()),
        "active_weekly_ci95": block_interval(active),
        "gross": replay(weights, returns, 0).net,
        "net": net.net,
        "excess_pp": (net.net - benchmark.net) * 100,
        "double_cost_excess_pp": (replay(weights, returns, 2).net - double_benchmark.net) * 100,
        "weekly_close_max_drawdown": net.drawdown,
        "traded_nav_per_week": net.traded / len(scores),
        "trade_legs": net.legs,
        "weeks_beating_benchmark": int((active > 0).sum()),
        "weekly_net_returns": net.returns.tolist(),
        "weekly_weights": weights.tolist(),
    }


def transfer(data: Array, start: datetime, end: datetime) -> dict[str, object]:
    first, last = STAMPS.index(start), STAMPS.index(end)
    opens, closes = data[:, :, 0], data[:, :, 3]
    score = 1 - closes[first - 1 : last - 1] / closes[first - 2 : last - 2]
    returns = opens[first + 1 : last + 1] / opens[first:last] - 1
    assets = {}
    for j, asset in enumerate(ASSETS):
        held = (score[:, j] >= THRESHOLD).astype(float)
        future = returns[:, j]
        assets[asset] = {
            "ic": rank_ic(score[:, j], future),
            "trigger_windows": int(held.sum()),
            "round_trips": int((np.diff(held, prepend=0) > 0).sum()),
            "gross": net_return(held, future, 0),
            "net": net_return(held, future),
            "double_cost": net_return(held, future, 2),
            "buy_hold_net": net_return(np.ones_like(held), future),
        }
    return {
        "windows": len(score),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "assets": assets,
    }


def study() -> dict[str, object]:
    loaded = [load_series(CACHE / f"{asset}.json", asset) for asset in ASSETS]
    data = np.stack([bars for bars, _ in loaded], axis=1)
    report: dict[str, object] = {
        "exchange": "OKX SPOT, 6Hutc",
        "assets": ASSETS,
        "first_bar": STAMPS[0].isoformat(),
        "last_bar": END.isoformat(),
        "bars_per_asset": len(STAMPS),
        "sha256": dict(zip(ASSETS, (digest for _, digest in loaded), strict=True)),
        "reversal_threshold": THRESHOLD,
        "fee": 0.001,
        "slippage": 0.0005,
        "top_k": TOP,
        "selection": "highest mean cross-sectional weekly rank IC in train",
        "bootstrap": {"draws": 5000, "block_weeks": 4, "seed": BOOTSTRAP_SEED},
    }
    weekly = {}
    transfer_stats = {}
    winner = ""
    training_mix: Array | None = None
    for part, (start, end) in PERIODS.items():
        panel = weekly_panel(data, start, end)
        returns = panel.returns
        equal = np.full_like(returns, 1 / len(ASSETS))
        benchmark = replay(equal, returns)
        double_benchmark = replay(equal, returns, 2)
        factors = {}
        means = []
        for i, name in enumerate(FACTORS):
            scores = panel.scores[:, i]
            ic = np.array([rank_ic(s, r) for s, r in zip(scores, returns, strict=True)])
            factors[name] = factor_statistics(scores, returns, ic, benchmark, double_benchmark)
            means.append(float(ic.mean()))
        if part == "train":
            winner = FACTORS[int(np.argmax(means))]
            report["train_winner"] = winner
            training_mix = top_weights(panel.scores[:, FACTORS.index(winner)]).mean(axis=0)
            report["winner_training_mean_weights"] = training_mix.tolist()
        weekly[part] = {
            "week_starts": panel.entry,
            "last_exit": panel.end,
            "benchmark_net": benchmark.net,
            "btc_buy_hold_net": net_return(np.ones(len(returns)), returns[:, 0]),
            "benchmark_double_cost": double_benchmark.net,
            "benchmark_weekly_close_max_drawdown": benchmark.drawdown,
            "benchmark_weekly_net_returns": benchmark.returns.tolist(),
            "factors": factors,
        }
        # Diagnostic control: static targets known only after the end of training.
        if part != "train" and training_mix is not None:
            fixed = replay(np.broadcast_to(training_mix, returns.shape), returns)
            weekly[part]["fixed_training_mix_net"] = fixed.net
        if part == "holdout":
            # Rank and trade again with each asset deleted. BTC remains the beta reference.
            selected = panel.scores[:, FACTORS.index(winner)]
            omissions = {}
            for j, asset in enumerate(ASSETS):
                rest = np.delete(returns, j, axis=1)
                tilted = replay(top_weights(np.delete(selected, j, axis=1)), rest)
                base = replay(np.full_like(rest, 1 / rest.shape[1]), rest)
                omissions[asset] = (tilted.net - base.net) * 100
            report["winner_holdout_excess_pp_excluding_asset"] = omissions
        transfer_stats[part] = transfer(data, start, end)
    # This interval also postdates the last BTC candle in the previous study.
    transfer_stats["after_previous_btc_data"] = transfer(
        data, datetime(2026, 10, 15, tzinfo=UTC), END
    )
    report["weekly"] = weekly
    report["reversal_6h"] = transfer_stats
    return report


def main(output: Path = OUT / "results.json") -> None:
    result = json.dumps(study(), ensure_ascii=False, allow_nan=False, indent=2)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(result + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
