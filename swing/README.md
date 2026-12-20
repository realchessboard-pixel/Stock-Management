# swing: NSE swing-trading system

Long-only, daily-bar swing trading on NSE equities. Capital protection comes
before returns. No returns are promised, and a strategy with no edge after
costs will be reported as having none.

## Status: Phases 1 and 2 built

| Phase | Scope | Status |
|---|---|---|
| 1 | Data: calendar, universe, providers, validation, cache, point-in-time helpers | **built, 60 tests** |
| 2 | Backtester: costs, slippage, next-open fills, sizing, stops, metrics, walk-forward, holdout | **built, 105 tests; no strategy yet** |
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
  config/costs.toml           delivery cost schedule (rates unverified)
  backtest/costs.py           itemised charges per leg, slippage
  backtest/indicators.py      SMA, EMA, Wilder ATR (causal)
  backtest/strategy.py        Strategy protocol: returns BUY/SELL/HOLD only
  backtest/engine.py          daily loop: next-open fills, sizing, stops, costs
  backtest/metrics.py         CAGR, drawdown, Sharpe (rf=0), win rate, profit factor
  backtest/walkforward.py     grid search, walk-forward folds, holdout, verdict
  backtest/report.py          text report with every assumption printed
  backtest/__main__.py        CLI: python -m swing.backtest --strategy mod:Class ...
  tests/                      105 tests, all offline
```

## Backtest rules (Phase 2)

- Decision at close of D, fill at open of D+1. Nothing fills at the decision price.
- Sizing: risk 1% of equity at signal close, divided by 2 x ATR(14) stop distance.
  Capped at 20% of equity and at available cash. Max 5 positions. No leverage.
- Stops are fixed at entry, not trailed. A gap below the stop fills at the open.
  Stops are checked on the entry day too (conservative).
- No profit target. Exits come from a SELL signal or the stop.
- Costs come from `config/costs.toml`. Slippage is 0.1% adverse on every fill.
- The strategy gets only bars up to its decision day. The engine checks this.
- The holdout is the last 730 days. It is run once, after the parameter is chosen
  on development data. Nothing in the code prevents a second run; the CLI runs it once.
- The verdict is PASS only if: holdout Sharpe beats the benchmark and is above zero, holdout has at
  least 30 trades, and the chosen parameter's neighbours have a positive median
  development Sharpe. PASS is not proof of an edge.

## Not yet built

- No strategy. The CLI needs one supplied as `module:Class` (Phase 4).
- Risk engine as a separate module, with daily loss limit and kill switch (Phase 3).
  Phase 2 applies only the sizing and stop rules above.
- Benchmark is a price index without dividends, so it understates the benchmark.
- Full run over 52 symbols takes several minutes; not optimised.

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

## Synthetic-data check (pipeline only, not evidence)

Run on random-walk CSVs with a test-only SMA cross, 2019 to 2024, 52 symbols, a
2-by-2 grid. The pipeline ran end to end and the report rendered. The verdict was
PASS, and it means nothing. Before the Sharpe-above-zero rule was added, the same
strategy passed by beating a benchmark that lost 6.3% over the holdout. A PASS on
noise shows the verdict rules can be met by chance. It does not show an edge.
