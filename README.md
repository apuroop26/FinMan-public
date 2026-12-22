# FinMan — Public Multi-User Build (Vercel + Supabase)

This is the public-facing build of FinMan with all private brokerage data and client-side API keys removed.

## Architecture
- **Frontend (`public/index.html`)**: Served statically via Vercel CDN. Visitor portfolios and transactions stay private in each user's browser `localStorage` (`aq_pub_*`).
- **Vercel Serverless Functions (`api/*.py`)**:
  - `api/health.py` (mapped to `/health` and `/api/health`)
  - `api/stock.py` (`/api/stock?symbol=AAPL`)
  - `api/fx.py` (`/api/fx`)
  - `api/news.py` (`/api/news`)
  - `api/analyst.py` (`/api/analyst`)
- **Supabase Cache (`market_cache` table)**: Shared cross-instance TTL cache via PostgREST (`45s` quotes, `15m` news, `6h` analyst consensus, `7d` company profiles, `1h` FX) so concurrent users share Finnhub calls.

## Deploy to Vercel
1. Run [supabase_schema.sql](supabase_schema.sql) in your Supabase **SQL Editor** to create `market_cache`, `user_holdings`, and `user_transactions` with Row-Level Security (`auth.uid() = user_id`).
2. Push this `FinMan-public/` folder to GitHub (`.gitignore` excludes `.env`, `.vercel`, and `*.csv`).
3. Import the repo in Vercel (**Framework Preset**: `Other`, **Output Directory**: `public`).
4. Set these **Environment Variables** in Vercel:
   - `FINNHUB_API_KEY` (use a newly rotated key)
   - `SUPABASE_URL`
   - `SUPABASE_ANON_KEY` (for browser login & RLS-scoped portfolio queries)
   - `SUPABASE_SERVICE_ROLE_KEY` (server-only cache key)
   - `GEMINI_API_KEY` *(optional, for server-side AI analyst chat)*
   *(The `USD → SEK` rate is fetched automatically from `xe.com`, with live JSON FX fallbacks.)*
5. Click **Deploy** and verify `/health` and `/api/stock?symbol=AAPL`.

## Run Locally
```bash
cp .env.example .env
# Fill FINNHUB_API_KEY (and optionally SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY) in .env
python3 server.py
```
Then open `http://localhost:8080`.
