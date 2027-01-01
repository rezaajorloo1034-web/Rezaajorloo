import math
from dataclasses import dataclass

from .config import settings


@dataclass
class RiskDecision:
    allowed: bool
    quantity: float
    position_value: float
    planned_loss: float
    reason: str


def size_position(entry: float, stop: float, capital: float) -> RiskDecision:
    values = (entry, stop, capital)
    if not all(math.isfinite(value) for value in values):
        return RiskDecision(False, 0, 0, 0, "قیمت ورود، حد ضرر و سرمایه باید عددی متناهی باشند.")
    if entry <= 0 or stop <= 0 or capital <= 0:
        return RiskDecision(False, 0, 0, 0, "قیمت ورود، حد ضرر و سرمایه باید مثبت باشند.")
    if stop >= entry:
        return RiskDecision(False, 0, 0, 0, "برای موقعیت خرید، حد ضرر باید پایین‌تر از ورود باشد.")

    risk_per_unit = entry - stop
    risk_budget = min(float(settings.max_risk_per_trade_toman), capital)
    quantity_by_risk = risk_budget / risk_per_unit
    # This calculator is unleveraged: never suggest a position larger than
    # the supplied capital, even when a very tight stop permits more units.
    quantity_by_capital = capital / entry
    quantity = min(quantity_by_risk, quantity_by_capital)
    position_value = quantity * entry
    planned_loss = quantity * risk_per_unit
    return RiskDecision(
        True,
        quantity,
        position_value,
        planned_loss,
        "حجم بر اساس سقف ریسک و بدون اهرم محاسبه شد؛ سفارش واقعی ارسال نمی‌شود.",
    )
