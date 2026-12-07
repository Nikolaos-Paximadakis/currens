# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
uv sync

# Initialize / manage the local DB
python -m currens --init                 # Initialize database (add --db PATH for another file)
python -m currens --recreate             # Drop and recreate database

# Tests (pytest is in the `dev` dependency group, installed by `uv sync`)
PYTHONPATH=src uv run pytest tests/test_service.py -q

# Translations: after adding/changing a _("...") message, refresh the catalogs,
# fill in the new msgstr entries (el, en), then recompile. tests/test_translations.py
# fails if a compiled catalog is missing a source message.
pybabel extract --project=currens --version=0.1.0 -o src/currens/locales/messages.pot src/currens
pybabel update -i src/currens/locales/messages.pot -d src/currens/locales -D messages --no-fuzzy-matching --ignore-obsolete
pybabel compile -d src/currens/locales -D messages --statistics

# Lint, format, type-check (CI runs all three on src and tests)
uv run ruff check src tests
uv run ruff format src tests
uv run pyright                           # strict for src/, standard for tests/
```

**Strictness (#35):** `src/` passes pyright strict and the package ships `py.typed`, so its
annotations are part of the public contract. Untyped data (decoded JSON, caller rows) is typed
`object` and narrowed with `currens.utils.narrowing`, never `Any`. An ignore names its rule and
reason (`# pyright: ignore[rule] - why`, `# noqa: S608 - why`). pytest runs with
`filterwarnings = ["error"]`: a test that opens an SQLite connection closes it
(`with closing(sqlite3.connect(db)) as connection, connection:` commits, then closes).

## Releasing (#35)

CI (`.github/workflows/ci.yml`) runs ruff, pyright and pytest on Linux, macOS and Windows for every PR.
`.github/workflows/release.yml` publishes with PyPI Trusted Publishing (no token; publishers and
the `pypi` / `testpypi` environments are configured for owner `Nikolaos-Paximadakis`):

1. A release PR sets `version` in `pyproject.toml` and dates its `CHANGELOG.md` entry
   (`tests/test_changelog.py` requires an entry for the current version).
2. After merging, run the workflow by hand on `main` (Actions → release → Run workflow) to publish to TestPyPI,
   and try `uv run --isolated --no-project --index https://test.pypi.org/simple/ --index-strategy unsafe-best-match --with currens==X.Y.Z python -m currens --help`.
3. Tag the merge commit `vX.Y.Z` and push the tag: the workflow checks the tag matches the version
   and publishes to PyPI.

## Architecture

**Runtime flow:** calling application → `currens.service` → `apis/rate_sources.py` + local SQLite cache. currens is a standalone ECB/Riksbank rate cache; it contains no code for any particular app

