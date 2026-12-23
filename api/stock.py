from http.server import BaseHTTPRequestHandler
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        symbol = (qs.get("symbol", [""])[0]).strip().upper()
        if not _shared.TICKER_RE.match(symbol):
            _shared.write_json_response(self, 400, {"error": "Invalid ticker symbol"})
            return

        isin = (qs.get("isin", [""])[0]).strip().upper()[:20]
        name = (qs.get("name", [""])[0]).strip()[:80]
        bundle = _shared.get_stock_bundle(symbol, isin=isin, query_name=name)
        _shared.write_json_response(self, 200, bundle, cache_seconds=30 if bundle.get("live") else 0)
