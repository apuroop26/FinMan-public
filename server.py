#!/usr/bin/env python3
"""
Local development server for FinMan Public Build.
Shares the exact same api/_shared.py logic used by Vercel Python serverless functions.
"""

from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.parse

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
API_DIR = BASE_DIR / "api"
sys.path.insert(0, str(API_DIR))
import _shared  # noqa: E402


def load_dotenv(env_path: Path) -> None:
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


class RateLimiter:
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


RATE_LIMITER = RateLimiter()


class LocalDevHandler(BaseHTTPRequestHandler):
    server_version = "FinManLocal/1.0"

    def client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return fwd or self.client_address[0]

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        origin = _shared.allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/health", "/api/health"):
            _shared.write_json_response(
                self,
                200,
                {
                    "status": "ok",
                    "finnhubConfigured": bool(_shared.finnhub_key()),
                    "supabaseConfigured": bool(_shared.supabase_url() and _shared.supabase_service_key()),
                    "supabaseAuthConfigured": bool(_shared.supabase_url() and _shared.supabase_anon_key()),
                    "geminiConfigured": bool(_shared.gemini_key()),
                },
            )
            return

        if path == "/api/config":
            _shared.write_json_response(
                self,
                200,
                {
                    "supabaseUrl": _shared.supabase_url(),
                    "supabaseAnonKey": _shared.supabase_anon_key(),
                    "authEnabled": bool(_shared.supabase_url() and _shared.supabase_anon_key()),
                },
            )
            return

        if path == "/api/fx":
            if not RATE_LIMITER.allow(f"fx:{self.client_ip()}", limit=120):
                _shared.write_json_response(self, 429, {"error": "Rate limit exceeded"})
                return
            date_str = (qs.get("date", [""])[0]).strip()
            payload = _shared.get_fx_rate_for_date(date_str) if date_str else _shared.get_fx_rate()
            _shared.write_json_response(self, 200, payload)
            return

        if path == "/api/news":
            if not RATE_LIMITER.allow(f"news:{self.client_ip()}", limit=60):
                _shared.write_json_response(self, 429, {"error": "Rate limit exceeded"})
                return
            _shared.write_json_response(self, 200, {"news": _shared.get_general_news()})
            return

        if path == "/api/stock":
            if not RATE_LIMITER.allow(f"stock:{self.client_ip()}", limit=120):
                _shared.write_json_response(self, 429, {"error": "Rate limit exceeded"})
                return
            symbol = (qs.get("symbol", [""])[0]).strip().upper()
            if not _shared.TICKER_RE.match(symbol):
                _shared.write_json_response(self, 400, {"error": "Invalid ticker symbol"})
                return
            isin = (qs.get("isin", [""])[0]).strip().upper()[:20]
            name = (qs.get("name", [""])[0]).strip()[:80]
            _shared.write_json_response(self, 200, _shared.get_stock_bundle(symbol, isin=isin, query_name=name))
            return

        if path in ("/", "/index.html", "/login"):
            index_file = PUBLIC_DIR / "index.html"
            if not index_file.exists():
                _shared.write_json_response(self, 404, {"error": "Frontend not found"})
                return
            content = index_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(content)
            return

        _shared.write_json_response(self, 404, {"error": "Not found"})

    def do_POST(self) -> None:
        if urllib.parse.urlparse(self.path).path != "/api/analyst":
            _shared.write_json_response(self, 404, {"error": "Not found"})
            return

        if not RATE_LIMITER.allow(f"analyst:{self.client_ip()}", limit=20):
            _shared.write_json_response(self, 429, {"error": "Analyst rate limit exceeded"})
            return

        gem_key = _shared.gemini_key()
        if not gem_key:
            _shared.write_json_response(self, 200, {"fallback": True})
            return

        try:
            length = min(int(self.headers.get("Content-Length", "0")), 65536)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            question = str(body.get("question", "")).strip()[:500]
            portfolio = body.get("portfolio", [])[:30]
            usd_to_sek = float(body.get("usdToSek", _shared.default_usd_sek()))
            prompt = (
                f"You are a concise, sharp Stock Analyst Agent advising on this portfolio JSON "
                f"(USD values, USD->SEK rate={usd_to_sek}):\n{json.dumps(portfolio)}\n\n"
                f"User question: {question}\n"
                f"Give clear, structured portfolio advice referencing the numbers above in USD and SEK. "
                f"Remind briefly this is informational, not personalized financial advice."
            )
            gem_url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.5-flash:generateContent?key={urllib.parse.quote(gem_key)}"
            )
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
            res = _shared.fetch_json(gem_url, method="POST", body=payload, headers={"Content-Type": "application/json"}, timeout=15)
            reply = res.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text")
            if reply:
                _shared.write_json_response(self, 200, {"reply": reply, "fallback": False})
                return
        except Exception:
            pass

        _shared.write_json_response(self, 200, {"fallback": True})

    def log_message(self, format: str, *args) -> None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.client_ip()} - {format % args}")


if __name__ == "__main__":
    print(f"FinMan Local Server listening on http://0.0.0.0:{PORT}")
    print(f"Finnhub API Key configured:  {'YES' if _shared.finnhub_key() else 'NO'}")
    print(f"Supabase Cache configured:   {'YES' if (_shared.supabase_url() and _shared.supabase_service_key()) else 'NO (memory cache only)'}")
    print(f"Gemini AI Key configured:    {'YES' if _shared.gemini_key() else 'NO (built-in quantitative advisor active)'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), LocalDevHandler).serve_forever()
