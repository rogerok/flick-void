"""Check committed rows outside the application's connection pool."""

import os
import subprocess
from pathlib import Path


project = Path(__file__).resolve().parent
for command in (
    ["flick", "fmt", "--check"],
    ["flick", "install", "--locked", "--offline"],
    ["flick", "build", "--offline", "--warnings-as-errors"],
    ["dist/flick-main"],
):
    subprocess.run(command, cwd=project, check=True, timeout=120)

observed = subprocess.check_output(
    [
        "docker", "exec", os.environ["PG_CONTAINER"], "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
        "-U", os.environ["PGUSER"], "-d", os.environ["PGDATABASE"],
        "-c", "select id from entries order by id",
    ],
    text=True,
    timeout=10,
).splitlines()
if observed != ["2", "4"]:
    raise AssertionError(f"expected only outer writes after savepoint and commit failures: {observed}")
print("OK composed migrations, deferred commit failure and nested rollback")
