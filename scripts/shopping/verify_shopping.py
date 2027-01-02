#!/usr/bin/env python3
"""Standalone external acceptance verifier for `examples/shopping/` (Issue #51).

Verifies end-to-end without adding `examples/shopping/*` to the root workspace:
1. Pre-flight isolation check:
   - Neither `examples/shopping`, `examples/shopping/contract`, nor
     `examples/shopping/server` belongs to root `flick.toml` `[workspace].members`.
   - Zero `Conduit.` imports and zero relative `../../../packages/` (or `../packages/`)
     paths anywhere in `examples/shopping/`.
2. Isolated external installation, multi-target testing, and offline locked reinstall:
   - Exports `git archive HEAD -- packages LICENSE` into a temporary local Git repo
     outside the workspace and tags it locally (`v0.1.0-test`).
   - Instantiates `examples/shopping/{contract,server}` in a temporary directory,
     rendering `flick.toml.template` -> `flick.toml` (`__VOID_GIT_URL__` / `__VOID_GIT_TAG__`),
     with isolated `FLICK_STORE`, `XDG_CACHE_HOME`, `HOME`, `GOCACHE`, `GOPROXY=off`.
   - Runs `flick fmt --check`, `flick install`, `flick check --warnings-as-errors`,
     `shopping-contract` tests on VM/Go/JS, `shopping-server` tests on Go, and
     `flick build --target go --warnings-as-errors`.
   - Deletes temporary Git source, build outputs, and compiler cache, then verifies
     `flick install --locked --offline` + rebuild produces byte-identical `flick.lock`.
3. Disposable PostgreSQL 17 + setup (`flick-setup`) and negative startups (`flick-main`):
   - Migrate an empty database, verify repeated and concurrent seeding of `alice` and
     `bob` and reject conflicting identities without partial writes or token output.
   - Invalid `PORT` (`0`, `99999`, `notaport`), empty/blank `JWT_SECRET`, and occupied
     TCP socket — zero readiness output, zero secret leaks, zero leaked PG sessions.
4. Full HTTP contract (`flick-lifecycle`) with the exact rerun's real HS256 JWTs:
   - Guest `GET` (`200`), guest/invalid/tampered/wrong-scheme/expired `401` (opaque,
     no oracle), blank/whitespace/missing/overlong `422` with structured `name` field
     error, spoofed `author`/`authorId` ignored on `POST` (`201`, session author),
     cross-user `DELETE` `403` leaving row intact, malformed `:id` `400`, owner `DELETE`
     `204` and repeat `404`, plus B adding/deleting own items and `Void.Security.Headers`
     on every response.
5. Restart with persisted data:
   - Gracefully stops server #1 (`SIGTERM` -> exit `143`, closed port, `0` PG sessions),
     starts server #2 against the SAME PostgreSQL container, verifies persisted item is
     still returned by `GET /api/items` and deletable by its owner (`204`).
6. `pg_locks` client-abort cancellation & recovery + deterministic `SIGTERM` drain:
   - Reuses `scripts/lifecycle/harness.py` against `shopping_items` and `/api/items`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

_SCRIPT_DIR = Path(__file__).resolve().parent
_SCRIPTS_ROOT = _SCRIPT_DIR.parent
_CONDUIT_DIR = _SCRIPTS_ROOT / "conduit"
for _path in (_SCRIPTS_ROOT, _CONDUIT_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import run_with_pg  # noqa: E402
from lifecycle import harness as lh  # noqa: E402

SHOPPING_REL_DIR = Path("examples/shopping")
CONTRACT_REL_DIR = SHOPPING_REL_DIR / "contract"
SERVER_REL_DIR = SHOPPING_REL_DIR / "server"
DEFAULT_TAG = "v0.1.0-test"

_LISTEN_PREFIX = "Shopping listens on "
_READINESS_MARKER = "Shopping listens on"
_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")
_FORBIDDEN_CONDUIT_RE = re.compile(r"\bConduit\.")
_FORBIDDEN_LOCAL_PACKAGES_RE = re.compile(r"(?:\.\./)+packages/")
_SKIP_DIRS = frozenset({".flick", ".git", "dist", "node_modules"})

EXPECTED_VOID_CONTRACT_DEPS = ("void-submit-contract",)
EXPECTED_VOID_SERVER_DEPS = (
    "void-auth",
    "void-auth-jwt",
    "void-auth-http",
    "void-policy",
    "void-security",
)


class ShoppingAcceptanceError(lh.LifecycleError):
    """Raised when a shopping external acceptance check fails."""


@dataclass(frozen=True)
class ShoppingConfig:
    repo_root: Path
    postgres_image: str
    tag: str = DEFAULT_TAG
    graceful_shutdown_ms: int = lh.DEFAULT_GRACEFUL_SHUTDOWN_MS
    ready_timeout: float = lh.DEFAULT_READY_TIMEOUT
    probe_timeout: float = lh.DEFAULT_PROBE_TIMEOUT
    ready_interval: float = lh.DEFAULT_READY_INTERVAL
    startup_fail_timeout: float = lh.DEFAULT_STARTUP_FAIL_TIMEOUT
    lock_timeout: float = lh.DEFAULT_LOCK_TIMEOUT
    cancel_timeout: float = lh.DEFAULT_CANCEL_TIMEOUT
    http_timeout: float = lh.DEFAULT_HTTP_TIMEOUT
    shutdown_slack: float = lh.DEFAULT_SHUTDOWN_SLACK
    session_drain_timeout: float = lh.DEFAULT_SESSION_DRAIN_TIMEOUT


@dataclass(frozen=True)
class SetupTokens:
    alice_id: str
    alice_handle: str
    alice_token: str
    bob_id: str
    bob_handle: str
    bob_token: str
    expired_token: str


def _load_external_consumer_module() -> Any:
    script_path = _SCRIPTS_ROOT / "check-external-consumer.py"
    spec = importlib.util.spec_from_file_location("void_check_external_consumer", script_path)
    if spec is None or spec.loader is None:
        raise ShoppingAcceptanceError(f"cannot load {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["void_check_external_consumer"] = module
    spec.loader.exec_module(module)
    return module


def _toml_escape_basic(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def preflight_check_shopping(repo_root: Path) -> None:
    """Enforce standalone isolation invariants before building or running `examples/shopping/`."""
    root_manifest = repo_root / "flick.toml"
    if not root_manifest.is_file():
        raise ShoppingAcceptanceError(f"missing root workspace manifest: {root_manifest}")
    try:
        parsed = tomllib.loads(root_manifest.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ShoppingAcceptanceError(f"invalid root flick.toml: {exc}") from exc

    workspace = parsed.get("workspace")
    if not isinstance(workspace, dict) or not isinstance(workspace.get("members"), list):
        raise ShoppingAcceptanceError(f"missing [workspace].members in {root_manifest}")

    forbidden_targets = [
        (repo_root / rel).resolve()
        for rel in (SHOPPING_REL_DIR, CONTRACT_REL_DIR, SERVER_REL_DIR)
    ]
    for member in workspace["members"]:
        if not isinstance(member, str):
            continue
        member_abs = (repo_root / member).resolve()
        for target in forbidden_targets:
            if (
                member_abs == target
                or target.is_relative_to(member_abs)
                or member_abs.is_relative_to(target)
            ):
                raise ShoppingAcceptanceError(
                    f"`examples/shopping/*` must not belong to root [workspace].members "
                    f"(matched `{member}`)"
                )

    shopping_root = (repo_root / SHOPPING_REL_DIR).resolve()
    if not shopping_root.is_dir():
        raise ShoppingAcceptanceError(f"missing standalone example directory: {shopping_root}")

    for pkg_rel in (CONTRACT_REL_DIR, SERVER_REL_DIR):
        template_path = repo_root / pkg_rel / "flick.toml.template"
        if not template_path.is_file():
            raise ShoppingAcceptanceError(f"missing manifest template: {template_path}")
        if (repo_root / pkg_rel / "flick.toml").exists():
            raise ShoppingAcceptanceError(
                f"rendered flick.toml must not be committed inside `{pkg_rel.as_posix()}`; "
                "use flick.toml.template only"
            )

    for path in sorted(shopping_root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(shopping_root).parts
        if any(part in _SKIP_DIRS for part in rel_parts):
            continue
        if path.suffix not in (".fl", ".template", ".toml"):
            continue
        text = path.read_text(encoding="utf-8")
        rel_str = path.relative_to(repo_root).as_posix()
        if path.suffix == ".fl" and _FORBIDDEN_CONDUIT_RE.search(text):
            raise ShoppingAcceptanceError(
                f"forbidden Conduit import/reference found in `{rel_str}`"
            )
        if _FORBIDDEN_LOCAL_PACKAGES_RE.search(text):
            raise ShoppingAcceptanceError(
                f"forbidden relative packages path found in `{rel_str}`"
            )


def render_shopping_manifest(
    template_text: str,
    *,
    git_url: str,
    git_tag: str,
    expected_void_deps: Sequence[str],
    require_local_contract: bool = False,
) -> str:
    """Render `flick.toml.template` replacing `__VOID_GIT_URL__` and `__VOID_GIT_TAG__`."""
    if not git_url.strip():
        raise ShoppingAcceptanceError("git_url must be non-empty")
    if not git_tag.strip():
        raise ShoppingAcceptanceError("git_tag must be non-empty")

    rendered = template_text.replace("__VOID_GIT_URL__", _toml_escape_basic(git_url)).replace(
        "__VOID_GIT_TAG__", _toml_escape_basic(git_tag)
    )
    leftover = _PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ShoppingAcceptanceError(f"unreplaced placeholders in rendered flick.toml: {leftover}")

    try:
        parsed = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise ShoppingAcceptanceError(f"rendered flick.toml is not valid TOML: {exc}") from exc

    deps = parsed.get("dependencies")
    if not isinstance(deps, dict):
        raise ShoppingAcceptanceError("rendered flick.toml is missing [dependencies]")

    for pkg_name in expected_void_deps:
        spec = deps.get(pkg_name)
        expected = {
            "git": git_url,
            "tag": git_tag,
            "subdir": f"packages/{pkg_name}",
        }
        if spec != expected:
            raise ShoppingAcceptanceError(
                f"dependency `{pkg_name}` mismatch: expected {expected!r}, got {spec!r}"
            )

    if require_local_contract:
        contract_spec = deps.get("shopping-contract")
        if contract_spec != {"path": "../contract"}:
            raise ShoppingAcceptanceError(
                f"expected `shopping-contract = {{ path = \"../contract\" }}`, got {contract_spec!r}"
            )

    return rendered


def _run_cmd(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    timeout_s: float = 180.0,
    secrets_to_redact: Sequence[str] = (),
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ShoppingAcceptanceError(
            f"command timed out after {timeout_s:.1f}s: {' '.join(cmd)}"
        ) from exc
    if proc.returncode != 0:
        combined = f"{proc.stderr}\n{proc.stdout}"
        excerpt = lh.sanitize_output_excerpt(combined, secrets_to_redact, max_chars=800)
        raise ShoppingAcceptanceError(
            f"command failed (rc={proc.returncode}): {' '.join(cmd)} :: {excerpt}"
        )
    return proc


def _instantiate_package(
    src_pkg_dir: Path,
    dest_pkg_dir: Path,
    *,
    git_url: str,
    git_tag: str,
    expected_void_deps: Sequence[str],
    require_local_contract: bool = False,
) -> None:
    template_path = src_pkg_dir / "flick.toml.template"
    dest_pkg_dir.mkdir(parents=True, exist_ok=True)
    rendered = render_shopping_manifest(
        template_path.read_text(encoding="utf-8"),
        git_url=git_url,
        git_tag=git_tag,
        expected_void_deps=expected_void_deps,
        require_local_contract=require_local_contract,
    )
    (dest_pkg_dir / "flick.toml").write_text(rendered, encoding="utf-8")
    pkg_json = src_pkg_dir / "package.json"
    if pkg_json.is_file():
        shutil.copy2(pkg_json, dest_pkg_dir / "package.json")
    shutil.copytree(src_pkg_dir / "src", dest_pkg_dir / "src")
    shutil.copytree(src_pkg_dir / "test", dest_pkg_dir / "test")


def _clean_build_dirs(pkg_dir: Path) -> None:
    for rel in ("dist", ".flick", "node_modules"):
        target = pkg_dir / rel
        if target.exists():
            shutil.rmtree(target)


def parse_setup_output(stdout: str, stderr: str, *, secrets_to_forbid: Sequence[str]) -> SetupTokens:
    """Validate `flick-setup` JSON output and guarantee zero signing-secret leakage."""
    lh.assert_no_secrets_leaked(
        f"{stdout}\n{stderr}", secrets_to_forbid, context="flick-setup"
    )
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        raise ShoppingAcceptanceError("flick-setup expected one JSON document") from None
    if not isinstance(parsed, dict):
        raise ShoppingAcceptanceError(f"flick-setup expected JSON object, got {type(parsed).__name__}")

    alice = parsed.get("alice")
    bob = parsed.get("bob")
    expired = parsed.get("expiredToken")
    if not isinstance(alice, dict) or not isinstance(bob, dict):
        raise ShoppingAcceptanceError("flick-setup missing alice/bob objects")
    for label, entry, expected_id in (("alice", alice, "1"), ("bob", bob, "2")):
        if entry.get("handle") != label or entry.get("id") != expected_id:
            raise ShoppingAcceptanceError(f"flick-setup unexpected {label} identity")
        if not isinstance(entry.get("token"), str) or entry["token"].count(".") != 2:
            raise ShoppingAcceptanceError(f"flick-setup {label} missing valid JWT token")
    if not isinstance(expired, str) or expired.count(".") != 2:
        raise ShoppingAcceptanceError("flick-setup missing valid expiredToken JWT")

    return SetupTokens(
        alice_id=alice["id"],
        alice_handle=alice["handle"],
        alice_token=alice["token"],
        bob_id=bob["id"],
        bob_handle=bob["handle"],
        bob_token=bob["token"],
        expired_token=expired,
    )


def _verify_demo_users(
    setup_bin: Path, pg_inst: lh.PostgresInstance, identity: lh.RunIdentity, config: ShoppingConfig
) -> SetupTokens:
    pg = pg_inst.pg
    app = identity.server_app_name("setup")
    url = lh.build_database_url_with_app_name(
        user=identity.pg_user, password=identity.pg_password, host=pg_inst.host,
        port=pg_inst.port, db=identity.pg_db, application_name=app,
    )

    def setup() -> subprocess.CompletedProcess[str]:
        # Never include subprocess output in diagnostics: even a broken setup may emit tokens.
        try:
            return subprocess.run(
                [str(setup_bin)], env={**os.environ, "DATABASE_URL": url, "JWT_SECRET": identity.jwt_secret},
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise ShoppingAcceptanceError("flick-setup timed out") from None

    def success() -> SetupTokens:
        proc = setup()
        if proc.returncode != 0:
            raise ShoppingAcceptanceError("flick-setup unexpectedly failed")
        return parse_setup_output(proc.stdout, proc.stderr, secrets_to_forbid=identity.secrets)

    def check_rows(expected: list[tuple[int, str]]) -> None:
        # A fresh psql connection observes committed rows, not what the CLI claimed.
        if pg.query_scalar_int(
            "SELECT (jsonb_agg(jsonb_build_array(id, handle) ORDER BY id) = :'rows'::jsonb)::int FROM users",
            variables={"rows": json.dumps(expected)},
        ) != 1:
            raise ShoppingAcceptanceError("unexpected committed users after flick-setup")

    demo = [(1, "alice"), (2, "bob")]
    if pg.query_scalar_int("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") != 0:
        raise ShoppingAcceptanceError("flick-setup requires a fresh database for the first run")
    success()
    check_rows(demo)
    rerun_tokens = success()
    check_rows(demo)

    unrelated = (9, "unrelated")
    for conflict in [(1, "wrong"), (2, "wrong"), (3, "alice"), (3, "bob")]:
        pg.query_scalar_int(
            "\\set QUIET 1\nDELETE FROM users;\n"
            "INSERT INTO users VALUES (:'id', :'handle'), (9, 'unrelated');\nSELECT 1;",
            variables={"id": str(conflict[0]), "handle": conflict[1]},
        )
        proc = setup()
        if proc.returncode == 0:
            raise ShoppingAcceptanceError("flick-setup reported success for conflicting demo users")
        if proc.stdout or proc.stderr != "error: cannot seed demo users\n":
            raise ShoppingAcceptanceError("flick-setup did not emit only the bounded seed error")
        check_rows([conflict, unrelated])

    pg.query_scalar_int("\\set QUIET 1\nDELETE FROM users WHERE id <> 9;\nSELECT 1;")
    # Hold a SHARE lock on users until both initializers have read the absence
    # and are waiting to insert. The harness lock gates release of that transaction.
    with ThreadPoolExecutor(max_workers=3) as pool:
        with pg.hold_table_exclusive_lock(
            table_name="shopping_items", control_app_name=identity.control_app_name
        ):
            barrier = pool.submit(
                pg.query_scalar_int,
                "\\set QUIET 1\nBEGIN; LOCK TABLE users IN SHARE MODE; "
                "SELECT count(*) FROM shopping_items; COMMIT;",
                timeout_s=3 * config.lock_timeout,
            )
            lh.poll_until(
                lambda: pg.count_blocked_table_reads(identity.probe_app_name, table_name="shopping_items") == 1,
                timeout_s=config.lock_timeout, interval_s=config.ready_interval,
                description="setup insert barrier",
            )
            first = pool.submit(success)
            second = pool.submit(success)
            lh.poll_until(
                lambda: pg.count_blocked_table_reads(app, table_name="users") == 2,
                timeout_s=config.lock_timeout, interval_s=config.ready_interval,
                description="both setup processes blocked on users",
            )
        barrier.result()
        first.result()
        second.result()
    check_rows([*demo, unrelated])
    return rerun_tokens


def _validate_items_list_response(resp: lh.HttpResponse) -> list[dict[str, Any]]:
    body = resp.json_object()
    items = body.get("items")
    if not isinstance(items, list):
        raise ShoppingAcceptanceError(f"GET /api/items expected list 'items', got {body!r}")
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ShoppingAcceptanceError(f"GET /api/items item[{idx}] expected object, got {item!r}")
    return items


def _assert_response_safe(
    resp: lh.HttpResponse,
    *,
    expected_status: int,
    forbidden_secrets: Sequence[str],
    context: str,
) -> None:
    if resp.status != expected_status:
        excerpt = lh.sanitize_output_excerpt(resp.text(), forbidden_secrets)
        raise ShoppingAcceptanceError(
            f"{context}: expected HTTP {expected_status}, got {resp.status} (body={excerpt!r})"
        )
    lh.assert_security_headers(resp.headers, context=context)
    lh.assert_no_secrets_leaked(resp.text(), forbidden_secrets, context=context)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def _tamper_jwt(token: str) -> str:
    parts = token.split(".")
    if len(parts) != 3 or not parts[2]:
        raise ShoppingAcceptanceError("cannot tamper malformed JWT")
    # The last base64url character can differ only in unused padding bits.
    header, payload, signature = parts
    first = "B" if signature[0] == "A" else "A"
    return f"{header}.{payload}.{first}{signature[1:]}"


def verify_http_contract(
    *,
    server: lh.ManagedServer,
    tokens: SetupTokens,
    identity: lh.RunIdentity,
    http_timeout: float,
) -> dict[str, str]:
    """Run the full Issue #51 HTTP contract and return persisted item metadata for restart check."""
    secrets_to_forbid = identity.secrets

    # 1. Guest GET /api/items -> 200 empty list (+ security headers).
    resp = lh.http_request(server.host, server.port, "GET", "/api/items", timeout_s=http_timeout)
    _assert_response_safe(
        resp, expected_status=200, forbidden_secrets=secrets_to_forbid, context="guest GET /api/items"
    )
    if _validate_items_list_response(resp) != []:
        raise ShoppingAcceptanceError(f"expected empty initial list, got {resp.text()!r}")

    # 2. All unauthorized requests (guest write, invalid, malformed, tampered, wrong scheme, expired)
    # MUST return the exact same opaque 401 payload (no oracle, SESS08) + security headers.
    tampered_token = _tamper_jwt(tokens.alice_token)
    auth_failure_cases: list[tuple[str, str, str, dict[str, str] | None, dict[str, Any] | None]] = [
        ("guest POST", "POST", "/api/items", None, {"name": "Milk"}),
        ("guest DELETE", "DELETE", "/api/items/1", None, None),
        ("malformed Bearer POST", "POST", "/api/items", {"Authorization": "Bearer not-a-jwt"}, {"name": "Milk"}),
        ("wrong scheme Token POST", "POST", "/api/items", {"Authorization": f"Token {tokens.alice_token}"}, {"name": "Milk"}),
        ("tampered Bearer POST", "POST", "/api/items", _bearer(tampered_token), {"name": "Milk"}),
        ("expired Bearer POST", "POST", "/api/items", _bearer(tokens.expired_token), {"name": "Milk"}),
        ("expired Bearer GET", "GET", "/api/items", _bearer(tokens.expired_token), None),
        ("tampered Bearer DELETE", "DELETE", "/api/items/1", _bearer(tampered_token), None),
    ]
    baseline_401: dict[str, Any] | None = None
    for label, method, path, headers, body in auth_failure_cases:
        r = lh.http_request(
            server.host,
            server.port,
            method,
            path,
            headers=headers,
            json_body=body,
            timeout_s=http_timeout,
        )
        _assert_response_safe(
            r, expected_status=401, forbidden_secrets=secrets_to_forbid, context=label
        )
        parsed_401 = r.json_object()
        if baseline_401 is None:
            baseline_401 = parsed_401
        elif parsed_401 != baseline_401:
            raise ShoppingAcceptanceError(
                f"{label}: 401 body diverged (auth oracle!): expected {baseline_401!r}, got {parsed_401!r}"
            )

    # 3. Blank, whitespace-only, missing, and >200-char item name -> 422 with structured `name` field error.
    for label, payload in (
        ("empty name", {"name": ""}),
        ("whitespace name", {"name": "   \t\n  "}),
        ("missing name", {}),
        ("null name", {"name": None}),
        ("overlong name", {"name": "x" * 201}),
    ):
        r = lh.http_request(
            server.host,
            server.port,
            "POST",
            "/api/items",
            headers=_bearer(tokens.alice_token),
            json_body=payload,
            timeout_s=http_timeout,
        )
        _assert_response_safe(
            r, expected_status=422, forbidden_secrets=secrets_to_forbid, context=f"422 {label}"
        )
        err_body = r.json_object()
        fields = err_body.get("fields")
        if not isinstance(err_body.get("error"), str) or not err_body["error"]:
            raise ShoppingAcceptanceError(f"422 {label}: missing error summary in {err_body!r}")
        if not isinstance(fields, dict) or not isinstance(fields.get("name"), list) or not fields["name"]:
            raise ShoppingAcceptanceError(
                f"422 {label}: expected non-empty fields.name list in {err_body!r}"
            )

    # 4. User A POST with spoofed author/authorId -> 201 with trimmed name & session author `alice`.
    create_a = lh.http_request(
        server.host,
        server.port,
        "POST",
        "/api/items",
        headers=_bearer(tokens.alice_token),
        json_body={"name": "  Oat Milk  ", "author": "bob", "authorId": "2"},
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        create_a, expected_status=201, forbidden_secrets=secrets_to_forbid, context="Alice POST item"
    )
    item_a = create_a.json_object().get("item")
    if not isinstance(item_a, dict):
        raise ShoppingAcceptanceError(f"Alice POST missing 'item' object: {create_a.text()!r}")
    if item_a.get("name") != "Oat Milk" or item_a.get("author") != "alice":
        raise ShoppingAcceptanceError(f"Alice POST unexpected item payload: {item_a!r}")
    if not isinstance(item_a.get("id"), str) or not item_a["id"].isdigit():
        raise ShoppingAcceptanceError(f"Alice POST missing numeric string id: {item_a!r}")
    if not isinstance(item_a.get("createdAt"), str) or not item_a["createdAt"].strip():
        raise ShoppingAcceptanceError(f"Alice POST missing createdAt: {item_a!r}")
    item_a_id = item_a["id"]

    # 5. Guest and User B GET /api/items -> 200 showing Alice's item.
    for viewer_label, headers in (("guest", None), ("bob", _bearer(tokens.bob_token))):
        r = lh.http_request(
            server.host, server.port, "GET", "/api/items", headers=headers, timeout_s=http_timeout
        )
        _assert_response_safe(
            r, expected_status=200, forbidden_secrets=secrets_to_forbid, context=f"{viewer_label} GET"
        )
        items = _validate_items_list_response(r)
        if len(items) != 1 or items[0].get("id") != item_a_id or items[0].get("author") != "alice":
            raise ShoppingAcceptanceError(f"{viewer_label} GET expected Alice's item, got {items!r}")

    # 6. User B DELETE Alice's item -> 403, item remains present.
    del_b_on_a = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{item_a_id}",
        headers=_bearer(tokens.bob_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_b_on_a, expected_status=403, forbidden_secrets=secrets_to_forbid, context="Bob DELETE Alice item"
    )
    still_there = _validate_items_list_response(
        lh.http_request(server.host, server.port, "GET", "/api/items", timeout_s=http_timeout)
    )
    if [i.get("id") for i in still_there] != [item_a_id]:
        raise ShoppingAcceptanceError(f"403 DELETE altered item list: {still_there!r}")

    # 7. Malformed :id on DELETE -> 400; missing valid :id -> 404.
    for bad_id in ("abc", "0", "-5", "9223372036854775808"):
        r = lh.http_request(
            server.host,
            server.port,
            "DELETE",
            f"/api/items/{bad_id}",
            headers=_bearer(tokens.alice_token),
            timeout_s=http_timeout,
        )
        _assert_response_safe(
            r, expected_status=400, forbidden_secrets=secrets_to_forbid, context=f"DELETE bad id {bad_id}"
        )
    missing_del = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        "/api/items/999999",
        headers=_bearer(tokens.alice_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        missing_del, expected_status=404, forbidden_secrets=secrets_to_forbid, context="DELETE missing id"
    )

    # 8. User A DELETE own item -> 204; repeat DELETE -> 404.
    del_a = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{item_a_id}",
        headers=_bearer(tokens.alice_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_a, expected_status=204, forbidden_secrets=secrets_to_forbid, context="Alice DELETE own item"
    )
    if del_a.body:
        raise ShoppingAcceptanceError(f"204 DELETE should have empty body, got {del_a.body!r}")
    del_a_repeat = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{item_a_id}",
        headers=_bearer(tokens.alice_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_a_repeat, expected_status=404, forbidden_secrets=secrets_to_forbid, context="Alice repeat DELETE"
    )

    # 9. User B POST own items -> 201, Alice DELETE B's item -> 403 (row stays),
    # User B DELETE B1 -> 204, repeat -> 404; keep B2 persisted for restart test!
    create_b1 = lh.http_request(
        server.host,
        server.port,
        "POST",
        "/api/items",
        headers=_bearer(tokens.bob_token),
        json_body={"name": "Sourdough Bread"},
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        create_b1, expected_status=201, forbidden_secrets=secrets_to_forbid, context="Bob POST B1"
    )
    b1_item = create_b1.json_object()["item"]
    if b1_item.get("author") != "bob" or b1_item.get("name") != "Sourdough Bread":
        raise ShoppingAcceptanceError(f"Bob POST B1 unexpected payload: {b1_item!r}")
    b1_id = b1_item["id"]

    del_a_on_b1 = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{b1_id}",
        headers=_bearer(tokens.alice_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_a_on_b1, expected_status=403, forbidden_secrets=secrets_to_forbid, context="Alice DELETE Bob item"
    )

    create_b2 = lh.http_request(
        server.host,
        server.port,
        "POST",
        "/api/items",
        headers=_bearer(tokens.bob_token),
        json_body={"name": "Coffee Beans"},
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        create_b2, expected_status=201, forbidden_secrets=secrets_to_forbid, context="Bob POST B2"
    )
    b2_item = create_b2.json_object()["item"]
    if b2_item.get("author") != "bob" or b2_item.get("name") != "Coffee Beans":
        raise ShoppingAcceptanceError(f"Bob POST B2 unexpected payload: {b2_item!r}")
    b2_id = b2_item["id"]

    del_b1 = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{b1_id}",
        headers=_bearer(tokens.bob_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_b1, expected_status=204, forbidden_secrets=secrets_to_forbid, context="Bob DELETE B1"
    )
    del_b1_repeat = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{b1_id}",
        headers=_bearer(tokens.bob_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_b1_repeat, expected_status=404, forbidden_secrets=secrets_to_forbid, context="Bob repeat DELETE B1"
    )

    after_b = _validate_items_list_response(
        lh.http_request(server.host, server.port, "GET", "/api/items", timeout_s=http_timeout)
    )
    if [i.get("id") for i in after_b] != [b2_id]:
        raise ShoppingAcceptanceError(f"expected only Bob's B2 item remaining, got {after_b!r}")

    return {"id": b2_id, "name": "Coffee Beans", "author": "bob"}


