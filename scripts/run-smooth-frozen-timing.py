#!/usr/bin/env python3
"""Run frozen Smooth timing entrypoints and retain raw Bazel diagnostics."""

import importlib.util
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
HARNESS = pathlib.Path(os.environ["SMOOTH_HARNESS_ROOT"])
TIMING = HARNESS / "ci/benchmark/timing.py"
STAGING = pathlib.Path(os.environ["RUNNER_TEMP"]) / "smooth-diagnostics"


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
    status = module.main()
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
