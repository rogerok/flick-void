"""Exercise the unmodified Go mailer against a loopback-only TLS origin."""

import base64
import json
import os
import ssl
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
MESSAGE_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
RECEIPT = json.dumps({"id": MESSAGE_ID}).encode()
REJECTION = b'{"statusCode":429,"name":"rate_limit_exceeded","message":"private-error"}'
COMMON = {"from": '"Acme \\"Ops\\"" <Team@example.com>', "subject": "private-subject"}
TEXT = 'private-body\n"hello" \\ 漢'
HTML = "<p>private-html & café</p>"
FULL = {
    **COMMON,
    "to": ['"Jo, Jr." <jo@example.org>', "two@example.org"],
    "cc": ['"Review" <cc@example.org>'],
    "bcc": ["hidden@example.org"],
    "reply_to": '"Help" <help@example.com>',
    "headers": {"X-Note": "private-header"},
    "text": TEXT,
    "html": HTML,
    "attachments": [
        {"filename": "data.bin", "content_type": "application/octet-stream", "content": "+/8AAQ=="},
        {
            "filename": "café.txt",
            "content_type": "text/plain",
            "content": base64.b64encode(b"private-file").decode(),
        },
    ],
}


def check(ok: bool, label: str) -> None:
    if not ok:
        raise AssertionError(label)


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Never echo HTTP data to the test log.


class Origin(QuietHandler):
    def do_POST(self):
        state = self.server
        state.requests.append((self.command, self.path))
        check(self.headers.get_all("Authorization") == ["Bearer re_synthetic_private_key"], "auth")
        check(self.headers.get_all("Content-Type") == ["application/json"], "media type")
        check(self.headers.get_all("Host") == ["api.resend.com"], "host")
        check("X-Note" not in self.headers, "mail header on HTTP envelope")
        payload = self.rfile.read(int(self.headers["Content-Length"]))
        expected = FULL
        if state.scenario in ("text", "html"):
            body = {"text": TEXT} if state.scenario == "text" else {"html": HTML}
            expected = {**COMMON, "to": ["one@example.org"], **body}
        check(json.loads(payload) == expected, "message JSON")
        if state.scenario == "drop":
            return  # Complete request received; close before acknowledging it.
        if state.scenario == "timeout":
            # Barrier: send a partial response, then wait for the client deadline to close it.
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(RECEIPT)))
            self.end_headers()
            self.wfile.write(RECEIPT[:1])
            check(self.rfile.read(1) == b"", "deadline did not close the socket")
            return
        self.send_response(state.status)
        if state.scenario == "redirect":
            self.send_header("Location", "https://api.resend.com/forbidden")
        self.send_header("Content-Type", "text/plain" if state.scenario == "mime" else "application/json")
        self.send_header("Content-Length", str(len(state.body)))
        self.end_headers()
        self.wfile.write(state.body)


class Tunnel(QuietHandler):
    def do_CONNECT(self):
        state = self.server
        state.tunnels.append(self.path)
        check(self.path == "api.resend.com:443", "unexpected CONNECT destination")
        self.send_response_only(200, "Connection established")
        self.end_headers()
        with state.tls.wrap_socket(self.connection, server_side=True) as conn:
            Origin(conn, self.client_address, state)


