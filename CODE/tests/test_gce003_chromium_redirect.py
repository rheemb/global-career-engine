"""Real Chromium redirect trust against a synthetic local HTTP server."""
import json
import os
from pathlib import Path
import subprocess
import socket
from urllib.parse import urlsplit
from src.etl import browser_egress as guard
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[2]

def test_redirect_rechecks_private_hop_and_allows_public_host(monkeypatch):
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/blocked":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/private")
                self.end_headers()
            elif self.path == "/invalid-authority":
                self.send_response(302)
                self.send_header("Location", "http://synthetic-gce-probe.com:/invalid-target")
                self.end_headers()
            elif self.path == "/allowed":
                self.send_response(302)
                self.send_header("Location", "http://synthetic-gce-probe.com/page")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"SYNTHETIC JOB CONTENT " * 40)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = os.environ.copy()
    env.pop("NODE_OPTIONS", None)
    def fake_connect(url):
        assert urlsplit(url).hostname == "synthetic-gce-probe.com"
        return socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
    monkeypatch.setattr(guard, "_connect_public", fake_connect)
    try:
        with guard.pinned_browser_proxy() as proxy:
            env["GCE_FETCH_PROXY"] = json.dumps(proxy)
            for endpoint in ("blocked", "invalid-authority", "allowed"):
                cmd = ["node", str(ROOT / "CODE/browser/fetch-jd.mjs"),
                       f"http://synthetic-gce-probe.com/{endpoint}", "--timeout=10000"]
                result = subprocess.run(cmd, cwd=ROOT, env=env, text=True, capture_output=True, timeout=35, check=True)
                data = json.loads(result.stdout)
                if endpoint != "allowed":
                    assert "error" in data, data
                else:
                    assert data.get("status") == "ok", data
                    assert data["finalUrl"].endswith("/page")
                    assert "SYNTHETIC JOB CONTENT" in data["body"]
        assert "/blocked" in seen and "/page" in seen
        assert "/invalid-authority" in seen
        assert "/private" not in seen
        assert "/invalid-target" not in seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
