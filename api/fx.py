from http.server import BaseHTTPRequestHandler
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        _shared.write_json_response(self, 200, _shared.get_fx_rate(), cache_seconds=300)
