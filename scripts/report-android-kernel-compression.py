#!/usr/bin/env python3
"""Validate and report paired stored/deflated debug kernel APK builds."""

import argparse
import json
import pathlib
import re
import runpy
import statistics
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
MATCHED = runpy.run_path(str(ROOT / "scripts/report-android-matched-warm.py"))
read_json, require, interval, finite = (MATCHED[name] for name in ("read_json", "require", "interval", "finite"))
VARIANTS = ("stored", "deflated")
RUNNER = ("image", "cpus", "mem_kib")
BLOCKS = range(1, 5)


def load_proof(path, inputs, run_id, attempt, stage, variant):
    proof = MATCHED["load_proof"](path, inputs, run_id, attempt, stage, "bazel")
    label = path.name
    require(re.fullmatch(r"[0-9a-f]{64}", proof["other_zip_methods_sha256"]), f"{label}: invalid ZIP methods digest")
    require(proof["kernel_compression"] == variant, f"{label}: wrong kernel variant")
    kernel = proof["kernel"]
    require(type(kernel["method"]) is int and type(kernel["bytes"]) is int and kernel["bytes"] > 0
            and type(kernel["compressed_bytes"]) is int and kernel["compressed_bytes"] > 0,
            f"{label}: invalid kernel proof")
    require(kernel["method"] == (0 if variant == "stored" else 8), f"{label}: wrong ZIP method")
    require((kernel["compressed_bytes"] == kernel["bytes"] if variant == "stored"
             else kernel["compressed_bytes"] < kernel["bytes"]), f"{label}: invalid kernel size")
    require(proof["permissions"] and proof["flutter_assets"], f"{label}: missing APK inventory")
    return proof


def load_seeds(directory, run_id, attempt):
    pins = read_json(ROOT / ".github/android-cold-benchmark-inputs.json")
    seeds = {}
    for variant in VARIANTS:
        path = directory / f"buzz-kernel-seed-{attempt}-{variant}" / "seed.json"
        proof = load_proof(path, pins, run_id, attempt, "seed", variant)
        diag = read_json(path.parent / "diagnostics.json")
        validate_diagnostics(diag, proof, path.name)
        seeds[variant] = proof
    validate_pair(seeds["stored"], seeds["deflated"], "seed")
    return seeds


def validate_pair(stored, deflated, label):
    for field in ("unsigned_sha256", "permissions", "flutter_assets", "other_zip_methods_sha256"):
        require(stored[field] == deflated[field], f"{label}: variants differ in {field}")
    require(stored["kernel"]["bytes"] == deflated["kernel"]["bytes"], f"{label}: raw kernel length differs")
    require(stored["apk_bytes"] > deflated["apk_bytes"], f"{label}: deflated APK is not smaller")
    require(stored["apk_sha256"] != deflated["apk_sha256"], f"{label}: variant APK fingerprints are not unique")


def validate_diagnostics(diag, proof, label):
    require(diag["apk_bytes"] == proof["apk_bytes"] and diag.get("groups"), f"{label}: diagnostic APK mismatch")
    kernel_group = diag["groups"].get("dart_kernel")
    require(kernel_group and kernel_group.get("entries") == 1 and kernel_group.get("bytes") == proof["kernel"]["bytes"]
            and kernel_group.get("compressed_bytes") == proof["kernel"]["compressed_bytes"],
            f"{label}: diagnostic kernel mismatch")
    bazel = diag.get("bazel")
    require(bazel and bazel.get("phases"), f"{label}: missing Bazel phases")
    require(isinstance(bazel.get("event_spans"), dict), f"{label}: invalid Bazel event spans")

