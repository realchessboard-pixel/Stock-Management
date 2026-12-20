from datetime import date

import pandas as pd
import pytest

from swing.config.settings import LIVE_CONFIRMATION_PHRASE, Mode, load_settings
from swing.data.store import BarStore
from swing.data.universe import UniverseError, load_universe

from .conftest import make_bars


# --- store -----------------------------------------------------------------

def test_store_round_trip_keeps_values(store):
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 26))
    store.upsert("AAA", frame, source="fake")
    loaded = store.load("AAA")
    pd.testing.assert_frame_equal(loaded[["open", "high", "low", "close", "volume"]], frame, check_freq=False)


def test_upsert_replaces_existing_day(store):
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    store.upsert("AAA", frame, source="fake")
    changed = frame.copy()
    changed.iloc[0, changed.columns.get_loc("close")] = 999.0
    changed.iloc[0, changed.columns.get_loc("high")] = 1000.0
    store.upsert("AAA", changed, source="fake")
    assert store.load("AAA").iloc[0]["close"] == 999.0
    assert len(store.load("AAA")) == len(frame)


def test_load_respects_date_window(store):
    store.upsert("AAA", make_bars(date(2024, 1, 1), date(2024, 1, 31)), source="fake")
    window = store.load("AAA", date(2024, 1, 10), date(2024, 1, 12))
    assert list(window.index) == [date(2024, 1, 10), date(2024, 1, 11), date(2024, 1, 12)]


def test_empty_symbol_returns_empty_frame(store):
    assert store.load("NOPE").empty
    assert store.last_date("NOPE") is None


def test_store_creates_parent_directory(tmp_path):
    path = tmp_path / "deep" / "nested" / "bars.db"
    BarStore(path)
    assert path.exists()


# --- universe --------------------------------------------------------------

def test_shipped_universe_loads_and_is_marked_unverified():
    from swing.config.settings import CONFIG_DIR

    uni = load_universe(CONFIG_DIR / "nifty50_universe.csv")
    # Known defect: the seed list has 52 names, but Nifty 50 has 50 members.
    # Kept as a recorded fact until the list is replaced from NSE's index file.
    assert len(uni.symbols) == 52
    assert all(not i.verified for i in uni.instruments)
    assert uni.yahoo_ticker("RELIANCE") == "RELIANCE.NS"
    assert any("not verified" in w for w in uni.warnings)
    assert any("survivorship" in w.lower() or "current constituent" in w.lower() for w in uni.warnings)


def test_duplicate_symbol_rejected(tmp_path):
    p = tmp_path / "u.csv"
    p.write_text("symbol,yahoo_ticker,verified,note\nAAA,AAA.NS,true,\nAAA,AAA.NS,true,\n", encoding="utf-8")
    with pytest.raises(UniverseError, match="duplicate"):
        load_universe(p)


def test_non_nse_ticker_rejected(tmp_path):
    p = tmp_path / "u.csv"
    p.write_text("symbol,yahoo_ticker,verified,note\nAAA,AAA,true,\n", encoding="utf-8")
    with pytest.raises(UniverseError, match=r"\.NS"):
        load_universe(p)


def test_missing_universe_file_rejected(tmp_path):
    with pytest.raises(UniverseError):
        load_universe(tmp_path / "absent.csv")


# --- settings --------------------------------------------------------------

def test_defaults_are_paper_and_fifty_thousand():
    s = load_settings({})
    assert s.capital == 50_000
    assert s.mode is Mode.PAPER
    assert s.live_trading_enabled is False
    assert s.live_orders_allowed is False


def test_live_needs_mode_flag_and_phrase():
    base = dict(SWING_MODE="LIVE")
    assert not load_settings({**base, "LIVE_TRADING_ENABLED": "true"}).live_orders_allowed
    assert not load_settings({**base, "LIVE_CONFIRMATION": LIVE_CONFIRMATION_PHRASE}).live_orders_allowed
    ok = load_settings({**base, "LIVE_TRADING_ENABLED": "true", "LIVE_CONFIRMATION": LIVE_CONFIRMATION_PHRASE})
    assert ok.live_orders_allowed is True


def test_paper_mode_never_allows_live_orders_even_with_flag_and_phrase():
    s = load_settings(
        {"SWING_MODE": "PAPER", "LIVE_TRADING_ENABLED": "true", "LIVE_CONFIRMATION": LIVE_CONFIRMATION_PHRASE}
    )
    assert s.live_orders_allowed is False


def test_bad_mode_rejected():
    with pytest.raises(ValueError):
        load_settings({"SWING_MODE": "YOLO"})


def test_bad_boolean_rejected():
    with pytest.raises(ValueError):
        load_settings({"LIVE_TRADING_ENABLED": "maybe"})


def test_non_positive_capital_rejected():
    with pytest.raises(ValueError):
        load_settings({"SWING_CAPITAL": "0"})
