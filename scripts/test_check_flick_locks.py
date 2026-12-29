#!/usr/bin/env python3
"""Unit and live-tamper tests for `scripts/check-flick-locks.py`."""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import ModuleType


def _load_checker() -> ModuleType:
    script_path = Path(__file__).resolve().parent / "check-flick-locks.py"
    spec = importlib.util.spec_from_file_location("check_flick_locks", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_flick_locks"] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()
REPO_ROOT = Path(__file__).resolve().parent.parent

_STD_LOCK_BLOCK = """\
[[package]]
name = "std"
version = "0.5.0"
source = "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/std"
checksum = "sha256:84d887e4fd7fe6e97f55ad7275fd8c0914173020233d5c193af45c4df3a51993"
"""

_GO_BACKEND_BLOCK = """\
[[backend]]
id = "flick/go"
version = "0.5.0"
sha256 = "d823a7aafecf617ef9f0c5dd129e7a3c0ee21e79dc3ceb45bed0252cd9598133"
url = "https://github.com/bondiano/flick-lang/releases/download/backend-go-v0.5.0/component.wasm"
"""

_JS_BACKEND_BLOCK = """\
[[backend]]
id = "flick/js"
version = "0.5.0"
sha256 = "69adccd452148a219309973ec4285dc9f8c5722b903ba087dd7b455c6c61cbfb"
url = "https://github.com/bondiano/flick-lang/releases/download/backend-js-v0.5.0/component.wasm"
"""


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_sample_workspace(root: Path) -> None:
    _write_text(
        root / "flick.toml",
        'schema-version = 1\n[workspace]\nmembers = ["packages/core", "examples/api", "examples/app"]\n',
    )
    _write_text(
        root / "packages/core/flick.toml",
        'schema-version = 1\n[package]\nname = "core"\nversion = "0.1.0"\n[dependencies]\nstd = "0.5.0"\n',
    )
    _write_text(
        root / "packages/core/flick.lock",
        f"version = 1\n\n{_STD_LOCK_BLOCK}\n{_GO_BACKEND_BLOCK}\n{_JS_BACKEND_BLOCK}",
    )

    _write_text(
        root / "examples/api/flick.toml",
        'schema-version = 1\n[package]\nname = "api"\nversion = "0.1.0"\n'
        '[dependencies]\nstd = "0.5.0"\ncore = { path = "../../packages/core" }\n',
    )
    _write_text(
        root / "examples/api/flick.lock",
        f"version = 1\n\n{_STD_LOCK_BLOCK}\n{_GO_BACKEND_BLOCK}\n{_JS_BACKEND_BLOCK}",
    )
    _write_text(root / "examples/api/package.json", '{"name":"@test/api","private":true}\n')

    _write_text(
        root / "examples/app/flick.toml",
        'schema-version = 1\n[package]\nname = "app"\nversion = "0.1.0"\n'
        '[build]\ntarget = "js"\n'
        '[dependencies]\nstd = "0.5.0"\napi = { path = "../api" }\n',
    )
    _write_text(
        root / "examples/app/flick.lock",
        f"version = 1\n\n{_STD_LOCK_BLOCK}\n{_JS_BACKEND_BLOCK}",
    )
    _write_text(root / "examples/app/package.json", '{"name":"@test/app","private":true}\n')


class FlickLockCheckerUnitTests(unittest.TestCase):
    def test_load_workspace_members_rejects_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_text(
                root / "flick.toml",
                '[workspace]\nmembers = ["packages/a", "packages/a"]\n',
            )
            with self.assertRaisesRegex(ValueError, "duplicate workspace member"):
                checker.load_workspace_members(root)

    def test_rewrite_manifest_dependency_paths_handles_inline_subtable_and_single_quotes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            member_dir = root / "examples" / "app"
            member_dir.mkdir(parents=True)
            manifest = (
                '[package]\nname = "app"\npath = "keep-me-relative"\n\n'
                "[dependencies]\n"
                'std = "0.5.0"\n'
                'a = { path = "../api" }\n'
                "b = { path = '../../packages/core' }\n\n"
                "[dependencies.c]\n"
                'path = "../other"\n'
            )
            rewritten = checker.rewrite_manifest_dependency_paths(manifest, member_dir)
            parsed = tomllib.loads(rewritten)
            self.assertEqual(parsed["package"]["path"], "keep-me-relative")
            self.assertEqual(
                parsed["dependencies"]["a"]["path"],
                (member_dir / "../api").resolve().as_posix(),
            )
            self.assertEqual(
                parsed["dependencies"]["b"]["path"],
                (member_dir / "../../packages/core").resolve().as_posix(),
            )
            self.assertEqual(
                parsed["dependencies"]["c"]["path"],
                (member_dir / "../other").resolve().as_posix(),
            )

    def test_verify_stages_package_json_members_without_package_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_sample_workspace(root)

            seen_calls: list[tuple[Path, bool, bool, dict[str, object]]] = []

            def fake_runner(project_dir: Path, offline: bool) -> checker.FlickInstallResult:
                has_pkg_json = (project_dir / "package.json").exists()
                parsed_manifest = tomllib.loads(
                    (project_dir / "flick.toml").read_text(encoding="utf-8")
                )
                seen_calls.append((project_dir, offline, has_pkg_json, parsed_manifest))
                return checker.FlickInstallResult(returncode=0, output="")

            verified, errors = checker.verify_workspace_locks(
                root, offline=True, flick_runner=fake_runner
            )
            self.assertEqual(errors, [])
            self.assertEqual(len(verified), 3)
            self.assertEqual(len(seen_calls), 3)

            # core runs directly; api and app run staged without package.json
            core_dir, core_offline, core_has_pkg, _ = seen_calls[0]
            self.assertEqual(core_dir, root / "packages/core")
            self.assertTrue(core_offline)
            self.assertFalse(core_has_pkg)

            for call, expected_orig in zip(
                seen_calls[1:], (root / "examples/api", root / "examples/app"), strict=True
            ):
                staged_dir, offline, has_pkg, parsed_manifest = call
                self.assertNotEqual(staged_dir, expected_orig)
                self.assertTrue(offline)
                self.assertFalse(has_pkg)
                for dep in parsed_manifest["dependencies"].values():
                    if isinstance(dep, dict) and "path" in dep:
                        self.assertTrue(Path(dep["path"]).is_absolute())

    def test_audit_catches_direct_dep_version_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_sample_workspace(root)
            lock_path = root / "examples/api/flick.lock"
            lock_path.write_text(
                lock_path.read_text(encoding="utf-8").replace(
                    'name = "std"\nversion = "0.5.0"',
                    'name = "std"\nversion = "0.5.1"',
                ),
                encoding="utf-8",
            )
            errors = checker.audit_workspace_locks(root, checker.load_workspace_members(root))
            self.assertTrue(any("examples/api" in e and "0.5.1" in e for e in errors), errors)

    def test_audit_catches_extra_backend_for_js_only_member(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_sample_workspace(root)
            lock_path = root / "examples/app/flick.lock"
            lock_path.write_text(
                lock_path.read_text(encoding="utf-8") + "\n" + _GO_BACKEND_BLOCK,
                encoding="utf-8",
            )
            errors = checker.audit_workspace_locks(root, checker.load_workspace_members(root))
            self.assertTrue(any("examples/app" in e and "backends" in e for e in errors), errors)

    def test_audit_catches_cross_member_backend_url_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_sample_workspace(root)
            lock_path = root / "examples/app/flick.lock"
            lock_path.write_text(
                lock_path.read_text(encoding="utf-8").replace("component.wasm", "evil.wasm"),
                encoding="utf-8",
            )
            errors = checker.audit_workspace_locks(root, checker.load_workspace_members(root))
            self.assertTrue(any("diverges from" in e and "flick/js" in e for e in errors), errors)

    def test_audit_catches_missing_lockfile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_sample_workspace(root)
            (root / "examples/api/flick.lock").unlink()
            errors = checker.audit_workspace_locks(root, checker.load_workspace_members(root))
            self.assertEqual(errors, ["examples/api: missing flick.lock"])

    def test_verify_surfaces_flick_install_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_sample_workspace(root)

            def failing_runner(project_dir: Path, offline: bool) -> checker.FlickInstallResult:
                if "examples_api" in project_dir.name:
                    return checker.FlickInstallResult(
                        returncode=1, output="error[FLICK-P034]: checksum mismatch"
                    )
                return checker.FlickInstallResult(returncode=0, output="")

            _, errors = checker.verify_workspace_locks(
                root, offline=True, flick_runner=failing_runner
            )
            self.assertEqual(len(errors), 1)
            self.assertIn("examples/api", errors[0])
            self.assertIn("FLICK-P034", errors[0])


class FlickLockLiveTamperTests(unittest.TestCase):
    """End-to-end tests against real `flick install --locked --offline` on temp copies of api/app."""

    def _copy_single_member_workspace(self, tmp_root: Path, rel_member: str) -> Path:
        orig_dir = REPO_ROOT / rel_member
        dest_dir = tmp_root / rel_member
        dest_dir.mkdir(parents=True, exist_ok=True)
        _write_text(
            tmp_root / "flick.toml",
            f'schema-version = 1\n[workspace]\nmembers = ["{rel_member}"]\n',
        )
        rewritten = checker.rewrite_manifest_dependency_paths(
            (orig_dir / "flick.toml").read_text(encoding="utf-8"),
            orig_dir,
        )
        (dest_dir / "flick.toml").write_text(rewritten, encoding="utf-8")
        shutil.copy2(orig_dir / "flick.lock", dest_dir / "flick.lock")
        shutil.copy2(orig_dir / "package.json", dest_dir / "package.json")
        return dest_dir

    def test_real_conduit_api_passes_clean_and_fails_on_checksum_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            api_dir = self._copy_single_member_workspace(tmp_root, "examples/conduit/api")

            verified, errors = checker.verify_workspace_locks(tmp_root, offline=True)
            self.assertEqual(errors, [])
            self.assertEqual(verified, ["OK examples/conduit/api (staged without package.json)"])
            self.assertFalse((api_dir / "node_modules").exists())

            lock_path = api_dir / "flick.lock"
            lock_text = lock_path.read_text(encoding="utf-8")
            lock_path.write_text(lock_text.replace("a11dc44c", "00000000"), encoding="utf-8")
            _, tamper_errors = checker.verify_workspace_locks(tmp_root, offline=True)
            self.assertTrue(
                any("FLICK-P034" in e and "examples/conduit/api" in e for e in tamper_errors),
                tamper_errors,
            )

    def test_real_conduit_app_passes_clean_and_fails_on_plugin_tamper_and_manifest_drift(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            app_dir = self._copy_single_member_workspace(tmp_root, "examples/conduit/app")

            verified, errors = checker.verify_workspace_locks(tmp_root, offline=True)
            self.assertEqual(errors, [])
            self.assertEqual(verified, ["OK examples/conduit/app (staged without package.json)"])
            self.assertFalse((app_dir / "node_modules").exists())

            # Tamper ui plugin checksum
            lock_path = app_dir / "flick.lock"
            lock_orig = lock_path.read_text(encoding="utf-8")
            lock_path.write_text(lock_orig.replace("24aac9d3", "00000000"), encoding="utf-8")
            _, plugin_errors = checker.verify_workspace_locks(tmp_root, offline=True)
            self.assertTrue(
                any("FLICK-P034" in e and "examples/conduit/app" in e for e in plugin_errors),
                plugin_errors,
            )

            # Restore lock, drift manifest with an unlocked dependency
            lock_path.write_text(lock_orig, encoding="utf-8")
            manifest_path = app_dir / "flick.toml"
            manifest_path.write_text(
                manifest_path.read_text(encoding="utf-8").replace(
                    'ui = "0.5.0"', 'ui = "0.5.0"\nprocess = "0.5.0"'
                ),
                encoding="utf-8",
            )
            _, drift_errors = checker.verify_workspace_locks(tmp_root, offline=True)
            self.assertTrue(
                any("process" in e and "examples/conduit/app" in e for e in drift_errors),
                drift_errors,
            )


if __name__ == "__main__":
    unittest.main()
