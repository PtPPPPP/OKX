import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from app.market.daily_public import DailyPublicClient
from scripts import fetch_factor_panel as source
from scripts import mine_spot_factors as study


def test_public_pages_are_complete_sorted_and_reusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    times = source.STAMPS[:3]
    monkeypatch.setattr(source, "STAMPS", times)
    monkeypatch.setattr(source, "END", times[-1])
    monkeypatch.setattr(source, "CACHE", tmp_path)
    rows = [
        [str(int(t.timestamp() * 1000)), "10", "12", "9", "11", "3", "32", "32", "1"] for t in times
    ]
    cursors = []

    def handle(req: httpx.Request) -> httpx.Response:
        assert req.url.path == source.ENDPOINT and req.url.params["bar"] == "6Hutc"
        cursors.append(int(req.url.params["after"]))
        page = rows[2:0:-1] if len(cursors) == 1 else rows[:1]
        return httpx.Response(200, json={"code": "0", "data": page})

    client = DailyPublicClient(
        httpx.Client(transport=httpx.MockTransport(handle)), sleep=lambda _: None
    )
    try:
        source.fetch(client, "ETH-USDT")
        source.fetch(client, "ETH-USDT")
    finally:
        client.close()
    assert cursors == [int(rows[2][0]) + 1, int(rows[1][0])]
    path = tmp_path / "ETH-USDT.json"
    assert json.loads(path.read_bytes())["rows"] == rows
    raw = json.loads(path.read_bytes())
    raw["rows"][0][8] = "0"
    path.write_text(json.dumps(raw), encoding="utf8")
    with pytest.raises(ValueError, match="unconfirmed candle"):
        source.load_series(path, "ETH-USDT")


def test_boundary_ties_split_available_capital() -> None:
    scores = np.array([[3, 2, 1, 1, 0], [1, 1, 1, 1, 1]], dtype=float)
    weights = study.top_weights(scores)
    np.testing.assert_allclose(weights[0], [1 / 3, 1 / 3, 1 / 6, 1 / 6, 0])
    np.testing.assert_allclose(weights[1], 1 / 5)


def test_fees_on_drift_rebalance_and_final_liquidation() -> None:
    weights = np.full((2, 2), 0.5)
    asset_returns = np.array([[1.0, 0.0], [0.0, 0.0]])
    buy = 1.001 * 1.0005 - 1
    sell = 1 - 0.999 * 0.9995
    # After the first week holdings drift to 2/3 and 1/3. Solve the cash budget:
    # q = 1 - sell * (2/3 - q/2) - buy * (q/2 - 1/3).
    q = (1 + buy / 3 - 2 * sell / 3) / (1 + (buy - sell) / 2)
    replay = study.replay(weights, asset_returns)
    assert 1 + replay.net == pytest.approx(1.5 * q * (1 - sell) / (1 + buy))
    assert replay.legs == 6
    assert study.replay(weights, asset_returns, 0).net == pytest.approx(0.5)


def test_weekly_signal_precedes_entry_and_labels_use_next_monday_open() -> None:
    entry = source.STAMPS.index(study.TRAIN)
    exit_idx = entry + study.WEEK
    rng = np.random.default_rng(4)
    close = np.exp(rng.normal(0, 0.02, (exit_idx + 1, len(source.ASSETS))).cumsum(axis=0))
    bars = np.stack([close, close * 1.01, close * 0.99, close, close * 3, close * 4], axis=2)
    p = study.weekly_panel(bars, study.TRAIN, source.STAMPS[exit_idx])
    np.testing.assert_allclose(p.scores[0, 0], 1 - close[entry - 1] / close[entry - 1 - study.WEEK])
    np.testing.assert_allclose(1 + p.returns[0], close[exit_idx] / close[entry])
    bars[entry:, :, 1:] *= 2
    bars[exit_idx, :, 0] *= 3
    changed = study.weekly_panel(bars, study.TRAIN, source.STAMPS[exit_idx])
    np.testing.assert_equal(p.scores, changed.scores)
    np.testing.assert_allclose(1 + changed.returns, 3 * (1 + p.returns))


def test_frozen_reversal_uses_preceding_close_and_disjoint_open_returns() -> None:
    bars = np.ones((6, len(source.ASSETS), 6))
    bars[:, :, 0] = np.array([10, 10, 10, 12, 9, 10])[:, None]
    bars[:, :, 3] = np.array([100, 99, 99, 98, 103, 104])[:, None]
    result = study.transfer(bars, source.STAMPS[2], source.STAMPS[5])
    assets = result["assets"]
    assert isinstance(assets, dict)
    eth = assets["ETH-USDT"]
    assert eth["round_trips"] == 2
    assert eth["trigger_windows"] == 2
    assert eth["gross"] == pytest.approx(1.2 * 10 / 9 - 1)
