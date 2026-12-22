from http.server import BaseHTTPRequestHandler
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        sb_url = _shared.supabase_url()
        sb_anon = _shared.supabase_anon_key()
        _shared.write_json_response(
            self,
            200,
            {
                "supabaseUrl": sb_url,
                "supabaseAnonKey": sb_anon,
                "authEnabled": bool(sb_url and sb_anon),
            },
            cache_seconds=60,
        )
