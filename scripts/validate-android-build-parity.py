#!/usr/bin/env python3
"""Fail-closed structural checks for stock and Bazel Buzz debug APKs."""

import hashlib
import json
import pathlib
import re
import subprocess
import sys
import zipfile

EXPECTED_ABIS = {
    "arm64-v8a": (2, 183, "android_arm64"),
    "x86_64": (2, 62, "android_x64"),
    "armeabi-v7a": (1, 40, "android_arm"),
}
REQUIRED_ASSETS = {
    f"assets/flutter_assets/{path}"
    for path in (
        "kernel_blob.bin",
        "NativeAssetsManifest.json",
        "shaders/toast_island.frag",
        "shaders/onboarding_wordmark.frag",
        "shaders/stretch_effect.frag",
    )
}
REQUIRED_NATIVE_ASSETS = {
    "package:sqlite3/src/ffi/libsqlite3.g.dart": "libsqlite3.so",
    "package:buzz_secp256k1/src/bindings.dart": "libbuzz_secp256k1.so",
}
REQUIRED_LIBS = {"libflutter.so", "libdartjni.so", *REQUIRED_NATIVE_ASSETS.values()}


class ParityError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ParityError(message)


def tool(*args):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    require(result.returncode == 0, f"{' '.join(args)} exited {result.returncode}\n{result.stdout}")
    return result.stdout


def verify_debug_signature(path):
    signature = tool("apksigner", "verify", "--print-certs", str(path))
    subjects = re.findall(r"^Signer #\d+ certificate DN: (.+)$", signature, re.M)
    require(len(subjects) == 1 and sorted(part.strip() for part in subjects[0].split(",")) == ["C=US", "CN=Android Debug", "O=Android"],
            f"{path}: expected one Android debug signer, got {subjects!r}")
    return subjects[0]


def inspect(path):
    return inspect_abis(path, EXPECTED_ABIS)


def inspect_abis(path, expected_abis):
    path = pathlib.Path(path)
    require(path.is_file(), f"missing APK: {path}")
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    print(f"{path}: SHA256={digest}; bytes={path.stat().st_size}")
    with zipfile.ZipFile(path) as apk:
        names = set(apk.namelist())
        bad = apk.testzip()
        require(bad is None, f"{path}: corrupt ZIP entry {bad}")
        require(REQUIRED_ASSETS <= names, f"{path}: missing assets: {sorted(REQUIRED_ASSETS - names)}")
        manifest = json.loads(apk.read("assets/flutter_assets/NativeAssetsManifest.json"))
        code_assets = manifest.get("native-assets", {})
        abi_libs = {}
        for name in names:
            if name.startswith("lib/") and name.endswith(".so"):
                _, abi, lib = name.split("/", 2)
                abi_libs.setdefault(abi, set()).add(lib)
        require(abi_libs.keys() == expected_abis.keys(),
                f"{path}: native ABIs {sorted(abi_libs)}, expected {sorted(expected_abis)}")
        for abi, (expected_class, expected_machine, dart_abi) in expected_abis.items():
            libs = abi_libs[abi]
            require(REQUIRED_LIBS <= libs, f"{path}: {abi} lacks libraries: {sorted(REQUIRED_LIBS - libs)}")
            mappings = code_assets.get(dart_abi, {})
            for asset, lib in REQUIRED_NATIVE_ASSETS.items():
                require(mappings.get(asset) == ["absolute", lib], f"{path}: {dart_abi} lacks mapping for {asset}")
            for lib in sorted(libs):
                name = f"lib/{abi}/{lib}"
                with apk.open(name) as entry:
                    elf = entry.read(20)
                require(len(elf) == 20 and elf[:4] == b"\x7fELF" and elf[5] == 1, f"{path}: {name} is not little-endian ELF")
                actual = (elf[4], int.from_bytes(elf[18:20], "little"))
                require(actual == (expected_class, expected_machine), f"{path}: {name} has wrong ELF class/machine: {actual}")
    badging = tool("aapt", "dump", "badging", str(path))
    require(re.search(r"^package: name='xyz\.block\.buzz\.mobile' versionCode='1' versionName='0\.0\.0'", badging, re.M),
            f"{path}: wrong package id or version")
    require(re.search(r"^sdkVersion:'29'", badging, re.M), f"{path}: min SDK is not 29")
    require(re.search(r"^targetSdkVersion:'36'", badging, re.M), f"{path}: target SDK is not 36")
    xml = tool("aapt", "dump", "xmltree", str(path), "AndroidManifest.xml")
    require(re.search(r"android:debuggable[^\n]*=(?:true|\(type 0x12\)0xffffffff)", xml, re.I) is not None, f"{path}: manifest is not debuggable")
    for name in ("firebase_messaging_auto_init_enabled", "io.sentry.breadcrumbs.network-events"):
        require(re.search(rf'android:name[^\n]*="{re.escape(name)}"[^\n]*\n\s*A: android:value[^\n]*=\(type 0x12\)0x0\b', xml),
                f"{path}: {name} is not explicitly disabled")
    subject = verify_debug_signature(path)
    print(f"{path}: ABIs={','.join(expected_abis)}; debuggable; signer={subject}")
    for abi, libs in sorted(abi_libs.items()):
        print(f"  {abi}: {', '.join(sorted(libs))}")
    permissions = set(re.findall(r"^uses-permission(?:-sdk-\d+)?: .*$", badging, re.M))
    assets = {name for name in names if name.startswith("assets/flutter_assets/") and not name.endswith("/")}
    return digest, permissions, assets


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: validate-android-build-parity.py STOCK.apk BAZEL.apk")
    results = []
    for path in sys.argv[1:]:
        try:
            results.append(inspect(path))
        except ParityError as error:
            print(f"FAIL: {error}", file=sys.stderr)
    if len(results) != 2:
        raise SystemExit(1)
    stock, bazel = results
    for label, left, right in zip(("permissions", "Flutter assets"), stock[1:], bazel[1:]):
        for side, difference in (("stock only", left - right), ("Bazel only", right - left)):
            print(f"{label} ({side}, {len(difference)}): {', '.join(sorted(difference)[:30]) or 'none'}")
    if stock[0] != bazel[0]:
        print("Stock and Bazel APK hashes differ; cross-engine byte equality is not required.")


if __name__ == "__main__":
    main()
