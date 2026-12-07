from __future__ import annotations

import logging
import math
import os
import sqlite3
import sys
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from currens.apis.rate_sources import (
    get_ecb_rates_for_currencies,
    get_exchange_rates_from_european_central_bank,
    get_exchange_rates_from_riksbank,
    get_riksbank_group_rates,
    get_swedish_bank_days,
    riksbank_group_chunks,
)
from currens.errors import (
    RateNotPublishedError,
    RateProviderUnavailableError,
    UnsupportedCurrencyError,
)
from currens.utils.currency import (
    CURRENCIES,
    get_currency_id_by_iso_code,
    get_currency_iso_code_by_id,
)
from currens.utils.narrowing import is_list, is_mapping, is_sequence

_LOGGER = logging.getLogger(__name__)


def _user_cache_dir() -> Path:
    """The per-user cache folder, from the standard library only (#35).

    `%LOCALAPPDATA%` on Windows, `~/Library/Caches` on macOS, elsewhere `$XDG_CACHE_HOME`
    (ignored unless absolute, as the XDG spec says) or `~/.cache`.
    """
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data)
        return Path.home() / "AppData" / "Local"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches"
    xdg_cache_home = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache_home and Path(xdg_cache_home).is_absolute():
        return Path(xdg_cache_home)
    return Path.home() / ".cache"


def _default_db_path() -> Path:
    """The default cache: `<user cache folder>/currens/exchange_rates.db` (#35).

    Outside the package, so an installed currens never writes into site-packages. Worked out
    only when the default is used, not at import: with no home directory (an arbitrary uid
    in a container) `import currens` still works for a caller that names its own cache.
    """
    try:
        return _user_cache_dir() / "currens" / "exchange_rates.db"
    except RuntimeError as error:
        raise RuntimeError(
            "currens found no user cache folder for its default cache; pass db_path= or"
            " call configure_service_database(path)"
        ) from error


# (id, name, iso_code) rows seeded into every cache's `currencies` table.
DEFAULT_CURRENCIES = tuple(
    (currency_id, name, iso_code) for currency_id, iso_code, name in CURRENCIES
)
EUR_CURRENCY_ID = 1
USD_CURRENCY_ID = 2
SEK_CURRENCY_ID = 3
# How far back a Riksbank bank day without a rate counts as "maybe late", not "final" (#22).
RIKSBANK_GAP_WINDOW_DAYS = 7

# None until a cache is chosen: the default is then worked out on first use.
_configured_db_path: Path | None = None


def _current_db_path() -> Path:
    return _default_db_path() if _configured_db_path is None else _configured_db_path


RateProvider = Literal["ECB", "Riksbank"]


@dataclass(frozen=True, slots=True)
class ExchangeRateRecord:
    """One rate: how many units of the rate currency one unit of the base currency buys (#1)."""

    exchange_rate_date: date
    rate: Decimal
    source: str
    base_currency_id: int
    rate_currency_id: int
    # Provenance (#23); None for rows cached before it was recorded.
    series_id: str | None = None
    """The provider's series, e.g. `SEKUSDPMI` or `EXR/D.USD.EUR.SP00.A`."""
    fetched_at: datetime | None = None
    """When currens fetched the rate from the provider (UTC)."""
    inverted: bool | None = None
    """True if `rate` is the reciprocal of the provider's own quote."""
    origin: str | None = None
    """`provider` for a fetch, the caller's `origin` for a row loaded with `store_rates`."""

    # Old field names, for attribute reads only: constructing a record or calling
    # dataclasses.replace() needs the new names.
    @property
    def value(self) -> Decimal:
        return self.rate

    @property
    def target_currency_id(self) -> int:
        return self.rate_currency_id


def configure_service_database(db_path: str | Path | None = None) -> None:
    """Point currens at the SQLite cache at `db_path` for all later calls (#40).

    Creates the file and its folder if missing, and creates or migrates the schema. With
    `db_path=None` it keeps the current path (by default `_default_db_path()`, in the user's
    cache folder) and only makes sure that cache exists. Every other public function's `db_path=` /
    `currens_db_path=` argument calls this first, before checking anything else, so it too
    repoints all later calls, even when that call then raises. Inside a
    `using_service_database` block the change lasts only until the block ends, when the
    block's previous path comes back.
    """
    global _configured_db_path
    if db_path is not None:
        _configured_db_path = Path(db_path).expanduser().resolve()
    else:
        _configured_db_path = _current_db_path()
    _configured_db_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_schema(_configured_db_path)


@contextmanager
def using_service_database(db_path: str | Path) -> Generator[Path]:
    """Point currens at `db_path` for the block, then point it back (#36).

    Yields the resolved path. On exit, normal or by exception, the previous path is restored
    by assignment only: the previous file is never created, migrated or touched. Blocks nest.
    """
    global _configured_db_path
    previous = _configured_db_path
    try:
        configure_service_database(db_path)
        yield _current_db_path()
    finally:
        _configured_db_path = previous


