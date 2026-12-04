"""Synthetic connection-pinning tests; never contact external services."""
import socket
import pytest
from src.etl import browser_egress as guard


@pytest.fixture(scope="module")
def tls_keypair(tmp_path_factory):
    """Create a throwaway certificate for the synthetic HTTPS server."""
    import os
    import subprocess

    folder = tmp_path_factory.mktemp("gce003-tls")
    cert, key = folder / "test-cert.pem", folder / "test-key.pem"
    subprocess.run(
        [os.environ.get("GCE_TEST_OPENSSL", "openssl"), "req", "-x509", "-newkey", "rsa:2048",
         "-nodes", "-days", "1", "-subj", "/CN=synthetic-gce-probe.com",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    return str(cert), str(key)


def test_private_and_mixed_dns_are_rejected_before_connect(monkeypatch):
    real_lookup = socket.getaddrinfo
    for answers in (("127.0.0.1",), ("8.8.8.8", "10.1.2.3"), ("::1",)):
        def fake_lookup(host, port, *a, **kw):
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in answers]
        monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
        calls = []
        monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: calls.append(a))
        with pytest.raises(ValueError, match="unsafe_dns_address"):
            guard._connect_public("https://synthetic-gce-probe.com/")
        assert not calls
    monkeypatch.setattr(socket, "getaddrinfo", real_lookup)


def test_connection_uses_validated_literal_without_re_resolving_hostname(monkeypatch):
    lookups = []
    def fake_lookup(host, port, *a, **kw):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]
    sentinel = object()
    connected = []
    monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
    monkeypatch.setattr(socket, "create_connection", lambda address, timeout: connected.append(address) or sentinel)
    assert guard._connect_public("https://synthetic-gce-probe.com/path") is sentinel
    assert lookups == ["synthetic-gce-probe.com"]
    assert connected == [("8.8.8.8", 443)]


def test_proxy_rejects_private_literal():
    from urllib.parse import urlsplit
    with guard.pinned_browser_proxy() as proxy:
        parts = urlsplit(proxy["server"])
        with socket.create_connection((parts.hostname, parts.port), timeout=5) as conn:
            conn.sendall(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n")
            assert b"403" in conn.recv(4096)


def test_real_chromium_uses_pinned_proxy_for_allowed_and_blocked_redirects(tmp_path, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit
    from src.etl.jd_extraction import default_browser_fetcher
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/blocked":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/private")
                self.end_headers()
            elif self.path == "/allowed":
                self.send_response(302)
                self.send_header("Location", "http://synthetic-gce-probe.com/page")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"SYNTHETIC JOB CONTENT " * 40)
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def fake_connect(url):
        assert urlsplit(url).hostname == "synthetic-gce-probe.com"
        return socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
    monkeypatch.setattr(guard, "_connect_public", fake_connect)
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    try:
        assert default_browser_fetcher("http://synthetic-gce-probe.com/blocked", timeout_ms=10000) == ""
        body = default_browser_fetcher("http://synthetic-gce-probe.com/allowed", timeout_ms=10000)
        assert "SYNTHETIC JOB CONTENT" in body
        assert "/blocked" in seen and "/page" in seen and "/private" not in seen
    finally:
        server.shutdown(); server.server_close(); thread.join()


def test_real_chromium_refuses_private_resolved_hostname(monkeypatch):
    from src.etl.jd_extraction import default_browser_fetcher
    real_getaddrinfo = socket.getaddrinfo
    def fake_lookup(host, port, *args, **kwargs):
        if host == "synthetic-gce-probe.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return real_getaddrinfo(host, port, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    assert default_browser_fetcher("http://synthetic-gce-probe.com/private", timeout_ms=10000) == ""


