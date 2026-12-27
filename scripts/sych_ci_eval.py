"""Offline Q7 dry run: paired A1 reviews with and without a real Flick report."""

import argparse
import importlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import sych_ci as ci
import sych_eval as q2
from sych_eval import digest, git, require

# Only these public, documentation-only Q2 mutations may reach the VM producer.
HEADS = {
    "fault": "9c85a69a880d22337f9f3a901df3005485f68c41",
    "control": "ad22e8a616a8ddbc12a3c80a514d879d944cc4db",
}
PACKAGE = "packages/void-policy"


def prepare(work, env, case, variant):
    base, config = q2.snapshot(work, env)
    repo = work / "repo"
    path = repo / case["path"]
    source, target = q2.change(case, path.read_text(), variant)
    path.write_text(source)
    git(repo, "add", "--", case["path"], env=env)
    tree = git(repo, "write-tree", env=env).decode().strip()
    head = git(repo, "commit-tree", tree, "-p", base, "-m", "Change", env=env).decode().strip()
    require(head == HEADS[variant], "not the frozen A1 development head")
    git(repo, "update-ref", "HEAD", head, env=env)
    return config, target


def produce(work, env, run, head):
    # No PR checkout, test discovery, scripts or policy. Materialize only the
    # pinned package files in a different directory from either review.
    tested = git(work / "repo", "rev-parse", "HEAD", env=env).decode().strip()
    require(tested == head, "unexpected producer checkout")
    project = work / "producer"
    for name in ("flick.toml", "flick.lock", "src/Void/Policy.fl", "test/Void/PolicyTest.fl"):
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        repo, ref = (work / "repo", tested) if name.endswith(".fl") else (q2.ROOT, q2.BASE)
        path.write_bytes(git(repo, "show", f"{ref}:{PACKAGE}/{name}", env=env))
    workflow = git(q2.ROOT, "show", f"{q2.BASE}:.github/workflows/ci.yml", env=env)
    version = subprocess.check_output(["flick", "--version"], cwd=project, env=env, timeout=5)
    flags = ("forbid-only", "warnings-as-errors", "offline")
    seed = 211
    features = (Path(PACKAGE).name, *flags, f"seed={seed}")
    actual = ci.Selection(
        head,
        run,
        toolchain=version.decode().strip(),
        workflow_digest=digest(workflow),
        features=features,
    )
    require(actual == ci.Selection(head, run), "unexpected producer selection")
    cmd = [
        "flick",
        "test",
        *(f"--{flag}" for flag in flags),
        "--target",
        actual.target,
        "--vm-tier",
        actual.runtime,
        "--reporter",
        "json",
        "--seed",
        str(seed),
    ]
    with (work / actual.artifact).open("w+b") as stream:
        proc = subprocess.run(
            cmd, cwd=project, env=env, stdout=stream, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
        stream.seek(0)
        raw = stream.read(ci.MAX_BYTES + 1)
    return ci.Receipt(actual, tested, int(time.time()), digest(raw), proc.returncode), raw


def review(work, env, head, target, config, decision, arm):
    scratch = work / arm
    shutil.copytree(work / "repo", scratch / "repo")
    shutil.copyfile(work / "config.yaml", scratch / "config.yaml")
    cmd = ["sych", "review", "--repo", ".", "--base", q2.SOURCE_REF, "--head", head,
           "--policy-ref", q2.SOURCE_REF, "--config", "../config.yaml", "--models", "fake",
           "--semantic", "off", "--schema-lint", "off", "--format", "json"]
    if decision.facts:
        for name, value in (("facts", decision.facts), ("manifest", decision.manifest)):
            (scratch / f"{name}.json").write_text(json.dumps(value))
            cmd.extend([f"--ci-{name}", f"../{name}.json"])
    raw = subprocess.check_output(cmd, cwd=scratch / "repo", timeout=30, stderr=subprocess.PIPE,
                                  env={**env, "SYCH_DATABASE_URL": f"sqlite://{scratch}/sych.db"})
    data = json.loads(raw)
    checked = q2.checked_review(data, q2.SOURCE_REF, head, target, config)
    if decision.facts:
        (facts,) = data["ci_facts"]
        (evidence,) = data["evidence"]
        require(facts["manifest"] == decision.manifest and facts["origin"] is None
                and facts["format"] == "sych_manifest" and facts["tests"] == [
                    dict(row, file=None, message=None) for row in decision.facts["tests"]
                ], "CI import changed")
        require(evidence["trust_class"] == "AUTHOR_CLAIM" and evidence["validity"] == "VALID"
                and evidence["binding"]["tested_oid"] == "sha1:" + head,
                "unexpected provenance")
    else:
        require(not data["ci_facts"] and not data["evidence"], "unexpected external input")
    publisher = importlib.import_module("sych-pr-review")
    body = publisher.render_summary(data["review_result"], head, q2.SOURCE_REF, {}, set())
    require("PARTIAL" in body and "UNKNOWN" in body and head[:10] in body, "dry-run gaps lost")
    print(body, decision.summary, sep="\n")
    return checked["coverage"], checked["unknown"], checked["gaps"], checked["findings"]


def compare(case, variant, head):
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        env = {"PATH": os.environ["PATH"], "HOME": folder, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = "Review"
            env[f"GIT_{role}_EMAIL"] = "review@example.invalid"
            env[f"GIT_{role}_DATE"] = "2000-01-01T00:00:00Z"
        config, target = prepare(work, env, case, variant)
        run = time.time_ns()
        print(f"# A1 {variant}: no report")
        before = review(work, env, head, target, config, ci.gap("missing"), "without")
        try:
            receipt, raw = produce(work, env, run, head)
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            receipt = raw = None
        live = git(work / "repo", "rev-parse", "HEAD", env=env).decode().strip()
        decision = ci.select(ci.Selection(live, run), receipt, raw, now=int(time.time()))
        print(f"# A1 {variant}: report arm")
        after = review(work, env, head, target, config, decision, "with")
        require(before == after, "fake review outcome changed")
        return decision.facts is not None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", required=True)
    parser.parse_args()
    case = next(c for c in q2.load_cases() if c["split"] == "development" and c["id"] == "A1")
    require(case["path"] == f"{PACKAGE}/src/Void/Policy.fl", "wrong A1 file")
    results = [compare(case, variant, head) for variant, head in HEADS.items()]
    return int(not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
