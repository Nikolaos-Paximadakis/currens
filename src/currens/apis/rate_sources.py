"""
This module contains functions to fetch data from external APIs.
"""

import json
from collections.abc import Collection
from datetime import date, timedelta
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from currens.errors import RateProviderUnavailableError, UnsupportedCurrencyError
from currens.utils.currency import get_currency_iso_code_by_id
from currens.utils.narrowing import is_list, is_mapping, item

# A batch answer is larger than a one-pair answer: 29 ECB series over 11 years took 19 s.
_DEFAULT_TIMEOUT_SECONDS = 10
_BATCH_TIMEOUT_SECONDS = 60
# SWEA refuses a group interval longer than one year (HTTP 400); 365 dates always fit.
RIKSBANK_GROUP_MAX_DAYS = 365
_ECB_ENTRYPOINT = "https://data-api.ecb.europa.eu/service/data/EXR"
_RIKSBANK_ENTRYPOINT = "https://api.riksbank.se/swea/v1"


def get_exchange_rates_from_riksbank(
    rate_currency_id: int, start_date: str, end_date: str | None = None
) -> object:
    """
    Get exchange rates from the Riksbank
    :param rate_currency_id: ID of the foreign currency; the series quotes SEK per 1 unit of it
    :param start_date: Start date for fetching exchange rates
    :return: The decoded JSON, a list of dicts with date and value (the caller checks its
        shape); empty when nothing is published
    :raises RateProviderUnavailableError: if the Riksbank could not be reached
    """
    symbol = get_currency_iso_code_by_id(rate_currency_id)
    if symbol == "SEK":
        raise UnsupportedCurrencyError("The Riksbank publishes no SEK->SEK series.")
    # Group 130 names every series SEK<CUR>PMI, quoting SEK per 1 unit of <CUR> (#24).
    series_id = f"SEK{symbol}PMI"

    url = f"{_RIKSBANK_ENTRYPOINT}/Observations/{series_id}/{start_date}"
    if end_date:
        url += f"/{end_date}"
    data = _load_json(url)
    # 204 No Content (e.g. a Riksbank holiday) means no observations.
    return [] if data is None else data


def get_swedish_bank_days(start_date: str, end_date: str) -> dict[str, bool]:
    """Whether each date from start_date to end_date (YYYY-MM-DD) is a Swedish bank day.

    Uses the Riksbank's own calendar (SWEA `CalendarDays`), so a date it skips on purpose
    can be told apart from a gap (#22).
    :return: {"YYYY-MM-DD": is_bank_day} for every date in the range
    :raises RateProviderUnavailableError: if the calendar could not be fetched or read
    """
    url = f"{_RIKSBANK_ENTRYPOINT}/CalendarDays/{start_date}/{end_date}"
    data = _load_json(url)
    days: dict[str, object] = {}
    try:
        if not is_list(data):
            raise TypeError(f"expected a list of days, got {data!r}")
        for day in data:
            days[str(item(day, "calendarDate"))[:10]] = item(day, "swedishBankday")
    except (KeyError, IndexError, TypeError) as exc:
        raise RateProviderUnavailableError(
            f"Unexpected Riksbank calendar response for {start_date}..{end_date}: {exc!r}"
        ) from exc
    bank_days: dict[str, bool] = {}
    for when, flag in days.items():
        if not isinstance(flag, bool):
            raise RateProviderUnavailableError(
                f"Riksbank calendar for {start_date}..{end_date} has a non-boolean swedishBankday"
            )
        bank_days[when] = flag
    return bank_days


