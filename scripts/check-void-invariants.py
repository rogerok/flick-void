#!/usr/bin/env python3
"""Enforce deterministic Void invariants (`VOID-01` and `VOID-02`) during `verify`.

Checks two independent invariant classes across the entire repository (including
both `src/` and `test/` trees, as well as `tests/compile-fail/` manifests):

- `VOID-01` (Pure core portability & isolation):
  Reads pure-core package roots from `.sych/rules.yaml` (`VOID-01` `applies_to.paths`)
  and verifies that every `.fl` file under those packages (both `src/` and `test/`)
  contains zero `foreign` declarations and zero forbidden HTTP, UI, JWT, DB, or
  Conduit app/binding/transport/server imports.

- `VOID-02` (Unweakened Flick lint configuration & no `let assert`):
  1. Parses every `flick.toml` in the repository and verifies that no manifest
     suppresses lints (`lint.allow`, `"allow"`/`"off"` values), sets
     `no-let-assert = false` (or omits `no-let-assert = true` on a `[package]`
     manifest), sets `short-functions != "require"`, or relaxes numeric limits
     beyond Flick 0.5.0 defaults (`max-function-lines <= 60`, `max-nesting <= 4`,
     `max-complexity <= 10`, `max-params <= 4`).
  2. Scans every `.fl` file in the repository (both `src/` and `test/`,
     ignoring `EXCLUDED_DIRS`, comments, and string/char literals) and rejects
     any `let assert` expression.

Uses only the Python 3.11+ standard library.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".flick",
        ".git",
        ".venv",
        "__pycache__",
        "dist",
        "node_modules",
        "vendor",
    }
)

LINT_MAX_THRESHOLDS: dict[str, int] = {
    "max-function-lines": 60,
    "max-nesting": 4,
    "max-complexity": 10,
    "max-params": 4,
}

# Module prefixes forbidden in every VOID-01 pure core package (both src/ and test/).
COMMON_FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = (
    "Http",
    "HttpApi",
    "Database",
    "Sql",
    "Ui",
    "Flick.Ui",
    "Void.Submit.Ui",
    "Void.Http",
    "Void.Ws",
    "Void.Auth.Jwt",
    "Void.Auth.Http",
    "Void.Auth.Throttle.Pg",
    "Void.Db",
    "Void.Bus.Pg",
    "Void.Jobs.Pg",
    "Void.Mail.Http",
    "Void.Obs.Http",
    "Void.Rest.Server",
    "Void.Rest.HttpApiBridge",
    "Void.OpenApi.Server",
    "Void.Dash.Server",
    "Void.Grpc.Server",
    "Void.Mcp.Server",
    "Void.Security.Middleware",
    "Void.Security.HeadersMiddleware",
    "Void.Scenario.Http",
    "Void.Scenario.InProcess",
    "Void.Scenario.InProcessHandled",
)

# Additional forbidden prefixes for `packages/void-*` pure cores.
PACKAGE_CORE_FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("Conduit",)

# Additional forbidden prefixes for `examples/conduit/{contract,thread}`.
CONDUIT_CORE_FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = (
    "Conduit.App",
    "Conduit.Api",
    "Conduit.ApiModel",
    "Conduit.Errors",
    "Conduit.Input",
    "Conduit.Problem",
    "Conduit.Route",
    "Conduit.Binding",
    "Conduit.Transport",
    "Conduit.Server",
    "Void.Auth",
)

_LET_ASSERT_RE: re.Pattern[str] = re.compile(r"\blet\s+assert\b")
_FOREIGN_DECL_RE: re.Pattern[str] = re.compile(r"^[ \t]*(?:(?:pub|public)[ \t]+)?foreign\b", re.MULTILINE)
_IMPORT_RE: re.Pattern[str] = re.compile(r"^[ \t]*import[ \t]+([A-Z][A-Za-z0-9_.]*)\b", re.MULTILINE)


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"FAIL [{self.rule}] {loc}: {self.message}"


def _is_excluded(rel_path: Path) -> bool:
    return any(part in EXCLUDED_DIRS for part in rel_path.parts)


def _line_number(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def strip_flick_comments_and_strings(source: str) -> str:
    """Replace Flick comments and string/char literals with spaces, preserving newlines."""
    out: list[str] = []
    n = len(source)
    i = 0
    while i < n:
        ch = source[i]
        # Single-line comment `// ...` (including `///` doc comments)
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            out.append("  ")
            i += 2
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Block comment `/* ... */` (supports nesting)
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            depth = 1
            out.append("  ")
            i += 2
            while i < n and depth > 0:
                if source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    out.append("  ")
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    out.append("  ")
                    i += 2
                elif source[i] == "\n":
                    out.append("\n")
                    i += 1
                else:
                    out.append(" ")
                    i += 1
            continue
        # Triple-quoted string `"""..."""`
        if ch == '"' and i + 2 < n and source[i : i + 3] == '"""':
            out.append("   ")
            i += 3
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                elif source[i : i + 3] == '"""':
                    out.append("   ")
                    i += 3
                    break
                elif source[i] == "\n":
                    out.append("\n")
                    i += 1
                else:
                    out.append(" ")
                    i += 1
            continue
        # Double-quoted string `"..."`
        if ch == '"':
            out.append(" ")
            i += 1
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                elif source[i] == '"':
                    out.append(" ")
                    i += 1
                    break
                elif source[i] == "\n":
                    out.append("\n")
                    i += 1
                else:
                    out.append(" ")
                    i += 1
            continue
        # Char literal `'a'` or `'\n'` (avoid consuming identifier prime suffix like `x'`)
        if ch == "'":
            prev_is_ident = i > 0 and (source[i - 1].isalnum() or source[i - 1] == "_")
            if not prev_is_ident:
                if i + 3 < n and source[i + 1] == "\\" and source[i + 3] == "'":
                    out.append("    ")
                    i += 4
                    continue
                if i + 2 < n and source[i + 1] != "\n" and source[i + 2] == "'":
                    out.append("   ")
                    i += 3
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def check_flick_toml_lint(manifest_path: Path, repo_root: Path) -> list[Violation]:
    """Validate `VOID-02` lint constraints on one `flick.toml` file."""
    rel = manifest_path.relative_to(repo_root).as_posix()
    violations: list[Violation] = []
    try:
        raw = manifest_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [Violation("VOID-02", rel, 0, f"failed to parse TOML: {exc}")]

    lint = data.get("lint")
    has_package = isinstance(data.get("package"), dict)

    if lint is None:
        if has_package:
            violations.append(
                Violation("VOID-02", rel, 0, "package manifest is missing `[lint]` with `no-let-assert = true`")
            )
        return violations

    if not isinstance(lint, dict):
        return [Violation("VOID-02", rel, 0, "`[lint]` must be a TOML table")]

    if "allow" in lint:
        violations.append(
            Violation("VOID-02", rel, 0, f"`lint.allow` suppressions are forbidden (found {lint['allow']!r})")
        )

    for key, val in lint.items():
        if isinstance(val, str) and val.strip().lower() in ("allow", "off", "disable", "disabled"):
            violations.append(
                Violation("VOID-02", rel, 0, f"`lint.{key} = {val!r}` weakens compiler lint enforcement")
            )

    if "no-let-assert" in lint:
        if lint["no-let-assert"] is not True:
            violations.append(
                Violation("VOID-02", rel, 0, f"`lint.no-let-assert` must be `true` (found {lint['no-let-assert']!r})")
            )
    elif has_package:
        violations.append(
            Violation("VOID-02", rel, 0, "package `[lint]` must explicitly set `no-let-assert = true`")
        )

    if "short-functions" in lint and lint["short-functions"] != "require":
        violations.append(
            Violation(
                "VOID-02",
                rel,
                0,
                f"`lint.short-functions` must be `'require'` (found {lint['short-functions']!r})",
            )
        )

    for key, max_allowed in LINT_MAX_THRESHOLDS.items():
        if key in lint:
            val = lint[key]
            if not _is_strict_int(val) or val <= 0 or val > max_allowed:
                violations.append(
                    Violation(
                        "VOID-02",
                        rel,
                        0,
                        f"`lint.{key}` must be an integer in 1..{max_allowed} (found {val!r})",
                    )
                )

    return violations