def store_rates(
    rates: Iterable[Sequence[object]],
    *,
    source: str,
    origin: str,
    currens_db_path: str | Path | None = None,
) -> int:
    """Load caller-supplied rates into the cache: `(date, base_code, rate_code, rate)` rows (#36).

    Every row is checked before anything is written, so one bad row writes nothing; the error
    names its date and pair (`2024-01-02 USD->SEK`). Refused: a date that is not a plain `date`
    (a `datetime` would be stored as a timestamp no lookup matches) and a rate that is not a
    `Decimal` (`TypeError`); an unknown code or a pair with neither EUR nor SEK
    (`UnsupportedCurrencyError`); a same-currency pair, which currens answers as 1 without a row,
    and a rate that is not finite and positive (`ValueError`). Codes are case-insensitive. An
    empty `source` or `origin` is a `ValueError` naming it, a value that is not a string a
    `TypeError`. Returns the number of rows.

    A row for the same date, pair and `source` is replaced in place: its value and `origin` are
    updated, its provenance (series, fetch time, direction) cleared, and it keeps its position.
    A row from another `source` is never replaced, and a lookup reads the oldest row for a date
    and pair, so a rate stored here does not win over one already cached from another source.
    A lookup serves a pair from its reverse row only when it has no usable row in its own
    direction. So a row is refused (`ValueError`) when its own direction has nothing for that
    date, in the cache or earlier in the batch, while its reverse does: stored, it would be
    served instead of that rate's reciprocal. Re-storing a direction already cached is fine.
    The provider fetch path does not check this, so a later fetch can still add the reverse.
    """
    configure_service_database(currens_db_path)
    _require_text("source", source)
    _require_text("origin", origin)
    checked = [_checked_rate_row(row) for row in rates]
    with _connect(_current_db_path()) as connection:
        # Checks and writes in one write transaction, so another process cannot store the
        # reverse pair between this check and the insert.
        connection.execute("BEGIN IMMEDIATE")
        _refuse_reverse_rows(connection, checked)
        connection.executemany(
            """
            INSERT INTO exchange_rates (
                source, exchange_rate_date, base_currency_id, target_currency_id, value,
                series_id, fetched_at, inverted, origin
            ) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
            ON CONFLICT (source, exchange_rate_date, base_currency_id, target_currency_id)
            DO UPDATE SET
                value = excluded.value,
                series_id = NULL,
                fetched_at = NULL,
                inverted = NULL,
                origin = excluded.origin
            """,
            [
                (source, when.isoformat(), base_id, rate_id, float(rate), origin)
                for when, base_id, rate_id, rate in checked
            ],
        )
        connection.commit()
    return len(checked)


def _refuse_reverse_rows(
    connection: sqlite3.Connection, checked: list[tuple[date, int, int, Decimal]]
) -> None:
    """Refuse a row that would displace the reciprocal of a cached or batched reverse row."""
    seen: set[tuple[date, int, int]] = set()
    for when, base_id, rate_id, _rate in checked:
        own_present = (when, base_id, rate_id) in seen or (
            _stored_record(connection, base_id, rate_id, when) is not None
        )
        if not own_present:
            label = (
                f"{when.isoformat()} {_code_from_id(base_id)}->{_code_from_id(rate_id)}"
            )
            reverse = _stored_record(connection, rate_id, base_id, when)
            if reverse is not None:
                raise ValueError(
                    f"{label}: the cache already holds the reverse pair for this date (source"
                    f" {reverse.source}) and this direction has no row, so the reverse is served"
                    " as its reciprocal; this row is refused."
                )
            if (when, rate_id, base_id) in seen:
                raise ValueError(
                    f"{label}: the batch also holds the reverse pair for this date."
                )
        seen.add((when, base_id, rate_id))


def _require_text(name: str, value: object) -> None:
    # `object`, not `str`: callers without a type checker can pass anything.
    if not isinstance(value, str):
        raise TypeError(
            f"store_rates' {name} must be a string, not {type(value).__name__}."
        )
    if not value.strip():
        raise ValueError(f"store_rates needs a non-empty {name}.")


def _checked_rate_row(row: object) -> tuple[date, int, int, Decimal]:
    if isinstance(row, str | bytes) or not is_sequence(row) or len(row) != 4:
        raise TypeError(
            f"each rate must be a (date, base, rate, Decimal) row, not {row!r}."
        )
    when, base_code, rate_code, rate = row
    label = f"{when} {str(base_code).upper()}->{str(rate_code).upper()}"
    if not isinstance(base_code, str) or not isinstance(rate_code, str):
        raise TypeError(f"{label}: currency codes must be strings.")
    if isinstance(when, datetime) or not isinstance(when, date):
        raise TypeError(f"{label}: the date must be a date, not {type(when).__name__}.")
    if not isinstance(rate, Decimal):
        raise TypeError(
            f"{label}: the rate must be a Decimal, not {type(rate).__name__}."
        )
    try:
        base_id = _currency_id_from_code(base_code)
        rate_id = _currency_id_from_code(rate_code)
        if base_id != rate_id:
            _require_provider_route(base_id, rate_id)
    except UnsupportedCurrencyError as exc:
        raise UnsupportedCurrencyError(f"{label}: {exc}") from exc
    if base_id == rate_id:
        raise ValueError(
            f"{label}: a same-currency pair is never stored; its rate is 1."
        )
    if not _is_usable_rate(rate):
        raise ValueError(f"{label}: rate {rate} is not finite and positive.")
    return when, base_id, rate_id, rate


def ensure_rates(
    pairs: Iterable[tuple[str, str]],
    start_date: date,
    end_date: date,
    *,
    db_path: str | Path | None = None,
) -> None:
    """Make sure every weekday from start_date to end_date is cached for each pair.

    `pairs` is read before the first request (up to its first unknown or unroutable pair), so
    pairs from one provider can share one (#41); each pair is then checked and stored on its
    own, in the order given.
    """
    configure_service_database(db_path)
    planned, deferred_error = _plan_pairs(pairs)
    prefetched = _prefetch(
        [
            _PlannedFetch(base_currency_id, rate_currency_id, start_date, end_date)
            for base_currency_id, rate_currency_id in planned
            if not _has_complete_coverage(
                base_currency_id, rate_currency_id, start_date, end_date
            )
        ]
    )
    for base_currency_id, rate_currency_id in planned:
        # Checked again: a pair stored just before (the same pair, or its reverse) may
        # cover this one now.
        if _has_complete_coverage(
            base_currency_id, rate_currency_id, start_date, end_date
        ):
            continue
        _fetch_and_store_pair(
            base_currency_id=base_currency_id,
            rate_currency_id=rate_currency_id,
            start_date=start_date,
            end_date=end_date,
            required_dates=None,
            prefetched=prefetched,
        )
    if deferred_error is not None:
        raise deferred_error


