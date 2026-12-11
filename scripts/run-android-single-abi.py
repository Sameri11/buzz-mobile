#!/usr/bin/env python3
"""Build and validate one frozen stock or Bazel x86-64 Buzz APK."""

import argparse
import contextlib
import hashlib
import json
import os
import pathlib
import runpy
import subprocess
import tempfile
import time
import zipfile


ROOT = pathlib.Path(__file__).resolve().parent.parent
WARM = runpy.run_path(str(ROOT / "scripts/run-android-warm-benchmark.py"))
ABI = "x86_64"


STOCK_ABI_FILTER = """
gradle.beforeProject { project ->
    if (project.path == ':app') {
        project.pluginManager.withPlugin('com.android.application') {
            project.extensions.getByName('androidComponents').finalizeDsl { android ->
                android.defaultConfig.ndk.abiFilters.clear()
                android.defaultConfig.ndk.abiFilters.add('x86_64')
            }
        }
    }
}
"""


def check_revision(path, expected):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    if revision != expected:
        raise SystemExit(f"{path.name} does not match the frozen revision")


def stock_command(app):
    env = os.environ.copy()
    if env.get("BUZZ_PUSH_GATEWAY_URL"):
        raise SystemExit("Single-ABI comparison does not use a push gateway override")
    gradle_home = pathlib.Path(env.get("GRADLE_USER_HOME", pathlib.Path.home() / ".gradle"))
    init_dir = gradle_home / "init.d"
    init_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", prefix="buzz-single-abi-", suffix=".gradle", dir=init_dir) as init:
        init.write(STOCK_ABI_FILTER)
        init.flush()
        start = time.monotonic()
        subprocess.run(["./scripts/mobile-worktree-overrides.sh"], cwd=app, check=True)
        env.pop("GIT_DIR", None)
        env.pop("GIT_WORK_TREE", None)
        subprocess.run(["flutter", "build", "apk", "--debug", "--no-pub", "--target-platform=android-x64"],
                       cwd=app, env=env, check=True)
        return time.monotonic() - start


def apk_proof(apk, *, entry_hashes=None):
    parity = runpy.run_path(str(ROOT / "scripts/validate-android-build-parity.py"))
    digest, permissions, assets = parity["inspect_abis"](apk, {ABI: parity["EXPECTED_ABIS"][ABI]})
    return {"apk_sha256": digest, "unsigned_sha256": WARM["unsigned_sha"](apk, entry_hashes=entry_hashes),
            "apk_bytes": apk.stat().st_size, "permissions": sorted(permissions), "flutter_assets": sorted(assets)}


@contextlib.contextmanager
def kernel_packaging(app, variant):
    if variant != "deflated":
        yield
        return
    build = app / "android/app/BUILD.bazel"
    original = build.read_bytes()
    load = b'load("@rules_flutter_android//flutter:defs.bzl", "flutter_android_app")'
    target = b'flutter_android_app(\n    name = "buzz",\n'
    if original.count(load) != 1 or original.count(target) != 1 or b"nocompress_extensions" in original:
        raise SystemExit("Frozen Buzz APK compression declaration changed")
    updated = original.replace(
        load, b'load("@rules_flutter_android//flutter:defs.bzl", "FLUTTER_DEBUG_UNCOMPRESSED_ASSETS", "flutter_android_app")',
    ).replace(
        target, target + b'    nocompress_extensions = [".so"] + [name for name in FLUTTER_DEBUG_UNCOMPRESSED_ASSETS if name != "kernel_blob.bin"],\n',
    )
    build.write_bytes(updated)
    try:
        yield
    finally:
        build.write_bytes(original)


def kernel_proof(apk, variant):
    entry = WARM["KERNEL_ENTRY"]
    with zipfile.ZipFile(apk) as archive:
        entries = archive.infolist()
        if sum(info.filename == entry for info in entries) != 1:
            raise SystemExit("APK must contain exactly one debug kernel")
        info = archive.getinfo(entry)
        methods = sorted((item.filename, item.compress_type) for item in entries if item.filename != entry)
    expected = zipfile.ZIP_STORED if variant == "stored" else zipfile.ZIP_DEFLATED
    size_ok = (info.compress_size == info.file_size if variant == "stored" else info.compress_size < info.file_size)
    if info.compress_type != expected or not size_ok or info.compress_size <= 0:
        raise SystemExit(f"Expected {variant} debug kernel; got ZIP method {info.compress_type}, "
                         f"{info.compress_size} compressed / {info.file_size} raw bytes")
    return {"kernel_compression": variant,
            "kernel": {"method": info.compress_type, "bytes": info.file_size, "compressed_bytes": info.compress_size},
            "other_zip_methods_sha256": hashlib.sha256(json.dumps(methods, separators=(",", ":")).encode()).hexdigest()}


