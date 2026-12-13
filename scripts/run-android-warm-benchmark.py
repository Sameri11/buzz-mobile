#!/usr/bin/env python3
"""Validate warm benchmark inputs, remote-cache setup, and APK rows."""

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
import zipfile

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PROCESSES_RE = re.compile(r"^INFO: \d+ process(?:es)?: ([^\r\n]+)", re.MULTILINE)
HITS_RE = re.compile(r"\b(\d+) remote cache hits?\b")
APK_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def fail(message):
    raise SystemExit(message)


def inputs(path):
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, json.JSONDecodeError) as error:
        fail(f"cannot read benchmark inputs {path}: {error}")
    if not isinstance(data, dict) or set(data) != {"app_sha", "rules_sha", "bazel_unsigned_sha256", "preflight_run"}:
        fail("benchmark inputs have an unexpected schema")
    if not isinstance(data["app_sha"], str) or not SHA_RE.fullmatch(data["app_sha"]):
        fail("app_sha must be a full lowercase 40-character commit SHA")
    if not isinstance(data["rules_sha"], str) or not SHA_RE.fullmatch(data["rules_sha"]):
        fail("rules_sha must be a full lowercase 40-character commit SHA")
    if not isinstance(data["bazel_unsigned_sha256"], str) or not APK_SHA_RE.fullmatch(data["bazel_unsigned_sha256"]):
        fail("bazel_unsigned_sha256 must be a lowercase 64-character SHA-256")
    if type(data["preflight_run"]) is not int or data["preflight_run"] < 1:
        fail("preflight_run must be a positive integer")
    return data


def inspect_apk(validator, apk):
    import runpy
    return runpy.run_path(str(validator))["inspect"](str(apk))


def unsigned_sha(path, *, entry_hashes=None):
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
            entry_digest = hashlib.sha256() if entry_hashes is not None else None
            with apk.open(info) as entry:
                for block in iter(lambda: entry.read(1024 * 1024), b""):
                    digest.update(block)
                    if entry_digest is not None:
                        entry_digest.update(block)
            if entry_digest is not None:
                entry_hashes[name] = entry_digest.hexdigest()
    return digest.hexdigest()


def kernel_layout(path):
    with zipfile.ZipFile(path) as apk:
        entries = apk.infolist()
    indexes = [index for index, info in enumerate(entries) if info.filename == KERNEL_ENTRY]
    if len(indexes) != 1:
        fail(f"APK has {len(indexes)} {KERNEL_ENTRY} entries")
    info = entries[indexes[0]]
    method = {zipfile.ZIP_STORED: "stored", zipfile.ZIP_DEFLATED: "deflated"}.get(info.compress_type, str(info.compress_type))
    print(f"{path}: kernel entry {indexes[0] + 1} of {len(entries)}, {method}, {info.compress_size} bytes in ZIP")


def line_value(name, value):
    if not value or "\n" in value or "\r" in value:
        fail(f"{name} must be nonempty and single-line")
    return value


def remote_hits(log):
    summaries = PROCESSES_RE.findall(log)
    if summaries:
        print(f"Bazel processes: {summaries[-1]}")
    hits = HITS_RE.search(summaries[-1]) if summaries else None
    return int(hits[1]) if hits else 0


EDIT_OLD = b"Create my Buzz identity"
EDIT_NEW = b"Create my identity on Buzz"
KERNEL_ENTRY = "assets/flutter_assets/kernel_blob.bin"


def apply_edit(app):
    source = pathlib.Path(app) / "lib/features/onboarding/hosted_connect_sheet.dart"
    text = source.read_bytes()
    if text.count(EDIT_OLD) != 1 or EDIT_NEW in text:
        fail("expected exactly one old label and no edited label")
    source.write_bytes(text.replace(EDIT_OLD, EDIT_NEW, 1))


