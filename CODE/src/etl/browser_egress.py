"""Private, connection-pinning HTTP proxy for read-only Chromium extraction.

Every outbound socket is opened to an address returned by the shared public
address validator, rather than resolving the hostname again at connect time.
This proxy is only for the short-lived job-description browser.
"""
from __future__ import annotations

from contextlib import contextmanager
import select
import socket
import socketserver
import threading
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler

from src.etl.url_trust import public_addresses, validate_public_url


def _connect_public(url: str) -> socket.socket:
    """Validate every DNS answer then connect to one of those exact IPs."""
    if not validate_public_url(url):
        raise ValueError("unsafe_fetch_url")
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = public_addresses(url)
    last = None
    for address in addresses:
        try:
            # address is an IP literal: create_connection cannot re-resolve the
            # attacker-controlled hostname between validation and connection.
            return socket.create_connection((address, port), timeout=10)
        except OSError as exc:
            last = exc
    raise OSError("no validated address was reachable") from last


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = False
    daemon_threads = True
    block_on_close = False


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15

    def log_message(self, *args):
        pass

    def _relay(self, upstream):
        self.connection.settimeout(None)
        upstream.settimeout(None)
        sockets = (self.connection, upstream)
        while True:
            ready, _, _ = select.select(sockets, [], [], 30)
            if not ready:
                return
            for source in ready:
                data = source.recv(65536)
                if not data:
                    return
                (upstream if source is self.connection else self.connection).sendall(data)

    def do_CONNECT(self):
        try:
            parts = urlsplit("https://" + self.path)
            if parts.path or parts.query or parts.fragment or parts.username or parts.password:
                raise ValueError("bad_connect")
            url = "https://" + self.path + "/"
            if parts.port not in (None, 443):
                raise ValueError("bad_port")
            with _connect_public(url) as upstream:
                self.send_response(200, "Connection Established")
                self.end_headers()
                self._relay(upstream)
        except (OSError, ValueError):
            try: self.send_error(403, "blocked destination")
            except OSError: pass
        self.close_connection = True

    def _http_request(self):
        try:
            parts = urlsplit(self.path)
            if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
                raise ValueError("bad_request")
            if parts.port not in (None, 80):
                raise ValueError("bad_port")
            # The proxy is read-only. Body-bearing requests are rejected.
            if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
                raise ValueError("request_body")
            target = parts.path or "/"
            if parts.query: target += "?" + parts.query
            with _connect_public(self.path) as upstream:
                headers = [(k, v) for k, v in self.headers.items()
                           if k.lower() not in ("proxy-authorization", "proxy-connection", "connection", "host")]
                lines = [f"{self.command} {target} HTTP/1.1", f"Host: {parts.netloc}",
                         "Connection: close"]
                lines.extend(f"{k}: {v}" for k, v in headers)
                upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
                self._relay(upstream)
        except (OSError, ValueError, UnicodeError):
            try: self.send_error(403, "blocked destination")
            except OSError: pass
        self.close_connection = True

    do_GET = _http_request
    do_HEAD = _http_request


@contextmanager
def pinned_browser_proxy():
    """Start an ephemeral loopback proxy and always shut it down."""
    server = _Server(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, name="gce-browser-proxy", daemon=True)
    thread.start()
    try:
        yield {"server": f"http://127.0.0.1:{server.server_address[1]}"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