def ensure_rates_for_dates(
    pairs: Iterable[tuple[str, str]],
    required_dates: Iterable[date],
    *,
    db_path: str | Path | None = None,
) -> None:
    """Make sure each of required_dates is cached for each pair.

    `pairs` is read before the first request (up to its first unknown or unroutable pair), so
    pairs from one provider can share one (#41); each pair is then checked and stored on its
    own, in the order given.
    """
    configure_service_database(db_path)
    normalized_dates = sorted(set(required_dates))
    if not normalized_dates:
        return

    planned, deferred_error = _plan_pairs(pairs)
    plans: list[_PlannedFetch] = []
    for base_currency_id, rate_currency_id in planned:
        missing_dates = _missing_dates(
            base_currency_id, rate_currency_id, normalized_dates
        )
        if missing_dates:
            plans.append(
                _PlannedFetch(
                    base_currency_id,
                    rate_currency_id,
                    min(missing_dates),
                    max(missing_dates),
                )
            )
    prefetched = _prefetch(plans)

    for base_currency_id, rate_currency_id in planned:
        # Worked out again: a pair stored just before (the same pair, or its reverse) may
        # have filled some of these dates.
        missing_dates = _missing_dates(
            base_currency_id, rate_currency_id, normalized_dates
        )
        if not missing_dates:
            continue

        _fetch_and_store_pair(
            base_currency_id=base_currency_id,
            rate_currency_id=rate_currency_id,
            start_date=min(missing_dates),
            end_date=max(missing_dates),
            required_dates=missing_dates,
            prefetched=prefetched,
        )

        unresolved_dates = _missing_dates(
            base_currency_id, rate_currency_id, missing_dates
        )
        if unresolved_dates:
            missing_labels = ", ".join(
                value.isoformat() for value in unresolved_dates[:5]
            )
            raise RateNotPublishedError(
                "Exchange rate provider did not return exact-date coverage for "
                f"{_code_from_id(base_currency_id)}->{_code_from_id(rate_currency_id)}. "
                f"Missing dates include: {missing_labels}"
            )
    if deferred_error is not None:
        raise deferred_error


def _missing_dates(
    base_currency_id: int, rate_currency_id: int, dates: Iterable[date]
) -> list[date]:
    return [
        current_date
        for current_date in dates
        if _lookup_rate(base_currency_id, rate_currency_id, current_date) is None
    ]


def _plan_pairs(
    pairs: Iterable[tuple[str, str]],
) -> tuple[list[tuple[int, int]], Exception | None]:
    """The pairs to prefetch and process, in caller order, up to the first that cannot be (#41).

    Batching reads every pair before fetching any, yet a pair's error must still come after
    the pairs before it are stored, as when each pair was fetched in turn. So the first
    error (an unknown currency, a pair no provider publishes, or one raised while iterating
    `pairs`) is returned, to raise once those pairs are done. Same-currency pairs are
    dropped: they need no rate.
    """
    planned: list[tuple[int, int]] = []
    try:
        for base_currency, target_currency in pairs:
            base_currency_id = _currency_id_from_code(base_currency)
            rate_currency_id = _currency_id_from_code(target_currency)
            if base_currency_id == rate_currency_id:
                continue
            _require_provider_route(base_currency_id, rate_currency_id)
            planned.append((base_currency_id, rate_currency_id))
    except Exception as exc:  # re-raised by the caller, after the pairs before it
        return planned, exc
    return planned, None


@dataclass(frozen=True)
class _PlannedFetch:
    base_currency_id: int
    rate_currency_id: int
    start_date: date
    end_date: date


class _Prefetched:
    """Provider rows fetched in batches for several pairs (#41), handed to each pair in turn.

    Each series is kept with the range it was fetched for, or, for an ECB series that
    alone was unreadable, with its error.
    """

    def __init__(self) -> None:
        self._series: dict[
            tuple[RateProvider, str],
            tuple[date, date, list[object] | RateProviderUnavailableError],
        ] = {}

    def add(
        self,
        provider: RateProvider,
        start_date: date,
        end_date: date,
        results: Mapping[str, Sequence[object] | RateProviderUnavailableError],
    ) -> None:
        for code, rows in results.items():
            self._series[(provider, code)] = (
                start_date,
                end_date,
                rows if isinstance(rows, RateProviderUnavailableError) else list(rows),
            )

    def rows(
        self, provider: RateProvider, code: str, start_date: date, end_date: date
    ) -> list[object] | None:
        """The series' rows from start_date to end_date, or None when they were not
        prefetched (the pair then fetches them itself, as before #41).

        :raises RateProviderUnavailableError: the error the series alone failed with
        """
        entry = self._series.get((provider, code))
        if entry is None or start_date < entry[0] or end_date > entry[1]:
            return None
        rows = entry[2]
        if isinstance(rows, RateProviderUnavailableError):
            raise rows
        # Only the pair's own range: the batch covers every pair's, and a date outside it
        # must neither be stored for this pair nor count toward its coverage.
        return [row for row in rows if _row_within(row, start_date, end_date)]


