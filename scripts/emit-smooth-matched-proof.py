#!/usr/bin/env python3
"""Convert the frozen Smooth timing state into the shared matched-leg proof."""

import argparse
import hashlib
import json
import os
import pathlib
import runpy

ROOT = pathlib.Path(__file__).resolve().parents[1]
INPUTS = ROOT / ".github/android-matched-smooth-inputs.json"
STATE = pathlib.Path(os.environ["RUNNER_TEMP"]) / "apk-timing/state.json"


def fail(message):
    raise SystemExit(message)


def verify_runner_metadata(runner):
    mem_total = None
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal:"):
            mem_total = int(line.split()[1]) * 1024
            break
    if runner.get("cpu_count") != os.cpu_count() or runner.get("memory_bytes") != mem_total:
        fail("timing runner CPU or MemTotal differs from the current host")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("stock", "bazel"), required=True)
    parser.add_argument("--stage", choices=("seed", "warm"), required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--stock-restore-seconds", type=float)
    parser.add_argument("--stock-prep-seconds", type=float)
    args = parser.parse_args()
    try:
        inputs = json.loads(INPUTS.read_text())
        state = json.loads(STATE.read_text())
        run_id = int(os.environ["GITHUB_RUN_ID"])
        attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        fail(f"cannot read frozen Smooth inputs or timing state: {error}")
    if state.get("status") != "passed":
        fail("frozen timing state did not pass build and APK validation")
    identity = state.get("identity", {})
    if (identity.get("app_commit") != inputs.get("app_sha")
            or identity.get("rules_revision") != inputs.get("rules_sha")
            or identity.get("run_id") != str(run_id + 1_000_000_000_000)
            or identity.get("attempt") != str(attempt)
            or identity.get("engine") != args.engine):
        fail("timing state identity differs from frozen Smooth inputs or current run")
    artifact = state.get("artifact") or {}
    if set(artifact.get("badging", {}).get("native_code", [])) != {"x86_64"}:
        fail("Smooth APK must contain x86_64 native libraries only")
    native_abis = {
        row["name"].split("/")[1]
        for row in artifact.get("native_inventory", [])
        if row.get("name", "").startswith("lib/") and len(row["name"].split("/")) > 2
    }
    if native_abis != {"x86_64"}:
        fail("Smooth APK native inventory is not exactly x86_64")
    phases = {row.get("name"): row for row in state.get("phases", [])}
    build_phase = phases.get(build_name := ("stock-debug-apk-build" if args.engine == "stock" else "bazel-debug-apk-build"))
    validation_phase = phases.get("artifact-validation")
    build_seconds = build_phase.get("duration_seconds") if build_phase else None
    if (not isinstance(build_seconds, (int, float)) or not validation_phase
            or not isinstance(build_phase.get("start_epoch"), (int, float))
            or not isinstance(validation_phase.get("end_epoch"), (int, float))):
        fail("timed build or validation phase endpoints are absent")
    validated_seconds = validation_phase["end_epoch"] - build_phase["start_epoch"]
    if validated_seconds < build_seconds:
        fail("launch-through-validation duration is shorter than the measured build")
    validation_seconds = validation_phase.get("duration_seconds")
    if not isinstance(validation_seconds, (int, float)):
        fail("validation phase duration is absent")
    apk_path = pathlib.Path(artifact.get("path", ""))
    if not apk_path.is_file():
        fail("validated APK is unavailable for proof emission")
    digest = hashlib.sha256()
    with apk_path.open("rb") as apk_file:
        for chunk in iter(lambda: apk_file.read(1024 * 1024), b""):
            digest.update(chunk)
    helpers = runpy.run_path(str(ROOT / "scripts/run-android-warm-benchmark.py"))
    remote_hits = None
    if args.engine == "bazel":
        remote_hits = (state.get("process_summary") or {}).get("remote_cache_hits")
        if not isinstance(remote_hits, int) or remote_hits < 0:
            fail("Bazel remote cache hit count is missing or invalid")
        if args.stage == "seed" and remote_hits != 0:
            fail("Bazel seed must not accept remote cache hits")
        if args.stage == "warm" and remote_hits < 1:
            fail("Bazel warm leg must demonstrate a remote action hit")
    if args.engine == "stock" and args.stage == "warm":
        if not isinstance(args.stock_restore_seconds, (int, float)) or args.stock_restore_seconds <= 0:
            fail("stock warm proof requires positive exact-key restore time")
        if not isinstance(args.stock_prep_seconds, (int, float)) or args.stock_prep_seconds < 0:
            fail("stock warm proof requires nonnegative dependency preparation time")
    runner = state.get("runner", {})
    verify_runner_metadata(runner)
    image = f"{runner.get('run_image_os')}/{runner.get('run_image_version')}"
    proof = {
        "run_id": run_id,
        "attempt": attempt,
        "engine": args.engine,
        "stage": args.stage,
        "abi": "x86_64",
        "app_sha": inputs["app_sha"],
        "rules_sha": inputs["rules_sha"],
        "apk_sha256": digest.hexdigest(),
        "unsigned_sha256": helpers["unsigned_sha"](apk_path),
        "apk_bytes": apk_path.stat().st_size,
        "build_seconds": build_seconds,
        "validated_seconds": validated_seconds,
        "image": image,
        "cpus": runner.get("cpu_count"),
        "mem_kib": runner.get("memory_bytes", 0) // 1024,
        "remote_action_hits": remote_hits,
    }
    if args.engine == "stock" and args.stage == "warm":
        proof["stock_restore_seconds"] = args.stock_restore_seconds
        proof["stock_prep_seconds"] = args.stock_prep_seconds
    if not runner.get("run_image_os") or not runner.get("run_image_version") or not proof["cpus"] or not proof["mem_kib"]:
        fail("runner image or hardware metadata is missing")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(proof, sort_keys=True, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
