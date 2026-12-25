"""The source of today's bars by kind, and the PandaData source."""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime

import pandas as pd
import pytest

from skills.cli import main
from skills.ingest.intraday import (
    COLUMNS,
    DEFAULT_SOURCES,
    instrument_kind,
    parse_choice,
    resolve_sources,
)
from skills.ingest.panda_bars import SOURCE, check_request, fetch_panda_bars
from skills.ingest.panda_data import PandaDataClient

NOW = datetime(2026, 11, 20, 14, 5, 3)


@pytest.mark.parametrize(
    ("symbol", "kind"),
    [
        ("600519.SH", "stock"),
        ("688981.SH", "stock"),
        ("000001.SZ", "stock"),
        ("300750.SZ", "stock"),
        ("920002.BJ", "stock"),
        ("510300.SH", "etf"),
        ("588000.SH", "etf"),
        ("159915.SZ", "etf"),
        ("158000.SZ", "etf"),
        ("501018.SH", "lof"),
        ("164824.SZ", "lof"),
        ("508000.SH", "lof"),
        ("180101.SZ", "lof"),
        ("RB2701.SHF", "future"),
        ("RB_DOMINANT.SHF", "future"),
        ("000300.SH", "index"),
        ("399006.SZ", "index"),
    ],
)
def test_the_code_tells_the_kind(symbol, kind):
    assert instrument_kind(symbol) == kind


def test_everything_but_lofs_defaults_to_pandadata():
    assert {kind for kind, source in DEFAULT_SOURCES.items() if source != "pandadata"} == {"lof"}
    assert DEFAULT_SOURCES["lof"] == "akshare"
    assert resolve_sources(["600519.SH", "501018.SH"], "stock=akshare") == {
        "600519.SH": "akshare",
        "501018.SH": "akshare",
    }


@pytest.mark.parametrize("choice", ["wind", "", "etf=wind", "bond=akshare", "etf", "etf=akshare,"])
def test_an_unknown_choice_is_refused(choice):
    with pytest.raises(ValueError, match="is not one of pandadata, akshare, tqsdk"):
        parse_choice(choice)


def test_an_uncovered_symbol_is_named_with_a_way_out():
    with pytest.raises(ValueError, match="stocks: 600519.SH.*such as future=tqsdk"):
        resolve_sources(["600519.SH", "RB2701.SHF"], "tqsdk")
    with pytest.raises(ValueError, match="LOFs.*: 501018.SH.*such as etf=pandadata"):
        resolve_sources(["501018.SH", "510300.SH"], "pandadata")


class FakeClient:
    def __init__(self, *rows, failing=()):
        self.rows, self.failing, self.calls = rows, failing, []

    def fetch_market_min_data(self, symbols, start, end, *, symbol_type, frequency):
        self.calls.append((symbols, start, end, symbol_type, frequency))
        if symbol_type in self.failing:
            raise ConnectionError("closed")
        rows = [
            {
                "symbol": symbol,
                "datetime": eob,
                **dict.fromkeys(("open", "high", "low", "close"), 10.0),
                "volume": 5.0,
            }
            for symbol, eob in self.rows
            if symbol in symbols
        ]
        return pd.DataFrame(rows)


def test_pandadata_bars_are_finished_sorted_and_tagged():
    client = FakeClient(
        ("600519.SH", "2026-11-20 14:10:00"),
        ("600519.SH", "2026-11-20 14:05:00"),
        ("600519.SH", "2026-11-20 14:00:00"),
        failing=("future",),
    )

    result = fetch_panda_bars(["600519.SH", "510300.SH", "RB2701.SHF"], now=NOW, client=client)

    assert list(result.bars.columns) == COLUMNS and set(result.bars["source"]) == {SOURCE}
    assert [str(eob.time()) for eob in result.bars["eob"]] == ["14:00:00", "14:05:00"]
    assert result.unfinished["600519.SH"] == 1
    assert result.errors == {"RB2701.SHF": "ConnectionError: closed"}  # 510300.SH is only late
    assert [call[3] for call in client.calls] == ["stock", "fund", "future"]
    # The running trading day may be a holiday away once a night session has begun.
    assert client.calls[0][1:3] == ("20261120", "20261202")


