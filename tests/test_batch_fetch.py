"""#41: a prefetch of several pairs batches its provider calls, with per-pair outcomes kept."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import unquote, urlparse

import pytest

from currens import (
    RateNotPublishedError,
    RateProviderUnavailableError,
    UnsupportedCurrencyError,
    ensure_rates,
    ensure_rates_for_dates,
    get_rate,
    get_rate_record,
    service,
    store_rates,
)
from currens.apis import rate_sources
from currens.apis.rate_sources import riksbank_group_chunks
from currens.utils.currency import get_currency_id_by_iso_code

TODAY = date(2026, 11, 26)  # a Thursday; pins the #22 window
YESTERDAY = date(2026, 11, 25)
MON, TUE = date(2025, 3, 3), date(2025, 3, 4)  # long before TODAY: no calendar call


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> None:
        return None


def _http_error(url: str, code: int) -> HTTPError:
    return HTTPError(url, code, "error", Message(), BytesIO(b""))


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def _ecb_batch_body(
    series: dict[str, dict[date, float]], currency_order: list[str] | None = None
) -> bytes:
    """An SDMX-JSON answer: one shared time axis, a series omits the dates it lacks."""
    currencies = currency_order or sorted(series)
    periods = sorted({day for values in series.values() for day in values})
    return json.dumps(
        {
            "dataSets": [
                {
                    "series": {
                        f"0:{currencies.index(code)}:0:0:0": {
                            "observations": {
                                str(periods.index(day)): [value]
                                for day, value in values.items()
                            }
                        }
                        for code, values in series.items()
                    }
                }
            ],
            "structure": {
                "dimensions": {
                    "series": [
                        {"id": "FREQ", "values": [{"id": "D"}]},
                        {
                            "id": "CURRENCY",
                            "values": [{"id": code} for code in currencies],
                        },
                        {"id": "CURRENCY_DENOM", "values": [{"id": "EUR"}]},
                        {"id": "EXR_TYPE", "values": [{"id": "SP00"}]},
                        {"id": "EXR_SUFFIX", "values": [{"id": "A"}]},
                    ],
                    "observation": [
                        {
                            "id": "TIME_PERIOD",
                            "values": [{"id": day.isoformat()} for day in periods],
                        }
                    ],
                },
            },
        }
    ).encode()


class _Providers:
    """Fake ECB and Riksbank: rates per currency and date, every URL recorded.

    `ecb` and `riksbank` map a currency to {date: provider quote}: per 1 EUR for the ECB,
    SEK per 1 unit for the Riksbank. `fail` maps a URL fragment to an HTTP status.
    """

    def __init__(self, monkeypatch) -> None:
        self.ecb: dict[str, dict[date, float]] = {}
        self.riksbank: dict[str, dict[date, float]] = {}
        self.fail: dict[str, int] = {}
        self.ecb_batch_body: bytes | None = None
        self.urls: list[str] = []
        monkeypatch.setattr(rate_sources, "urlopen", self._urlopen)
        monkeypatch.setattr(service, "_stockholm_today", lambda: TODAY)

    def calls(self, fragment: str) -> list[str]:
        return [url for url in self.urls if fragment in url]

    def _urlopen(self, url: str, timeout: float | None = None) -> _Response:
        self.urls.append(url)
        for fragment, code in self.fail.items():
            if fragment in url:
                raise _http_error(url, code)
        parsed = urlparse(url)
        path = unquote(parsed.path)
        if "/CalendarDays/" in path:
            start, end = (date.fromisoformat(p) for p in path.split("/")[-2:])
            days = [
                {"calendarDate": d.isoformat(), "swedishBankday": d.weekday() < 5}
                for d in _days(start, end)
            ]
            return _Response(200, json.dumps(days).encode())
        if "/ByGroup/130/" in path:
            start, end = (date.fromisoformat(p) for p in path.split("/")[-2:])
            rows = [
                {"seriesId": f"SEK{code}PMI", "date": d.isoformat(), "value": v}
                for code, values in self.riksbank.items()
                for d, v in sorted(values.items())
                if start <= d <= end
            ]
            # Group 130 also holds series currens never asks for.
            rows += [
                {"seriesId": "SEKETT", "date": d.isoformat(), "value": 1}
                for d in _days(start, end)
                if d.weekday() < 5
            ]
            return (
                _Response(200, json.dumps(rows).encode())
                if rows
                else _Response(204, b"")
            )
        if "/swea/v1/Observations/" in path:
            series_id, start_text, end_text = path.split("/")[-3:]
            values = self.riksbank.get(
                series_id.removeprefix("SEK").removesuffix("PMI"), {}
            )
            start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
            rows = [
                {"date": d.isoformat(), "value": v}
                for d, v in sorted(values.items())
                if start <= d <= end
            ]
            return (
                _Response(200, json.dumps(rows).encode())
                if rows
                else _Response(204, b"")
            )
        if "/data/EXR/" in path:
            key = path.split("/")[-1]
            codes = key.split(".")[1].split("+")
            query = dict(part.split("=") for part in parsed.query.split("&"))
            start = date.fromisoformat(query["startPeriod"])
            end = date.fromisoformat(query["endPeriod"])
            series = {
                code: {
                    d: v for d, v in self.ecb.get(code, {}).items() if start <= d <= end
                }
                for code in codes
            }
            series = {code: values for code, values in series.items() if values}
            if len(codes) > 1 and self.ecb_batch_body is not None:
                return _Response(200, self.ecb_batch_body)
            if not series:
                return _Response(200, b"")
            return _Response(200, _ecb_batch_body(series))
        raise AssertionError(f"unexpected URL {url}")


@pytest.fixture
def providers(monkeypatch) -> _Providers:
    return _Providers(monkeypatch)


def _row_count(db) -> int:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute("SELECT COUNT(*) FROM exchange_rates").fetchone()[0]


# --- ECB ----------------------------------------------------------------------------------


def test_ecb_pairs_share_one_request_with_exact_provenance(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {
        "USD": {MON: 1.05, TUE: 1.06},
        "GBP": {MON: 0.83, TUE: 0.84},
        "JPY": {MON: 160.0, TUE: 161.0},
        "SEK": {MON: 11.2, TUE: 11.3},
    }

    ensure_rates(
        [("EUR", "USD"), ("GBP", "EUR"), ("EUR", "JPY"), ("SEK", "EUR")],
        MON,
        TUE,
        db_path=db,
    )

    assert len(providers.urls) == 1
    assert "/D.GBP+JPY+SEK+USD.EUR.SP00.A?" in unquote(providers.urls[0])
    assert get_rate(TUE, "EUR", "JPY", db_path=db) == Decimal("161.0")
    record = get_rate_record(MON, "GBP", "EUR", db_path=db)
    assert abs(record.rate - Decimal(1) / Decimal("0.83")) < Decimal("1e-12")
    assert record.series_id == "EXR/D.GBP.EUR.SP00.A"
    assert record.inverted is True
    # EUR/SEK stays an ECB series, never the Riksbank's SEKEURPMI.
    assert get_rate_record(MON, "EUR", "SEK", db_path=db).series_id == (
        "EXR/D.SEK.EUR.SP00.A"
    )
    assert len(providers.urls) == 1


def test_series_are_matched_by_the_currency_dimension_not_by_position(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb_batch_body = _ecb_batch_body(
        {"USD": {MON: 1.05}, "GBP": {MON: 0.83}}, currency_order=["USD", "GBP"]
    )

    ensure_rates([("EUR", "GBP"), ("EUR", "USD")], MON, MON, db_path=db)

    assert get_rate(MON, "EUR", "GBP", db_path=db) == Decimal("0.83")
    assert get_rate(MON, "EUR", "USD", db_path=db) == Decimal("1.05")


def test_series_with_fewer_dates_fails_only_its_own_pair(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    # As HRK after its last fixing: the series omits dates the others have.
    providers.ecb = {"USD": {MON: 1.05, TUE: 1.06}, "GBP": {MON: 0.83}}

    with pytest.raises(RateNotPublishedError, match=r"EUR->GBP.*2025-03-04"):
        ensure_rates([("EUR", "USD"), ("EUR", "GBP")], MON, TUE, db_path=db)

    assert get_rate(TUE, "EUR", "USD", db_path=db) == Decimal("1.06")
    assert _row_count(db) == 2  # USD only: GBP stores nothing, all or nothing
    assert len(providers.urls) == 1  # get_rate is served from the cache


def test_malformed_series_fails_only_its_own_pair(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    body = json.loads(_ecb_batch_body({"GBP": {MON: 0.83}, "USD": {MON: 1.05}}))
    body["dataSets"][0]["series"]["0:0:0:0:0"]["observations"] = {"7": [0.83]}
    providers.ecb_batch_body = json.dumps(body).encode()

    with pytest.raises(RateProviderUnavailableError, match="D.GBP.EUR.SP00.A"):
        ensure_rates([("EUR", "USD"), ("EUR", "GBP")], MON, MON, db_path=db)

    assert _row_count(db) == 1
    assert get_rate(MON, "EUR", "USD", db_path=db) == Decimal("1.05")


def test_processing_stops_at_the_first_failing_pair(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}, "GBP": {}}

    with pytest.raises(RateNotPublishedError, match="EUR->GBP"):
        ensure_rates([("EUR", "GBP"), ("EUR", "USD")], MON, MON, db_path=db)

    assert _row_count(db) == 0  # as before #41: later pairs are not stored


def test_absent_series_and_empty_batch_read_as_not_published(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"

    with pytest.raises(RateNotPublishedError, match="EUR->GBP"):
        ensure_rates([("EUR", "GBP"), ("EUR", "USD")], MON, MON, db_path=db)
    assert len(providers.urls) == 1

    providers.ecb = {"USD": {MON: 1.05}}
    with pytest.raises(RateNotPublishedError, match="EUR->GBP"):
        ensure_rates([("EUR", "USD"), ("EUR", "GBP")], MON, MON, db_path=db)
    assert get_rate(MON, "EUR", "USD", db_path=db) == Decimal("1.05")


def test_reverse_and_repeated_pairs_are_fetched_and_stored_once(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05, TUE: 1.06}, "GBP": {MON: 0.83, TUE: 0.84}}

    ensure_rates(
        [("EUR", "USD"), ("USD", "EUR"), ("EUR", "GBP"), ("EUR", "USD")],
        MON,
        TUE,
        db_path=db,
    )

    assert len(providers.urls) == 1
    assert _row_count(db) == 4  # one row per currency and date, no reverse copies


# --- caller order -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_pair", "error"),
    [
        (("USD", "GBP"), UnsupportedCurrencyError),
        (("EUR", "XXX"), UnsupportedCurrencyError),
    ],
    ids=["no-provider", "unknown-code"],
)
def test_a_bad_pair_raises_after_the_pairs_before_it_are_stored(
    providers, tmp_path, bad_pair, error
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}, "GBP": {MON: 0.83}, "JPY": {MON: 160.0}}

    with pytest.raises(error):
        ensure_rates(
            [("EUR", "USD"), ("EUR", "GBP"), bad_pair, ("EUR", "JPY")],
            MON,
            MON,
            db_path=db,
        )

    assert _row_count(db) == 2  # USD and GBP; JPY comes after the bad pair
    assert providers.calls("JPY") == []


def test_an_error_while_iterating_pairs_comes_after_earlier_pairs(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}}

    def pairs():
        yield ("EUR", "USD")
        raise RuntimeError("caller's iterator failed")

    with pytest.raises(RuntimeError, match="iterator failed"):
        ensure_rates(pairs(), MON, MON, db_path=db)

    assert get_rate(MON, "EUR", "USD", db_path=db) == Decimal("1.05")


def test_provider_down_raises_after_earlier_pairs_are_stored(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.riksbank = {"USD": {MON: 10.1}, "NOK": {MON: 0.95}}
    providers.fail = {"/data/EXR/": 503}

    with pytest.raises(RateProviderUnavailableError, match="HTTP 503"):
        ensure_rates(
            [("USD", "SEK"), ("NOK", "SEK"), ("EUR", "USD"), ("EUR", "GBP")],
            MON,
            MON,
            db_path=db,
        )

    assert _row_count(db) == 2  # both Riksbank pairs, from one group call
    assert len(providers.calls("/ByGroup/130/")) == 1
    # The failed batch, then the first ECB pair's own request, which raises.
    assert len(providers.calls("/data/EXR/")) == 2


def test_failed_ecb_batch_falls_back_to_one_request_per_pair(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}, "GBP": {MON: 0.83}}
    providers.fail = {"+": 504}  # only the multi-key request, e.g. a timeout

    ensure_rates([("EUR", "USD"), ("EUR", "GBP")], MON, MON, db_path=db)

    assert _row_count(db) == 2
    assert len(providers.urls) == 3


def test_unreadable_ecb_batch_structure_falls_back_per_pair(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}, "GBP": {MON: 0.83}}
    body = json.loads(_ecb_batch_body({"GBP": {MON: 0.83}, "USD": {MON: 1.05}}))
    series = body["dataSets"][0]["series"]
    series["0:\u00b2:0:0:0"] = series.pop("0:1:0:0:0")  # a digit, but not an ASCII one
    providers.ecb_batch_body = json.dumps(body).encode()

    ensure_rates([("EUR", "USD"), ("EUR", "GBP")], MON, MON, db_path=db)

    assert get_rate(MON, "EUR", "USD", db_path=db) == Decimal("1.05")
    assert len(providers.urls) == 3


def test_a_bad_pair_in_ensure_rates_for_dates_raises_after_earlier_pairs(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}, "GBP": {MON: 0.83}}

    with pytest.raises(UnsupportedCurrencyError):
        ensure_rates_for_dates(
            [("EUR", "USD"), ("EUR", "GBP"), ("USD", "GBP")], [MON], db_path=db
        )

    assert _row_count(db) == 2
    assert len(providers.urls) == 1


# --- Riksbank -----------------------------------------------------------------------------


def test_riksbank_pairs_share_one_group_call(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    providers.riksbank = {"USD": {MON: 10.1, TUE: 10.2}, "NOK": {MON: 0.95, TUE: 0.96}}

    ensure_rates([("SEK", "USD"), ("NOK", "SEK")], MON, TUE, db_path=db)

    assert providers.urls == [
        "https://api.riksbank.se/swea/v1/Observations/ByGroup/130/2025-03-03/2025-03-04"
    ]
    record = get_rate_record(TUE, "SEK", "USD", db_path=db)
    assert abs(record.rate - Decimal(1) / Decimal("10.2")) < Decimal("1e-12")
    assert record.series_id == "SEKUSDPMI"
    assert record.inverted is True
    assert get_rate_record(MON, "NOK", "SEK", db_path=db).series_id == "SEKNOKPMI"
    assert _row_count(db) == 4  # SEKETT and other group series are not stored


def test_riksbank_group_is_used_only_when_it_saves_calls(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    start, end = date(2023, 6, 1), date(2025, 3, 4)  # two group chunks
    providers.riksbank = {
        "USD": {d: 10.0 for d in _days(start, end) if d.weekday() < 5},
        "NOK": {d: 1.0 for d in _days(start, end) if d.weekday() < 5},
    }

    ensure_rates([("USD", "SEK"), ("NOK", "SEK")], start, end, db_path=db)

    assert providers.calls("/ByGroup/") == []
    assert len(riksbank_group_chunks(start, end)) == 2
    assert len(providers.urls) == 2  # one per series: the group would not save a call


def test_riksbank_group_is_fetched_in_chunks_of_a_year(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    start, end = date(2024, 1, 1), date(2025, 1, 31)
    codes = ["USD", "NOK", "GBP"]
    providers.riksbank = {
        code: {d: 2.0 for d in _days(start, end) if d.weekday() < 5} for code in codes
    }

    ensure_rates([(code, "SEK") for code in codes], start, end, db_path=db)

    assert [url.rsplit("/130/", 1)[1] for url in providers.urls] == [
        "2024-01-01/2024-12-30",
        "2024-12-31/2025-01-31",
    ]


def test_failed_group_chunk_falls_back_to_one_call_per_series(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    start, end = date(2024, 1, 1), date(2025, 1, 31)
    codes = ["USD", "NOK", "GBP"]
    providers.riksbank = {
        code: {d: 2.0 for d in _days(start, end) if d.weekday() < 5} for code in codes
    }
    providers.fail = {
        "/130/2024-12-31/": 429
    }  # the second chunk, after the first worked

    ensure_rates([(code, "SEK") for code in codes], start, end, db_path=db)

    assert len(providers.calls("/ByGroup/")) == 2
    assert len(providers.urls) == 2 + 3


def test_riksbank_group_is_capped_below_the_rate_limit(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    start, end = date(2021, 1, 4), date(2024, 12, 31)  # four group chunks
    codes = ["USD", "NOK", "GBP", "DKK", "CHF"]
    providers.riksbank = {
        code: {d: 2.0 for d in _days(start, end) if d.weekday() < 5} for code in codes
    }

    ensure_rates([(code, "SEK") for code in codes], start, end, db_path=db)

    assert len(riksbank_group_chunks(start, end)) == 4
    assert providers.calls("/ByGroup/") == []
    assert len(providers.urls) == 5


@pytest.mark.parametrize(
    ("end", "chunks"),
    [
        (date(2024, 1, 1), [(date(2024, 1, 1), date(2024, 1, 1))]),
        (date(2024, 12, 30), [(date(2024, 1, 1), date(2024, 12, 30))]),
        (
            date(2024, 12, 31),
            [
                (date(2024, 1, 1), date(2024, 12, 30)),
                (date(2024, 12, 31), date(2024, 12, 31)),
            ],
        ),
    ],
)
def test_group_chunks_hold_at_most_365_dates(end, chunks) -> None:
    assert riksbank_group_chunks(date(2024, 1, 1), end) == chunks
    assert riksbank_group_chunks(date(2024, 1, 2), date(2024, 1, 1)) == []


def test_riksbank_group_row_without_series_id_is_unavailable(monkeypatch) -> None:
    # Such a row cannot be given to a pair; the batch fails and each pair fetches alone.
    body = json.dumps([{"date": MON.isoformat(), "value": 10.0}]).encode()
    monkeypatch.setattr(
        rate_sources, "urlopen", lambda url, timeout=None: _Response(200, body)
    )

    with pytest.raises(RateProviderUnavailableError, match="without a series id"):
        rate_sources.get_riksbank_group_rates(["USD", "NOK"], MON, MON)


def test_recent_bank_day_gap_in_a_group_is_unavailable(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    providers.riksbank = {"USD": {}, "NOK": {YESTERDAY: 0.95}}

    with pytest.raises(RateProviderUnavailableError, match=r"USD->SEK.*bank day"):
        ensure_rates_for_dates(
            [("USD", "SEK"), ("NOK", "SEK")], [YESTERDAY], db_path=db
        )

    assert len(providers.calls("/ByGroup/")) == 1
    assert len(providers.calls("/CalendarDays/")) == 1


def test_gap_check_sees_only_the_pairs_own_dates(providers, tmp_path) -> None:
    db = tmp_path / "c.db"
    old_day = date(2026, 11, 2)  # outside the 7-day window
    # NOK already has YESTERDAY cached, so its window is old_day alone, while the batch
    # spans old_day..YESTERDAY for USD: the group's missing NOK YESTERDAY is not NOK's gap.
    store_rates(
        [(YESTERDAY, "NOK", "SEK", Decimal("0.95"))],
        source="fixture",
        origin="fixture",
        currens_db_path=db,
    )
    providers.riksbank = {
        "USD": {old_day: 10.0, YESTERDAY: 10.1},
        "NOK": {old_day: 0.9},
    }

    ensure_rates_for_dates(
        [("USD", "SEK"), ("NOK", "SEK")], [old_day, YESTERDAY], db_path=db
    )

    assert providers.calls("/CalendarDays/") == []
    assert len(providers.calls("/ByGroup/")) == 1
    assert get_rate(old_day, "NOK", "SEK", db_path=db) == Decimal("0.9")


def test_union_window_rows_are_stored_only_for_each_pairs_range(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    store_rates(
        [(TUE, "EUR", "GBP", Decimal("0.84"))],
        source="fixture",
        origin="fixture",
        currens_db_path=db,
    )
    providers.ecb = {"USD": {MON: 1.05, TUE: 1.06}, "GBP": {MON: 0.83, TUE: 0.99}}

    ensure_rates_for_dates([("EUR", "USD"), ("EUR", "GBP")], [MON, TUE], db_path=db)

    assert len(providers.urls) == 1
    # GBP needed only MON; the batch's TUE row is neither stored nor served for it.
    with closing(sqlite3.connect(db)) as connection:
        gbp_rows = connection.execute(
            "SELECT exchange_rate_date, origin FROM exchange_rates"
            " WHERE target_currency_id = ? ORDER BY exchange_rate_date",
            (get_currency_id_by_iso_code("GBP"),),
        ).fetchall()
    assert gbp_rows == [(MON.isoformat(), "provider"), (TUE.isoformat(), "fixture")]
    assert get_rate(MON, "EUR", "GBP", db_path=db) == Decimal("0.83")


def test_a_lone_pair_keeps_its_single_series_request(monkeypatch, tmp_path) -> None:
    """One series is fetched as before #41: its own URL, read by the one-pair parser."""
    db = tmp_path / "c.db"
    # The one-pair parser never needed structure.dimensions.series; a batch parse does.
    body = json.dumps(
        {
            "dataSets": [{"series": {"0:0:0:0:0": {"observations": {"0": [1.05]}}}}],
            "structure": {
                "dimensions": {"observation": [{"values": [{"id": "2025-03-03"}]}]}
            },
        }
    ).encode()
    urls: list[str] = []

    def fake_urlopen(url, timeout=None):
        urls.append(url)
        return _Response(200, body)

    monkeypatch.setattr(rate_sources, "urlopen", fake_urlopen)

    ensure_rates([("EUR", "USD"), ("USD", "EUR")], MON, MON, db_path=db)

    assert len(urls) == 1
    assert "/D.USD.EUR.SP00.A?" in urls[0]
    assert get_rate(MON, "USD", "EUR", db_path=db) == Decimal(1) / Decimal("1.05")


