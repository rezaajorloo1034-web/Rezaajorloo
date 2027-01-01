"""Conservative USD-denominated global paper ledger for long and short positions."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def new_account(starting_capital_usd: float = 10_000.0) -> dict[str, Any]:
    capital = float(starting_capital_usd)
    if not (capital > 0 and capital < float("inf")):
        raise ValueError("Starting paper capital must be finite and positive.")
    return {
        "starting_capital_usd": capital,
        "cash_usd": capital,
        "next_trade_id": 1,
        "positions": {},
        "journal": [],
    }


def _equity(account: dict[str, Any]) -> float:
    locked_margin = sum(float(p["margin_usd"]) for p in account["positions"].values())
    unrealized = sum(
        float(p["quantity"]) * (float(p.get("last_mark_price", p["entry_price"])) - float(p["entry_price"]))
        * (1 if p["side"] == "LONG" else -1)
        for p in account["positions"].values()
    )
    return float(account["cash_usd"]) + locked_margin + unrealized


def open_position(
    account: dict[str, Any],
    *,
    symbol: str,
    market: str,
    side: str,
    entry_price: float,
    stop_price: float,
    target_price: float,
    score: float,
    fee_rate: float = 0.0005,
    risk_fraction: float = 0.005,
    max_open_risk_fraction: float = 0.02,
    max_exposure_fraction: float = 0.20,
    max_positions: int = 5,
) -> dict[str, Any]:
    side = str(side).upper()
    symbol = str(symbol).upper()
    market = str(market).lower()
    entry, stop, target = float(entry_price), float(stop_price), float(target_price)
    if side not in ("LONG", "SHORT"):
        return {"rejected_reason": "invalid_direction"}
    if not symbol or not market or not all(0 < v < float("inf") for v in (entry, stop, target)):
        return {"rejected_reason": "invalid_trade_prices"}
    if side == "LONG" and not stop < entry < target:
        return {"rejected_reason": "invalid_long_stop_target_geometry"}
    if side == "SHORT" and not target < entry < stop:
        return {"rejected_reason": "invalid_short_stop_target_geometry"}
    if any(p["symbol"] == symbol and p["market"] == market for p in account["positions"].values()):
        return {"rejected_reason": "position_already_open"}
    if len(account["positions"]) >= max_positions:
        return {"rejected_reason": "global_max_open_positions"}
    equity = _equity(account)
    risk_budget = equity * risk_fraction
    existing_risk = sum(float(p["planned_loss_usd"]) for p in account["positions"].values())
    if existing_risk + risk_budget > equity * max_open_risk_fraction + 1e-8:
        risk_budget = max(0.0, equity * max_open_risk_fraction - existing_risk)
    if risk_budget <= 0:
        return {"rejected_reason": "global_open_risk_limit"}
    stop_distance = abs(entry - stop)
    quantity = risk_budget / stop_distance
    max_notional = equity * max_exposure_fraction
    quantity = min(quantity, max_notional / entry)
    notional = quantity * entry
    planned_loss = quantity * stop_distance
    margin = notional  # 1x simulated exposure; no leverage.
    entry_fee = notional * fee_rate
    if quantity <= 0 or margin + entry_fee > float(account["cash_usd"]):
        return {"rejected_reason": "global_insufficient_free_cash"}
    trade_id = f"G{int(account['next_trade_id']):06d}"
    account["next_trade_id"] = int(account["next_trade_id"]) + 1
    trade = {
        "trade_id": trade_id,
        "status": "open",
        "market": market,
        "symbol": symbol,
        "side": side,
        "quote_currency": "USDT" if market.startswith("binance") else "USD",
        "entry_price": entry,
        "stop_price": stop,
        "target_price": target,
        "quantity": quantity,
        "notional_usd": notional,
        "margin_usd": margin,
        "entry_fee_usd": entry_fee,
        "planned_loss_usd": planned_loss,
        "opportunity_score": float(score),
        "opened_at": datetime.now(timezone.utc).isoformat(),
        "last_mark_price": entry,
        "leverage": 1,
        "live_trading_enabled": False,
    }
    account["cash_usd"] = float(account["cash_usd"]) - margin - entry_fee
    account["positions"][trade_id] = trade
    return {"trade": trade}


def close_position(
    account: dict[str, Any],
    trade_id: str,
    exit_price: float,
    reason: str,
    fee_rate: float = 0.0005,
    slippage_rate: float = 0.0005,
) -> dict[str, Any] | None:
    trade = account["positions"].get(str(trade_id))
    if trade is None:
        return None
    mark = float(exit_price)
    if not (mark > 0 and mark < float("inf")):
        return None
    side_sign = 1 if trade["side"] == "LONG" else -1
    # Adverse slippage on exit: sell lower for LONG, buy back higher for SHORT.
    fill = mark * (1 - slippage_rate if side_sign == 1 else 1 + slippage_rate)
    gross = float(trade["quantity"]) * (fill - float(trade["entry_price"])) * side_sign
    exit_fee = float(trade["quantity"]) * fill * fee_rate
    net = gross - float(trade["entry_fee_usd"]) - exit_fee
    account["cash_usd"] = float(account["cash_usd"]) + float(trade["margin_usd"]) + gross - exit_fee
    closed = {
        **trade,
        "status": "closed",
        "exit_mark_price": mark,
        "exit_price": fill,
        "exit_reason": str(reason),
        "gross_pnl_usd": gross,
        "exit_fee_usd": exit_fee,
        "realized_pnl_usd": net,
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "live_trading_enabled": False,
    }
    del account["positions"][str(trade_id)]
    account["journal"].append(closed)
    return closed


def mark_position(account: dict[str, Any], trade_id: str, mark_price: float) -> str | None:
    trade = account["positions"].get(str(trade_id))
    if trade is None or not (float(mark_price) > 0 and float(mark_price) < float("inf")):
        return None
    price = float(mark_price)
    trade["last_mark_price"] = price
    if trade["side"] == "LONG":
        if price <= float(trade["stop_price"]):
            return "stop_loss"
        if price >= float(trade["target_price"]):
            return "take_profit"
    else:
        if price >= float(trade["stop_price"]):
            return "stop_loss"
        if price <= float(trade["target_price"]):
            return "take_profit"
    return None


def account_snapshot(account: dict[str, Any]) -> dict[str, Any]:
    positions = list(account["positions"].values())
    locked = sum(float(p["margin_usd"]) for p in positions)
    unrealized = sum(
        float(p["quantity"]) * (float(p["last_mark_price"]) - float(p["entry_price"]))
        * (1 if p["side"] == "LONG" else -1)
        for p in positions
    )
    realized = sum(float(t.get("realized_pnl_usd", 0)) for t in account["journal"])
    return {
        "mode": "paper",
        "currency": "USD",
        "starting_capital_usd": round(float(account["starting_capital_usd"]), 2),
        "cash_usd": round(float(account["cash_usd"]), 2),
        "locked_margin_usd": round(locked, 2),
        "equity_usd": round(float(account["cash_usd"]) + locked + unrealized, 2),
        "unrealized_pnl_usd": round(unrealized, 2),
        "realized_pnl_usd": round(realized, 2),
        "open_position_count": len(positions),
        "positions": positions,
        "closed_trade_count": len(account["journal"]),
        "live_trading_enabled": False,
        "leverage": 1,
    }
