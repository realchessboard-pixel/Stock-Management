"""Plain-text report. Every assumption is printed next to the numbers it affects."""

from __future__ import annotations

from typing import Mapping

from ..config.settings import Settings
from .costs import CostSchedule
from .engine import RiskConfig
from .metrics import Metrics
from .walkforward import StudyResult


def _pct(x) -> str:
    return "n/a" if x is None or x != x else f"{x * 100:.2f}%"


def _num(x, nd: int = 2) -> str:
    return "n/a" if x is None or x != x else f"{x:.{nd}f}"


def _metrics_block(label: str, m: Metrics) -> list[str]:
    return [
        f"{label}",
        f"  period equity    {_num(m.start_equity, 0)} -> {_num(m.end_equity, 0)}",
        f"  total return     {_pct(m.total_return)}",
        f"  CAGR             {_pct(m.cagr)}",
        f"  max drawdown     {_pct(m.max_drawdown)}",
        f"  Sharpe (rf=0)    {_num(m.sharpe)}",
        f"  trades           {m.trades}",
        f"  win rate         {_pct(m.win_rate)}",
        f"  profit factor    {_num(m.profit_factor)}",
        f"  avg win / loss   {_num(m.avg_win, 0)} / {_num(m.avg_loss, 0)}",
        f"  total charges    {_num(m.total_charges, 0)}",
        f"  total slippage   {_num(m.total_slippage, 0)}",
        f"  exposure         {_pct(m.exposure)}",
    ]


def render_report(
    study: StudyResult,
    strategy_name: str,
    risk: RiskConfig,
    costs: CostSchedule,
    settings: Settings,
    universe_warnings: tuple[str, ...],
    data_warnings: Mapping[str, list[str]],
    failures: Mapping[str, str],
    benchmark_label: str,
) -> str:
    lines: list[str] = []
    add = lines.append
    add("=" * 72)
    add(f"SWING BACKTEST  strategy={strategy_name}  verdict={study.verdict}")
    add("=" * 72)
    add("")
    add("ASSUMPTIONS")
    add(f"  capital              {risk.capital:,.0f} INR (mode {settings.mode.value}, this is research only)")
    add(f"  risk per trade       {risk.risk_per_trade * 100:.1f}% of equity at signal close")
    add(f"  position cap         {risk.max_position_fraction * 100:.0f}% of equity; max {risk.max_positions} positions")
    add(f"  stop                 entry - {risk.stop_atr_mult:g} x ATR({risk.atr_period}), fixed, no trailing")
    add("  fills                signal at close D, fill at open D+1; stop gaps fill at open")
    add(f"  slippage             {costs.slippage_rate * 100:.2f}% adverse per fill")
    add("  costs                delivery schedule from config/costs.toml (unverified rates)")
    add("  sharpe               daily returns, annualised by sqrt(252), risk-free rate 0")
    add(f"  benchmark            {benchmark_label}")
    add("")
    add("DATA AND LIMITS")
    for w in universe_warnings:
        add(f"  ! {w}")
    for sym, warns in sorted(data_warnings.items()):
        for w in warns:
            add(f"  ! {sym}: {w}")
    for sym, reason in sorted(failures.items()):
        add(f"  ! excluded {sym}: {reason}")
    add("")
    add(f"SPLIT  development {study.split.dev_start} .. {study.split.dev_end}")
    add(f"       holdout     {study.split.holdout_start} .. {study.split.holdout_end} (used once)")
    add("")
    add(f"CHOSEN PARAMETERS (best development Sharpe): {study.chosen}")
    add("")
    lines.extend(_metrics_block("DEVELOPMENT (chosen parameters)", study.dev_metrics))
    add("")
    add("WALK-FORWARD OUT-OF-SAMPLE FOLDS")
    for (ts, te), m in study.fold_metrics:
        add(f"  test {ts} .. {te}: return {_pct(m.total_return)}, Sharpe {_num(m.sharpe)}, trades {m.trades}")
    add("")
    lines.extend(_metrics_block("HOLDOUT (chosen parameters, one run)", study.holdout))
    add("")
    b = study.benchmark
    add(f"BENCHMARK over holdout ({benchmark_label})")
    add(f"  total return {_pct(b['total_return'])}, CAGR {_pct(b['cagr'])}, "
        f"max drawdown {_pct(b['max_drawdown'])}, Sharpe {_num(b['sharpe'])}")
    add("")
    add("VERDICT RULES AND RESULT")
    for r in study.reasons:
        add(f"  - {r}")
    add("")
    add("A backtest is not a forecast. Costs are estimates. The universe has survivorship bias.")
    return "\n".join(lines)