def collect_diagnostics(apk, output, *, profile=None, bep=None):
    command = ["python3", str(ROOT / "scripts/collect-android-matched-diagnostics.py"),
               "--apk", str(apk), "--output", str(output)]
    if profile is not None:
        command += ["--profile", str(profile)]
    if bep is not None:
        command += ["--bep", str(bep)]
    subprocess.run(command, check=True)

def measure(app, engine, stage, runner_temp, diagnostics=None, kernel_compression=None):
    if engine == "stock":
        start = time.monotonic()
        build_seconds = stock_command(app)
        entry_hashes = {}
        apk = app / "build/app/outputs/flutter-apk/app-debug.apk"
        proof = apk_proof(apk, entry_hashes=entry_hashes)
        validated_seconds = time.monotonic() - start
        if diagnostics is not None:
            collect_diagnostics(apk, diagnostics)
        return {**proof, "build_seconds": build_seconds, "validated_seconds": validated_seconds,
                "remote_action_hits": None, "unsigned_entries": entry_hashes}

    cache_ops = runpy.run_path(str(ROOT / "scripts/run-android-repository-cache.py"))
    with tempfile.TemporaryDirectory(prefix="single-abi-bazel-", dir=runner_temp) as scratch:
        root = pathlib.Path(scratch)
        output_base, repo_cache = root / "output", root / "repositories"
        profile = root / "matched-bazel-profile.json.gz" if diagnostics is not None else None
        bep = root / "matched-bazel-bep.json" if diagnostics is not None else None
        command = WARM["bazel_command"](runner_temp, seed=stage == "seed", profile=profile,
                                       output_base=output_base, repository_cache=repo_cache,
                                       android_platforms=f"@rules_android//:{ABI}")
        if bep is not None:
            command.append(f"--build_event_json_file={bep}")
        if bep is not None or kernel_compression is not None:
            command.append("--remote_download_outputs=toplevel")
        try:
            start = time.monotonic()
            build_seconds, hits = WARM["run_bazel"](command, cwd=app)
            print(f"Bazel remote action hits: {hits}", flush=True)
            if (stage == "warm") != (hits > 0):
                raise SystemExit(f"Unexpected remote action cache reuse for {stage}")
            apk = app / "bazel-bin/android/app/buzz.apk"
            proof = apk_proof(apk)
            if kernel_compression is not None:
                proof.update(kernel_proof(apk, kernel_compression))
            validated_seconds = time.monotonic() - start
            if diagnostics is not None:
                collect_diagnostics(apk, diagnostics, profile=profile, bep=bep)
            return {**proof, "build_seconds": build_seconds, "validated_seconds": validated_seconds,
                    "remote_action_hits": hits}
        finally:
            cache_ops["reset_output_base"](app, output_base)
            if repo_cache.exists():
                cache_ops["remove_tree"](repo_cache)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("stock", "bazel"), required=True)
    parser.add_argument("--stage", choices=("seed", "warm"), required=True)
    parser.add_argument("--app", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--diagnostics", type=pathlib.Path)
    parser.add_argument("--kernel-compression", choices=("stored", "deflated"))
    args = parser.parse_args()
    if args.kernel_compression is not None and args.engine != "bazel":
        parser.error("--kernel-compression requires --engine bazel")
    app = args.app.resolve()
    runner_temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve()
    inputs = WARM["inputs"](ROOT / ".github/android-cold-benchmark-inputs.json")
    check_revision(app, inputs["app_sha"])
    if args.engine == "bazel":
        check_revision(app / ".ci-rules", inputs["rules_sha"])

    with kernel_packaging(app, args.kernel_compression):
        proof = measure(app, args.engine, args.stage, runner_temp, args.diagnostics, args.kernel_compression)
    proof.update(run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                 engine=args.engine, stage=args.stage, abi=ABI, app_sha=inputs["app_sha"], rules_sha=inputs["rules_sha"],
                 image=f"{os.environ['ImageOS']}/{os.environ['ImageVersion']}", cpus=os.cpu_count(),
                 mem_kib=int(pathlib.Path("/proc/meminfo").read_text().split("MemTotal:", 1)[1].split()[0]))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(proof, sort_keys=True, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
