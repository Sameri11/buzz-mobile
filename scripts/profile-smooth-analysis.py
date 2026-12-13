#!/usr/bin/env python3
"""Trace one analysis-only Smooth Bazel pass in a fresh output base after its warm leg."""

import argparse
import importlib.util
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
WARM = runpy.run_path(str(ROOT / "scripts/run-android-warm-benchmark.py"))
CACHE = runpy.run_path(str(ROOT / "scripts/run-android-repository-cache.py"))


def load_timing():
    path = pathlib.Path(os.environ["SMOOTH_HARNESS_ROOT"]) / "ci/benchmark/timing.py"
    spec = importlib.util.spec_from_file_location("smooth_frozen_timing", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace-dir", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    trace_dir = args.trace_dir.resolve()
    trace_dir.mkdir(parents=True, exist_ok=True)
    timing = load_timing()
    state = timing.state_load()
    if state.get("status") != "passed" or state["identity"]["engine"] != "bazel":
        raise SystemExit("the warm Smooth Bazel leg must pass before its analysis-only pass")
    # bazel_argv reads the remote-cache policy from the active state, as in the warm leg.
    timing._ACTIVE_STATE = state
    env = timing.job_env("bazel", state)
    tree = pathlib.Path(state["tree"])
    rc = timing.ROOT / "remote-cache.bazelrc"
    with tempfile.TemporaryDirectory(prefix="smooth-analysis-", dir=os.environ["RUNNER_TEMP"]) as scratch:
        root = pathlib.Path(scratch)
        output_base, repo_cache, bep = root / "output", root / "repositories", root / "bep.json"
        argv = timing.bazel_argv(tree, "build", env, bep=bep, output_base=output_base, repository_cache=repo_cache,
                                 extra=(f"--profile={trace_dir / 'profile.json.gz'}", *WARM["trace_flags"](trace_dir),
                                        "--nobuild"))
        try:
            started = time.monotonic()
            with (trace_dir / "console.log").open("wb") as log:
                result = subprocess.run(argv, cwd=tree, env=env, stdout=log, stderr=subprocess.STDOUT)
            seconds = time.monotonic() - started
        finally:
            rc.unlink(missing_ok=True)
            if output_base.exists():
                subprocess.run([argv[0], "--nosystem_rc", "--nohome_rc", "--noworkspace_rc",
                                f"--output_base={output_base}", "shutdown"], cwd=tree, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=120)
                CACHE["remove_tree"](output_base)
            if repo_cache.exists():
                CACHE["remove_tree"](repo_cache)
        if result.returncode:
            raise SystemExit(f"Smooth analysis-only pass failed with exit {result.returncode}")
        WARM["retain_build_metrics"](bep, trace_dir / "build-metrics.json")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"app": "smooth", "engine": "bazel", "analysis_only": True,
                                       "build_seconds": seconds}, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