def _row_within(row: object, start_date: date, end_date: date) -> bool:
    """Whether a raw provider row falls in start_date..end_date. A row whose date cannot
    be read is kept, so the pair's own checks reject it rather than drop it unseen."""
    try:
        when = _coerce_date(row.get("date")) if is_mapping(row) else None
    except (ValueError, TypeError):
        return True
    return when is None or start_date <= when <= end_date


def _provider_series(
    base_currency_id: int, rate_currency_id: int
) -> tuple[RateProvider, str]:
    """The provider of a pair and the currency naming its one series there: the ECB's
    EUR->X key (EUR/SEK included) or the Riksbank's SEK<X>PMI. Batches group by these."""
    provider = _require_provider_route(base_currency_id, rate_currency_id)
    anchor = EUR_CURRENCY_ID if provider == "ECB" else SEK_CURRENCY_ID
    foreign = rate_currency_id if base_currency_id == anchor else base_currency_id
    return provider, _code_from_id(foreign)


# The Riksbank answers HTTP 429 after about 8 quick anonymous calls; a batch of group calls
# stays well below that, so the pairs after it can still fetch on their own.
_RIKSBANK_GROUP_MAX_CALLS = 3


def _prefetch(plans: Sequence[_PlannedFetch]) -> _Prefetched:
    """Fetch the series of every planned pair in one batch per provider (#41).

    A provider is batched only when that saves calls: the ECB for two or more series, the
    Riksbank when group 130 needs fewer calls (one per 365 days of the range) than one per
    series, and at most _RIKSBANK_GROUP_MAX_CALLS of them. A series not batched is fetched
    by its pair, as before. So is every series of a batch request that failed: a pair then
    gets its own request and outcome, as before #41, and the pairs processed before a
    failure are stored, so a caller that retries makes progress (e.g. past a 429).
    """
    prefetched = _Prefetched()
    groups: dict[RateProvider, list[tuple[str, _PlannedFetch]]] = {}
    for plan in plans:
        provider, code = _provider_series(plan.base_currency_id, plan.rate_currency_id)
        groups.setdefault(provider, []).append((code, plan))
    for provider, members in groups.items():
        codes = sorted({code for code, _ in members})
        start_date = min(plan.start_date for _, plan in members)
        end_date = max(plan.end_date for _, plan in members)
        if len(codes) < 2:
            continue
        if provider == "Riksbank":
            group_calls = len(riksbank_group_chunks(start_date, end_date))
            if group_calls >= len(codes) or group_calls > _RIKSBANK_GROUP_MAX_CALLS:
                continue
        results: Mapping[str, Sequence[object] | RateProviderUnavailableError]
        try:
            if provider == "ECB":
                results = get_ecb_rates_for_currencies(
                    codes, start_date.isoformat(), end_date.isoformat()
                )
            else:
                results = get_riksbank_group_rates(codes, start_date, end_date)
        except RateProviderUnavailableError as exc:
            _LOGGER.info(
                "%s batch failed, fetching per pair instead: %s", provider, exc
            )
            continue
        prefetched.add(provider, start_date, end_date, results)
    return prefetched


def has_rate(
    calculation_date: date,
    base_currency: str,
    target_currency: str,
    *,
    db_path: str | Path | None = None,
) -> bool:
    configure_service_database(db_path)
    base_currency_id = _currency_id_from_code(base_currency)
    rate_currency_id = _currency_id_from_code(target_currency)
    if base_currency_id == rate_currency_id:
        return True
    if not _has_provider_route(base_currency_id, rate_currency_id):
        return False
    return (
        _lookup_rate(base_currency_id, rate_currency_id, calculation_date) is not None
    )


def provider_for(base_currency: str, target_currency: str) -> RateProvider:
    """Which provider currens asks for the pair: "ECB" or "Riksbank" (#33).

    The ECB when EUR is on either side (EUR/SEK included), else the Riksbank when SEK is.
    It reads no cache and makes no network call. Codes are case-insensitive, as in every
    other public function.

    Raises `UnsupportedCurrencyError` for an unknown code (checked first, so XYZ/XYZ raises
    it too) and for a pair with neither EUR nor SEK. Raises a plain `ValueError` for a
    same-currency pair (EUR/EUR, GBP/GBP): currens supports it, but no provider serves it,
    since `get_rate` answers 1 without asking one. `UnsupportedCurrencyError` is itself a
    `ValueError`, so a caller telling the two apart catches `UnsupportedCurrencyError` first.
    """
    base_currency_id = _currency_id_from_code(base_currency)
    rate_currency_id = _currency_id_from_code(target_currency)
    if base_currency_id == rate_currency_id:
        raise ValueError(
            f"{_code_from_id(base_currency_id)}->{_code_from_id(rate_currency_id)} is the same "
            "currency: no provider serves it, "
            "its rate is 1."
        )
    return _require_provider_route(base_currency_id, rate_currency_id)


def get_rate_record(
    calculation_date: date,
    base_currency: str,
    target_currency: str,
    *,
    db_path: str | Path | None = None,
) -> ExchangeRateRecord:
    """Like `get_rate`, but the whole record, so a caller can show where the rate came from (#23).

    `record.rate` equals what `get_rate` returns. The provenance fields are None for rows
    cached before they were recorded, and for the identity rate of a currency to itself.
    """
    configure_service_database(db_path)
    base_currency_id = _currency_id_from_code(base_currency)
    rate_currency_id = _currency_id_from_code(target_currency)
    if base_currency_id == rate_currency_id:
        return ExchangeRateRecord(
            exchange_rate_date=calculation_date,
            rate=Decimal("1"),
            source="identity",
            base_currency_id=base_currency_id,
            rate_currency_id=rate_currency_id,
        )
    _require_provider_route(base_currency_id, rate_currency_id)
    record = _lookup_record(base_currency_id, rate_currency_id, calculation_date)
    if record is None:
        get_rate(calculation_date, base_currency, target_currency, db_path=db_path)
        record = _lookup_record(base_currency_id, rate_currency_id, calculation_date)
    if record is None:  # get_rate raises first; kept so the return type holds
        raise RateNotPublishedError(
            f"Exchange rate not found for {base_currency} to {target_currency} on "
            f"{calculation_date.isoformat()}"
        )
    return record


