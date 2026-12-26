# Hamrah-trader backend foundation

This folder is the first server-side foundation for the crypto scanner.

## Current safety mode

- Paper trading only. No live order placement exists.
- Nobitex public order-book data is read-only and requires no API token.
- Ramzinex is not connected yet: its current official API specification must be verified before an adapter is written.
- No API keys are required for current public market-data endpoints.
- Never put exchange credentials in this repository, frontend JavaScript, or chat.
- The backend runs separately from GitHub Pages.

## Implemented endpoints

- `GET /health` — service status and safety mode.
- `GET /risk/limits` — configured risk limits.
- `POST /risk/size` — paper position sizing.
- `GET /market/nobitex/BTCIRT` — read-only Nobitex order book.
- `GET /exchanges/status` — exchange adapter status.

For Nobitex IRT markets, the adapter converts quoted rial prices to toman for display. Verify units against the exchange UI before relying on any value.

## Run locally

Requires Python 3.11+.

```bash
cd backend
python -m venv .venv
# Windows:
.venv\\Scripts\\activate
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/docs

This is a development foundation, not a production trading system. Do not connect real funds.
