"""Daily strategies go live at 14:50 of the trading day, with the 14:50 price as the close.

A daily strategy does not wait for the close and trade the next morning: the night session
moves prices before then. Its live run signals and trades at 14:50, and the day's bar is
the 1-minute bars of the trading day up to 14:50: the first bar's open, the highest high,
the lowest low, the 14:50 close, the summed volume. The history is PandaData's daily bars
up to the previous trading day. Stocks and funds are backward-adjusted with today's factor;
a futures continuous symbol takes the bars of the contract PandaData names dominant for the
day and is never adjusted. The backtest that matches trades at the close of the signal day
(``trade_at="close", signal_lag=0``).

A workflow loads its bars with :func:`load_daily_bars` and hands
``bars.inputs(target_weights(bars.close))`` (or ``target_weights(bars.panel)``) to
``daily_main``. Until every symbol's cut-off bar is there, :func:`load_daily_bars` raises
:class:`DailyNotReady`, which the run reports as ``stale`` so the next time tries again.

Where today's 1-minute bars come from is decided symbol by symbol
(:func:`skills.ingest.intraday.resolve_sources`): PandaData for stocks, ETFs and futures,
Sina for LOFs, unless the run or the workflow names a source. A fund's ex-date is read from
Sina's quote whatever the source (:func:`_fund_pre_closes`); stocks and futures never ask Sina
by default. PandaData has a bar for every
minute, so its 14:50 bar is simply waited for. Sina leaves out minutes without trades and,
for futures, the night session's opening auction and part of the volume.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from skills.ingest.intraday import SOURCE_NAMES, fetch_bars, resolve_sources

from .history import (
    BAR_FIELDS,
    adjustment_factors,
    close_table,
    contract_multipliers,
    daily_bars,
    dominant_contracts,
    today_factors,
)
from .runner import DataNotReady, LiveInputs
from .spec import Instrument

# The bar whose close stands in for the day's close, and the scheduled run times after it.
CUTOFF = time(14, 50)
# Futures orders of a daily run go out between the cut-off and the end of the day session.
DAY_CLOSE = time(15, 0)
RUN_TIMES = ("14:51", "14:53", "14:55")
ZONE = ZoneInfo("Asia/Shanghai")
# A trading day's bars end after the previous trading day's day session, which ends by then.
SESSION_GAP = time(15, 30)
# The run's --intraday-source, set by daily_main; it wins over the source a workflow passes.
INTRADAY_SOURCE: ContextVar[str | None] = ContextVar("intraday_source", default=None)
# A source's symbols are named in the message up to this many, counted beyond.
NAMED_SYMBOLS = 5


def _now() -> datetime:
    """The current Shanghai time, naive; tests replace it."""
    return datetime.now(ZONE).replace(tzinfo=None)


class DailyNotReady(DataNotReady):
    """Today's cut-off price is not available yet; the run is ``stale`` and retried."""


def _named(symbols: Sequence[str]) -> str:
    return "、".join(symbols) if len(symbols) <= NAMED_SYMBOLS else f"{len(symbols)} 个标的"


@dataclass(frozen=True)
class DailyBars:
    """Daily bars whose last day is the trading day at the cut-off.

    ``panel`` is the signal panel, ``(symbol, eob)`` by open, high, low, close, volume, the
    research store's layout (backward-adjusted for stocks and funds unless the loader was
    asked for ``adjust="none"``); ``raw_panel`` the same unadjusted, of the traded contract
    for futures. ``close`` and ``raw_close`` are their closes as eob by symbol tables, the
    requested symbols in order.
    """

    panel: pd.DataFrame
    raw_panel: pd.DataFrame
    symbols: tuple[str, ...]
    cutoff: datetime
    contracts: dict[str, str] = field(default_factory=dict)
    multipliers: dict[str, float] = field(default_factory=dict)
    factors: dict[str, float] = field(default_factory=dict)
    suspended: tuple[str, ...] = ()
    # Funds whose ex-date check used the previous close of Sina's quote.
    sina_pre_close: tuple[str, ...] = ()
    # Where each symbol's 1-minute bars of today came from: pandadata, akshare or tqsdk.
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def close(self) -> pd.DataFrame:
        return close_table(self.panel, self.symbols)

    @property
    def raw_close(self) -> pd.DataFrame:
        return close_table(self.raw_panel, self.symbols)

    @property
    def notes(self) -> list[str]:
        """Message lines: where today's close came from, contracts, suspended symbols."""
        lines = [f"- 当日收盘价取 {self.cutoff:%H:%M} 的价格，当天 K 线由{self._origin()}聚合"]
        lines += [
            f"- {symbol} 当前对应 {contract}"
            for symbol, contract in self.contracts.items()
            if symbol != contract
        ]
        if self.suspended:
            lines.append("- 截至收盘价时刻没有成交（按前收盘价）：" + "、".join(self.suspended))
        if self.sina_pre_close:
            lines.append("- 基金今天是否除权除息，按新浪报价的前收盘价判断")
        return ["说明：", *lines]

    def _origin(self) -> str:
        """The sources of today's bars, with the symbols of each when there are several."""
        groups: dict[str, list[str]] = {}
        for symbol in self.symbols:
            groups.setdefault(self.sources[symbol], []).append(symbol)
        if len(groups) == 1:
            return f" {SOURCE_NAMES[next(iter(groups))]} 1 分钟线"
        parts = [f"{SOURCE_NAMES[source]}：{_named(names)}" for source, names in groups.items()]
        return f" 1 分钟线（{'；'.join(parts)}）"

    def inputs(self, weights: pd.DataFrame) -> LiveInputs:
        """What ``daily_main`` needs: the weights, today's sizing prices and the notes."""
        return LiveInputs(
            weights=weights,
            prices=self.raw_close,
            multipliers=self.multipliers,
            contracts=self.contracts,
            notes=tuple(self.notes),
        )