def validate_edit_apk(validator, apk):
    digest = inspect_apk(validator, apk)[0]
    kernel_digest = hashlib.sha256()
    overlap = max(len(EDIT_OLD), len(EDIT_NEW)) - 1
    found = False
    tail = b""
    with zipfile.ZipFile(apk) as archive:
        try:
            kernel = archive.open(KERNEL_ENTRY)
        except KeyError:
            fail(f"APK is missing {KERNEL_ENTRY}")
        with kernel:
            for block in iter(lambda: kernel.read(1024 * 1024), b""):
                boundary = tail + block[:overlap]
                if EDIT_OLD in block or EDIT_OLD in boundary:
                    fail("APK kernel still contains the old Dart label")
                found |= EDIT_NEW in block or EDIT_NEW in boundary
                kernel_digest.update(block)
                tail = block[-overlap:]
    if not found:
        fail("APK kernel does not contain the edited Dart label")
    return digest, kernel_digest.hexdigest()


def bazel_startup(output_base=None):
    command = ["bazelisk", "--nosystem_rc", "--nohome_rc"]
    if output_base is not None:
        command.append(f"--output_base={output_base}")
    return command


# Prefetched host or release tools in place of building protoc and the make/m4/pkgconf toolchains from source.
PREBUILT_TOOLS = (
    "--@@protobuf+//bazel/toolchains:prefer_prebuilt_protoc",
    "--extra_toolchains=@rules_foreign_cc//toolchains:preinstalled_make_toolchain,"
    "@rules_foreign_cc//toolchains:preinstalled_m4_toolchain,"
    "@rules_foreign_cc//toolchains:preinstalled_pkgconfig_toolchain",
)
VARIANTS = {
    "default": (),
    "jobs": ("--jobs=128",),
    "prebuilt-tools": PREBUILT_TOOLS,
    "jobs-prebuilt-tools": ("--jobs=128", *PREBUILT_TOOLS),
}


def bazel_command(temp, *, seed=False, profile=None, output_base=None, repository_cache=None,
                  prewarm=False, variant="default",
                  android_platforms="@rules_android//:arm64-v8a,@rules_android//:x86_64,@rules_android//:armeabi-v7a"):
    command = bazel_startup(output_base)
    if not prewarm:
        command.append(f"--bazelrc={temp / 'remote-cache.bazelrc'}")
    command += [
        "build", "//android/app:buzz",
        f"--android_platforms={android_platforms}",
        "-c", "fastbuild", "--@rules_flutter_core//flutter:mode=debug",
        "--lockfile_mode=error", "--disk_cache=", "--remote_executor=", "--noremote_cache_async",
        f"--remote_accept_cached={str(not seed and not prewarm).lower()}",
        f"--remote_upload_local_results={str(seed).lower()}",
    ]
    if prewarm:
        command += ["--remote_cache=", "--nobuild"]
    else:
        command.append(f"--experimental_remote_scrubbing_config={temp / 'remote-scrubbing.textproto'}")
    if repository_cache is not None:
        command += [f"--repository_cache={repository_cache}",
                    f"--repo_contents_cache={repository_cache / 'contents'}"]
    if profile is not None:
        command.append(f"--profile={profile}")
    # Present only where the workflow pre-placed GitHub release archives that github.com failed to serve.
    distdir = temp / "github-release-assets"
    if distdir.is_dir():
        command.append(f"--distdir={distdir}")
    return [*command, *VARIANTS[variant]]


# Full-detail trace options shared by both apps' attribution builds.
TRACE_FLAGS = (
    "--noslim_profile",
    "--experimental_profile_include_target_label",
    "--experimental_profile_include_primary_output",
    "--experimental_collect_load_average_in_profiler",
    "--experimental_collect_system_network_usage",
)


def trace_flags(trace_dir):
    return [*TRACE_FLAGS, f"--execution_log_compact_file={pathlib.Path(trace_dir) / 'execution-log.zst'}"]


def retain_build_metrics(bep, output):
    # The full event stream repeats the command line, including the cache credential, and tool-log
    # URIs name the cache host and instance, so keep only metrics and inline tool-log contents.
    kept = []
    with pathlib.Path(bep).open() as stream:
        for line in stream:
            event = json.loads(line)
            if {"buildMetrics", "buildToolLogs", "buildFinished"} & set(event.get("id", {})):
                event.pop("children", None)
                logs = event.get("buildToolLogs", {}).get("log")
                if logs is not None:
                    event["buildToolLogs"]["log"] = [
                        {"name": log.get("name"), "contents": log["contents"]} for log in logs if "contents" in log]
                kept.append(event)
    pathlib.Path(output).write_text(json.dumps(kept, sort_keys=True) + "\n")


