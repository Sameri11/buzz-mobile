#!/usr/bin/env python3
"""Validate the two seeds and one paired warm x86-64 Buzz Android comparison."""

import argparse
import json
import math
import pathlib
import re
import sys


ENGINES = ("stock", "bazel")


def require(predicate, message):
    if not predicate:
        raise ValueError(message)


def load_proof(root, stage, engine, inputs, run_id, attempt):
    path = root / f"{stage}-{engine}.json"
    proof = json.loads(path.read_text())
    label = f"{stage} {engine}"
    require((proof["run_id"], proof["attempt"], proof["stage"], proof["engine"], proof["abi"])
            == (run_id, attempt, stage, engine, "x86_64"), f"{label}: wrong proof identity")
    require(all(proof[key] == inputs[key] for key in ("app_sha", "rules_sha")),
            f"{label}: wrong source revisions")
    for key in ("apk_sha256", "unsigned_sha256"):
        require(re.fullmatch(r"[0-9a-f]{64}", proof[key]), f"{label}: invalid {key}")
    for key in ("permissions", "flutter_assets"):
        value = proof[key]
        require(type(value) is list and value and all(type(s) is str for s in value)
                and value == sorted(set(value)), f"{label}: invalid {key} inventory")
    for key in ("apk_bytes", "cpus", "mem_kib"):
        require(type(proof[key]) is int and proof[key] > 0, f"{label}: invalid {key}")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", proof["image"])
            and "unknown" not in proof["image"].lower(), f"{label}: missing runner image")
    build, validated = proof["build_seconds"], proof["validated_seconds"]
    require(all(type(value) in (int, float) and math.isfinite(value) for value in (build, validated))
            and validated >= build > 0, f"{label}: invalid timing")
    hits = proof["remote_action_hits"]
    if engine == "stock":
        require(hits is None, f"{label}: unexpected remote action hit count")
    else:
        require(type(hits) is int and (hits > 0 if stage == "warm" else hits == 0),
                f"{label}: wrong observed remote cache reuse")
    return proof


def report(proofs, inputs, run_id, attempt):
    seed_stock, seed_bazel = [load_proof(proofs, "seed", engine, inputs, run_id, attempt) for engine in ENGINES]
    stock, bazel = [load_proof(proofs, "warm", engine, inputs, run_id, attempt) for engine in ENGINES]
    require(stock["unsigned_sha256"] == seed_stock["unsigned_sha256"], "stock unsigned APK changed from seed")
    require(bazel["apk_sha256"] == seed_bazel["apk_sha256"], "Bazel signed APK changed from seed")
    require(all(stock[key] == bazel[key] for key in ("image", "cpus", "mem_kib")), "warm builds differ in runner metadata")
    for key in ("permissions", "flutter_assets"):
        require(stock[key] == bazel[key] == seed_stock[key] == seed_bazel[key], f"different {key} inventories")

    lines = [
        "## Buzz Android single-ABI warm pair",
        "",
        f'Run {run_id}, attempt {attempt}. `x86_64` only, Bazel then stock, on '
        f'{stock["image"]} / {stock["cpus"]} CPUs / {stock["mem_kib"] // 1024} MiB. '
        "Independent x86-64 seeds and fresh workspaces; no Bazel repository cache restored.",
        "",
        "| Engine | Build command (s) | Build to validated APK (s) | APK (MiB) | Seed build (s) |",
        "|---|---:|---:|---:|---:|",
    ]
    for warm, seed in ((stock, seed_stock), (bazel, seed_bazel)):
        lines.append(f'| {warm["engine"]} | {warm["build_seconds"]:.1f} | {warm["validated_seconds"]:.1f} | '
                     f'{warm["apk_bytes"] / (1 << 20):.1f} | {seed["build_seconds"]:.1f} |')
    delta = bazel["build_seconds"] - stock["build_seconds"]
    lines += [
        "",
        f'Bazel minus stock command time: **{delta:+.1f}s**. Bazel reader reported {bazel["remote_action_hits"]:,} remote action hits; '
        'the stock reader restored the exact dependency seed.',
        f'- Bazel signed APK: `{bazel["apk_sha256"]}` (matches Bazel seed).',
        f'- Stock signed APK: `{stock["apk_sha256"]}`; unsigned content: `{stock["unsigned_sha256"]}` (matches stock seed).',
        f'- Equal inventories: {len(stock["permissions"])} permissions and {len(stock["flutter_assets"])} Flutter assets.',
        "",
        "Common runner setup, restoring dependencies, and SDK provisioning are outside the command and validation timers. "
        "One pair, one order: diagnostic only, not a replicated speed verdict or a measurement of the ABI effect.",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=pathlib.Path, required=True)
    parser.add_argument("--proofs", type=pathlib.Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()
    try:
        inputs = json.loads(args.inputs.read_text())
        print(report(args.proofs, inputs, args.run_id, args.attempt))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        print(f"single-ABI evidence rejected: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