def check_no_let_assert(fl_path: Path, stripped_source: str, repo_root: Path) -> list[Violation]:
    """Reject any `let assert` expression in stripped Flick source."""
    rel = fl_path.relative_to(repo_root).as_posix()
    violations: list[Violation] = []
    for match in _LET_ASSERT_RE.finditer(stripped_source):
        line = _line_number(stripped_source, match.start())
        violations.append(
            Violation("VOID-02", rel, line, "forbidden `let assert` expression; handle fallible cases explicitly")
        )
    return violations


def load_void01_package_roots(rules_path: Path) -> list[str]:
    """Extract sorted unique pure-core package directories from `.sych/rules.yaml` `VOID-01`."""
    if not rules_path.is_file():
        raise ValueError(f"missing rules file: {rules_path}")

    in_void01 = False
    in_paths = False
    roots: set[str] = set()

    for raw_line in rules_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        m_id = re.match(r"^  - id:\s*(\S+)\s*$", line)
        if m_id:
            if in_void01:
                break
            in_void01 = m_id.group(1).strip("\"'") == "VOID-01"
            in_paths = False
            continue
        if not in_void01:
            continue
        if re.match(r"^      paths:\s*$", line):
            in_paths = True
            continue
        if in_paths:
            m_item = re.match(r"^\s{8,}-\s+(.+?)\s*$", line)
            if m_item:
                glob_str = m_item.group(1).strip().strip("\"'")
                root = glob_str.split("/*", 1)[0].rstrip("/")
                if root.endswith("/src"):
                    root = root[: -len("/src")]
                if root:
                    roots.add(root)
            else:
                in_paths = False

    if not roots:
        raise ValueError(f"failed to extract any `VOID-01` package roots from {rules_path}")
    return sorted(roots)


