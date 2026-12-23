from http.server import BaseHTTPRequestHandler
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        date_str = (qs.get("date", [""])[0]).strip()
        if date_str:
            payload = _shared.get_fx_rate_for_date(date_str)
            ttl = 86400 if payload.get("historical") else 300
            _shared.write_json_response(self, 200, payload, cache_seconds=ttl)
            return
        _shared.write_json_response(self, 200, _shared.get_fx_rate(), cache_seconds=300)
