from app.risk import size_position


def test_size_position_respects_default_per_trade_risk_cap():
    decision = size_position(entry=100, stop=90, capital=1_000_000)

    assert decision.allowed is True
    assert decision.quantity == 20_000
    assert decision.position_value == 2_000_000
    assert decision.planned_loss == 200_000
    assert "شبیه‌سازی" in decision.reason


def test_size_position_rejects_invalid_prices_and_capital():
    for entry, stop, capital in [(0, 1, 1000), (100, 0, 1000), (100, 90, 0)]:
        decision = size_position(entry, stop, capital)
        assert decision.allowed is False
        assert decision.quantity == 0


def test_size_position_requires_stop_below_entry_for_long():
    decision = size_position(entry=100, stop=100, capital=1_000_000)
    assert decision.allowed is False
    assert decision.quantity == 0


def test_size_position_caps_risk_budget_at_available_capital():
    decision = size_position(entry=100, stop=90, capital=50_000)
    assert decision.allowed is True
    assert decision.planned_loss == 50_000