def _matches_prefix(module_name: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if module_name == prefix or module_name.startswith(prefix + "."):
            return True
    return False


def check_void01_file(fl_path: Path, stripped_source: str, repo_root: Path, pkg_root: str) -> list[Violation]:
    """Verify a pure-core `.fl` file declares no `foreign` items and imports no forbidden modules."""
    rel = fl_path.relative_to(repo_root).as_posix()
    violations: list[Violation] = []

    for match in _FOREIGN_DECL_RE.finditer(stripped_source):
        line = _line_number(stripped_source, match.start())
        violations.append(
            Violation("VOID-01", rel, line, f"forbidden `foreign` declaration in pure core `{pkg_root}`")
        )

    extra_prefixes = (
        CONDUIT_CORE_FORBIDDEN_IMPORT_PREFIXES
        if pkg_root.startswith("examples/conduit/")
        else PACKAGE_CORE_FORBIDDEN_IMPORT_PREFIXES
    )
    forbidden = COMMON_FORBIDDEN_IMPORT_PREFIXES + extra_prefixes

    for match in _IMPORT_RE.finditer(stripped_source):
        mod = match.group(1)
        if _matches_prefix(mod, forbidden):
            line = _line_number(stripped_source, match.start())
            violations.append(
                Violation("VOID-01", rel, line, f"forbidden import `{mod}` in pure core `{pkg_root}`")
            )

    return violations


def run_checks(repo_root: Path) -> tuple[list[Violation], dict[str, int]]:
    """Run all deterministic `VOID-01` and `VOID-02` checks against `repo_root`."""
    violations: list[Violation] = []
    manifest_count = 0
    fl_count = 0
    pure_core_fl_count = 0

    for manifest in sorted(repo_root.rglob("flick.toml")):
        rel = manifest.relative_to(repo_root)
        if _is_excluded(rel):
            continue
        manifest_count += 1
        violations.extend(check_flick_toml_lint(manifest, repo_root))

    pure_roots = load_void01_package_roots(repo_root / ".sych" / "rules.yaml")
    pure_root_set = set(pure_roots)

    for root_dir in pure_roots:
        if not (repo_root / root_dir).is_dir():
            violations.append(
                Violation("VOID-01", root_dir, 0, "pure-core directory listed in `.sych/rules.yaml` does not exist")
            )

    for fl_path in sorted(repo_root.rglob("*.fl")):
        rel = fl_path.relative_to(repo_root)
        if _is_excluded(rel):
            continue
        fl_count += 1
        raw = fl_path.read_text(encoding="utf-8")
        stripped = strip_flick_comments_and_strings(raw)
        violations.extend(check_no_let_assert(fl_path, stripped, repo_root))

        rel_posix = rel.as_posix()
        for pkg_root in pure_root_set:
            if rel_posix.startswith(pkg_root + "/"):
                pure_core_fl_count += 1
                violations.extend(check_void01_file(fl_path, stripped, repo_root, pkg_root))
                break

    stats = {
        "manifests": manifest_count,
        "fl_files": fl_count,
        "pure_core_packages": len(pure_roots),
        "pure_core_fl_files": pure_core_fl_count,
    }
    return violations, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce deterministic VOID-01 and VOID-02 invariants.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    args = parser.parse_args(argv)

    try:
        violations, stats = run_checks(args.repo_root.resolve())
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if violations:
        for v in violations:
            print(v.format(), file=sys.stderr)
        print(
            f"FAIL Void invariant check: {len(violations)} violation(s) found "
            f"(scanned {stats['manifests']} flick.toml, {stats['fl_files']} .fl files, "
            f"{stats['pure_core_packages']} pure-core packages / {stats['pure_core_fl_files']} .fl files).",
            file=sys.stderr,
        )
        return 1

    print(
        f"PASS Void invariant check (VOID-01, VOID-02): scanned {stats['manifests']} flick.toml file(s), "
        f"{stats['fl_files']} .fl file(s), {stats['pure_core_packages']} pure-core package(s) "
        f"({stats['pure_core_fl_files']} .fl file(s)), 0 violations."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
