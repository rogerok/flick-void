#!/usr/bin/env python3
"""End-to-end Go HTTP+SSR+WS perimeter verification for issue #384.

Reuses `scripts/lifecycle/harness.py` primitives (`wait_for_listen_address`,
`wait_server_http_ready`, `http_request`, `assert_security_headers`,
`poll_until`, `tcp_port_refuses_connection`, `EXPECTED_SIGTERM_EXIT_CODE`)
plus a zero-dependency stdlib Python RFC 6455 WebSocket client to prove on a
real compiled Go binary (`tests/http-ws-integration/dist/flick-main`):

1. `RequestId` propagation on `200`/`404`/`500`, malformed-ID regeneration, and
   visibility inside `api`, `ui`, and `live` handlers.
2. Two principals (Alice & Bob) against one shared resource: anonymous, bad
   `Origin`, missing CSRF, revoked `Permit`, and cross-tenant requests leak
   zero foreign data and perform zero mutations.
3. SSR UI + SPA fallback isolation: `403`/`500` UI errors, unmatched UI
   subpaths (`404 Problem` with query string stripped), unsupported methods
   (`405 Problem` with `Allow`), `HEAD /orders`, authenticated `Cache-Control:
   private, no-store`, streaming SSR `Stream.ensuring` abort cleanup, static
   assets, and SPA fallback all on one Go HTTP listener.
4. Rejected WS pre-upgrades (bad/missing `Origin`, anonymous, cross-tenant,
   revoked `Permit`) return `403`/`401` with `attach_count == 0`.
5. Live cookie- and header-authenticated WS behind `request_id` +
   `skip_websocket_upgrade cors` + `security_headers`: bidirectional messages,
   mid-session revoked write `Permit`, expired feed subscription,
   `DisconnectSlowClient` isolating only the stalled client while a healthy
   peer receives every event, and abrupt TCP drop cleaning Hub counts to `0`.
6. Graceful `SIGTERM` drain (`rc == 143`, port closed, active WS subscription
   released and logged strictly BEFORE outer `provide` layer teardown).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_LIFECYCLE_DIR = _SCRIPTS_DIR / "lifecycle"
if str(_LIFECYCLE_DIR) not in sys.path:
    sys.path.insert(0, str(_LIFECYCLE_DIR))

import harness  # noqa: E402

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LISTEN_PREFIX = "Perimeter listens on "
_DEFAULT_BIN = Path("tests/http-ws-integration/dist/flick-main")
_DEFAULT_STATIC_DIR = Path("tests/http-ws-integration/static")
_DEFAULT_TIMEOUT = 10.0
_DEFAULT_GRACEFUL_SHUTDOWN_MS = 5000

OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


def compute_websocket_accept(sec_websocket_key: str) -> str:
    """Compute RFC 6455 §4.2.2 `Sec-WebSocket-Accept` digest from client key."""
    digest = hashlib.sha1((sec_websocket_key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_client_frame(
    opcode: int,
    payload: bytes,
    *,
    fin: bool = True,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode a masked RFC 6455 client-to-server WebSocket frame."""
    if not (0 <= opcode <= 0xF):
        raise ValueError(f"invalid WebSocket opcode: {opcode}")
    key = os.urandom(4) if mask_key is None else mask_key
    if len(key) != 4:
        raise ValueError("WebSocket mask_key must be exactly 4 bytes")

    first_byte = (0x80 if fin else 0x00) | opcode
    length = len(payload)
    header = bytearray([first_byte])
    if length <= 125:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(key)

    masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