def test_a_trading_date_asks_for_that_day_only():
    client = FakeClient()
    fetch_panda_bars(["RB2701.SHF"], "1m", now=NOW, trading_date=date(2026, 11, 23), client=client)
    assert client.calls == [(["RB2701.SHF"], "20261123", "20261123", "future", "1m")]


@pytest.mark.parametrize(
    ("symbol", "frequency", "message"),
    [
        ("600519.SH", "30m", "no 30m bars, only 1m, 5m, 15m, 60m"),
        ("000300.SH", "5m", "only 1m bars of indexes"),
        ("RB_DOMINANT.SHF", "5m", "continuous contract"),
        ("501018.SH", "5m", "no intraday bars of 501018.SH"),
        ("920002.BJ", "5m", "no Beijing Stock Exchange bars"),
    ],
)
def test_what_pandadata_does_not_serve_is_refused(symbol, frequency, message):
    with pytest.raises(ValueError, match=message):
        check_request([symbol], frequency)


class SilentSdk:
    """Answers nothing the first ``silent`` times."""

    def __init__(self, silent):
        self.silent, self.calls = silent, 0

    def get_trade_cal(self, **kwargs):
        self.calls += 1
        if self.calls <= self.silent:
            time.sleep(0.5)
        return pd.DataFrame({"is_trade": [1]})


def _client(monkeypatch, sdk, seconds) -> PandaDataClient:
    client = PandaDataClient("user", "password")
    client._token_ready = True
    client.request_seconds = seconds
    monkeypatch.setattr(client, "_sdk", lambda: sdk)
    return client


def test_a_silent_server_is_asked_again(monkeypatch):
    sdk = SilentSdk(silent=2)
    assert len(_client(monkeypatch, sdk, 0.05).get_trade_cal("20261120", "20261120")) == 1
    assert sdk.calls == 3

    with pytest.raises(TimeoutError, match="did not answer within 0.05 seconds"):
        _client(monkeypatch, SilentSdk(silent=9), 0.05).get_trade_cal("20261120", "20261120")


def _run(capsys, *argv):
    code = main(["ingest", "intraday", *argv])
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def panda(monkeypatch):
    client = FakeClient(("600519.SH", "2020-01-02 14:05:00"))
    monkeypatch.setattr("skills.ingest.PandaDataClient", lambda: client)
    monkeypatch.setitem(sys.modules, "akshare", None)
    monkeypatch.setitem(sys.modules, "tqsdk", None)
    monkeypatch.setenv("PANDA_DATA_USERNAME", "user")
    monkeypatch.setenv("PANDA_DATA_PASSWORD", "password")
    return client


def test_the_command_defaults_to_pandadata_without_akshare_or_tqsdk(capsys, panda):
    pytest.importorskip("panda_data")
    code, response = _run(capsys, "--symbols", "600519.SH,RB2701.SHF")

    assert code == 0, response
    assert response["data"]["source"] == SOURCE and response["data"]["rows"] == 1
    stock, future = response["data"]["symbols"]
    assert (stock["source"], stock["code"], stock["error"]) == ("pandadata", "600519.SH", None)
    assert "no finished 5m bars" in future["error"]


@pytest.mark.parametrize(
    ("symbol", "source"), [("501018.SH", "pandadata"), ("600519.SH", "tqsdk"), ("600519.SH", "x")]
)
def test_the_command_refuses_a_source_that_does_not_fit(capsys, panda, symbol, source):
    code, response = _run(capsys, "--symbols", symbol, "--source", source)
    assert code != 0 and response["error"]["code"] == "INVALID_INPUT" and panda.calls == []


def test_the_default_for_lofs_needs_akshare(capsys, panda):
    code, response = _run(capsys, "--symbols", "501018.SH")
    assert code == 3 and response["error"]["hint"] == "uv sync --extra akshare"
