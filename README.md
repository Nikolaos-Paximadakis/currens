# currens

`currens` is a standalone exchange-rate cache for official ECB and Riksbank rates. It owns provider fetches, local FX caching and exact-date lookup, and is used in-process as a Python library.

## Installation

```bash
uv add currens        # or: pip install currens
```

While currens is `0.x`, pin the minor version (`currens>=0.1,<0.2`): a minor release may change
the public API.

For development, from a checkout:

```bash
uv sync
```

## Quickstart

```python
from datetime import date, timedelta
from decimal import Decimal

import currens

day = date(2025, 4, 16)

# How many US dollars one euro buys on that day: a Decimal, fetched from the ECB
# on first use and answered from the local cache after that.
eur_usd = currens.get_rate(day, "EUR", "USD")

# Any pair with SEK on one side (and no EUR) comes from the Riksbank.
usd_sek = currens.get_rate(day, "USD", "SEK")

# The same rate with where it came from.
record = currens.get_rate_record(day, "EUR", "USD")
print(record.rate, record.source, record.series_id, record.fetched_at)


# Weekends and holidays have no rate: walk back to the last published day.
def rate_on_or_before(day: date, base: str, target: str) -> tuple[date, Decimal]:
    for back in range(10):
        candidate = day - timedelta(days=back)
        try:
            return candidate, currens.get_rate(candidate, base, target)
        except currens.RateNotPublishedError:
            continue
    raise LookupError(f"no {base}->{target} rate in the 10 days up to {day}")


# Saturday 19 April 2025 (Easter weekend): no rate that day or on Good Friday, so Thursday's.
print(rate_on_or_before(date(2025, 4, 19), "EUR", "USD"))

# Fetch the dates you will need up front; pairs from the same provider share a request.
currens.ensure_rates_for_dates(
    [("EUR", "USD"), ("USD", "SEK")], [date(2025, 4, 14), date(2025, 4, 15)]
)
```

Two errors matter in practice. `RateNotPublishedError` means the provider answered and has
no rate for that date: a weekend, a holiday, or a date not published yet (today before the
afternoon fixing, or a future date). Walking back a day makes sense for a past date, but for
today it silently gives yesterday's rate, so decide whether that is what you want.
`RateProviderUnavailableError` means the answer is unknown: the provider could not be reached,
or a recent Swedish bank day has no Riksbank rate yet (only the Riksbank has this late-publication
check; a late ECB fixing reads as not published). Retry later; don't walk back past it.
A pair currens cannot serve raises `UnsupportedCurrencyError`.

## Supported Pairs

