-- FinMan Supabase Schema (Shared Market Cache + Private Per-User Portfolios)
-- Run this in Supabase -> SQL Editor

-- 1. Shared Market Cache (accessed ONLY by Vercel serverless backend via service_role)
create table if not exists public.market_cache (
  cache_key text primary key,
  payload jsonb not null,
  expires_at timestamptz not null
);
alter table public.market_cache enable row level security;
-- Intentionally no public RLS policies on market_cache; only service_role accesses it.

-- 2. Private Per-User Watchlist Holdings (Stocks & Funds tabs)
create table if not exists public.user_holdings (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  asset_class text not null check (asset_class in ('STOCK', 'FUND')),
  symbol text not null,
  name text not null default '',
  isin text not null default '',
  shares numeric not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (user_id, asset_class, symbol)
);

alter table public.user_holdings enable row level security;

drop policy if exists "Users can view own holdings" on public.user_holdings;
create policy "Users can view own holdings"
  on public.user_holdings for select
  using (auth.uid() = user_id);

drop policy if exists "Users can insert own holdings" on public.user_holdings;
create policy "Users can insert own holdings"
  on public.user_holdings for insert
  with check (auth.uid() = user_id);

drop policy if exists "Users can update own holdings" on public.user_holdings;
create policy "Users can update own holdings"
  on public.user_holdings for update
  using (auth.uid() = user_id)
  with check (auth.uid() = user_id);

drop policy if exists "Users can delete own holdings" on public.user_holdings;
create policy "Users can delete own holdings"
  on public.user_holdings for delete
  using (auth.uid() = user_id);

-- 3. Private Per-User Transactions & Lots (Buys, Sales, Dates, Cost Basis)
create table if not exists public.user_transactions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  asset_class text not null check (asset_class in ('STOCK', 'FUND')),
  symbol text not null,
  tx_type text not null check (tx_type in ('BUY', 'SELL')),
  shares numeric not null,
  price_usd numeric not null,
  trade_date date not null,
  sale_date date,
  sale_price_usd numeric,
  commission_usd numeric not null default 0,
  fx_rate_sek numeric,
  sale_fx_rate_sek numeric,
  notes text not null default '',
  created_at timestamptz not null default now()
);

alter table public.user_transactions add column if not exists fx_rate_sek numeric;
alter table public.user_transactions add column if not exists sale_fx_rate_sek numeric;

alter table public.user_transactions enable row level security;

drop policy if exists "Users can view own transactions" on public.user_transactions;
create policy "Users can view own transactions"
  on public.user_transactions for select
  using (auth.uid() = user_id);

drop policy if exists "Users can insert own transactions" on public.user_transactions;
create policy "Users can insert own transactions"
  on public.user_transactions for insert
  with check (auth.uid() = user_id);

drop policy if exists "Users can update own transactions" on public.user_transactions;
create policy "Users can update own transactions"
  on public.user_transactions for update
  using (auth.uid() = user_id)
  with check (auth.uid() = user_id);

drop policy if exists "Users can delete own transactions" on public.user_transactions;
create policy "Users can delete own transactions"
  on public.user_transactions for delete
  using (auth.uid() = user_id);

-- Helpful indexes for fast per-user queries
create index if not exists idx_user_holdings_user_id on public.user_holdings(user_id);
create index if not exists idx_user_transactions_user_id on public.user_transactions(user_id, trade_date desc);
