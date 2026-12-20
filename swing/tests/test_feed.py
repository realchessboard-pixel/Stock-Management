from datetime import date

import pytest

from swing.data.feed import DataFeed

from .conftest import FakeProvider


def _feed(provider, store, universe, calendar):
    return DataFeed(provider=provider, store=store, universe=universe, calendar=calendar)


def test_first_call_fetches_and_caches(store, universe, calendar):
    provider = FakeProvider()
    feed = _feed(provider, store, universe, calendar)
    result = feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    assert result.ok_symbols == ["AAA"]
    assert provider.calls == [("AAA", date(2024, 1, 1), date(2024, 1, 31))]
    assert store.first_date("AAA") == date(2024, 1, 1)
    assert store.last_date("AAA") == date(2024, 1, 31)


def test_second_call_inside_cache_makes_no_provider_call(store, universe, calendar):
    provider = FakeProvider()
    feed = _feed(provider, store, universe, calendar)
    feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    provider.calls.clear()
    result = feed.history(date(2024, 1, 5), date(2024, 1, 20), symbols=["AAA"])
    assert provider.calls == []
    assert result.frames["AAA"].index.min() >= date(2024, 1, 5)
    assert result.frames["AAA"].index.max() <= date(2024, 1, 20)


def test_extending_forward_fetches_only_the_new_days(store, universe, calendar):
    provider = FakeProvider()
    feed = _feed(provider, store, universe, calendar)
    feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    provider.calls.clear()
    feed.history(date(2024, 1, 1), date(2024, 2, 15), symbols=["AAA"])
    assert provider.calls == [("AAA", date(2024, 2, 1), date(2024, 2, 15))]


def test_extending_backward_fetches_only_the_missing_early_days(store, universe, calendar):
    provider = FakeProvider()
    feed = _feed(provider, store, universe, calendar)
    feed.history(date(2024, 1, 15), date(2024, 1, 31), symbols=["AAA"])
    provider.calls.clear()
    feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    assert provider.calls == [("AAA", date(2024, 1, 1), date(2024, 1, 14))]


def test_one_failing_symbol_does_not_stop_the_others(store, universe, calendar):
    provider = FakeProvider(fail={"BBB"})
    feed = _feed(provider, store, universe, calendar)
    result = feed.history(date(2024, 1, 1), date(2024, 1, 31))
    assert result.ok_symbols == ["AAA", "CCC"]
    assert "BBB" in result.failures
    assert "simulated outage" in result.failures["BBB"]


def test_invalid_data_is_rejected_and_not_cached(store, universe, calendar):
    provider = FakeProvider(bad_data={"AAA"})
    feed = _feed(provider, store, universe, calendar)
    result = feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    assert "AAA" in result.failures
    assert "validation failed" in result.failures["AAA"]
    assert store.last_date("AAA") is None


def test_unknown_symbol_is_reported(store, universe, calendar):
    feed = _feed(FakeProvider(), store, universe, calendar)
    result = feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["ZZZ"])
    assert result.failures == {"ZZZ": "not in universe"}


def test_refresh_refetches_the_whole_window(store, universe, calendar):
    provider = FakeProvider()
    feed = _feed(provider, store, universe, calendar)
    feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    provider.calls.clear()
    feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"], refresh=True)
    assert provider.calls == [("AAA", date(2024, 1, 1), date(2024, 1, 31))]


def test_unverified_symbol_warning_is_surfaced(store, universe, calendar):
    feed = _feed(FakeProvider(), store, universe, calendar)
    result = feed.history(date(2024, 1, 1), date(2024, 1, 31))
    assert universe.warnings  # survivorship + verification warnings exist on the universe
    assert any("not verified" in w for w in universe.warnings)
    assert "BBB" in result.ok_symbols


def test_end_before_start_is_rejected(store, universe, calendar):
    feed = _feed(FakeProvider(), store, universe, calendar)
    with pytest.raises(ValueError):
        feed.history(date(2024, 2, 1), date(2024, 1, 1))


def test_empty_incremental_window_is_not_a_failure(store, universe, calendar):
    """Regression: extending the cache over a day with no bar (e.g. a Tuesday holiday) must not fail the symbol."""
    provider = FakeProvider()
    feed = _feed(provider, store, universe, calendar)
    feed.history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])

    class NoNewBars(FakeProvider):
        def fetch_daily(self, symbol, ticker, start, end):
            import pandas as pd
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.Index([], name="date"), dtype=float)

    feed2 = _feed(NoNewBars(), store, universe, calendar)
    result = feed2.history(date(2024, 1, 1), date(2024, 2, 5), symbols=["AAA"])
    assert "AAA" in result.frames
    assert "AAA" not in result.failures


def test_empty_initial_fetch_is_a_failure(store, universe, calendar):
    class Nothing(FakeProvider):
        def fetch_daily(self, symbol, ticker, start, end):
            import pandas as pd
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.Index([], name="date"), dtype=float)

    result = _feed(Nothing(), store, universe, calendar).history(date(2024, 1, 1), date(2024, 1, 31), symbols=["AAA"])
    assert "AAA" in result.failures
    assert "no rows" in result.failures["AAA"]
