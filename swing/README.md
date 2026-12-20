# swing: NSE swing-trading system

Long-only, daily-bar swing trading on NSE equities. Capital protection comes
before returns. No returns are promised, and a strategy with no edge after
costs will be reported as having none.

## Status: Phase 1 (data layer) only

| Phase | Scope | Status |
|---|---|---|
| 1 | Data: calendar, universe, providers, validation, cache, point-in-time helpers | **built, 60 tests** |
| 2 | Backtester with costs, slippage, next-open fills, walk-forward, holdout | not started |
| 3 | Risk engine (hard limits, kill switch) | not started |
| 4 | Strategies: trend, momentum rotation, RSI(2) | not started |
| 5 | Paper trading | not started |
| 6 | Streamlit dashboard | not started |
| 7 | Broker connector (Angel One SmartAPI, planned) | not started, no code |

Nothing here can place an order. The `Settings` object already refuses live
orders unless mode, flag and confirmation phrase all match, but there is no
order path to guard yet.

## Layout

```
swing/
  config/settings.py          mode (default PAPER), capital (default 50,000), live gate
  config/nifty50_universe.csv symbols, Yahoo tickers, verified flag
  config/nse_holidays.csv     NSE holidays (empty: must be filled in)
  data/calendar.py            IST trading calendar, last completed session
  data/universe.py            loads and checks the universe file
  data/provider.py            YahooProvider (yfinance, auto_adjust), CsvProvider
  data/validate.py            errors reject a series; warnings are recorded
  data/store.py               SQLite cache with source and fetch time per row
  data/feed.py                cache-first history: fetches only missing days
  data/pit.py                 bars_as_of(), next_open(): no-lookahead helpers
  tests/                      60 tests, all offline
```

## Run the tests

```
python3 -m pytest swing/tests -q -p no:cacheprovider
python3 -m pyflakes swing
```

## Data rules

- Daily bar for day D is final only after 15:30 IST on D. `last_completed_session`
  encodes this.
- A decision made at the close of D may use bars dated `<= D`. Its fill is the
  open of the next trading day (`next_open`). Nothing dated after D is visible.
- Validation **errors** reject a symbol: duplicate dates, NaN, non-positive
  prices, high < low, close outside the range, negative volume, unsorted dates.
- Validation **warnings** are kept and reported: one-day moves over 25% (a
  corporate action or a bad print), and trading days missing from the series.
- A missing holiday year raises `HolidayCoverageError`. The system does not guess.

## Known gaps and defects (read before relying on this)

1. **Universe is not verified.** `nifty50_universe.csv` was copied from
   `nse_trader` and has **52 names**, but Nifty 50 has 50 members. Replace it
   from NSE's official constituents file before any backtest. The test
   `test_shipped_universe_loads_and_is_marked_unverified` records the 52 count
   and must change with the file.
2. **Survivorship bias.** The universe is the current list only. Backtests on it
   exclude past members that were removed, so they overstate results. The
   loader prints this warning each time.
3. **Holidays not loaded.** `nse_holidays.csv` is empty. Until the NSE list for
   each year is added, calendar checks for that year raise an error.
4. **Live Yahoo data not verified.** In the build sandbox, every Yahoo host is
   refused by the network proxy (HTTP 403), so no real download has been run.
   The provider is tested with an injected fake function only.
5. **Yahoo adjustment is not verified for bonus issues.** `auto_adjust=True`
   covers splits and dividends. Bonus-issue treatment is unconfirmed, and the
   large-move warning is the backstop.
6. **ETFs are not in the universe.** Only the equity list is loaded.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `SWING_MODE` | `PAPER` | `BACKTEST`, `PAPER` or `LIVE` |
| `SWING_CAPITAL` | `50000` | Starting capital in INR |
| `SWING_DATA_DIR` | `swing/data_store` | Where the SQLite cache lives |
| `LIVE_TRADING_ENABLED` | `false` | Must be true for live orders |
| `LIVE_CONFIRMATION` | empty | Must equal `I_ACCEPT_LIVE_ORDER_RISK` |

No broker credentials are read in Phase 1. Credentials will come only from
environment variables when the broker connector is built.
