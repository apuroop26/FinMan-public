# AegisQuant — Public Multi-User Deployment

This is the public-facing version of AegisQuant. All private brokerage data and client-side API keys have been removed:
- **Zero API-key setup for visitors**: `server.py` holds `FINNHUB_API_KEY` (and optional `GEMINI_API_KEY`) securely in server environment variables.
- **Built-in TTL Caching & Rate Limiting**: Shared server-side caching (`45s` quotes, `15m` news, `6h` analyst consensus, `7d` company profiles, `1h` FX) keeps traffic within Finnhub free-tier limits across multiple concurrent users, paired with per-IP rate limiting.
- **Private Per-Visitor Portfolios**: Each visitor's Stocks, Funds, and Transactions live privately in their own browser's `localStorage` (with CSV import/export).

## Run Locally
```bash
cp .env.example .env
# Edit .env and add your FINNHUB_API_KEY (recommend rotating your old local key first)
python3 server.py
```
Then open `http://localhost:8080`.

## Deploy to Render / Railway / Fly.io
1. Push this `FinMan-public/` folder to a Git repository (`.gitignore` excludes `.env` and `*.csv`).
2. Create a Web Service (Render reads `render.yaml` / `Procfile`, Fly.io or Docker uses `Dockerfile`).
3. Set environment variable `FINNHUB_API_KEY` (and optionally `GEMINI_API_KEY`) in your host's dashboard.
4. Rotate your previous local Finnhub key in the Finnhub dashboard since it was stored in your local-only `FinMan/index.html`.
