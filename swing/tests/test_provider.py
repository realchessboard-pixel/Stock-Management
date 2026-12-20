from datetime import date

import pandas as pd
import pytest

from swing.data.provider import CsvProvider, ProviderError, YahooProvider

from .conftest import make_bars


def test_yahoo_normalises_multiindex_and_timestamps():
    raw = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    raw.index = pd.DatetimeIndex(pd.to_datetime(raw.index)).tz_localize("Asia/Kolkata")
    raw.columns = pd.MultiIndex.from_tuples([(c.capitalize(), "AAA.NS") for c in raw.columns])

    provider = YahooProvider(history_fn=lambda t, s, e: raw)
    out = provider.fetch_daily("AAA", "AAA.NS", date(2024, 1, 22), date(2024, 1, 24))
    assert list(out.columns) == ["open", "high", "low", "close", "volume"]
    assert out.index[0] == date(2024, 1, 22)


def test_yahoo_empty_response_is_provider_error():
    provider = YahooProvider(history_fn=lambda t, s, e: pd.DataFrame())
    with pytest.raises(ProviderError, match="no rows"):
        provider.fetch_daily("AAA", "AAA.NS", date(2024, 1, 1), date(2024, 1, 5))


def test_yahoo_exception_is_wrapped():
    def boom(t, s, e):
        raise ConnectionError("proxy said no")

    provider = YahooProvider(history_fn=boom)
    with pytest.raises(ProviderError, match="proxy said no"):
        provider.fetch_daily("AAA", "AAA.NS", date(2024, 1, 1), date(2024, 1, 5))


def test_yahoo_passes_inclusive_window_through():
    seen = {}

    def capture(t, s, e):
        seen["args"] = (t, s, e)
        return make_bars(s, e)

    YahooProvider(history_fn=capture).fetch_daily("AAA", "AAA.NS", date(2024, 1, 1), date(2024, 1, 5))
    assert seen["args"] == ("AAA.NS", date(2024, 1, 1), date(2024, 1, 5))


def test_csv_provider_reads_and_filters(tmp_path):
    frame = make_bars(date(2024, 1, 1), date(2024, 1, 31)).reset_index()
    frame.to_csv(tmp_path / "AAA.csv", index=False)
    out = CsvProvider(tmp_path).fetch_daily("AAA", "AAA.NS", date(2024, 1, 10), date(2024, 1, 12))
    assert list(out.index) == [date(2024, 1, 10), date(2024, 1, 11), date(2024, 1, 12)]


def test_csv_provider_missing_file_is_provider_error(tmp_path):
    with pytest.raises(ProviderError, match="no file"):
        CsvProvider(tmp_path).fetch_daily("ZZZ", "ZZZ.NS", date(2024, 1, 1), date(2024, 1, 5))
