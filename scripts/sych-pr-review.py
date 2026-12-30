#!/usr/bin/env python3
"""Run Sych 0.3+ on a GitHub Pull Request and publish advisory summary + inline comments.

Works both locally (using `gh` CLI credentials and `~/.config/sych/sych.yaml`) and inside
GitHub Actions (using `GITHUB_TOKEN` and `scripts/sych-ci.yaml`). Uses only the Python 3
standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

SUMMARY_MARKER = "<!-- sych:pr-summary -->"
INLINE_MARKER_RE = re.compile(r"<!--\s*sych:inline:([A-Za-z0-9:._-]+)\s*-->")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_`])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)")
GITHUB_COMMENT_LIMIT = 60_000
DEFAULT_REVIEW_TIMEOUT_SECONDS = 1200

SECRET_PATTERNS = (
    re.compile(r"(?i)((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{4,}"),
    re.compile(r"(?i)(authorization\s*:\s*)[^\r\n,;]+"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret)\s*[=:]\s*)\S+"),
    re.compile(r"\b(?:sk|ghp|gho|ghs|ghu|github_pat)[_-][A-Za-z0-9_-]{8,}\b"),
)

UNSUPPORTED_MAX_RE = re.compile(
    r"(unknown variant [`'\"]?max[`'\"]?|unsupported_capability|"
    r"reasoning_effort.*[`'\"]?max[`'\"]?|does not support.*max)",
    re.IGNORECASE,
)
QUOTA_429_RE = re.compile(
    r"(quota_exhausted|rate_limited|insufficient_quota|too many requests|"
    r"\b(?:http|status)[ =:]+(?:429|402)\b|\b429\s+too\s+many)",
    re.IGNORECASE,
)
TIMEOUT_RE = re.compile(
    r"(timed?\s*out|deadline exceeded|active_deadline|request timeout|\b504\b)",
    re.IGNORECASE,
)
MALFORMED_RE = re.compile(
    r"(invalid json|jsondecodeerror|schema.*repair|malformed|unexpected eof|missing review_result)",
    re.IGNORECASE,
)
PROVIDER_ERR_RE = re.compile(
    r"(region not permitted|unauthorized|invalid api key|service unavailable|bad gateway|"
    r"connection refused|connection reset|dns|tls|provider error|"
    r"\b(?:http|status)[ =:]+(?:401|403|500|502|503)\b)",
    re.IGNORECASE,
)

SEVERITY_ORDER = {
    "CRITICAL": 0,
    "HIGH": 1,
    "MEDIUM": 2,
    "LOW": 3,
    "INFO": 4,
}
SEVERITY_BADGE = {
    "CRITICAL": "P0 · CRITICAL",
    "HIGH": "P1 · HIGH",
    "MEDIUM": "P2 · MEDIUM",
    "LOW": "P3 · LOW",
    "INFO": "P4 · INFO",
}

FAILURE_LABELS_RU = {
    "STALE_ALIAS": "Дрейф алиаса или метаданных каталога OpenCode Go (`STALE_ALIAS`)",
    "CATALOG_UNAVAILABLE": "Не удалось проверить каталог OpenCode Go (`CATALOG_UNAVAILABLE`)",
    "CONFIG_GUARD_FAILED": "Нарушены защитные настройки конфига Sych (`CONFIG_GUARD_FAILED`)",
    "UNSUPPORTED_MAX_EFFORT": "Профиль `reasoning_effort: max` не поддерживается бинарником или провайдером (`UNSUPPORTED_MAX_EFFORT`)",
    "QUOTA_OR_RATE_LIMITED": "Квота OpenCode Go исчерпана или сработал лимит запросов 429 (`QUOTA_OR_RATE_LIMITED`)",
    "PROVIDER_ERROR": "Ошибка или недоступность провайдера моделей (`PROVIDER_ERROR`)",
    "TIMEOUT": "Превышен лимит времени анализа или ожидания ответа (`TIMEOUT`)",
    "MALFORMED_RESPONSE": "Некорректный или повреждённый ответ / отчёт Sych (`MALFORMED_RESPONSE`)",
    "SYCH_FAILED": "Сбой выполнения Sych (`SYCH_FAILED`)",
}


class PublishError(RuntimeError):
    pass


class ReviewFailure(RuntimeError):
    """Structured, redacted failure from pre-flight, Sych execution, or report loading."""

    def __init__(
        self,
        stop_reason: str,
        summary_ru: str,
        *,
        detail: str = "",
        exit_code: int = 1,
        run_dir: Path | None = None,
    ) -> None:
        super().__init__(summary_ru)
        self.stop_reason = stop_reason
        self.summary_ru = summary_ru
        self.detail = redact_sensitive(detail)
        self.exit_code = exit_code
        self.run_dir = run_dir


@dataclass(frozen=True)
class ProfileConfigSpec:
    profile: str
    provider: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    overage_disabled: bool | None = None
    wait_for_usage_reset: bool | None = None
    fallback_chains_empty: bool | None = None


@dataclass(frozen=True)
class RuntimeMeta:
    requested_profile: str
    requested_model: str | None = None
    requested_effort: str | None = None
    catalog_canonical_id: str | None = None
    catalog_release_date: str | None = None
    catalog_checked: bool = False
    overage_disabled: bool | None = None
    ephemeral_state: bool = False


@dataclass
class FileDiff:
    filename: str
    previous_filename: str | None
    status: str
    # line number -> hunk index (0-based)
    right_lines: dict[int, int]
    left_lines: dict[int, int]


@dataclass
class InlinePlan:
    finding: dict[str, Any]
    fingerprint: str
    path: str
    side: str  # "RIGHT" or "LEFT"
    start_line: int
    end_line: int
    body: str


def redact_sensitive(text: str) -> str:
    """Strip credentials, tokens, and env secrets before any log or PR comment."""
    if not text:
        return ""
    cleaned = text
    for env_key in ("SYCH_OPENCODE_GO_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val and len(val) >= 6:
            cleaned = cleaned.replace(val, "[REDACTED]")
    for pattern in SECRET_PATTERNS:
        if pattern.groups:
            cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
        else:
            cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _unquote_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def read_profile_spec(config_path: Path, profile_name: str) -> ProfileConfigSpec:
    """Parse minimal requested profile & safety flags from sych-ci.yaml (stdlib only)."""
    text = config_path.read_text(encoding="utf-8")
    section: str | None = None
    sub_section: str | None = None
    sub_indent: int | None = None
    entry_indent: int | None = None
    field_indent: int | None = None
    current_provider: str | None = None
    current_profile: str | None = None

    providers: dict[str, dict[str, str]] = {}
    profiles: dict[str, dict[str, str]] = {}
    fallback_chains: dict[str, str] = {}
    wait_for_reset: bool | None = None
    in_chains = False
    chains_indent: int | None = None

    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()

        if indent == 0:
            section = stripped[:-1] if stripped.endswith(":") else None
            sub_section = None
            sub_indent = None
            entry_indent = None
            field_indent = None
            current_provider = None
            current_profile = None
            in_chains = False
            chains_indent = None
            continue
        if section != "models":
            continue

        if sub_indent is None or indent <= sub_indent:
            if stripped.endswith(":"):
                sub_section = stripped[:-1]
                sub_indent = indent
                entry_indent = None
                field_indent = None
                current_provider = None
                current_profile = None
                in_chains = False
                chains_indent = None
            continue

        if sub_section in ("providers", "profiles"):
            if entry_indent is None or indent <= entry_indent:
                if stripped.endswith(":"):
                    entry_indent = indent
                    field_indent = None
                    name = stripped[:-1]
                    if sub_section == "providers":
                        current_provider = name
                        providers[name] = {}
                    else:
                        current_profile = name
                        profiles[name] = {}
                continue
            if field_indent is None:
                field_indent = indent
            if indent == field_indent and ":" in stripped:
                k, v = stripped.split(":", 1)
                if sub_section == "providers" and current_provider:
                    providers[current_provider][k.strip()] = _unquote_yaml_scalar(v)
                elif sub_section == "profiles" and current_profile:
                    profiles[current_profile][k.strip()] = _unquote_yaml_scalar(v)
        elif sub_section == "fallback":
            if entry_indent is None or indent <= entry_indent:
                entry_indent = indent
                in_chains = False
                chains_indent = None
                if stripped.startswith("chains:"):
                    rest = stripped[len("chains:") :].strip()
                    if rest:
                        fallback_chains["__inline__"] = rest
                    else:
                        in_chains = True
                        chains_indent = indent
                elif ":" in stripped:
                    k, v = stripped.split(":", 1)
                    if k.strip() == "wait_for_usage_reset":
                        wait_for_reset = _unquote_yaml_scalar(v).lower() == "true"
            elif in_chains and chains_indent is not None and indent > chains_indent:
                if ":" in stripped:
                    k, v = stripped.split(":", 1)
                    key = k.strip()
                    val = v.strip()
                    if key in ("profiles", "roles", "providers") and field_indent in (None, indent):
                        field_indent = indent
                        fallback_chains[key] = val
                    else:
                        fallback_chains[f"__nested_{indent}_{key}"] = val or "nonempty"
                else:
                    fallback_chains[f"__item_{indent}"] = stripped

    prof = profiles.get(profile_name) or {}
    provider_name = prof.get("provider")
    if provider_name is None and profile_name == "roles" and "opencode_go" in providers:
        provider_name = "opencode_go"
    prov = providers.get(provider_name or "") or {}
    overage_raw = prov.get("overage_disabled")
    overage_disabled = (
        overage_raw.lower() == "true" if isinstance(overage_raw, str) else None
    )
    chains_empty = (
        all(bool(re.fullmatch(r"\{\s*\}|\[\s*\]", v)) for v in fallback_chains.values())
        if fallback_chains
        else None
    )
    return ProfileConfigSpec(
        profile=profile_name,
        provider=provider_name,
        model=prof.get("model"),
        reasoning_effort=prof.get("reasoning_effort"),
        overage_disabled=overage_disabled,
        wait_for_usage_reset=wait_for_reset,
        fallback_chains_empty=chains_empty,
    )


def verify_preflight(
    config_path: str | None,
    models: str,
    *,
    check_catalog: bool,
    enforce_config_guards: bool = True,
) -> RuntimeMeta:
    """Enforce fail-closed no-overage, zero-fallback, and optional OpenCode Go catalog checks."""
    ephemeral_state = (
        os.environ.get("GITHUB_ACTIONS") == "true"
        or "/tmp/" in os.environ.get("SYCH_DATABASE_URL", "")
        or "runner_temp" in os.environ.get("SYCH_DATABASE_URL", "").lower()
    )
    spec: ProfileConfigSpec | None = None
    if config_path and enforce_config_guards:
        cfg_file = Path(config_path)
        if not cfg_file.is_file():
            raise ReviewFailure(
                "CONFIG_GUARD_FAILED",
                f"Файл конфигурации Sych `{config_path}` не найден.",
                exit_code=2,
            )
        spec = read_profile_spec(cfg_file, models)
        if spec.provider is None:
            raise ReviewFailure(
                "CONFIG_GUARD_FAILED",
                f"Не удалось распознать профиль `{models}` или его провайдера в `{config_path}` (fail-closed).",
                exit_code=2,
            )
        if spec.provider == "opencode_go":
            if spec.overage_disabled is not True:
                raise ReviewFailure(
                    "CONFIG_GUARD_FAILED",
                    "Провайдер `opencode_go` должен иметь `overage_disabled: true` (перерасход запрещён).",
                    exit_code=2,
                )
            if spec.fallback_chains_empty is not True:
                raise ReviewFailure(
                    "CONFIG_GUARD_FAILED",
                    "Автоматические цепочки fallback запрещены политикой Q6/Q10 (`models.fallback.chains` должны быть явно пусты).",
                    exit_code=2,
                )
            if spec.wait_for_usage_reset is not False:
                raise ReviewFailure(
                    "CONFIG_GUARD_FAILED",
                    "`wait_for_usage_reset: false` обязательно для `opencode_go` (нет циклов ожидания квоты).",
                    exit_code=2,
                )
    elif config_path:
        cfg_file = Path(config_path)
        if cfg_file.is_file():
            try:
                spec = read_profile_spec(cfg_file, models)
            except (OSError, UnicodeDecodeError):
                spec = None

    canonical_id: str | None = None
    release_date: str | None = None
    catalog_checked = False
    if check_catalog:
        try:
            import sych_q5_probe as q5  # lazy import so standalone usage stays minimal
        except ImportError as exc:
            raise ReviewFailure(
                "CATALOG_UNAVAILABLE",
                "Не удалось загрузить модуль проверки каталога `sych_q5_probe`.",
                detail=str(exc),
                exit_code=2,
            ) from exc
        try:
            items = q5.fetch_catalog()
        except Exception as exc:  # noqa: BLE001 — fail closed on any network/JSON error
            raise ReviewFailure(
                "CATALOG_UNAVAILABLE",
                "Не удалось получить каталог OpenCode Go перед запуском ревью (fail-closed).",
                detail=str(exc),
                exit_code=2,
            ) from exc
        try:
            verified = q5.verify_deepseek_catalog(items)
        except Exception as exc:  # noqa: BLE001 — alias/price/effort/privacy drift
            raise ReviewFailure(
                "STALE_ALIAS",
                "Каталог OpenCode Go не прошёл проверку алиаса/цен/effort DeepSeek 1214; ревью остановлено без вызова модели.",
                detail=str(exc),
                exit_code=2,
            ) from exc
        canonical_id = str(verified.get("canonical_id") or "")
        release_date = str(verified.get("release_date") or "")
        catalog_checked = True
        if spec and spec.model and spec.model != verified.get("id"):
            raise ReviewFailure(
                "STALE_ALIAS",
                f"Запрошенная модель `{spec.model}` не совпадает с подтверждённым ID каталога `{verified.get('id')}`.",
                exit_code=2,
            )

    return RuntimeMeta(
        requested_profile=models,
        requested_model=spec.model if spec else None,
        requested_effort=spec.reasoning_effort if spec else None,
        catalog_canonical_id=canonical_id,
        catalog_release_date=release_date,
        catalog_checked=catalog_checked,
        overage_disabled=spec.overage_disabled if spec else None,
        ephemeral_state=ephemeral_state,
    )


def classify_sych_failure(returncode: int, stderr_text: str) -> tuple[str, str]:
    """Map Sych exit status and redacted stderr into a clear Russian stop reason."""
    cleaned = redact_sensitive(stderr_text)
    if UNSUPPORTED_MAX_RE.search(cleaned):
        return (
            "UNSUPPORTED_MAX_EFFORT",
            "Запущенный бинарник или адаптер Sych не поддерживает `reasoning_effort: max`. Скрытое понижение effort запрещено.",
        )
    if QUOTA_429_RE.search(cleaned):
        return (
            "QUOTA_OR_RATE_LIMITED",
            "OpenCode Go вернул ошибку квоты или лимита запросов (HTTP 429/402). Повторы ограничены, авто-фолбэк и перерасход отключены.",
        )
    if TIMEOUT_RE.search(cleaned):
        return (
            "TIMEOUT",
            "Превышено время ожидания ответа модели или общий дедлайн анализа.",
        )
    if MALFORMED_RE.search(cleaned):
        return (
            "MALFORMED_RESPONSE",
            "Модель вернула некорректный структурированный ответ или отчёт Sych повреждён.",
        )
    if PROVIDER_ERR_RE.search(cleaned) or returncode in (3, 4):
        return (
            "PROVIDER_ERROR",
            f"Провайдер моделей недоступен или отклонил запрос (`sych review` завершился с кодом {returncode}).",
        )
    return (
        "SYCH_FAILED",
        f"`sych review` завершился с кодом {returncode} без готового отчёта.",
    )


class GitHubClient:
    def __init__(self, token: str, api_base: str = "https://api.github.com") -> None:
        self.token = token
        self.api_base = api_base.rstrip("/")

    def request(
        self,
        method: str,
        path_or_url: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        url = (
            path_or_url
            if path_or_url.startswith(("https://", "http://"))
            else f"{self.api_base}{path_or_url}"
        )
        if not url.startswith(f"{self.api_base}/"):
            raise PublishError(f"Refusing request outside GitHub API base: {url}")
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sych-pr-review/1",
        }
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw) if raw.strip() else None
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, parsed
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            try:
                parsed_err = json.loads(body)
            except json.JSONDecodeError:
                parsed_err = {"message": body}
            return err.code, {k.lower(): v for k, v in err.headers.items()}, parsed_err

    def get_paginated(self, path: str, max_pages: int = 30) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        sep = "&" if "?" in path else "?"
        url: str | None = f"{path}{sep}per_page=100"
        pages = 0
        while url and pages < max_pages:
            status, headers, data = self.request("GET", url)
            if status >= 400:
                raise PublishError(f"GitHub GET {url} failed ({status}): {data}")
            if not isinstance(data, list):
                raise PublishError(f"Expected list from {url}, got {type(data).__name__}")
            results.extend(data)
            url = parse_next_link(headers.get("link", ""))
            pages += 1
        return results

    def get_json(self, path: str) -> dict[str, Any]:
        status, _, data = self.request("GET", path)
        if status >= 400 or not isinstance(data, dict):
            raise PublishError(f"GitHub GET {path} failed ({status}): {data}")
        return data

    def current_login(self) -> str | None:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            return "github-actions[bot]"
        status, _, data = self.request("GET", "/user")
        if status == 200 and isinstance(data, dict):
            login = data.get("login")
            if isinstance(login, str):
                return login
        return None


def parse_next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        pieces = part.strip().split(";")
        if len(pieces) >= 2 and any(p.strip() == 'rel="next"' for p in pieces[1:]):
            link = pieces[0].strip()
            if link.startswith("<") and link.endswith(">"):
                return link[1:-1]
    return None


def parse_diff_patch(patch: str) -> tuple[dict[int, int], dict[int, int]]:
    """Return (right_lines, left_lines) mapping line number -> hunk index."""
    right_lines: dict[int, int] = {}
    left_lines: dict[int, int] = {}
    if not patch:
        return right_lines, left_lines

    hunk_idx = -1
    old_line = 0
    new_line = 0
    for raw in patch.splitlines():
        m = HUNK_RE.match(raw)
        if m:
            hunk_idx += 1
            old_line = int(m.group(1))
            new_line = int(m.group(3))
            continue
        if hunk_idx < 0:
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            right_lines[new_line] = hunk_idx
            new_line += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            left_lines[old_line] = hunk_idx
            old_line += 1
        elif raw.startswith(" "):
            left_lines[old_line] = hunk_idx
            right_lines[new_line] = hunk_idx
            old_line += 1
            new_line += 1
        # Lines starting with '\' (e.g. "\ No newline at end of file") do not advance line numbers.
    return right_lines, left_lines


def build_diff_index(files: list[dict[str, Any]]) -> tuple[dict[str, FileDiff], dict[str, FileDiff]]:
    by_new: dict[str, FileDiff] = {}
    by_old: dict[str, FileDiff] = {}
    for f in files:
        filename = f.get("filename")
        if not isinstance(filename, str):
            continue
        prev = f.get("previous_filename") if isinstance(f.get("previous_filename"), str) else None
        status = str(f.get("status", "modified"))
        right_lines, left_lines = parse_diff_patch(str(f.get("patch") or ""))
        diff = FileDiff(
            filename=filename,
            previous_filename=prev,
            status=status,
            right_lines=right_lines,
            left_lines=left_lines,
        )
        by_new[filename] = diff
        by_old[prev or filename] = diff
    return by_new, by_old


def neutralize_prose(text: str) -> str:
    """Prevent model/repo text from rendering raw HTML or pinging @mentions on GitHub."""
    cleaned = text.replace("\r\n", "\n").strip()
    parts = re.split(r"(`[^`\n]*`)", cleaned)
    for idx in range(0, len(parts), 2):
        seg = parts[idx].replace("<", "&lt;").replace(">", "&gt;")
        seg = MENTION_RE.sub(lambda m: f"`@{m.group(1)}`", seg)
        parts[idx] = seg
    return "".join(parts)


def fenced_block(code: str, lang: str = "") -> str:
    longest = 0
    for match in re.finditer(r"`+", code):
        longest = max(longest, len(match.group(0)))
    fence = "`" * max(3, longest + 1)
    body = code.rstrip("\n")
    return f"{fence}{lang}\n{body}\n{fence}"


def resolve_token() -> str:
    for env_name in ("GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    try:
        out = subprocess.check_output(
            ["gh", "auth", "token"],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
        if out:
            return out
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise PublishError(
            "Не найден GitHub-токен: задай GH_TOKEN/GITHUB_TOKEN или авторизуйся через `gh auth login`."
        ) from exc
    raise PublishError("Не найден GitHub-токен.")


def detect_repo(explicit: str | None) -> str:
    if explicit:
        return explicit.strip()
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_repo:
        return env_repo
    try:
        remote = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise PublishError("Не удалось определить OWNER/REPO: передай `--repo OWNER/REPO`.") from exc

    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote)
    if not m:
        raise PublishError(f"Не удалось извлечь OWNER/REPO из origin `{remote}`.")
    return m.group(1)


def detect_pr_number(explicit: int | None) -> int:
    if explicit is not None:
        return explicit
    try:
        out = subprocess.check_output(
            ["gh", "pr", "view", "--json", "number"],
            text=True,
            stderr=subprocess.PIPE,
        )
        num = json.loads(out).get("number")
        if isinstance(num, int):
            return num
    except (FileNotFoundError, subprocess.CalledProcessError, json.JSONDecodeError):
        pass
    raise PublishError("Укажи номер PR аргументом (например: `scripts/sych-pr-review.py 12`).")


def strip_hash_prefix(sha: Any) -> str:
    if not isinstance(sha, str) or not sha:
        return ""
    for prefix in ("sha1:", "sha256:"):
        if sha.startswith(prefix):
            return sha[len(prefix) :]
    return sha


def run_sych_review(
    sych_bin: str,
    repo: str,
    pr_number: int,
    config: str | None,
    models: str,
    semantic: str,
    out_dir: Path,
    *,
    timeout: int = DEFAULT_REVIEW_TIMEOUT_SECONDS,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in out_dir.iterdir() if p.is_dir()}

    cmd = [
        sych_bin,
        "review",
        f"{repo}#{pr_number}",
        "--models",
        models,
        "--semantic",
        semantic,
        "--out-dir",
        str(out_dir),
    ]
    if config:
        cmd.extend(["--config", config])

    print(f"[sych-pr-review] Running: {' '.join(cmd)}", file=sys.stderr)
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stderr_raw = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else str(exc.stderr or "")
        )
        timeout_stderr = redact_sensitive(stderr_raw)
        if timeout_stderr.strip():
            print(timeout_stderr.rstrip(), file=sys.stderr)
        raise ReviewFailure(
            "TIMEOUT",
            f"`sych review` превысил таймаут запуска ({timeout} с) и был остановлен.",
            detail=stderr_raw,
            exit_code=124,
        ) from exc

    stderr_text = redact_sensitive(
        proc.stderr.decode("utf-8", errors="replace")
        if isinstance(proc.stderr, bytes)
        else str(proc.stderr or "")
    )
    if stderr_text.strip():
        print(stderr_text.rstrip(), file=sys.stderr)

    after_dirs = [p for p in out_dir.iterdir() if p.is_dir()]
    new_dirs = [p for p in after_dirs if p.name not in before]

    if proc.returncode != 0:
        stop_reason, summary_ru = classify_sych_failure(proc.returncode, stderr_text)
        failed_run_dir = max(new_dirs, key=lambda p: p.stat().st_mtime) if new_dirs else None
        raise ReviewFailure(
            stop_reason,
            summary_ru,
            detail=stderr_text,
            exit_code=proc.returncode,
            run_dir=failed_run_dir,
        )

    candidates = new_dirs or after_dirs
    run_dir = max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None

    if run_dir is None:
        raise ReviewFailure(
            "MALFORMED_RESPONSE",
            f"В каталоге `{out_dir}` не найдена папка отчёта Sych.",
            exit_code=1,
        )

    review_json = run_dir / "review.json"
    if not review_json.is_file():
        raise ReviewFailure(
            "MALFORMED_RESPONSE",
            f"Файл `{review_json.name}` отсутствует в каталоге отчёта Sych.",
            exit_code=1,
            run_dir=run_dir,
        )
    return run_dir


def resolve_anchor(
    finding: dict[str, Any],
    by_new: dict[str, FileDiff],
    by_old: dict[str, FileDiff],
) -> tuple[str, str, int, int] | None:
    """Return (github_path, github_side, start_line, end_line) if an anchor sits in the PR diff."""
    anchors = finding.get("anchors") or []
    for anchor in anchors:
        if not isinstance(anchor, dict):
            continue
        path = anchor.get("path")
        side = anchor.get("side")
        start_line = anchor.get("start_line")
        end_line = anchor.get("end_line")
        if (
            not isinstance(path, str)
            or not isinstance(start_line, int)
            or not isinstance(end_line, int)
            or start_line < 1
            or end_line < start_line
        ):
            continue

        if side == "HEAD":
            fdiff = by_new.get(path)
            if not fdiff:
                continue
            h_start = fdiff.right_lines.get(start_line)
            h_end = fdiff.right_lines.get(end_line)
            if h_end is None:
                continue
            # Multi-line comment requires start and end in the same hunk; otherwise anchor end_line.
            if h_start is None or h_start != h_end:
                return (fdiff.filename, "RIGHT", end_line, end_line)
            return (fdiff.filename, "RIGHT", start_line, end_line)

        if side == "DIFF_BASE":
            fdiff = by_old.get(path) or by_new.get(path)
            if not fdiff:
                continue
            h_start = fdiff.left_lines.get(start_line)
            h_end = fdiff.left_lines.get(end_line)
            if h_end is None:
                continue
            gh_path = fdiff.filename
            if h_start is None or h_start != h_end:
                return (gh_path, "LEFT", end_line, end_line)
            return (gh_path, "LEFT", start_line, end_line)

    return None


def extract_triggering_conditions(finding: dict[str, Any]) -> list[str]:
    raw = finding.get("triggering_conditions")
    if isinstance(raw, str):
        raw = [raw]
    elif not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        compact = " ".join(line.strip() for line in item.splitlines() if line.strip())
        if compact:
            out.append(neutralize_prose(compact))
    return out


def _safe_code_token(value: str) -> str:
    return value.replace("`", "").replace("\r", "").replace("\n", "").strip()


def format_inline_body(finding: dict[str, Any], lang: str, anchor: tuple[str, str, int, int]) -> str:
    sev = str(finding.get("severity", "INFO"))
    badge = SEVERITY_BADGE.get(sev, sev)
    title = neutralize_prose(str(finding.get("title", "")))
    rule_id = finding.get("rule_id")
    rule_tag = f" (`{rule_id}`)" if isinstance(rule_id, str) and rule_id else ""
    fp = str(finding.get("fingerprint") or finding.get("id") or "unknown")

    lines = [
        f"<!-- sych:inline:{fp} -->",
        f"**[{badge}]** {title}{rule_tag}",
        "",
        neutralize_prose(str(finding.get("explanation", ""))),
    ]

    conditions = extract_triggering_conditions(finding)
    if conditions:
        label = "Условия срабатывания" if lang == "ru" else "Triggering conditions"
        if len(conditions) == 1:
            lines.extend(["", f"**{label}:** {conditions[0]}"])
        else:
            lines.extend(["", f"**{label}:**", *(f"- {c}" for c in conditions)])

    consequence = str(finding.get("consequence") or "").strip()
    if consequence:
        label = "Последствие" if lang == "ru" else "Consequence"
        lines.extend(["", f"**{label}:** {neutralize_prose(consequence)}"])

    action = str(finding.get("suggested_action") or "").strip()
    if action:
        label = "Рекомендация" if lang == "ru" else "Suggested action"
        lines.extend(["", f"**{label}:** {neutralize_prose(action)}"])

    suggested = finding.get("suggested_change")
    if isinstance(suggested, dict):
        code_ref = suggested.get("code")
        replacement = suggested.get("replacement")
        if isinstance(code_ref, dict) and isinstance(replacement, str):
            gh_path, gh_side, a_start, a_end = anchor
            exact_match = (
                gh_side == "RIGHT"
                and code_ref.get("side") == "HEAD"
                and code_ref.get("path") == gh_path
                and code_ref.get("start_line") == a_start
                and code_ref.get("end_line") == a_end
                and "```" not in replacement
            )
            if exact_match:
                lines.extend(["", "```suggestion", replacement.rstrip("\n"), "```"])
            else:
                label = "Предлагаемое изменение" if lang == "ru" else "Suggested change"
                lines.extend(["", f"**{label}:**", fenced_block(replacement)])

    return "\n".join(lines).strip()


def format_anchor_short(finding: dict[str, Any]) -> str:
    anchors = finding.get("anchors") or []
    if not anchors or not isinstance(anchors[0], dict):
        return "—"
    a = anchors[0]
    path = a.get("path", "?")
    s = a.get("start_line")
    e = a.get("end_line")
    if isinstance(s, int) and isinstance(e, int):
        span = f"{s}" if s == e else f"{s}-{e}"
        return f"`{path}:{span}`"
    return f"`{path}`"


def render_failure_summary(
    *,
    stop_reason: str,
    summary_ru: str,
    head_sha: str,
    target_ref: str,
    runtime_meta: RuntimeMeta | None = None,
    detail: str = "",
) -> str:
    """Render a clear, sanitized Russian PR status comment when Sych stops before review.json."""
    short_head = head_sha[:10] if head_sha else "?"
    reason_label = FAILURE_LABELS_RU.get(stop_reason, f"`{stop_reason}`")
    lines = [
        SUMMARY_MARKER,
        f"## Sych: ревью `{short_head}` не завершено",
        "",
        f"- **Статус:** ❌ Остановлено — {reason_label}",
        "- **Покрытие:** ❌ Недоступно (`UNAVAILABLE`)",
        f"- **База:** `{_safe_code_token(target_ref or 'main')}` | **Режим:** рекомендательный (`advisory`), без авто-фолбэка и без перерасхода",
    ]
    if runtime_meta is not None:
        req_model = _safe_code_token(runtime_meta.requested_model or runtime_meta.requested_profile)
        req_effort = _safe_code_token(runtime_meta.requested_effort or "default")
        if runtime_meta.catalog_checked and runtime_meta.catalog_canonical_id:
            cat_info = (
                f"каталог подтверждён (`{_safe_code_token(runtime_meta.catalog_canonical_id)}`, "
                f"релиз `{_safe_code_token(runtime_meta.catalog_release_date or '?')}`)"
            )
        elif runtime_meta.catalog_checked:
            cat_info = "каталог проверен"
        else:
            cat_info = "каталог не проверялся / не подтверждён"
        lines.append(
            f"- **Модель и effort:** запрошено `{req_model}` (effort: `{req_effort}`), {cat_info}"
        )
    lines.append("- **Токены:** недоступно (отчёт не сформирован)")
    run_url = github_actions_run_url()
    if run_url:
        lines.append(f"- **Запуск CI:** [Логи запуска]({run_url})")

    lines.extend(
        [
            "",
            "> ⚠️ **Покрытие недоступно:** изменения не проверены Sych; отсутствие замечаний не означает их отсутствие.",
            "",
            f"**Причина остановки:** {neutralize_prose(redact_sensitive(summary_ru))}",
        ]
    )
    if detail.strip():
        first_line = " ".join(redact_sensitive(detail).strip().splitlines()[:3])[:400]
        if first_line:
            lines.extend(["", f"**Диагностика (обезличенно):** `{_safe_code_token(first_line)}`"])

    footer_note = "stop_reason: `" + _safe_code_token(stop_reason) + "`"
    if runtime_meta and runtime_meta.ephemeral_state:
        footer_note += " · state: ephemeral runner SQLite (месячный лимит контролируется провайдером при `overage_disabled: true`)"
    lines.extend(["", "---", f"<sub>{footer_note}</sub>"])
    return "\n".join(lines).strip() + "\n"


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.isascii() and s.isdigit():
            return int(s)
    return None


def _detect_missing_usage_warning(result: dict[str, Any], ru: bool) -> str | None:
    raw_usage = result.get("usage_summary")
    if not isinstance(raw_usage, dict):
        return (
            "Учёт токенов отсутствует (`usage_summary` не передан в отчёте) — расход не подтверждён."
            if ru
            else "Token usage missing (`usage_summary` absent) — spend unverified."
        )
    raw_unk_usage = raw_usage.get("unknown_usage_attempts")
    unknown_usage = 0 if raw_unk_usage is None else _safe_int(raw_unk_usage)
    cost_obj = raw_usage.get("cost") if isinstance(raw_usage.get("cost"), dict) else {}
    raw_unk_cost = cost_obj.get("unknown_cost_attempts")
    unknown_cost = 0 if raw_unk_cost is None else _safe_int(raw_unk_cost)
    attempts = _safe_int(raw_usage.get("model_attempts"))
    in_tok = _safe_int(raw_usage.get("input_tokens"))
    out_tok = _safe_int(raw_usage.get("output_tokens"))
    if (
        attempts is None
        or in_tok is None
        or out_tok is None
        or unknown_usage is None
        or unknown_cost is None
    ):
        return (
            "Некорректный формат счётчиков использования в отчёте — расход не подтверждён."
            if ru
            else "Malformed usage counters in report — spend unverified."
        )
    if unknown_usage > 0 or unknown_cost > 0 or (attempts > 0 and in_tok == 0 and out_tok == 0):
        return (
            f"Неполный учёт токенов/стоимости (попыток без usage: `{unknown_usage}`, без cost: `{unknown_cost}`)."
            if ru
            else f"Incomplete token/cost accounting (unknown usage attempts: `{unknown_usage}`, unknown cost: `{unknown_cost}`)."
        )
    return None


def render_summary(
    result: dict[str, Any],
    head_sha: str,
    target_ref: str,
    placements: dict[str, str],
    failed_inline_ids: set[str],
    policy: dict[str, Any] | None = None,
    runtime_meta: RuntimeMeta | None = None,
) -> str:
    lang = str(result.get("language") or "ru")
    ru = lang == "ru"

    rec = str(result.get("recommendation", "UNKNOWN"))
    cov = str(result.get("coverage", "UNKNOWN"))
    outcome = str(result.get("execution_outcome", "UNKNOWN"))
    short_head = head_sha[:10] if head_sha else "?"

    rec_label = {
        "ATTENTION_REQUIRED": "⚠️ Требует внимания (`ATTENTION_REQUIRED`)" if ru else "⚠️ Attention required (`ATTENTION_REQUIRED`)",
        "NEEDS_EVIDENCE": "🔍 Нужны дополнительные данные (`NEEDS_EVIDENCE`)" if ru else "🔍 Needs evidence (`NEEDS_EVIDENCE`)",
        "NO_BLOCKING_FINDINGS_IN_SCOPE": "✅ Блокирующих проблем в проверенной области не найдено" if ru else "✅ No blocking findings in scope",
    }.get(rec, f"`{rec}`")

    cov_label = {
        "COMPLETE_FOR_SCOPE": "Полное (`COMPLETE_FOR_SCOPE`)" if ru else "Complete (`COMPLETE_FOR_SCOPE`)",
        "PARTIAL": "⚠️ Частичное (`PARTIAL`)" if ru else "⚠️ Partial (`PARTIAL`)",
        "UNAVAILABLE": "❌ Недоступно (`UNAVAILABLE`)" if ru else "❌ Unavailable (`UNAVAILABLE`)",
    }.get(cov, f"`{cov}`")

    lines: list[str] = [
        SUMMARY_MARKER,
        f"## Sych: ревью `{short_head}`" if ru else f"## Sych review (`{short_head}`)",
        "",
        f"- **Вердикт:** {rec_label}" if ru else f"- **Recommendation:** {rec_label}",
        f"- **Покрытие:** {cov_label}" if ru else f"- **Coverage:** {cov_label}",
        f"- **Статус выполнения:** `{outcome}` | **База:** `{target_ref or 'main'}`"
        if ru
        else f"- **Execution outcome:** `{outcome}` | **Target:** `{target_ref or 'main'}`",
    ]

    prov = result.get("provenance") or {}
    adapters_list = [str(a) for a in (prov.get("model_adapters") or [])]
    if runtime_meta is not None:
        req_model = _safe_code_token(runtime_meta.requested_model or runtime_meta.requested_profile)
        req_effort = _safe_code_token(runtime_meta.requested_effort or "default")
        verified_adapters = _safe_code_token(", ".join(adapters_list) or "—")
        cat_tag = ""
        if runtime_meta.catalog_checked and runtime_meta.catalog_canonical_id:
            cat_tag = f" → `{_safe_code_token(runtime_meta.catalog_canonical_id)}`"
        if runtime_meta.requested_effort:
            effort_note = (
                " (провайдер не возвращает эхо effort)"
                if ru
                else " (provider does not echo effort)"
            )
        else:
            effort_note = ""
        lines.append(
            f"- **Маршрут:** запрошено `{req_model}` (effort: `{req_effort}`{effort_note}) | фактически: `{verified_adapters}`{cat_tag}"
            if ru
            else f"- **Route:** requested `{req_model}` (effort: `{req_effort}`{effort_note}) | actual: `{verified_adapters}`{cat_tag}"
        )
        expected_prefix = f"{runtime_meta.requested_profile}:"
        if adapters_list and any(not a.startswith(expected_prefix) for a in adapters_list):
            lines.append(
                "> ⚠️ **Предупреждение маршрутизации:** фактический адаптер не совпадает с запрошенным профилем!"
                if ru
                else "> ⚠️ **Routing warning:** actual adapter does not match requested profile!"
            )

    run_url = github_actions_run_url()
    if run_url:
        link_text = "Логи запуска и HTML-отчёт в артефактах" if ru else "Workflow run & HTML report artifact"
        lines.append(f"- **Запуск CI:** [{link_text}]({run_url})" if ru else f"- **CI run:** [{link_text}]({run_url})")

    if cov != "COMPLETE_FOR_SCOPE" or outcome != "PLAN_EXECUTED":
        if outcome != "PLAN_EXECUTED":
            stop_note = (
                f" Причина остановки: `{_safe_code_token(outcome)}`."
                if ru
                else f" Stop reason: `{_safe_code_token(outcome)}`."
            )
        else:
            stop_note = ""
        lines.extend(
            [
                "",
                (
                    f"> ⚠️ **Покрытие неполное:** отсутствие замечаний в непроверенных частях не означает, что там нет проблем.{stop_note}"
                    if ru
                    else f"> ⚠️ **Partial coverage:** unreviewed code or skipped checks are not proven clean.{stop_note}"
                ),
            ]
        )

    usage_warn = _detect_missing_usage_warning(result, ru)
    if usage_warn:
        lines.extend(["", f"> ℹ️ **Учёт использования:** {usage_warn}" if ru else f"> ℹ️ **Usage accounting:** {usage_warn}"])

    all_findings: list[dict[str, Any]] = [
        f for f in (result.get("findings") or []) if isinstance(f, dict) and f.get("lifecycle") == "OPEN"
    ]
    major = [f for f in all_findings if f.get("category") in ("DEFECT", "RULE_VIOLATION")]
    minor = [f for f in all_findings if f.get("category") not in ("DEFECT", "RULE_VIOLATION")]

    major.sort(key=lambda f: (SEVERITY_ORDER.get(str(f.get("severity")), 9), str(f.get("fingerprint", ""))))
    minor.sort(key=lambda f: (SEVERITY_ORDER.get(str(f.get("severity")), 9), str(f.get("fingerprint", ""))))

    lines.extend(["", "### Проблемы (дефекты и нарушения правил)" if ru else "### Findings (defects & rule violations)"])
    if not major:
        lines.append("Открытых дефектов и нарушений правил не найдено." if ru else "No open defects or rule violations.")
    else:
        header = (
            "| # | Важность | Проблема | Место | Где показано |"
            if ru
            else "| # | Severity | Issue | Location | Placement |"
        )
        lines.extend(["", header, "|---:|---|---|---|---|"])
        for idx, f in enumerate(major, 1):
            fid = str(f.get("id", idx))
            sev = SEVERITY_BADGE.get(str(f.get("severity", "INFO")), str(f.get("severity", "")))
            title = neutralize_prose(str(f.get("title", ""))).replace("|", "\\|")
            loc = format_anchor_short(f)
            where = placements.get(fid, "в сводке" if ru else "in summary")
            if fid in failed_inline_ids:
                where = "в сводке (GitHub отклонил inline-позицию)" if ru else "in summary (inline rejected)"
            lines.append(f"| {idx} | `{sev}` | {title} | {loc} | {where} |")

        summary_only = [
            f
            for f in major
            if placements.get(str(f.get("id", "")), "").startswith(("в сводке", "in summary"))
            or str(f.get("id", "")) in failed_inline_ids
        ]
        if summary_only:
            lines.extend(["", "#### Подробности замечаний вне inline" if ru else "#### Details for summary-only findings"])
            for f in summary_only:
                sev = SEVERITY_BADGE.get(str(f.get("severity", "INFO")), str(f.get("severity", "")))
                title = neutralize_prose(str(f.get("title", "")))
                loc = format_anchor_short(f)
                lines.append(f"- **`[{sev}]` {title}** ({loc})")
                expl = neutralize_prose(str(f.get("explanation", "")))
                if expl:
                    lines.append(f"  - {expl}")
                conditions = extract_triggering_conditions(f)
                if conditions:
                    lbl = "Условия срабатывания" if ru else "Triggering conditions"
                    lines.append(f"  - **{lbl}:** {'; '.join(conditions)}")
                action = neutralize_prose(str(f.get("suggested_action", "")))
                if action:
                    lbl = "Рекомендация" if ru else "Action"
                    lines.append(f"  - **{lbl}:** {action}")

    # Obligations that are VIOLATED or UNKNOWN
    obligations = [o for o in (result.get("obligations") or []) if isinstance(o, dict)]
    open_obligations = [o for o in obligations if o.get("status") in ("VIOLATED", "UNKNOWN")]
    if open_obligations:
        lines.extend(["", "### Обязательные проверки (`VIOLATED` / `UNKNOWN`)" if ru else "### Obligations (`VIOLATED` / `UNKNOWN`)"])
        for o in open_obligations:
            req_tag = ("обязательно" if ru else "required") if o.get("required") else ("опционально" if ru else "optional")
            reason = f" — `{o['reason_code']}`" if o.get("reason_code") else ""
            q = neutralize_prose(str(o.get("question", "")))
            lines.append(f"- **`{o.get('rule_id')}`** (`{o.get('status')}`, {req_tag}{reason}): {q}")

    unresolved = [q for q in (result.get("unresolved_questions") or []) if isinstance(q, (str, dict))]
    excluded = [e for e in (result.get("excluded_or_unreviewed") or []) if isinstance(e, (str, dict))]
    if unresolved or excluded:
        lines.extend(["", "<details>", f"<summary>{'Пробелы покрытия и открытые вопросы' if ru else 'Coverage gaps & open questions'} ({len(unresolved) + len(excluded)})</summary>", ""])
        for q in unresolved[:30]:
            if isinstance(q, dict):
                txt = neutralize_prose(str(q.get("question") or q.get("message") or json.dumps(q, ensure_ascii=False)))
            else:
                txt = neutralize_prose(str(q))
            lines.append(f"- {txt}")
        for e in excluded[:30]:
            if isinstance(e, dict):
                p = e.get("path", "?")
                r = e.get("reason_code") or e.get("reason") or ""
                lines.append(f"- `{p}` ({neutralize_prose(str(r))})")
            else:
                lines.append(f"- {neutralize_prose(str(e))}")
        lines.extend(["", "</details>"])

    if minor:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>{'Улучшения и мелкие замечания' if ru else 'Improvements & nits'} ({len(minor)})</summary>",
                "",
            ]
        )
        for f in minor[:30]:
            sev = str(f.get("severity", "LOW"))
            cat = str(f.get("category", "NIT"))
            title = neutralize_prose(str(f.get("title", "")))
            loc = format_anchor_short(f)
            expl = neutralize_prose(str(f.get("explanation", "")))
            lines.append(f"- **`[{sev}/{cat}]` {title}** ({loc}): {expl}")
        lines.extend(["", "</details>"])

    usage = result.get("usage_summary")
    usage_dict = usage if isinstance(usage, dict) else {}
    engine_v = _safe_code_token(str(prov.get("engine_version", "sych")))
    adapters = _safe_code_token(", ".join(adapters_list) or "—")
    footer_parts = [
        f"`{engine_v}`",
        f"adapters: `{adapters}`",
    ]
    if isinstance(usage, dict):
        attempts = _safe_code_token(str(usage_dict.get("model_attempts", 0)))
        in_tok = _safe_code_token(str(usage_dict.get("input_tokens", 0)))
        out_tok = _safe_code_token(str(usage_dict.get("output_tokens", 0)))
        reas_val = _safe_int(usage_dict.get("reasoning_tokens"))
        tok_str = f"tokens: `{in_tok}` in / `{out_tok}` out"
        if reas_val is not None and reas_val > 0:
            tok_str += f" (`{reas_val}` reas)"
        footer_parts.extend([f"attempts: `{attempts}`", tok_str])
    else:
        footer_parts.append("usage: `unavailable`")

    if isinstance(policy, dict):
        source = policy.get("source")
        p_commit = _safe_code_token(
            strip_hash_prefix(source.get("commit") if isinstance(source, dict) else None)
        )
        r_hash = _safe_code_token(strip_hash_prefix(policy.get("rules_hash")))
        if p_commit:
            footer_parts.append(f"policy: `{p_commit[:10]}`")
        if r_hash:
            footer_parts.append(f"rules: `{r_hash[:12]}`")
    if runtime_meta and runtime_meta.ephemeral_state:
        footer_parts.append("budget: per-run/provider (`ephemeral SQLite`)")
    run_id = _safe_code_token(str(result.get("run_id", "?")))
    footer_parts.append(f"run `{run_id}`")
    lines.extend(
        [
            "",
            "---",
            f"<sub>{' · '.join(footer_parts)}</sub>",
        ]
    )

    body = "\n".join(lines).strip() + "\n"
    if len(body) > GITHUB_COMMENT_LIMIT:
        note = (
            "\n\n*(Отчёт сокращён из-за лимита размера комментария GitHub — полная версия в артефакте `report.html`.)*\n"
            if ru
            else "\n\n*(Truncated to fit GitHub comment limit — see full `report.html` artifact.)*\n"
        )
        body = body[: GITHUB_COMMENT_LIMIT - len(note)] + note
    return body


def github_actions_run_url() -> str | None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return None
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def react_to_comment(gh: GitHubClient, repo: str, comment_id: int, content: str) -> None:
    status, _, data = gh.request(
        "POST",
        f"/repos/{repo}/issues/comments/{comment_id}/reactions",
        {"content": content},
    )
    if status >= 400:
        print(f"[sych-pr-review] Warning: reaction `{content}` failed ({status}): {data}", file=sys.stderr)


def post_inline_comments(
    gh: GitHubClient,
    repo: str,
    pr_number: int,
    head_sha: str,
    plans: list[InlinePlan],
) -> set[str]:
    """Post planned inline comments; return set of finding IDs whose inline placement failed."""
    if not plans:
        return set()

    review_comments: list[dict[str, Any]] = []
    for p in plans:
        item: dict[str, Any] = {
            "path": p.path,
            "side": p.side,
            "line": p.end_line,
            "body": p.body,
        }
        if p.start_line < p.end_line:
            item["start_line"] = p.start_line
            item["start_side"] = p.side
        review_comments.append(item)

    status, _, data = gh.request(
        "POST",
        f"/repos/{repo}/pulls/{pr_number}/reviews",
        {
            "commit_id": head_sha,
            "event": "COMMENT",
            "body": "",
            "comments": review_comments,
        },
    )
    if status < 300:
        print(f"[sych-pr-review] Posted {len(plans)} inline comment(s) in one review.", file=sys.stderr)
        return set()

    if status != 422:
        raise PublishError(f"GitHub PR review creation failed ({status}): {data}")

    # Batch rejected due to an anchor; retry each inline comment individually.
    print("[sych-pr-review] Batch review returned 422; falling back to single comments.", file=sys.stderr)
    failed: set[str] = set()
    for p in plans:
        payload: dict[str, Any] = {
            "commit_id": head_sha,
            "path": p.path,
            "side": p.side,
            "line": p.end_line,
            "body": p.body,
        }
        if p.start_line < p.end_line:
            payload["start_line"] = p.start_line
            payload["start_side"] = p.side
        st, _, err_data = gh.request("POST", f"/repos/{repo}/pulls/{pr_number}/comments", payload)
        if st >= 300:
            print(
                f"[sych-pr-review] Inline rejected ({st}) for {p.path}:{p.end_line}: {err_data}",
                file=sys.stderr,
            )
            failed.add(str(p.finding.get("id", "")))
    return failed


def upsert_summary_comment(gh: GitHubClient, repo: str, pr_number: int, body: str) -> None:
    comments = gh.get_paginated(f"/repos/{repo}/issues/{pr_number}/comments")
    actor = gh.current_login()
    existing_id: int | None = None
    for c in comments:
        c_body = str(c.get("body") or "")
        if SUMMARY_MARKER not in c_body:
            continue
        user_login = (c.get("user") or {}).get("login")
        if actor and user_login and user_login != actor:
            continue
        cid = c.get("id")
        if isinstance(cid, int):
            existing_id = cid
            break

    if existing_id is not None:
        status, _, data = gh.request(
            "PATCH",
            f"/repos/{repo}/issues/comments/{existing_id}",
            {"body": body},
        )
        if status >= 300:
            raise PublishError(f"Failed to update summary comment {existing_id} ({status}): {data}")
        print(f"[sych-pr-review] Updated summary comment #{existing_id}.", file=sys.stderr)
    else:
        status, _, data = gh.request(
            "POST",
            f"/repos/{repo}/issues/{pr_number}/comments",
            {"body": body},
        )
        if status >= 300:
            raise PublishError(f"Failed to create summary comment ({status}): {data}")
        cid = data.get("id") if isinstance(data, dict) else "?"
        print(f"[sych-pr-review] Created summary comment #{cid}.", file=sys.stderr)


def collect_existing_inline_fingerprints(gh: GitHubClient, repo: str, pr_number: int) -> set[str]:
    comments = gh.get_paginated(f"/repos/{repo}/pulls/{pr_number}/comments")
    found: set[str] = set()
    for c in comments:
        body = str(c.get("body") or "")
        for m in INLINE_MARKER_RE.finditer(body):
            found.add(m.group(1))
    return found


def write_github_output(key: str, value: str) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def _safe_pr_head_and_base(gh: GitHubClient, repo: str, pr_number: int) -> tuple[str, str]:
    try:
        pr_info = gh.get_json(f"/repos/{repo}/pulls/{pr_number}")
        head = str((pr_info.get("head") or {}).get("sha") or "")
        base = str((pr_info.get("base") or {}).get("ref") or "main")
        return head, base
    except PublishError:
        return "", "main"


def _handle_review_failure(
    exc: ReviewFailure,
    *,
    gh: GitHubClient,
    repo: str,
    pr_number: int,
    dry_run: bool,
    runtime_meta: RuntimeMeta | None,
    run_dir_written: bool = False,
) -> int:
    if exc.run_dir is not None and not run_dir_written:
        write_github_output("run_dir", str(exc.run_dir))
    head_sha, target_ref = _safe_pr_head_and_base(gh, repo, pr_number)
    body = render_failure_summary(
        stop_reason=exc.stop_reason,
        summary_ru=exc.summary_ru,
        head_sha=head_sha,
        target_ref=target_ref,
        runtime_meta=runtime_meta,
        detail=exc.detail,
    )
    if dry_run:
        print("=== FAILURE SUMMARY (DRY RUN) ===")
        print(body)
    else:
        try:
            upsert_summary_comment(gh, repo, pr_number, body)
        except PublishError as pub_exc:
            print(
                f"[sych-pr-review] Warning: failed to publish failure status comment: {redact_sensitive(str(pub_exc))}",
                file=sys.stderr,
            )
    return exc.exit_code or 1


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _default_timeout_from_env() -> int:
    raw = os.environ.get("SYCH_REVIEW_TIMEOUT", "").strip()
    if raw.isascii() and raw.isdigit() and int(raw) > 0:
        return int(raw)
    return DEFAULT_REVIEW_TIMEOUT_SECONDS


def _positive_int(raw: str) -> int:
    s = raw.strip()
    if not (s.isascii() and s.isdigit() and int(s) > 0):
        raise argparse.ArgumentTypeError(f"должно быть положительным целым числом, получено: {raw!r}")
    return int(s)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Запускает Sych на PR GitHub и публикует summary + inline-комментарии.",
    )
    parser.add_argument("pr", nargs="?", type=int, help="Номер Pull Request (если не указан — берётся из текущей ветки через gh).")
    parser.add_argument("--repo", help="Репозиторий OWNER/REPO (по умолчанию из GITHUB_REPOSITORY или git origin).")
    parser.add_argument("--config", help="Путь к sych.yaml (по умолчанию локальный ~/.config/sych/sych.yaml).")
    parser.add_argument("--models", default="cheap_go", help="Профиль моделей Sych (по умолчанию: cheap_go).")
    parser.add_argument("--semantic", choices=("on", "off"), default="on", help="Включить/отключить LSP и линтеры Sych.")
    parser.add_argument("--out-dir", default=".sych-output", help="Каталог для бандла отчётов Sych.")
    parser.add_argument("--max-inline", type=int, default=8, help="Максимум новых inline-комментариев за прогон (по умолчанию: 8).")
    parser.add_argument("--from-json", help="Не запускать Sych, а опубликовать уже готовый review.json.")
    parser.add_argument("--dry-run", action="store_true", help="Показать summary и план inline-комментариев без публикации на GitHub.")
    parser.add_argument("--no-inline", action="store_true", help="Публиковать только summary-комментарий, без inline.")
    parser.add_argument("--comment-id", type=int, help="ID комментария /sych для добавления реакции.")
    parser.add_argument("--sych-bin", default="sych", help="Имя или путь к бинарнику sych.")
    parser.add_argument(
        "--check-catalog",
        action="store_true",
        default=_env_truthy("SYCH_CHECK_CATALOG"),
        help="Проверить живой каталог OpenCode Go (alias drift, цены, effort, ZDR) перед запуском Sych (также включается через SYCH_CHECK_CATALOG=1).",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_int,
        default=_default_timeout_from_env(),
        help=f"Максимальное время работы `sych review` в секундах (по умолчанию: SYCH_REVIEW_TIMEOUT или {DEFAULT_REVIEW_TIMEOUT_SECONDS}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    repo = detect_repo(args.repo)
    pr_number = detect_pr_number(args.pr)
    token = resolve_token()
    gh = GitHubClient(token)

    if args.comment_id and not args.dry_run:
        react_to_comment(gh, repo, args.comment_id, "eyes")

    runtime_meta: RuntimeMeta | None = None
    run_dir_written = False
    try:
        if args.from_json:
            review_json_path = Path(args.from_json)
            run_dir = review_json_path.parent
            # --from-json publishes an existing report; never fail on local --config guards.
            if args.check_catalog or args.config:
                runtime_meta = verify_preflight(
                    args.config,
                    args.models,
                    check_catalog=args.check_catalog,
                    enforce_config_guards=False,
                )
        else:
            runtime_meta = verify_preflight(
                args.config, args.models, check_catalog=args.check_catalog
            )
            run_dir = run_sych_review(
                sych_bin=args.sych_bin,
                repo=repo,
                pr_number=pr_number,
                config=args.config,
                models=args.models,
                semantic=args.semantic,
                out_dir=Path(args.out_dir),
                timeout=args.timeout,
            )
            review_json_path = run_dir / "review.json"
            write_github_output("run_dir", str(run_dir))
            run_dir_written = True

        try:
            raw_report = json.loads(review_json_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReviewFailure(
                "MALFORMED_RESPONSE",
                f"Не удалось прочитать JSON-отчёт `{review_json_path.name}`.",
                detail=str(exc),
                exit_code=1,
                run_dir=run_dir,
            ) from exc

        if not isinstance(raw_report, dict):
            raise ReviewFailure(
                "MALFORMED_RESPONSE",
                "Корневой объект `review.json` не является JSON-объектом.",
                exit_code=1,
                run_dir=run_dir,
            )
        if "review_result" in raw_report:
            report = raw_report
            result = raw_report["review_result"]
        else:
            report = {}
            result = raw_report
        if not isinstance(result, dict):
            raise ReviewFailure(
                "MALFORMED_RESPONSE",
                "Поле `review_result` в отчёте Sych отсутствует или повреждено.",
                exit_code=1,
                run_dir=run_dir,
            )
    except KeyboardInterrupt:
        # PR cancellation (SIGTERM/SIGINT): exit cleanly without corrupting PR comments.
        print("[sych-pr-review] Cancelled before publication; leaving PR comments intact.", file=sys.stderr)
        return 130
    except ReviewFailure as exc:
        return _handle_review_failure(
            exc,
            gh=gh,
            repo=repo,
            pr_number=pr_number,
            dry_run=args.dry_run,
            runtime_meta=runtime_meta,
            run_dir_written=run_dir_written,
        )

    lang = str(result.get("language") or "ru")
    ru = lang == "ru"

    snapshot = report.get("snapshot")
    head_sha = strip_hash_prefix(snapshot.get("head") if isinstance(snapshot, dict) else None)
    target_ref = str(snapshot.get("target_ref") or "") if isinstance(snapshot, dict) else ""

    # Read live PR metadata & diff hunks from GitHub so inline positions are exact.
    pr_info = gh.get_json(f"/repos/{repo}/pulls/{pr_number}")
    if not head_sha:
        head_sha = str((pr_info.get("head") or {}).get("sha") or "")
    if not target_ref:
        target_ref = str((pr_info.get("base") or {}).get("ref") or "main")

    pr_files = gh.get_paginated(f"/repos/{repo}/pulls/{pr_number}/files")
    by_new, by_old = build_diff_index(pr_files)
    existing_fps = collect_existing_inline_fingerprints(gh, repo, pr_number)

    open_major = [
        f
        for f in (result.get("findings") or [])
        if isinstance(f, dict)
        and f.get("lifecycle") == "OPEN"
        and f.get("category") in ("DEFECT", "RULE_VIOLATION")
    ]
    open_major.sort(
        key=lambda f: (SEVERITY_ORDER.get(str(f.get("severity")), 9), str(f.get("fingerprint", "")))
    )

    plans: list[InlinePlan] = []
    placements: dict[str, str] = {}
    for f in open_major:
        fid = str(f.get("id", ""))
        fp = str(f.get("fingerprint") or fid or "unknown")
        if args.no_inline:
            placements[fid] = "в сводке (inline отключён)" if ru else "in summary (inline disabled)"
            continue
        if fp in existing_fps:
            placements[fid] = "inline (уже опубликован)" if ru else "inline (already posted)"
            continue
        if len(plans) >= max(0, args.max_inline):
            placements[fid] = f"в сводке (лимит {args.max_inline} inline)" if ru else f"in summary ({args.max_inline} inline cap)"
            continue
        anchor = resolve_anchor(f, by_new, by_old)
        if anchor is None:
            placements[fid] = "в сводке (вне diff PR)" if ru else "in summary (outside PR diff)"
            continue
        gh_path, gh_side, s_line, e_line = anchor
        body = format_inline_body(f, lang, anchor)
        plans.append(
            InlinePlan(
                finding=f,
                fingerprint=fp,
                path=gh_path,
                side=gh_side,
                start_line=s_line,
                end_line=e_line,
                body=body,
            )
        )
        placements[fid] = "inline"

    policy = report.get("policy") if isinstance(report.get("policy"), dict) else None

    if args.dry_run:
        summary = render_summary(
            result,
            head_sha,
            target_ref,
            placements,
            set(),
            policy=policy,
            runtime_meta=runtime_meta,
        )
        print("=== SUMMARY ===")
        print(summary)
        print(f"=== PLANNED INLINE COMMENTS ({len(plans)}) ===")
        for p in plans:
            span = f"{p.start_line}-{p.end_line}" if p.start_line != p.end_line else f"{p.end_line}"
            print(f"\n--- {p.path}:{span} ({p.side}) ---")
            print(p.body)
        return 0

    failed_inline = post_inline_comments(gh, repo, pr_number, head_sha, plans)
    summary = render_summary(
        result,
        head_sha,
        target_ref,
        placements,
        failed_inline,
        policy=policy,
        runtime_meta=runtime_meta,
    )
    upsert_summary_comment(gh, repo, pr_number, summary)

    if args.comment_id:
        react_to_comment(gh, repo, args.comment_id, "rocket")

    report_html = run_dir / "report.html"
    if report_html.is_file():
        print(f"[sych-pr-review] HTML report: {report_html}", file=sys.stderr)
    return 0


def _sigterm_to_interrupt(signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _sigterm_to_interrupt)
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("[sych-pr-review] Cancelled before publication; leaving PR comments intact.", file=sys.stderr)
        sys.exit(130)
    except PublishError as exc:
        print(f"[sych-pr-review] ERROR: {redact_sensitive(str(exc))}", file=sys.stderr)
        sys.exit(1)