def get_exchange_rates_from_european_central_bank(
    base_currency_id: int,
    rate_currency_id: int,
    start_date: str,
    end_date: str,
) -> list[dict[str, object]]:
    """
    Get exchange rates from the European Central Bank using SDMX-JSON
    :param base_currency_id: ID of the base currency (e.g., EUR)
    :param rate_currency_id: ID of the rate currency (e.g., SEK): units of it per 1 base unit
    :param start_date: Start date in YYYY-MM-DD
    :param end_date: End date in YYYY-MM-DD
    :return: List of dicts with date and exchange rate value; empty when nothing is published
    :raises RateProviderUnavailableError: if the ECB could not be reached
    """
    base_currency: str = get_currency_iso_code_by_id(base_currency_id)
    rate_currency: str = get_currency_iso_code_by_id(rate_currency_id)
    # API building blocks
    entrypoint = "https://data-api.ecb.europa.eu/service/"  # "https://data.ecb.europa.eu/sdmx/2.1/"
    resource = "data"
    flow_ref = "EXR"
    key = f"D.{rate_currency}.{base_currency}.SP00.A"  # The key lists the rate currency first
    request_url = f"{entrypoint}{resource}/{flow_ref}/{key}"

    # Parameters
    parameters = {
        "startPeriod": start_date,
        "endPeriod": end_date,
        "format": "jsondata",
        "detail": "dataonly",
    }
    query_string = urlencode(parameters)
    data = _load_json(f"{request_url}?{query_string}")
    # The ECB answers 200 with an empty body for days without a fixing.
    if data is None:
        return []

    try:
        # Navigate to the "observations" key
        observations = item(
            item(item(item(item(data, "dataSets"), 0), "series"), "0:0:0:0:0"),
            "observations",
        )

        # Navigate to the "TIME_PERIOD" values for the dates
        time_periods = item(
            item(item(item(item(data, "structure"), "dimensions"), "observation"), 0),
            "values",
        )
        if not is_mapping(observations) or not is_list(time_periods):
            raise TypeError(
                f"observations {observations!r} or periods {time_periods!r} have the wrong type"
            )

        dates = [item(time, "id") for time in time_periods]
        # An observation's key is the index of its period, so pair them by key, never by
        # position, and refuse a series where the two do not line up one to one.
        if set(observations) != {str(index) for index in range(len(dates))}:
            raise RateProviderUnavailableError(
                f"ECB observations for {key} do not line up with its periods: "
                f"keys {sorted(map(str, observations))} for {len(dates)} periods"
            )
        date_value_pairs: list[dict[str, object]] = []
        for index, day in enumerate(dates):
            observation = observations[str(index)]
            if not is_list(observation) or not observation:
                raise RateProviderUnavailableError(
                    f"Unexpected ECB observation for {key} on {day}: {observation!r}"
                )
            date_value_pairs.append({"date": day, "value": observation[0]})
    except (KeyError, IndexError, TypeError) as exc:
        raise RateProviderUnavailableError(
            f"Unexpected ECB response shape for {key}: {exc!r}"
        ) from exc

    return date_value_pairs


def riksbank_group_chunks(start_date: date, end_date: date) -> list[tuple[date, date]]:
    """Split start_date..end_date (inclusive) into consecutive, non-overlapping intervals
    of at most RIKSBANK_GROUP_MAX_DAYS dates each, the most SWEA serves for a group."""
    chunks: list[tuple[date, date]] = []
    current = start_date
    while current <= end_date:
        # Measured from end_date, so no date past it is ever made (that overflows at date.max).
        if (end_date - current).days < RIKSBANK_GROUP_MAX_DAYS:
            chunks.append((current, end_date))
            break
        chunk_end = current + timedelta(days=RIKSBANK_GROUP_MAX_DAYS - 1)
        chunks.append((current, chunk_end))
        current = chunk_end + timedelta(days=1)
    return chunks