def _instruments(items: Sequence[Instrument | str], asset: str | None) -> list[Instrument]:
    out = []
    for item in items:
        if isinstance(item, Instrument):
            out.append(item)
        elif asset is None:
            raise ValueError(f"pass asset= or an Instrument for {item}")
        else:
            out.append(Instrument(symbol=item, asset=asset))
    return out


def _fund_pre_closes(client, names, trade_date, quotes) -> tuple[dict[str, float], list[str]]:
    """The exchange's previous close of funds for ``trade_date``, and whose came from Sina.

    It tells an ex-date, and for that alone the run asks Sina, wherever the prices come
    from. PandaData's bar of the day has it only once the day is published
    (``cum_adj_factor`` is filled in): while the market is open its ``pre_close`` repeats
    yesterday's close even on an ex-date (560720.SH on 2026-12-25: 1.036, the reference
    price was 1.027), and its fund dividends come out in the evening. Raises
    :class:`DailyNotReady` when Sina has no quote of the day.
    """
    stamp = trade_date.strftime("%Y%m%d")
    table = client.get_fund_daily(stamp, stamp, symbol=list(names))
    found = {}
    if table is not None and not table.empty:
        for row in table.itertuples():
            day, factor = str(row.date).replace("-", "")[:8], float(row.cum_adj_factor or 0)
            if day == stamp and factor > 0 and float(row.pre_close or 0) > 0:
                found[str(row.symbol)] = float(row.pre_close)
    missing = [name for name in names if name not in found]
    if not missing:
        return found, []
    if quotes is None:
        from skills.ingest.akshare_bars import fetch_sina_quotes as quotes
    got, errors = quotes(missing)
    waiting = []
    for name in missing:
        quote = got.get(name)
        if quote is not None and quote.date == trade_date.isoformat() and quote.pre_close > 0:
            found[name] = quote.pre_close
        else:
            waiting.append(f"{name}：{errors.get(name) or (quote and quote.date) or '无报价'}")
    if waiting:
        raise DailyNotReady(
            "新浪没有今天的前收盘价，无法判断基金今天是否除权除息：" + "；".join(waiting[:3])
        )
    return found, missing


# Sina and TqSdk have no bar for a minute without trades. When their cut-off bar is missing,
# the bars before it stand for the day once a later bar is out or this long has passed.
# PandaData has a bar for every minute, so a missing one is late, however long it takes.
SETTLE = {
    "future": timedelta(minutes=5),
    "stock": timedelta(minutes=2),
    "fund": timedelta(minutes=2),
}


