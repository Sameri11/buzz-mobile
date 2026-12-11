#!/usr/bin/env python3
"""Collect bounded, comparable APK and Bazel diagnostics outside the timing window."""

import argparse
import heapq
import json
import pathlib
import re
import runpy
import zipfile


ABI = "x86_64"
KERNEL = "assets/flutter_assets/kernel_blob.bin"
SAFE_ENTRY = re.compile(r"[a-zA-Z0-9_./$@+ -]{1,180}")


def group(name):
    if name == KERNEL:
        return "dart_kernel"
    if name == f"lib/{ABI}/libflutter.so":
        return "flutter_engine"
    if name.startswith("lib/"):
        return "other_native"
    if re.fullmatch(r"classes\d*\.dex", name):
        return "dex"
    if name.startswith("assets/"):
        return "assets"
    if name.startswith("res/") or name == "resources.arsc":
        return "resources"
    return "other"


def apk_summary(path):
    groups = {}
    native_abis = set()
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        for entry in entries:
            name = entry.filename
            if entry.is_dir():
                continue
            if name.startswith("lib/") and name.endswith(".so"):
                native_abis.add(name.split("/", 2)[1])
            kind = group(name)
            counts = groups.setdefault(kind, {"entries": 0, "bytes": 0, "compressed_bytes": 0})
            counts["entries"] += 1
            counts["bytes"] += entry.file_size
            counts["compressed_bytes"] += entry.compress_size
        if native_abis != {ABI}:
            raise ValueError(f"expected only {ABI} native libraries in {path.name}")
        largest = [{"entry": entry.filename, "bytes": entry.file_size, "compressed_bytes": entry.compress_size}
                   for entry in heapq.nlargest(15, (item for item in entries if SAFE_ENTRY.fullmatch(item.filename)),
                                              key=lambda item: item.compress_size)]
    return {"apk_bytes": path.stat().st_size, "groups": groups, "largest_entries": largest}


def network_summary(path):
    if path is None:
        return None
    with path.open() as stream:
        for line in stream:
            event = json.loads(line)
            if "buildMetrics" not in event:
                continue
            stats = event["buildMetrics"].get("networkMetrics", {}).get("systemNetworkStats", {})
            totals = {}
            for key in ("bytesRecv", "bytesSent"):
                value = stats.get(key)
                if isinstance(value, str) and value.isdecimal():
                    value = int(value)
                if type(value) is int and value >= 0:
                    totals[key] = value
            return totals or None
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apk", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--profile", type=pathlib.Path)
    parser.add_argument("--bep", type=pathlib.Path)
    args = parser.parse_args()
    report = apk_summary(args.apk)
    if args.profile is not None:
        profile = runpy.run_path(str(pathlib.Path(__file__).with_name("profile-android.py")))
        report["bazel"] = profile["trace_summary"](args.profile)
        report["bazel"]["runner_network_bytes"] = network_summary(args.bep)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
