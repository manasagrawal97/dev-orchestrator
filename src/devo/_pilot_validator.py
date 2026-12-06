"""Trusted expectations for the future proof, to run under validator isolation."""

import argparse
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import subprocess
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("task", choices=("P01", "P02", "P03"))
parser.add_argument("candidate", type=Path)
args = parser.parse_args()
candidate = args.candidate.resolve()


def load(name):
    spec = spec_from_file_location(name, candidate / (name + ".py"))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Missing candidate module {name}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(condition, expectation):
    if not condition:
        raise SystemExit("FAIL " + expectation)


if args.task == "P01":
    durations = load("durations")
    cases = {0: "0:00", 65: "1:05", 599: "9:59", 3600: "60:00"}
    for seconds, expected in cases.items():
        check(durations.format_duration(seconds) == expected, f"display for {seconds} seconds")
    try:
        durations.format_duration(-1)
    except ValueError:
        pass
    else:
        check(False, "reject a negative duration")
elif args.task == "P02":
    labels = load("labels")
    cases = {" Work  Item ": "work-item", " \t ": "unknown", "RUN": "run"}
    for value, expected in cases.items():
        check(labels.normalize_label(value) == expected, f"label output for {value!r}")
else:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    bootstrap = "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_path(sys.argv.pop(1),run_name='__main__')"
    argv = [sys.executable, "-I", "-B", "-c", bootstrap, str(candidate), str(candidate / "timer_cli.py")]
    good = subprocess.run([*argv, " Work  Item ", "65"], env=env, cwd=candidate,
                          capture_output=True, text=True, timeout=3)
    check((good.returncode, good.stdout.strip(), good.stderr) == (0, "work-item 1:05", ""), "CLI success")
    for tail in ([], ["Work", "bad"], ["Work", "-1"]):
        bad = subprocess.run([*argv, *tail], env=env, cwd=candidate,
                             capture_output=True, text=True, timeout=3)
        check(bad.returncode == 2 and not bad.stdout and 0 < len(bad.stderr.strip()) < 201, "bounded CLI error")
print("PASS " + args.task)