def get_rate(
    calculation_date: date,
    base_currency: str,
    target_currency: str,
    *,
    db_path: str | Path | None = None,
) -> Decimal:
    configure_service_database(db_path)
    base_currency_id = _currency_id_from_code(base_currency)
    rate_currency_id = _currency_id_from_code(target_currency)
    if base_currency_id == rate_currency_id:
        return Decimal("1")
    _require_provider_route(base_currency_id, rate_currency_id)

    rate = _lookup_rate(base_currency_id, rate_currency_id, calculation_date)
    if rate is not None:
        return rate

    _fetch_and_store_pair(
        base_currency_id=base_currency_id,
        rate_currency_id=rate_currency_id,
        start_date=calculation_date,
        end_date=calculation_date,
        required_dates=[calculation_date],
    )
    rate = _lookup_rate(base_currency_id, rate_currency_id, calculation_date)
    if rate is None:
        raise RateNotPublishedError(
            f"Exchange rate not found for {base_currency} to {target_currency} on {calculation_date.isoformat()}"
        )
    return rate


def get_rates_for_period(
    base_currency: str,
    target_currency: str,
    start_date: date,
    end_date: date,
    *,
    db_path: str | Path | None = None,
) -> list[ExchangeRateRecord]:
    configure_service_database(db_path)
    ensure_rates(
        [(base_currency, target_currency)], start_date, end_date, db_path=db_path
    )
    base_currency_id = _currency_id_from_code(base_currency)
    rate_currency_id = _currency_id_from_code(target_currency)

    with _connect(_current_db_path()) as connection:
        rows = connection.execute(
            f"""
            SELECT {_RECORD_COLUMNS}
            FROM exchange_rates
            WHERE base_currency_id = ?
              AND target_currency_id = ?
              AND exchange_rate_date BETWEEN ? AND ?
            ORDER BY exchange_rate_date ASC, rowid ASC
            """,  # noqa: S608 - only the constant _RECORD_COLUMNS is interpolated
            (
                base_currency_id,
                rate_currency_id,
                start_date.isoformat(),
                end_date.isoformat(),
            ),
        ).fetchall()
    # Same rule as _stored_rate: skip rows that are not usable, and return one rate per
    # date (the first usable one), since a refetch can sit next to an old bad row.
    records: list[ExchangeRateRecord] = []
    seen_dates: set[date] = set()
    for row in rows:
        row_date = _coerce_date(row["exchange_rate_date"])
        if row_date in seen_dates:
            continue
        if not isinstance(row["value"], int | float) or not _is_usable_rate(
            row["value"]
        ):
            continue
        seen_dates.add(row_date)
        records.append(_record_from_row(row))
    return records


