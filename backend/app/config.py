import os
from dataclasses import dataclass

@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    trading_mode: str = os.getenv("TRADING_MODE", "paper").lower()
    max_risk_per_trade_toman: int = int(os.getenv("MAX_RISK_PER_TRADE_TOMAN", "200000"))
    max_open_risk_toman: int = int(os.getenv("MAX_OPEN_RISK_TOMAN", "600000"))
    max_daily_loss_toman: int = int(os.getenv("MAX_DAILY_LOSS_TOMAN", "600000"))
    max_open_positions: int = int(os.getenv("MAX_OPEN_POSITIONS", "3"))

settings = Settings()

if settings.trading_mode != "paper":
    raise RuntimeError("Only TRADING_MODE=paper is supported in this foundation.")
if min(settings.max_risk_per_trade_toman, settings.max_open_risk_toman,
       settings.max_daily_loss_toman, settings.max_open_positions) <= 0:
    raise RuntimeError("Risk limits must all be positive.")
