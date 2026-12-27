"""Q7: narrow Flick 0.5.0 VM report selector. No network, archive or executable input."""

import json
from collections import Counter
from dataclasses import dataclass

from sych_eval import digest

MAX_BYTES = 16 * 1024
MAX_AGE = 300
# Fixed public inventory, not discovered from the tested head or its report.
ROSTER = tuple(
    "Void.PolicyTest > Void.Policy P01-P04 core guarantees > " + name
    for name in (
        "P01: owner with found resource receives Granted carrying a Permit for that resource",
        "P02: non-owner with found resource receives Denied with the policy reason",
        "P03: missing parent always yields Missing MissingParent regardless of policy decision",
        "P04: missing resource inside existing parent always yields Missing MissingResource",
        "custom policy function and decide work without HTTP or session effects",
        "owner shortcut supports BigInt identities and Permit equality tracks the resource",
        "owner policy works without Show on ID or denial reason",
    )
)


@dataclass(frozen=True)
class Selection:
    """Current request from the trusted controller; only source heads are eligible."""

    head: str
    run: int
    attempt: int = 1
    repository: str = "rogerok/flick-void"
    workflow: str = ".github/workflows/ci.yml"
    workflow_digest: str = "278c3f7d2b6834344dd6536be3e44bc032c631a61f3d9af96ab83aa258acf142"
    event: str = "pull_request"
    job: str = "verify"
    checkout: str = "SOURCE_HEAD"
    target: str = "vm"
    runtime: str = "engine"
    toolchain: str = "flick 0.5.0"
    features: tuple[str, ...] = ("void-policy", "forbid-only", "warnings-as-errors", "offline", "seed=211")
    artifact: str = "void-policy-vm.json"


@dataclass(frozen=True)
class Receipt:
    """Out-of-band producer metadata, never parsed from the artifact."""

    selection: Selection
    tested_oid: str
    completed: int
    sha256: str
    exit_code: int
    status: str = "completed"


@dataclass(frozen=True)
class Decision:
    summary: str
    facts: dict | None = None
    manifest: dict | None = None


def gap(reason):
    return Decision(f"Offline CI: UNKNOWN ({reason}); no import, not a clean result.")


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def outcomes(raw):
    # Nine containers in a normal report. Even brackets in diagnostic strings
    # consume this conservative budget, before entering the recursive decoder.
    if raw.count(b"{") + raw.count(b"[") > 64:
        raise ValueError
    report = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(report, dict) or set(report) - {"seed", "tests", "passed", "failed", "skipped"}:
        raise ValueError
    if type(report.get("seed")) is not int or report["seed"] != 211:
        raise ValueError
    rows = report.get("tests")
    if not isinstance(rows, list) or len(rows) != len(ROSTER):
        raise ValueError
    statuses = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("name") not in ROSTER:
            raise ValueError
        status = row.get("status")
        keys = {"name", "status"}
        if status == "failed":
            keys.update(("place", "kind", "message"))
        if status not in ("passed", "failed", "skipped") or set(row) != keys:
            raise ValueError
        if not all(isinstance(v, str) for v in row.values()):
            raise ValueError
        statuses[row["name"]] = status
    if len(statuses) != len(ROSTER):
        raise ValueError
    counts = Counter(statuses.values())
    for key in ("passed", "failed", "skipped"):
        value = report.get(key, 0 if key == "skipped" else None)
        if type(value) is not int or value != counts[key]:
            raise ValueError
    return statuses, counts


def select(current: Selection, receipt: Receipt | None, raw: bytes | None, *, now: int) -> Decision:
    if receipt is None:
        return gap("missing")
    if (
        receipt.selection != current
        or current.checkout != "SOURCE_HEAD"
        or receipt.tested_oid != current.head
    ):
        return gap("selection mismatch")
    if current != Selection(current.head, current.run, current.attempt):
        return gap("unsupported producer")
    if receipt.status != "completed":
        known = ("pending", "skipped", "partial", "cancelled")
        return gap(receipt.status if receipt.status in known else "incomplete")
    if not 0 <= now - receipt.completed <= MAX_AGE:
        return gap("stale time")
    if raw is None:
        return gap("missing artifact")
    if len(raw) > MAX_BYTES:
        return gap("oversized")
    if digest(raw) != receipt.sha256:
        return gap("artifact digest mismatch")
    try:
        statuses, counts = outcomes(raw)
    except ValueError:
        return gap("malformed report or incomplete inventory")
    if receipt.exit_code != int(counts["failed"] > 0):
        return gap("inconsistent exit status")

    s = current
    target = f"{s.target}/{s.runtime}"
    job = f"offline:{s.repository}/{s.run}/{s.attempt}/{s.job}"
    summary = (
        f"Offline CI simulation: AUTHOR_CLAIM only; passed={counts['passed']} "
        f"failed={counts['failed']} skipped={counts['skipped']}. No assertion coverage inferred.\n\n"
        f"`{job} {s.event} {s.workflow}@sha256:{s.workflow_digest} {s.checkout} {s.head} "
        f"{target} {s.toolchain} {','.join(s.features)} unix={receipt.completed} "
        f"{s.artifact} sha256:{receipt.sha256}`"
    )
    tests = [
        {"name": name, "suite": "void-policy", "status": statuses[name].upper()}
        for name in ROSTER
    ]
    facts = {"schema_version": 1, "commands": [], "tests": tests}
    manifest = {
        "schema_version": 1,
        "job": job,
        "tested_oid": receipt.tested_oid,
        "toolchain": s.toolchain,
        "target": target,
        "features": list(s.features),
    }
    return Decision(summary, facts, manifest)