def _ensure_schema(db_path: Path) -> None:
    with _connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS currencies (
                id INTEGER NOT NULL PRIMARY KEY,
                name TEXT NOT NULL,
                iso_code TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS exchange_rates (
                source TEXT NOT NULL,
                exchange_rate_date TEXT NOT NULL,
                base_currency_id INTEGER NOT NULL,
                target_currency_id INTEGER NOT NULL,
                value REAL NOT NULL,
                PRIMARY KEY (source, exchange_rate_date, base_currency_id, target_currency_id),
                FOREIGN KEY (base_currency_id) REFERENCES currencies (id),
                FOREIGN KEY (target_currency_id) REFERENCES currencies (id)
            );
            """
        )
        connection.executemany(
            """
            INSERT OR IGNORE INTO currencies (id, name, iso_code)
            VALUES (?, ?, ?)
            """,
            DEFAULT_CURRENCIES,
        )
        _migrate(connection)
        connection.commit()


def _migrate(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        _delete_invalid_riksbank_rows(connection)
        connection.execute("PRAGMA user_version = 1")
    # Nullable provenance columns (#23); rows cached before keep NULLs. Checked on every
    # open, not gated on user_version: the legacy collector's --recreate (removed in #35)
    # recreated the table without them while the version in the file header stayed at 2.
    existing = {
        row[1] for row in connection.execute("PRAGMA table_info(exchange_rates)")
    }
    for column, sql_type in _PROVENANCE_COLUMNS:
        if column not in existing:
            connection.execute(
                f"ALTER TABLE exchange_rates ADD COLUMN {column} {sql_type}"
            )
    if version < 2:
        connection.execute("PRAGMA user_version = 2")


_PROVENANCE_COLUMNS = (
    ("series_id", "TEXT"),
    ("fetched_at", "TEXT"),
    ("inverted", "INTEGER"),
    ("origin", "TEXT"),
)


def _delete_invalid_riksbank_rows(connection: sqlite3.Connection) -> None:
    """Drop Riksbank rows that are provably wrong; the cache refetches them on demand.

    - Before v1 the service fetched USD<->SEK inverted (issue #10). USD/SEK has never
      been near 1, so USD->SEK below 1 or SEK->USD above 1 is an inverted row.
    - The legacy collector stored Riksbank series without SEK in the pair (as EUR->USD).

    A cache-integrity migration of rows currens itself wrote: it runs once, when a cache
    older than v1 is opened.
    """
    connection.execute(
        """
        DELETE FROM exchange_rates
        WHERE lower(source) = 'riksbank'
          AND (
                ? NOT IN (base_currency_id, target_currency_id)
             OR (base_currency_id = ? AND target_currency_id = ? AND value < 1)
             OR (base_currency_id = ? AND target_currency_id = ? AND value > 1)
          )
        """,
        (
            SEK_CURRENCY_ID,
            USD_CURRENCY_ID,
            SEK_CURRENCY_ID,
            SEK_CURRENCY_ID,
            USD_CURRENCY_ID,
        ),
    )


@contextmanager
def _connect(db_path: Path) -> Generator[sqlite3.Connection]:
    """Open the cache for one transaction: commit on success, roll back on error, then close.

    `with sqlite3.connect(...)` alone only commits or rolls back; the connection would stay
    open (a `ResourceWarning`, and on Windows a locked file) until garbage-collected.
    """
    connection = sqlite3.connect(db_path)
    try:
        connection.row_factory = sqlite3.Row
        with connection:
            yield connection
    finally:
        connection.close()


def _currency_id_from_code(currency_code: str) -> int:
    return get_currency_id_by_iso_code(currency_code)


def _lookup_rate(
    base_currency_id: int, rate_currency_id: int, calculation_date: date
) -> Decimal | None:
    record = _lookup_record(base_currency_id, rate_currency_id, calculation_date)
    return None if record is None else record.rate


def _lookup_record(
    base_currency_id: int, rate_currency_id: int, calculation_date: date
) -> ExchangeRateRecord | None:
    with _connect(_current_db_path()) as connection:
        direct = _stored_record(
            connection, base_currency_id, rate_currency_id, calculation_date
        )
        if direct is not None:
            return direct
        inverse = _stored_record(
            connection, rate_currency_id, base_currency_id, calculation_date
        )
        if inverse is not None:
            # Served as the reciprocal of the stored row, so relative to the provider's own
            # quote it is inverted exactly when the stored row was not.
            return replace(
                inverse,
                rate=Decimal("1") / inverse.rate,
                base_currency_id=base_currency_id,
                rate_currency_id=rate_currency_id,
                inverted=None if inverse.inverted is None else not inverse.inverted,
            )
    return None


def _stored_record(
    connection: sqlite3.Connection,
    base_currency_id: int,
    rate_currency_id: int,
    calculation_date: date,
) -> ExchangeRateRecord | None:
    # A stored row that is not finite and positive (written before #19/#20, or by hand) is
    # treated as missing, so it is refetched rather than served or divided by.
    rows = connection.execute(
        f"""
        SELECT {_RECORD_COLUMNS}
        FROM exchange_rates
        WHERE base_currency_id = ?
          AND target_currency_id = ?
          AND exchange_rate_date = ?
        ORDER BY rowid
        """,  # noqa: S608 - only the constant _RECORD_COLUMNS is interpolated
        (base_currency_id, rate_currency_id, calculation_date.isoformat()),
    ).fetchall()
    for row in rows:
        if isinstance(row["value"], int | float) and _is_usable_rate(row["value"]):
            return _record_from_row(row)
    return None


_RECORD_COLUMNS = (
    "exchange_rate_date, value, source, base_currency_id, target_currency_id,"
    " series_id, fetched_at, inverted, origin"
)


def _record_from_row(row: sqlite3.Row) -> ExchangeRateRecord:
    return ExchangeRateRecord(
        exchange_rate_date=_coerce_date(row["exchange_rate_date"]),
        rate=Decimal(str(row["value"])),
        source=str(row["source"]),
        base_currency_id=int(row["base_currency_id"]),
        rate_currency_id=int(row["target_currency_id"]),
        series_id=_text_or_none(row["series_id"]),
        fetched_at=_utc_datetime_or_none(row["fetched_at"]),
        inverted=row["inverted"] if row["inverted"] is None else bool(row["inverted"]),
        origin=_text_or_none(row["origin"]),
    )


# Provenance is informational: an unreadable value (hand-edited, another tool) reads as
# unknown, so it can never make get_rate fail where it served the rate before #23.
def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _utc_datetime_or_none(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _has_complete_coverage(
    base_currency_id: int,
    rate_currency_id: int,
    start_date: date,
    end_date: date,
) -> bool:
    required_dates = _business_dates_between(start_date, end_date)
    if not required_dates:
        return True
    return all(
        _lookup_rate(base_currency_id, rate_currency_id, current_date) is not None
        for current_date in required_dates
    )


def _business_dates_between(start_date: date, end_date: date) -> list[date]:
    current = start_date
    dates: list[date] = []
    while current <= end_date:
        if current.weekday() < 5:
            dates.append(current)
        current = date.fromordinal(current.toordinal() + 1)
    return dates


def _fetch_and_store_pair(
    *,
    base_currency_id: int,
    rate_currency_id: int,
    start_date: date,
    end_date: date,
    required_dates: Iterable[date] | None,
    prefetched: _Prefetched | None = None,
) -> None:
    fetched_records = _fetch_pair_from_provider(
        base_currency_id=base_currency_id,
        rate_currency_id=rate_currency_id,
        start_date=start_date,
        end_date=end_date,
        required_dates=required_dates,
        prefetched=prefetched,
    )
    with _connect(_current_db_path()) as connection:
        connection.executemany(
            """
            INSERT OR REPLACE INTO exchange_rates (
                source,
                exchange_rate_date,
                base_currency_id,
                target_currency_id,
                value,
                series_id,
                fetched_at,
                inverted,
                origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    record.source,
                    record.exchange_rate_date.isoformat(),
                    record.base_currency_id,
                    record.rate_currency_id,
                    float(record.rate),
                    record.series_id,
                    None
                    if record.fetched_at is None
                    else record.fetched_at.isoformat(),
                    None if record.inverted is None else int(record.inverted),
                    record.origin,
                )
                for record in fetched_records
            ],
        )
        connection.commit()


