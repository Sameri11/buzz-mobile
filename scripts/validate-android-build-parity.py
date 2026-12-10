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
PROOF_SCHEMA = "android-build-parity-proof"
PROOF_VERSION = 1
MAX_DELTA_ITEMS = 30


def validate_proof(value, path):
    require(isinstance(value, dict) and set(value) == {
        "schema", "version", "sha256", "permissions", "flutter_assets"
    }, f"{path}: invalid proof fields")
    require(value["schema"] == PROOF_SCHEMA and type(value["version"]) is int
            and value["version"] == PROOF_VERSION,
            f"{path}: unsupported proof schema or version")
    require(isinstance(value["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", value["sha256"]),
            f"{path}: invalid SHA-256")
    for field in ("permissions", "flutter_assets"):
        inventory = value[field]
        require(isinstance(inventory, list) and all(isinstance(item, str) for item in inventory)
                and inventory == sorted(set(inventory)),
                f"{path}: invalid {field} inventory")
    return value


def read_proof(path):
    path = pathlib.Path(path)
    try:
        with path.open(encoding="utf-8") as file:
            return validate_proof(json.load(file), path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ParityError(f"{path}: cannot read proof: {error}") from error


def write_proof(path, result):
    digest, permissions, assets = result
    proof = {
        "schema": PROOF_SCHEMA,
        "version": PROOF_VERSION,
        "sha256": digest,
        "permissions": sorted(permissions),
        "flutter_assets": sorted(assets),
    }
    with pathlib.Path(path).open("w", encoding="utf-8") as file:
        json.dump(proof, file, indent=2)
        file.write("\n")


def compare_results(stock, bazel):
    for label, left, right in zip(("permissions", "Flutter assets"), stock[1:], bazel[1:]):
        for side, difference in (("stock only", left - right), ("Bazel only", right - left)):
            shown = sorted(difference)
            suffix = f", … ({len(shown) - MAX_DELTA_ITEMS} more)" if len(shown) > MAX_DELTA_ITEMS else ""
            print(f"{label} ({side}, {len(shown)}): {', '.join(shown[:MAX_DELTA_ITEMS]) or 'none'}{suffix}")
    if stock[0] != bazel[0]:
        print("Stock and Bazel APK hashes differ; cross-engine byte equality is not required.")


def compare_proofs(stock_path, bazel_path):
    stock = read_proof(stock_path)
    bazel = read_proof(bazel_path)
    print(f"Stock SHA256={stock['sha256']}")
    print(f"Bazel SHA256={bazel['sha256']}")
    compare_results((
        stock["sha256"], set(stock["permissions"]), set(stock["flutter_assets"])
    ), (
        bazel["sha256"], set(bazel["permissions"]), set(bazel["flutter_assets"])
    ))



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
        require(abi_libs.keys() == EXPECTED_ABIS.keys(),
                f"{path}: native ABIs {sorted(abi_libs)}, expected {sorted(EXPECTED_ABIS)}")
        for abi, (expected_class, expected_machine, dart_abi) in EXPECTED_ABIS.items():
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
    print(f"{path}: ABIs={','.join(EXPECTED_ABIS)}; debuggable; signer={subject}")
    for abi, libs in sorted(abi_libs.items()):
        print(f"  {abi}: {', '.join(sorted(libs))}")
    permissions = set(re.findall(r"^uses-permission(?:-sdk-\d+)?: .*$", badging, re.M))
    assets = {name for name in names if name.startswith("assets/flutter_assets/") and not name.endswith("/")}
    return digest, permissions, assets


def main():
    args = sys.argv[1:]
    if len(args) == 3 and args[0] == "--inspect":
        try:
            result = inspect(args[1])
            write_proof(args[2], result)
        except (ParityError, OSError) as error:
            raise SystemExit(f"FAIL: {error}")
        return
    if len(args) == 3 and args[0] == "--compare":
        try:
            compare_proofs(args[1], args[2])
        except ParityError as error:
            raise SystemExit(f"FAIL: {error}")
        return
    if len(args) != 2:
        raise SystemExit(
            "usage: validate-android-build-parity.py [--inspect APK PROOF.json | "
            "--compare STOCK_PROOF.json BAZEL_PROOF.json | STOCK.apk BAZEL.apk]"
        )
    results = []
    for path in args:
        try:
            results.append(inspect(path))
        except ParityError as error:
            print(f"FAIL: {error}", file=sys.stderr)
    if len(results) != 2:
        raise SystemExit(1)
    compare_results(*results)

if __name__ == "__main__":
    main()
