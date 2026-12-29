#!/usr/bin/env python3
"""Verify every workspace member's `flick.lock` against its `flick.toml` and the Flick store.

Reads `[workspace].members` from the root `flick.toml` and verifies every member in two layers:

1. Deterministic structural & cross-member lockfile audit:
   - Every workspace member has a valid `flick.toml` and version-1 `flick.lock`.
   - Every direct versioned dependency in `flick.toml` is pinned with the exact version in
     `flick.lock`, and every local `path` dependency resolves to an existing Flick package.
   - `[[backend]]` entries match each member's `[build].target` (`js` -> `flick/js`,
     `go` -> `flick/go`, omitted -> `flick/go` + `flick/js`).
   - Across all workspace members, shared `[[package]]`, `[[plugin]]`, and `[[backend]]`
     entries agree identically on versions, sources/components/URLs, and checksums/hashes.

2. Native `flick install --locked`:
   - Runs `flick install --locked --quiet [--offline] --project <dir>` directly for members
     without `package.json`.
   - For members with `package.json` (such as `examples/conduit/api` and
     `examples/conduit/app`), stages an isolated temporary copy containing only the
     path-rewritten `flick.toml` and verbatim `flick.lock` (without `package.json`) so
     `flick install --locked` populates/verifies their Flick packages, plugins, and backends
     without invoking `pnpm` (JS dependencies are owned by root `pnpm install --frozen-lockfile`).
"""

from __future__ import annotations

import argparse
import copy
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_DEPENDENCY_SECTIONS = frozenset({"dependencies", "dev-dependencies", "build-dependencies"})
_SECTION_HEADER_RE = re.compile(r"^\[([^\]]+)\]\s*(?:#.*)?$")
_DEP_PATH_RE = re.compile(
    r"""(\bpath\s*=\s*)(?:"([^"\r\n]+)"|'([^'\r\n]+)')"""
)


@dataclass(frozen=True)
class FlickInstallResult:
    returncode: int
    output: str


FlickRunner = Callable[[Path, bool], FlickInstallResult]


def load_workspace_members(repo_root: Path) -> list[str]:
    """Return ordered `[workspace].members` from the root `flick.toml`."""
    root_manifest = repo_root / "flick.toml"
    if not root_manifest.is_file():
        raise ValueError(f"missing root workspace manifest: {root_manifest}")

    try:
        parsed = tomllib.loads(root_manifest.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid root manifest {root_manifest}: {exc}") from exc

    workspace = parsed.get("workspace")
    if not isinstance(workspace, dict):
        raise ValueError(f"missing [workspace] table in {root_manifest}")

    raw_members = workspace.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        raise ValueError(f"missing or empty [workspace].members in {root_manifest}")

    members: list[str] = []
    seen: set[str] = set()
    for entry in raw_members:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"invalid workspace member entry: {entry!r}")
        if entry in seen:
            raise ValueError(f"duplicate workspace member in flick.toml: {entry}")
        seen.add(entry)
        members.append(entry)

    return members


def _is_dependency_section(section: str) -> bool:
    return section in _DEPENDENCY_SECTIONS or any(
        section.startswith(f"{name}.") for name in _DEPENDENCY_SECTIONS
    )


def _toml_basic_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _expected_rewritten_manifest(
    parsed_manifest: dict[str, object],
    source_project_dir: Path,
) -> dict[str, object]:
    expected = copy.deepcopy(parsed_manifest)
    for section in _DEPENDENCY_SECTIONS:
        table = expected.get(section)
        if not isinstance(table, dict):
            continue
        for dep_spec in table.values():
            if not isinstance(dep_spec, dict):
                continue
            raw_path = dep_spec.get("path")
            if isinstance(raw_path, str):
                candidate = Path(raw_path)
                if not candidate.is_absolute():
                    dep_spec["path"] = (source_project_dir / candidate).resolve().as_posix()
    return expected