- `src/currens/__init__.py` — the public API boundary (#35): its `__all__` is the stable surface; submodules and `_` names are internal. A new public name goes in `__all__` (sorted) and in README's "Public API" section; `tests/test_public_api.py` fails otherwise
- `src/currens/service.py` — Primary in-process API: `store_rates` (load a caller's own rows, all or nothing), exact-date lookup, period prefetch, and date-specific prefetch. `get_rate_record` returns the rate with its provenance (`series_id`, `fetched_at` in UTC, `inverted`, `origin`; #23, schema `user_version` 2). Rows cached earlier keep NULLs. `provider_for(base, target)` returns `"ECB"` or `"Riksbank"` with no network or cache access (#33); it raises `UnsupportedCurrencyError` for an unknown code or a pair without EUR/SEK, and a plain `ValueError` for a same-currency pair (no provider serves it). It wraps `_provider_route`, the only copy of the routing rule, which `_require_provider_route` and the fetch dispatch also use. Default cache (#35): `_default_db_path()` is in the per-user cache folder, worked out on first use, not at import (`_user_cache_dir`, stdlib only: `%LOCALAPPDATA%`, `~/Library/Caches`, `$XDG_CACHE_HOME` or `~/.cache`), never inside the package; `tests/conftest.py` points each test at its own tmp default. Cache choice (#40): `configure_service_database(path)` (public) sets the process-wide cache path; every public `db_path=` / `currens_db_path=` calls it first, so that path persists for later calls (even if the call raises). `using_service_database(path)` restores the previous path on block exit
- `src/currens/__main__.py` — CLI entry point (`--init` / `--recreate`, optional `--db PATH`), a thin layer over `configure_service_database`. The SQLAlchemy collector, `db/session.py` / `db/models.py`, and `.env` / `CURRENS_DATABASE_URL` support were removed in #35; runtime dependencies are only `tzdata`
- `src/currens/apis/rate_sources.py` — ECB and Riksbank fetchers
- `src/currens/utils/currency.py` — `CURRENCIES`, the one append-only currency table (ids 1–30, stored in every cache, so never renumbered or reused; routing relies on `1=EUR` and `3=SEK`, the v1 Riksbank repair on `2=USD`). It lists every currency both the ECB and the Riksbank publish daily. A pair needs EUR (→ ECB) or SEK (→ Riksbank) on one side; any other pair raises `UnsupportedCurrencyError` (no derived cross rates, #24)
- `src/currens/utils/multilanguage_support.py` — gettext-based i18n for CLI messages: modules `from currens.utils.multilanguage_support import _` (English until `setup_translation(lang_code)` switches it; it also still installs the builtin). Locales in `src/currens/locales/` (Greek `el`, English `en`); only the `.mo` files ship in the wheel (`[tool.setuptools.package-data]`). Library exception messages stay English on purpose

**Database contract:** `currens` owns its own SQLite cache and canonical `currencies` rows. A caller loads rates it already holds with `store_rates`; everything else is fetched from the provider on demand. Opening a cache older than v1 runs `_delete_invalid_riksbank_rows` once, a cache-integrity migration of Riksbank rows currens' own pre-#10 service fetched inverted and the legacy collector stored without SEK in the pair.

**Behavioral notes:**

- Terminology (#1): for a pair base->rate, the *rate* is how many units of the *rate currency* one unit of the *base currency* buys. Internal names use `rate` / `rate_currency_id`; the public keyword `target_currency` and the DB columns `target_currency_id` / `value` keep their old names for compatibility.

- `currens` is used as an in-process Python dependency, not an HTTP API.
- A caller that needs only some dates of a period should use `ensure_rates_for_dates(...)`, so provider holidays do not fail dates it never uses.
- Exact-date lookup is still required for dates actually used by calculations.
- Batching (#41): `ensure_rates*` first plan every pair (`_plan_pairs` keeps the first bad pair's error to raise after the pairs before it), then `_prefetch` fetches one batch per provider (ECB `+` key, Riksbank `Observations/ByGroup/130` in chunks of ≤365 dates, the SWEA cap, at most `_RIKSBANK_GROUP_MAX_CALLS` = 3 chunks, below the ~8-calls/min 429 limit) when that saves calls; a failed batch request is dropped and its pairs fetch on their own, then process pairs in caller order exactly as before: coverage is rechecked, rows are sliced to the pair's own window, and a pair not batched fetches on its own. A batch ECB series key indexes the sorted CURRENCY dimension values, and series share one time axis (a series omits dates it lacks).
- Riksbank gaps (#22): when a Riksbank-routed pair (SEK with a non-EUR currency) lacks a weekday from yesterday back `RIKSBANK_GAP_WINDOW_DAYS` (7), the SWEA `CalendarDays` endpoint is asked about those dates only. A bank day, or a failed calendar call, gives `RateProviderUnavailableError`. Every other missing date (a holiday, a weekend, today or later, or anything older) stays `RateNotPublishedError` without a calendar call.

**Package management:** Uses `uv`. Python 3.13+ required.