A pair needs EUR or SEK on one side, and both currencies from the list under
[Currencies](https://github.com/Nikolaos-Paximadakis/currens#currencies):

| Pair | Provider | Examples |
|---|---|---|
| EUR on either side (EUR/SEK included) | ECB euro reference rates | `EUR`→`USD`, `GBP`→`EUR` |
| SEK on either side, no EUR | Riksbank daily rates | `USD`→`SEK`, `SEK`→`NOK` |
| neither EUR nor SEK | none: `UnsupportedCurrencyError` | `USD`→`GBP` |

currens does not derive cross rates: every rate is the one the central bank published (or its
reciprocal, for the reverse direction). For `USD`→`GBP`, convert through EUR or SEK yourself
and decide which official rates that calculation should use. `provider_for(base, target)` tells
you which provider a pair goes to without fetching anything. `get_rate` returns 1 for a
currency to itself (`provider_for` raises `ValueError` for one, since no provider serves it).

## Caching

- Every lookup checks the local SQLite cache first and asks the provider only when something is
  missing. A published reference rate does not change, so a cached one is never stale. A request
  covers a span of dates (the whole period for `ensure_rates` and `get_rates_for_period`, the
  first to the last missing date for `ensure_rates_for_dates`), so dates already cached inside it
  may be fetched again and replaced with the same rate.
- A rate cached for one direction also answers the reverse pair (its reciprocal).
- `ensure_rates` and `ensure_rates_for_dates` fetch several pairs from one provider together: one
  ECB request for all of them, and from the Riksbank one request per 365 days of the span (at most
  three) when that is fewer than one per currency. To group them, they read the list of pairs
  before the first request. If a batch request fails, each pair makes its own request as
  before. Each pair is still checked and stored on its own, in the order given,
  and the first pair that fails raises after the pairs before it are stored.
- Only successful answers are cached, and all or nothing per pair: a pair where any required date
  has no rate stores none of them. A date with no rate is asked again next time, so a rate published
  later in the day is picked up.
- `get_rate`, `get_rate_record` and `ensure_rates_for_dates` require a rate for every date they
  are given. `ensure_rates` and `get_rates_for_period` require every weekday of the period, so a
  provider holiday inside it raises `RateNotPublishedError`; use `ensure_rates_for_dates` for the
  dates you actually need.
- The ECB publishes its rates around 16:00 CET and the Riksbank in the afternoon (Stockholm time).
  Asking for today's rate earlier raises `RateNotPublishedError`.
- The cache lives in the user's cache folder by default; see [Database](https://github.com/Nikolaos-Paximadakis/currens#database)
  for where, and for using a file of your own.

## What It Owns

- ECB and Riksbank exchange-rate fetching
- local SQLite FX cache storage
- exact-date rate lookup for any pair with `EUR` or `SEK` on one side (the 30 currencies listed under [Currencies](https://github.com/Nikolaos-Paximadakis/currens#currencies))
- period prefetch and date-specific prefetch
- loading rates a caller already holds (`store_rates`)
- an in-process Python API

## Public API

The public API is what the top-level `currens` package exports (its `__all__`): the functions
below, `ExchangeRateRecord`, `RateProvider` and the three error classes. Import them from
`currens`, e.g. `from currens import get_rate`. Submodules (`currens.service`, `currens.apis`,
`currens.utils`, `currens.__main__`) and `_`-prefixed names are internal and may change in any
release. currens is `0.x`: a minor release may still change the public API, and the changelog
will say so ([CHANGELOG.md](https://github.com/Nikolaos-Paximadakis/currens/blob/main/CHANGELOG.md)).
Arguments after `*` are keyword-only.

- `ensure_rates(pairs, start_date, end_date, *, db_path=None)`
- `ensure_rates_for_dates(pairs, required_dates, *, db_path=None)`
- `get_rate(calculation_date, base_currency, target_currency, *, db_path=None)`
- `get_rate_record(calculation_date, base_currency, target_currency, *, db_path=None)`: like `get_rate`, but the
  whole `ExchangeRateRecord`: the rate with its provenance (`series_id`, `fetched_at` in UTC,
  `inverted`, `origin`). The provenance fields are `None` for rows cached before they were recorded
  and for a currency to itself. A row loaded with `store_rates` has only `origin` (the caller's).
- `has_rate(calculation_date, base_currency, target_currency, *, db_path=None)`
- `get_rates_for_period(base_currency, target_currency, start_date, end_date, *, db_path=None)`
- `provider_for(base_currency, target_currency)`: `"ECB"` or `"Riksbank"`, the provider currens asks
  for the pair, with no cache or network access. Raises `UnsupportedCurrencyError` for an unknown code
  or a pair without EUR or SEK, and a plain `ValueError` for a same-currency pair.
  `UnsupportedCurrencyError` is itself a `ValueError`, so catch it first to tell the two apart.
- `store_rates(rates, *, source, origin, currens_db_path=None)`: load your own
  `(date, base_code, rate_code, Decimal)` rows into the cache, all or nothing. A row for the same
  date, pair and source is replaced in place; a row cached from another source keeps winning,
  and a row whose reverse pair is already cached for that date is refused.
- `configure_service_database(db_path=None)`: point currens at your own SQLite cache for all later
  calls, creating the file and its schema if needed. With no argument it only makes sure the current
  cache (by default the one in the user's cache folder) exists. See [Database](https://github.com/Nikolaos-Paximadakis/currens#database).
- `using_service_database(db_path)`: a context manager that points currens at a cache for the
  block and restores the previous path afterwards, without touching that file. Useful in tests, or
  wherever one block needs a different cache.

Currencies at the API boundary use ISO codes, e.g. `EUR`, `USD`, `SEK`.

Types and errors:

- `ExchangeRateRecord`: a frozen dataclass: `exchange_rate_date`, `rate` (`Decimal`), `source`,
  `base_currency_id`, `rate_currency_id` (ids from [Currencies](https://github.com/Nikolaos-Paximadakis/currens#currencies)), and the provenance
  fields above. `.value` and `.target_currency_id` are read-only aliases of `rate` and
  `rate_currency_id`, kept for older callers.
- `RateProvider`: `Literal["ECB", "Riksbank"]`, what `provider_for` returns.
- `RateNotPublishedError` (a `ValueError`): the provider answered and publishes no rate for that
  date, e.g. a holiday or weekend. The only error after which walking back to an earlier day
  makes sense.
- `RateProviderUnavailableError`: the answer is unknown, not missing: the provider could not be
  reached or its answer could not be understood, or a recent Riksbank bank day has no rate yet.
  Worth retrying later.
- `UnsupportedCurrencyError` (a `ValueError`): an unknown code, or a pair without EUR or SEK.

### Currencies

Every currency both the ECB and the Riksbank publish daily, with the id currens stores for it.
Ids never change and are never reused.

1 EUR, 2 USD, 3 SEK, 4 AUD, 5 BRL, 6 CAD, 7 CHF, 8 CNY, 9 CZK, 10 DKK, 11 GBP, 12 HKD, 13 HUF,
14 IDR, 15 ILS, 16 INR, 17 ISK, 18 JPY, 19 KRW, 20 MXN, 21 MYR, 22 NOK, 23 NZD, 24 PHP, 25 PLN,
26 RON, 27 SGD, 28 THB, 29 TRY, 30 ZAR

## Database

By default, `currens` stores its cache in the user's cache folder:

| Platform | Default cache |
|---|---|
| Linux and others | `$XDG_CACHE_HOME/currens/exchange_rates.db` (default `~/.cache/currens/exchange_rates.db`) |
| macOS | `~/Library/Caches/currens/exchange_rates.db` |
| Windows | `%LOCALAPPDATA%\currens\exchange_rates.db` |

A cache folder may be cleared by the system or the user. Provider rates are fetched again on
demand, but rows loaded with `store_rates` are not, so an application that loads its own rates
should point currens at a path it controls. Caches at the old default inside the package
(`src/currens/db/exchange_rates.db`, in checkouts from before this release) are not moved: point currens at that file to
keep using it.

An application points `currens` at its own cache with `currens.configure_service_database(path)`.
The `db_path=` argument of every other public function (`currens_db_path=` on `store_rates`) does the
same thing first, before any other check: the path stays in effect for later calls, not only that
one, even when the call then raises. To repoint currens only for a block, use
`with currens.using_service_database(path):`; a path set inside the block also lasts only until the
block ends.

## CLI Commands

Initialize the local schema:

```bash
python -m currens --init
```

Drop and recreate the local schema (deletes every cached rate):

```bash
python -m currens --recreate
```

Both act on the default cache unless given `--db PATH`.

`currens` keeps its own canonical `currencies` table. Its ids are stored in every cache, so the
table is append-only: an id is never renumbered or reused (`1 = EUR`, `2 = USD`, `3 = SEK`).

## Notes

- `currens` is used in-process; it is not an HTTP service.
- A caller that needs only some dates of a period can prefetch just those with
  `ensure_rates_for_dates`, so provider holidays do not fail dates it never uses.
- Exact-date lookup is still enforced for every date actually asked for.

## Testing

```bash
uv sync
PYTHONPATH=src uv run pytest -q
```
