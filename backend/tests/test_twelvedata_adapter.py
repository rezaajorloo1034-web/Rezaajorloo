from app.exchanges.twelvedata import _parse_utc_timestamp, DEFAULT_FX_SYMBOLS


def test_twelve_data_fx_allowlist_contains_multiple_major_pairs():
    assert DEFAULT_FX_SYMBOLS == ("EUR/USD", "GBP/USD", "USD/JPY", "XAU/USD", "XAG/USD")


def test_twelve_data_timestamp_is_parsed_as_utc():
    assert _parse_utc_timestamp("2027-01-01 12:00:00") == 1798804800
