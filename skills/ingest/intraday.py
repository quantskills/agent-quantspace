"""Which source today's bars come from, per kind of instrument, and what every source returns.

PandaData, Sina (through AKShare) and TqSdk each fetch a set of symbols into an
:class:`IntradayBars`. :func:`resolve_sources` picks the source of every symbol:
:data:`DEFAULT_SOURCES` by kind, unless the caller names one. A named source that does not
cover a symbol is an error, and a source that fails is never replaced by another one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd

SOURCES: tuple[str, ...] = ("pandadata", "akshare", "tqsdk")
SOURCE_NAMES = {"pandadata": "PandaData", "akshare": "新浪", "tqsdk": "天勤"}
# The default source of each kind; change a default here and nowhere else. PandaData has no
# intraday bars of LOFs and the other listed funds that are not ETFs.
DEFAULT_SOURCES = {
    "stock": "pandadata",
    "etf": "pandadata",
    "lof": "akshare",
    "future": "pandadata",
    "index": "pandadata",
}
COVERAGE = {
    "pandadata": frozenset({"stock", "etf", "future", "index"}),
    "akshare": frozenset(DEFAULT_SOURCES),
    "tqsdk": frozenset({"future"}),
}
KIND_NAMES = {
    "stock": "stocks",
    "etf": "ETFs",
    "lof": "LOFs (and other listed funds that are not ETFs)",
    "future": "futures",
    "index": "indexes",
}
# Bar interval -> minutes.
FREQUENCIES = {"1m": "1", "5m": "5", "15m": "15", "30m": "30", "60m": "60"}
FUTURES_SUFFIXES = frozenset({"SHF", "DCE", "CZC", "CFE", "INE", "GFE"})
COLUMNS = [
    "symbol",
    "eob",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "open_interest",
    "source",
]
_EQUITY_CODE = re.compile(r"\d{6}")


class IntradayDependencyError(ImportError):
    """The package of the chosen source is not installed."""


@dataclass(frozen=True)
class IntradayBars:
    """Finished bars of the requested symbols plus what went wrong per symbol.

    ``unfinished`` counts the bars dropped per symbol because they end after ``as_of``.
    ``unanswered`` holds the symbols whose request got no answer in time, and why: their bars
    are late like any other bar that is not there yet, not an error of the source.
    """

    bars: pd.DataFrame
    frequency: str
    as_of: datetime
    codes: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    unfinished: dict[str, int] = field(default_factory=dict)
    unanswered: dict[str, str] = field(default_factory=dict)


def instrument_kind(symbol: str) -> str:
    """``stock``, ``etf``, ``lof``, ``future`` or ``index`` for a PandaData code.

    Funds are told apart by the exchanges' code ranges: Shanghai ETFs are 51, 52, 53, 55, 56
    and 58, Shenzhen ETFs 15; Shanghai's 50 and Shenzhen's 16 and 18 are LOFs, closed-end
    funds and REITs, all ``lof`` here. On 2026-12-25 the rule agreed with PandaData's
    ``etf_lof_type`` on every listed fund, and its ETFs were exactly the 1762 funds
    PandaData had intraday data for.
    """
    code, _, suffix = str(symbol).strip().rpartition(".")
    suffix = suffix.upper()
    if suffix in FUTURES_SUFFIXES and code:
        return "future"
    if suffix not in {"SH", "SZ", "BJ"} or not _EQUITY_CODE.fullmatch(code):
        raise ValueError(f"{symbol!r} is not a PandaData code such as 000001.SZ or RB2701.SHF")
    if suffix == "SH":
        if code.startswith("5"):
            return "lof" if code.startswith("50") else "etf"
        return "index" if code.startswith("000") else "stock"
    if suffix == "SZ":
        if code.startswith("15"):
            return "etf"
        if code.startswith(("16", "18")):
            return "lof"
        return "index" if code.startswith("399") else "stock"
    return "index" if code.startswith("899") else "stock"


def parse_choice(choice: str | None) -> str | dict[str, str] | None:
    """A source choice: None (the defaults), one source for every symbol, or kinds to sources.

    The last form is written ``etf=akshare,future=tqsdk``; kinds it leaves out keep their
    default. Raises ``ValueError`` for unknown names and for a kind its source lacks.
    """
    if choice is None or choice in SOURCES:
        return choice
    chosen: dict[str, str] = {}
    for part in str(choice).split(","):
        kind, equals, source = (piece.strip() for piece in part.partition("="))
        if not equals or kind not in DEFAULT_SOURCES or source not in SOURCES or kind in chosen:
            raise ValueError(
                f"intraday source {choice!r} is not one of {', '.join(SOURCES)}, nor a list such "
                f"as etf=akshare,future=tqsdk (kinds: {', '.join(DEFAULT_SOURCES)})"
            )
        if kind not in COVERAGE[source]:
            raise ValueError(f"{source} has no intraday bars of {KIND_NAMES[kind]}")
        chosen[kind] = source
    return chosen


def resolve_sources(symbols: Iterable[str], choice: str | None = None) -> dict[str, str]:
    """The source of each symbol; ``ValueError`` when the chosen one does not cover it."""
    chosen = parse_choice(choice)
    sources: dict[str, str] = {}
    refused: dict[str, list[str]] = {}
    for symbol in symbols:
        kind = instrument_kind(symbol)
        if isinstance(chosen, str):
            source = chosen
        else:
            source = (chosen or {}).get(kind, DEFAULT_SOURCES[kind])
        if kind not in COVERAGE[source]:
            refused.setdefault(kind, []).append(symbol)
        sources[symbol] = source
    if refused:
        lacking = "; ".join(
            f"{chosen} has no intraday bars of {KIND_NAMES[kind]}: {', '.join(names)}"
            for kind, names in refused.items()
        )
        kinds = [instrument_kind(symbol) for symbol in sources]
        covered = [k for k in (*kinds, *DEFAULT_SOURCES) if k in COVERAGE[chosen]]
        raise ValueError(
            f"{lacking}. Leave the source out to use each kind's default, or name it by kind, "
            f"such as {covered[0]}={chosen}"
        )
    return sources


def fetch_bars(
    sources: dict[str, str],
    frequency: str,
    *,
    now: datetime | None = None,
    trading_date: date | None = None,
    bar_ends: Sequence[datetime] | None = None,
    client: Any = None,
    akshare: Any = None,
    tqsdk: Any = None,
    pause: float = 0.0,
) -> IntradayBars:
    """Finished bars of each symbol from its source in ``sources`` (:func:`resolve_sources`).

    Only the modules of the sources in use are imported. ``client`` is the PandaData client,
    ``akshare`` and ``tqsdk`` stand in for those packages in tests, ``pause`` is Sina's wait
    between symbols. See each source's fetch function for the rest.
    """
    groups: dict[str, list[str]] = {}
    for symbol, source in sources.items():
        groups.setdefault(source, []).append(symbol)
    parts = []
    # The slow sources first, so that the fastest one is the freshest.
    if "tqsdk" in groups:
        from .tqsdk_bars import connect, fetch_tq_bars

        parts.append(
            fetch_tq_bars(
                groups["tqsdk"], frequency, now=now, bar_ends=bar_ends, connector=tqsdk or connect
            )
        )
    if "akshare" in groups:
        from .akshare_bars import fetch_intraday_bars

        parts.append(
            fetch_intraday_bars(groups["akshare"], frequency, now=now, pause=pause, akshare=akshare)
        )
    if "pandadata" in groups:
        from .panda_bars import fetch_panda_bars

        parts.append(
            fetch_panda_bars(
                groups["pandadata"], frequency, now=now, trading_date=trading_date, client=client
            )
        )
    if len(parts) == 1:
        return parts[0]
    filled = [part.bars for part in parts if not part.bars.empty]
    return IntradayBars(
        bars=pd.concat(filled, ignore_index=True) if filled else pd.DataFrame(columns=COLUMNS),
        frequency=frequency,
        as_of=min(part.as_of for part in parts),
        codes={key: value for part in parts for key, value in part.codes.items()},
        errors={key: value for part in parts for key, value in part.errors.items()},
        unfinished={key: value for part in parts for key, value in part.unfinished.items()},
        unanswered={key: value for part in parts for key, value in part.unanswered.items()},
    )


__all__ = [
    "COLUMNS",
    "COVERAGE",
    "DEFAULT_SOURCES",
    "FREQUENCIES",
    "SOURCES",
    "SOURCE_NAMES",
    "IntradayBars",
    "IntradayDependencyError",
    "fetch_bars",
    "instrument_kind",
    "parse_choice",
    "resolve_sources",
]
