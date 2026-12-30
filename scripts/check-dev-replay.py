#!/usr/bin/env python3
"""Exercise native Flick rebuild and live HTTP replay without editing the checkout."""

import asyncio
import os
import shutil
import signal
import tempfile
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASS = "replay: passed (LiveHttp)"
FAIL = "replay: failed (LiveHttp) at step 1"


async def expect_generation(output: asyncio.StreamReader, expected: str) -> None:
    # Wait for the child to exit before editing. A second replay from the same
    # process must fail the check, not masquerade as the next generation.
    results = []
    async with asyncio.timeout(90):
        while line := await output.readline():
            text = line.decode().strip()
            if text.startswith("replay:"):
                results.append(text)
            if "dev: the app ended with exit code 0; waiting for a change" in text:
                if results != [expected]:
                    raise RuntimeError(f"expected exactly one {expected!r}, got {results!r}")
                print(expected, flush=True)
                return
            if "FLICK-" in text or "dev: the app ended" in text:
                raise RuntimeError(text)
    raise RuntimeError("flick dev exited before completing the replay")


async def stop_watcher(proc: asyncio.subprocess.Process) -> None:
    # The compiled server can inherit the pipe even if the watcher exits first.
    for force in (False, True):
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif proc.returncode is None:
                proc.kill()
        try:
            async with asyncio.timeout(5):
                await proc.communicate()
            return
        except TimeoutError:
            if force:
                raise


async def check(root: Path) -> None:
    project = root / "tests/dev-replay"
    shutil.copytree(ROOT / "tests/dev-replay", project, ignore=shutil.ignore_patterns(".flick", "dist"))
    (root / "packages").symlink_to(ROOT / "packages", target_is_directory=True)
    handler = project / "src/Main.fl"
    original = handler.read_text(encoding="utf-8")
    edited = original.replace("status = Some 200", "status = Some 503")
    if edited == original:
        raise RuntimeError("missing health handler in dev-replay example")
    proc = await asyncio.create_subprocess_exec(
        "flick", "dev", "--project", str(project), "--target", "go", "--offline",
        cwd=root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=os.name == "posix",
    )
    try:
        assert proc.stdout is not None
        await expect_generation(proc.stdout, PASS)
        handler.write_text(edited, encoding="utf-8")
        await expect_generation(proc.stdout, FAIL)
        handler.write_text(original, encoding="utf-8")
        await expect_generation(proc.stdout, PASS)
    finally:
        await stop_watcher(proc)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="void-dev-") as temp:
        asyncio.run(check(Path(temp)))
