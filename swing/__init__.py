"""Swing-trading system for NSE equities (long-only, daily bars).

Phase 1 provides the data layer only: calendar, universe, validated daily
history, a local SQLite cache and point-in-time helpers. No strategy,
backtest, broker or order code exists yet.
"""

__version__ = "0.1.0"
