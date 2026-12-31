#!/usr/bin/env python3
"""Verify Void packages install, lock, build, and execute outside the root workspace.

Implements the reproducible external-consumer verification for issue #49:

1. Pre-flight check: confirm the consumer fixture (`tests/external-consumer`) is NOT a
   member of the root `flick.toml` workspace.
2. Export the real versioned package tree (`git archive HEAD -- packages LICENSE`) into a
   temporary local Git repository and tag it locally (`v0.1.0-test`) without touching or
   publishing to the checkout's Git remotes or tags.
3. Instantiate the external consumer fixture in an isolated temporary workspace with a
   completely isolated Flick package store (`FLICK_STORE`), compiler cache
   (`XDG_CACHE_HOME`), home directory (`HOME`), and Go build cache (`GOCACHE`,
   `GOPROXY=off`). The consumer installs policy, HTTP auth, server development packages and protocol adapters
   via the temporary Git URL + tag + `subdir`, resolving transitive `../void-auth` from
   the same Git snapshot.
4. Run 1 (install + lock + build + test + execute):
   - Runs `flick fmt --check`, `flick install`, `flick deps`, `flick build --target go`,
     executes the compiled Go binary, runs `flick run --target vm`, and runs `flick test`
     with `--forbid-only --warnings-as-errors` on both VM and Go.
   - Verifies `flick.lock` revision SHAs, integrity hashes, backend pins, store contents
     (including transitive `packages/void-auth`), behavioral output (owner granted, other
     user denied, missing vs. malformed/invalid/expired credentials distinguished,
     credentials redacted), and zero references to the working checkout or user cache.
   - Snapshots the exact raw bytes of `flick.lock`.
5. Run 2 (offline locked reinstall after deleting Git source and build output):
   - Deletes the temporary local Git source repository, `dist/`, `.flick/`, and compiler
     cache (`XDG_CACHE_HOME`), disabling any toolchain seed (`FLICK_SEED_DIR`), retaining
     only the warmed isolated store and `flick.lock`.
   - Runs `flick install --locked --offline`, rebuilds, tests, and executes on Go and VM.
   - Asserts identical behavioral output and a byte-identical `flick.lock`.
6. Negative controls (missing required artifacts in an isolated offline store):
   - Removes the cached Void tree snapshot from a copy of the isolated store and asserts
     `flick install --locked --offline` fails explicitly (`FLICK-P034` / missing store
     entry) without modifying `flick.lock` or falling back to checkout/user caches.
   - Removes only `packages/void-auth` from another copy of the isolated store and asserts
     `flick check --offline` fails explicitly (proving transitive `../void-auth` resolves
     strictly from the isolated store snapshot).
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

FIXTURE_REL_DIR = Path("tests/external-consumer")
DEFAULT_TAG = "v0.1.0-test"
STD_VERSION = "0.5.0"
GO_BACKEND_ID = "flick/go"
STD_SOURCE_PREFIX = "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/std"
HTTP_SOURCE_PREFIX = "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/http"
STREAM_SOURCE_PREFIX = (
    "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/stream"
)
CLI_SOURCE_PREFIX = "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/cli"
RPC_SOURCE_PREFIX = "git+https://github.com/bondiano/flick-lang?tag=std-v0.5.0&subdir=packages/rpc"
OFFICIAL_PACKAGE_SOURCES: dict[str, str] = {
    "std": STD_SOURCE_PREFIX,
    "http": HTTP_SOURCE_PREFIX,
    "stream": STREAM_SOURCE_PREFIX,
    "cli": CLI_SOURCE_PREFIX,
    "rpc": RPC_SOURCE_PREFIX,
}
CONSUMER_VOID_PACKAGES: tuple[str, ...] = (
    "void-policy", "void-auth-http", "void-cli", "void-dash", "void-dev",
    "void-admin", "void-grpc", "void-mcp",
)
# Path dependencies live inside the tagged tree, not in separate Git lock entries.
TRANSITIVE_VOID_PACKAGES = (
    "void-auth", "void-core", "void-http", "void-obs", "void-obs-http", "void-openapi",
    "void-proto", "void-rest", "void-scenario", "void-security",
)
_REQUIRED_MANIFESTS = tuple(
    Path("packages") / name / "flick.toml"
    for name in (*CONSUMER_VOID_PACKAGES, *TRANSITIVE_VOID_PACKAGES)
)
_SHA256_CHECKSUM_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")

EXPECTED_STDOUT_LINES: tuple[str, ...] = (
    "owner=granted:42",
    "other=denied:NotOwner",
    "missing=missing_credentials",
    "malformed=rejected:Malformed",
    "invalid=rejected:Tampered",
    "expired=rejected:Expired",
    "optional_guest=guest",
    "scoped_missing_parent=missing_parent",
    "redacted=ok",
)

FORBIDDEN_SECRET_OUTPUTS: tuple[str, ...] = (
    "owner-token",
    "other-token",
    "bad-token",
    "expired-token",
)

_PRESERVED_ENV_VARS: tuple[str, ...] = (
    "PATH",
    "GOROOT",
    "FLICK_VM_BIN",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "LANG",
    "LC_ALL",
    "TZ",
)


class VerificationError(RuntimeError):
    """Raised when an external-consumer verification invariant fails."""


@dataclass(frozen=True)
class CommandResult:
    cmd: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def combined_output(self) -> str:
        return "\n".join(part.strip() for part in (self.stderr, self.stdout) if part.strip())


@dataclass(frozen=True)
class LockAudit:
    void_tree_hash: str
    std_tree_hash: str
    http_tree_hash: str
    stream_tree_hash: str
    void_revision: str
    package_names: tuple[str, ...]
    backend_ids: tuple[str, ...]


def ensure_fixture_outside_workspace(
    repo_root: Path,
    fixture_rel: Path = FIXTURE_REL_DIR,
) -> None:
    """Assert that the external consumer fixture is NOT a member of root `flick.toml`."""
    root_manifest = repo_root / "flick.toml"
    if not root_manifest.is_file():
        raise VerificationError(f"missing root workspace manifest: {root_manifest}")

    try:
        parsed = tomllib.loads(root_manifest.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise VerificationError(f"invalid root flick.toml: {exc}") from exc

    workspace = parsed.get("workspace")
    if not isinstance(workspace, dict):
        raise VerificationError(f"missing [workspace] table in {root_manifest}")

    raw_members = workspace.get("members")
    if not isinstance(raw_members, list):
        raise VerificationError(f"missing [workspace].members in {root_manifest}")

    fixture_abs = (repo_root / fixture_rel).resolve()
    for member in raw_members:
        if not isinstance(member, str):
            continue
        member_abs = (repo_root / member).resolve()
        if member_abs == fixture_abs or fixture_abs.is_relative_to(member_abs):
            raise VerificationError(
                f"external consumer fixture `{fixture_rel.as_posix()}` must not belong to "
                f"root [workspace].members (matched `{member}`)"
            )


def _toml_escape_basic(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def render_consumer_manifest(
    template_text: str,
    *,
    git_url: str,
    git_tag: str,
) -> str:
    """Instantiate `flick.toml.template` for a temporary local Git source and tag."""
    if not git_url.strip():
        raise VerificationError("git_url must be non-empty")
    if not git_tag.strip():
        raise VerificationError("git_tag must be non-empty")

    rendered = template_text.replace("{{VOID_GIT_URL}}", _toml_escape_basic(git_url)).replace(
        "{{VOID_GIT_TAG}}", _toml_escape_basic(git_tag)
    )
    leftover = _PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise VerificationError(f"unreplaced placeholders in rendered flick.toml: {leftover}")

    try:
        parsed = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise VerificationError(f"rendered flick.toml is not valid TOML: {exc}") from exc

    deps = parsed.get("dependencies")
    if not isinstance(deps, dict):
        raise VerificationError("rendered flick.toml is missing [dependencies]")

    if "void-auth" in deps:
        raise VerificationError(
            "consumer flick.toml must not declare `void-auth` directly; it must resolve "
            "transitively through `void-auth-http`"
        )

    for pkg_name in CONSUMER_VOID_PACKAGES:
        spec = deps.get(pkg_name)
        expected = {
            "git": git_url,
            "tag": git_tag,
            "subdir": f"packages/{pkg_name}",
        }
        if spec != expected:
            raise VerificationError(
                f"consumer dependency `{pkg_name}` mismatch: expected {expected!r}, got {spec!r}"
            )

    return rendered


def collect_forbidden_origin_paths(
    repo_root: Path,
    base_env: Mapping[str, str],
) -> list[str]:
    """Return normalized working-checkout and user-cache paths forbidden in consumer outputs."""
    candidates: list[Path] = [repo_root.resolve()]

    raw_home = base_env.get("HOME")
    if raw_home:
        home_path = Path(raw_home).expanduser().resolve()
        candidates.extend(
            [
                home_path / ".cache" / "flick",
                home_path / ".local" / "share" / "flick",
                home_path / ".config" / "flick",
                home_path / ".flick",
            ]
        )

    raw_xdg_cache = base_env.get("XDG_CACHE_HOME")
    if raw_xdg_cache:
        candidates.append(Path(raw_xdg_cache).expanduser().resolve() / "flick")

    for var_name in ("FLICK_STORE", "FLICK_STORE_DIR", "FLICK_STD_PATH"):
        raw_val = base_env.get(var_name)
        if raw_val and raw_val.strip():
            candidates.append(Path(raw_val).expanduser().resolve())

    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        for form in (str(candidate), candidate.as_posix()):
            if form and form not in seen:
                seen.add(form)
                result.append(form)
    return result


def build_isolated_env(
    base_env: Mapping[str, str],
    *,
    home_dir: Path,
    tmp_dir: Path,
    xdg_cache_dir: Path,
    xdg_data_dir: Path,
    xdg_config_dir: Path,
    store_dir: Path,
    go_cache_dir: Path,
    go_path_dir: Path,
    go_mod_cache_dir: Path,
    disable_seed: bool,
) -> dict[str, str]:
    """Construct a clean environment isolated from user Flick caches and ambient overrides."""
    env: dict[str, str] = {}
    for key in _PRESERVED_ENV_VARS:
        value = base_env.get(key)
        if value is not None:
            env[key] = value

    for directory in (
        home_dir,
        tmp_dir,
        xdg_cache_dir,
        xdg_data_dir,
        xdg_config_dir,
        store_dir,
        go_cache_dir,
        go_path_dir,
        go_mod_cache_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "HOME": str(home_dir),
            "TMPDIR": str(tmp_dir),
            "XDG_CACHE_HOME": str(xdg_cache_dir),
            "XDG_DATA_HOME": str(xdg_data_dir),
            "XDG_CONFIG_HOME": str(xdg_config_dir),
            "FLICK_STORE": str(store_dir),
            "FLICK_STORE_DIR": str(store_dir),
            "FLICK_CONFIG_DIR": str(xdg_config_dir / "flick"),
            "FLICK_WASMTIME_CACHE_DIR": str(xdg_cache_dir / "wasmtime"),
            "GOCACHE": str(go_cache_dir),
            "GOPATH": str(go_path_dir),
            "GOMODCACHE": str(go_mod_cache_dir),
            "GOPROXY": "off",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )

    if disable_seed:
        env["FLICK_SEED_DIR"] = str(tmp_dir / "disabled-seed")

    return env


def _require_sha256_checksum(raw_checksum: object, context: str) -> str:
    if not isinstance(raw_checksum, str):
        raise VerificationError(f"{context}: missing checksum string")
    match = _SHA256_CHECKSUM_RE.match(raw_checksum)
    if match is None:
        raise VerificationError(
            f"{context}: expected `sha256:<64 hex>` checksum, got {raw_checksum!r}"
        )
    return match.group(1)


def _is_valid_official_source(source: object, expected_prefix: str) -> bool:
    if not isinstance(source, str):
        return False
    if source == expected_prefix:
        return True
    prefix_with_hash = f"{expected_prefix}#"
    if source.startswith(prefix_with_hash):
        rev = source[len(prefix_with_hash) :]
        return _HEX40_RE.match(rev) is not None
    return False


def _verify_official_source(pkg_name: str, source: object, expected_prefix: str) -> None:
    if not isinstance(source, str):
        raise VerificationError(f"{pkg_name}: missing source string (got {source!r})")
    if not _is_valid_official_source(source, expected_prefix):
        raise VerificationError(f"{pkg_name}: unexpected source origin {source!r}")


def verify_lockfile(
    lock_text: str,
    *,
    expected_git_url: str,
    expected_tag: str,
    expected_rev: str,
    store_dir: Path,
) -> LockAudit:
    """Verify revision SHA, integrity hashes, backend pins, and store layout for `flick.lock`."""
    if _HEX40_RE.match(expected_rev) is None:
        raise VerificationError(f"expected_rev must be a 40-char git SHA, got {expected_rev!r}")

    try:
        parsed = tomllib.loads(lock_text)
    except tomllib.TOMLDecodeError as exc:
        raise VerificationError(f"invalid flick.lock TOML: {exc}") from exc

    if parsed.get("version") != 1:
        raise VerificationError(f"flick.lock must declare version = 1, got {parsed.get('version')!r}")

    raw_packages = parsed.get("package")
    if not isinstance(raw_packages, list):
        raise VerificationError("flick.lock is missing [[package]] entries")

    packages_by_name: dict[str, dict[str, object]] = {}
    for entry in raw_packages:
        if not isinstance(entry, dict):
            raise VerificationError("flick.lock [[package]] entry must be a table")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise VerificationError(f"flick.lock [[package]] missing name: {entry!r}")
        if name in packages_by_name:
            raise VerificationError(f"duplicate [[package]] entry `{name}` in flick.lock")
        packages_by_name[name] = entry

    expected_pkg_names = set(OFFICIAL_PACKAGE_SOURCES.keys()) | set(CONSUMER_VOID_PACKAGES)
    if set(packages_by_name) != expected_pkg_names:
        raise VerificationError(
            f"unexpected [[package]] set in flick.lock: expected {sorted(expected_pkg_names)}, "
            f"got {sorted(packages_by_name)}"
        )

    # Verify all official packages, including transitive dependencies, and their store trees.
    official_hashes: dict[str, str] = {}
    for pkg_name, expected_prefix in OFFICIAL_PACKAGE_SOURCES.items():
        entry = packages_by_name[pkg_name]
        if entry.get("version") != STD_VERSION:
            raise VerificationError(
                f"{pkg_name}: expected version {STD_VERSION!r}, got {entry.get('version')!r}"
            )
        _verify_official_source(pkg_name, entry.get("source"), expected_prefix)
        pkg_hash = _require_sha256_checksum(
            entry.get("checksum"), f"flick.lock package `{pkg_name}`"
        )
        pkg_manifest = store_dir / pkg_hash / "packages" / pkg_name / "flick.toml"
        if not pkg_manifest.is_file():
            raise VerificationError(
                f"isolated store missing {pkg_name} manifest for checksum {pkg_hash}: {pkg_manifest}"
            )
        official_hashes[pkg_name] = pkg_hash

    # All direct Void imports must come from the same tagged revision and tree.
    void_hashes: dict[str, str] = {}
    for pkg_name in CONSUMER_VOID_PACKAGES:
        entry = packages_by_name[pkg_name]
        version = entry.get("version")
        if not isinstance(version, str) or not version.strip():
            raise VerificationError(f"flick.lock package `{pkg_name}` missing version")
        expected_source = (
            f"git+{expected_git_url}?tag={expected_tag}&subdir=packages/{pkg_name}#{expected_rev}"
        )
        actual_source = entry.get("source")
        if actual_source != expected_source:
            raise VerificationError(
                f"flick.lock package `{pkg_name}` source mismatch:\n"
                f"  expected: {expected_source}\n"
                f"  actual:   {actual_source!r}"
            )
        void_hashes[pkg_name] = _require_sha256_checksum(
            entry.get("checksum"), f"flick.lock package `{pkg_name}`"
        )

    if len(set(void_hashes.values())) != 1:
        raise VerificationError(f"expected one Void Git snapshot checksum, got {void_hashes!r}")
    void_hash = next(iter(void_hashes.values()))

    void_store_root = store_dir / void_hash
    for rel_manifest in _REQUIRED_MANIFESTS:
        manifest_path = void_store_root / rel_manifest
        if not manifest_path.is_file():
            raise VerificationError(
                f"isolated store snapshot {void_hash} missing `{rel_manifest.as_posix()}`"
            )

    auth_http_manifest = tomllib.loads(
        (void_store_root / "packages/void-auth-http/flick.toml").read_text(encoding="utf-8")
    )
    auth_http_deps = auth_http_manifest.get("dependencies")
    transitive_spec = auth_http_deps.get("void-auth") if isinstance(auth_http_deps, dict) else None
    if not isinstance(transitive_spec, dict) or transitive_spec.get("path") != "../void-auth":
        raise VerificationError(
            "expected `packages/void-auth-http/flick.toml` in isolated store to declare "
            f"`void-auth = {{ path = \"../void-auth\" }}`, got {transitive_spec!r}"
        )

    # Verify [[backend]] pin for Go target.
    raw_backends = parsed.get("backend")
    if not isinstance(raw_backends, list) or not raw_backends:
        raise VerificationError("flick.lock is missing [[backend]] entries")

    backends_by_id: dict[str, dict[str, object]] = {}
    for entry in raw_backends:
        if not isinstance(entry, dict):
            raise VerificationError("flick.lock [[backend]] entry must be a table")
        bid = entry.get("id")
        if not isinstance(bid, str) or not bid.strip():
            raise VerificationError(f"flick.lock [[backend]] missing id: {entry!r}")
        if bid in backends_by_id:
            raise VerificationError(f"duplicate [[backend]] entry `{bid}` in flick.lock")
        backends_by_id[bid] = entry

    if set(backends_by_id) != {GO_BACKEND_ID}:
        raise VerificationError(
            f"unexpected [[backend]] set in flick.lock: expected [{GO_BACKEND_ID!r}], "
            f"got {sorted(backends_by_id)}"
        )

    go_backend = backends_by_id[GO_BACKEND_ID]
    if go_backend.get("version") != STD_VERSION:
        raise VerificationError(
            f"backend `{GO_BACKEND_ID}` expected version {STD_VERSION!r}, "
            f"got {go_backend.get('version')!r}"
        )
    go_sha256 = go_backend.get("sha256")
    if not isinstance(go_sha256, str) or _HEX64_RE.match(go_sha256) is None:
        raise VerificationError(
            f"backend `{GO_BACKEND_ID}` missing valid 64-hex sha256: {go_sha256!r}"
        )
    go_url = go_backend.get("url")
    if not isinstance(go_url, str) or not go_url.startswith("https://"):
        raise VerificationError(
            f"backend `{GO_BACKEND_ID}` url must start with https://, got {go_url!r}"
        )

    return LockAudit(
        void_tree_hash=void_hash,
        std_tree_hash=official_hashes["std"],
        http_tree_hash=official_hashes["http"],
        stream_tree_hash=official_hashes["stream"],
        void_revision=expected_rev,
        package_names=tuple(sorted(packages_by_name)),
        backend_ids=tuple(sorted(backends_by_id)),
    )


def assert_no_forbidden_origins(
    labeled_texts: Mapping[str, str],
    forbidden_paths: Sequence[str],
) -> None:
    """Assert that none of the inspected outputs reference checkout or user-cache paths."""
    for label, text in labeled_texts.items():
        normalized_text = text.replace("\\", "/")
        for forbidden in forbidden_paths:
            normalized_forbidden = forbidden.replace("\\", "/")
            if forbidden in text or normalized_forbidden in normalized_text:
                raise VerificationError(
                    f"forbidden origin path `{forbidden}` leaked into `{label}`"
                )


def assert_expected_behavior(stdout: str, stderr: str, *, label: str) -> None:
    """Assert exact behavioral output and verify no secret tokens appear in stdout/stderr."""
    actual_lines = tuple(line.strip() for line in stdout.splitlines() if line.strip())
    if actual_lines != EXPECTED_STDOUT_LINES:
        raise VerificationError(
            f"{label}: unexpected consumer output\n"
            f"  expected: {EXPECTED_STDOUT_LINES!r}\n"
            f"  actual:   {actual_lines!r}\n"
            f"  stderr:   {stderr.strip()!r}"
        )

    combined = f"{stdout}\n{stderr}"
    for secret in FORBIDDEN_SECRET_OUTPUTS:
        if secret in combined:
            raise VerificationError(f"{label}: secret token `{secret}` leaked into output")


def assert_missing_artifact_failure(
    result: CommandResult,
    *,
    expected_tokens: Sequence[str],
    label: str,
) -> None:
    """Assert that a negative control fails explicitly with an actionable diagnostic."""
    if result.returncode == 0:
        raise VerificationError(
            f"{label}: expected non-zero exit code when required store artifact is missing, "
            f"but command succeeded:\n{result.combined_output}"
        )
    output = result.combined_output
    if not output:
        raise VerificationError(f"{label}: failed with empty diagnostic output")
    if not any(token in output for token in expected_tokens):
        raise VerificationError(
            f"{label}: failure output did not match any expected diagnostic indicator "
            f"{expected_tokens!r}:\n{output}"
        )


def _run_command(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    check: bool = True,
) -> CommandResult:
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env),
        capture_output=True,
        text=True,
        check=False,
    )
    result = CommandResult(
        cmd=tuple(cmd),
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )
    if check and result.returncode != 0:
        raise VerificationError(
            f"command failed (exit {result.returncode}): {' '.join(cmd)}\n"
            f"{result.combined_output}"
        )
    return result


def _extract_tar_safely(archive_bytes: bytes, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
        if hasattr(tarfile, "data_filter"):
            archive.extractall(path=dest_dir, filter="data")
        else:
            resolved_dest = dest_dir.resolve()
            for member in archive.getmembers():
                target = (dest_dir / member.name).resolve()
                if not target.is_relative_to(resolved_dest):
                    raise VerificationError(f"unsafe tar entry path: {member.name}")
            archive.extractall(path=dest_dir)


def create_temp_git_source(
    repo_root: Path,
    dest_dir: Path,
    *,
    tag: str,
    env: Mapping[str, str],
) -> str:
    """Export tracked `packages/` + `LICENSE` from HEAD into a fresh tagged local Git repo."""
    archive_proc = subprocess.run(
        ["git", "-C", str(repo_root), "archive", "--format=tar", "HEAD", "--", "packages", "LICENSE"],
        capture_output=True,
        check=False,
    )
    if archive_proc.returncode != 0:
        stderr_text = archive_proc.stderr.decode("utf-8", errors="replace").strip()
        raise VerificationError(f"git archive HEAD failed: {stderr_text}")

    _extract_tar_safely(archive_proc.stdout, dest_dir)

    for rel in _REQUIRED_MANIFESTS:
        if not (dest_dir / rel).is_file():
            raise VerificationError(f"exported package tree is missing `{rel.as_posix()}`")

    git_env = dict(env)
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "Void External Consumer Test",
            "GIT_AUTHOR_EMAIL": "void-external-consumer@example.invalid",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
            "GIT_COMMITTER_NAME": "Void External Consumer Test",
            "GIT_COMMITTER_EMAIL": "void-external-consumer@example.invalid",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        }
    )

    _run_command(["git", "-C", str(dest_dir), "init", "-q"], env=git_env)
    _run_command(["git", "-C", str(dest_dir), "add", "-A"], env=git_env)
    _run_command(
        ["git", "-C", str(dest_dir), "commit", "-q", "-m", "Void package tree snapshot"],
        env=git_env,
    )
    _run_command(["git", "-C", str(dest_dir), "tag", tag], env=git_env)

    head_rev = _run_command(
        ["git", "-C", str(dest_dir), "rev-parse", "HEAD"], env=git_env
    ).stdout.strip()
    tag_rev = _run_command(
        ["git", "-C", str(dest_dir), "rev-parse", f"{tag}^{{commit}}"], env=git_env
    ).stdout.strip()
    if head_rev != tag_rev or _HEX40_RE.match(head_rev) is None:
        raise VerificationError(
            f"temp Git tag `{tag}` resolved to {tag_rev!r}, expected HEAD {head_rev!r}"
        )
    return head_rev


def _instantiate_consumer_fixture(
    fixture_dir: Path,
    consumer_dir: Path,
    *,
    git_url: str,
    git_tag: str,
) -> None:
    template_path = fixture_dir / "flick.toml.template"
    src_dir = fixture_dir / "src"
    test_dir = fixture_dir / "test"
    for required in (template_path, src_dir, test_dir):
        if not required.exists():
            raise VerificationError(f"missing external consumer fixture path: {required}")

    consumer_dir.mkdir(parents=True, exist_ok=True)
    rendered = render_consumer_manifest(
        template_path.read_text(encoding="utf-8"),
        git_url=git_url,
        git_tag=git_tag,
    )
    (consumer_dir / "flick.toml").write_text(rendered, encoding="utf-8")
    shutil.copytree(src_dir, consumer_dir / "src")
    shutil.copytree(test_dir, consumer_dir / "test")


def _parse_deps_entries(deps_output: str) -> dict[str, list[tuple[str, str]]]:
    entries_by_name: dict[str, list[tuple[str, str]]] = {}
    for raw_line in deps_output.splitlines():
        parts = raw_line.split()
        if len(parts) != 3:
            continue
        pkg_name, version, source = parts
        entries_by_name.setdefault(pkg_name, []).append((version, source))
    return entries_by_name


def _verify_deps_output(
    deps_output: str,
    *,
    expected_git_url: str,
    expected_tag: str,
    expected_rev: str,
) -> None:
    entries_by_name = _parse_deps_entries(deps_output)

    for pkg_name in CONSUMER_VOID_PACKAGES:
        expected_source = (
            f"git+{expected_git_url}?tag={expected_tag}&subdir=packages/{pkg_name}#{expected_rev}"
        )
        entries = entries_by_name.get(pkg_name, [])
        if len(entries) != 1:
            raise VerificationError(
                f"`flick deps` output expected exactly one `{pkg_name}` entry, "
                f"found {len(entries)}:\n{deps_output}"
            )
        version, actual_source = entries[0]
        if not version or actual_source != expected_source:
            raise VerificationError(
                f"`flick deps` output for `{pkg_name}` did not match expected origin "
                f"`{expected_source}` (got version={version!r}, source={actual_source!r}):\n"
                f"{deps_output}"
            )

    for pkg_name, expected_prefix in OFFICIAL_PACKAGE_SOURCES.items():
        entries = entries_by_name.get(pkg_name, [])
        if len(entries) != 1:
            raise VerificationError(
                f"`flick deps` output expected exactly one `{pkg_name}` entry, "
                f"found {len(entries)}:\n{deps_output}"
            )
        version, actual_source = entries[0]
        if version != STD_VERSION or not _is_valid_official_source(actual_source, expected_prefix):
            raise VerificationError(
                f"`flick deps` output for `{pkg_name}` did not match expected "
                f"{STD_VERSION!r} origin `{expected_prefix}` "
                f"(got version={version!r}, source={actual_source!r}):\n{deps_output}"
            )


def _collect_origin_audit_texts(consumer_dir: Path, deps_output: str) -> dict[str, str]:
    texts: dict[str, str] = {
        "flick.toml": (consumer_dir / "flick.toml").read_text(encoding="utf-8"),
        "flick.lock": (consumer_dir / "flick.lock").read_text(encoding="utf-8"),
        "flick deps": deps_output,
    }
    cache_inputs = consumer_dir / ".flick" / "cache-inputs.json"
    if cache_inputs.is_file():
        texts[".flick/cache-inputs.json"] = cache_inputs.read_text(encoding="utf-8")
    return texts


def _build_and_execute_consumer(
    consumer_dir: Path,
    *,
    env: Mapping[str, str],
    offline: bool,
    run_label: str,
) -> None:
    offline_args = ["--offline"] if offline else []

    # Build and execute Go binary (standalone native executable).
    _run_command(
        [
            "flick",
            "build",
            *offline_args,
            "--project",
            str(consumer_dir),
            "--target",
            "go",
            "--warnings-as-errors",
            "--quiet",
        ],
        env=env,
    )
    go_binary = consumer_dir / "dist" / "flick-main"
    if not go_binary.is_file():
        raise VerificationError(f"{run_label}: expected compiled Go binary at {go_binary}")
    go_run = _run_command([str(go_binary)], env=env)
    assert_expected_behavior(go_run.stdout, go_run.stderr, label=f"{run_label} (go binary)")

    # Execute on Flick VM.
    vm_run = _run_command(
        [
            "flick",
            "run",
            *offline_args,
            "--project",
            str(consumer_dir),
            "--target",
            "vm",
            "--warnings-as-errors",
            "--quiet",
        ],
        env=env,
    )
    assert_expected_behavior(vm_run.stdout, vm_run.stderr, label=f"{run_label} (vm)")

    # Run Flick test suite on both VM and Go.
    for target in ("vm", "go"):
        _run_command(
            [
                "flick",
                "test",
                *offline_args,
                "--project",
                str(consumer_dir),
                "--forbid-only",
                "--warnings-as-errors",
                "--target",
                target,
                "--quiet",
            ],
            env=env,
        )


def _clean_consumer_build_artifacts(consumer_dir: Path) -> None:
    for rel in ("dist", ".flick"):
        target = consumer_dir / rel
        if target.exists():
            shutil.rmtree(target)
        if target.exists():
            raise VerificationError(f"failed to remove build output directory: {target}")


def run_external_consumer_check(
    repo_root: Path,
    *,
    tag: str = DEFAULT_TAG,
    base_env: Mapping[str, str] | None = None,
) -> list[str]:
    """Run the full external consumer verification workflow in an isolated temp directory."""
    resolved_root = repo_root.resolve()
    ambient_env = os.environ if base_env is None else base_env
    ensure_fixture_outside_workspace(resolved_root)
    forbidden_paths = collect_forbidden_origin_paths(resolved_root, ambient_env)

    fixture_dir = resolved_root / FIXTURE_REL_DIR
    summary: list[str] = []

    with tempfile.TemporaryDirectory(prefix="void-external-consumer-") as raw_tmp:
        tmp_root = Path(raw_tmp).resolve()
        source_repo = tmp_root / "void-source"
        consumer_dir = tmp_root / "consumer"
        store_dir = tmp_root / "flick-store"
        home_dir = tmp_root / "home"
        tmp_dir = tmp_root / "tmp"
        xdg_data_dir = tmp_root / "xdg-data"
        xdg_config_dir = tmp_root / "xdg-config"
        go_cache_dir = tmp_root / "gocache"
        go_path_dir = tmp_root / "gopath"
        go_mod_cache_dir = tmp_root / "gomodcache"

        run1_env = build_isolated_env(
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

        # 1. Create temporary local Git source from real tracked package tree.
        expected_rev = create_temp_git_source(
            resolved_root, source_repo, tag=tag, env=run1_env
        )
        git_url = source_repo.as_uri()
        summary.append(f"OK temp Git source tagged `{tag}` at {expected_rev[:12]}")

        # 2. Instantiate external consumer project and verify fixture formatting.
        _instantiate_consumer_fixture(
            fixture_dir, consumer_dir, git_url=git_url, git_tag=tag
        )
        _run_command(
            ["flick", "fmt", "--check", "--project", str(consumer_dir), "--quiet"],
            env=run1_env,
        )

        # 3. Run 1: install + lock + audit + build + test + execute (Go & VM).
        _run_command(
            ["flick", "install", "--project", str(consumer_dir), "--quiet"],
            env=run1_env,
        )
        lock_path = consumer_dir / "flick.lock"
        if not lock_path.is_file():
            raise VerificationError(f"Run 1 did not create {lock_path}")
        lock_bytes_run1 = lock_path.read_bytes()
        lock_text_run1 = lock_bytes_run1.decode("utf-8")

        audit = verify_lockfile(
            lock_text_run1,
            expected_git_url=git_url,
            expected_tag=tag,
            expected_rev=expected_rev,
            store_dir=store_dir,
        )
        deps_run1 = _run_command(
            ["flick", "deps", "--project", str(consumer_dir)], env=run1_env
        ).stdout
        _verify_deps_output(
            deps_run1,
            expected_git_url=git_url,
            expected_tag=tag,
            expected_rev=expected_rev,
        )
        _build_and_execute_consumer(
            consumer_dir, env=run1_env, offline=False, run_label="Run 1"
        )
        assert_no_forbidden_origins(
            _collect_origin_audit_texts(consumer_dir, deps_run1),
            forbidden_paths,
        )
        summary.append(
            f"OK Run 1 installed, locked (void tree {audit.void_tree_hash[:12]}), "
            f"built, tested, and ran on Go + VM"
        )

        # 4. Run 2: delete temporary Git source + build output + compiler cache,
        # retain ONLY warmed isolated store & flick.lock, then reinstall offline & locked.
        shutil.rmtree(source_repo)
        if source_repo.exists():
            raise VerificationError(f"failed to delete temporary Git source: {source_repo}")
        _clean_consumer_build_artifacts(consumer_dir)

        run2_env = build_isolated_env(
            ambient_env,
            home_dir=home_dir,
            tmp_dir=tmp_dir,
            xdg_cache_dir=tmp_root / "xdg-cache-run2",
            xdg_data_dir=xdg_data_dir,
            xdg_config_dir=xdg_config_dir,
            store_dir=store_dir,
            go_cache_dir=go_cache_dir,
            go_path_dir=go_path_dir,
            go_mod_cache_dir=go_mod_cache_dir,
            disable_seed=True,
        )
        _run_command(
            [
                "flick",
                "install",
                "--locked",
                "--offline",
                "--project",
                str(consumer_dir),
                "--quiet",
            ],
            env=run2_env,
        )
        deps_run2 = _run_command(
            ["flick", "deps", "--offline", "--project", str(consumer_dir)], env=run2_env
        ).stdout
        _verify_deps_output(
            deps_run2,
            expected_git_url=git_url,
            expected_tag=tag,
            expected_rev=expected_rev,
        )
        _build_and_execute_consumer(
            consumer_dir, env=run2_env, offline=True, run_label="Run 2 (offline locked)"
        )

        lock_bytes_run2 = lock_path.read_bytes()
        if lock_bytes_run2 != lock_bytes_run1:
            raise VerificationError(
                "Run 2 (`flick install --locked --offline`) modified flick.lock; "
                "expected byte-identical lockfile"
            )
        assert_no_forbidden_origins(
            _collect_origin_audit_texts(consumer_dir, deps_run2),
            forbidden_paths,
        )
        summary.append(
            "OK Run 2 offline locked reinstall rebuilt, tested, and ran on Go + VM "
            "with byte-identical flick.lock"
        )

        # 5a. Negative control A: remove cached Void snapshot from isolated offline store.
        broken_void_store = tmp_root / "flick-store-missing-void"
        shutil.copytree(store_dir, broken_void_store)
        shutil.rmtree(broken_void_store / audit.void_tree_hash)
        _clean_consumer_build_artifacts(consumer_dir)
        neg_a_env = build_isolated_env(
            ambient_env,
            home_dir=home_dir,
            tmp_dir=tmp_dir,
            xdg_cache_dir=tmp_root / "xdg-cache-neg-a",
            xdg_data_dir=xdg_data_dir,
            xdg_config_dir=xdg_config_dir,
            store_dir=broken_void_store,
            go_cache_dir=go_cache_dir,
            go_path_dir=go_path_dir,
            go_mod_cache_dir=go_mod_cache_dir,
            disable_seed=True,
        )
        neg_a_result = _run_command(
            [
                "flick",
                "install",
                "--locked",
                "--offline",
                "--project",
                str(consumer_dir),
            ],
            env=neg_a_env,
            check=False,
        )
        assert_missing_artifact_failure(
            neg_a_result,
            expected_tokens=("FLICK-P034", "not in the package store"),
            label="Negative control A (missing Void store snapshot)",
        )
        if lock_path.read_bytes() != lock_bytes_run1:
            raise VerificationError(
                "Negative control A unexpectedly modified flick.lock on failed offline install"
            )
        summary.append("OK Negative control A failed explicitly when Void snapshot was removed")

        # 5b. Negative control B: remove ONLY transitive `packages/void-auth` from isolated store.
        broken_transitive_store = tmp_root / "flick-store-missing-void-auth"
        shutil.copytree(store_dir, broken_transitive_store)
        shutil.rmtree(
            broken_transitive_store / audit.void_tree_hash / "packages" / "void-auth"
        )
        _clean_consumer_build_artifacts(consumer_dir)
        neg_b_env = build_isolated_env(
            ambient_env,
            home_dir=home_dir,
            tmp_dir=tmp_dir,
            xdg_cache_dir=tmp_root / "xdg-cache-neg-b",
            xdg_data_dir=xdg_data_dir,
            xdg_config_dir=xdg_config_dir,
            store_dir=broken_transitive_store,
            go_cache_dir=go_cache_dir,
            go_path_dir=go_path_dir,
            go_mod_cache_dir=go_mod_cache_dir,
            disable_seed=True,
        )
        neg_b_result = _run_command(
            [
                "flick",
                "check",
                "--offline",
                "--project",
                str(consumer_dir),
                "--warnings-as-errors",
            ],
            env=neg_b_env,
            check=False,
        )
        assert_missing_artifact_failure(
            neg_b_result,
            expected_tokens=("void-auth", "FLICK-P"),
            label="Negative control B (missing transitive packages/void-auth in store)",
        )
        summary.append(
            "OK Negative control B failed explicitly when transitive `packages/void-auth` was removed"
        )

    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Install, lock, build, and execute Void packages in an isolated external "
            "consumer project outside the workspace."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path to the flick-void repository root (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--tag",
        default=DEFAULT_TAG,
        help=f"Local Git tag name for the temporary source repo (default: {DEFAULT_TAG}).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress summary lines on success.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = (
        Path(__file__).resolve().parent.parent
        if args.repo_root is None
        else args.repo_root.resolve()
    )
    try:
        summary = run_external_consumer_check(repo_root, tag=args.tag)
    except VerificationError as exc:
        sys.stderr.write(f"FAIL {exc}\n")
        return 1

    if not args.quiet:
        for line in summary:
            print(line)
        print("External consumer verification passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