def _fetch_pair_from_provider(
    *,
    base_currency_id: int,
    rate_currency_id: int,
    start_date: date,
    end_date: date,
    required_dates: Iterable[date] | None,
    prefetched: _Prefetched | None = None,
) -> list[ExchangeRateRecord]:
    provider = _require_provider_route(base_currency_id, rate_currency_id)
    if provider == "ECB":
        fetched = _fetch_from_ecb(
            base_currency_id=base_currency_id,
            rate_currency_id=rate_currency_id,
            start_date=start_date,
            end_date=end_date,
            prefetched=prefetched,
        )
    else:
        fetched = _fetch_from_riksbank(
            base_currency_id=base_currency_id,
            rate_currency_id=rate_currency_id,
            start_date=start_date,
            end_date=end_date,
            prefetched=prefetched,
        )

    expected_dates = (
        set(required_dates)
        if required_dates is not None
        else set(_business_dates_between(start_date, end_date))
    )
    fetched_dates = {record.exchange_rate_date for record in fetched}
    missing = sorted(expected_dates - fetched_dates)
    if missing and provider == "Riksbank":
        _check_riksbank_gaps(missing, base_currency_id, rate_currency_id)
    if missing:
        missing_labels = ", ".join(value.isoformat() for value in missing[:5])
        raise RateNotPublishedError(
            "Exchange rate provider did not return exact-date coverage for "
            f"{_code_from_id(base_currency_id)}->{_code_from_id(rate_currency_id)}. "
            f"Missing dates include: {missing_labels}"
        )
    return fetched


def _provider_route(
    base_currency_id: int, rate_currency_id: int
) -> RateProvider | None:
    """The routing rule, the only copy (#33): EUR on either side is the ECB (EUR/SEK too),
    else SEK on either side is the Riksbank, else None (no provider publishes the pair)."""
    pair = (base_currency_id, rate_currency_id)
    if EUR_CURRENCY_ID in pair:
        return "ECB"
    if SEK_CURRENCY_ID in pair:
        return "Riksbank"
    return None


def _has_provider_route(base_currency_id: int, rate_currency_id: int) -> bool:
    return _provider_route(base_currency_id, rate_currency_id) is not None


def _require_provider_route(
    base_currency_id: int, rate_currency_id: int
) -> RateProvider:
    """Refuse a pair with neither EUR nor SEK, before any cache or coverage check (#24, #31).

    No provider publishes such a pair, and a cross rate would be a derived figure, not an
    official one; for tax use that is the caller's choice. Checking first keeps a cached row
    (e.g. loaded with `store_rates`) or a range without business dates from slipping past.
    """
    provider = _provider_route(base_currency_id, rate_currency_id)
    if provider is None:
        raise UnsupportedCurrencyError(
            f"No provider publishes {_code_from_id(base_currency_id)}->"
            f"{_code_from_id(rate_currency_id)}: one side must be EUR (ECB) or SEK "
            "(Riksbank). Convert through EUR or SEK explicitly."
        )
    return provider


def _check_riksbank_gaps(
    missing: list[date], base_currency_id: int, rate_currency_id: int
) -> None:
    """Raise RateProviderUnavailableError if a missing Riksbank date may still get a rate (#22).

    An empty Riksbank answer reads as "not published", which lets a caller walk back a day.
    That is right for a Swedish holiday, but a recent bank day without a rate may be a late
    publication or an outage. Only weekdays from yesterday back RIKSBANK_GAP_WINDOW_DAYS are
    in question, and only for those is the Riksbank calendar asked (one call, that range):
    - a bank day: RateProviderUnavailableError, the answer is unknown;
    - a holiday: not published, as before;
    - calendar unreachable or unreadable: RateProviderUnavailableError, never a guess.
    Every other date stays "not published" without a calendar call, so a calendar failure
    cannot change it: today or later (the rate appears in the afternoon), weekends, and
    older dates, where a gap is final (11 years of history show it is rare, e.g. SEKEURPMI
    on 2022-02-02).
    """
    today = _stockholm_today()
    in_window = [
        missing_date
        for missing_date in missing
        if missing_date.weekday() < 5
        and 1 <= (today - missing_date).days <= RIKSBANK_GAP_WINDOW_DAYS
    ]
    if not in_window:
        return
    days = get_swedish_bank_days(min(in_window).isoformat(), max(in_window).isoformat())
    pair = f"{_code_from_id(base_currency_id)}->{_code_from_id(rate_currency_id)}"
    for missing_date in in_window:
        is_bank_day = days.get(missing_date.isoformat())
        if is_bank_day is None:
            raise RateProviderUnavailableError(
                f"Riksbank calendar has no entry for {missing_date.isoformat()}"
            )
        if is_bank_day:
            raise RateProviderUnavailableError(
                f"Riksbank returned no {pair} rate for {missing_date.isoformat()}, a Swedish "
                "bank day: it may be published late, so the rate is unknown, not absent."
            )


def _stockholm_today() -> date:
    return datetime.now(ZoneInfo("Europe/Stockholm")).date()