def _today_bar(
    bars: pd.DataFrame, since: datetime, at: datetime, settled: bool
) -> dict[str, float] | None:
    """The trading day's bar from its 1-minute bars ending after ``since`` up to ``at``.

    None while the minute ending at ``at`` may still come: it is not there, no later bar
    is, and the minute has not ``settled``. Otherwise the close is the last trade at or
    before the cut-off. Minutes without trades, which PandaData fills with the last price,
    do not count toward the open, high and low; a day of only such minutes is flat at that
    price with no volume.
    """
    day = bars[(bars["eob"] > pd.Timestamp(since)) & (bars["eob"] <= pd.Timestamp(at))]
    day = day.sort_values("eob")
    if day.empty:
        return None
    done = pd.Timestamp(day["eob"].iloc[-1]) == pd.Timestamp(at)
    later = bool((bars["eob"] > pd.Timestamp(at)).any())
    if not (done or later or settled):
        return None
    traded = day[day["volume"] > 0]
    day = day.tail(1) if traded.empty else traded
    return {
        "open": float(day["open"].iloc[0]),
        "high": float(day["high"].max()),
        "low": float(day["low"].min()),
        "close": float(day["close"].iloc[-1]),
        "volume": float(day["volume"].sum()),
    }


def load_daily_bars(
    client,
    instruments: Sequence[Instrument | str],
    start: str | date,
    trade_date: date,
    *,
    asset: str | None = None,
    adjust: str = "post",
    cutoff: time = CUTOFF,
    now: datetime | None = None,
    akshare=None,
    pause: float = 0.2,
    quotes=None,
    source: str | None = None,
    tqsdk=None,
) -> DailyBars:
    """PandaData daily bars from ``start`` to the day before ``trade_date``, plus that day.

    ``instruments`` are :class:`Instrument` or symbols of one ``asset``. ``adjust`` is
    ``post`` (stocks and funds signal on backward-adjusted prices) or ``none``. Raises
    :class:`DailyNotReady` while a cut-off bar is missing, while Sina's previous close of a
    fund is, or when a stock goes ex today and PandaData has not published its
    factor. The close is the last trade at or before the cut-off: PandaData has a bar for
    every minute, Sina and TqSdk only for minutes with trades, so theirs counts once a later
    bar is out or :data:`SETTLE` has passed. A stock or fund with no trade today keeps the
    previous close with no volume (``suspended``), as PandaData's bar of such a day does.
    Today's factor is :func:`~skills.live_trade.history.today_factors`'s: PandaData's event
    for stocks, the exchange's previous close for funds, from PandaData's bar once the day
    is published and from Sina's quote before (``sina_pre_close``; ``quotes`` replaces
    :func:`~skills.ingest.akshare_bars.fetch_sina_quotes`, which needs no AKShare).

    ``source`` picks where today's 1-minute bars come from, in any form
    :func:`~skills.ingest.intraday.parse_choice` reads: ``pandadata``, ``akshare`` (Sina) or
    ``tqsdk`` (futures only) for every symbol, or by kind such as ``etf=akshare``. The run's
    ``--intraday-source`` (:data:`INTRADAY_SOURCE`) wins over it; without either each symbol
    takes its default: PandaData, Sina for LOFs. A source that does not cover a symbol raises
    ``ValueError``; one that fails makes the run wait and is never replaced. ``akshare`` and
    ``tqsdk`` stand in for the packages in tests.
    """
    from .feeds import load_calendar

    items = _instruments(instruments, asset)
    symbols = [item.symbol for item in items]
    sources = resolve_sources(symbols, INTRADAY_SOURCE.get() or source)
    first = pd.Timestamp(start).date()
    calendar = load_calendar(client, trade_date)
    if not calendar.is_trading_day(trade_date):
        raise ValueError(f"{trade_date} is not a trading day")
    previous = calendar.previous(trade_date)

    raw_parts, adjusted_parts = [], []
    groups: dict[str, list[Instrument]] = {}
    for item in items:
        groups.setdefault(item.asset, []).append(item)
    factors: dict[str, float] = {}
    # What a symbol without a trade today is worth: its last close, less today's dividend.
    previous_close: dict[str, float] = {}
    sina_pre_close: list[str] = []
    for kind, members in groups.items():
        names = [item.symbol for item in members]
        raw = daily_bars(client, names, kind, first, previous)
        raw_parts.append(raw)
        if kind == "future" or adjust == "none":
            adjusted_parts.append(raw)
            last_row = close_table(raw, names).ffill().iloc[-1]
            previous_close.update(last_row.astype(float).to_dict())
            factors.update(dict.fromkeys(names, 1.0))
            continue
        post = daily_bars(client, names, kind, first, previous, adjust="post")
        adjusted_parts.append(post)
        raw_close, post_close = close_table(raw, names), close_table(post, names)
        last, before = {}, {}
        for name in names:
            by_day = adjustment_factors(raw_close[name], post_close[name])
            if not by_day:
                raise ValueError(f"PandaData returned no daily bars to adjust {name}")
            last[name] = by_day[max(by_day)]
            before[name] = float(raw_close[name].dropna().iloc[-1])
        pre = {}
        if kind == "fund":
            pre, sina_pre_close = _fund_pre_closes(client, names, trade_date, quotes)
        today, halted = today_factors(
            client, members, last, trade_date, last_closes=before, pre_closes=pre
        )
        if halted:
            raise DailyNotReady("；".join(f"{name}：{text}" for name, text in halted.items()))
        factors.update(today)
        previous_close.update({name: before[name] * last[name] / today[name] for name in names})
        previous_close.update(pre)
    raw = pd.concat(raw_parts).sort_index()
    adjusted = pd.concat(adjusted_parts).sort_index()
    reached = pd.Timestamp(raw.index.get_level_values("eob").max()).date()
    if reached != previous:
        raise ValueError(f"PandaData daily bars end at {reached}, not at {previous}")

    contracts = dominant_contracts(client, items, trade_date)
    futures = {item.symbol: contracts[item.symbol] for item in items if item.asset == "future"}
    multipliers = contract_multipliers(client, futures) if futures else {}
    at = datetime.combine(trade_date, cutoff)
    when = now or _now()
    fetched = fetch_bars(
        {contracts[symbol]: name for symbol, name in sources.items()},
        "1m",
        now=when,
        trading_date=trade_date,
        client=client,
        akshare=akshare,
        tqsdk=tqsdk,
        pause=pause,
    )
    since = datetime.combine(previous, SESSION_GAP)
    today_rows, waiting, suspended = {}, {}, []
    for item in items:
        contract = contracts[item.symbol]
        mine = fetched.bars[fetched.bars["symbol"] == contract]
        panda = sources[item.symbol] == "pandadata"
        settled = not panda and when >= at + SETTLE[item.asset]
        bar = _today_bar(mine, since, at, settled)
        if bar is not None:
            if bar["volume"] == 0 and item.asset != "future":
                suspended.append(item.symbol)
            today_rows[item.symbol] = bar
            continue
        session = mine[(mine["eob"] > pd.Timestamp(since)) & (mine["eob"] <= pd.Timestamp(at))]
        if contract in fetched.errors:
            waiting[item.symbol] = f"{contract}：{fetched.errors[contract]}"
        elif contract in fetched.unanswered:
            waiting[item.symbol] = f"{contract}：没有按时回应：{fetched.unanswered[contract]}"
        elif session.empty and item.asset != "future" and settled:
            # No trade today: the day keeps the previous close, as PandaData's bar does.
            price = previous_close[item.symbol]
            suspended.append(item.symbol)
            today_rows[item.symbol] = dict.fromkeys(("open", "high", "low", "close"), price)
            today_rows[item.symbol]["volume"] = 0.0
        else:
            newest = pd.Timestamp(session["eob"].max()) if len(session) else None
            waiting[item.symbol] = f"{contract}：最新 1 分钟 K 线 {newest or '无'}"
    if waiting:
        behind = "、".join(dict.fromkeys(SOURCE_NAMES[sources[symbol]] for symbol in waiting))
        shown = "；".join(list(waiting.values())[:3]) + ("……" if len(waiting) > 3 else "")
        raise DailyNotReady(
            f"{behind} 还没有 {at:%H:%M} 的 K 线（{len(waiting)}/{len(items)} 个）：{shown}"
        )
    day = pd.Timestamp(trade_date)
    raw_today = pd.DataFrame.from_dict(today_rows, orient="index")[BAR_FIELDS]
    adjusted_today = raw_today.copy()
    scale = pd.Series(factors).reindex(raw_today.index)
    for name in ("open", "high", "low", "close"):
        adjusted_today[name] = raw_today[name] * scale

    def appended(panel: pd.DataFrame, today: pd.DataFrame) -> pd.DataFrame:
        today = today.assign(eob=day).rename_axis("symbol").set_index("eob", append=True)
        return pd.concat([panel, today]).sort_index().astype(float)

    return DailyBars(
        panel=appended(adjusted, adjusted_today),
        raw_panel=appended(raw, raw_today),
        symbols=tuple(symbols),
        cutoff=at,
        contracts=contracts,
        multipliers=multipliers,
        factors=factors,
        suspended=tuple(suspended),
        sina_pre_close=tuple(sina_pre_close),
        sources=sources,
    )


__all__ = [
    "CUTOFF",
    "DAY_CLOSE",
    "INTRADAY_SOURCE",
    "RUN_TIMES",
    "DailyBars",
    "DailyNotReady",
    "load_daily_bars",
]
