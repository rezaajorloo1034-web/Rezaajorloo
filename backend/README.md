# Hamrah-trader backend foundation

This folder is the first server-side foundation for the crypto scanner.

## Current safety mode

- Paper trading only. No live order placement exists.
- No API keys are required for public market-data endpoints.
- Exchange credentials must never be placed in this repository, frontend JavaScript, or chat.
- The backend is designed to run separately from GitHub Pages.

## Planned stages

1. Verify current official public market-data APIs for Nobitex and Ramzinex.
2. Add read-only market-data adapters.
3. Add a deterministic signal scanner and risk checks.
4. Add a simulated order ledger with fees/slippage assumptions.
5. Backtest and monitor before considering any live-trading integration.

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