def get_riksbank_group_rates(
    foreign_currencies: Collection[str], start_date: date, end_date: date
) -> dict[str, list[object]]:
    """Riksbank rows for several SEK<CUR>PMI series at once, from group 130 (#41).

    One SWEA `Observations/ByGroup/130` call per chunk of `riksbank_group_chunks`, in place
    of one call per series. Group 130 also holds series currens does not use (SEKETT,
    closed currencies); their rows are dropped unread.
    :param foreign_currencies: ISO codes; each series quotes SEK per 1 unit of the currency
    :return: {code: raw rows ({"date", "value", ...}, checked by the caller)} with every
        requested code present, empty when nothing is published for it
    :raises RateProviderUnavailableError: if a chunk could not be fetched, or holds a row
        that cannot be told apart by its series
    """
    series_codes = {f"SEK{code}PMI": code for code in foreign_currencies}
    rows: dict[str, list[object]] = {code: [] for code in foreign_currencies}
    for chunk_start, chunk_end in riksbank_group_chunks(start_date, end_date):
        url = (
            f"{_RIKSBANK_ENTRYPOINT}/Observations/ByGroup/130/"
            f"{chunk_start.isoformat()}/{chunk_end.isoformat()}"
        )
        data = _load_json(url, timeout=_BATCH_TIMEOUT_SECONDS)
        # 204 No Content: no series has a rate in this chunk (e.g. a Riksbank holiday).
        if data is None:
            continue
        if not is_list(data):
            raise RateProviderUnavailableError(
                f"Unexpected Riksbank group response for {url}: expected a list, got {data!r}"
            )
        for row in data:
            series_id = row.get("seriesId") if is_mapping(row) else None
            # A row without its series cannot be given to a pair, and skipping it could
            # read as "not published" for the pair it belonged to.
            if not isinstance(series_id, str):
                raise RateProviderUnavailableError(
                    f"Riksbank group row without a series id from {url}: {row!r}"
                )
            code = series_codes.get(series_id)
            if code is not None:
                rows[code].append(row)
    return rows


_ECB_SERIES_DIMENSIONS = (
    "FREQ",
    "CURRENCY",
    "CURRENCY_DENOM",
    "EXR_TYPE",
    "EXR_SUFFIX",
)


def get_ecb_rates_for_currencies(
    rate_currencies: Collection[str], start_date: str, end_date: str
) -> dict[str, list[dict[str, object]] | RateProviderUnavailableError]:
    """ECB rows for several EUR->X series at once, through one `+` key (#41).

    The answer lists the series under keys like `0:N:0:0:0`, where N indexes the CURRENCY
    values of `structure.dimensions.series` (sorted by the ECB, not in request order), and
    one time axis for all of them: a series without a fixing on a date omits its key.
    :param rate_currencies: ISO codes (not EUR); each series quotes them per 1 EUR
    :return: {code: rows of {"date", "value"}, or the error that series alone failed with},
        with every requested code present, empty when nothing is published for it
    :raises RateProviderUnavailableError: if the ECB could not be reached, or the shared
        structure of its answer is unreadable
    """
    codes = sorted(set(rate_currencies))
    key = f"D.{'+'.join(codes)}.EUR.SP00.A"
    parameters = {
        "startPeriod": start_date,
        "endPeriod": end_date,
        "format": "jsondata",
        "detail": "dataonly",
    }
    data = _load_json(
        f"{_ECB_ENTRYPOINT}/{key}?{urlencode(parameters)}",
        timeout=_BATCH_TIMEOUT_SECONDS,
    )
    results: dict[str, list[dict[str, object]] | RateProviderUnavailableError] = {
        code: [] for code in codes
    }
    # The ECB answers 200 with an empty body when no series has a fixing in the range.
    if data is None:
        return results
    try:
        dimensions = item(item(data, "structure"), "dimensions")
        series_dimensions = item(dimensions, "series")
        time_periods = item(item(item(dimensions, "observation"), 0), "values")
        series = item(item(item(data, "dataSets"), 0), "series")
        if (
            not is_list(series_dimensions)
            or not is_list(time_periods)
            or not is_mapping(series)
        ):
            raise TypeError("series dimensions, periods or series have the wrong type")
        dimension_values: dict[str, list[str]] = {}
        for dimension in series_dimensions:
            values = item(dimension, "values")
            if not is_list(values):
                raise TypeError(f"dimension values {values!r} are not a list")
            dimension_values[str(item(dimension, "id"))] = [
                str(item(value, "id")) for value in values
            ]
        dates = [str(item(period, "id")) for period in time_periods]
    except (KeyError, IndexError, TypeError) as exc:
        raise RateProviderUnavailableError(
            f"Unexpected ECB response shape for {key}: {exc!r}"
        ) from exc
    # The positions in a series key follow the series dimensions, in this order.
    if tuple(dimension_values) != _ECB_SERIES_DIMENSIONS or any(
        dimension_values[name] != [fixed]
        for name, fixed in (
            ("FREQ", "D"),
            ("CURRENCY_DENOM", "EUR"),
            ("EXR_TYPE", "SP00"),
            ("EXR_SUFFIX", "A"),
        )
    ):
        raise RateProviderUnavailableError(
            f"Unexpected ECB series dimensions for {key}: {dimension_values!r}"
        )
    currencies = dimension_values["CURRENCY"]
    seen: set[str] = set()
    for series_key, body in series.items():
        parts = str(series_key).split(":")
        if (
            len(parts) != len(_ECB_SERIES_DIMENSIONS)
            or parts[0] != "0"
            or parts[2:] != ["0", "0", "0"]
            or (currency_index := _index(parts[1], len(currencies))) is None
        ):
            raise RateProviderUnavailableError(
                f"Unexpected ECB series key {series_key!r} for {key}"
            )
        code = currencies[currency_index]
        if code not in results:
            raise RateProviderUnavailableError(
                f"ECB returned a series for {code}, which {key} did not ask for"
            )
        if code in seen:
            raise RateProviderUnavailableError(
                f"ECB returned two series for {code} in {key}"
            )
        seen.add(code)
        results[code] = _ecb_series_rows(body, dates, f"D.{code}.EUR.SP00.A")
    return results


