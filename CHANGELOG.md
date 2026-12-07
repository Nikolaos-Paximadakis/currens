# Changelog

All notable changes to currens are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/): while currens is `0.x`, a minor release may change the
public API (see README, "Public API"), and the entry says so.

## [Unreleased]

## [0.1.2] - 2026-12-07

### Changed

- `ensure_rates` and `ensure_rates_for_dates` batch their provider requests (#41): the pairs
  routed to the ECB share one request, and the Riksbank pairs share one call to group 130 per
  365 days of the span (at most three) when that is fewer calls than one per currency; if a batch
  request fails, each pair makes its own request as before. A large prefetch is then much
  less likely to hit the Riksbank's rate limit (HTTP 429). Outcomes stay per pair: each pair is
  checked, stored all or nothing and raises in the order given, with the same provenance
  (`series_id`, `inverted`) and Riksbank gap rules (#22) as before. A single pair, and `get_rate`,
  make the same request as before. The `pairs` iterable is now read before the first request,
  rather than one pair at a time.

## [0.1.1] - 2026-12-06

### Added

- currens ships `py.typed` (PEP 561), so type checkers use its annotations. The package is
  checked with pyright in strict mode.
- README: Quickstart, Supported Pairs and Caching sections for new users, with Installation moved
  up. A test runs the Quickstart code.

### Fixed

- Every call now closes the SQLite connection it opens. Before, each call left one open until the
  garbage collector ran: a `ResourceWarning: unclosed database` (an error in test suites run with
  `-W error`) and, on Windows, a cache file that stayed locked.
- An HTTP error from a provider no longer leaves its response open. On Python 3.14 this showed as
  `ResourceWarning: Implicitly cleaning up <HTTPError ...>`.

## [0.1.0] - 2026-12-05

The first release on PyPI.

### Added

- Official exchange rates from the ECB and the Riksbank, cached in a local SQLite database, for any
  pair of the 30 supported currencies with EUR (served by the ECB) or SEK (served by the Riksbank)
  on one side. No derived cross rates.
- The public API in the top-level `currens` package:
  - lookups: `get_rate`, `get_rate_record` (with provenance), `has_rate`
  - prefetch: `ensure_rates`, `ensure_rates_for_dates`, `get_rates_for_period`
  - routing: `provider_for`
  - loading rates you already hold: `store_rates`
  - choosing the cache: `configure_service_database`, `using_service_database`
  - types: `ExchangeRateRecord`, `RateProvider`
  - errors: `RateNotPublishedError`, `RateProviderUnavailableError`, `UnsupportedCurrencyError`
- The default cache lives in the per-user cache folder (`~/.cache/currens/`, `~/Library/Caches/currens/`
  or `%LOCALAPPDATA%\currens\`).
- `python -m currens --init | --recreate [--db PATH]` creates or resets a cache.
- Greek and English messages for the CLI, shipped in the wheel.

[Unreleased]: https://github.com/Nikolaos-Paximadakis/currens/compare/v0.1.2...HEAD
[0.1.2]: https://github.com/Nikolaos-Paximadakis/currens/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Nikolaos-Paximadakis/currens/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Nikolaos-Paximadakis/currens/releases/tag/v0.1.0