def rewrite_manifest_dependency_paths(manifest_text: str, source_project_dir: Path) -> str:
    """Resolve relative dependency `path` entries in `flick.toml` to absolute POSIX paths."""
    original_parsed = tomllib.loads(manifest_text)
    in_dependencies = False
    rewritten_lines: list[str] = []

    def _resolve_match(match: re.Match[str]) -> str:
        prefix = match.group(1)
        raw_path = match.group(2) if match.group(2) is not None else match.group(3)
        assert raw_path is not None
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return match.group(0)
        resolved = (source_project_dir / candidate).resolve().as_posix()
        return f"{prefix}{_toml_basic_string(resolved)}"

    for line in manifest_text.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(line.strip())
        if header is not None:
            section = header.group(1).strip()
            in_dependencies = _is_dependency_section(section)
            rewritten_lines.append(line)
            continue

        if in_dependencies and not line.lstrip().startswith("#"):
            rewritten_lines.append(_DEP_PATH_RE.sub(_resolve_match, line))
        else:
            rewritten_lines.append(line)

    rewritten_text = "".join(rewritten_lines)
    rewritten_parsed = tomllib.loads(rewritten_text)
    expected_parsed = _expected_rewritten_manifest(original_parsed, source_project_dir)
    if rewritten_parsed != expected_parsed:
        raise ValueError(
            f"failed to rewrite all relative dependency paths cleanly in "
            f"{source_project_dir / 'flick.toml'}"
        )

    return rewritten_text


def stage_member_without_package_json(member_dir: Path, stage_parent: Path, slug: str) -> Path:
    """Stage `flick.toml` (with absolute path deps) and `flick.lock` without `package.json`."""
    stage_dir = stage_parent / slug
    stage_dir.mkdir(parents=True, exist_ok=True)

    manifest_text = (member_dir / "flick.toml").read_text(encoding="utf-8")
    rewritten_manifest = rewrite_manifest_dependency_paths(manifest_text, member_dir)
    (stage_dir / "flick.toml").write_text(rewritten_manifest, encoding="utf-8")
    shutil.copy2(member_dir / "flick.lock", stage_dir / "flick.lock")

    if (stage_dir / "package.json").exists():
        raise AssertionError(f"staged directory unexpectedly contains package.json: {stage_dir}")

    return stage_dir


def _expected_backends_for_target(target: object) -> set[str] | None:
    if target is None:
        return {"flick/go", "flick/js"}
    if target == "js":
        return {"flick/js"}
    if target == "go":
        return {"flick/go"}
    if target == "vm":
        return set()
    return None


def _require_nonempty_str(
    entry: dict[str, object],
    field: str,
    context: str,
    errors: list[str],
) -> str | None:
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{context}: missing or invalid `{field}`")
        return None
    return value