def _ecb_series_rows(
    body: object, dates: list[str], key: str
) -> list[dict[str, object]] | RateProviderUnavailableError:
    """The {"date", "value"} rows of one series of a batch answer, or why it is unreadable.

    The series may skip dates of the shared time axis, but every key it has must name one.
    """
    observations = body.get("observations") if is_mapping(body) else None
    if not is_mapping(observations):
        return RateProviderUnavailableError(
            f"Unexpected ECB series for {key}: {body!r}"
        )
    rows: list[dict[str, object]] = []
    for index in sorted(observations, key=str):
        position = str(index)
        period_index = _index(position, len(dates))
        if period_index is None:
            return RateProviderUnavailableError(
                f"ECB observation key {position!r} for {key} names none of its "
                f"{len(dates)} periods"
            )
        observation = observations[index]
        day = dates[period_index]
        if not is_list(observation) or not observation:
            return RateProviderUnavailableError(
                f"Unexpected ECB observation for {key} on {day}: {observation!r}"
            )
        rows.append({"date": day, "value": observation[0]})
    rows.sort(key=lambda row: str(row["date"]))
    return rows


def _index(text: str, size: int) -> int | None:
    """`text` as an index into a list of `size` items, or None unless it is one: plain ASCII
    digits, short enough that `int` never refuses it (Python caps digits at 4300)."""
    if not (text.isascii() and text.isdigit()):
        return None
    digits = text.lstrip("0") or "0"  # "007" is 7, as int() reads it
    if len(digits) > len(str(size)):
        return None
    index = int(digits)
    return index if index < size else None


def _load_json(url: str, *, timeout: float = _DEFAULT_TIMEOUT_SECONDS) -> object:
    """Fetch and decode a JSON response.

    Returns None when the provider answers successfully with no content (HTTP 204, or an
    empty body), which both the Riksbank and the ECB use for dates without a published rate.
    """
    try:
        # Every url is built in this module from a fixed https:// provider address.
        with urlopen(url, timeout=timeout) as response:  # noqa: S310 - fixed https URLs
            status = response.status
            body = response.read()
    except HTTPError as exc:
        # An HTTPError is also an open response; close it, since the chained cause keeps
        # it alive (Python 3.14 warns about an HTTPError collected unclosed).
        exc.close()
        raise RateProviderUnavailableError(
            f"Rate provider returned HTTP {exc.code} for {url}"
        ) from exc
    # URLError, timeouts and dropped connections are all OSError subclasses.
    except (OSError, HTTPException) as exc:
        raise RateProviderUnavailableError(
            f"Unable to reach rate provider at {url}: {exc}"
        ) from exc

    if status == 204 or not body.strip():
        return None
    try:
        data: object = json.loads(body)
    except ValueError as exc:
        raise RateProviderUnavailableError(
            f"Rate provider returned an unparseable response for {url}"
        ) from exc
    # Neither provider sends a JSON null for "no rate" (that is 204 or an empty body), and
    # returning None here would make it read as one.
    if data is None:
        raise RateProviderUnavailableError(
            f"Rate provider returned a JSON null for {url}"
        )
    return data
