"""
Shared utilities for Vercel Python Serverless Functions & local server.py.
- Zero external dependencies (Python 3.9+ stdlib only)
- Uses Supabase PostgREST (`market_cache` table) as shared cross-instance TTL cache
- Falls back cleanly to in-memory cache if Supabase env vars are absent
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
import threading
import time
from typing import Optional
import urllib.error
import urllib.parse
import urllib.request

TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,12}$")

TTL_QUOTE = 45          # 45s live quote cache
TTL_NEWS = 900          # 15m company & market news cache
TTL_REC = 21600         # 6h analyst consensus cache
TTL_PROFILE = 604800    # 7d company profile & logo cache
TTL_FX = 3600           # 1h USD/SEK exchange rate cache
TTL_FX_HIST = 2592000   # 30d immutable historical daily FX cache
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_MEM_LOCK = threading.Lock()
_MEM_CACHE: dict[str, tuple[float, object]] = {}


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default


def finnhub_key() -> str:
    return env_str("FINNHUB_API_KEY")


def gemini_key() -> str:
    return env_str("GEMINI_API_KEY")


_SUPABASE_PATH_SUFFIX_RE = re.compile(r"/(?:rest|auth|storage|graphql|realtime|functions)/v1(?:/.*)?$", re.I)


def normalize_supabase_url(raw: str) -> str:
    val = (raw or "").strip().strip('"').strip("'").rstrip("/")
    if not val:
        return ""
    if "://" not in val:
        val = f"https://{val}"
    parsed = urllib.parse.urlparse(val)
    host = (parsed.netloc or "").strip()
    path = parsed.path or ""

    # Handle mistakenly pasted Supabase Dashboard URL (https://supabase.com/dashboard/project/<ref>/...)
    if host.lower() in ("supabase.com", "www.supabase.com", "app.supabase.com"):
        m = re.search(r"/project/([a-z0-9]{10,40})", path, re.I)
        if m:
            return f"https://{m.group(1)}.supabase.co"

    scheme = parsed.scheme or "https"
    if host.lower().endswith(".supabase.co") or host.lower().endswith(".supabase.in"):
        return f"{scheme}://{host}"

    cleaned_path = _SUPABASE_PATH_SUFFIX_RE.sub("", path).rstrip("/")
    return f"{scheme}://{host}{cleaned_path}"


def supabase_url() -> str:
    return normalize_supabase_url(env_str("SUPABASE_URL"))


def supabase_service_key() -> str:
    return env_str("SUPABASE_SERVICE_ROLE_KEY")


def supabase_anon_key() -> str:
    return env_str("SUPABASE_ANON_KEY")


def default_usd_sek() -> float:
    return env_float("DEFAULT_USD_SEK", 10.85)


def allowed_origin() -> str:
    return env_str("ALLOWED_ORIGIN")


def fetch_json(
    url: str,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[dict] = None,
    timeout: int = 10,
):
    merged_headers = {"User-Agent": "FinMan/1.0"}
    if headers:
        merged_headers.update(headers)
    req = urllib.request.Request(url, data=body, method=method, headers=merged_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def _mem_get(key: str):
    now = time.monotonic()
    with _MEM_LOCK:
        item = _MEM_CACHE.get(key)
        if not item:
            return None
        expires_at, val = item
        if now >= expires_at:
            del _MEM_CACHE[key]
            return None
        return val


def _mem_set(key: str, val: object, ttl_seconds: int) -> None:
    with _MEM_LOCK:
        _MEM_CACHE[key] = (time.monotonic() + ttl_seconds, val)


def _supabase_headers() -> dict[str, str]:
    key = supabase_service_key()
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def cache_get(key: str):
    """Check warm memory first, then Supabase market_cache."""
    mem = _mem_get(key)
    if mem is not None:
        return mem

    sb_url = supabase_url()
    sb_key = supabase_service_key()
    if not sb_url or not sb_key:
        return None

    try:
        qs = urllib.parse.urlencode({"cache_key": f"eq.{key}", "select": "payload,expires_at", "limit": "1"})
        rows = fetch_json(f"{sb_url}/rest/v1/market_cache?{qs}", headers=_supabase_headers(), timeout=4)
        if isinstance(rows, list) and rows:
            row = rows[0]
            exp_str = str(row.get("expires_at", "")).replace("Z", "+00:00")
            exp_dt = datetime.fromisoformat(exp_str)
            now_dt = datetime.now(timezone.utc)
            if exp_dt > now_dt:
                rem = max(1, int((exp_dt - now_dt).total_seconds()))
                payload = row.get("payload")
                _mem_set(key, payload, min(rem, 60))
                return payload
    except Exception:
        pass
    return None


def cache_set(key: str, payload: object, ttl_seconds: int) -> None:
    _mem_set(key, payload, ttl_seconds)
    sb_url = supabase_url()
    sb_key = supabase_service_key()
    if not sb_url or not sb_key:
        return

    try:
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
        body = json.dumps({"cache_key": key, "payload": payload, "expires_at": expires_at}).encode("utf-8")
        headers = {**_supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"}
        fetch_json(f"{sb_url}/rest/v1/market_cache", method="POST", body=body, headers=headers, timeout=4)
    except Exception:
        pass


def finnhub_cached(cache_key: str, ttl: int, endpoint: str, params: dict):
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    token = finnhub_key()
    if not token:
        raise RuntimeError("FINNHUB_API_KEY is not configured on the server.")
    qs = urllib.parse.urlencode({**params, "token": token})
    data = fetch_json(f"https://finnhub.io/api/v1{endpoint}?{qs}", timeout=8)
    if endpoint == "/quote" and (not isinstance(data, dict) or not isinstance(data.get("c"), (int, float)) or data["c"] <= 0):
        return data
    cache_set(cache_key, data, ttl)
    return data


def fetch_yahoo_quote_fallback(symbol: str) -> Optional[dict]:
    """Server-side fallback for non-US / fund / dashed tickers when Finnhub returns c<=0."""
    cache_key = f"yquote:{symbol}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    candidates = [symbol]
    if "-" in symbol:
        candidates.append(symbol.replace("-", "."))
    for sym in candidates:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1d&interval=15m"
        try:
            res = fetch_json(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
                timeout=6,
            )
            meta = (((res or {}).get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
            cur = meta.get("regularMarketPrice")
            if isinstance(cur, (int, float)) and cur > 0:
                currency = str(meta.get("currency") or "USD").upper()
                fx_div = 1.0
                if currency == "SEK":
                    fx_div = float(get_fx_rate().get("rate") or default_usd_sek()) or 10.85
                elif currency != "USD":
                    # Best-effort FX lookup via Frankfurter if non-USD/non-SEK
                    try:
                        fx_res = fetch_json(f"https://api.frankfurter.app/latest?from={urllib.parse.quote(currency)}&to=USD", timeout=4)
                        r_usd = (fx_res or {}).get("rates", {}).get("USD")
                        if isinstance(r_usd, (int, float)) and r_usd > 0:
                            fx_div = 1.0 / float(r_usd)
                    except Exception:
                        pass

                prev_close = meta.get("chartPreviousClose") or meta.get("previousClose") or cur
                open_px = meta.get("regularMarketOpen") or prev_close
                day_high = meta.get("regularMarketDayHigh") or max(cur, open_px)
                day_low = meta.get("regularMarketDayLow") or min(cur, open_px)
                out = {
                    "quote": {
                        "c": round(float(cur) / fx_div, 4),
                        "o": round(float(open_px) / fx_div, 4),
                        "pc": round(float(prev_close) / fx_div, 4),
                        "h": round(float(day_high) / fx_div, 4),
                        "l": round(float(day_low) / fx_div, 4),
                    },
                    "profile": {
                        "name": meta.get("longName") or meta.get("shortName") or sym,
                        "exchange": meta.get("exchangeName") or meta.get("fullExchangeName") or "",
                        "logo": "",
                    },
                }
                cache_set(cache_key, out, TTL_QUOTE)
                return out
        except Exception:
            continue
    return None


def fetch_xe_usd_sek() -> Optional[float]:
    """Attempt to read live USD -> SEK mid-market rate from xe.com converter page."""
    url = "https://www.xe.com/currencyconverter/convert/?Amount=1&From=USD&To=SEK"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            if resp.status != 200:
                return None
            html = resp.read().decode("utf-8", errors="ignore")
            # Match XE Next.js payload ("SEK":10.xx) or rendered text ("1.00 USD = 10.xx SEK")
            patterns = [
                r'"toCurrency"\s*:\s*"SEK"[^}]*"rate"\s*:\s*([0-9]+\.[0-9]+)',
                r'"SEK"\s*:\s*([0-9]+\.[0-9]+)',
                r'1(?:\.00)?\s*USD\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*SEK',
            ]
            for pat in patterns:
                m = re.search(pat, html)
                if m:
                    val = float(m.group(1))
                    if 5.0 < val < 25.0:
                        return round(val, 4)
    except Exception:
        return None
    return None


def get_fx_rate() -> dict:
    cached = cache_get("fx:USD_SEK")
    if cached is not None:
        return cached

    # 1. Try xe.com first as requested
    xe_rate = fetch_xe_usd_sek()
    if xe_rate is not None:
        out = {"base": "USD", "quote": "SEK", "rate": xe_rate, "source": "xe.com"}
        cache_set("fx:USD_SEK", out, TTL_FX)
        return out

    # 2. Try Finnhub FX if available on plan
    if finnhub_key():
        try:
            fx = finnhub_cached("raw_fx:USD", TTL_FX, "/forex/rates", {"base": "USD"})
            rate = fx.get("quote", {}).get("SEK") if isinstance(fx, dict) else None
            if isinstance(rate, (int, float)) and rate > 0:
                out = {"base": "USD", "quote": "SEK", "rate": round(float(rate), 4), "source": "finnhub"}
                cache_set("fx:USD_SEK", out, TTL_FX)
                return out
        except Exception:
            pass
        try:
            q = finnhub_cached("raw_fx:OANDA_USD_SEK", TTL_FX, "/quote", {"symbol": "OANDA:USD_SEK"})
            rate = q.get("c") if isinstance(q, dict) else None
            if isinstance(rate, (int, float)) and rate > 0:
                out = {"base": "USD", "quote": "SEK", "rate": round(float(rate), 4), "source": "finnhub"}
                cache_set("fx:USD_SEK", out, TTL_FX)
                return out
        except Exception:
            pass

    # 3. Try free public JSON FX APIs (Frankfurter ECB -> ExchangeRate-API) so we never rely on a stale fixed rate
    try:
        frank = fetch_json("https://api.frankfurter.app/latest?from=USD&to=SEK", timeout=5)
        rate = frank.get("rates", {}).get("SEK") if isinstance(frank, dict) else None
        if isinstance(rate, (int, float)) and rate > 0:
            out = {"base": "USD", "quote": "SEK", "rate": round(float(rate), 4), "source": "frankfurter"}
            cache_set("fx:USD_SEK", out, TTL_FX)
            return out
    except Exception:
        pass

    try:
        er = fetch_json("https://open.er-api.com/v6/latest/USD", timeout=5)
        rate = er.get("rates", {}).get("SEK") if isinstance(er, dict) else None
        if isinstance(rate, (int, float)) and rate > 0:
            out = {"base": "USD", "quote": "SEK", "rate": round(float(rate), 4), "source": "open.er-api"}
            cache_set("fx:USD_SEK", out, TTL_FX)
            return out
    except Exception:
        pass

    out = {"base": "USD", "quote": "SEK", "rate": round(default_usd_sek(), 4), "source": "fallback"}
    cache_set("fx:USD_SEK", out, 300)
    return out


def fetch_xe_historical_usd_sek(date_str: str) -> Optional[float]:
    """Attempt to read historical daily USD -> SEK rate from xe.com currency tables."""
    if not _ISO_DATE_RE.match(date_str or ""):
        return None
    url = f"https://www.xe.com/currencytables/?from=USD&date={urllib.parse.quote(date_str)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            if resp.status != 200:
                return None
            html = resp.read().decode("utf-8", errors="ignore")
            patterns = [
                r'"SEK"\s*:\s*([0-9]+\.[0-9]+)',
                r'>SEK</a></th>\s*<td[^>]*>[^<]*</td>\s*<td[^>]*>([0-9]+(?:\.[0-9]+)?)</td>',
            ]
            for pat in patterns:
                m = re.search(pat, html)
                if m:
                    val = float(m.group(1))
                    if 4.0 < val < 25.0:
                        return round(val, 4)
    except Exception:
        return None
    return None


def get_fx_rate_for_date(date_str: str) -> dict:
    """Fetch USD -> SEK conversion rate for a specific YYYY-MM-DD date (historical ECB/XE/CDN, or live if today/future)."""
    clean_date = (date_str or "").strip()
    if not _ISO_DATE_RE.match(clean_date):
        return get_fx_rate()

    try:
        req_date = datetime.strptime(clean_date, "%Y-%m-%d").date()
        today_date = datetime.now(timezone.utc).date()
    except ValueError:
        return get_fx_rate()

    if req_date >= today_date:
        live = get_fx_rate()
        return {**live, "date": clean_date, "effectiveDate": today_date.isoformat(), "historical": False}

    cache_key = f"fx:USD_SEK:{clean_date}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    # 1. Free ECB historical rates via Frankfurter (returns nearest prior ECB business day for weekends/holidays)
    try:
        frank = fetch_json(f"https://api.frankfurter.app/{urllib.parse.quote(clean_date)}?from=USD&to=SEK", timeout=6)
        rate = frank.get("rates", {}).get("SEK") if isinstance(frank, dict) else None
        if isinstance(rate, (int, float)) and rate > 0:
            out = {
                "base": "USD",
                "quote": "SEK",
                "date": clean_date,
                "effectiveDate": str(frank.get("date") or clean_date),
                "rate": round(float(rate), 4),
                "source": "frankfurter-historical",
                "historical": True,
            }
            cache_set(cache_key, out, TTL_FX_HIST)
            return out
    except Exception:
        pass

    # 2. XE historical currency tables
    xe_rate = fetch_xe_historical_usd_sek(clean_date)
    if xe_rate is not None:
        out = {
            "base": "USD",
            "quote": "SEK",
            "date": clean_date,
            "effectiveDate": clean_date,
            "rate": xe_rate,
            "source": "xe.com-historical",
            "historical": True,
        }
        cache_set(cache_key, out, TTL_FX_HIST)
        return out

    # 3. Currency API CDN historical snapshot
    try:
        cdn = fetch_json(
            f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{urllib.parse.quote(clean_date)}/v1/currencies/usd.json",
            timeout=6,
        )
        rate = cdn.get("usd", {}).get("sek") if isinstance(cdn, dict) else None
        if isinstance(rate, (int, float)) and rate > 0:
            out = {
                "base": "USD",
                "quote": "SEK",
                "date": clean_date,
                "effectiveDate": str(cdn.get("date") or clean_date),
                "rate": round(float(rate), 4),
                "source": "currency-api-historical",
                "historical": True,
            }
            cache_set(cache_key, out, TTL_FX_HIST)
            return out
    except Exception:
        pass

    live = get_fx_rate()
    return {
        "base": "USD",
        "quote": "SEK",
        "date": clean_date,
        "effectiveDate": clean_date,
        "rate": live.get("rate", round(default_usd_sek(), 4)),
        "source": f"{live.get('source', 'fallback')}-current",
        "historical": False,
    }


def get_general_news() -> list:
    if not finnhub_key():
        return []
    try:
        items = finnhub_cached("news:general", TTL_NEWS, "/news", {"category": "general"})
        if isinstance(items, list):
            return [
                {
                    "title": n.get("headline") or "Market Update",
                    "publisher": n.get("source") or "Finnhub",
                    "link": n.get("url") or "https://finnhub.io",
                    "datetime": n.get("datetime") or 0,
                }
                for n in items[:5]
            ]
    except Exception:
        pass
    return []


def get_stock_bundle(symbol: str, isin: str = "", query_name: str = "") -> dict:
    target_sym = symbol
    if finnhub_key() and "-" in symbol and (isin or query_name):
        lookup_key = f"search:{isin or query_name}"
        resolved = cache_get(lookup_key)
        if resolved is None:
            try:
                res = finnhub_cached(f"raw_search:{isin or query_name}", TTL_PROFILE, "/search", {"q": isin or query_name})
                hits = res.get("result", []) if isinstance(res, dict) else []
                resolved = next((h.get("symbol") for h in hits if h.get("symbol") and " " not in h.get("symbol")), "")
            except Exception:
                resolved = ""
            cache_set(lookup_key, resolved, TTL_PROFILE)
        target_sym = resolved or symbol

    now_utc = datetime.now(timezone.utc)
    to_date = now_utc.strftime("%Y-%m-%d")
    from_date = (now_utc - timedelta(days=30)).strftime("%Y-%m-%d")

    quote = None
    rec = None
    raw_news = None
    profile = None

    if finnhub_key():
        def fetch_quote():
            q = finnhub_cached(f"quote:{target_sym}", TTL_QUOTE, "/quote", {"symbol": target_sym})
            if (not isinstance(q, dict) or not isinstance(q.get("c"), (int, float)) or q["c"] <= 0) and "-" in target_sym and "." not in target_sym:
                dot_sym = target_sym.replace("-", ".")
                q_dot = finnhub_cached(f"quote:{dot_sym}", TTL_QUOTE, "/quote", {"symbol": dot_sym})
                if isinstance(q_dot, dict) and isinstance(q_dot.get("c"), (int, float)) and q_dot["c"] > 0:
                    return q_dot
            return q

        def fetch_rec():
            return finnhub_cached(f"rec:{target_sym}", TTL_REC, "/stock/recommendation", {"symbol": target_sym})

        def fetch_cnews():
            return finnhub_cached(
                f"news:{target_sym}:{to_date}",
                TTL_NEWS,
                "/company-news",
                {"symbol": target_sym, "from": from_date, "to": to_date},
            )

        def fetch_prof():
            return finnhub_cached(f"profile:{target_sym}", TTL_PROFILE, "/stock/profile2", {"symbol": target_sym})

        with ThreadPoolExecutor(max_workers=4) as pool:
            f_quote = pool.submit(fetch_quote)
            f_rec = pool.submit(fetch_rec)
            f_news = pool.submit(fetch_cnews)
            f_prof = pool.submit(fetch_prof)
            try:
                quote = f_quote.result()
            except Exception:
                quote = None
            try:
                rec = f_rec.result()
            except Exception:
                rec = None
            try:
                raw_news = f_news.result()
            except Exception:
                raw_news = None
            try:
                profile = f_prof.result()
            except Exception:
                profile = None

    news = []
    if isinstance(raw_news, list) and raw_news:
        news = [
            {
                "title": n.get("headline") or "Market Update",
                "publisher": n.get("source") or "Finnhub",
                "link": n.get("url") or "https://finnhub.io",
                "datetime": n.get("datetime") or 0,
            }
            for n in raw_news[:5]
        ]
    elif finnhub_key():
        news = get_general_news()

    live = bool(isinstance(quote, dict) and isinstance(quote.get("c"), (int, float)) and quote["c"] > 0)
    if not live:
        y_fb = fetch_yahoo_quote_fallback(symbol)
        if y_fb and y_fb.get("quote"):
            quote = y_fb["quote"]
            live = True
            if not (isinstance(profile, dict) and profile.get("name")) and y_fb.get("profile"):
                profile = y_fb["profile"]

    if not live and not finnhub_key():
        return {"error": "FINNHUB_API_KEY not configured on server", "live": False}

    consensus = None
    if isinstance(rec, list) and rec:
        latest = rec[0]
        consensus = {
            "buy": int(latest.get("strongBuy", 0)) + int(latest.get("buy", 0)),
            "hold": int(latest.get("hold", 0)),
            "sell": int(latest.get("sell", 0)) + int(latest.get("strongSell", 0)),
        }

    return {
        "symbol": symbol,
        "resolvedSymbol": target_sym,
        "live": live,
        "quote": quote if live else None,
        "consensus": consensus,
        "news": news,
        "profile": {
            "name": profile.get("name"),
            "exchange": profile.get("exchange"),
            "logo": profile.get("logo"),
        } if isinstance(profile, dict) and profile.get("name") else None,
    }


def write_json_response(req_handler, status: int, payload: object, cache_seconds: int = 0) -> None:
    body = json.dumps(payload).encode("utf-8")
    req_handler.send_response(status)
    req_handler.send_header("Content-Type", "application/json; charset=utf-8")
    req_handler.send_header("Content-Length", str(len(body)))
    req_handler.send_header("X-Content-Type-Options", "nosniff")
    req_handler.send_header("X-Frame-Options", "DENY")
    req_handler.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
    if cache_seconds > 0:
        req_handler.send_header("Cache-Control", f"public, s-maxage={cache_seconds}, stale-while-revalidate={cache_seconds}")
    origin = allowed_origin()
    if origin:
        req_handler.send_header("Access-Control-Allow-Origin", origin)
        req_handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        req_handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    req_handler.end_headers()
    req_handler.wfile.write(body)