class Loopback(HTTPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(5)
        return sock, addr

    def handle_error(self, request, client_address):
        self.failed = True

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            self.finished.set()


def exercise(binary, env, server, name, status, body, outcome):
    server.scenario, server.status, server.body = name, status, body
    server.requests, server.tunnels = [], []
    server.failed = False
    server.finished = threading.Event()
    run = subprocess.run(
        [binary], env={**env, "MAIL_HTTP_SCENARIO": name}, capture_output=True, timeout=7, check=False
    )
    if status:
        check(server.finished.wait(6), f"{name}: missing exchange")
    check(not server.failed, f"{name}: TLS or wire assertion failed")
    check(server.tunnels == (["api.resend.com:443"] if status else []), f"{name}: tunnel count")
    check(server.requests == ([("POST", "/emails")] if status else []), f"{name}: request trace")
    check(run.returncode == 0 and not run.stderr, f"{name}: consumer failed or logged diagnostics")
    lines = run.stdout.decode().splitlines()
    check(lines[:1] == ["<redacted>"], f"{name}: key display")
    if outcome == "accepted":
        check(lines[1:] == [f"accepted {MESSAGE_ID}"], f"{name}: wrong receipt")
    else:
        retry = "retryable" if outcome == "TemporaryFailure" else "stop"
        check(len(lines) == 3 and lines[1].startswith(outcome + " ") and lines[2] == retry, f"{name}: outcome")
    for private in ["private", "@example", "data.bin", "+/8AAQ==", "café", "run.ExE"]:
        check(private not in run.stdout.decode(), f"{name}: sensitive output")


def run_cases(binary, env, server):
    for name in ("no-to", "too-many", "blocked", "empty", "oversized"):
        exercise(binary, env, server, name, 0, b"", "PermanentFailure")
    for name in ("text", "html", "multipart"):
        exercise(binary, env, server, name, 200, RECEIPT, "accepted")
    exercise(binary, env, server, "max-response", 200, RECEIPT.ljust(16384), "accepted")
    exercise(binary, env, server, "limited", 429, REJECTION, "TemporaryFailure")
    denial = b'{"statusCode":403,"name":"validation_error","message":"private-error"}'
    exercise(binary, env, server, "denied", 403, denial, "PermanentFailure")
    for name, status, body in [
        ("timeout", 200, b""),
        ("drop", 200, b""),
        ("redirect", 307, RECEIPT),
        ("server-error", 503, REJECTION),
        ("unconfirmed", 429, b'{"message":"private-error"}'),
        ("wrong-status", 429, REJECTION.replace(b"429", b"500")),
        ("wrong-error", 429, REJECTION.replace(b"rate_limit_exceeded", b"application_error")),
        ("conflict", 429, REJECTION[:-1] + b',"id":"private-error"}'),
        ("unexpected-status", 202, RECEIPT),
        ("mime", 200, RECEIPT),
        ("missing", 200, b"{}"),
        ("malformed", 200, RECEIPT + b"!"),
        ("bad-id", 200, b'{"id":"private-error"}'),
        ("duplicate", 200, b'{"id":"private-error",' + RECEIPT[1:]),
        ("ambiguous", 200, RECEIPT[:-1] + b',"error":"private-error"}'),
        ("too-long", 200, RECEIPT.ljust(16385)),
    ]:
        exercise(binary, env, server, name, status, body, "UncertainDelivery")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for args in (
            ["install", "--locked", "--offline"],
            ["fmt", "--check"],
            ["check", "--offline", "--warnings-as-errors"],
            ["build", "--offline", "--warnings-as-errors", "--out-dir", str(root / "dist")],
        ):
            subprocess.run(["flick", *args], cwd=HERE, check=True, timeout=180)
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-nodes", "-days", "1", "-subj", "/CN=api.resend.com", "-addext",
                "subjectAltName=DNS:api.resend.com", "-keyout", key, "-out", cert,
            ],
            check=True, capture_output=True, timeout=10,
        )
        with Loopback(("127.0.0.1", 0), Tunnel) as server:
            server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.tls.load_cert_chain(cert, key)
            # Isolated process: no inherited proxy exceptions, real API keys, or trust roots.
            env = {
                "HTTPS_PROXY": f"http://127.0.0.1:{server.server_port}",
                "SSL_CERT_FILE": str(cert),
                "SSL_CERT_DIR": os.devnull,
            }
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                run_cases(root / "dist" / "flick-main", env, server)
            finally:
                server.shutdown()
                thread.join(timeout=6)
                check(not thread.is_alive(), "loopback teardown")
    print("mail-http: Resend TLS wire, local refusals, delivery outcomes and exact request traces passed")


if __name__ == "__main__":
    main()
