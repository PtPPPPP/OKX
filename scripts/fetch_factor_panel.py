"""Cache the fixed OKX public spot panel for scripts.mine_spot_factors."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from numpy.typing import NDArray

from app.exchange.okx_models import parse_candle
from app.market.daily_public import DailyPublicClient
from app.market.historical_data import normalize_candles

Array = NDArray[np.float64]
ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data/research/spot_factors_6h_20261127"
ASSETS = tuple(
    f"{base}-USDT"
    for base in (
        "BTC",
        "ETH",
        "SOL",
        "XRP",
        "DOGE",
        "ADA",
        "LTC",
        "LINK",
        "BCH",
        "DOT",
        "AVAX",
        "UNI",
    )
)
START = datetime(2022, 12, 1, tzinfo=UTC)
END = datetime(2026, 11, 27, tzinfo=UTC)  # Inclusive last confirmed 6H open used for exit pricing.
STEP = timedelta(hours=6)
STAMPS = tuple(START + i * STEP for i in range((END - START) // STEP + 1))
ENDPOINT = "/api/v5/market/history-candles"


def load_series(path: Path, asset: str) -> tuple[Array, str]:
    raw = path.read_bytes()
    doc = json.loads(raw)
    if (doc["instrument"], doc["bar"], doc["endpoint"]) != (asset, "6Hutc", ENDPOINT):
        raise ValueError(f"Unexpected market data in {path}")
    rows = doc["rows"]
    if len(rows) != len(STAMPS) or any(len(row) != 9 or row[8] != "1" for row in rows):
        raise ValueError(f"{asset}: wrong row count, schema or unconfirmed candle")
    candles = normalize_candles((parse_candle(row) for row in rows), bar="6h")
    if tuple(c.timestamp for c in candles) != STAMPS:
        raise ValueError(f"{asset}: incomplete UTC grid")
    data = np.array([[float(row[i]) for i in (1, 2, 3, 4, 5, 7)] for row in rows])
    if not np.isfinite(data).all() or (data[:, 5] < 0).any():
        raise ValueError(f"{asset}: invalid price or quote volume")
    return data, hashlib.sha256(raw).hexdigest()


def fetch(client: DailyPublicClient, asset: str) -> None:
    path = CACHE / f"{asset}.json"
    if path.exists():
        load_series(path, asset)
        return
    first = int(START.timestamp() * 1000)
    cursor = int(END.timestamp() * 1000) + 1
    rows: list[list[str]] = []
    while cursor > first:
        page = client.get(
            ENDPOINT,
            {
                "instId": asset,
                "bar": "6Hutc",
                "limit": "300",
                "after": str(cursor),
            },
        )
        if not page or any(not isinstance(row, list) or len(row) != 9 for row in page):
            raise ValueError(f"{asset}: incomplete page before {cursor}")
        stamps = [int(row[0]) for row in page]
        if max(stamps) >= cursor or len(stamps) != len(set(stamps)):
            raise ValueError(f"{asset}: overlapping or duplicate page")
        rows.extend(row for row in page if int(row[0]) >= first)
        cursor = min(stamps)
    rows.sort(key=lambda row: int(row[0]))
    payload = {"instrument": asset, "bar": "6Hutc", "endpoint": ENDPOINT, "rows": rows}
    CACHE.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=CACHE, suffix=".tmp", delete=False) as temp:
        temp_path = Path(temp.name)
        temp.write(json.dumps(payload, separators=(",", ":")).encode())
    try:
        load_series(temp_path, asset)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    public = DailyPublicClient()
    try:
        for symbol in ASSETS:
            fetch(public, symbol)
            print(f"{symbol}: verified {len(STAMPS)} confirmed UTC bars", flush=True)
    finally:
        public.close()
