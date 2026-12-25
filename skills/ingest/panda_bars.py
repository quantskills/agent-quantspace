"""Today's intraday bars from PandaData, while the market is open.

PandaData's minute endpoints serve the running trading day: on 2026-12-25 a 1-minute bar
appeared two to four seconds after its end. They have a bar for every minute, also when
nobody traded (volume 0 at the last price), and for a suspended stock. A futures night
session belongs to the next trading day and is asked for by that trading date.

Every bar that ends after ``now`` is dropped, so callers only see finished bars. A symbol
PandaData has no bar of yet is simply absent, which is not an error: the bar is late. A
failed request is an error of every symbol in it, and no other source steps in.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from .intraday import COLUMNS, IntradayBars, instrument_kind
from .panda_data import LIVE_REQUEST_SECONDS, MINUTE_FREQUENCIES

# History bars are stored as ``pandadata``; the intraday ones keep their own name so that the
# next refresh can compare the two.
SOURCE = "pandadata_intraday"
TIMEZONE = ZoneInfo("Asia/Shanghai")
SYMBOL_TYPES = {"stock": "stock", "etf": "fund", "future": "future", "index": "index"}
# A full day of 1-minute bars of this many symbols stays inside one response.
SYMBOLS_PER_REQUEST = 80
# Without a trading date, the running one is looked for this far ahead: a night session
# belongs to the next trading day, which may be a holiday away.
DAYS_AHEAD = 12


def live_client() -> Any:
    """A PandaData client that sends a request again when the server stays silent."""
    from skills.ingest import PandaDataClient

    client = PandaDataClient()
    client.request_seconds = LIVE_REQUEST_SECONDS
    return client


def check_request(symbols: Iterable[str], frequency: str) -> None:
    """Raise ``ValueError`` for what PandaData's minute endpoints do not serve."""
    if frequency not in MINUTE_FREQUENCIES:
        raise ValueError(
            f"PandaData has no {frequency} bars, only {', '.join(MINUTE_FREQUENCIES)}; "
            "use one of these"
        )
    kinds = {symbol: instrument_kind(symbol) for symbol in symbols}
    beijing = [symbol for symbol in kinds if symbol.upper().endswith(".BJ")]
    if beijing:
        raise ValueError(f"PandaData has no Beijing Stock Exchange bars: {', '.join(beijing)}")
    for symbol, kind in kinds.items():
        if kind not in SYMBOL_TYPES:
            raise ValueError(f"PandaData has no intraday bars of {symbol}")
        if "_" in symbol:
            raise ValueError(
                f"{symbol} is a continuous contract; resolve it to the actual contract first"
            )
    indexes = [symbol for symbol, kind in kinds.items() if kind == "index"]
    if indexes and frequency != "1m":
        raise ValueError(f"PandaData has only 1m bars of indexes: {', '.join(indexes)}")


def _normalize(raw: pd.DataFrame) -> pd.DataFrame:
    def number(name: str) -> pd.Series:
        if name not in raw:
            return pd.Series(float("nan"), index=raw.index)
        return pd.to_numeric(raw[name], errors="coerce").astype(float)

    frame = pd.DataFrame(
        {
            "symbol": raw["symbol"].astype(str),
            "eob": pd.to_datetime(raw["datetime"]),
            **{
                name: number(name)
                for name in ("open", "high", "low", "close", "volume", "amount", "open_interest")
            },
            "source": SOURCE,
        }
    )
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    return frame.drop_duplicates(["symbol", "eob"], keep="last")[COLUMNS]


def fetch_panda_bars(
    symbols: Iterable[str],
    frequency: str = "5m",
    *,
    now: datetime | None = None,
    trading_date: date | None = None,
    client: Any = None,
) -> IntradayBars:
    """Finished bars of one trading day, unadjusted and labelled by their end.

    ``trading_date`` defaults to the running trading day: today, or the next one once its
    night session has begun. ``now`` (default: the current Asia/Shanghai time) decides which
    bars have finished. Raises ``ValueError`` for a request PandaData does not serve
    (:func:`check_request`); a request that fails is reported in ``errors``, one
    without an answer in time in ``unanswered``. ``client``
    defaults to :func:`live_client`, which bounds the wait for an answer.
    """
    wanted = list(dict.fromkeys(symbols))
    check_request(wanted, frequency)
    now = now or datetime.now(TIMEZONE)
    as_of = now.astimezone(TIMEZONE).replace(tzinfo=None) if now.tzinfo else now
    if client is None:
        client = live_client()
    first = trading_date or as_of.date()
    last = trading_date or first + timedelta(DAYS_AHEAD)
    groups: dict[str, list[str]] = {}
    for symbol in wanted:
        groups.setdefault(SYMBOL_TYPES[instrument_kind(symbol)], []).append(symbol)
    frames, errors, unanswered = [], {}, {}
    for symbol_type, members in groups.items():
        for start in range(0, len(members), SYMBOLS_PER_REQUEST):
            batch = members[start : start + SYMBOLS_PER_REQUEST]
            try:
                raw = client.fetch_market_min_data(
                    batch,
                    first.strftime("%Y%m%d"),
                    last.strftime("%Y%m%d"),
                    symbol_type=symbol_type,
                    frequency=frequency,
                )
                if raw is not None and not raw.empty:
                    frames.append(_normalize(raw))
            except TimeoutError as exc:
                unanswered.update(dict.fromkeys(batch, str(exc)))
            except Exception as exc:  # noqa: BLE001 - reported per symbol
                message = f"{type(exc).__name__}: {str(exc)[:300]}"
                errors.update(dict.fromkeys(batch, message))
    bars = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS)
    late = bars["eob"] > pd.Timestamp(as_of)
    unfinished = bars.loc[late, "symbol"].value_counts()
    bars = bars[~late].sort_values(["symbol", "eob"]).reset_index(drop=True)
    return IntradayBars(
        bars=bars,
        frequency=frequency,
        as_of=as_of,
        codes={symbol: symbol for symbol in wanted},
        errors=errors,
        unfinished={symbol: int(unfinished.get(symbol, 0)) for symbol in wanted},
        unanswered=unanswered,
    )


__all__ = ["SOURCE", "check_request", "fetch_panda_bars", "live_client"]
