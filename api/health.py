from http.server import BaseHTTPRequestHandler
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _shared


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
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