def run_bazel(command, *, cwd=None, log_path=None):
    with tempfile.TemporaryFile() as stream:
        started = time.monotonic()
        result = subprocess.run(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT)
        elapsed = time.monotonic() - started
        stream.seek(0)
        log = stream.read().decode(errors="replace")
    if log_path is not None:
        pathlib.Path(log_path).write_text(log)
    statuses = ("UNAUTHENTICATED", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "UNAVAILABLE")
    issues = ", ".join(status for status in statuses if status in log)
    if result.returncode:
        # The job log masks secrets; the tail is the only record of why the build failed.
        print("".join(log.splitlines(keepends=True)[-80:]), file=sys.stderr)
        fail(f"Bazel failed with exit {result.returncode}; cache status: {issues or 'not reported'}.")
    if issues:
        fail(f"Bazel reported a cache RPC failure: {issues}.")
    return elapsed, remote_hits(log)


def build_apk(engine, seed, profile, variant):
    temp = pathlib.Path(os.environ["RUNNER_TEMP"])
    if engine == "stock":
        started = time.monotonic()
        subprocess.run(["just", "mobile-build-android"], check=True)
        elapsed = time.monotonic() - started
    else:
        elapsed, hits = run_bazel(bazel_command(temp, seed=seed, profile=profile, variant=variant))
        print(f"Bazel remote action hits: {hits}")
        if not seed:
            (temp / "remote-hits").write_text(f"{hits}\n")
    if not seed:
        (temp / "build-seconds").write_text(f"{elapsed:.9f}\n")


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-inputs")
    check.add_argument("--inputs", default=".github/android-cold-benchmark-inputs.json")
    rc = sub.add_parser("write-remote-rc")
    rc.add_argument("--output", required=True)
    rc.add_argument("--workflow-sha", required=True)
    rc.add_argument("--repository", required=True)
    rc.add_argument("--run-id", required=True)
    rc.add_argument("--attempt", required=True)
    rc.add_argument("--scrub", required=True)
    build = sub.add_parser("build")
    build.add_argument("--engine", choices=("stock", "bazel"), required=True)
    build.add_argument("--seed", action="store_true")
    build.add_argument("--profile", type=pathlib.Path)
    build.add_argument("--variant", choices=VARIANTS, default="default")
    flags = sub.add_parser("variant-flags", help="Print one Bazel flag per line")
    flags.add_argument("variant", choices=VARIANTS)
    preflight = sub.add_parser("validate-preflight")
    preflight.add_argument("--inputs", default=".github/android-cold-benchmark-inputs.json")
    preflight.add_argument("--validator", required=True)
    preflight.add_argument("--apk", required=True)
    preflight.add_argument("--record", type=pathlib.Path, help="Write unsigned content and entry hashes here")
    preflight.add_argument("--allow-content-change", action="store_true",
                           help="Record a content difference instead of failing")
    validate = sub.add_parser("validate-apk")
    validate.add_argument("--validator", required=True)
    validate.add_argument("--apk", required=True)
    edit = sub.add_parser("apply-edit")
    edit.add_argument("--app", required=True)
    edit_validate = sub.add_parser("validate-edit-apk")
    edit_validate.add_argument("--validator", required=True)
    edit_validate.add_argument("--apk", required=True)
    row = sub.add_parser("write-row")
    row.add_argument("--inputs", default=".github/android-cold-benchmark-inputs.json")
    row.add_argument("--validator", required=True)
    row.add_argument("--variant", choices=VARIANTS)
    row.add_argument("--engine", choices=("stock", "bazel"), required=True)
    row.add_argument("--repeat", type=int, choices=(0, 1, 2), required=True)
    row.add_argument("--attempt", type=int, required=True)
    row.add_argument("--apk", required=True)
    row.add_argument("--build-seconds", type=float, required=True)
    row.add_argument("--image", required=True)
    row.add_argument("--cpus", type=int, required=True)
    row.add_argument("--mem-kib", type=int, required=True)
    row.add_argument("--remote-hits", type=int)
    row.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "check-inputs":
        inputs(args.inputs)
        return
    if args.command == "validate-apk":
        inspect_apk(args.validator, pathlib.Path(args.apk))
        return
    if args.command == "apply-edit":
        apply_edit(args.app)
        return
    if args.command == "validate-edit-apk":
        _, kernel_sha = validate_edit_apk(args.validator, args.apk)
        print(f"Edited kernel SHA-256: {kernel_sha}")
        return
    if args.command == "write-remote-rc":
        host = line_value("cache host", os.getenv("BAZEL_CACHE_HOST", ""))
        project = line_value("cache project ID", os.getenv("BAZEL_CACHE_PROJECT_ID", ""))
        token = line_value("cache token", os.getenv("BAZEL_CACHE_TOKEN_RW", ""))
        for label, value in (("workflow SHA", args.workflow_sha), ("run ID", args.run_id),
                             ("attempt", args.attempt), ("repository", args.repository)):
            line_value(label, value)
        if not re.fullmatch(r"[^:/\s]+(?::[0-9]+)?", host):
            fail("cache host must be a host reference without scheme or path")
        salt = "/".join((args.repository, args.run_id, args.attempt, args.workflow_sha))
        scrub_path = pathlib.Path(args.scrub)
        scrub_path.write_text(
            'rules {\n  matcher { kind: ".*" label: ".*" mnemonic: ".*" match_tools: true }\n'
            f'  transform {{ salt: "{salt}" }}\n}}\n'
        )
        lines = [
            f"--remote_cache=grpcs://{host}",
            f"--remote_instance_name={project}",
            f"--remote_cache_header=Authorization=Bearer {token}",
        ]
        path = pathlib.Path(args.output)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write("".join("build " + shlex.quote(line) + "\n" for line in lines))
        path.chmod(0o600)
        scrub_path.chmod(0o600)
        return
    if args.command == "variant-flags":
        print("".join(f"{flag}\n" for flag in VARIANTS[args.variant]), end="")
        return
    if args.command == "build":
        build_apk(args.engine, args.seed, args.profile, args.variant)
        return
    data = inputs(args.inputs)
    apk = pathlib.Path(args.apk)
    if args.command == "validate-preflight":
        digest = inspect_apk(args.validator, apk)[0]
        entries = {}
        unsigned = unsigned_sha(apk, entry_hashes=entries)
        print(f"{apk}: signed SHA256={digest}; unsigned content SHA256={unsigned}")
        kernel_layout(apk)
        matches = unsigned == data["bazel_unsigned_sha256"]
        if args.record is not None:
            args.record.write_text(json.dumps({"sha256": digest, "unsigned_sha256": unsigned, "matches_preflight": matches,
                                               "unsigned_entries": entries}, sort_keys=True) + "\n")
        if not matches and not args.allow_content_change:
            fail("Bazel APK content differs from successful preflight")
        if not matches:
            print("Bazel APK content differs from successful preflight; recorded for the report")
        return
    if args.attempt < 1 or not math.isfinite(args.build_seconds) or args.build_seconds < 0:
        fail("attempt must be positive and build-seconds finite and nonnegative")
    if not args.image or args.cpus < 1 or args.mem_kib < 1:
        fail("runner image, CPU count, and memory must be nonempty/positive")
    digest, kernel_sha = validate_edit_apk(args.validator, apk)
    unsigned = unsigned_sha(apk)
    kernel_layout(apk)
    if args.engine == "bazel" and unsigned == data["bazel_unsigned_sha256"]:
        fail("edited Bazel APK is unchanged from the seed")
    if args.engine == "bazel" and (args.remote_hits is None or args.remote_hits < 0):
        fail("Bazel rows require a nonnegative remote hit count")
    if args.engine == "stock" and args.remote_hits is not None:
        fail("stock rows must not include remote hits")
    if (args.engine == "bazel") != (args.variant is not None):
        fail("Bazel rows, and only Bazel rows, name a flag variant")
    row = {
        "engine": args.engine,
        "variant": args.variant,
        "repeat": args.repeat,
        "attempt": args.attempt,
        "app_sha": data["app_sha"],
        "rules_sha": data["rules_sha"],
        "sha256": digest,
        "unsigned_sha256": unsigned,
        "kernel_sha256": kernel_sha,
        "build_seconds": args.build_seconds,
        "runner": {"image": args.image, "cpus": args.cpus, "mem_kib": args.mem_kib},
        "cache": {"seed_restored": True} if args.engine == "stock" else {"remote_hits": args.remote_hits},
    }
    pathlib.Path(args.output).write_text(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