def verify_persisted_after_restart(
    *,
    server: lh.ManagedServer,
    persisted_item: Mapping[str, str],
    tokens: SetupTokens,
    identity: lh.RunIdentity,
    http_timeout: float,
) -> None:
    """Verify persisted data survived server restart and remains owner-protected."""
    secrets_to_forbid = identity.secrets
    list_resp = lh.http_request(
        server.host, server.port, "GET", "/api/items", timeout_s=http_timeout
    )
    _assert_response_safe(
        list_resp,
        expected_status=200,
        forbidden_secrets=secrets_to_forbid,
        context="post-restart GET /api/items",
    )
    items = _validate_items_list_response(list_resp)
    if (
        len(items) != 1
        or items[0].get("id") != persisted_item["id"]
        or items[0].get("name") != persisted_item["name"]
        or items[0].get("author") != persisted_item["author"]
    ):
        raise ShoppingAcceptanceError(
            f"post-restart persisted item mismatch: expected {persisted_item!r}, got {items!r}"
        )

    # Alice still cannot delete Bob's persisted item.
    deny_resp = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{persisted_item['id']}",
        headers=_bearer(tokens.alice_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        deny_resp,
        expected_status=403,
        forbidden_secrets=secrets_to_forbid,
        context="post-restart Alice DELETE Bob item",
    )

    # Bob deletes persisted item cleanly.
    del_resp = lh.http_request(
        server.host,
        server.port,
        "DELETE",
        f"/api/items/{persisted_item['id']}",
        headers=_bearer(tokens.bob_token),
        timeout_s=http_timeout,
    )
    _assert_response_safe(
        del_resp,
        expected_status=204,
        forbidden_secrets=secrets_to_forbid,
        context="post-restart Bob DELETE persisted item",
    )

    empty_resp = lh.http_request(
        server.host, server.port, "GET", "/api/items", timeout_s=http_timeout
    )
    _assert_response_safe(
        empty_resp,
        expected_status=200,
        forbidden_secrets=secrets_to_forbid,
        context="post-restart empty GET /api/items",
    )
    if _validate_items_list_response(empty_resp) != []:
        raise ShoppingAcceptanceError(
            f"expected empty list after deleting persisted item, got {empty_resp.text()!r}"
        )


