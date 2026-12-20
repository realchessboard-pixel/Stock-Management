# NSE Equity Scanner and Paper Trader (Rs 0 data layer)

A modular Python system for Indian (NSE) equities. It scans a liquid watchlist
with free market data, ranks setups with a fixed scoring rule, simulates trades
net of Indian charges, enforces hard risk limits, and keeps Groww's free-tier
API ready behind a locked live-order guard.

**Nothing in this package places a live order.** Paper trading is the default.
There is no live-trading CLI mode. Live placement exists only as `LiveBrokerGuard`
in `execution.py`, and it refuses unless every guard is satisfied (see
[Going live](#going-live)).

## Status and honest limits

- Built and tested offline: 76 unit and integration tests, all passing. The tests
  use seeded synthetic bars, so they need no network and no Groww account.
- The Yahoo (`yfinance`) feed was **not** exercised live. The sandbox that built
  this could not reach Yahoo. Run `--mode scan` once on your machine to confirm
  data arrives.
- The `growwapi` calls were checked against the SDK source (v1.5.0):
  `place_order`, `get_all_instruments`, `get_holdings_for_user`,
  `get_positions_for_user` and `GrowwAPI.get_access_token`. They were not run
  against a live account.
- Cost rates are reference values for FY 2025-26. Verify them against your
  contract note before trusting P&L figures.
- Synthetic data cannot show whether the strategy has an edge. Validate on real
  history before risking any capital.

## Layout

| File | Responsibility |
|---|---|
| `config.py` | Mode flags, capital, watchlist, risk limits, cost schedules, session times, `.env` loading |
| `costs.py` | Indian charges per leg (brokerage, STT, exchange, SEBI, stamp, DP, GST) and round-trip net P&L |
| `indicators.py` | Causal EMA, RSI, ATR, session VWAP, rolling VWAP |
| `data_feed.py` | `MarketDataProvider` ABC, `Candle`, throttle, SQLite bar cache, `YFinanceDataProvider`, `ReplayProvider` (CSV or SQLite) |
| `scanner.py` | Features, long and short filters, 0-100 score, `TradeSignal` with stop and target |
| `risk_manager.py` | Position sizing, kill switch, position and duplicate limits, cooldown, market hours, charge-aware R:R gate |
| `portfolio_ledger.py` | SQLite ledger (`trading_system.db`): scans, signals, positions, fills, equity; performance and CSV export |
| `execution.py` | `PaperBroker` (fills, slippage, stops, targets, square-off), `GrowwFreeTierClient` (whitelist), `LiveBrokerGuard` (locked) |
| `engine.py` | One per-bar step shared by scan, paper and replay; live cursor logic; replay driver |
| `main.py` | CLI |
| `tests/` | Unit and end-to-end tests |

## Setup

Tested on Python 3.13. Earlier 3.11+ versions are likely to work but were not tested.

```bash
cd /path/to/Stock-Management            # run from the repository root
python -m venv .venv && source .venv/bin/activate
pip install -r nse_trader/requirements.txt
cp nse_trader/.env.example .env         # edit values; never commit .env
python -m pytest nse_trader/tests -q   # should report 76 passed
```

`growwapi` and `pyotp` are needed only for `--mode groww-check` and the locked
live guard. Scan, paper and replay work without them.

## Commands

```bash
# Ranked setups on the latest bar (no orders, persists scans and signals)
python -m nse_trader.main --mode scan --top 5

# Paper trading: each cycle processes only bars newer than the ledger cursor
python -m nse_trader.main --mode paper --cycles 1
python -m nse_trader.main --mode paper --cycles 100 --poll-seconds 300

# Save free daily history to local CSVs so replay works offline
python -m nse_trader.main --mode fetch-history

# Offline backtest with next-open fills (replay ledger is rebuilt each run)
python -m nse_trader.main --mode replay --replay-source data/replay --start 2024-01-01

# Net performance from the ledger; export every table as CSV
python -m nse_trader.main --report --export-csv exports/

# Read-only Groww free-tier check (instruments, holdings, positions; no orders)
python -m nse_trader.main --mode groww-check
```

Useful flags: `--symbols RELIANCE,TCS`, `--product delivery|intraday`,
`--source yfinance|replay`, `--capital 30000`, `--ledger PATH`,
`--log-level INFO`.

Intraday requires `INTRADAY_ENABLED=true`. Intraday uses 5-minute bars, so
keep to the watchlist and to recent sessions.

## The Rs 0 architecture

- **Data.** `YFinanceDataProvider` uses Yahoo Finance history through the free
  `yfinance` package. Requests are throttled (`min_request_interval_seconds`,
  default 1.5 s), cached in `data/market_cache.db` (6 h for daily, 4 min for
  intraday), and retried with backoff. Repeat scans inside the TTL make no
  network calls.
- **Groww is used only for free-tier calls.** `GrowwFreeTierClient` exposes four
  methods: `get_instruments`, `get_holdings`, `get_positions` and `place_order`.
  It has no LTP, quote, OHLC, historical-candle or option-chain method. A unit
  test asserts that those names are absent. Anything else raises
  `ForbiddenEndpointError`.
- **Rate limits.** Every Groww call passes a sliding-window limiter set to 10 per
  second and 250 per minute.
- **Replay is causal.** Every indicator looks only backward. A test confirms that
  the features at bar *t* are identical whether or not later bars exist. Replay
  fills entries at the next bar's open plus adverse slippage.

## How a trade is decided

1. **Liquidity and price.** 20-session average volume must be at least
   `MIN_AVG_VOLUME` (default 1,000,000 shares). Price must be at least `MIN_PRICE`
   (default Rs 50). Liquidity uses prior sessions only.
2. **Direction.** EMA(9) above EMA(21) gives a long candidate. Below gives a short
   candidate, which is tradable only intraday with `INTRADAY_ENABLED=true`.
3. **Filters.** Close beyond the slow EMA, EMA slope in the right direction,
   price on the correct side of VWAP (session VWAP intraday, 20-bar anchored
   proxy on daily bars), RSI(14) in 45-70 for longs, ATR% in a tradable band
   (daily 0.8-4.5%, intraday 0.15-1.0%), and relative volume (last 3 bars vs the
   prior 20) at least `MIN_REL_VOLUME` (default 1.2).
4. **Score (0-100).** Relative volume 25, trend strength 25, EMA slope 15, VWAP
   position 10, RSI centring 15, volatility fit 10. Only setups at or above
   `MIN_SIGNAL_SCORE` (default 55) pass. Ranking is by score, not arrival order.
5. **Levels.** Stop is 1.5 ATR (daily) or 2.0 ATR (intraday) from entry.
   Target is 2R (daily) or 3.5R (intraday), rounded to the Rs 0.05 tick.
6. **Risk approval, re-checked at fill.**
   - Kill switch: day equity change at or below `-MAX_DAILY_LOSS_PCT` (default 3%)
     blocks new entries and flattens intraday positions.
   - At most `MAX_OPEN_POSITIONS` (default 3). No second position in one symbol.
   - Re-entry cooldown after a losing exit (`REENTRY_COOLDOWN_MINUTES`, default 480).
   - Market hours and NSE holidays (`NSE_HOLIDAYS`). Entry cut-offs are 14:45
     intraday and 15:00 delivery.
   - Size is `equity x MAX_RISK_PER_TRADE_PCT / (entry - stop)`, capped by
     `MAX_POSITION_NOTIONAL_PCT` (default 30%) and by free capital. Quantity is
     then reduced until the net stop-loss, after charges and slippage, fits the
     budget.
   - Net reward:risk after charges must be at least `MIN_NET_REWARD_RISK`
     (default 1.5).
7. **Exits.** Stop before target when a bar touches both (the conservative
   assumption). A gap through a level fills at the bar open. Intraday positions
   square off at 15:15 IST.

## Indian charges

Modelled per leg, configured in `config.py` (`default_cost_schedules`):

| Charge | Intraday (MIS) | Delivery (CNC) |
|---|---|---|
| Brokerage | 0.1% per order, capped at Rs 20 | Zero (verify with your broker) |
| STT | 0.025% sell side | 0.1% buy and sell |
| Exchange transaction | 0.00297% | 0.00297% |
| SEBI turnover fee | Rs 10 per crore | Rs 10 per crore |
| Stamp duty | 0.003% buy side | 0.015% buy side |
| DP charge | none | Rs 13.5 per scrip per sell day |
| GST | 18% on brokerage, exchange, SEBI and DP | same |

Slippage of 0.05% is applied adversely on every fill. Income tax and capital
gains tax are **not** modelled. Your net P&L after tax will be lower.

**Why intraday is hard.** A 0.1% brokerage per leg is a fixed share of notional,
so it does not shrink with position size. Round-trip costs plus slippage come to
about 0.3% of notional. With a 2 ATR stop on 5-minute bars (about 0.4% of price),
costs take most of the risk. That is why the intraday target defaults to 3.5R
and why the net reward:risk gate blocks most 5-minute setups. This is the
intended behaviour.

## Configuration

Everything is in `config.py` and can be set in `.env`. Key variables:

| Variable | Default | Meaning |
|---|---|---|
| `PAPER_MODE` | `true` | Must stay `true` until live is deliberately enabled |
| `LIVE_TRADING_ENABLED` | `false` | Master live switch |
| `CAPITAL` | `30000` | Starting capital in INR |
| `MAX_RISK_PER_TRADE_PCT` | `1.0` | Risk budget per trade, percent of equity (1-2% suggested) |
| `MAX_OPEN_POSITIONS` | `3` | Concurrent positions |
| `MAX_DAILY_LOSS_PCT` | `3.0` | Daily kill switch |
| `MIN_AVG_VOLUME` / `MIN_PRICE` | `1000000` / `50` | Liquidity floors |
| `MIN_SIGNAL_SCORE` / `MIN_REL_VOLUME` | `55` / `1.2` | Scanner thresholds |
| `INTRADAY_ENABLED` / `INTRADAY_REWARD_RISK` | `false` / `3.5` | Intraday shorting and target |
| `NSE_WATCHLIST` | Built-in list | Comma-separated symbols |
| `NSE_HOLIDAYS` | empty | `YYYY-MM-DD`, from the current NSE circular |

The built-in watchlist has 52 large-cap names drawn from the Nifty 50. It is not
guaranteed to match NSE's current index file, so check it. Yahoo tickers are
`<SYMBOL>.NS`, with exceptions in `NIFTY50_OVERRIDES`.

## Going live

Live trading needs all of the following, and the code checks every one:

1. `PAPER_MODE=false`
2. `LIVE_TRADING_ENABLED=true`
3. `LIVE_CONFIRMATION=I_ACCEPT_LIVE_ORDER_RISK`
4. Groww credentials in the environment (`GROWW_API_KEY` plus `GROWW_TOTP_SECRET`,
   or `GROWW_API_SECRET`)

Even then, the order path is only `LiveBrokerGuard.place_order`, which must be
called from your own code. `LiveBrokerGuard` logs every request with
`exchange`, `segment`, `product`, `order_type`, `trigger_price`,
`order_reference_id` and the other parameters before any check. If a guard is
closed, it logs `LIVE ORDER BLOCKED` and sends nothing.

Before any live order:

- **Static IP whitelisting is required.** Groww requires the IP address your
  orders come from to be registered in the **API Keys** section of the Groww
  dashboard. Requests from an unregistered address are rejected. Register it
  first, and do not use a changing home IP.
- **Check current SEBI and exchange rules on algorithmic and API order placement.**
  They change. This project is not a compliance opinion, and your broker's
  terms apply.
- **Order reference IDs.** The code generates 20-character alphanumeric IDs. I
  could not confirm Groww's exact format rules against live documentation. Check
  them before relying on this.
- Rate limits are enforced in code (10 orders per second, 250 per minute). Your
  account may have stricter limits.

## Why paper validation comes first

A backtest on historical data can look strong and still fail live, because of
regime changes, survivorship bias in the watchlist, fill quality and costs you
have not measured yet. Paper trading on live data, with real slippage and
charges, shows how the system behaves now, and the ledger keeps every decision
for review. Run paper for several months, across different market conditions,
before committing any capital. Compare paper results with your own contract
notes to calibrate the cost and slippage assumptions. Start live with the
smallest capital you can accept losing, and expect the live results to
underperform paper.

## Files and data

- `data/trading_system.db`: the ledger (scans, signals, positions, fills, equity,
  cursors). Back it up. It is the only record of your decisions.
- `data/market_cache.db`: bar cache. Safe to delete.
- `data/replay/`: CSVs named `<SYMBOL>.1d.csv` or `<SYMBOL>.5m.csv`. Columns:
  `timestamp,open,high,low,close,volume`.
- All of `data/`, `.env` and `*.db` are git-ignored.