def test_chromium_proxy_checks_resolved_redirects_and_subresources(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from src.etl.jd_extraction import default_browser_fetcher
    seen, lookups, connected = [], [], []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://synthetic-private-gce.com/private")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html><body>" + b"SYNTHETIC JOB CONTENT " * 40 +
                    b'<iframe src="http://synthetic-private-gce.com/private"></iframe></body></html>')
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    real_lookup, real_connect = socket.getaddrinfo, socket.create_connection
    def fake_lookup(host, port, *args, **kwargs):
        if host in ("synthetic-gce-probe.com", "synthetic-private-gce.com"):
            lookups.append(host)
            ip = "8.8.8.8" if host == "synthetic-gce-probe.com" else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        return real_lookup(host, port, *args, **kwargs)
    def fake_connect(address, timeout=None, *args, **kwargs):
        connected.append(address)
        assert address == ("8.8.8.8", 80), address
        return real_connect(("127.0.0.1", server.server_port), timeout=timeout)
    monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
    monkeypatch.setattr(socket, "create_connection", fake_connect)
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    try:
        body = default_browser_fetcher("http://synthetic-gce-probe.com/page", timeout_ms=10000)
        assert "SYNTHETIC JOB CONTENT" in body
        assert "synthetic-private-gce.com" in lookups
        assert "/private" not in seen
        assert default_browser_fetcher("http://synthetic-gce-probe.com/redirect", timeout_ms=10000) == ""
        assert "/redirect" in seen and "/private" not in seen
        assert connected and all(item == ("8.8.8.8", 80) for item in connected)
    finally:
        server.shutdown(); server.server_close(); thread.join()


def test_connect_tunnel_relays_only_through_validated_connector(monkeypatch):
    from urllib.parse import urlsplit
    import threading
    target = socket.socket(); target.bind(("127.0.0.1", 0)); target.listen(1)
    received = []
    def serve():
        conn, _ = target.accept()
        with conn:
            received.append(conn.recv(100)); conn.sendall(b"synthetic-reply")
    thread = threading.Thread(target=serve, daemon=True); thread.start()
    requested = []
    def fake_connect(url):
        requested.append(url)
        return socket.create_connection(target.getsockname(), timeout=5)
    monkeypatch.setattr(guard, "_connect_public", fake_connect)
    try:
        with guard.pinned_browser_proxy() as proxy:
            parts = urlsplit(proxy["server"])
            with socket.create_connection((parts.hostname, parts.port), timeout=5) as conn:
                conn.settimeout(5)
                conn.sendall(b"CONNECT synthetic-gce-probe.com:443 HTTP/1.1\r\nHost: synthetic-gce-probe.com:443\r\n\r\n")
                assert b"200" in conn.recv(4096)
                conn.sendall(b"synthetic-request")
                assert conn.recv(100) == b"synthetic-reply"
        thread.join(timeout=5)
        assert requested == ["https://synthetic-gce-probe.com:443/"]
        assert received == [b"synthetic-request"]
    finally:
        target.close(); thread.join(timeout=5)


