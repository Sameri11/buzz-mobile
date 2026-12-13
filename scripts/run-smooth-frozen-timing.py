#!/usr/bin/env python3
"""Run frozen Smooth timing entrypoints and retain raw Bazel diagnostics."""

import gzip
import importlib.util
import os
import pathlib
import runpy
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
HARNESS = pathlib.Path(os.environ["SMOOTH_HARNESS_ROOT"])
TIMING = HARNESS / "ci/benchmark/timing.py"
STAGING = pathlib.Path(os.environ["RUNNER_TEMP"]) / "smooth-diagnostics"
TRACE_DIR = pathlib.Path(os.environ["SMOOTH_TRACE_DIR"]).resolve() if os.environ.get("SMOOTH_TRACE_DIR") else None


def trace_builds(module, warm):
    flags = tuple(warm["trace_flags"](TRACE_DIR))
    bazel_argv = module.bazel_argv

    def traced_argv(root, command_name, env, *, extra=(), **kwargs):
        if command_name == "build":
            extra = (*extra, *flags)
        return bazel_argv(root, command_name, env, extra=extra, **kwargs)

    module.bazel_argv = traced_argv


def retain_trace(module, warm, profile, bep):
    with profile.open("rb") as source, gzip.open(TRACE_DIR / "profile.json.gz", "wb") as target:
        shutil.copyfileobj(source, target)
    warm["retain_build_metrics"](bep, TRACE_DIR / "build-metrics.json")
    logs = sorted((module.ROOT / "logs").glob("bazel-*bazel-build-apk.log"))
    if len(logs) != 1:
        raise SystemExit(f"expected one Smooth build log, found {len(logs)}")
    shutil.copyfile(logs[0], TRACE_DIR / "console.log")


def main():
    spec = importlib.util.spec_from_file_location("smooth_frozen_timing", TIMING)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    STAGING.mkdir(parents=True, exist_ok=True)
    profile_copy = STAGING / "bazel-profile.json"
    bep_copy = STAGING / "bep.json"
    collect_profile = module.collect_profile
    collect_bep = module.collect_bep

    def retain(path, target):
        target.unlink(missing_ok=True)
        if path.is_file():
            os.link(path, target)

    def retain_profile(path):
        retain(path, profile_copy)
        return collect_profile(path)

    def retain_bep(path, build_log):
        retain(path, bep_copy)
        return collect_bep(path, build_log)

    module.collect_profile = retain_profile
    module.collect_bep = retain_bep
    warm = runpy.run_path(str(ROOT / "scripts/run-android-warm-benchmark.py")) if TRACE_DIR is not None else None
    if TRACE_DIR is not None:
        TRACE_DIR.mkdir(parents=True, exist_ok=True)
        trace_builds(module, warm)
    status = module.main()
    if not status and TRACE_DIR is not None:
        retain_trace(module, warm, profile_copy, bep_copy)
    if status:
        try:
            commands = module.state_load().get("commands", [])
        except (OSError, ValueError):
            commands = []
        failed = next((command for command in reversed(commands) if command.get("exit_code")), None)
        if failed is not None:
            print(f"{failed['name']} (exit {failed['exit_code']}):\n{failed['output_tail']}", file=sys.stderr)
    return status


if __name__ == "__main__":
    sys.exit(main())
