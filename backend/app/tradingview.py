"""TradingView alert inbox.

Alerts are authenticated, validated and persisted for review only.
This module never opens, changes or closes a paper or live trading position.
"""
import hmac
import os
import uuid
from datetime import datetime, timezone
from typing import Literal

import psycopg
from psycopg.types.json import Jsonb
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

router = APIRouter(prefix="/integrations/tradingview", tags=["TradingView"])

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
WEBHOOK_TOKEN = os.getenv("TRADINGVIEW_WEBHOOK_TOKEN", "").strip()
PAPER_API_TOKEN = os.getenv("PAPER_API_TOKEN", "").strip()


class TradingViewAlert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=20, max_length=256)
    alert_id: str | None = Field(default=None, min_length=1, max_length=160)
    symbol: str = Field(min_length=1, max_length=80)
    side: Literal["BUY", "SELL", "LONG", "SHORT", "EXIT", "CLOSE"]
    timeframe: str = Field(default="unknown", max_length=20)
    price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    exchange: str | None = Field(default=None, max_length=80)
    alert_time: datetime | None = None
    strategy: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("side", mode="before")
    @classmethod
    def normalize_side(cls, value):
        return str(value).upper()

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value):
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("symbol must not be blank")
        return normalized


def initialize_storage() -> bool:
    """Create the durable alert inbox table; no trading state is modified."""
    if not DATABASE_URL:
        return False
    with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tradingview_alerts (
                alert_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                price DOUBLE PRECISION,
                exchange_name TEXT,
                alert_time TIMESTAMPTZ,
                received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                payload JSONB NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS tradingview_alerts_received_at_idx "
            "ON tradingview_alerts (received_at DESC)"
        )
    return True


def _require_paper_reader(authorization: str | None) -> None:
    if not PAPER_API_TOKEN:
        raise HTTPException(status_code=503, detail="Paper API read token is not configured.")
    scheme, separator, supplied = (authorization or "").partition(" ")
    if not separator or scheme.lower() != "bearer" or not hmac.compare_digest(supplied, PAPER_API_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid authorization token.")


@router.get("/status")
def tradingview_integration_status():
    return {
        "provider": "tradingview",
        "mode": "alert_inbox_only",
        "webhook_configured": bool(WEBHOOK_TOKEN),
        "durable_storage_configured": bool(DATABASE_URL),
        "automatic_order_placement": False,
        "live_trading_enabled": False,
    }


@router.post("/webhook")
def receive_tradingview_alert(alert: TradingViewAlert):
    """Accept a TradingView alert for review; never translate it into an order."""
    if not WEBHOOK_TOKEN:
        raise HTTPException(status_code=503, detail="TRADINGVIEW_WEBHOOK_TOKEN is not configured.")
    if not hmac.compare_digest(alert.token, WEBHOOK_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid TradingView webhook token.")
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="Persistent PostgreSQL storage is not configured.")

    side = {"BUY": "LONG", "SELL": "SHORT", "EXIT": "FLAT", "CLOSE": "FLAT"}.get(alert.side, alert.side)
    alert_id = alert.alert_id or uuid.uuid4().hex
    alert_time = alert.alert_time
    if alert_time is not None and alert_time.tzinfo is None:
        alert_time = alert_time.replace(tzinfo=timezone.utc)

    payload = alert.model_dump(exclude={"token"})
    payload["side"] = side
    payload["alert_time"] = alert_time.isoformat() if alert_time else None

    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
            conn.execute("SET statement_timeout = '1500ms'")
            row = conn.execute(
                """
                INSERT INTO tradingview_alerts
                    (alert_id, symbol, side, timeframe, price, exchange_name, alert_time, payload)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (alert_id) DO NOTHING
                RETURNING alert_id, received_at
                """,
                (
                    alert_id,
                    alert.symbol.strip().upper(),
                    side,
                    alert.timeframe,
                    alert.price,
                    alert.exchange,
                    alert_time,
                    Jsonb(payload),
                ),
            ).fetchone()
            if row is None:
                return {"accepted": True, "duplicate": True, "alert_id": alert_id, "mode": "inbox_only"}
            return {
                "accepted": True,
                "duplicate": False,
                "alert_id": row[0],
                "received_at": row[1].isoformat(),
                "mode": "inbox_only",
                "order_created": False,
            }
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail="Could not persist TradingView alert.") from exc


@router.get("/alerts")
def list_tradingview_alerts(
    limit: int = Query(50, ge=1, le=200),
    authorization: str | None = Header(default=None),
):
    _require_paper_reader(authorization)
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="Persistent PostgreSQL storage is not configured.")
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
            rows = conn.execute(
                """
                SELECT alert_id, symbol, side, timeframe, price, exchange_name,
                       alert_time, received_at, payload
                FROM tradingview_alerts
                ORDER BY received_at DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return {
            "provider": "tradingview",
            "mode": "alert_inbox_only",
            "count": len(rows),
            "alerts": [
                {
                    "alert_id": row[0],
                    "symbol": row[1],
                    "side": row[2],
                    "timeframe": row[3],
                    "price": row[4],
                    "exchange": row[5],
                    "alert_time": row[6].isoformat() if row[6] else None,
                    "received_at": row[7].isoformat(),
                    "payload": row[8],
                }
                for row in rows
            ],
            "automatic_order_placement": False,
            "live_trading_enabled": False,
        }
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail="Could not read TradingView alerts.") from exc
