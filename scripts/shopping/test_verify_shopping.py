#!/usr/bin/env python3
"""Offline unit tests for `scripts/shopping/verify_shopping.py`."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import verify_shopping  # noqa: E402


def _make_fake_repo(tmp_root: Path, *, members: list[str], extra_src: str = "") -> Path:
    members_toml = ", ".join(f'"{m}"' for m in members)
    (tmp_root / "flick.toml").write_text(
        f'schema-version = 1\n[workspace]\nmembers = [{members_toml}]\n',
        encoding="utf-8",
    )
    for sub, dep_block in (
        (
            "examples/shopping/contract",
            'void-submit-contract = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-submit-contract" }\n',
        ),
        (
            "examples/shopping/server",
            'shopping-contract = { path = "../contract" }\n'
            'void-auth = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-auth" }\n'
            'void-auth-jwt = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-auth-jwt" }\n'
            'void-auth-http = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-auth-http" }\n'
            'void-policy = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-policy" }\n'
            'void-security = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-security" }\n',
        ),
    ):
        pkg = tmp_root / sub
        (pkg / "src").mkdir(parents=True)
        (pkg / "test").mkdir(parents=True)
        (pkg / "flick.toml.template").write_text(
            f'schema-version = 1\n[package]\nname = "x"\nversion = "0.1.0"\n[dependencies]\nstd = "0.5.0"\n{dep_block}',
            encoding="utf-8",
        )
    if extra_src:
        (tmp_root / "examples/shopping/server/src/Main.fl").write_text(extra_src, encoding="utf-8")
    return tmp_root


class VerifyShoppingUnitTests(unittest.TestCase):
    def test_preflight_passes_for_isolated_shopping_example(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = _make_fake_repo(Path(raw), members=["packages/void-auth", "examples/conduit/server"])
            verify_shopping.preflight_check_shopping(repo)

    def test_preflight_rejects_shopping_in_root_workspace_members(self) -> None:
        for bad_member in (
            "examples/shopping",
            "examples/shopping/contract",
            "examples/shopping/server",
        ):
            with tempfile.TemporaryDirectory() as raw:
                repo = _make_fake_repo(Path(raw), members=["packages/void-auth", bad_member])
                with self.assertRaises(verify_shopping.ShoppingAcceptanceError):
                    verify_shopping.preflight_check_shopping(repo)

    def test_preflight_rejects_conduit_import_and_local_packages_path(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = _make_fake_repo(
                Path(raw),
                members=["packages/void-auth"],
                extra_src="module Main\nimport Conduit.Server.Session\n",
            )
            with self.assertRaises(verify_shopping.ShoppingAcceptanceError) as ctx:
                verify_shopping.preflight_check_shopping(repo)
            self.assertIn("Conduit", str(ctx.exception))

        with tempfile.TemporaryDirectory() as raw:
            repo = _make_fake_repo(Path(raw), members=["packages/void-auth"])
            (repo / "examples/shopping/server/flick.toml.template").write_text(
                'void-policy = { path = "../../../packages/void-policy" }\n',
                encoding="utf-8",
            )
            with self.assertRaises(verify_shopping.ShoppingAcceptanceError) as ctx:
                verify_shopping.preflight_check_shopping(repo)
            self.assertIn("relative packages path", str(ctx.exception))

    def test_preflight_rejects_committed_rendered_flick_toml(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = _make_fake_repo(Path(raw), members=["packages/void-auth"])
            (repo / "examples/shopping/contract/flick.toml").write_text("schema-version = 1\n", encoding="utf-8")
            with self.assertRaises(verify_shopping.ShoppingAcceptanceError):
                verify_shopping.preflight_check_shopping(repo)

    def test_render_shopping_manifest_validates_all_dependencies(self) -> None:
        template = (
            'schema-version = 1\n'
            '[dependencies]\n'
            'std = "0.5.0"\n'
            'shopping-contract = { path = "../contract" }\n'
            'void-policy = { git = "__VOID_GIT_URL__", tag = "__VOID_GIT_TAG__", subdir = "packages/void-policy" }\n'
        )
        rendered = verify_shopping.render_shopping_manifest(
            template,
            git_url="file:///tmp/void",
            git_tag="v0.1.0-test",
            expected_void_deps=("void-policy",),
            require_local_contract=True,
        )
        self.assertIn('git = "file:///tmp/void"', rendered)
        self.assertIn('tag = "v0.1.0-test"', rendered)

        with self.assertRaises(verify_shopping.ShoppingAcceptanceError):
            verify_shopping.render_shopping_manifest(
                template + 'extra = "__UNKNOWN__"\n',
                git_url="file:///tmp/void",
                git_tag="v0.1.0-test",
                expected_void_deps=("void-policy",),
                require_local_contract=True,
            )

    def test_parse_setup_output_validates_json_and_blocks_secret_leaks(self) -> None:
        secret = "top-secret-jwt-key-123"
        payload = json.dumps(
            {
                "alice": {"id": "1", "handle": "alice", "token": "a.b.c"},
                "bob": {"id": "2", "handle": "bob", "token": "d.e.f"},
                "expiredToken": "x.y.z",
            }
        )
        tokens = verify_shopping.parse_setup_output(payload, "", secrets_to_forbid=(secret,))
        self.assertEqual(tokens.alice_handle, "alice")
        self.assertEqual(tokens.bob_handle, "bob")
        self.assertEqual(tokens.expired_token, "x.y.z")

        with self.assertRaises(verify_shopping.lh.LifecycleError) as ctx:
            verify_shopping.parse_setup_output(payload, f"debug {secret}", secrets_to_forbid=(secret,))
        self.assertNotIn(secret, str(ctx.exception))

    def test_setup_rejects_wrong_ids_and_partial_output_without_printing_tokens(self) -> None:
        alice = {"id": "1", "handle": "alice", "token": "a.b.c"}
        bob = {"id": "2", "handle": "bob", "token": "d.e.f"}
        valid = {"alice": alice, "bob": bob, "expiredToken": "x.y.z"}
        for payload in (
            json.dumps({**valid, "alice": {**alice, "id": "2"}}),
            json.dumps({**valid, "bob": {**bob, "id": "1"}}),
            json.dumps({**valid, "bob": {**bob, "handle": "a.b.c"}}),
            json.dumps({"alice": alice}),
            "partial\n" + json.dumps(valid),
        ):
            with self.assertRaises(verify_shopping.ShoppingAcceptanceError) as ctx:
                verify_shopping.parse_setup_output(payload, "", secrets_to_forbid=())
            self.assertNotIn("a.b.c", str(ctx.exception))

    def test_tamper_jwt_changes_decoded_hs256_signature_only(self) -> None:
        for signature in (bytes(32), b"\xff" * 32):
            encoded = base64.urlsafe_b64encode(signature).decode().rstrip("=")
            tampered = verify_shopping._tamper_jwt(f"header.payload.{encoded}")
            header, payload, changed = tampered.split(".")
            self.assertEqual((header, payload), ("header", "payload"))
            self.assertEqual(len(changed), len(encoded))
            self.assertNotEqual(base64.urlsafe_b64decode(changed + "="), signature)

    def test_cli_rejects_missing_postgres_image_and_bad_grace_ms(self) -> None:
        prev = os.environ.pop("POSTGRES_IMAGE", None)
        try:
            self.assertEqual(verify_shopping.main(["--postgres-image", ""]), 2)
        finally:
            if prev is not None:
                os.environ["POSTGRES_IMAGE"] = prev
        self.assertEqual(
            verify_shopping.main(["--postgres-image", "postgres:17-alpine", "--graceful-shutdown-ms", "0"]),
            2,
        )


if __name__ == "__main__":
    unittest.main()
