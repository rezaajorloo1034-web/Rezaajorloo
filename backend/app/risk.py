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
    if entry <= 0 or stop <= 0 or capital <= 0:
        return RiskDecision(False, 0, 0, 0, "قیمت ورود، حد ضرر و سرمایه باید مثبت باشند.")
    if stop >= entry:
        return RiskDecision(False, 0, 0, 0, "برای موقعیت خرید، حد ضرر باید پایین‌تر از ورود باشد.")
    risk_per_unit = entry - stop
    risk_budget = min(settings.max_risk_per_trade_toman, capital)
    quantity = risk_budget / risk_per_unit
    position_value = quantity * entry
    planned_loss = quantity * risk_per_unit
    return RiskDecision(True, quantity, position_value, planned_loss,
                        "محاسبه فقط برای شبیه‌سازی است؛ سفارش واقعی ارسال نمی‌شود.")