def _audit_member_entries(
    member: str,
    member_dir: Path,
    manifest: dict[str, object],
    lock: dict[str, object],
    seen_packages: dict[str, tuple[str, tuple[str, str, str]]],
    seen_plugins: dict[str, tuple[str, tuple[str, str]]],
    seen_backends: dict[str, tuple[str, tuple[str, str, str]]],
) -> list[str]:
    errors: list[str] = []

    if lock.get("version") != 1:
        errors.append(f"{member}: flick.lock must declare version = 1 (got {lock.get('version')!r})")

    # 1. Audit [[package]] entries
    raw_packages = lock.get("package", [])
    if not isinstance(raw_packages, list):
        errors.append(f"{member}: flick.lock `package` must be a list of tables")
        raw_packages = []

    lock_pkg_versions: dict[str, str] = {}
    for idx, pkg in enumerate(raw_packages):
        ctx = f"{member}: flick.lock [[package]][{idx}]"
        if not isinstance(pkg, dict):
            errors.append(f"{ctx}: expected table")
            continue
        name = _require_nonempty_str(pkg, "name", ctx, errors)
        version = _require_nonempty_str(pkg, "version", ctx, errors)
        source = _require_nonempty_str(pkg, "source", ctx, errors)
        checksum = _require_nonempty_str(pkg, "checksum", ctx, errors)
        if name is None or version is None or source is None or checksum is None:
            continue
        if name in lock_pkg_versions:
            errors.append(f"{member}: duplicate [[package]] entry for `{name}` in flick.lock")
            continue
        lock_pkg_versions[name] = version
        pkg_pin = (version, source, checksum)
        prev = seen_packages.get(name)
        if prev is None:
            seen_packages[name] = (member, pkg_pin)
        elif prev[1] != pkg_pin:
            errors.append(
                f"{member}: [[package]] `{name}` pin {pkg_pin!r} diverges from {prev[0]} {prev[1]!r}"
            )

    # 2. Audit [[plugin]] entries
    raw_plugins = lock.get("plugin", [])
    if not isinstance(raw_plugins, list):
        errors.append(f"{member}: flick.lock `plugin` must be a list of tables")
        raw_plugins = []

    member_plugins: set[str] = set()
    for idx, plugin in enumerate(raw_plugins):
        ctx = f"{member}: flick.lock [[plugin]][{idx}]"
        if not isinstance(plugin, dict):
            errors.append(f"{ctx}: expected table")
            continue
        name = _require_nonempty_str(plugin, "name", ctx, errors)
        component = _require_nonempty_str(plugin, "component", ctx, errors)
        checksum = _require_nonempty_str(plugin, "checksum", ctx, errors)
        if name is None or component is None or checksum is None:
            continue
        if name in member_plugins:
            errors.append(f"{member}: duplicate [[plugin]] entry for `{name}` in flick.lock")
            continue
        member_plugins.add(name)
        plugin_pin = (component, checksum)
        prev = seen_plugins.get(name)
        if prev is None:
            seen_plugins[name] = (member, plugin_pin)
        elif prev[1] != plugin_pin:
            errors.append(
                f"{member}: [[plugin]] `{name}` pin {plugin_pin!r} diverges from {prev[0]} {prev[1]!r}"
            )

    # 3. Audit [[backend]] entries & match [build].target
    raw_backends = lock.get("backend", [])
    if not isinstance(raw_backends, list):
        errors.append(f"{member}: flick.lock `backend` must be a list of tables")
        raw_backends = []

    member_backends: set[str] = set()
    for idx, backend in enumerate(raw_backends):
        ctx = f"{member}: flick.lock [[backend]][{idx}]"
        if not isinstance(backend, dict):
            errors.append(f"{ctx}: expected table")
            continue
        bid = _require_nonempty_str(backend, "id", ctx, errors)
        version = _require_nonempty_str(backend, "version", ctx, errors)
        sha256 = _require_nonempty_str(backend, "sha256", ctx, errors)
        url = _require_nonempty_str(backend, "url", ctx, errors)
        if bid is None or version is None or sha256 is None or url is None:
            continue
        if not url.startswith("https://"):
            errors.append(f"{ctx}: backend url must use https:// (got {url!r})")
        if bid in member_backends:
            errors.append(f"{member}: duplicate [[backend]] entry for `{bid}` in flick.lock")
            continue
        member_backends.add(bid)
        backend_pin = (version, sha256, url)
        prev = seen_backends.get(bid)
        if prev is None:
            seen_backends[bid] = (member, backend_pin)
        elif prev[1] != backend_pin:
            errors.append(
                f"{member}: [[backend]] `{bid}` pin {backend_pin!r} diverges from {prev[0]} {prev[1]!r}"
            )

    build_cfg = manifest.get("build", {})
    target = build_cfg.get("target") if isinstance(build_cfg, dict) else None
    expected_backends = _expected_backends_for_target(target)
    if expected_backends is None:
        errors.append(f"{member}: unrecognized [build].target {target!r}")
    elif member_backends != expected_backends:
        errors.append(
            f"{member}: flick.lock backends {sorted(member_backends)} do not match "
            f"expected {sorted(expected_backends)} for [build].target={target!r}"
        )

    # 4. Audit direct dependencies in flick.toml against flick.lock & local path targets
    for section in _DEPENDENCY_SECTIONS:
        deps = manifest.get(section)
        if deps is None:
            continue
        if not isinstance(deps, dict):
            errors.append(f"{member}: [{section}] must be a table")
            continue
        for dep_name, dep_spec in deps.items():
            if isinstance(dep_spec, str):
                pinned_version = lock_pkg_versions.get(dep_name)
                if pinned_version is None:
                    errors.append(
                        f"{member}: dependency `{dep_name} = {dep_spec!r}` in [{section}] "
                        f"is missing from flick.lock"
                    )
                elif pinned_version != dep_spec:
                    errors.append(
                        f"{member}: dependency `{dep_name}` version in [{section}] is "
                        f"{dep_spec!r}, but flick.lock pins {pinned_version!r}"
                    )
            elif isinstance(dep_spec, dict):
                raw_path = dep_spec.get("path")
                if isinstance(raw_path, str):
                    resolved_dep = (member_dir / raw_path).resolve()
                    if not (resolved_dep / "flick.toml").is_file():
                        errors.append(
                            f"{member}: path dependency `{dep_name}` ({raw_path!r}) "
                            f"does not resolve to a Flick package ({resolved_dep})"
                        )
                elif isinstance(dep_spec.get("version"), str):
                    dep_ver = dep_spec["version"]
                    pinned_version = lock_pkg_versions.get(dep_name)
                    if pinned_version != dep_ver:
                        errors.append(
                            f"{member}: dependency `{dep_name}` version in [{section}] is "
                            f"{dep_ver!r}, but flick.lock pins {pinned_version!r}"
                        )

    return errors


