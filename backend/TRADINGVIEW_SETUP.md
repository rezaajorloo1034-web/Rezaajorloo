# TradingView alert inbox setup

This integration accepts TradingView webhook alerts and stores them in PostgreSQL for review.
It is an alert inbox only: it does not create, modify, or close paper or live orders.
Live trading remains disabled.

## 1. Configure the webhook token in Render

After this branch is reviewed and merged, add an environment variable to the Rezaajorloo Render service:

- Key: TRADINGVIEW_WEBHOOK_TOKEN
- Value: create a unique random secret of at least 32 characters.

Do not reuse a broker password, exchange API key, or the existing paper API token. Do not post the secret in chat, GitHub issues, or screenshots.

The app also requires the existing DATABASE_URL for durable alert storage.

## 2. Create an alert in TradingView

Create an alert from a Pine strategy or indicator and enable Webhook URL:

https://rezaajorloo.onrender.com/integrations/tradingview/webhook

The webhook feature requires two-factor authentication in TradingView. Send a valid JSON alert message.

For a Pine strategy that exposes order actions, use this template and replace the token placeholder inside TradingView:

    {
      "token": "REPLACE_WITH_TRADINGVIEW_WEBHOOK_TOKEN",
      "alert_id": "{{ticker}}-{{interval}}-{{time}}-{{strategy.order.action}}",
      "symbol": "{{ticker}}",
      "exchange": "{{exchange}}",
      "side": "{{strategy.order.action}}",
      "timeframe": "{{interval}}",
      "price": "{{close}}",
      "alert_time": "{{time}}",
      "strategy": "TradingView strategy"
    }

For an indicator alert rather than a strategy alert, create separate buy and sell alerts and use a fixed "side": "BUY" in the buy alert and "side": "SELL" in the sell alert. Do not use the strategy action placeholder unless the alert comes from a strategy that provides it.

## 3. Verify

- Integration status: GET /integrations/tradingview/status
- Stored alerts: GET /integrations/tradingview/alerts with the existing paper API bearer token in the Authorization header.

The webhook response confirms whether an alert was accepted or deduplicated. A successful response explicitly reports order_created: false.

## Safety and limitations

- Alerts are evidence for review, not trade instructions.
- No TradingView alert is automatically copied into either paper ledger.
- Duplicate alert IDs are ignored.
- Never include passwords, API keys, broker credentials, or account secrets in alert messages.
- TradingView webhook delivery can fail or be delayed; the sender's alert log should be checked.