def run_shopping_acceptance(
    config: ShoppingConfig,
    *,
    base_env: Mapping[str, str] | None = None,
    stderr: TextIO = sys.stderr,
) -> list[str]:
    """Execute the full standalone shopping external acceptance suite."""
    lh.validate_graceful_shutdown_ms(config.graceful_shutdown_ms)
    resolved_root = config.repo_root.resolve()
    ambient_env = os.environ if base_env is None else base_env
    preflight_check_shopping(resolved_root)

    ext = _load_external_consumer_module()
    forbidden_paths = ext.collect_forbidden_origin_paths(resolved_root, ambient_env)
    identity = lh.generate_run_identity(
        container_mode="acceptance",
        container_prefix="void-shopping",
        app_prefix="void-shopping",
    )
    tracked_procs: list[tuple[subprocess.Popen[Any], bool]] = []
    summary: list[str] = ["OK pre-flight isolation (outside workspace, zero Conduit/local-package refs)"]

    on_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint: Any = None
    prev_sigterm: Any = None

    def _handle_signal(signum: int, _frame: Any) -> None:
        raise lh.SignalTermination(signum)

    if on_main_thread:
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        with tempfile.TemporaryDirectory(prefix="void-shopping-acceptance-") as raw_tmp:
            tmp_root = Path(raw_tmp).resolve()
            source_repo = tmp_root / "void-source"
            shopping_dir = tmp_root / "shopping"
            contract_dir = shopping_dir / "contract"
            server_dir = shopping_dir / "server"
            store_dir = tmp_root / "flick-store"
            home_dir = tmp_root / "home"
            tmp_dir = tmp_root / "tmp"
            xdg_data_dir = tmp_root / "xdg-data"
            xdg_config_dir = tmp_root / "xdg-config"
            go_cache_dir = tmp_root / "gocache"
            go_path_dir = tmp_root / "gopath"
            go_mod_cache_dir = tmp_root / "gomodcache"
            pnpm_store_dir = tmp_root / "pnpm-store"
            pnpm_cache_dir = tmp_root / "pnpm-cache"
            pnpm_store_dir.mkdir(parents=True, exist_ok=True)
            pnpm_cache_dir.mkdir(parents=True, exist_ok=True)

            run1_env = ext.build_isolated_env(
                ambient_env,
                home_dir=home_dir,
                tmp_dir=tmp_dir,
                xdg_cache_dir=tmp_root / "xdg-cache-run1",
                xdg_data_dir=xdg_data_dir,
                xdg_config_dir=xdg_config_dir,
                store_dir=store_dir,
                go_cache_dir=go_cache_dir,
                go_path_dir=go_path_dir,
                go_mod_cache_dir=go_mod_cache_dir,
                disable_seed=False,
            )
            # Run 1 builds a PostgreSQL Go server (`pgx/v5`) into an isolated empty GOMODCACHE,
            # so allow Go module fetch in Run 1, then enforce `GOPROXY=off` in offline Run 2.
            if "GOPROXY" in ambient_env:
                run1_env["GOPROXY"] = ambient_env["GOPROXY"]
            else:
                run1_env.pop("GOPROXY", None)
            run1_env["pnpm_config_store_dir"] = str(pnpm_store_dir)
            run1_env["pnpm_config_cache_dir"] = str(pnpm_cache_dir)
            run1_env["pnpm_config_manage_package_manager_versions"] = "false"

            expected_rev = ext.create_temp_git_source(
                resolved_root, source_repo, tag=config.tag, env=run1_env
            )
            git_url = source_repo.as_uri()
            summary.append(f"OK temp Git source tagged `{config.tag}` at {expected_rev[:12]}")

            _instantiate_package(
                resolved_root / CONTRACT_REL_DIR,
                contract_dir,
                git_url=git_url,
                git_tag=config.tag,
                expected_void_deps=EXPECTED_VOID_CONTRACT_DEPS,
            )
            _instantiate_package(
                resolved_root / SERVER_REL_DIR,
                server_dir,
                git_url=git_url,
                git_tag=config.tag,
                expected_void_deps=EXPECTED_VOID_SERVER_DEPS,
                require_local_contract=True,
            )

            # Format, install, check, multi-target test, and Go build.
            for pkg_dir in (contract_dir, server_dir):
                _run_cmd(["flick", "fmt", "--check", "--project", str(pkg_dir), "--quiet"], env=run1_env)
                _run_cmd(["flick", "install", "--project", str(pkg_dir), "--quiet"], env=run1_env)
                _run_cmd(
                    ["flick", "check", "--project", str(pkg_dir), "--warnings-as-errors", "--quiet"],
                    env=run1_env,
                )

            for target in ("vm", "go", "js"):
                _run_cmd(
                    [
                        "flick",
                        "test",
                        "--project",
                        str(contract_dir),
                        "--forbid-only",
                        "--warnings-as-errors",
                        "--target",
                        target,
                        "--quiet",
                    ],
                    env=run1_env,
                )

            _run_cmd(
                [
                    "flick",
                    "test",
                    "--project",
                    str(server_dir),
                    "--forbid-only",
                    "--warnings-as-errors",
                    "--target",
                    "go",
                    "--quiet",
                ],
                env=run1_env,
            )
            _run_cmd(
                [
                    "flick",
                    "build",
                    "--project",
                    str(server_dir),
                    "--target",
                    "go",
                    "--warnings-as-errors",
                    "--quiet",
                ],
                env=run1_env,
            )

            contract_lock_run1 = (contract_dir / "flick.lock").read_bytes()
            server_lock_run1 = (server_dir / "flick.lock").read_bytes()
            ext.assert_no_forbidden_origins(
                {
                    "contract/flick.toml": (contract_dir / "flick.toml").read_text(encoding="utf-8"),
                    "contract/flick.lock": contract_lock_run1.decode("utf-8"),
                    "server/flick.toml": (server_dir / "flick.toml").read_text(encoding="utf-8"),
                    "server/flick.lock": server_lock_run1.decode("utf-8"),
                },
                forbidden_paths,
            )
            summary.append(
                "OK Run 1 installed, formatted, checked, tested (contract VM/Go/JS + server Go), and built"
            )

            # Offline locked reinstall after deleting temporary Git source, build outputs,
            # and Flick/Wasmtime compiler cache (retaining only the isolated Flick, Go, and pnpm package stores).
            shutil.rmtree(source_repo)
            _clean_build_dirs(contract_dir)
            _clean_build_dirs(server_dir)
            xdg_cache_run2 = tmp_root / "xdg-cache-run2"
            xdg_cache_run2.mkdir(parents=True, exist_ok=True)
            pnpm_meta_run1 = tmp_root / "xdg-cache-run1" / "pnpm"
            if pnpm_meta_run1.is_dir():
                shutil.copytree(pnpm_meta_run1, xdg_cache_run2 / "pnpm")
            shutil.rmtree(tmp_root / "xdg-cache-run1")

            run2_env = ext.build_isolated_env(
                ambient_env,
                home_dir=home_dir,
                tmp_dir=tmp_dir,
                xdg_cache_dir=xdg_cache_run2,
                xdg_data_dir=xdg_data_dir,
                xdg_config_dir=xdg_config_dir,
                store_dir=store_dir,
                go_cache_dir=go_cache_dir,
                go_path_dir=go_path_dir,
                go_mod_cache_dir=go_mod_cache_dir,
                disable_seed=True,
            )
            run2_env["pnpm_config_store_dir"] = str(pnpm_store_dir)
            run2_env["pnpm_config_cache_dir"] = str(pnpm_cache_dir)
            run2_env["pnpm_config_manage_package_manager_versions"] = "false"
            for pkg_dir in (contract_dir, server_dir):
                _run_cmd(
                    [
                        "flick",
                        "install",
                        "--locked",
                        "--offline",
                        "--project",
                        str(pkg_dir),
                        "--quiet",
                    ],
                    env=run2_env,
                )
            _run_cmd(
                [
                    "flick",
                    "build",
                    "--offline",
                    "--project",
                    str(server_dir),
                    "--target",
                    "go",
                    "--warnings-as-errors",
                    "--quiet",
                ],
                env=run2_env,
            )
            if (contract_dir / "flick.lock").read_bytes() != contract_lock_run1:
                raise ShoppingAcceptanceError(
                    "offline locked reinstall modified shopping-contract flick.lock"
                )
            if (server_dir / "flick.lock").read_bytes() != server_lock_run1:
                raise ShoppingAcceptanceError(
                    "offline locked reinstall modified shopping-server flick.lock"
                )
            summary.append("OK Run 2 offline locked reinstall produced byte-identical flick.lock files")

            main_bin = server_dir / "dist" / "flick-main"
            lifecycle_bin = server_dir / "dist" / "flick-lifecycle"
            setup_bin = server_dir / "dist" / "flick-setup"
            for binary in (main_bin, lifecycle_bin, setup_bin):
                if not binary.is_file():
                    raise ShoppingAcceptanceError(f"missing built Go binary: {binary}")

            # Disposable PostgreSQL 17 container + negative startups + HTTP + restart + pg_locks + SIGTERM.
            with lh.disposable_postgres(
                postgres_image=config.postgres_image,
                identity=identity,
                ready_timeout=config.ready_timeout,
                probe_timeout=config.probe_timeout,
                ready_interval=config.ready_interval,
                phase="shopping:postgres",
            ) as pg_inst:
                # The occupied-socket startup migrates before it tries to bind.
                tokens = _verify_demo_users(setup_bin, pg_inst, identity, config)
                summary.append("OK flick-setup clean, rerun, conflicts, concurrent seeds, committed rows and JWTs")

                lh.verify_negative_startups(
                    main_bin=str(main_bin),
                    identity=identity,
                    pg_host=pg_inst.host,
                    pg_port=pg_inst.port,
                    pg=pg_inst.pg,
                    readiness_marker=_READINESS_MARKER,
                    startup_fail_timeout=config.startup_fail_timeout,
                    probe_timeout=config.probe_timeout,
                    session_drain_timeout=config.session_drain_timeout,
                )
                summary.append("OK negative startups rejected (bad PORT, empty/blank JWT_SECRET, occupied socket)")

                # Instance 1: full HTTP contract.
                server1 = lh.spawn_lifecycle_server(
                    lifecycle_bin=str(lifecycle_bin),
                    identity=identity,
                    app_suffix="run1",
                    pg_host=pg_inst.host,
                    pg_port=pg_inst.port,
                    listen_prefix=_LISTEN_PREFIX,
                    graceful_shutdown_ms=config.graceful_shutdown_ms,
                    ready_timeout=config.ready_timeout,
                    tracked_procs=tracked_procs,
                )
                lh.wait_server_http_ready(
                    server=server1,
                    path="/api/items",
                    phase="shopping:http-run1",
                    ready_timeout=config.ready_timeout,
                    probe_timeout=config.probe_timeout,
                    ready_interval=config.ready_interval,
                )
                persisted_item = verify_http_contract(
                    server=server1,
                    tokens=tokens,
                    identity=identity,
                    http_timeout=config.http_timeout,
                )
                summary.append("OK HTTP contract (200/201/204/400/401/403/404/422, security headers, owner permit)")

                # Gracefully stop instance 1, start instance 2 against SAME PostgreSQL container.
                lh.stop_server_gracefully(
                    server=server1,
                    pg=pg_inst.pg,
                    identity=identity,
                    graceful_shutdown_ms=config.graceful_shutdown_ms,
                    shutdown_slack=config.shutdown_slack,
                    session_drain_timeout=config.session_drain_timeout,
                    probe_timeout=config.probe_timeout,
                )
                server2 = lh.spawn_lifecycle_server(
                    lifecycle_bin=str(lifecycle_bin),
                    identity=identity,
                    app_suffix="run2",
                    pg_host=pg_inst.host,
                    pg_port=pg_inst.port,
                    listen_prefix=_LISTEN_PREFIX,
                    graceful_shutdown_ms=config.graceful_shutdown_ms,
                    ready_timeout=config.ready_timeout,
                    tracked_procs=tracked_procs,
                )
                lh.wait_server_http_ready(
                    server=server2,
                    path="/api/items",
                    phase="shopping:http-run2",
                    ready_timeout=config.ready_timeout,
                    probe_timeout=config.probe_timeout,
                    ready_interval=config.ready_interval,
                )
                verify_persisted_after_restart(
                    server=server2,
                    persisted_item=persisted_item,
                    tokens=tokens,
                    identity=identity,
                    http_timeout=config.http_timeout,
                )
                summary.append("OK restart with persisted data verified across clean SIGTERM stop and second server")

                # pg_locks cancellation & recovery + deterministic SIGTERM drain.
                lh.verify_pg_cancellation_and_recovery(
                    server=server2,
                    pg=pg_inst.pg,
                    identity=identity,
                    table_name="shopping_items",
                    probe_path="/api/items",
                    validate_response=_validate_items_list_response,
                    lock_timeout=config.lock_timeout,
                    cancel_timeout=config.cancel_timeout,
                    probe_timeout=config.probe_timeout,
                    http_timeout=config.http_timeout,
                )
                summary.append("OK pg_locks client-abort cancellation and recovery on shopping_items")

                lh.verify_graceful_shutdown(
                    server=server2,
                    pg=pg_inst.pg,
                    identity=identity,
                    table_name="shopping_items",
                    probe_path="/api/items",
                    validate_response=_validate_items_list_response,
                    graceful_shutdown_ms=config.graceful_shutdown_ms,
                    lock_timeout=config.lock_timeout,
                    probe_timeout=config.probe_timeout,
                    http_timeout=config.http_timeout,
                    shutdown_slack=config.shutdown_slack,
                    session_drain_timeout=config.session_drain_timeout,
                )
                summary.append("OK deterministic SIGTERM graceful drain (exit 143, closed port, 0 PG sessions)")

            lh.assert_no_leaked_containers([pg_inst.container_id], [pg_inst.container_name])

        return summary
    except lh.SignalTermination as exc:
        print(f"shopping acceptance interrupted by signal {exc.signum}", file=stderr)
        raise
    finally:
        if on_main_thread:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if tracked_procs:
                run_with_pg._stop_process_list(tracked_procs)
        finally:
            if on_main_thread:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run standalone external acceptance verification for examples/shopping/.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent.parent,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--postgres-image",
        default=None,
        help="PostgreSQL Docker image reference (defaults to POSTGRES_IMAGE env var).",
    )
    parser.add_argument(
        "--tag",
        default=DEFAULT_TAG,
        help=f"Temporary local Git tag for exported Void packages (default: {DEFAULT_TAG}).",
    )
    parser.add_argument(
        "--graceful-shutdown-ms",
        type=int,
        default=lh.DEFAULT_GRACEFUL_SHUTDOWN_MS,
        help=f"Graceful shutdown timeout in ms (default: {lh.DEFAULT_GRACEFUL_SHUTDOWN_MS}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    postgres_image = args.postgres_image or os.environ.get("POSTGRES_IMAGE", "")
    if not postgres_image.strip():
        print(
            "shopping acceptance configuration error: --postgres-image or POSTGRES_IMAGE is required",
            file=sys.stderr,
        )
        return 2

    try:
        lh.validate_graceful_shutdown_ms(args.graceful_shutdown_ms)
        cfg = ShoppingConfig(
            repo_root=args.repo_root,
            postgres_image=postgres_image,
            tag=args.tag,
            graceful_shutdown_ms=args.graceful_shutdown_ms,
        )
    except ValueError as exc:
        print(f"shopping acceptance configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        summary = run_shopping_acceptance(cfg)
    except lh.SignalTermination as exc:
        return 128 + exc.signum
    except lh.LifecycleError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    for line in summary:
        print(line)
    print("PASS: standalone shopping list external acceptance verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
