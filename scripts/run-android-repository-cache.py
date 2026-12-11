#!/usr/bin/env python3
"""Measure paired cold and primed Bazel repository caches on one runner."""

import argparse
import json
import os
import pathlib
import runpy
import shutil
import stat
import subprocess
import tempfile
import time


ROOT = pathlib.Path(__file__).resolve().parent.parent
WARM = runpy.run_path(str(ROOT / "scripts/run-android-warm-benchmark.py"))
TRACE = runpy.run_path(str(ROOT / "scripts/profile-android.py"))


def remove_tree(root):
    def retry_unlink(function, path, error):
        # Bazel repositories can contain read-only SDK directories.
        parent = pathlib.Path(path).parent
        if (not isinstance(error, PermissionError) or function not in (os.unlink, os.rmdir)
                or not parent.is_relative_to(root)):
            raise error
        parent.chmod(parent.stat().st_mode | stat.S_IWUSR)
        function(path)

    shutil.rmtree(root, onexc=retry_unlink)


def reset_output_base(app, output_base):
    if not output_base.exists():
        return
    subprocess.run([*WARM["bazel_startup"](output_base), "shutdown"], cwd=app,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=120)
    remove_tree(output_base)


def build_leg(condition, app, runner_temp, pair_dir, output_base, repo_cache, expected_hash):
    entries = sum(path.is_file() for path in repo_cache.rglob("*"))
    if (condition == "warm") != (entries > 0):
        raise SystemExit(f"Unexpected initial {condition} repository cache: {entries} files")
    print(f"Building with {condition} repository cache ({entries} initial files)", flush=True)
    profile = pair_dir / f"{condition}.profile.json.gz"
    command = WARM["bazel_command"](runner_temp, profile=profile, output_base=output_base,
                                   repository_cache=repo_cache)
    start = time.monotonic()
    build_seconds, hits = WARM["run_bazel"](command, cwd=app)
    digest = WARM["inspect_apk"](app / "scripts/validate-android-build-parity.py",
                                 app / "bazel-bin/android/app/buzz.apk")[0]
    validated_seconds = time.monotonic() - start
    if digest != expected_hash:
        raise SystemExit(f"{condition} APK differs from frozen signed preflight hash")
    if hits <= 0:
        raise SystemExit(f"{condition} build reported no remote action cache hits")
    event_spans = TRACE["trace_summary"](profile)["event_spans"]
    profile.unlink()
    print(f"{condition}: {build_seconds:.3f}s build, {hits} remote action hits, APK validated", flush=True)
    return {"condition": condition, "build_seconds": build_seconds,
            "validated_seconds": validated_seconds, "cache_entries_before": entries,
            "apk_sha256": digest, "remote_action_hits": hits, "event_spans": event_spans}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=pathlib.Path)
    parser.add_argument("--repeat", required=True, type=int, choices=range(4))
    parser.add_argument("--output", required=True, type=pathlib.Path)
    args = parser.parse_args()
    app = args.app.resolve()
    runner_temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve()
    manifest = WARM["inputs"](ROOT / ".github/android-cold-benchmark-inputs.json")
    for name, checkout in (("app_sha", app), ("rules_sha", app / ".ci-rules")):
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
        if revision != manifest[name]:
            raise SystemExit(f"Checkout does not match frozen {name}")

    order = ("warm", "cold") if args.repeat % 2 else ("cold", "warm")
    with tempfile.TemporaryDirectory(prefix="repo-cache-pair-", dir=runner_temp) as directory:
        pair_dir = pathlib.Path(directory)
        output_base = pair_dir / "bazel-output"
        repo_caches = {condition: pair_dir / condition for condition in order}
        try:
            print("Priming Bazel repository caches by analysis only", flush=True)
            command = WARM["bazel_command"](runner_temp, output_base=output_base,
                                           repository_cache=repo_caches["warm"], prewarm=True)
            prewarm_seconds, _ = WARM["run_bazel"](command, cwd=app)
            reset_output_base(app, output_base)
            legs = []
            for condition in order:
                legs.append(build_leg(condition, app, runner_temp, pair_dir, output_base,
                                      repo_caches[condition], manifest["bazel_apk_sha256"]))
                reset_output_base(app, output_base)
                remove_tree(repo_caches[condition])
        finally:
            reset_output_base(app, output_base)

    row = {"run_id": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
           "repeat": args.repeat, "app_sha": manifest["app_sha"], "rules_sha": manifest["rules_sha"],
           "image": f"{os.environ['ImageOS']}/{os.environ['ImageVersion']}", "cpus": os.cpu_count(),
           "mem_kib": int(pathlib.Path("/proc/meminfo").read_text().split("MemTotal:", 1)[1].split()[0]),
           "prewarm_seconds": prewarm_seconds, "legs": legs}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
