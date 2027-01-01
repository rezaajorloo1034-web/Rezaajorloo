from datetime import datetime, timezone

import pytest

from app.macro import build_usd_market_context


def sample_payload(**overrides):
    item = {
        "id": "usd",
        "unit": "IRT",
        "price": 296870.0,
        "change_pct": 0.35,
        "sources": 5,
        "spread_pct": 0.8,
        "updated_utc": "2027-01-01T10:00:00Z",
        "stale": False,
    }
    item.update(overrides)
    return {"item": item}


def test_usd_context_classifies_rising_and_preserves_toman_unit():
    now = datetime(2027, 1, 1, 10, 1, tzinfo=timezone.utc)
    result = build_usd_market_context(sample_payload(), now=now)
    assert result["trend"] == "rising"
    assert result["price_toman"] == 296870.0
    assert result["data_quality"] == "high"
    assert result["decision_use"] == "context_only"


def test_usd_context_classifies_falling_and_sideways():
    now = datetime(2027, 1, 1, 10, 1, tzinfo=timezone.utc)
    falling = build_usd_market_context(sample_payload(change_pct=-0.5), now=now)
    sideways = build_usd_market_context(sample_payload(change_pct=0.05), now=now)
    assert falling["trend"] == "falling"
    assert sideways["trend"] == "sideways"


def test_usd_context_rejects_stale_quote():
    now = datetime(2027, 1, 1, 10, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="کهنه"):
        build_usd_market_context(sample_payload(stale=True), now=now)


def test_usd_context_rejects_invalid_price():
    now = datetime(2027, 1, 1, 10, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="قیمت دلار"):
        build_usd_market_context(sample_payload(price=0), now=now)
