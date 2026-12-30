#!/usr/bin/env python3
"""Offline unit tests for `scripts/http_ws/verify_perimeter.py` RFC 6455 and HTTP helpers."""

from __future__ import annotations

import socket
import struct
import threading
import unittest

import verify_perimeter as vp


class Rfc6455CodecTests(unittest.TestCase):
    def test_rfc6455_example_accept_digest(self) -> None:
        # Canonical test vector from RFC 6455 §1.3.
        self.assertEqual(
            vp.compute_websocket_accept("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_encode_and_decode_short_medium_and_large_frames(self) -> None:
        mask = b"\x37\xfa\x21\x3d"
        for payload in (b"", b"hello", b"x" * 126, b"y" * 65540):
            encoded = vp.encode_client_frame(vp.OPCODE_TEXT, payload, mask_key=mask)
            buf = bytearray(encoded)
            decoded = vp.decode_frame_from_buffer(buf)
            self.assertIsNotNone(decoded)
            assert decoded is not None
            fin, opcode, body = decoded
            self.assertTrue(fin)
            self.assertEqual(opcode, vp.OPCODE_TEXT)
            self.assertEqual(body, payload)
            self.assertEqual(len(buf), 0)

    def test_decode_unmasked_server_frame_and_partial_buffering(self) -> None:
        payload = b"server-event"
        frame = bytes([0x81, len(payload)]) + payload
        buf = bytearray(frame[:4])
        self.assertIsNone(vp.decode_frame_from_buffer(buf))
        self.assertEqual(len(buf), 4)

        buf.extend(frame[4:])
        decoded = vp.decode_frame_from_buffer(buf)
        self.assertEqual(decoded, (True, vp.OPCODE_TEXT, payload))
        self.assertEqual(len(buf), 0)

    def test_decode_close_frame_payload(self) -> None:
        close_payload = struct.pack("!H", 1000) + b"bye"
        frame = bytes([0x80 | vp.OPCODE_CLOSE, len(close_payload)]) + close_payload
        buf = bytearray(frame)
        self.assertEqual(
            vp.decode_frame_from_buffer(buf),
            (True, vp.OPCODE_CLOSE, close_payload),
        )

    def test_invalid_opcode_and_mask_key_rejected(self) -> None:
        with self.assertRaises(ValueError):
            vp.encode_client_frame(0x10, b"hi")
        with self.assertRaises(ValueError):
            vp.encode_client_frame(vp.OPCODE_TEXT, b"hi", mask_key=b"\x01\x02")

    def test_parse_http_response_head_preserves_trailing_ws_bytes(self) -> None:
        trailing = bytes([0x81, 0x02]) + b"ok"
        raw = (
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
            + trailing
        )
        parsed = vp.parse_http_response_head(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        status, headers, remainder = parsed
        self.assertEqual(status, 101)
        self.assertEqual(headers["upgrade"], "websocket")
        self.assertEqual(headers["sec-websocket-accept"], "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        self.assertEqual(remainder, trailing)

    def test_parse_http_response_head_returns_none_when_incomplete(self) -> None:
        self.assertIsNone(vp.parse_http_response_head(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"))

    def test_sigterm_cleanup_ordering_accepts_server_shutdown_and_client_closed(self) -> None:
        for final_line in (
            "WS_DISCONNECT:header:ServerShutdown:topics=0:subs=0",
            "WS_DISCONNECT:header:ClientClosed:topics=0:subs=0",
        ):
            stdout = (
                "Perimeter listens on http://127.0.0.1:44497\n"
                "WS_DISCONNECT:header:PeerError \"reset\":topics=0:subs=0\n"
                f"{final_line}\n"
                "OUTER_LAYER_TEARDOWN\n"
            )
            vp.verify_sigterm_cleanup_ordering(stdout, expected_ws_disconnects=2)

    def test_sigterm_cleanup_ordering_rejects_missing_late_or_leaked_disconnect(self) -> None:
        late_stdout = (
            "OUTER_LAYER_TEARDOWN\n"
            "WS_DISCONNECT:header:ServerShutdown:topics=0:subs=0\n"
        )
        with self.assertRaises(vp.harness.LifecycleError):
            vp.verify_sigterm_cleanup_ordering(late_stdout, expected_ws_disconnects=1)

        leaked_subs_stdout = (
            "WS_DISCONNECT:header:ServerShutdown:topics=1:subs=1\n"
            "OUTER_LAYER_TEARDOWN\n"
        )
        with self.assertRaises(vp.harness.LifecycleError):
            vp.verify_sigterm_cleanup_ordering(leaked_subs_stdout, expected_ws_disconnects=1)

        missing_final_disconnect_stdout = (
            "WS_DISCONNECT:header:ClientClosed:topics=0:subs=0\n"
            "OUTER_LAYER_TEARDOWN\n"
        )
        with self.assertRaises(vp.harness.LifecycleError):
            vp.verify_sigterm_cleanup_ordering(
                missing_final_disconnect_stdout, expected_ws_disconnects=2
            )

    def test_recv_text_and_expect_closed_raise_lifecycle_error_on_silent_timeout(self) -> None:
        client_sock, peer_sock = socket.socketpair()
        try:
            client = vp.Rfc6455Client(client_sock)
            with self.assertRaisesRegex(vp.harness.LifecycleError, "timed out"):
                client.recv_text(timeout_s=0.05)
            with self.assertRaisesRegex(vp.harness.LifecycleError, "timed out"):
                client.expect_closed(timeout_s=0.05)
        finally:
            client_sock.close()
            peer_sock.close()

    def test_connect_raises_lifecycle_error_on_silent_handshake_timeout(self) -> None:
        accepted: list[socket.socket] = []
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = int(listener.getsockname()[1])

            def _accept_and_stall() -> None:
                try:
                    conn, _ = listener.accept()
                    accepted.append(conn)
                except OSError:
                    pass

            thread = threading.Thread(target=_accept_and_stall, daemon=True)
            thread.start()
            with self.assertRaisesRegex(vp.harness.LifecycleError, "WS handshake timed out"):
                vp.Rfc6455Client.connect("127.0.0.1", port, "/orders/live", timeout_s=0.05)
            thread.join(timeout=1.0)
        finally:
            for conn in accepted:
                conn.close()
            listener.close()


if __name__ == "__main__":
    unittest.main()