def test_http_fetch_rebinding_is_blocked_before_private_connection(monkeypatch):
    from src.etl.jd_extraction import default_http_fetcher, BotChallengeError
    real_lookup = socket.getaddrinfo
    answers = []
    def fake_lookup(host, port, *args, **kwargs):
        if host == "synthetic-gce-probe.com":
            answers.append(host)
            ip = "8.8.8.8" if len(answers) == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        return real_lookup(host, port, *args, **kwargs)
    real_connect = socket.create_connection
    outbound = []
    def observe_connect(address, *args, **kwargs):
        outbound.append(address)
        return real_connect(address, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
    monkeypatch.setattr(socket, "create_connection", observe_connect)
    with pytest.raises((BotChallengeError, ValueError)):
        default_http_fetcher("http://synthetic-gce-probe.com/private", timeout=5)
    assert len(answers) >= 2
    assert ("127.0.0.1", 80) not in outbound


def test_http_fetch_allowed_redirect_uses_pinned_address(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from src.etl.jd_extraction import default_http_fetcher
    seen, connected = [], []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/start":
                self.send_response(302); self.send_header("Location", "/page"); self.end_headers()
            else:
                self.send_response(200); self.end_headers(); self.wfile.write(b"synthetic public content")
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    real_lookup, real_connect = socket.getaddrinfo, socket.create_connection
    def fake_lookup(host, port, *args, **kwargs):
        if host == "synthetic-gce-probe.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]
        return real_lookup(host, port, *args, **kwargs)
    def fake_connect(address, timeout=None, *args, **kwargs):
        connected.append(address)
        assert address == ("8.8.8.8", 80), address
        return real_connect(("127.0.0.1", server.server_port), timeout=timeout)
    monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
    monkeypatch.setattr(socket, "create_connection", fake_connect)
    try:
        assert default_http_fetcher("http://synthetic-gce-probe.com/start", timeout=5) == "synthetic public content"
        assert seen == ["/start", "/page"]
        assert len(connected) == 2 and all(a == ("8.8.8.8", 80) for a in connected)
    finally:
        server.shutdown(); server.server_close(); thread.join()


def test_chromium_blocks_https_downgrade_without_contacting_http_target(monkeypatch, tls_keypair):
    import ssl, threading
    from pathlib import Path
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from src.etl.jd_extraction import default_browser_fetcher
    seen = []
    class SecureHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append("https:" + self.path)
            self.send_response(302); self.send_header("Location", "http://synthetic-gce-probe.com/insecure"); self.end_headers()
        def log_message(self, *args): pass
    class PlainHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append("http:" + self.path); self.send_response(200); self.end_headers(); self.wfile.write(b"DOWNGRADED " * 80)
        def log_message(self, *args): pass
    secure = ThreadingHTTPServer(("127.0.0.1", 0), SecureHandler)
    plain = ThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*tls_keypair)
    secure.socket = tls.wrap_socket(secure.socket, server_side=True)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (secure, plain)]
    for thread in threads: thread.start()
    real_lookup, real_connect = socket.getaddrinfo, socket.create_connection
    def lookup(host, port, *args, **kwargs):
        if host == "synthetic-gce-probe.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]
        return real_lookup(host, port, *args, **kwargs)
    def connect(address, timeout=None, *args, **kwargs):
        assert address[0] == "8.8.8.8" and address[1] in (80, 443)
        port = secure.server_port if address[1] == 443 else plain.server_port
        return real_connect(("127.0.0.1", port), timeout=timeout)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setenv("NODE_OPTIONS", "--require=" + str(Path(__file__).parent / "gce003_tls_hook.cjs"))
    try:
        assert default_browser_fetcher("https://synthetic-gce-probe.com/start", timeout_ms=10000) == ""
        assert "https:/start" in seen and "http:/insecure" not in seen
    finally:
        for server in (secure, plain): server.shutdown(); server.server_close()
        for thread in threads: thread.join()