def audit_workspace_locks(repo_root: Path, members: list[str]) -> list[str]:
    """Run deterministic structural and cross-member audits on all workspace `flick.lock` files."""
    errors: list[str] = []
    seen_packages: dict[str, tuple[str, tuple[str, str, str]]] = {}
    seen_plugins: dict[str, tuple[str, tuple[str, str]]] = {}
    seen_backends: dict[str, tuple[str, tuple[str, str, str]]] = {}

    for member in members:
        member_dir = repo_root / member
        manifest_path = member_dir / "flick.toml"
        lock_path = member_dir / "flick.lock"

        if not member_dir.is_dir():
            errors.append(f"{member}: workspace member directory does not exist")
            continue
        if not manifest_path.is_file():
            errors.append(f"{member}: missing flick.toml")
            continue
        if not lock_path.is_file():
            errors.append(f"{member}: missing flick.lock")
            continue

        try:
            manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"{member}: invalid flick.toml: {exc}")
            continue

        try:
            lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"{member}: invalid flick.lock: {exc}")
            continue

        errors.extend(
            _audit_member_entries(
                member,
                member_dir,
                manifest,
                lock,
                seen_packages,
                seen_plugins,
                seen_backends,
            )
        )

    return errors


def run_flick_install_locked(project_dir: Path, offline: bool) -> FlickInstallResult:
    """Invoke `flick install --locked --quiet [--offline] --project <project_dir>`."""
    cmd = ["flick", "install", "--locked", "--quiet"]
    if offline:
        cmd.append("--offline")
    cmd.extend(["--project", str(project_dir)])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = "\n".join(part.strip() for part in (proc.stderr, proc.stdout) if part.strip())
    return FlickInstallResult(returncode=proc.returncode, output=combined)


def verify_workspace_locks(
    repo_root: Path,
    *,
    offline: bool = False,
    flick_runner: FlickRunner = run_flick_install_locked,
) -> tuple[list[str], list[str]]:
    """Verify all workspace `flick.lock` files.

    Returns `(verified_summary_lines, error_lines)`.
    """
    try:
        members = load_workspace_members(repo_root)
    except ValueError as exc:
        return [], [str(exc)]

    errors = audit_workspace_locks(repo_root, members)
    if errors:
        return [], errors

    verified: list[str] = []
    with tempfile.TemporaryDirectory(prefix="void-flick-locks-") as tmp_root:
        stage_parent = Path(tmp_root)
        for member in members:
            member_dir = repo_root / member
            has_package_json = (member_dir / "package.json").is_file()
            if has_package_json:
                slug = member.replace("/", "_").replace("\\", "_")
                try:
                    target_dir = stage_member_without_package_json(
                        member_dir, stage_parent, slug
                    )
                except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
                    errors.append(f"{member}: failed to stage without package.json: {exc}")
                    continue
                mode = "staged without package.json"
            else:
                target_dir = member_dir
                mode = "direct"

            result = flick_runner(target_dir, offline)
            if result.returncode != 0:
                detail = result.output or f"exit code {result.returncode}"
                errors.append(f"{member}: `flick install --locked` failed ({mode}): {detail}")
            else:
                verified.append(f"OK {member} ({mode})")

    return verified, errors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify all workspace flick.lock files (including package.json members)."
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Pass --offline to `flick install --locked` (verify against local store only).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress per-member OK lines on success.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Workspace root directory (defaults to repository root).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = (
        Path(__file__).resolve().parent.parent
        if args.repo_root is None
        else args.repo_root.resolve()
    )

    verified, errors = verify_workspace_locks(repo_root, offline=args.offline)
    if errors:
        for err in errors:
            sys.stderr.write(f"FAIL {err}\n")
        return 1

    if not args.quiet:
        for line in verified:
            print(line)
        mode = "offline" if args.offline else "locked"
        print(f"All {len(verified)} workspace flick.lock files verified ({mode}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