def _fetch_from_ecb(
    *,
    base_currency_id: int,
    rate_currency_id: int,
    start_date: date,
    end_date: date,
    prefetched: _Prefetched | None = None,
) -> list[ExchangeRateRecord]:
    is_reversed = rate_currency_id == EUR_CURRENCY_ID
    api_base_currency_id = EUR_CURRENCY_ID if is_reversed else base_currency_id
    api_rate_currency_id = base_currency_id if is_reversed else rate_currency_id
    rows: object = (
        None
        if prefetched is None
        else prefetched.rows(
            "ECB", _code_from_id(api_rate_currency_id), start_date, end_date
        )
    )
    if rows is None:
        rows = get_exchange_rates_from_european_central_bank(
            api_base_currency_id,
            api_rate_currency_id,
            start_date.isoformat(),
            end_date.isoformat(),
        )
    return _normalize_provider_rows(
        rows=rows,
        source="EuropeanCentralBank",
        base_currency_id=base_currency_id,
        rate_currency_id=rate_currency_id,
        invert_rate=is_reversed,
        series_id=(
            f"EXR/D.{_code_from_id(api_rate_currency_id)}."
            f"{_code_from_id(api_base_currency_id)}.SP00.A"
        ),
    )


def _fetch_from_riksbank(
    *,
    base_currency_id: int,
    rate_currency_id: int,
    start_date: date,
    end_date: date,
    prefetched: _Prefetched | None = None,
) -> list[ExchangeRateRecord]:
    # Riksbank series (e.g. SEKUSDPMI) quote SEK per 1 unit of the foreign currency,
    # so they are already X->SEK and only SEK->X needs the reciprocal.
    if base_currency_id == SEK_CURRENCY_ID:
        foreign_currency_id = rate_currency_id
        is_reversed = True
    elif rate_currency_id == SEK_CURRENCY_ID:
        foreign_currency_id = base_currency_id
        is_reversed = False
    else:
        raise ValueError("Riksbank fetch requires SEK as the base or rate currency.")

    rows: object = (
        None
        if prefetched is None
        else prefetched.rows(
            "Riksbank", _code_from_id(foreign_currency_id), start_date, end_date
        )
    )
    if rows is None:
        rows = get_exchange_rates_from_riksbank(
            foreign_currency_id,
            start_date.isoformat(),
            end_date.isoformat(),
        )
    return _normalize_provider_rows(
        rows=rows,
        source="Riksbank",
        base_currency_id=base_currency_id,
        rate_currency_id=rate_currency_id,
        invert_rate=is_reversed,
        series_id=f"SEK{_code_from_id(foreign_currency_id)}PMI",
    )


def _normalize_provider_rows(
    *,
    rows: object,
    source: str,
    base_currency_id: int,
    rate_currency_id: int,
    invert_rate: bool,
    series_id: str | None = None,
) -> list[ExchangeRateRecord]:
    is_data_envelope = False
    if is_mapping(rows) and "data" in rows:
        is_data_envelope = True
        rows = rows["data"]
    # Anything but a list is a malformed answer; iterating a dict would read as "not published".
    if not is_list(rows):
        raise RateProviderUnavailableError(
            f"Unexpected response from {source}: expected a list of rows, got {rows!r}"
        )
    records: list[ExchangeRateRecord] = []
    rate_by_date: dict[date, Decimal] = {}
    fetched_at = datetime.now(UTC)
    for item in rows:
        # A bad row must raise, never be skipped: a skipped row reads as "not published".
        try:
            if not is_mapping(item):
                raise TypeError("a row must be a JSON object")
            item_date = _coerce_date(item.get("date"))
            raw_value = item.get("value")
            if raw_value is None:
                continue
            if not isinstance(raw_value, str | int | float):
                raise TypeError(
                    f"a rate must be a number, not {type(raw_value).__name__}"
                )
            if not is_data_envelope and math.isnan(float(raw_value)):
                continue
            provider_rate = Decimal(str(raw_value))
            rate = Decimal("1") / provider_rate if invert_rate else provider_rate
        except (ValueError, ArithmeticError, AttributeError, TypeError) as exc:
            raise RateProviderUnavailableError(
                f"Unreadable row from {source}: {item!r} ({exc})"
            ) from exc
        # Checked before anything is cached: a zero would later divide by zero on the reverse pair.
        if not _is_usable_rate(rate):
            raise RateProviderUnavailableError(
                f"Rate from {source} is not a finite positive number: {item!r}"
            )
        # The cache keeps one row per date, so a second, different rate would silently win.
        if item_date in rate_by_date:
            if rate_by_date[item_date] != rate:
                raise RateProviderUnavailableError(
                    f"{source} returned conflicting rates for {item_date.isoformat()}: "
                    f"{rate_by_date[item_date]} and {rate}"
                )
            continue
        rate_by_date[item_date] = rate
        records.append(
            ExchangeRateRecord(
                exchange_rate_date=item_date,
                rate=rate,
                source=source,
                base_currency_id=base_currency_id,
                rate_currency_id=rate_currency_id,
                series_id=series_id,
                fetched_at=fetched_at,
                inverted=invert_rate,
                origin="provider",
            )
        )
    return records


def _is_usable_rate(value: Decimal | float) -> bool:
    """A rate can be stored, served and inverted only if it is finite and positive.

    Judged as the float the cache stores, so a Decimal that rounds to 0.0 or overflows to
    infinity is refused before it is cached, not silently served as missing afterwards.
    """
    if isinstance(value, Decimal):
        if not value.is_finite():  # also covers sNaN, which float() refuses to convert
            return False
        value = float(value)
    return math.isfinite(value) and value > 0


def _coerce_date(value: object) -> date:
    if isinstance(value, date):
        return value
    if value is None:
        raise ValueError("Date value is required.")
    return datetime.strptime(str(value), "%Y-%m-%d").date()  # noqa: DTZ007 - only the date is kept


def _code_from_id(currency_id: int) -> str:
    return get_currency_iso_code_by_id(currency_id)
