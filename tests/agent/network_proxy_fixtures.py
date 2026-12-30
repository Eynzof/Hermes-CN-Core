"""P-225. Exercise real local clients with a refusing proxy and no external DNS."""
import json
import os
import socket
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

_PORTS = set()


def isolate(monkeypatch):
    # HTTPX & Requests can hold import-time aliases of getproxies. Refuse
    # every dial except this test's listeners, including host OS proxies.
    connect = socket.socket.connect
    resolve = socket.getaddrinfo

    def loopback(sock, address):
        if isinstance(address, tuple) and address[:2] not in _PORTS:
            raise AssertionError("unexpected outbound connection")
        return connect(sock, address)

    def local_dns(host, *args, **kwargs):
        if host not in ("127.0.0.1", "::1", "localhost", None):
            raise socket.gaierror("offline")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    monkeypatch.setattr(socket, "getaddrinfo", local_dns)
    monkeypatch.setattr("httpx._utils.getproxies", urllib.request.getproxies_environment)
    monkeypatch.setattr("requests.utils.getproxies", urllib.request.getproxies_environment)
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("HERMES_MANAGED_PROXY_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setattr(urllib.request, "proxy_bypass", urllib.request.proxy_bypass_environment)


@contextmanager
def listener(status=200, *, socks=False, tls=None, reject_handshake=False, redirect_to=None, ipv6=False):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            if socks:
                self.connection.settimeout(3)
                # Complete an anonymous SOCKS5 handshake. Serve the origin
                # response in-place: the fixture never forwards the connection.
                assert self.rfile.read(1) == b"\x05"
                self.rfile.read(self.rfile.read(1)[0])
                self.wfile.write(b"\x05\x00")
                assert self.rfile.read(3) == b"\x05\x01\x00"
                kind = self.rfile.read(1)[0]
                host = self.rfile.read(4 if kind == 1 else self.rfile.read(1)[0])
                self.rfile.read(2)
                hits.append(("SOCKS", host))
                self.wfile.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")

        def handle(self):
            if not reject_handshake:
                return super().handle()
            # Reply before reading an HTTP request line. SOCKS and TLS start
            # with binary handshakes which need not contain any newlines.
            self.connection.settimeout(3)
            hits.append(self.connection.recv(16384)[:1])
            self.connection.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")

        def do_GET(self):
            hits.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"build_info": "test", "models": [{"name": "test"}],
                               "capabilities": ["thinking"], "data": [{"id": "test"}]}).encode()
            self.send_response(status)
            if redirect_to:
                self.send_header("Location", redirect_to)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_CONNECT = do_POST = do_GET

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ipv6 else socket.AF_INET

    with Server(("::1" if ipv6 else "127.0.0.1", 0), Handler) as server:
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        _PORTS.add(server.server_address[:2])
        thread.start()
        try:
            yield server.server_port, hits
        finally:
            _PORTS.discard(server.server_address[:2])
            server.shutdown()
            thread.join(3)
