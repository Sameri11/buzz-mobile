#!/usr/bin/env python3
"""Validate frozen benchmark identity and write one validated APK measurement row."""

import argparse
import hashlib
import json
import math
import pathlib
import re
import zipfile

RULES_SHA = "2cacb7a65b48bef985b439216d6b045d96d14fce"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
APK_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def fail(message):
    raise SystemExit(message)


def inputs(path):
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, json.JSONDecodeError) as error:
        fail(f"cannot read benchmark inputs {path}: {error}")
    if not isinstance(data, dict) or set(data) != {"app_sha", "rules_sha", "bazel_apk_sha256", "preflight_run"}:
        fail("benchmark inputs must contain exactly app_sha, rules_sha, bazel_apk_sha256, preflight_run")
    if not isinstance(data["app_sha"], str) or not SHA_RE.fullmatch(data["app_sha"]):
        fail("app_sha must be a full lowercase 40-character commit SHA")
    if data["rules_sha"] != RULES_SHA:
        fail(f"rules_sha must be the frozen rules revision {RULES_SHA}")
    if not isinstance(data["bazel_apk_sha256"], str) or not APK_SHA_RE.fullmatch(data["bazel_apk_sha256"]):
        fail("bazel_apk_sha256 must be a lowercase 64-character SHA-256")
    if type(data["preflight_run"]) is not int or data["preflight_run"] < 1:
        fail("preflight_run must be a positive integer")
    return data


def inspect_apk(validator, apk):
    import runpy
    return runpy.run_path(str(validator))["inspect"](str(apk))

def unsigned_sha(path):
    digest = hashlib.sha256()
    with zipfile.ZipFile(path) as apk:
        for info in sorted(apk.infolist(), key=lambda item: item.filename):
            name = info.filename
            upper = name.upper()
            if upper.startswith("META-INF/") and "/" not in upper[len("META-INF/"):] and (upper.endswith(("MANIFEST.MF", ".SF", ".RSA", ".DSA", ".EC")) or pathlib.PurePosixPath(upper).name.startswith("SIG-")):
                continue
            encoded_name = name.encode("utf-8")
            digest.update(len(encoded_name).to_bytes(8, "big"))
            digest.update(encoded_name)
            digest.update(info.file_size.to_bytes(8, "big"))
            with apk.open(info) as entry:
                for block in iter(lambda: entry.read(1024 * 1024), b""):
                    digest.update(block)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-inputs")
    check.add_argument("--inputs", default=".github/android-cold-benchmark-inputs.json")
    preflight = sub.add_parser("validate-preflight")
    preflight.add_argument("--inputs", default=".github/android-cold-benchmark-inputs.json")
    preflight.add_argument("--validator", required=True)
    preflight.add_argument("--apk", required=True)
    row = sub.add_parser("write-row")
    row.add_argument("--inputs", default=".github/android-cold-benchmark-inputs.json")
    row.add_argument("--validator", required=True)
    row.add_argument("--engine", choices=("stock", "bazel"), required=True)
    row.add_argument("--repeat", type=int, choices=(0, 1, 2), required=True)
    row.add_argument("--attempt", type=int, required=True)
    row.add_argument("--apk", required=True)
    row.add_argument("--build-seconds", type=float, required=True)
    row.add_argument("--image", required=True)
    row.add_argument("--cpus", type=int, required=True)
    row.add_argument("--mem-kib", type=int, required=True)
    row.add_argument("--output", required=True)
    args = parser.parse_args()
    data = inputs(args.inputs)
    if args.command == "check-inputs":
        return
    apk = pathlib.Path(args.apk)
    digest = inspect_apk(args.validator, apk)[0]
    if args.command == "validate-preflight":
        if digest != data["bazel_apk_sha256"]:
            fail(f"Bazel APK SHA256 {digest} differs from successful preflight {data['bazel_apk_sha256']}")
        return
    if args.attempt < 1 or not math.isfinite(args.build_seconds) or args.build_seconds < 0:
        fail("attempt must be positive and build-seconds finite and nonnegative")
    if not args.image or args.cpus < 1 or args.mem_kib < 1:
        fail("runner image, CPU count, and memory must be nonempty/positive")
    if args.engine == "bazel" and digest != data["bazel_apk_sha256"]:
        fail(f"Bazel APK SHA256 {digest} differs from successful preflight {data['bazel_apk_sha256']}")
    row = {
        "engine": args.engine,
        "repeat": args.repeat,
        "attempt": args.attempt,
        "app_sha": data["app_sha"],
        "rules_sha": data["rules_sha"],
        "sha256": digest,
        "unsigned_sha256": unsigned_sha(apk),
        "build_seconds": args.build_seconds,
        "runner": {"image": args.image, "cpus": args.cpus, "mem_kib": args.mem_kib},
    }
    pathlib.Path(args.output).write_text(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
