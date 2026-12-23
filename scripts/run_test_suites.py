# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Run all offline test suites, a few at a time. Exit code 1 when one fails.

    python3 -B scripts/run_test_suites.py
    python3 -B scripts/run_test_suites.py --python 3.8

--python runs the suites that need only Python and requests on that version of Python.
It needs uv, and so does the suite of the home server, which uses NumPy and ONNX Runtime.
uv downloads what is missing. Only the output of a failed suite is shown.
"""

import argparse
import ast
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
UV = ["uv", "run", "--no-project", "--python"]
REQUESTS = ["--with", "requests==2.32.4"]
# As in subsync-server/requirements.txt and its Dockerfile.
SERVER = ["3.12", "--with", "numpy==1.26.4", "--with", "onnxruntime==1.22.1"]
SERVER_SUITE = "test_subsync_lan.py"
# These test files of the computer or the server, not of the add-on in Kodi.
NOT_IN_KODI = {
    SERVER_SUITE,
    "test_subsync_device.py",
    "test_subsync_docker.py",
    "test_subsync_package.py",
}
RANDOM_FILMS = "test_subsync_random_films.py"
# By far the longest suite, so each of its test classes runs on its own.
PLAYER_SUITE = "test_subsync_player.py"
# It measures real speeds and deadlines, so it runs before the others, not beside them.
TIMED_SUITE = "test_subsync_native.py"
JOBS = 3  # suites at a time, so that the computer stays usable
TIMEOUT = 900  # seconds for one suite
# Some modules are loaded by no suite above, so read all of them with this version.
SYNTAX = """
import ast, pathlib, sys
root = pathlib.Path(sys.argv[1])
paths = [*root.glob("addons/*/*.py"), *root.glob("scripts/test_*.py")]
if not paths:
    sys.exit("no files")
for path in paths:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    # Python 3.8 takes "with (a, b):" for one tuple and fails only when it runs.
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            if any(isinstance(item.context_expr, ast.Tuple) for item in node.items):
                sys.exit(f"{path}:{node.lineno}: with (a, b)")
"""


def test_classes(path):
    """Names of the test classes in a file, also of those that somebody adds later."""
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    return [
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and any(getattr(item, "name", "").startswith("test") for item in node.body)
    ]


def suites(version):
    """Return {name: command}. version: of Python, None for the one that runs this."""
    found = sorted(path.name for path in SCRIPTS.glob("test_subsync_*.py"))
    commands = {}
    for name in found:
        path = str(SCRIPTS / name)
        if version is None:
            python = [sys.executable]
            if name == SERVER_SUITE:
                python = [*UV, *SERVER, "python3"]
            commands[name] = [*python, "-B", path]
        elif name not in NOT_IN_KODI:
            commands[name] = [*UV, version, *REQUESTS, "python3", "-B", path]
            if name == RANDOM_FILMS:
                commands[name] += ["--films", "10"]
    player = commands.pop(PLAYER_SUITE)
    for name in test_classes(SCRIPTS / PLAYER_SUITE):
        commands[f"{PLAYER_SUITE} {name}"] = [*player, name]
    if version is not None:
        python = [*UV, version, "python3", "-B"]
        commands["syntax"] = [*python, "-c", SYNTAX, str(SCRIPTS.parent)]
    return commands


def run(command):
    """Return whether the suite passed, its seconds and its output."""
    began = time.monotonic()
    try:
        done = subprocess.run(
            command,
            cwd=SCRIPTS.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=TIMEOUT,
            check=False,
        )
        passed, output = done.returncode == 0, done.stdout
    except subprocess.TimeoutExpired as error:
        passed, output = False, (error.stdout or b"") + b"\nout of time"
    return passed, time.monotonic() - began, output.decode("utf-8", "replace")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--python", metavar="VERSION", help="for example 3.8 or 3.14")
    parser.add_argument(
        "--jobs", type=int, default=JOBS, help="suites at a time (default: %(default)s)"
    )
    args = parser.parse_args()
    version = args.python
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if not shutil.which("uv"):
        sys.exit("uv is missing, see https://docs.astral.sh/uv/")
    commands, failed = suites(version), []

    def report(name, passed, seconds, output):
        print(f"{'ok    ' if passed else 'FAILED'} {name} {seconds:.0f} s", flush=True)
        if not passed:
            failed.append(name)
            print(output, flush=True)

    report(TIMED_SUITE, *run(commands[TIMED_SUITE]))
    # The long player suites are the last ones in the list. Start with them.
    others = [name for name in reversed(list(commands)) if name != TIMED_SUITE]
    with ThreadPoolExecutor(args.jobs) as pool:
        jobs = {pool.submit(run, commands[name]): name for name in others}
        for job in as_completed(jobs):
            report(jobs[job], *job.result())
    print(f"{len(commands)} suites, {len(failed)} failed")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
