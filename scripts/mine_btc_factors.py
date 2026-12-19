"""Offline BTC-USDT 1h factor study. Run with python -m scripts.mine_btc_factors."""

import csv
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

Array = NDArray[np.float64]
ROOT = Path(__file__).resolve().parents[1] / "data/research/rebuilt_v1"
FACTORS = [
    "momentum_24h",
    "reversal_6h",
    "vwap_discount_24h",
    "low_volatility_24h",
    "downside_wick_6h",
    "signed_volume_24h",
]
VALIDATION = datetime(2025, 8, 13, tzinfo=UTC)
HOLDOUT = datetime(2026, 8, 13, tzinfo=UTC)


def load() -> tuple[list[datetime], Array, dict[str, str]]:
    times: list[datetime] = []
    values = []
    hashes = {}
    for part in ("historical", "historical_oos"):
        path = ROOT / part / "normalized/candles.csv"
        hashes[part] = hashlib.sha256(path.read_bytes()).hexdigest()
        with path.open(encoding="utf-8", newline="") as source:
            for row in csv.DictReader(source):
                if (row["instrument"], row["bar"], row["confirm"]) != ("BTC-USDT", "1h", "1"):
                    raise ValueError("Unexpected instrument, interval or confirmation")
                stamp = datetime.fromisoformat(row["timestamp"])
                if stamp.utcoffset() != timedelta(0) or (
                    times and stamp - times[-1] != timedelta(hours=1)
                ):
                    raise ValueError(f"Invalid UTC hourly clock at {stamp}")
                times.append(stamp)
                values.append(
                    [
                        float(row[k])
                        for k in ("open", "high", "low", "close", "volume", "volume_quote")
                    ]
                )
    data = np.array(values)
    o, h, low, c, v, q = data.T
    if (
        not np.isfinite(data).all()
        or (low <= 0).any()
        or (v < 0).any()
        or (q < 0).any()
        or (low > np.minimum(o, c)).any()
        or (h < np.maximum(o, c)).any()
    ):
        raise ValueError("Invalid OHLCV")
    return times, data, hashes


def features(history: Array) -> list[float]:
    """25 bars ending at the signal close. Positive always means more bullish."""
    o, high, low, c, v, q = history.T
    daily_volume = v[1:].sum()
    if daily_volume <= 0:
        raise ValueError("No volume in factor window")
    amplitude = (high[-6:] - low[-6:]).sum()
    wick = (np.minimum(o[-6:], c[-6:]) - low[-6:]).sum()
    signed_volume = np.dot(np.sign(c[1:] - o[1:]), v[1:])
    return [
        c[-1] / c[0] - 1,
        1 - c[-1] / c[-7],
        q[1:].sum() / daily_volume / c[-1] - 1,
        -np.std(np.diff(np.log(c))),
        wick / amplitude if amplitude else 0.0,
        signed_volume / daily_volume,
    ]


def ranks(x: Array) -> Array:
    _, index, counts = np.unique(x, return_inverse=True, return_counts=True)
    return (np.cumsum(counts) - (counts - 1) / 2)[index]


def rank_ic(x: Array, returns: Array) -> float:
    return float(np.corrcoef(ranks(x), ranks(returns))[0, 1])


def net_return(held: Array, returns: Array, scale: float = 1.0) -> float:
    # Cash or fully invested. Consecutive long windows share a single position.
    entries = int(np.count_nonzero(np.diff(held, prepend=0) > 0))
    fee, slip = 0.001 * scale, 0.0005 * scale
    round_trip = (1 - slip) * (1 - fee) / ((1 + slip) * (1 + fee))
    return float(np.prod(1 + held * returns) * round_trip**entries - 1)


def study() -> dict[str, object]:
    times, data, hashes = load()
    rows: dict[str, list[list[float]]] = {k: [] for k in ("train", "validation", "holdout")}
    for entry in range(25, len(times) - 6):
        start, end = times[entry], times[entry + 6]
        if start.hour % 6 or any(start < cut <= end for cut in (VALIDATION, HOLDOUT)):
            continue
        part = "train" if start < VALIDATION else "validation" if start < HOLDOUT else "holdout"
        signal = features(data[entry - 25 : entry])
        rows[part].append([*signal, data[entry + 6, 0] / data[entry, 0] - 1])

    train = np.array(rows["train"])
    bounds = np.quantile(train[:, :-1], [0.2, 0.8], axis=0)
    # Select one candidate by training Spearman IC, never change its direction.
    train_ic = [rank_ic(x, train[:, -1]) for x in train[:, :-1].T]
    result: dict[str, object] = {
        "csv_sha256": hashes,
        "bars": len(data),
        "train_ic_winner": FACTORS[int(np.argmax(train_ic))],
    }
    for part, samples in rows.items():
        matrix = np.array(samples)
        returns = matrix[:, -1]
        metrics = {}
        for i, factor in enumerate(FACTORS):
            score = matrix[:, i]
            bottom, top = score <= bounds[0, i], score >= bounds[1, i]
            held = top.astype(float)
            metrics[factor] = {
                "ic": rank_ic(score, returns),
                "upper_threshold": bounds[1, i],
                "top_n": int(top.sum()),
                "bottom_n": int(bottom.sum()),
                "top_bps": float(returns[top].mean() * 10000),
                "bottom_bps": float(returns[bottom].mean() * 10000),
                "entries": int(np.count_nonzero(np.diff(held, prepend=0) > 0)),
                "gross": net_return(held, returns, 0),
                "net": net_return(held, returns),
                "double_cost": net_return(held, returns, 2),
            }
        result[part] = {
            "windows": len(samples),
            "buy_hold_net": net_return(np.ones_like(returns), returns),
            "factors": metrics,
        }
    return result


if __name__ == "__main__":
    print(json.dumps(study(), indent=2, allow_nan=False))
