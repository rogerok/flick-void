#!/usr/bin/env python3
"""Inspect the live agent work queue for a GitHub refactoring/tracking epic (default: #200).

Fetches native sub-issues, open native `blocked_by` dependencies, and open PRs
for the epic, classifies every open sub-issue into mutually exclusive buckets
(`READY`, `IN_PR`, `BLOCKED`, `NEEDS_DECISION`, `UNTRIAGED`), and groups
`READY` issues by inferred write scope (single-package batches are mutually
disjoint; `multi-pkg:<a+b>` batches span multiple packages and must not run
concurrently with their constituent package batches).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_REPO = "rogerok/flick-void"
DEFAULT_EPIC = 200

LABEL_READY = "ready-for-agent"
LABEL_NEEDS_DECISION = "needs-decision"

EN_BLOCK_RE = re.compile(
    r"<!--\s*lang:en:start\s*-->(.*?)<!--\s*lang:en:end\s*-->",
    re.DOTALL,
)
ISSUE_REF_RE = re.compile(
    r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|ref(?:s)?|issue|part of|tracks?)?\s*#(\d+)\b",
    re.IGNORECASE,
)
BRANCH_ISSUE_RE = re.compile(r"(?:^|[/\-_])(\d{1,5})(?=$|[/\-_])")
BACKTICK_PATH_RE = re.compile(r"`([^`\n]+)`")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

PACKAGE_NAMES: tuple[str, ...] = (
    "void-auth-jwt",
    "void-auth-http",
    "void-auth",
    "void-policy",
    "void-security",
    "void-submit-contract",
    "void-submit-core",
    "void-submit-ui",
)

MODULE_PREFIX_MAP: tuple[tuple[str, str], ...] = (
    ("Void.Auth.Jwt", "packages/void-auth-jwt"),
    ("Void.Auth.Http", "packages/void-auth-http"),
    ("Void.Auth", "packages/void-auth"),
    ("Void.Policy", "packages/void-policy"),
    ("Void.Security", "packages/void-security"),
    ("Void.Submit.Ui", "packages/void-submit-ui"),
    ("Void.Submit.Core", "packages/void-submit-core"),
    ("Void.Submit", "packages/void-submit-contract"),
    ("Conduit.Server", "examples/conduit/server"),
    ("Conduit.App", "examples/conduit/app"),
    ("Conduit.Thread", "examples/conduit/thread"),
    ("Conduit.Transport", "examples/conduit/transport"),
    ("Conduit.Binding", "examples/conduit/binding"),
    ("Conduit.Api", "examples/conduit/api"),
    ("Conduit.Contract", "examples/conduit/contract"),
)

BARE_FILE_PACKAGE_MAP: dict[str, tuple[str, str]] = {
    "AuthTest": ("packages/void-auth", "test"),
    "AuthTest.fl": ("packages/void-auth", "test"),
    "SecretTest": ("packages/void-auth", "test"),
    "SecretTest.fl": ("packages/void-auth", "test"),
    "PasswordTest": ("packages/void-auth", "test"),
    "PasswordTest.fl": ("packages/void-auth", "test"),
    "SessionTest": ("packages/void-auth", "test"),
    "SessionTest.fl": ("packages/void-auth", "test"),
    "HttpTest": ("packages/void-auth-http", "test"),
    "HttpTest.fl": ("packages/void-auth-http", "test"),
    "JwtTest": ("packages/void-auth-jwt", "test"),
    "JwtTest.fl": ("packages/void-auth-jwt", "test"),
    "PolicyTest": ("packages/void-policy", "test"),
    "PolicyTest.fl": ("packages/void-policy", "test"),
    "SecurityTest": ("packages/void-security", "test"),
    "SecurityTest.fl": ("packages/void-security", "test"),
    "Auth.fl": ("packages/void-auth", "src"),
    "Secret.fl": ("packages/void-auth", "src"),
    "Password.fl": ("packages/void-auth", "src"),
    "Session.fl": ("packages/void-auth", "src"),
    "Http.fl": ("packages/void-auth-http", "src"),
    "Jwt.fl": ("packages/void-auth-jwt", "src"),
}


@dataclass(frozen=True)
class ClaimedPr:
    number: int
    title: str
    branch: str
    url: str
    is_draft: bool


@dataclass(frozen=True)
class QueueItem:
    number: int
    title: str
    url: str
    labels: tuple[str, ...]
    status: str
    open_blockers: tuple[int, ...]
    batch: str
    write_paths: tuple[str, ...]
    claimed_prs: tuple[ClaimedPr, ...]
    conflict_warning: str | None = None


def extract_english_body(body: str) -> str:
    """Return the canonical English spec block if present, else the full body."""
    match = EN_BLOCK_RE.search(body)
    return match.group(1).strip() if match else body.strip()


def extract_claimed_issues(prs: list[dict[str, Any]]) -> dict[int, list[ClaimedPr]]:
    """Map issue numbers to open PRs that mention them in title, body, or branch."""
    claimed: dict[int, list[ClaimedPr]] = {}
    for pr in prs:
        pr_info = ClaimedPr(
            number=int(pr["number"]),
            title=str(pr.get("title", "")),
            branch=str(pr.get("headRefName", "")),
            url=str(pr.get("url", "")),
            is_draft=bool(pr.get("isDraft", False)),
        )
        text = "\n".join(
            [
                pr_info.title,
                str(pr.get("body") or ""),
                pr_info.branch,
            ]
        )
        refs = {int(m.group(1)) for m in ISSUE_REF_RE.finditer(text)}
        # Also detect delimited branch issue numbers without `#` (e.g. `feat/fix-107`, `batch-88-90`)
        for match in BRANCH_ISSUE_RE.finditer(pr_info.branch):
            branch_num = int(match.group(1))
            if not (2000 <= branch_num <= 2099):
                refs.add(branch_num)
        for num in refs:
            claimed.setdefault(num, []).append(pr_info)
    for pr_list in claimed.values():
        pr_list.sort(key=lambda item: item.number)
    return claimed


def _extract_scope_lines(en_body: str) -> str:
    """Extract explicit Scope / Write scope lines and Tasks items (excluding DoD)."""
    in_dod = False
    scope_lines: list[str] = []
    task_lines: list[str] = []
    non_dod_lines: list[str] = []
    for line in en_body.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("### definition of done"):
            in_dod = True
            continue
        if low.startswith("### "):
            in_dod = False
            continue
        if in_dod:
            continue
        non_dod_lines.append(line)
        if "write scope:" in low or "scope:" in low:
            scope_lines.append(stripped)
        elif stripped.startswith("- [ ]"):
            task_lines.append(stripped)
    if scope_lines:
        return "\n".join(scope_lines)
    if task_lines:
        return "\n".join(task_lines)
    return "\n".join(non_dod_lines)


def _extract_candidate_tokens(text: str) -> list[str]:
    """Collect path/module tokens from backticks and Markdown links."""
    tokens: list[str] = []
    for match in BACKTICK_PATH_RE.finditer(text):
        tok = match.group(1).strip()
        if tok and tok not in tokens:
            tokens.append(tok)
    for match in MD_LINK_RE.finditer(text):
        label = match.group(1).strip()
        url = match.group(2).strip()
        for candidate in (label, url):
            m = re.search(r"((?:packages|examples|tests|scripts|docs)/[^\s#)]+)", candidate)
            if m:
                extracted = m.group(1)
                if extracted not in tokens:
                    tokens.append(extracted)
            elif candidate in BARE_FILE_PACKAGE_MAP and candidate not in tokens:
                tokens.append(candidate)
    return tokens


def infer_write_scope(en_body: str, title: str) -> tuple[str, tuple[str, ...]]:
    """Infer a conflict-avoiding write-scope batch key and mentioned paths."""
    scope_text = _extract_scope_lines(en_body)
    tokens = _extract_candidate_tokens(scope_text)
    combined = f"{title}\n{scope_text}"

    paths: list[str] = []
    for tok in tokens:
        if (
            "/" in tok
            or tok.endswith((".fl", ".md", ".py", ".toml", ".yml", ".yaml"))
            or tok in BARE_FILE_PACKAGE_MAP
        ):
            if tok not in paths:
                paths.append(tok)

    # 1. Compile-fail fixtures + runner always share scripts/check-compile-fail.py
    if (
        any("compile-fail" in p or "check-compile-fail.py" in p for p in paths)
        or "compile-fail" in combined.lower()
        or "check-compile-fail.py" in combined.lower()
        or (
            "public construction boundary" in title.lower()
            and "tokenclaims" in title.lower()
        )
    ):
        return (
            "compile-fail",
            tuple(paths or ["tests/compile-fail/", "scripts/check-compile-fail.py"]),
        )

    # 2. Explicit workspace package paths and bare filenames in scope text
    pkg_kinds: dict[str, set[str]] = {}
    for p in paths:
        if "*" in p or "?" in p:
            continue
        m = re.match(r"^(packages/[^/]+|examples/conduit/[^/]+)(?:/(src|test))?(?:/|$)", p)
        if m:
            pkg = m.group(1)
            kind = m.group(2)
            if kind is None:
                kind = "test" if "Test" in p else "src"
            pkg_kinds.setdefault(pkg, set()).add(kind)
            continue
        if p in BARE_FILE_PACKAGE_MAP:
            pkg, kind = BARE_FILE_PACKAGE_MAP[p]
            pkg_kinds.setdefault(pkg, set()).add(kind)

    # 3. Module names & bare package names inside scope text (always scan scope_text so
    # paired `Module`, `ModuleTest` entries record both `src` and `test` accurately).
    def _scan_text_for_packages(text: str) -> None:
        for mod in re.findall(r"\b(?:Void|Conduit)(?:\.[A-Za-z0-9_]+)*\b", text):
            for prefix, pkg in MODULE_PREFIX_MAP:
                if mod == prefix or mod.startswith(f"{prefix}."):
                    pkg_kinds.setdefault(pkg, set()).add(
                        "test" if mod.endswith("Test") else "src"
                    )
                    break
        for bare, (pkg, kind) in BARE_FILE_PACKAGE_MAP.items():
            if re.search(rf"(?<![A-Za-z0-9_.]){re.escape(bare)}(?![A-Za-z0-9_.])", text):
                pkg_kinds.setdefault(pkg, set()).add(kind)
        for pkg_name in PACKAGE_NAMES:
            if re.search(
                rf"(?<![A-Za-z0-9_-]){re.escape(pkg_name)}(?![A-Za-z0-9_-])",
                text,
            ):
                kind = "test" if title.lower().startswith("[testing]") else "src"
                pkg_kinds.setdefault(f"packages/{pkg_name}", set()).add(kind)

    _scan_text_for_packages(scope_text)

    # Check packaging issues before docs-root / general Context prose (e.g. #109)
    if not pkg_kinds and "[packaging]" in title.lower():
        return ("packaging", tuple(paths))

    # Check root-doc-only issues (e.g. README.md) before scanning general Context prose
    if not pkg_kinds and any(
        p in ("README.md", "GLOSSARY.md") or p.startswith("docs/") for p in paths
    ):
        return ("docs-root", tuple(paths))

    if not pkg_kinds:
        # Fallback to full EN body without DoD for issues whose scope appears in Context prose
        non_dod = en_body.split("### Definition of Done")[0]
        _scan_text_for_packages(non_dod)

    if pkg_kinds:
        # Prefer src batch if issue touches src (even if it also updates tests),
        # so test-only Wave 1 and src Wave 2 stay cleanly separated.
        sorted_pkgs = sorted(pkg_kinds.keys())
        primary_pkg = sorted_pkgs[0]
        kinds = pkg_kinds[primary_pkg]
        short_pkg = primary_pkg.split("/")[-1]
        bucket_kind = "src" if "src" in kinds else "test"
        if len(sorted_pkgs) > 1:
            all_pkgs = "+".join(p.split("/")[-1] for p in sorted_pkgs)
            return (f"multi-pkg:{all_pkgs}", tuple(paths))
        return (f"{short_pkg}:{bucket_kind}", tuple(paths))

    if "[packaging]" in title.lower():
        return ("packaging", tuple(paths))

    return ("general", tuple(paths))


def classify_issues(
    sub_issues: list[dict[str, Any]],
    blockers_by_issue: dict[int, list[int]],
    claimed_by_pr: dict[int, list[ClaimedPr]],
) -> list[QueueItem]:
    """Classify open epic sub-issues into deterministic queue buckets."""
    items: list[QueueItem] = []
    for iss in sorted(sub_issues, key=lambda x: int(x["number"])):
        if str(iss.get("state", "")).lower() != "open":
            continue
        num = int(iss["number"])
        title = str(iss.get("title", ""))
        url = str(iss.get("html_url", ""))
        labels = tuple(sorted(str(lbl["name"]) for lbl in iss.get("labels", [])))
        label_set = set(labels)

        en_body = extract_english_body(str(iss.get("body") or ""))
        batch, write_paths = infer_write_scope(en_body, title)
        open_blockers = tuple(sorted(blockers_by_issue.get(num, [])))
        prs = tuple(claimed_by_pr.get(num, []))

        conflict_warning: str | None = None
        if LABEL_READY in label_set and LABEL_NEEDS_DECISION in label_set:
            conflict_warning = f"has both `{LABEL_READY}` and `{LABEL_NEEDS_DECISION}`"

        if LABEL_NEEDS_DECISION in label_set:
            status = "NEEDS_DECISION"
        elif LABEL_READY not in label_set:
            status = "UNTRIAGED"
        elif prs:
            status = "IN_PR"
        elif open_blockers:
            status = "BLOCKED"
        else:
            status = "READY"

        items.append(
            QueueItem(
                number=num,
                title=title,
                url=url,
                labels=labels,
                status=status,
                open_blockers=open_blockers,
                batch=batch,
                write_paths=write_paths,
                claimed_prs=prs,
                conflict_warning=conflict_warning,
            )
        )
    return items


def group_ready_batches(items: list[QueueItem]) -> dict[str, list[QueueItem]]:
    """Group READY items by inferred write-scope batch key."""
    batches: dict[str, list[QueueItem]] = {}
    for item in items:
        if item.status == "READY":
            batches.setdefault(item.batch, []).append(item)
    return dict(sorted(batches.items(), key=lambda kv: (kv[0], kv[1][0].number)))


def _gh(*args: str) -> str:
    proc = subprocess.run(["gh", *args], text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout


def _decode_paginated_json(raw: str) -> list[dict[str, Any]]:
    text = raw.strip()
    if not text:
        return []
    decoder = json.JSONDecoder()
    pos = 0
    out: list[dict[str, Any]] = []
    while pos < len(text):
        obj, pos = decoder.raw_decode(text, pos)
        if isinstance(obj, list):
            out.extend(obj)
        elif isinstance(obj, dict):
            out.append(obj)
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return out


def fetch_live_snapshot(repo: str, epic: int, workers: int = 8) -> dict[str, Any]:
    """Fetch sub-issues, open blockers, and open PRs via `gh`."""
    sub_issues = _decode_paginated_json(
        _gh("api", f"repos/{repo}/issues/{epic}/sub_issues", "--paginate")
    )
    open_nums = [
        int(iss["number"])
        for iss in sub_issues
        if str(iss.get("state", "")).lower() == "open"
    ]

    def _fetch_open_blockers(num: int) -> tuple[int, list[int]]:
        raw = _gh("api", f"repos/{repo}/issues/{num}/dependencies/blocked_by", "--paginate")
        deps = _decode_paginated_json(raw)
        open_deps = sorted(
            int(dep["number"])
            for dep in deps
            if str(dep.get("state", "")).lower() == "open"
        )
        return (num, open_deps)

    blockers_by_issue: dict[int, list[int]] = {}
    if open_nums:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for num, deps in pool.map(_fetch_open_blockers, open_nums):
                if deps:
                    blockers_by_issue[num] = deps

    prs_raw = _gh(
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        "number,title,headRefName,body,isDraft,url",
    )
    prs = json.loads(prs_raw) if prs_raw.strip() else []

    return {
        "repo": repo,
        "epic": epic,
        "sub_issues": sub_issues,
        "blockers_by_issue": {str(k): v for k, v in blockers_by_issue.items()},
        "open_prs": prs,
    }


def _short_title(title: str) -> str:
    """Trim trailing Russian summary in parentheses for compact terminal tables."""
    idx = title.rfind(" (")
    if idx > 0 and title.endswith(")"):
        return title[:idx]
    return title


def render_text(
    repo: str,
    epic: int,
    items: list[QueueItem],
    only: str | None = None,
) -> str:
    counts = {
        status: sum(1 for i in items if i.status == status)
        for status in ("READY", "IN_PR", "BLOCKED", "NEEDS_DECISION", "UNTRIAGED")
    }
    lines: list[str] = [
        f"Epic #{epic} ({repo}) — open sub-issues: {len(items)} "
        f"[READY: {counts['READY']} | IN_PR: {counts['IN_PR']} | "
        f"BLOCKED: {counts['BLOCKED']} | NEEDS_DECISION: {counts['NEEDS_DECISION']} | "
        f"UNTRIAGED: {counts['UNTRIAGED']}]",
        "",
    ]

    warnings = [i for i in items if i.conflict_warning]
    if warnings:
        lines.append("WARNINGS (conflicting labels):")
        for item in warnings:
            lines.append(f"  - #{item.number}: {item.conflict_warning}")
        lines.append("")

    def _want(bucket: str) -> bool:
        return only is None or only.upper() == bucket

    if _want("READY"):
        batches = group_ready_batches(items)
        lines.append(f"=== READY FOR AGENT ({counts['READY']}) — grouped by write scope ===")
        if not batches:
            lines.append("  (none)")
        for batch_name, batch_items in batches.items():
            nums = ", ".join(f"#{i.number}" for i in batch_items)
            overlap_note = (
                " [overlaps constituent packages — do not run concurrently with them]"
                if batch_name.startswith("multi-pkg:")
                else ""
            )
            lines.append(f"\n  [{batch_name}] ({len(batch_items)}): {nums}{overlap_note}")
            for item in batch_items:
                lines.append(f"    - #{item.number} {_short_title(item.title)}")
        lines.append("")

    if _want("IN_PR"):
        in_pr = [i for i in items if i.status == "IN_PR"]
        if in_pr or only is not None:
            lines.append(f"=== IN OPEN PR ({len(in_pr)}) ===")
            if not in_pr:
                lines.append("  (none)")
            for item in in_pr:
                pr_str = ", ".join(
                    f"PR #{p.number} ({p.branch}{', draft' if p.is_draft else ''})"
                    for p in item.claimed_prs
                )
                lines.append(
                    f"  - #{item.number} [{item.batch}] {_short_title(item.title)} -> {pr_str}"
                )
            lines.append("")

    if _want("BLOCKED"):
        blocked = [i for i in items if i.status == "BLOCKED"]
        lines.append(f"=== BLOCKED BY OPEN DEPENDENCIES ({len(blocked)}) ===")
        if not blocked:
            lines.append("  (none)")
        for item in blocked:
            dep_str = ", ".join(f"#{d}" for d in item.open_blockers)
            lines.append(
                f"  - #{item.number} [{item.batch}] {_short_title(item.title)} "
                f"(blocked by {dep_str})"
            )
        lines.append("")

    if _want("NEEDS_DECISION"):
        decisions = [i for i in items if i.status == "NEEDS_DECISION"]
        lines.append(f"=== NEEDS OWNER DECISION / GRILL-ME ({len(decisions)}) ===")
        if not decisions:
            lines.append("  (none)")
        for item in decisions:
            lines.append(f"  - #{item.number} {_short_title(item.title)}")
        lines.append("")

    if _want("UNTRIAGED"):
        untriaged = [i for i in items if i.status == "UNTRIAGED"]
        if untriaged or only is not None:
            lines.append(f"=== UNTRIAGED ({len(untriaged)}) — add ready-for-agent or needs-decision ===")
            if not untriaged:
                lines.append("  (none)")
            for item in untriaged:
                lines.append(f"  - #{item.number} [{item.batch}] {_short_title(item.title)}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_json(repo: str, epic: int, items: list[QueueItem]) -> str:
    batches = {
        name: [i.number for i in grp]
        for name, grp in group_ready_batches(items).items()
    }
    payload = {
        "repo": repo,
        "epic": epic,
        "counts": {
            status: sum(1 for i in items if i.status == status)
            for status in ("READY", "IN_PR", "BLOCKED", "NEEDS_DECISION", "UNTRIAGED")
        },
        "ready_batches": batches,
        "items": [asdict(item) for item in items],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Inspect the agent execution queue for a Void refactoring epic."
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repo (default: {DEFAULT_REPO})")
    parser.add_argument("--epic", type=int, default=DEFAULT_EPIC, help=f"Epic issue number (default: {DEFAULT_EPIC})")
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--only",
        choices=("ready", "in_pr", "blocked", "needs_decision", "untriaged"),
        default=None,
        help="Show only one queue bucket (text format)",
    )
    parser.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Read offline JSON snapshot instead of calling `gh`",
    )
    parser.add_argument(
        "--check-triage",
        action="store_true",
        help="Exit 1 if any open sub-issue is UNTRIAGED or has conflicting triage labels",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.snapshot is not None:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        repo = str(snapshot.get("repo", args.repo))
        epic = int(snapshot.get("epic", args.epic))
    else:
        snapshot = fetch_live_snapshot(args.repo, args.epic)
        repo = args.repo
        epic = args.epic

    blockers = {int(k): [int(v) for v in vs] for k, vs in snapshot.get("blockers_by_issue", {}).items()}
    claimed = extract_claimed_issues(snapshot.get("open_prs", []))
    items = classify_issues(snapshot.get("sub_issues", []), blockers, claimed)

    if args.format == "json":
        sys.stdout.write(render_json(repo, epic, items))
    else:
        sys.stdout.write(render_text(repo, epic, items, only=args.only))

    if args.check_triage:
        problems = [
            i for i in items if i.status == "UNTRIAGED" or i.conflict_warning is not None
        ]
        if problems:
            sys.stderr.write(
                f"Triage check failed: {len(problems)} issue(s) untriaged or mislabeled.\n"
            )
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