def verify_block(number, directory, seeds, run_id, attempt):
    plan = read_json(directory / "block.json")
    order = VARIANTS if number % 2 else tuple(reversed(VARIANTS))
    require((plan["run_id"], plan["attempt"], plan["number"], tuple(plan["order"]))
            == (run_id, attempt, number, order), f"block {number}: wrong identity or order")
    rows, diags = {}, {}
    for variant in order:
        path = directory / f"{variant}.json"
        row = load_proof(path, seeds[variant], run_id, attempt, "warm", variant)
        require(all(plan[key] == row[key] for key in RUNNER), f"block {number} {variant}: runner mismatch")
        seed = seeds[variant]
        require(row["apk_sha256"] == seed["apk_sha256"] and row["unsigned_sha256"] == seed["unsigned_sha256"],
                f"block {number} {variant}: signed/unsigned APK differs from seed")
        for key in ("apk_bytes", "kernel", "other_zip_methods_sha256", "permissions", "flutter_assets"):
            require(row[key] == seed[key], f"block {number} {variant}: {key} differs from seed")
        diag = read_json(directory / f"{variant}-diagnostics.json")
        validate_diagnostics(diag, row, f"block {number} {variant}")
        rows[variant], diags[variant] = row, diag
    validate_pair(rows["stored"], rows["deflated"], f"block {number}")
    require(rows["stored"]["remote_action_hits"] == rows["deflated"]["remote_action_hits"],
            f"block {number}: unequal warm hit count")
    return plan, rows, diags


def cohort_result(rows, field):
    stored = [row["stored"][field] for _, row in rows]
    deflated = [row["deflated"][field] for _, row in rows]
    delta = [b - a for a, b in zip(stored, deflated)]
    verdict = MATCHED["verdict"](stored, deflated, True)
    verdict = {"Stock faster": "Stored faster", "Bazel faster": "Deflated faster"}.get(verdict, verdict)
    return " | ".join((interval(stored), interval(deflated), interval(delta), verdict))