def test_cross_origin_iframe_redirect_cannot_downgrade(monkeypatch, tls_keypair):
    import ssl, threading
    from pathlib import Path
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from src.etl.jd_extraction import default_browser_fetcher
    seen = []
    class SecureHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append("https:" + self.path)
            if self.path == "/frame":
                self.send_response(302); self.send_header("Location", "http://synthetic-other-gce.com/insecure"); self.end_headers()
            else:
                self.send_response(200); self.end_headers()
                self.wfile.write(b"<html><body>" + b"SYNTHETIC JOB CONTENT " * 40 +
                    b'<iframe src="https://synthetic-other-gce.com/frame"></iframe></body></html>')
        def log_message(self, *args): pass
    class PlainHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append("http:" + self.path); self.send_response(200); self.end_headers(); self.wfile.write(b"INSECURE")
        def log_message(self, *args): pass
    secure = ThreadingHTTPServer(("127.0.0.1", 0), SecureHandler)
    plain = ThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*tls_keypair)
    secure.socket = tls.wrap_socket(secure.socket, server_side=True)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (secure, plain)]
    for thread in threads: thread.start()
    real_lookup, real_connect = socket.getaddrinfo, socket.create_connection
    def lookup(host, port, *args, **kwargs):
        if host in ("synthetic-gce-probe.com", "synthetic-other-gce.com"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]
        return real_lookup(host, port, *args, **kwargs)
    def connect(address, timeout=None, *args, **kwargs):
        assert address[0] == "8.8.8.8" and address[1] in (80, 443)
        return real_connect(("127.0.0.1", secure.server_port if address[1] == 443 else plain.server_port), timeout=timeout)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setenv("NODE_OPTIONS", "--require=" + str(Path(__file__).parent / "gce003_tls_hook.cjs"))
    try:
        assert "SYNTHETIC JOB CONTENT" in default_browser_fetcher("https://synthetic-gce-probe.com/start", timeout_ms=10000)
        assert "https:/frame" in seen and "http:/insecure" not in seen
    finally:
        for server in (secure, plain): server.shutdown(); server.server_close()
        for thread in threads: thread.join()


def test_standalone_browser_without_pinned_proxy_fails_closed(monkeypatch):
    import json, os, subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy(); env.pop("GCE_FETCH_PROXY", None); env.pop("NODE_OPTIONS", None)
    result = subprocess.run(["node", str(root / "CODE/browser/fetch-jd.mjs"),
                             "http://synthetic-gce-probe.com/"],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15, check=True)
    assert json.loads(result.stdout)["error"] == "missing_pinned_proxy"


@pytest.mark.parametrize("address", ["224.0.0.1", "ff02::1"])
def test_multicast_dns_and_literal_are_rejected_before_connect(monkeypatch, address):
    from src.etl.url_trust import is_private_or_local_host
    assert is_private_or_local_host(address)
    def fake_lookup(host, port, *a, **kw):
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port))]
    connected = []
    monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: connected.append(a))
    with pytest.raises(ValueError, match="unsafe_dns_address"):
        guard._connect_public("https://synthetic-gce-probe.com/")
    assert not connected


def test_chromium_blocks_script_navigation_downgrade(monkeypatch, tls_keypair):
    import ssl, threading
    from pathlib import Path
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from src.etl.jd_extraction import default_browser_fetcher
    seen = []
    class SecureHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append("https:" + self.path)
            self.send_response(200); self.end_headers()
            self.wfile.write(b"<html><script>location.href='http://synthetic-gce-probe.com/insecure'</script></html>")
        def log_message(self, *args): pass
    class PlainHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append("http:" + self.path); self.send_response(200); self.end_headers(); self.wfile.write(b"DOWNGRADED " * 80)
        def log_message(self, *args): pass
    secure = ThreadingHTTPServer(("127.0.0.1", 0), SecureHandler)
    plain = ThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*tls_keypair)
    secure.socket = tls.wrap_socket(secure.socket, server_side=True)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (secure, plain)]
    for thread in threads: thread.start()
    real_lookup, real_connect = socket.getaddrinfo, socket.create_connection
    def lookup(host, port, *args, **kwargs):
        if host == "synthetic-gce-probe.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]
        return real_lookup(host, port, *args, **kwargs)
    def connect(address, timeout=None, *args, **kwargs):
        assert address[0] == "8.8.8.8" and address[1] in (80, 443)
        port = secure.server_port if address[1] == 443 else plain.server_port
        return real_connect(("127.0.0.1", port), timeout=timeout)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setenv("NODE_OPTIONS", "--require=" + str(Path(__file__).parent / "gce003_tls_hook.cjs"))
    try:
        assert default_browser_fetcher("https://synthetic-gce-probe.com/start", timeout_ms=10000) == ""
        assert "https:/start" in seen and "http:/insecure" not in seen
    finally:
        for server in (secure, plain): server.shutdown(); server.server_close()
        for thread in threads: thread.join()
