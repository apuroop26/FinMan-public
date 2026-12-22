#!/usr/bin/env python3
"""
AegisQuant Public Server
- Serves static frontend from ./public/index.html
- Proxies Finnhub REST API v1 with server-side API key & TTL caching
- Optionally proxies Gemini REST API for the Stock Analyst Agent
- Zero external Python dependencies (Python 3.9+ standard library only)
"""

from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Optional
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,12}$")


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from .env into os.environ if not already set."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


load_dotenv(BASE_DIR / ".env")

PORT = int(os.environ.get("PORT", "8080"))
FINNHUB_API_KEY = os.environ.get("FINNHUB_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DEFAULT_USD_SEK = float(os.environ.get("DEFAULT_USD_SEK", "10.85"))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "").strip()


class TTLCache:
    """Thread-safe in-memory key-value cache with per-entry TTL."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            expires_at, value = entry
            if now >= expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: object, ttl_seconds: int) -> None:
        with self._lock:
            self._store[key] = (time.monotonic() + ttl_seconds, value)


class RateLimiter:
    """Thread-safe per-IP sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True


CACHE = TTLCache()
RATE_LIMITER = RateLimiter()

TTL_QUOTE = 45          # 45s live quote cache
TTL_NEWS = 900          # 15m company & market news cache
TTL_REC = 21600         # 6h analyst consensus cache
TTL_PROFILE = 604800    # 7d company profile & logo cache
TTL_FX = 3600           # 1h USD/SEK exchange rate cache


def fetch_json(url: str, method: str = "GET", body: Optional[bytes] = None, headers: Optional[dict] = None, timeout: int = 10):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {"User-Agent": "AegisQuant/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def finnhub_cached(cache_key: str, ttl: int, endpoint: str, params: dict):
    cached = CACHE.get(cache_key)
    if cached is not None:
        return cached
    if not FINNHUB_API_KEY:
        raise RuntimeError("FINNHUB_API_KEY is not configured on the server.")
    qs = urllib.parse.urlencode({**params, "token": FINNHUB_API_KEY})
    url = f"https://finnhub.io/api/v1{endpoint}?{qs}"
    data = fetch_json(url)
    CACHE.set(cache_key, data, ttl)
    return data


def get_fx_rate() -> dict:
    cached = CACHE.get("fx:USD_SEK")
    if cached is not None:
        return cached
    if FINNHUB_API_KEY:
        try:
            fx = finnhub_cached("raw_fx:USD", TTL_FX, "/forex/rates", {"base": "USD"})
            rate = fx.get("quote", {}).get("SEK")
            if isinstance(rate, (int, float)) and rate > 0:
                out = {"base": "USD", "quote": "SEK", "rate": round(float(rate), 4), "source": "live"}
                CACHE.set("fx:USD_SEK", out, TTL_FX)
                return out
        except Exception:
            pass
        try:
            q = finnhub_cached("raw_fx:OANDA_USD_SEK", TTL_FX, "/quote", {"symbol": "OANDA:USD_SEK"})
            rate = q.get("c")
            if isinstance(rate, (int, float)) and rate > 0:
                out = {"base": "USD", "quote": "SEK", "rate": round(float(rate), 4), "source": "live"}
                CACHE.set("fx:USD_SEK", out, TTL_FX)
                return out
        except Exception:
            pass
    out = {"base": "USD", "quote": "SEK", "rate": round(DEFAULT_USD_SEK, 4), "source": "fallback"}
    CACHE.set("fx:USD_SEK", out, 300)
    return out


def get_general_news() -> list:
    if not FINNHUB_API_KEY:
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
    if not FINNHUB_API_KEY:
        return {"error": "FINNHUB_API_KEY not configured on server", "live": False}

    target_sym = symbol
    if "-" in symbol and (isin or query_name):
        lookup_key = f"search:{isin or query_name}"
        resolved = CACHE.get(lookup_key)
        if resolved is None:
            try:
                res = finnhub_cached(f"raw_search:{isin or query_name}", TTL_PROFILE, "/search", {"q": isin or query_name})
                hits = res.get("result", []) if isinstance(res, dict) else []
                match = next((h.get("symbol") for h in hits if h.get("symbol") and " " not in h.get("symbol")), "")
                resolved = match
            except Exception:
                resolved = ""
            CACHE.set(lookup_key, resolved, TTL_PROFILE)
        target_sym = resolved or ""

    if not target_sym:
        return {"symbol": symbol, "live": False, "news": get_general_news()}

    now_utc = datetime.now(timezone.utc)
    to_date = now_utc.strftime("%Y-%m-%d")
    from_date = (now_utc - timedelta(days=30)).strftime("%Y-%m-%d")

    quote = None
    rec = None
    news = []
    profile = None

    try:
        quote = finnhub_cached(f"quote:{target_sym}", TTL_QUOTE, "/quote", {"symbol": target_sym})
    except Exception:
        pass

    try:
        rec = finnhub_cached(f"rec:{target_sym}", TTL_REC, "/stock/recommendation", {"symbol": target_sym})
    except Exception:
        pass

    try:
        raw_news = finnhub_cached(
            f"news:{target_sym}:{to_date}",
            TTL_NEWS,
            "/company-news",
            {"symbol": target_sym, "from": from_date, "to": to_date},
        )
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
    except Exception:
        pass

    if not news:
        news = get_general_news()

    try:
        profile = finnhub_cached(f"profile:{target_sym}", TTL_PROFILE, "/stock/profile2", {"symbol": target_sym})
    except Exception:
        pass

    consensus = None
    if isinstance(rec, list) and rec:
        latest = rec[0]
        consensus = {
            "buy": int(latest.get("strongBuy", 0)) + int(latest.get("buy", 0)),
            "hold": int(latest.get("hold", 0)),
            "sell": int(latest.get("sell", 0)) + int(latest.get("strongSell", 0)),
        }

    live = bool(isinstance(quote, dict) and isinstance(quote.get("c"), (int, float)) and quote["c"] > 0)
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


class AppHandler(BaseHTTPRequestHandler):
    server_version = "AegisQuant/1.0"

    def client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return fwd or self.client_address[0]

    def send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if ALLOWED_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_security_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            self.send_json(200, {"status": "ok", "finnhubConfigured": bool(FINNHUB_API_KEY), "geminiConfigured": bool(GEMINI_API_KEY)})
            return

        if path == "/api/fx":
            if not RATE_LIMITER.allow(f"fx:{self.client_ip()}", limit=60):
                self.send_json(429, {"error": "Rate limit exceeded"})
                return
            self.send_json(200, get_fx_rate())
            return

        if path == "/api/news":
            if not RATE_LIMITER.allow(f"news:{self.client_ip()}", limit=60):
                self.send_json(429, {"error": "Rate limit exceeded"})
                return
            self.send_json(200, {"news": get_general_news()})
            return

        if path == "/api/stock":
            if not RATE_LIMITER.allow(f"stock:{self.client_ip()}", limit=120):
                self.send_json(429, {"error": "Rate limit exceeded. Please wait a moment."})
                return
            symbol = (qs.get("symbol", [""])[0]).strip().upper()
            if not TICKER_RE.match(symbol):
                self.send_json(400, {"error": "Invalid ticker symbol"})
                return
            isin = (qs.get("isin", [""])[0]).strip().upper()[:20]
            name = (qs.get("name", [""])[0]).strip()[:80]
            bundle = get_stock_bundle(symbol, isin=isin, query_name=name)
            self.send_json(200, bundle)
            return

        if path in ("/", "/index.html"):
            index_file = PUBLIC_DIR / "index.html"
            if not index_file.exists():
                self.send_json(404, {"error": "Frontend not found"})
                return
            content = index_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_security_headers()
            self.end_headers()
            self.wfile.write(content)
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/analyst":
            self.send_json(404, {"error": "Not found"})
            return

        if not RATE_LIMITER.allow(f"analyst:{self.client_ip()}", limit=20):
            self.send_json(429, {"error": "Analyst rate limit exceeded"})
            return

        if not GEMINI_API_KEY:
            self.send_json(200, {"fallback": True})
            return

        try:
            length = min(int(self.headers.get("Content-Length", "0")), 65536)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            question = str(body.get("question", "")).strip()[:500]
            portfolio = body.get("portfolio", [])[:30]
            usd_to_sek = float(body.get("usdToSek", DEFAULT_USD_SEK))

            prompt = (
                f"You are a concise, sharp Stock Analyst Agent advising on this portfolio JSON "
                f"(USD values, USD->SEK rate={usd_to_sek}):\n{json.dumps(portfolio)}\n\n"
                f"User question: {question}\n"
                f"Give clear, structured portfolio advice referencing the numbers above in USD and SEK. "
                f"Remind briefly this is informational, not personalized financial advice."
            )
            gem_url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.5-flash:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
            )
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
            res = fetch_json(gem_url, method="POST", body=payload, headers={"Content-Type": "application/json"}, timeout=15)
            reply = (
                res.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text")
            )
            if reply:
                self.send_json(200, {"reply": reply, "fallback": False})
                return
        except Exception:
            pass

        self.send_json(200, {"fallback": True})

    def log_message(self, format: str, *args) -> None:
        # Clean concise server logs without leaking query tokens
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.client_ip()} - {format % args}")


if __name__ == "__main__":
    addr = ("0.0.0.0", PORT)
    print(f"AegisQuant Public Server listening on http://0.0.0.0:{PORT}")
    print(f"Finnhub API Key configured: {'YES' if FINNHUB_API_KEY else 'NO (set FINNHUB_API_KEY)'}")
    print(f"Gemini AI Key configured:   {'YES' if GEMINI_API_KEY else 'NO (built-in quantitative advisor active)'}")
    ThreadingHTTPServer(addr, AppHandler).serve_forever()
