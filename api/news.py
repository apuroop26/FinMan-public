from http.server import BaseHTTPRequestHandler
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        _shared.write_json_response(self, 200, {"news": _shared.get_general_news()}, cache_seconds=300)