def report(blocks, seeds, run_id, attempt):
    lines = [f"## Buzz debug kernel compression — run {run_id}, attempt {attempt}", "",
             "| Pair | Order | Runner | Stored command / validated (s) | Deflated command / validated (s) | Paired validated delta (s) | APK delta (B) | Kernel delta (B) | Hits |",
             "|---:|---|---|---:|---:|---:|---:|---:|---:|"]
    cohorts = {}
    for plan, rows, _ in blocks:
        cohort = (plan["image"], plan["cpus"], round(plan["mem_kib"] / (1 << 20)))
        cohorts.setdefault(cohort, []).append((plan, rows))
        stored, deflated = rows["stored"], rows["deflated"]
        lines.append(f"| {plan['number']} | {' → '.join(plan['order'])} | {plan['image']}, {plan['cpus']} CPUs, "
                     f"{plan['mem_kib'] // 1024} MiB | {stored['build_seconds']:.1f} / {stored['validated_seconds']:.1f} | "
                     f"{deflated['build_seconds']:.1f} / {deflated['validated_seconds']:.1f} | "
                     f"{deflated['validated_seconds'] - stored['validated_seconds']:+.1f} | "
                     f"{deflated['apk_bytes'] - stored['apk_bytes']} | "
                     f"{deflated['kernel']['compressed_bytes'] - stored['kernel']['compressed_bytes']} | "
                     f"{stored['remote_action_hits']} / {deflated['remote_action_hits']} |")
    lines += ["", "## Cohorts", "",
              "| Image / CPUs / rounded GiB RAM | Pairs | Window | Stored (s) | Deflated (s) | Paired delta (s) | Verdict |",
              "|---|---:|---|---:|---:|---:|---|"]
    for (image, cpus, ram), pairs in sorted(cohorts.items()):
        for window, field in (("Command", "build_seconds"), ("Validated", "validated_seconds")):
            lines.append(f"| {image} / {cpus} / {ram} | {len(pairs)} | {window} | {cohort_result(pairs, field)} |")
    lines += ["", "## Seed costs", "", "| Variant | Build (s) | Validated (s) | APK (B) | Kernel raw / compressed (B) |", "|---|---:|---:|---:|---:|"]
    for variant in VARIANTS:
        seed = seeds[variant]
        lines.append(f"| {variant} | {seed['build_seconds']:.1f} | {seed['validated_seconds']:.1f} | {seed['apk_bytes']} | "
                     f"{seed['kernel']['bytes']} / {seed['kernel']['compressed_bytes']} |")
    lines += ["", "## Bounded diagnostics", "", "Trace spans can overlap and may omit short events. Runner RX is not cache-specific.", "",
              "| Variant | Repository span (s) | Remote download span (s) | Runner RX (MiB) |", "|---|---:|---:|---:|"]
    for variant in VARIANTS:
        ds = [diag[variant] for _, _, diag in blocks]
        bazels = [d["bazel"] for d in ds]
        spans = []
        for name in ("repository_fetch", "remote_output_download"):
            values = [b["event_spans"].get(name, {}).get("wall_coverage_seconds") for b in bazels]
            spans.append(interval(values) if all(finite(v) and v >= 0 for v in values) else "not available")
        rx = [(b.get("runner_network_bytes") or {}).get("bytesRecv") for b in bazels]
        rx_text = interval([v / (1 << 20) for v in rx]) if all(type(v) is int for v in rx) else "not available"
        lines.append(f"| {variant} | {' | '.join(spans)} | {rx_text} |")
    lines += ["", "Validated timings include proof/ZIP validation; build timings are reported alongside to expose validation inflation. Verdicts require at least three pairs in one matching runner cohort, median improvement of at least 10 seconds, and nonoverlapping ranges."]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan_cmd = sub.add_parser("plan")
    plan_cmd.add_argument("number", type=int, choices=BLOCKS)
    plan_cmd.add_argument("block_dir", type=pathlib.Path)
    plan_cmd.add_argument("--image", required=True)
    plan_cmd.add_argument("--cpus", required=True, type=int)
    plan_cmd.add_argument("--mem-kib", required=True, type=int)
    block = sub.add_parser("block")
    block.add_argument("number", type=int, choices=BLOCKS)
    block.add_argument("block_dir", type=pathlib.Path)
    block.add_argument("seed_root", type=pathlib.Path)
    report_cmd = sub.add_parser("report")
    report_cmd.add_argument("blocks_root", type=pathlib.Path)
    report_cmd.add_argument("seed_root", type=pathlib.Path)
    for command in (block, report_cmd, plan_cmd):
        command.add_argument("--run-id", required=True, type=int)
        command.add_argument("--attempt", required=True, type=int)
    args = parser.parse_args()
    if args.command == "plan":
        order = VARIANTS if args.number % 2 else tuple(reversed(VARIANTS))
        require(args.cpus > 0 and args.mem_kib > 0, "invalid runner measurements")
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.image)
                and "unknown" not in args.image.lower(), "invalid runner image")
        plan = {"number": args.number, "order": order, "run_id": args.run_id, "attempt": args.attempt,
                "cpus": args.cpus, "mem_kib": args.mem_kib, "image": args.image}
        args.block_dir.mkdir(parents=True, exist_ok=True)
        (args.block_dir / "block.json").write_text(json.dumps(plan) + "\n")
        for position, variant in enumerate(order, 1):
            print(f"leg{position}={variant}")
        return
    seeds = load_seeds(args.seed_root, args.run_id, args.attempt)
    if args.command == "block":
        verify_block(args.number, args.block_dir, seeds, args.run_id, args.attempt)
        print(f"Block {args.number}: validated stored and deflated kernel APKs.")
    else:
        blocks = [verify_block(number, args.blocks_root / f"buzz-kernel-block-{args.attempt}-{number}",
                               seeds, args.run_id, args.attempt) for number in BLOCKS]
        print(report(blocks, seeds, args.run_id, args.attempt))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, TypeError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
