#!/usr/bin/env python3
"""Emit bounded, credential-free summaries from Android warm APK profiles."""

import argparse
import gzip
import json
import os
import pathlib
import re
import subprocess
import time

PHASES = {
    "Launch Blaze", "Initialize command", "Evaluate target patterns",
    "Load and analyze dependencies", "Load, analyze dependencies and build artifacts",
    "Analyze licenses", "Prepare for build", "Build artifacts", "Complete build",
}
CATEGORIES = {
    "Fetching repository": "repository_fetch",
    "remote action cache check": "remote_cache_check",
    "remote output download": "remote_output_download",
    "local action execution": "local_execution",
    "local execution in worker": "worker_execution",
    "action processing": "action_processing",
}
MNEMONIC = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")


def coverage(intervals):
    end = total = 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return round(total / 1_000_000, 3)


def trace_summary(path):
    with open(path, "rb") as raw:
        compressed = raw.read(2) == b"\x1f\x8b"
        raw.seek(0)
        if compressed:
            with gzip.GzipFile(fileobj=raw) as stream:
                events = json.load(stream)["traceEvents"]
        else:
            events = json.load(raw)["traceEvents"]
    markers, critical = [], []
    intervals = {name: [] for name in CATEGORIES.values()}
    profile_end = 0
    for event in events:
        phase = event.get("ph")
        start = event.get("ts")
        duration = event.get("dur", 0)
        if type(start) not in (int, float) or type(duration) not in (int, float) or duration < 0:
            continue
        stop = start + duration
        profile_end = max(profile_end, stop)
        category, name = event.get("cat"), event.get("name")
        if category == "build phase marker" and name in PHASES and phase in ("i", "I", "X"):
            markers.append((start, name))
        if phase != "X":
            continue
        if category in CATEGORIES:
            intervals[CATEGORIES[category]].append((start, stop))
        if category == "critical path component":
            mnemonic = (event.get("args") or {}).get("mnemonic", "")
            if not isinstance(mnemonic, str) or not MNEMONIC.fullmatch(mnemonic):
                # Bazel titles these components with the action's progress message.
                verb = name.split(" ", 1)[0] if isinstance(name, str) else ""
                mnemonic = verb if verb in {"Compiling", "Building", "Executing", "Linking", "Writing", "Merging", "Dexing", "Packaging", "Symlinking", "Copying"} else "unlabeled"
            critical.append({"name": mnemonic, "seconds": round(duration / 1_000_000, 3)})
    if not markers:
        raise SystemExit("Bazel trace lacks recognized build phase markers")
    markers.sort()
    boundaries = markers + [(profile_end, "")]
    phases = [{"name": name, "seconds": round((end - start) / 1_000_000, 3)}
              for (start, name), (end, _) in zip(boundaries, boundaries[1:])]
    spans = {name: {"count": len(values), "wall_coverage_seconds": coverage(values)}
             for name, values in intervals.items()}
    critical.sort(key=lambda event: event["seconds"], reverse=True)
    return {"phases": phases, "critical_path_actions": critical[:20], "event_spans": spans}


def remote_hits(path):
    hits = int(pathlib.Path(path).read_text().strip())
    if hits <= 0:
        raise SystemExit("Profiled Bazel build produced no actual remote cache hits.")
    return hits


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    bazel = sub.add_parser("bazel")
    bazel.add_argument("--app", required=True)
    bazel.add_argument("--profile", required=True)
    bazel.add_argument("--validator", required=True)
    bazel.add_argument("--apk", required=True)
    bazel.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "bazel":
        profile = pathlib.Path(args.profile)
        profile.unlink(missing_ok=True)
        hit_file = pathlib.Path(os.environ["RUNNER_TEMP"]) / "remote-hits"
        hit_file.unlink(missing_ok=True)
        start = time.monotonic()
        runner = pathlib.Path(__file__).with_name("run-android-warm-benchmark.py")
        subprocess.run(["python3", str(runner), "build", "--engine", "bazel",
                        "--profile", str(profile)], cwd=args.app, check=True)
        wall = time.monotonic() - start
        hits = remote_hits(hit_file)
        summary = {"engine": "bazel", "wall_seconds": round(wall, 3), "remote_action_hits": hits,
                   **trace_summary(profile)}
        subprocess.run(["python3", str(runner), "validate-preflight",
                        "--inputs", str(pathlib.Path(args.app).parent / ".github/android-cold-benchmark-inputs.json"),
                        "--validator", args.validator, "--apk", args.apk], cwd=args.app, check=True)
        pathlib.Path(args.output).write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        return


if __name__ == "__main__":
    main()
