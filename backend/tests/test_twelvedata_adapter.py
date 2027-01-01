from app.exchanges.twelvedata import _parse_utc_timestamp, DEFAULT_FX_SYMBOLS


def test_twelve_data_fx_allowlist_contains_multiple_major_pairs():
    assert DEFAULT_FX_SYMBOLS == ("EUR/USD", "GBP/USD", "USD/JPY", "XAU/USD", "XAG/USD")


def test_twelve_data_datetime_timestamp_is_parsed_as_utc():
    assert _parse_utc_timestamp("2027-01-01 12:00:00") == 1798804800


def test_twelve_data_quote_unix_timestamp_is_parsed():
    assert _parse_utc_timestamp(1798804800) == 1798804800
    assert _parse_utc_timestamp("1798804800") == 1798804800


def test_twelve_data_quote_millisecond_timestamp_is_normalized():
    assert _parse_utc_timestamp(1798804800000) == 1798804800


def test_twelve_data_iso_timestamp_with_timezone_is_normalized_to_utc():
    assert _parse_utc_timestamp("2027-01-01T15:30:00+03:30") == 1798804800