def decode_frame_from_buffer(buf: bytearray) -> tuple[bool, int, bytes] | None:
    """Decode one RFC 6455 frame from `buf`, consuming its bytes, or return `None` if incomplete."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    offset = 2

    if length == 126:
        if len(buf) < offset + 2:
            return None
        length = struct.unpack("!H", buf[offset : offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(buf) < offset + 8:
            return None
        length = struct.unpack("!Q", buf[offset : offset + 8])[0]
        offset += 8

    mask_key = b""
    if masked:
        if len(buf) < offset + 4:
            return None
        mask_key = bytes(buf[offset : offset + 4])
        offset += 4

    if len(buf) < offset + length:
        return None
    payload = bytes(buf[offset : offset + length])
    del buf[: offset + length]

    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


def parse_http_response_head(raw: bytes) -> tuple[int, dict[str, str], bytes] | None:
    """Parse HTTP/1.1 status line and headers if `\\r\\n\\r\\n` is present; return remainder."""
    sep = raw.find(b"\r\n\r\n")
    if sep == -1:
        return None
    head_bytes = raw[:sep]
    remainder = raw[sep + 4 :]
    lines = head_bytes.decode("iso-8859-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise harness.LifecycleError(f"malformed HTTP status line: {lines[0]!r}")
    status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    return status, headers, remainder


@dataclass
class HandshakeResult:
    status: int
    headers: dict[str, str]
    body: bytes
    client: Rfc6455Client | None


class Rfc6455Client:
    """Minimal stdlib-only RFC 6455 WebSocket client for perimeter verification."""

    def __init__(self, sock: socket.socket, initial_buf: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(initial_buf)

    @classmethod
    def connect(
        cls,
        host: str,
        port: int,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT,
    ) -> HandshakeResult:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req_headers: dict[str, str] = {
            "Host": f"{host}:{port}",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": ws_key,
        }
        if headers:
            req_headers.update(headers)

        header_lines = "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
        raw_req = f"GET {path} HTTP/1.1\r\n{header_lines}\r\n".encode("iso-8859-1")

        try:
            sock = socket.create_connection((harness.connect_host(host), port), timeout=timeout_s)
        except TimeoutError:
            raise harness.LifecycleError(f"WS handshake timed out on {path}") from None
        except OSError as exc:
            raise harness.LifecycleError(f"WS handshake failed on {path}: {exc}") from exc

        hand_off = False
        try:
            sock.settimeout(timeout_s)
            try:
                sock.sendall(raw_req)
            except TimeoutError:
                raise harness.LifecycleError(f"WS handshake timed out on {path}") from None
            except OSError as exc:
                raise harness.LifecycleError(f"WS handshake failed on {path}: {exc}") from exc

            raw = bytearray()
            deadline = time.monotonic() + timeout_s
            parsed: tuple[int, dict[str, str], bytes] | None = None
            while parsed is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise harness.LifecycleError(f"WS handshake timed out on {path}")
                sock.settimeout(remaining)
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    raise harness.LifecycleError(f"WS handshake timed out on {path}") from None
                except OSError as exc:
                    raise harness.LifecycleError(f"WS handshake failed on {path}: {exc}") from exc
                if not chunk:
                    raise harness.LifecycleError(f"WS handshake closed before headers on {path}")
                raw.extend(chunk)
                parsed = parse_http_response_head(bytes(raw))

            status, resp_headers, remainder = parsed
            if status != 101:
                body_buf = bytearray(remainder)
                content_len = int(resp_headers.get("content-length", "0") or "0")
                while len(body_buf) < content_len:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    sock.settimeout(remaining)
                    try:
                        more = sock.recv(4096)
                    except (TimeoutError, OSError):
                        break
                    if not more:
                        break
                    body_buf.extend(more)
                return HandshakeResult(
                    status=status,
                    headers=resp_headers,
                    body=bytes(body_buf),
                    client=None,
                )

            expected_accept = compute_websocket_accept(ws_key)
            actual_accept = resp_headers.get("sec-websocket-accept", "")
            if actual_accept != expected_accept:
                raise harness.LifecycleError(
                    f"invalid Sec-WebSocket-Accept: expected {expected_accept!r}, got {actual_accept!r}"
                )
            hand_off = True
            return HandshakeResult(
                status=101,
                headers=resp_headers,
                body=b"",
                client=cls(sock, remainder),
            )
        finally:
            if not hand_off:
                try:
                    sock.close()
                except OSError:
                    pass

    def send_text(self, text: str) -> None:
        self._sock.sendall(encode_client_frame(OPCODE_TEXT, text.encode("utf-8")))

    def send_close(self, code: int = 1000) -> None:
        try:
            self._sock.sendall(encode_client_frame(OPCODE_CLOSE, struct.pack("!H", code)))
        except OSError:
            pass

    def recv_text(self, *, timeout_s: float = _DEFAULT_TIMEOUT) -> str | None:
        """Read next text message, replying to pings; returns `None` on close/EOF."""
        deadline = time.monotonic() + timeout_s
        while True:
            decoded = decode_frame_from_buffer(self._buf)
            if decoded is not None:
                _fin, opcode, payload = decoded
                if opcode == OPCODE_TEXT:
                    return payload.decode("utf-8")
                if opcode == OPCODE_PING:
                    self._sock.sendall(encode_client_frame(OPCODE_PONG, payload))
                    continue
                if opcode == OPCODE_PONG:
                    continue
                if opcode == OPCODE_CLOSE:
                    return None
                raise harness.LifecycleError(f"unexpected WS opcode {opcode}")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise harness.LifecycleError(f"WS recv_text timed out after {timeout_s:.2f}s")
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(4096)
            except TimeoutError:
                raise harness.LifecycleError(
                    f"WS recv_text timed out after {timeout_s:.2f}s"
                ) from None
            except (ConnectionResetError, BrokenPipeError, OSError):
                return None
            if not chunk:
                return None
            self._buf.extend(chunk)

    def expect_closed(self, *, timeout_s: float = _DEFAULT_TIMEOUT) -> None:
        """Assert the peer closes the WebSocket without delivering any unexpected text frame."""
        msg = self.recv_text(timeout_s=timeout_s)
        if msg is not None:
            raise harness.LifecycleError(f"expected WebSocket close/EOF, got text frame {msg!r}")

    def close(self) -> None:
        self.send_close()
        try:
            self._sock.close()
        except OSError:
            pass

    def abort_tcp(self) -> None:
        """Abruptly drop the TCP socket without sending a WebSocket Close frame (TCP RST)."""
        try:
            self._sock.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_LINGER,
                struct.pack("ii", 1, 0),
            )
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


def _metrics(server: harness.ManagedServer) -> dict[str, Any]:
    resp = harness.http_request(server.host, server.port, "GET", "/api/metrics")
    if resp.status != 200:
        raise harness.LifecycleError(f"GET /api/metrics failed: {resp.status} {resp.text()!r}")
    return resp.json_object()


def _control(server: harness.ManagedServer, action: str) -> dict[str, Any]:
    resp = harness.http_request(
        server.host,
        server.port,
        "POST",
        "/_test/control",
        raw_body=action.encode("utf-8"),
        headers={"Content-Type": "text/plain"},
    )
    if resp.status != 200:
        raise harness.LifecycleError(
            f"POST /_test/control ({action}) failed: {resp.status} {resp.text()!r}"
        )
    return resp.json_object()


def _expect_status(resp: harness.HttpResponse, expected: int, *, context: str) -> None:
    if resp.status != expected:
        raise harness.LifecycleError(
            f"{context}: expected HTTP {expected}, got {resp.status} (body={resp.text()[:200]!r})"
        )


def verify_request_id(server: harness.ManagedServer) -> None:
    """Verify valid RequestId propagation on 200/404/500 and malformed-ID regeneration."""
    r200 = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/api/health",
        headers={"X-Request-Id": "req-perimeter-200"},
    )
    _expect_status(r200, 200, context="GET /api/health valid rid")
    harness.assert_security_headers(r200.headers, context="GET /api/health")
    if r200.headers.get("x-request-id") != "req-perimeter-200":
        raise harness.LifecycleError(
            f"expected x-request-id 'req-perimeter-200', got {r200.headers.get('x-request-id')!r}"
        )
    if r200.json_object().get("request_id") != "req-perimeter-200":
        raise harness.LifecycleError(f"JSON request_id mismatch: {r200.text()!r}")
    if _metrics(server).get("last_api_rid") != "req-perimeter-200":
        raise harness.LifecycleError("api handler did not observe RequestId")

    r_bad = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/api/health",
        headers={"X-Request-Id": "bad id with spaces"},
    )
    _expect_status(r_bad, 200, context="GET /api/health malformed rid")
    regen = r_bad.headers.get("x-request-id", "")
    if not regen or "bad id" in regen or " " in regen:
        raise harness.LifecycleError(f"malformed RequestId not regenerated cleanly: {regen!r}")
    if r_bad.json_object().get("request_id") != regen:
        raise harness.LifecycleError("regenerated RequestId header/body mismatch")

    r404 = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/orders/missing/deep",
        headers={"X-Request-Id": "req-perimeter-404"},
    )
    _expect_status(r404, 404, context="GET /orders/missing/deep rid")
    harness.assert_security_headers(r404.headers, context="GET /orders/missing/deep")
    if r404.headers.get("x-request-id") != "req-perimeter-404":
        raise harness.LifecycleError(
            f"404 missing propagated x-request-id: {r404.headers.get('x-request-id')!r}"
        )

    r500 = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/api/boom",
        headers={"X-Request-Id": "req-perimeter-500"},
    )
    _expect_status(r500, 500, context="GET /api/boom rid")
    harness.assert_security_headers(r500.headers, context="GET /api/boom")
    if r500.headers.get("x-request-id") != "req-perimeter-500":
        raise harness.LifecycleError(
            f"500 missing propagated x-request-id: {r500.headers.get('x-request-id')!r}"
        )

    r_ui = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/orders",
        headers={"X-Request-Id": "req-perimeter-ui"},
    )
    _expect_status(r_ui, 200, context="GET /orders rid")
    if r_ui.headers.get("x-request-id") != "req-perimeter-ui":
        raise harness.LifecycleError("UI response missing propagated x-request-id")
    if _metrics(server).get("last_ui_rid") != "req-perimeter-ui":
        raise harness.LifecycleError("UI handler did not observe RequestId")


def verify_two_principals_and_write_protection(server: harness.ManagedServer) -> None:
    """Verify anonymous, cross-origin, missing CSRF, revoked Permit, and cross-tenant isolation."""
    origin = f"http://{server.host}:{server.port}"
    secret = "alice-secret-order-data"

    # Anonymous read and write denied with zero leaks/mutations.
    r_anon_get = harness.http_request(server.host, server.port, "GET", "/api/orders/1")
    _expect_status(r_anon_get, 401, context="anonymous GET /api/orders/1")
    if secret in r_anon_get.text():
        raise harness.LifecycleError("anonymous GET leaked foreign data")

    r_anon_post = harness.http_request(server.host, server.port, "POST", "/api/orders/1/mutate")
    _expect_status(r_anon_post, 401, context="anonymous POST /api/orders/1/mutate")

    # Principal B (Bob) cross-tenant read and write denied with zero leaks/mutations.
    r_bob_get = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/api/orders/1",
        headers={"Authorization": "Bearer hdr-bob"},
    )
    _expect_status(r_bob_get, 403, context="Bob GET /api/orders/1")
    if secret in r_bob_get.text():
        raise harness.LifecycleError("cross-tenant GET leaked Alice's data to Bob")

    def reject_bob_write() -> None:
        resp = harness.http_request(
            server.host,
            server.port,
            "POST",
            "/api/orders/1/mutate",
            headers={"Authorization": "Bearer hdr-bob"},
        )
        _expect_status(resp, 403, context="Bob POST /api/orders/1/mutate")

    reject_bob_write()

    csrf_tok = "tok-1234567890abcdef1234567890abcdef"
    # Alice cookie write with cross-origin Origin rejected by Void.Security.
    r_bad_origin = harness.http_request(
        server.host,
        server.port,
        "POST",
        "/api/orders/1/mutate",
        headers={
            "Cookie": f"void_sid=sess-alice; csrf_token={csrf_tok}",
            "Origin": "http://evil.example",
            "X-CSRF-Token": csrf_tok,
        },
    )
    _expect_status(r_bad_origin, 403, context="cross-origin cookie POST")
    harness.assert_security_headers(r_bad_origin.headers, context="cross-origin 403")

    # Alice cookie write with valid Origin but missing CSRF header rejected.
    r_no_csrf = harness.http_request(
        server.host,
        server.port,
        "POST",
        "/api/orders/1/mutate",
        headers={
            "Cookie": f"void_sid=sess-alice; csrf_token={csrf_tok}",
            "Origin": origin,
        },
    )
    _expect_status(r_no_csrf, 403, context="missing CSRF cookie POST")

    if _metrics(server)["order_1_revision"] != 0:
        raise harness.LifecycleError("rejected writes unexpectedly mutated order_1_revision")

    # Alice valid cookie + Origin + double-submit CSRF succeeds.
    r_ok_post = harness.http_request(
        server.host,
        server.port,
        "POST",
        "/api/orders/1/mutate",
        headers={
            "Cookie": f"void_sid=sess-alice; csrf_token={csrf_tok}",
            "Origin": origin,
            "X-CSRF-Token": csrf_tok,
        },
    )
    _expect_status(r_ok_post, 200, context="valid Alice cookie POST")
    if r_ok_post.json_object().get("revision") != 1:
        raise harness.LifecycleError(f"expected revision 1, got {r_ok_post.text()!r}")

    # Alice header read sees her own order.
    r_alice_get = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/api/orders/1",
        headers={"Authorization": "Bearer hdr-alice"},
    )
    _expect_status(r_alice_get, 200, context="Alice GET /api/orders/1")
    if r_alice_get.json_object().get("secret") != secret:
        raise harness.LifecycleError("Alice did not receive her own order payload")

    # Revoked write Permit denies Alice's mutation without incrementing revision.
    _control(server, "revoke_write")
    try:
        r_revoked = harness.http_request(
            server.host,
            server.port,
            "POST",
            "/api/orders/1/mutate",
            headers={
                "Cookie": f"void_sid=sess-alice; csrf_token={csrf_tok}",
                "Origin": origin,
                "X-CSRF-Token": csrf_tok,
            },
        )
        _expect_status(r_revoked, 403, context="revoked Permit POST")
        reject_bob_write()
        if _metrics(server)["order_1_revision"] != 1:
            raise harness.LifecycleError("revoked Permit POST still mutated order_1")
    finally:
        _control(server, "restore_write")


def verify_ssr_ui_and_spa_isolation(server: harness.ManagedServer) -> None:
    """Verify SSR cache headers, UI 403/500/404/405/HEAD, streaming abort cleanup, static & SPA."""
    r_guest = harness.http_request(server.host, server.port, "GET", "/orders")
    _expect_status(r_guest, 200, context="guest GET /orders")
    harness.assert_security_headers(r_guest.headers, context="guest GET /orders")
    if "Orders:guest" not in r_guest.text():
        raise harness.LifecycleError(f"unexpected guest SSR HTML: {r_guest.text()!r}")
    if r_guest.headers.get("cache-control") != "public, max-age=60":
        raise harness.LifecycleError(
            f"unexpected guest Cache-Control: {r_guest.headers.get('cache-control')!r}"
        )

    r_authed = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/orders",
        headers={"Cookie": "void_sid=sess-alice"},
    )
    _expect_status(r_authed, 200, context="authed GET /orders")
    if "Orders:alice" not in r_authed.text():
        raise harness.LifecycleError(f"unexpected authed SSR HTML: {r_authed.text()!r}")
    if r_authed.headers.get("cache-control") != "private, no-store":
        raise harness.LifecycleError(
            f"authenticated SSR must emit private, no-store, got {r_authed.headers.get('cache-control')!r}"
        )

    r_head = harness.http_request(server.host, server.port, "HEAD", "/orders")
    _expect_status(r_head, 200, context="HEAD /orders")

    r_403 = harness.http_request(server.host, server.port, "GET", "/orders/forbidden")
    _expect_status(r_403, 403, context="GET /orders/forbidden")
    if "application/problem+json" not in r_403.headers.get("content-type", ""):
        raise harness.LifecycleError(f"UI 403 not problem+json: {r_403.headers!r}")

    r_500 = harness.http_request(server.host, server.port, "GET", "/orders/boom")
    _expect_status(r_500, 500, context="GET /orders/boom")
    if "application/problem+json" not in r_500.headers.get("content-type", ""):
        raise harness.LifecycleError(f"UI 500 not problem+json: {r_500.headers!r}")

    r_404 = harness.http_request(
        server.host, server.port, "GET", "/orders/missing/deep?token=secret-leak"
    )
    _expect_status(r_404, 404, context="GET /orders/missing/deep")
    if "application/problem+json" not in r_404.headers.get("content-type", ""):
        raise harness.LifecycleError(f"UI 404 not problem+json: {r_404.headers!r}")
    if '"instance":"/orders/missing/deep"' not in r_404.text() or "secret-leak" in r_404.text():
        raise harness.LifecycleError(f"UI 404 failed instance/query stripping: {r_404.text()!r}")

    r_405 = harness.http_request(server.host, server.port, "POST", "/orders")
    _expect_status(r_405, 405, context="POST /orders")
    allow = r_405.headers.get("allow", "")
    if "GET" not in allow or "HEAD" not in allow:
        raise harness.LifecycleError(f"POST /orders 405 Allow header invalid: {allow!r}")

    r_js = harness.http_request(server.host, server.port, "GET", "/app.js")
    _expect_status(r_js, 200, context="GET /app.js")
    if "perimeter-static-js" not in r_js.text():
        raise harness.LifecycleError(f"unexpected static asset body: {r_js.text()!r}")

    r_spa = harness.http_request(
        server.host,
        server.port,
        "GET",
        "/app-route",
        headers={"Accept": "text/html"},
    )
    _expect_status(r_spa, 200, context="GET /app-route SPA fallback")
    if "perimeter-spa-index" not in r_spa.text():
        raise harness.LifecycleError(f"unexpected SPA fallback body: {r_spa.text()!r}")

    # Streaming SSR client abort triggers Stream.ensuring cleanup.
    cleanups_before = _metrics(server)["ssr_stream_cleanups"]
    sock = socket.create_connection((harness.connect_host(server.host), server.port), timeout=5.0)
    try:
        sock.sendall(
            f"GET /orders/stream HTTP/1.1\r\nHost: {server.host}:{server.port}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
        )
        seen = bytearray()
        deadline = time.monotonic() + 5.0
        while b"stream-start" not in seen:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise harness.LifecycleError("timed out waiting for first SSR stream chunk")
            sock.settimeout(rem)
            chunk = sock.recv(4096)
            if not chunk:
                raise harness.LifecycleError("SSR stream closed before first chunk")
            seen.extend(chunk)
    finally:
        sock.close()

    harness.poll_until(
        lambda: _metrics(server)["ssr_stream_cleanups"] > cleanups_before,
        timeout_s=5.0,
        interval_s=0.05,
        description="SSR Stream.ensuring cleanup after client HTTP abort",
    )


def verify_ws_pre_upgrade_guard(server: harness.ManagedServer) -> None:
    """Verify rejected WS upgrades return 403/401 and never call attach."""
    origin = f"http://{server.host}:{server.port}"
    before = _metrics(server)

    bad_origin = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live",
        headers={"Origin": "http://evil.example", "Cookie": "void_sid=sess-alice"},
    )
    if bad_origin.status != 403 or bad_origin.client is not None:
        raise harness.LifecycleError(f"bad Origin WS expected 403, got {bad_origin.status}")

    missing_origin = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live",
        headers={"Cookie": "void_sid=sess-alice"},
    )
    if missing_origin.status != 403 or missing_origin.client is not None:
        raise harness.LifecycleError(f"missing Origin WS expected 403, got {missing_origin.status}")

    anon = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live",
        headers={"Origin": origin},
    )
    if anon.status != 401 or anon.client is not None:
        raise harness.LifecycleError(f"anonymous WS expected 401, got {anon.status}")

    def reject_upgrade(cookie: str) -> None:
        hs = Rfc6455Client.connect(
            server.host,
            server.port,
            "/orders/live",
            headers={"Origin": origin, "Cookie": cookie},
        )
        if hs.status != 403 or hs.client is not None:
            raise harness.LifecycleError(f"policy-denied WS expected 403, got {hs.status}")

    reject_upgrade("void_sid=sess-bob")
    _control(server, "revoke_ws")
    try:
        reject_upgrade("void_sid=sess-alice")
        reject_upgrade("void_sid=sess-bob")
        after = _metrics(server)
        for key in (
            "attach_count", "topic_count", "total_subscribers", "last_ws_rid", "order_1_revision"
        ):
            if after[key] != before[key]:
                raise harness.LifecycleError(f"rejected WS upgrades changed {key}")

        # The owner's HTTP write is still permitted while upgrades are revoked.
        write = harness.http_request(
            server.host,
            server.port,
            "POST",
            "/api/orders/1/mutate",
            headers={"Authorization": "Bearer hdr-alice"},
        )
        _expect_status(write, 200, context="Alice POST with WS revoked")
        expected = before["order_1_revision"] + 1
        if (
            write.json_object().get("revision") != expected
            or _metrics(server)["order_1_revision"] != expected
        ):
            raise harness.LifecycleError("expected exactly one write with WS revoked")
    finally:
        _control(server, "restore_ws")


def verify_policy_denials(stdout_text: str) -> None:
    """Distinguish typed policy decisions behind identical public 403 responses."""
    actual = [line for line in stdout_text.splitlines() if line.startswith("POLICY_DENIED:")]
    expected = [
        "POLICY_DENIED:write:NotOwner",
        "POLICY_DENIED:write:WriteRevoked",
        "POLICY_DENIED:write:NotOwner",
        "POLICY_DENIED:ws:NotOwner",
        "POLICY_DENIED:ws:WsRevoked",
        "POLICY_DENIED:ws:NotOwner",
    ]
    if actual != expected:
        raise harness.LifecycleError("unexpected HTTP write or WS upgrade denial sequence")


def _metrics_equal(server: harness.ManagedServer, **expected: Any) -> bool:
    snapshot = _metrics(server)
    return all(snapshot.get(k) == v for k, v in expected.items())


def _verify_ws_write_recheck(server: harness.ManagedServer, denied_message: str) -> None:
    """Exercise the same message before and after write revocation on one connection."""
    origin = f"http://{server.host}:{server.port}"
    before = _metrics(server)
    # A revoked write does not revoke the upgrade. Restore before the first message.
    _control(server, "revoke_write")
    try:
        hs_cookie = Rfc6455Client.connect(
            server.host,
            server.port,
            "/orders/live",
            headers={
                "Origin": origin,
                "Cookie": "void_sid=sess-alice",
                "X-Request-Id": "req-perimeter-ws",
            },
        )
    finally:
        _control(server, "restore_write")
    if hs_cookie.status != 101 or hs_cookie.client is None:
        raise harness.LifecycleError(f"cookie WS upgrade failed: status={hs_cookie.status}")
    ws_cookie = hs_cookie.client
    try:
        harness.poll_until(
            lambda: _metrics_equal(
                server,
                attach_count=before["attach_count"] + 1,
                topic_count=1,
                total_subscribers=1,
                last_ws_rid="req-perimeter-ws",
            ),
            timeout_s=5.0,
            interval_s=0.05,
            description="cookie WS subscription & RequestId visibility",
        )
        ws_cookie.send_text("ping-hello")
        if ws_cookie.recv_text() != "echo:ping-hello":
            raise harness.LifecycleError("cookie WS echo mismatch")

        ws_cookie.send_text("mutate")
        msgs = {ws_cookie.recv_text(), ws_cookie.recv_text()}
        rev_now = before["order_1_revision"] + 1
        if _metrics(server)["order_1_revision"] != rev_now:
            raise harness.LifecycleError("expected exactly one cookie WS mutation")
        if f"ack:mutate:{rev_now}" not in msgs or f"rev:{rev_now}" not in msgs:
            raise harness.LifecycleError(f"cookie WS mutate frames mismatch: {msgs!r}")

        _control(server, "revoke_write")
        try:
            ws_cookie.send_text(denied_message)
            ws_cookie.expect_closed(timeout_s=5.0)
            if _metrics(server)["order_1_revision"] != rev_now:
                raise harness.LifecycleError("revoked WS write Permit still mutated order_1")
            harness.poll_until(
                lambda: _metrics_equal(server, total_subscribers=0, topic_count=0),
                timeout_s=5.0,
                interval_s=0.05,
                description="Hub cleanup after revoked WS write Permit",
            )
        finally:
            _control(server, "restore_write")
    finally:
        ws_cookie.close()


def verify_ws_live_duplex(server: harness.ManagedServer) -> None:
    """Verify cookie & header WS, revocation, expiry, DisconnectSlowClient, and abrupt TCP drop."""
    origin = f"http://{server.host}:{server.port}"

    # 1. Even an echo must pass the per-message recheck, not just the mutation handler.
    _verify_ws_write_recheck(server, "mutate")
    _verify_ws_write_recheck(server, "ping-hello")

    # 2. Header-authenticated WS + expired feed subscription closes without delivering post-expiry event.
    hs_hdr = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live",
        headers={"Origin": origin, "Authorization": "Bearer hdr-alice"},
    )
    if hs_hdr.status != 101 or hs_hdr.client is None:
        raise harness.LifecycleError(f"header WS upgrade failed: status={hs_hdr.status}")
    ws_hdr = hs_hdr.client
    try:
        harness.poll_until(
            lambda: _metrics_equal(server, total_subscribers=1),
            timeout_s=5.0,
            interval_s=0.05,
            description="header WS subscription",
        )
        _control(server, "publish:before-expire")
        if ws_hdr.recv_text() != "before-expire":
            raise harness.LifecycleError("header WS missed pre-expiry event")

        _control(server, "expire_feed")
        try:
            _control(server, "publish:after-expire-blocked")
            ws_hdr.expect_closed(timeout_s=5.0)
            harness.poll_until(
                lambda: _metrics_equal(server, total_subscribers=0, topic_count=0),
                timeout_s=5.0,
                interval_s=0.05,
                description="Hub cleanup after expired subscription",
            )
        finally:
            _control(server, "restore_feed")
    finally:
        ws_hdr.close()

    # 3. DisconnectSlowClient isolates stalled peer while healthy peer receives every event + abrupt TCP drop.
    if _control(server, "reset_slow").get("ok") is not True:
        raise harness.LifecycleError("failed to reset slow WS gate")
    hs_slow = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live?slow=1",
        headers={"Origin": origin, "Cookie": "void_sid=sess-alice"},
    )
    hs_healthy = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live",
        headers={"Origin": origin, "Authorization": "Bearer hdr-alice"},
    )
    if hs_slow.status != 101 or hs_slow.client is None:
        raise harness.LifecycleError(f"slow WS upgrade failed: status={hs_slow.status}")
    if hs_healthy.status != 101 or hs_healthy.client is None:
        hs_slow.client.close()
        raise harness.LifecycleError(f"healthy WS upgrade failed: status={hs_healthy.status}")

    ws_slow = hs_slow.client
    ws_healthy = hs_healthy.client
    try:
        harness.poll_until(
            lambda: _metrics_equal(server, total_subscribers=2, topic_count=1),
            timeout_s=5.0,
            interval_s=0.05,
            description="both slow and healthy WS subscribers registered",
        )

        # Only the slow reader can confirm ev1 has left its queue. Then ev2 and ev3
        # fill both slots while it is paused, so ev4 must disconnect it.
        for label in ("ev1", "ev2", "ev3"):
            rep = _control(server, f"publish:{label}")
            if rep.get("delivered") != 2 or rep.get("disconnected_slow") != 0:
                raise harness.LifecycleError(f"unexpected publish report for {label}: {rep!r}")
            if ws_healthy.recv_text() != label:
                raise harness.LifecycleError(f"healthy WS missed {label}")
            if label == "ev1" and _control(server, "await_slow_pull").get("ok") is not True:
                raise harness.LifecycleError("slow WS did not confirm pulling ev1")

        rep4 = _control(server, "publish:ev4")
        if rep4.get("delivered") != 1 or rep4.get("disconnected_slow") != 1:
            raise harness.LifecycleError(
                f"expected DisconnectSlowClient on ev4 (delivered=1, disconnected_slow=1), got {rep4!r}"
            )
        if ws_healthy.recv_text() != "ev4":
            raise harness.LifecycleError("healthy WS missed ev4 during slow-client disconnect")

        # Unblock slow gate so slow_ws drains WsBackpressureExceeded and closes cleanly.
        _control(server, "unpause_slow")
        # slow_ws may receive ev1 (pulled before overflow) then must close without receiving ev2..ev4.
        first_or_close = ws_slow.recv_text(timeout_s=5.0)
        if first_or_close == "ev1":
            ws_slow.expect_closed(timeout_s=5.0)
        elif first_or_close is not None:
            raise harness.LifecycleError(
                f"slow WS received unexpected frame after backpressure disconnect: {first_or_close!r}"
            )

        # Healthy subscriber continues receiving ev5 uninterrupted.
        rep5 = _control(server, "publish:ev5")
        if rep5.get("delivered") != 1 or rep5.get("disconnected_slow") != 0:
            raise harness.LifecycleError(f"unexpected publish report for ev5: {rep5!r}")
        if ws_healthy.recv_text() != "ev5":
            raise harness.LifecycleError("healthy WS missed ev5 after slow client disconnect")

        # Abrupt TCP drop on healthy subscriber cleans Hub topic & subscriber counts to 0.
        ws_healthy.abort_tcp()
        harness.poll_until(
            lambda: _metrics_equal(server, total_subscribers=0, topic_count=0),
            timeout_s=5.0,
            interval_s=0.05,
            description="Hub cleanup after abrupt TCP drop",
        )
    finally:
        ws_slow.close()
        ws_healthy.close()


def verify_sigterm_cleanup_ordering(
    stdout_text: str,
    *,
    expected_ws_disconnects: int | None = None,
) -> None:
    """Assert every attached WS connection (incl. pre-SIGTERM) cleaned up before outer teardown.

    Per Flick 0.5.0 `Http.WebSocket` docs, server shutdown both closes the socket
    with `1000` (ending `receive` with `None` -> `ClientClosed`) and interrupts the
    handler fiber (`ServerShutdown`). Either disconnect reason is valid here as
    long as every attached connection emits `WS_DISCONNECT:` and the final line
    before `OUTER_LAYER_TEARDOWN` logs `topics=0:subs=0`.
    """
    layer_marker = "OUTER_LAYER_TEARDOWN"
    if layer_marker not in stdout_text:
        raise harness.LifecycleError(
            f"missing outer layer teardown marker {layer_marker!r} in stdout:\n{stdout_text}"
        )
    layer_idx = stdout_text.index(layer_marker)
    lines_before = [line.strip() for line in stdout_text[:layer_idx].splitlines() if line.strip()]
    ws_lines = [line for line in lines_before if line.startswith("WS_DISCONNECT:")]
    if expected_ws_disconnects is not None and len(ws_lines) != expected_ws_disconnects:
        raise harness.LifecycleError(
            f"expected {expected_ws_disconnects} WS_DISCONNECT markers before {layer_marker!r}, "
            f"got {len(ws_lines)} ({ws_lines!r})\nfull stdout:\n{stdout_text}"
        )
    valid_shutdown_markers = {
        "WS_DISCONNECT:header:ServerShutdown:topics=0:subs=0",
        "WS_DISCONNECT:header:ClientClosed:topics=0:subs=0",
    }
    if not ws_lines or ws_lines[-1] not in valid_shutdown_markers:
        raise harness.LifecycleError(
            "expected final pre-teardown WS_DISCONNECT to be one of "
            f"{sorted(valid_shutdown_markers)!r} strictly before {layer_marker!r}, "
            f"got ws_lines={ws_lines!r}\nfull stdout:\n{stdout_text}"
        )


def verify_sigterm_graceful_drain(
    server: harness.ManagedServer,
    *,
    graceful_shutdown_ms: int = _DEFAULT_GRACEFUL_SHUTDOWN_MS,
) -> None:
    """Open live WS, send SIGTERM, assert rc==143, closed port, and WS cleanup before outer layer."""
    origin = f"http://{server.host}:{server.port}"
    hs = Rfc6455Client.connect(
        server.host,
        server.port,
        "/orders/live",
        headers={"Origin": origin, "Authorization": "Bearer hdr-alice"},
    )
    if hs.status != 101 or hs.client is None:
        raise harness.LifecycleError(f"pre-SIGTERM WS upgrade failed: status={hs.status}")
    ws = hs.client
    try:
        harness.poll_until(
            lambda: _metrics(server)["total_subscribers"] == 1,
            timeout_s=5.0,
            interval_s=0.05,
            description="pre-SIGTERM active WS subscriber",
        )

        expected_ws_disconnects = int(_metrics(server)["attach_count"])
        server.proc.send_signal(signal.SIGTERM)
        wait_limit = (graceful_shutdown_ms / 1000.0) + harness.DEFAULT_SHUTDOWN_SLACK
        try:
            rc = server.proc.wait(timeout=wait_limit)
        except subprocess.TimeoutExpired:
            server.proc.kill()
            server.proc.wait(timeout=5.0)
            raise harness.LifecycleError(
                f"server did not exit within {wait_limit:.2f}s after SIGTERM"
            ) from None

        server.join_output_readers(timeout_s=2.0)
        stdout_text = server.stdout_text()
        stderr_text = server.stderr_text()

        if rc != harness.EXPECTED_SIGTERM_EXIT_CODE:
            raise harness.LifecycleError(
                f"expected SIGTERM exit code {harness.EXPECTED_SIGTERM_EXIT_CODE}, got {rc} "
                f"(stderr={stderr_text[:300]!r})"
            )
        if stderr_text.strip():
            raise harness.LifecycleError(f"expected clean stderr on SIGTERM, got {stderr_text[:300]!r}")
        if not harness.tcp_port_refuses_connection(server.host, server.port, timeout_s=1.0):
            raise harness.LifecycleError("TCP port still accepts connections after SIGTERM exit")

        verify_sigterm_cleanup_ordering(
            stdout_text,
            expected_ws_disconnects=expected_ws_disconnects,
        )
    finally:
        ws.close()


def verify_negative_grace_period_startups(
    *,
    binary: Path,
    static_dir: Path,
) -> None:
    """Verify malformed and out-of-range GRACEFUL_SHUTDOWN_MS values fail fast at startup."""
    base_env = dict(os.environ)
    base_env["STATIC_DIR"] = str(static_dir.resolve())
    for bad_value in ("0", "60001", "notanumber", "-10", " 500 "):
        env = dict(base_env)
        env["GRACEFUL_SHUTDOWN_MS"] = bad_value
        harness.assert_negative_start(
            [str(binary.resolve())],
            env,
            label=f"negative-startup:bad-grace({bad_value!r})",
            timeout_s=harness.DEFAULT_STARTUP_FAIL_TIMEOUT,
            forbidden_secrets=(),
            readiness_marker=_LISTEN_PREFIX,
            expected_stderr_substring="configuration:",
        )


def run_perimeter_suite(
    *,
    binary: Path,
    static_dir: Path,
    graceful_shutdown_ms: int = _DEFAULT_GRACEFUL_SHUTDOWN_MS,
) -> None:
    if not binary.is_file():
        raise harness.LifecycleError(f"missing compiled Go perimeter binary: {binary}")
    if not static_dir.is_dir():
        raise harness.LifecycleError(f"missing static directory: {static_dir}")

    verify_negative_grace_period_startups(binary=binary, static_dir=static_dir)

    env = dict(os.environ)
    env["STATIC_DIR"] = str(static_dir.resolve())
    env["GRACEFUL_SHUTDOWN_MS"] = str(graceful_shutdown_ms)

    proc = subprocess.Popen(
        [str(binary.resolve())],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    server: harness.ManagedServer | None = None
    try:
        server = harness.wait_for_listen_address(
            proc,
            app_name="http-ws-perimeter",
            timeout_s=harness.DEFAULT_READY_TIMEOUT,
            secrets_to_redact=(),
            listen_prefix=_LISTEN_PREFIX,
            require_loopback=True,
        )
        harness.wait_server_http_ready(
            server=server,
            path="/api/health",
            phase="perimeter:http",
        )
        verify_request_id(server)
        verify_two_principals_and_write_protection(server)
        verify_ssr_ui_and_spa_isolation(server)
        verify_ws_pre_upgrade_guard(server)
        verify_ws_live_duplex(server)
        verify_sigterm_graceful_drain(server, graceful_shutdown_ms=graceful_shutdown_ms)
        verify_policy_denials(server.stdout_text())
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        if server is not None:
            server.join_output_readers(timeout_s=1.0)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify live Go HTTP+SSR+WS perimeter guarantees (#384)."
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=_DEFAULT_BIN,
        help="Path to compiled Go perimeter binary (default: tests/http-ws-integration/dist/flick-main).",
    )
    parser.add_argument(
        "--static-dir",
        type=Path,
        default=_DEFAULT_STATIC_DIR,
        help="Path to static assets directory (default: tests/http-ws-integration/static).",
    )
    parser.add_argument(
        "--graceful-shutdown-ms",
        type=int,
        default=_DEFAULT_GRACEFUL_SHUTDOWN_MS,
        help="Graceful shutdown timeout passed to server in milliseconds.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        grace_ms = harness.validate_graceful_shutdown_ms(args.graceful_shutdown_ms)
        run_perimeter_suite(
            binary=args.binary,
            static_dir=args.static_dir,
            graceful_shutdown_ms=grace_ms,
        )
    except (harness.LifecycleError, ValueError) as exc:
        sys.stderr.write(f"FAIL http-ws-perimeter: {exc}\n")
        return 1
    print("PASS http-ws-perimeter: all RequestId, dual-principal, SSR/SPA, WS guard, Hub, and SIGTERM checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
