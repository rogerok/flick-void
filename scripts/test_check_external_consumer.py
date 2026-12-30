#!/usr/bin/env python3
"""Offline unit tests for `scripts/check-external-consumer.py`."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock


def _load_runner() -> ModuleType:
    script_path = Path(__file__).resolve().parent / "check-external-consumer.py"
    spec = importlib.util.spec_from_file_location("check_external_consumer", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_external_consumer"] = module
    spec.loader.exec_module(module)
    return module


runner = _load_runner()
REPO_ROOT = Path(__file__).resolve().parent.parent

_SAMPLE_REV = "a" * 40
_SAMPLE_VOID_HASH = "1" * 64
_SAMPLE_STD_HASH = "2" * 64
_SAMPLE_HTTP_HASH = "4" * 64
_SAMPLE_STREAM_HASH = "5" * 64
_SAMPLE_CLI_HASH = "6" * 64
_SAMPLE_RPC_HASH = "7" * 64
_EXTRA_OFFICIAL = {"cli": _SAMPLE_CLI_HASH, "rpc": _SAMPLE_RPC_HASH}
_DEVTOOLS = ("void-cli", "void-dash", "void-dev")
_SAMPLE_GO_SHA256 = "3" * 64
_SAMPLE_GIT_URL = "file:///tmp/void-external-test/void-source"
_SAMPLE_TAG = "v0.1.0-test"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_valid_store(store_dir: Path) -> None:
    for name, checksum in _EXTRA_OFFICIAL.items():
        _write_text(
            store_dir / checksum / f"packages/{name}/flick.toml",
            f'[package]\nname = "{name}"\nversion = "0.5.0"\n',
        )
    for name in _DEVTOOLS:
        _write_text(
            store_dir / _SAMPLE_VOID_HASH / f"packages/{name}/flick.toml",
            f'[package]\nname = "{name}"\nversion = "0.1.0"\n',
        )
    _write_text(
        store_dir / _SAMPLE_STD_HASH / "packages/std/flick.toml",
        '[package]\nname = "std"\nversion = "0.5.0"\n',
    )
    _write_text(
        store_dir / _SAMPLE_HTTP_HASH / "packages/http/flick.toml",
        '[package]\nname = "http"\nversion = "0.5.0"\n',
    )
    _write_text(
        store_dir / _SAMPLE_STREAM_HASH / "packages/stream/flick.toml",
        '[package]\nname = "stream"\nversion = "0.5.0"\n',
    )
    for manifest in runner.REQUIRED_MANIFESTS:
        _write_text(
            store_dir / _SAMPLE_VOID_HASH / manifest,
            (REPO_ROOT / manifest).read_text(encoding="utf-8"),
        )


def _sample_lock(
    *,
    std_source: str = runner.STD_SOURCE_PREFIX,
    http_source: str = runner.HTTP_SOURCE_PREFIX,
    stream_source: str = runner.STREAM_SOURCE_PREFIX,
    void_policy_rev: str = _SAMPLE_REV,
    void_auth_http_rev: str = _SAMPLE_REV,
    void_policy_hash: str = _SAMPLE_VOID_HASH,
    void_auth_http_hash: str = _SAMPLE_VOID_HASH,
    backend_id: str = "flick/go",
) -> str:
    extra_packages = "".join(
        f'[[package]]\nname = "{name}"\nversion = "0.5.0"\n'
        f'source = "{runner.OFFICIAL_PACKAGE_SOURCES[name]}"\nchecksum = "sha256:{checksum}"\n'
        for name, checksum in _EXTRA_OFFICIAL.items()
    ) + "".join(
        f'[[package]]\nname = "{name}"\nversion = "0.1.0"\n'
        f'source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/{name}#{_SAMPLE_REV}"\n'
        f'checksum = "sha256:{_SAMPLE_VOID_HASH}"\n'
        for name in _DEVTOOLS
    )
    return f"""\
# Written by `flick install`; do not edit it by hand.
version = 1
{extra_packages}
[[package]]
name = "http"
version = "0.5.0"
source = "{http_source}"
checksum = "sha256:{_SAMPLE_HTTP_HASH}"