def test_group_chunks_end_at_the_last_representable_date() -> None:
    assert riksbank_group_chunks(date.max, date.max) == [(date.max, date.max)]


def test_oversized_ecb_keys_read_as_unavailable_not_value_error(
    providers, tmp_path
) -> None:
    db = tmp_path / "c.db"
    providers.ecb = {"USD": {MON: 1.05}, "GBP": {MON: 0.83}, "JPY": {MON: 160.0}}
    huge = "9" * 4301  # more digits than int() accepts from a string
    body = json.loads(_ecb_batch_body({"GBP": {MON: 0.83}, "USD": {MON: 1.05}}))
    series = body["dataSets"][0]["series"]
    series["0:0:0:0:0"]["observations"] = {huge: [0.83]}
    providers.ecb_batch_body = json.dumps(body).encode()

    # A bad observation key fails its own series only.
    with pytest.raises(RateProviderUnavailableError, match="names none of its"):
        ensure_rates([("EUR", "USD"), ("EUR", "GBP")], MON, MON, db_path=db)
    assert get_rate(MON, "EUR", "USD", db_path=db) == Decimal("1.05")

    # A bad series key fails the batch, and each pair fetches on its own.
    series[f"0:{huge}:0:0:0"] = series.pop("0:1:0:0:0")
    providers.ecb_batch_body = json.dumps(body).encode()
    ensure_rates([("EUR", "GBP"), ("EUR", "JPY")], MON, MON, db_path=db)
    assert get_rate(MON, "EUR", "JPY", db_path=db) == Decimal("160.0")
