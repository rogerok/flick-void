#!/usr/bin/env python3
"""Sync filtered tracked files from this repo into a fork branch and open/update a Draft PR upstream.

Designed for rogerok/flick-void -> rogerok/flick-ui (fork) -> bondiano/flick-ui (upstream).
Uses only the Python 3 standard library plus `git` (and `gh auth token` when run locally).
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class SyncError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, token: str, api_base: str = "https://api.github.com") -> None:
        self.token = token
        self.api_base = api_base.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        url = f"{self.api_base}{path}"
        if not url.startswith(f"{self.api_base}/"):
            raise SyncError(f"Refusing request outside GitHub API base: {url}")

        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "flick-void-upstream-sync/1",
        }
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.strip() else None)
        except urllib.error.HTTPError as err:
            raw_err = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
            except json.JSONDecodeError:
                parsed = {"message": raw_err}
            return err.code, parsed


def resolve_token(dry_run: bool) -> str | None:
    for name in ("UPSTREAM_PR_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(name, "").strip()
        if val:
            return val
    try:
        out = subprocess.check_output(["gh", "auth", "token"], text=True, stderr=subprocess.PIPE).strip()
        if out:
            return out
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass
    if dry_run:
        return None
    raise SyncError(
        "Не найден GitHub-токен: задай UPSTREAM_PR_TOKEN (Classic PAT с `public_repo`) "
        "или авторизуйся локально через `gh auth login`."
    )


def git_env(token: str | None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return env


def run_git(args: list[str], cwd: Path, token: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=git_env(token),
        text=True,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise SyncError(f"git {' '.join(args)} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return proc


def load_excludes(path: Path) -> list[str]:
    if not path.is_file():
        return []
    patterns: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def is_excluded(rel_path: str, patterns: list[str]) -> bool:
    norm = rel_path.strip("/")
    parts = norm.split("/")
    for pat in patterns:
        anchored = pat.startswith("/")
        p = pat.lstrip("/")
        if p.endswith("/"):
            dir_pat = p.rstrip("/")
            if anchored or "/" in dir_pat:
                if norm == dir_pat or norm.startswith(f"{dir_pat}/"):
                    return True
            elif any(fnmatch.fnmatch(seg, dir_pat) for seg in parts[:-1]) or fnmatch.fnmatch(norm, dir_pat):
                return True
        elif anchored or "/" in p:
            if fnmatch.fnmatch(norm, p):
                return True
        elif fnmatch.fnmatch(parts[-1], p) or fnmatch.fnmatch(norm, p):
            return True
    return False


def list_tracked_files(repo_root: Path, ref: str) -> list[tuple[str, str]]:
    """Return [(mode, rel_path)] for regular/executable blobs in `ref`."""
    proc = subprocess.run(
        ["git", "ls-tree", "-r", "-z", ref],
        cwd=str(repo_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SyncError(f"git ls-tree failed: {proc.stderr.decode('utf-8', errors='replace').strip()}")
    items: list[tuple[str, str]] = []
    for entry in proc.stdout.split(b"\0"):
        if not entry:
            continue
        meta, path_bytes = entry.split(b"\t", 1)
        meta_parts = meta.decode("ascii").split(" ")
        mode, obj_type = meta_parts[0], meta_parts[1]
        if obj_type != "blob":
            continue
        items.append((mode, path_bytes.decode("utf-8")))
    return items


def read_blob(repo_root: Path, ref: str, rel_path: str) -> bytes:
    proc = subprocess.run(
        ["git", "cat-file", "blob", f"{ref}:{rel_path}"],
        cwd=str(repo_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SyncError(f"Failed to read {ref}:{rel_path}")
    return proc.stdout


def build_pr_body(
    source_repo: str,
    source_sha: str,
    commit_subject: str,
    synced_files: list[str],
) -> str:
    short_sha = source_sha[:7]
    source_url = f"https://github.com/{source_repo}/commit/{source_sha}"
    preview = synced_files[:40]
    more = len(synced_files) - len(preview)

    lines = [
        f"Automated sync from [`{source_repo}@{short_sha}`]({source_url}).",
        "",
        f"- **Latest source commit:** `{short_sha}` — {commit_subject}",
        f"- **Synced files:** {len(synced_files)}",
        "",
        "<details>",
        f"<summary>Synced file list ({len(synced_files)})</summary>",
        "",
    ]
    for f in preview:
        lines.append(f"- `{f}`")
    if more > 0:
        lines.append(f"- *…and {more} more file(s)*")
    lines.extend(
        [
            "",
            "</details>",
            "",
            "<sub>Service files from `flick-void` (`.github/`, `.sych/`, `AGENTS.md`, `scripts/sych-*`) are excluded automatically. Mark ready for review when ready to upstream.</sub>",
        ]
    )
    return "\n".join(lines) + "\n"


def find_open_pr(
    gh: GitHubClient,
    upstream: str,
    fork_owner: str,
    branch: str,
    base_branch: str,
) -> dict[str, Any] | None:
    query = urllib.parse.urlencode(
        {"state": "open", "head": f"{fork_owner}:{branch}", "base": base_branch}
    )
    status, data = gh.request("GET", f"/repos/{upstream}/pulls?{query}")
    if status >= 400:
        raise SyncError(f"Failed to query open PRs on {upstream} ({status}): {data}")
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            return first
    return None


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Синхронизирует отфильтрованные файлы в форк и создаёт/обновляет Draft PR в upstream.",
    )
    parser.add_argument("--upstream", default="bondiano/flick-ui", help="Целевой upstream OWNER/REPO.")
    parser.add_argument("--fork", default="rogerok/flick-ui", help="Форк OWNER/REPO, куда пушится ветка.")
    parser.add_argument("--base-branch", default="main", help="Целевая ветка в upstream (по умолчанию: main).")
    parser.add_argument("--branch", default="sync/from-flick-void", help="Ветка в форке для PR.")
    parser.add_argument("--source-repo", default="rogerok/flick-void", help="Имя исходного репозитория для описания PR.")
    parser.add_argument("--source-ref", default="HEAD", help="Git ref исходного репозитория (по умолчанию: HEAD).")
    parser.add_argument(
        "--exclude-file",
        default="scripts/upstream-sync-exclude.txt",
        help="Файл со списком исключений.",
    )
    parser.add_argument("--pr-title", default="sync: Void updates from flick-void", help="Заголовок нового PR.")
    parser.add_argument("--ready", action="store_true", help="Создать обычный PR вместо Draft PR.")
    parser.add_argument("--dry-run", action="store_true", help="Показать diff без пуша и без создания/обновления PR.")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    repo_root = Path.cwd()
    token = resolve_token(args.dry_run)

    source_sha = run_git(["rev-parse", args.source_ref], repo_root).stdout.strip()
    commit_subject = run_git(["log", "-1", "--format=%s", args.source_ref], repo_root).stdout.strip()
    patterns = load_excludes(repo_root / args.exclude_file)

    tracked = list_tracked_files(repo_root, args.source_ref)
    selected = [(mode, p) for mode, p in tracked if not is_excluded(p, patterns)]
    if not selected:
        print("[sync-upstream-pr] No files left after exclusions; nothing to sync.")
        return 0

    upstream_url = f"https://github.com/{args.upstream}.git"
    fork_url = f"https://github.com/{args.fork}.git"
    fork_owner = args.fork.split("/", 1)[0]

    with tempfile.TemporaryDirectory(prefix="flick-upstream-sync-") as tmp:
        work = Path(tmp) / "upstream"
        run_git(
            ["clone", "--depth", "1", "--branch", args.base_branch, upstream_url, str(work)],
            cwd=Path(tmp),
            token=token,
        )
        upstream_base_sha = run_git(["rev-parse", "HEAD"], work).stdout.strip()
        run_git(["checkout", "-B", args.branch], work)

        for mode, rel_path in selected:
            dest = work / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(read_blob(repo_root, args.source_ref, rel_path))
            if mode == "100755":
                dest.chmod(0o755)
            else:
                dest.chmod(0o644)

        run_git(["add", "-A"], work)
        diff_stat = run_git(["diff", "--cached", "--stat"], work).stdout.strip()
        if not diff_stat:
            print("[sync-upstream-pr] Upstream already matches synced files; nothing to push.")
            return 0

        if args.dry_run:
            print(f"[sync-upstream-pr] DRY RUN ({args.source_repo}@{source_sha[:7]} -> {args.upstream}:{args.base_branch})")
            print(f"Upstream base: {upstream_base_sha[:7]}")
            print(f"Fork branch:   {args.fork}:{args.branch}")
            print(f"Selected files ({len(selected)}):")
            for _, rel_path in selected:
                print(f"  + {rel_path}")
            print("\nDiff stat vs upstream:")
            print(diff_stat)
            return 0

        run_git(["config", "user.name", "flick-void-sync"], work)
        run_git(["config", "user.email", "flick-void-sync@users.noreply.github.com"], work)
        run_git(
            [
                "commit",
                "-m",
                f"sync: update from {args.source_repo}@{source_sha[:7]}",
                "-m",
                f"Source commit: https://github.com/{args.source_repo}/commit/{source_sha}\nSubject: {commit_subject}",
            ],
            work,
        )
        new_tree = run_git(["rev-parse", "HEAD^{tree}"], work).stdout.strip()

        # Check if fork branch already has identical base & tree to avoid pointless force-pushes.
        run_git(["remote", "add", "fork", fork_url], work)
        fetched = run_git(
            ["fetch", "--depth", "1", "fork", f"refs/heads/{args.branch}:refs/remotes/fork/{args.branch}"],
            work,
            token=token,
            check=False,
        )
        branch_unchanged = False
        if fetched.returncode == 0:
            old_tree = run_git(["rev-parse", f"refs/remotes/fork/{args.branch}^{{tree}}"], work).stdout.strip()
            old_parent = run_git(["rev-parse", f"refs/remotes/fork/{args.branch}^"], work, check=False).stdout.strip()
            if old_tree == new_tree and old_parent == upstream_base_sha:
                branch_unchanged = True

        assert token is not None
        gh = GitHubClient(token)
        existing_pr = find_open_pr(gh, args.upstream, fork_owner, args.branch, args.base_branch)

        if branch_unchanged and existing_pr is not None:
            print(
                f"[sync-upstream-pr] Fork branch `{args.branch}` and open PR #{existing_pr['number']} "
                "are already up to date."
            )
            return 0

        if not branch_unchanged:
            run_git(
                ["push", "--force", "fork", f"HEAD:refs/heads/{args.branch}"],
                work,
                token=token,
            )
            print(f"[sync-upstream-pr] Pushed `{args.fork}:{args.branch}` (base {upstream_base_sha[:7]}).")

        pr_body = build_pr_body(
            args.source_repo,
            source_sha,
            commit_subject,
            [p for _, p in selected],
        )

        if existing_pr is not None:
            pr_num = existing_pr["number"]
            status, data = gh.request(
                "PATCH",
                f"/repos/{args.upstream}/pulls/{pr_num}",
                {"body": pr_body},
            )
            if status >= 300:
                raise SyncError(f"Failed to update PR #{pr_num} on {args.upstream} ({status}): {data}")
            print(f"[sync-upstream-pr] Updated open PR #{pr_num}: {existing_pr.get('html_url')}")
        else:
            status, data = gh.request(
                "POST",
                f"/repos/{args.upstream}/pulls",
                {
                    "title": args.pr_title,
                    "head": f"{fork_owner}:{args.branch}",
                    "base": args.base_branch,
                    "body": pr_body,
                    "draft": not args.ready,
                    "maintainer_can_modify": True,
                },
            )
            if status >= 300:
                raise SyncError(f"Failed to create PR on {args.upstream} ({status}): {data}")
            url = data.get("html_url") if isinstance(data, dict) else "?"
            kind = "PR" if args.ready else "Draft PR"
            print(f"[sync-upstream-pr] Created {kind}: {url}")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SyncError as exc:
        print(f"[sync-upstream-pr] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