[[package]]
name = "std"
version = "0.5.0"
source = "{std_source}"
checksum = "sha256:{_SAMPLE_STD_HASH}"

[[package]]
name = "stream"
version = "0.5.0"
source = "{stream_source}"
checksum = "sha256:{_SAMPLE_STREAM_HASH}"

[[package]]
name = "void-auth-http"
version = "0.1.0"
source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-auth-http#{void_auth_http_rev}"
checksum = "sha256:{void_auth_http_hash}"

[[package]]
name = "void-policy"
version = "0.1.0"
source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-policy#{void_policy_rev}"
checksum = "sha256:{void_policy_hash}"

[[package]]
name = "void-admin"
version = "0.1.0"
source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-admin#{_SAMPLE_REV}"
checksum = "sha256:{_SAMPLE_VOID_HASH}"

[[package]]
name = "void-grpc"
version = "0.1.0"
source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-grpc#{_SAMPLE_REV}"
checksum = "sha256:{_SAMPLE_VOID_HASH}"

[[package]]
name = "void-mcp"
version = "0.1.0"
source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-mcp#{_SAMPLE_REV}"
checksum = "sha256:{_SAMPLE_VOID_HASH}"

[[backend]]
id = "{backend_id}"
version = "0.5.0"
sha256 = "{_SAMPLE_GO_SHA256}"
url = "https://github.com/bondiano/flick-lang/releases/download/backend-go-v0.5.0/component.wasm"
"""


class ExternalConsumerUnitTests(unittest.TestCase):
    def test_real_fixture_is_outside_root_workspace(self) -> None:
        runner.ensure_fixture_outside_workspace(REPO_ROOT)

    def test_rejects_fixture_listed_in_workspace_members(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            _write_text(
                root / "flick.toml",
                'schema-version = 1\n[workspace]\nmembers = ["packages/void-policy", "tests/external-consumer"]\n',
            )
            with self.assertRaises(runner.VerificationError):
                runner.ensure_fixture_outside_workspace(root)

    def test_render_consumer_manifest_from_real_template(self) -> None:
        template_text = (
            REPO_ROOT / "tests/external-consumer/flick.toml.template"
        ).read_text(encoding="utf-8")
        rendered = runner.render_consumer_manifest(
            template_text,
            git_url=_SAMPLE_GIT_URL,
            git_tag=_SAMPLE_TAG,
        )
        self.assertIn(_SAMPLE_GIT_URL, rendered)
        self.assertIn(_SAMPLE_TAG, rendered)
        self.assertNotIn("{{", rendered)

    def test_render_consumer_manifest_rejects_direct_void_auth_dep(self) -> None:
        bad_template = (
            '[dependencies]\nstd = "0.5.0"\n'
            'void-policy = { git = "{{VOID_GIT_URL}}", tag = "{{VOID_GIT_TAG}}", subdir = "packages/void-policy" }\n'
            'void-auth-http = { git = "{{VOID_GIT_URL}}", tag = "{{VOID_GIT_TAG}}", subdir = "packages/void-auth-http" }\n'
            'void-auth = { git = "{{VOID_GIT_URL}}", tag = "{{VOID_GIT_TAG}}", subdir = "packages/void-auth" }\n'
        )
        with self.assertRaises(runner.VerificationError):
            runner.render_consumer_manifest(
                bad_template, git_url=_SAMPLE_GIT_URL, git_tag=_SAMPLE_TAG
            )

    def test_build_isolated_env_drops_ambient_flick_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            base = Path(raw_tmp)
            ambient = {
                "PATH": "/usr/bin:/bin",
                "HOME": "/home/real-user",
                "FLICK_STORE": "/home/real-user/.cache/flick/pkg",
                "FLICK_STORE_DIR": "/home/real-user/.cache/flick/pkg",
                "FLICK_STD_PATH": "/tmp/leaked-std",
                "FLICK_BACKENDS_PATH": "/tmp/leaked-backends",
                "FLICK_SEED_DIR": "/home/real-user/.local/share/flick/seed",
                "XDG_CACHE_HOME": "/home/real-user/.cache",
                "GOPROXY": "https://proxy.golang.org",
            }
            env_online = runner.build_isolated_env(
                ambient,
                home_dir=base / "home",
                tmp_dir=base / "tmp",
                xdg_cache_dir=base / "xdg-cache",
                xdg_data_dir=base / "xdg-data",
                xdg_config_dir=base / "xdg-config",
                store_dir=base / "store",
                go_cache_dir=base / "gocache",
                go_path_dir=base / "gopath",
                go_mod_cache_dir=base / "gomodcache",
                disable_seed=False,
            )
            self.assertEqual(env_online["FLICK_STORE"], str(base / "store"))
            self.assertEqual(env_online["FLICK_STORE_DIR"], str(base / "store"))
            self.assertEqual(env_online["HOME"], str(base / "home"))
            self.assertEqual(env_online["XDG_CACHE_HOME"], str(base / "xdg-cache"))
            self.assertEqual(env_online["XDG_DATA_HOME"], str(base / "xdg-data"))
            self.assertEqual(env_online["XDG_CONFIG_HOME"], str(base / "xdg-config"))
            self.assertEqual(env_online["FLICK_CONFIG_DIR"], str(base / "xdg-config" / "flick"))
            self.assertEqual(
                env_online["FLICK_WASMTIME_CACHE_DIR"], str(base / "xdg-cache" / "wasmtime")
            )
            self.assertEqual(env_online["GOPROXY"], "off")
            self.assertNotIn("FLICK_STD_PATH", env_online)
            self.assertNotIn("FLICK_BACKENDS_PATH", env_online)
            self.assertNotIn("FLICK_SEED_DIR", env_online)

            env_offline = runner.build_isolated_env(
                ambient,
                home_dir=base / "home",
                tmp_dir=base / "tmp",
                xdg_cache_dir=base / "xdg-cache",
                xdg_data_dir=base / "xdg-data",
                xdg_config_dir=base / "xdg-config",
                store_dir=base / "store",
                go_cache_dir=base / "gocache",
                go_path_dir=base / "gopath",
                go_mod_cache_dir=base / "gomodcache",
                disable_seed=True,
            )
            self.assertEqual(env_offline["FLICK_SEED_DIR"], str(base / "tmp" / "disabled-seed"))

    def test_verify_lockfile_accepts_seed_and_git_cloned_std_sources(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            store_dir = Path(raw_tmp) / "store"
            _make_valid_store(store_dir)

            # Seed-sourced std/http/stream (without #commit)
            audit_seed = runner.verify_lockfile(
                _sample_lock(std_source=runner.STD_SOURCE_PREFIX),
                expected_git_url=_SAMPLE_GIT_URL,
                expected_tag=_SAMPLE_TAG,
                expected_rev=_SAMPLE_REV,
                store_dir=store_dir,
            )
            self.assertEqual(audit_seed.void_tree_hash, _SAMPLE_VOID_HASH)
            self.assertEqual(audit_seed.std_tree_hash, _SAMPLE_STD_HASH)
            self.assertEqual(audit_seed.http_tree_hash, _SAMPLE_HTTP_HASH)
            self.assertEqual(audit_seed.stream_tree_hash, _SAMPLE_STREAM_HASH)

            # GitHub-cloned std/http/stream (with 40-char #commit)
            audit_git = runner.verify_lockfile(
                _sample_lock(
                    std_source=f"{runner.STD_SOURCE_PREFIX}#{'b' * 40}",
                    http_source=f"{runner.HTTP_SOURCE_PREFIX}#{'c' * 40}",
                    stream_source=f"{runner.STREAM_SOURCE_PREFIX}#{'d' * 40}",
                ),
                expected_git_url=_SAMPLE_GIT_URL,
                expected_tag=_SAMPLE_TAG,
                expected_rev=_SAMPLE_REV,
                store_dir=store_dir,
            )
            self.assertEqual(audit_git.void_revision, _SAMPLE_REV)

            # Unexpected http/stream source origin must fail verification.
            with self.assertRaises(runner.VerificationError):
                runner.verify_lockfile(
                    _sample_lock(http_source="git+https://example.invalid/http"),
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                    store_dir=store_dir,
                )
            with self.assertRaises(runner.VerificationError):
                runner.verify_lockfile(
                    _sample_lock(stream_source="git+https://example.invalid/stream"),
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                    store_dir=store_dir,
                )

    def test_protocol_packages_require_one_snapshot_and_transitive_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            store_dir = Path(raw_tmp) / "store"
            _make_valid_store(store_dir)

            def verify(lock: str) -> None:
                runner.verify_lockfile(
                    lock,
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                    store_dir=store_dir,
                )

            lock = _sample_lock()
            for package in ("void-admin", "void-grpc", "void-mcp"):
                source = f"subdir=packages/{package}#{_SAMPLE_REV}"
                with self.subTest(package=package, corruption="revision"):
                    with self.assertRaisesRegex(runner.VerificationError, "source mismatch"):
                        verify(lock.replace(source, f"subdir=packages/{package}#{'f' * 40}"))
                with self.subTest(package=package, corruption="checksum"):
                    entry = f'{source}"\nchecksum = "sha256:'
                    with self.assertRaisesRegex(runner.VerificationError, "share one Git snapshot"):
                        verify(lock.replace(entry + _SAMPLE_VOID_HASH, entry + "f" * 64))

            for dep in ("core", "http", "openapi", "proto", "rest", "security"):
                with self.subTest(missing=dep):
                    manifest = store_dir / _SAMPLE_VOID_HASH / f"packages/void-{dep}/flick.toml"
                    removed = manifest.rename(manifest.with_suffix(".missing"))
                    try:
                        with self.assertRaisesRegex(runner.VerificationError, f"void-{dep}/flick.toml"):
                            verify(lock)
                    finally:
                        removed.rename(manifest)

    def test_verify_lockfile_rejects_mismatched_revision_and_missing_transitive_void_auth(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            store_dir = Path(raw_tmp) / "store"
            _make_valid_store(store_dir)

            with self.assertRaises(runner.VerificationError):
                runner.verify_lockfile(
                    _sample_lock(void_policy_rev="f" * 40),
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                    store_dir=store_dir,
                )

            # Removing transitive packages/void-auth/flick.toml must fail lock/store audit.
            (store_dir / _SAMPLE_VOID_HASH / "packages/void-auth/flick.toml").unlink()
            with self.assertRaises(runner.VerificationError):
                runner.verify_lockfile(
                    _sample_lock(),
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                    store_dir=store_dir,
                )

    def test_assert_no_forbidden_origins_detects_checkout_and_user_cache_leaks(self) -> None:
        forbidden = runner.collect_forbidden_origin_paths(
            Path("/workspace/flick-void"),
            {
                "HOME": "/home/alice",
                "FLICK_STORE": "/home/alice/.cache/flick/pkg",
            },
        )
        runner.assert_no_forbidden_origins(
            {"flick.lock": f'source = "git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}"'},
            forbidden,
        )
        with self.assertRaises(runner.VerificationError):
            runner.assert_no_forbidden_origins(
                {"flick.lock": 'path = "/workspace/flick-void/packages/void-policy"'},
                forbidden,
            )
        with self.assertRaises(runner.VerificationError):
            runner.assert_no_forbidden_origins(
                {"flick deps": "/home/alice/.cache/flick/pkg/abcd"},
                forbidden,
            )

    def test_assert_expected_behavior_checks_lines_and_redaction(self) -> None:
        good_stdout = "\n".join(runner.EXPECTED_STDOUT_LINES) + "\n"
        runner.assert_expected_behavior(good_stdout, "", label="ok")

        with self.assertRaises(runner.VerificationError):
            runner.assert_expected_behavior("owner=denied:NotOwner\n", "", label="wrong")

        with self.assertRaises(runner.VerificationError):
            runner.assert_expected_behavior(
                good_stdout,
                "debug: leaked owner-token in stderr",
                label="leaked",
            )

    def test_assert_missing_artifact_failure_checks_exit_code_and_diagnostic(self) -> None:
        # Zero exit code must fail even when diagnostic text contains an expected token.
        ok_with_token = runner.CommandResult(
            cmd=("flick", "install"),
            returncode=0,
            stdout="FLICK-P034 not in the package store",
            stderr="",
        )
        with self.assertRaises(runner.VerificationError):
            runner.assert_missing_artifact_failure(
                ok_with_token,
                expected_tokens=("FLICK-P034",),
                label="unexpected-zero-exit",
            )

        # Non-zero exit code with empty diagnostic output must fail.
        empty_fail = runner.CommandResult(
            cmd=("flick", "install", "--locked", "--offline"),
            returncode=1,
            stdout="",
            stderr="",
        )
        with self.assertRaises(runner.VerificationError):
            runner.assert_missing_artifact_failure(
                empty_fail,
                expected_tokens=("FLICK-P034",),
                label="empty-diagnostic",
            )

        # Non-zero exit code with an unrelated diagnostic must fail token matching.
        unrelated_fail = runner.CommandResult(
            cmd=("flick", "install", "--locked", "--offline"),
            returncode=1,
            stdout="",
            stderr="error[FLICK-S001]: unrelated syntax error",
        )
        with self.assertRaises(runner.VerificationError):
            runner.assert_missing_artifact_failure(
                unrelated_fail,
                expected_tokens=("FLICK-P034", "not in the package store"),
                label="wrong-diagnostic",
            )

        expected_fail = runner.CommandResult(
            cmd=("flick", "install", "--locked", "--offline"),
            returncode=1,
            stdout="",
            stderr="error[FLICK-P034]: `void-auth-http` is not in the package store, and `--offline` fetches nothing",
        )
        runner.assert_missing_artifact_failure(
            expected_fail,
            expected_tokens=("FLICK-P034", "not in the package store"),
            label="expected-fail",
        )

    def test_verify_lockfile_derives_official_packages_from_official_package_sources(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            store_dir = Path(raw_tmp) / "store"
            _make_valid_store(store_dir)

            audit = runner.verify_lockfile(
                _sample_lock(),
                expected_git_url=_SAMPLE_GIT_URL,
                expected_tag=_SAMPLE_TAG,
                expected_rev=_SAMPLE_REV,
                store_dir=store_dir,
            )
            self.assertEqual(
                set(audit.package_names),
                set(runner.OFFICIAL_PACKAGE_SOURCES.keys())
                | set(runner.CONSUMER_VOID_PACKAGES),
            )

            # Adding an entry to OFFICIAL_PACKAGE_SOURCES must automatically be required
            # by verify_lockfile (proving no duplicated hardcoded official package set).
            with (
                mock.patch.dict(
                    runner.OFFICIAL_PACKAGE_SOURCES,
                    {
                        "sql": "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/sql"
                    },
                ),
                self.assertRaises(runner.VerificationError) as ctx,
            ):
                runner.verify_lockfile(
                    _sample_lock(),
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                    store_dir=store_dir,
                )
            self.assertIn("sql", str(ctx.exception))

    def test_verify_deps_output_accepts_genuine_entries_and_rejects_prefix_false_positives(
        self,
    ) -> None:
        def make_deps_output(
            *,
            http_line: str = f"  http 0.5.0  {runner.HTTP_SOURCE_PREFIX}",
            std_line: str = f"  std 0.5.0  {runner.STD_SOURCE_PREFIX}",
            stream_line: str = f"  stream 0.5.0  {runner.STREAM_SOURCE_PREFIX}",
            void_auth_http_line: str = (
                f"  void-auth-http 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}"
                f"&subdir=packages/void-auth-http#{_SAMPLE_REV}"
            ),
            void_policy_line: str = (
                f"  void-policy 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}"
                f"&subdir=packages/void-policy#{_SAMPLE_REV}"
            ),
            extra_lines: tuple[str, ...] = (),
        ) -> str:
            lines = [
                "Flick libraries (flick.lock):",
                http_line,
                std_line,
                stream_line,
                void_auth_http_line,
                void_policy_line,
                *(f"  {n} 0.5.0  {runner.OFFICIAL_PACKAGE_SOURCES[n]}" for n in _EXTRA_OFFICIAL),
                *(
                    f"  {n} 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}"
                    f"&subdir=packages/{n}#{_SAMPLE_REV}"
                    for n in _DEVTOOLS
                ),
                f"  void-admin 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-admin#{_SAMPLE_REV}",
                f"  void-grpc 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-grpc#{_SAMPLE_REV}",
                f"  void-mcp 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}&subdir=packages/void-mcp#{_SAMPLE_REV}",
                *extra_lines,
            ]
            return "\n".join(lines) + "\n"

        # Genuine seed-sourced output passes.
        runner._verify_deps_output(
            make_deps_output(),
            expected_git_url=_SAMPLE_GIT_URL,
            expected_tag=_SAMPLE_TAG,
            expected_rev=_SAMPLE_REV,
        )

        # Genuine git-cloned official packages with 40-char commit SHA pass.
        runner._verify_deps_output(
            make_deps_output(
                http_line=f"  http 0.5.0  {runner.HTTP_SOURCE_PREFIX}#{'b' * 40}",
                std_line=f"  std 0.5.0  {runner.STD_SOURCE_PREFIX}#{'c' * 40}",
                stream_line=f"  stream 0.5.0  {runner.STREAM_SOURCE_PREFIX}#{'d' * 40}",
            ),
            expected_git_url=_SAMPLE_GIT_URL,
            expected_tag=_SAMPLE_TAG,
            expected_rev=_SAMPLE_REV,
        )

        # Prefix-sharing package names / subdirs must NOT mask missing official or Void packages.
        prefix_false_positives = [
            make_deps_output(
                http_line=f"  http-extra 0.5.0  {runner.HTTP_SOURCE_PREFIX}-extra",
            ),
            make_deps_output(
                std_line=f"  std-compat 0.5.0  {runner.STD_SOURCE_PREFIX}-compat",
            ),
            make_deps_output(
                stream_line=f"  stream-v2 0.5.0  {runner.STREAM_SOURCE_PREFIX}-v2",
            ),
            make_deps_output(
                http_line=f"  http 0.5.0  {runner.HTTP_SOURCE_PREFIX}-extra",
            ),
            make_deps_output(
                http_line=f"  http 0.5.0  {runner.HTTP_SOURCE_PREFIX}#not-a-sha",
            ),
            make_deps_output(
                http_line=f"  http 0.4.9  {runner.HTTP_SOURCE_PREFIX}",
            ),
            make_deps_output(
                void_auth_http_line=(
                    f"  void-auth-http-extra 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}"
                    f"&subdir=packages/void-auth-http#{_SAMPLE_REV}"
                ),
            ),
            make_deps_output(
                void_policy_line=(
                    f"  void-policy 0.1.0  git+{_SAMPLE_GIT_URL}?tag={_SAMPLE_TAG}"
                    f"&subdir=packages/void-policy#{_SAMPLE_REV}extra"
                ),
            ),
            make_deps_output(
                extra_lines=(f"  http 0.5.0  {runner.HTTP_SOURCE_PREFIX}",),
            ),
        ]
        for package in ("void-admin", "void-grpc", "void-mcp"):
            subdir = f"subdir=packages/{package}"
            prefix_false_positives.append(make_deps_output().replace(subdir, subdir + "-extra"))
        for bad_output in prefix_false_positives:
            with self.assertRaises(runner.VerificationError):
                runner._verify_deps_output(
                    bad_output,
                    expected_git_url=_SAMPLE_GIT_URL,
                    expected_tag=_SAMPLE_TAG,
                    expected_rev=_SAMPLE_REV,
                )


if __name__ == "__main__":
    unittest.main()
