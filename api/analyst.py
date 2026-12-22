from http.server import BaseHTTPRequestHandler
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(204)
        origin = _shared.allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_POST(self):
        gem_key = _shared.gemini_key()
        if not gem_key:
            _shared.write_json_response(self, 200, {"fallback": True})
            return

        try:
            length = min(int(self.headers.get("Content-Length", "0")), 65536)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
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
            reply = (
                res.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text")
            )
            if reply:
                _shared.write_json_response(self, 200, {"reply": reply, "fallback": False})
                return
        except Exception:
            pass

        _shared.write_json_response(self, 200, {"fallback": True})
