"""CLI: python -m swing.backtest --strategy module:Class --grid '{"fast":[5,10]}' ...

No strategy ships in Phase 2, so the CLI needs one supplied by module path.
Parameters are passed to the strategy constructor as keyword arguments.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from datetime import date, datetime
from pathlib import Path

from ..config.settings import CONFIG_DIR, load_settings
from ..data import BarStore, CsvProvider, DataFeed, TradingCalendar, YahooProvider, load_universe
from ..data.calendar import IST
from .costs import CostSchedule
from .engine import RiskConfig
from .report import render_report
from .walkforward import run_study


def load_strategy(spec: str):
    if ":" not in spec:
        raise SystemExit("--strategy must look like package.module:ClassName")
    module_name, class_name = spec.split(":", 1)
    cls = getattr(importlib.import_module(module_name), class_name)
    return lambda params: cls(**params)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swing.backtest")
    parser.add_argument("--strategy", required=True, help="module:ClassName")
    parser.add_argument("--grid", required=True, help='JSON object of lists, e.g. \'{"fast":[5,10]}\'')
    parser.add_argument("--source", choices=["yahoo", "csv"], default="yahoo")
    parser.add_argument("--csv-dir", type=Path, help="directory of <SYMBOL>.csv files (csv source)")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2010, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--benchmark", default="^NSEI", help="yahoo ticker, or csv file stem")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    args = parser.parse_args(argv)

    settings = load_settings()
    risk = RiskConfig(capital=settings.capital)
    costs = CostSchedule.from_toml(CONFIG_DIR / "costs.toml")
    universe = load_universe(settings.universe_file)
    calendar = TradingCalendar.from_csv(settings.holidays_file)
    end = args.end or calendar.last_completed_session(datetime.now(IST))

    if args.source == "csv":
        if args.csv_dir is None:
            parser.error("--csv-dir is required with --source csv")
        provider = CsvProvider(args.csv_dir)
    else:
        provider = YahooProvider()
    store = BarStore(settings.cache_db)
    feed = DataFeed(provider, store, universe, calendar)
    result = feed.history(args.start, end)
    if not result.frames:
        print("no symbols loaded; nothing to backtest", file=sys.stderr)
        return 1

    if args.source == "csv":
        bench_frame = CsvProvider(args.csv_dir).fetch_daily(args.benchmark, args.benchmark, args.start, end)
    else:
        bench_frame = provider.fetch_daily(args.benchmark, args.benchmark, args.start, end)

    study = run_study(
        frames=result.frames,
        factory=load_strategy(args.strategy),
        grid=json.loads(args.grid),
        risk=risk,
        costs=costs,
        benchmark_close=bench_frame["close"],
    )
    text = render_report(
        study=study,
        strategy_name=args.strategy,
        risk=risk,
        costs=costs,
        settings=settings,
        universe_warnings=universe.warnings,
        data_warnings=result.warnings,
        failures=result.failures,
        benchmark_label=f"{args.benchmark} price index (no dividends)",
    )
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
