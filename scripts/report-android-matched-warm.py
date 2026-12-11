#!/usr/bin/env python3
"""Validate and report same-runner unchanged-warm Android APK blocks."""

import argparse
import json
import math
import os
import pathlib
import re
import statistics
import sys


ROOT = pathlib.Path(__file__).resolve().parent.parent
APPS = ("buzz", "smooth")
ENGINES = ("stock", "bazel")
INPUT_FILES = {"buzz": "android-cold-benchmark-inputs.json", "smooth": "android-matched-smooth-inputs.json"}
SEEDS = {"buzz": "buzz-single-abi-seed", "smooth": "smooth-matched-seed"}
ORDERS = {
    1: ("buzz-bazel", "buzz-stock", "smooth-bazel", "smooth-stock"),
    2: ("smooth-stock", "smooth-bazel", "buzz-stock", "buzz-bazel"),
    3: ("buzz-stock", "buzz-bazel", "smooth-stock", "smooth-bazel"),
    4: ("smooth-bazel", "smooth-stock", "buzz-bazel", "buzz-stock"),
}
RUNNER = ("image", "cpus", "mem_kib")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text())


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def load_proof(path, inputs, run_id, attempt, stage, engine):
    proof = read_json(path)
    label = path.name
    require((proof["run_id"], proof["attempt"], proof["stage"], proof["engine"], proof["abi"])
            == (run_id, attempt, stage, engine, "x86_64"), f"{label}: wrong proof identity")
    require(all(proof[key] == inputs[key] for key in ("app_sha", "rules_sha")), f"{label}: wrong source revision")
    for key in ("apk_sha256", "unsigned_sha256"):
        require(re.fullmatch(r"[0-9a-f]{64}", proof[key]), f"{label}: invalid {key}")
    for key in ("apk_bytes", "cpus", "mem_kib"):
        require(type(proof[key]) is int and proof[key] > 0, f"{label}: invalid {key}")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", proof["image"])
            and "unknown" not in proof["image"].lower(), f"{label}: invalid runner image")
    build, validated = proof["build_seconds"], proof["validated_seconds"]
    require(finite(build) and finite(validated) and validated >= build > 0, f"{label}: invalid timings")
    hits = proof["remote_action_hits"]
    if engine == "bazel":
        require(type(hits) is int and (hits > 0 if stage == "warm" else hits == 0), f"{label}: wrong cache reuse")
    else:
        require(hits is None, f"{label}: unexpected stock cache hit count")
        if stage == "warm":
            restore, prep = proof["stock_restore_seconds"], proof["stock_prep_seconds"]
            require(finite(restore) and finite(prep) and restore > 0 and prep >= 0,
                    f"{label}: invalid stock restore/preparation timings")
    return proof


def seeds_at(directory, run_id, attempt):
    seeds = {}
    for app in APPS:
        inputs = read_json(ROOT / ".github" / INPUT_FILES[app])
        for engine in ENGINES:
            seed = directory / f"{SEEDS[app]}-{engine}" / f"seed-{engine}.json"
            seeds[f"{app}-{engine}"] = load_proof(seed, inputs, run_id, attempt, "seed", engine)
    return seeds


def verify_block(number, directory, seeds, run_id, attempt):
    plan = read_json(directory / "block.json")
    order = ORDERS[number]
    require((plan["run_id"], plan["attempt"], plan["number"], tuple(plan["order"])) == (run_id, attempt, number, order),
            f"block {number}: wrong block identity or order")
    rows = {}
    diagnostics = {}
    for leg in order:
        app, engine = leg.split("-")
        seed = seeds[leg]
        row = load_proof(directory / f"{leg}.json", seed, run_id, attempt, "warm", engine)
        require(all(plan[key] == row[key] for key in RUNNER), f"block {number} {leg}: differs from block runner")
        identity = "apk_sha256" if engine == "bazel" else "unsigned_sha256"
        require(seed[identity] == row[identity], f"block {number} {leg}: APK content changed from seed")
        if app == "buzz":
            for inventory in ("flutter_assets", "permissions"):
                require(row[inventory] and row[inventory] == seed[inventory] == seeds["buzz-stock"][inventory],
                        f"block {number} {leg}: differing {inventory}")
        diag = read_json(directory / f"{leg}-diagnostics.json")
        require(diag["apk_bytes"] == row["apk_bytes"] and diag["groups"], f"block {number} {leg}: invalid APK inventory")
        require(engine == "stock" or diag["bazel"]["phases"], f"block {number} {leg}: missing Bazel profile")
        rows[leg] = row
        diagnostics[leg] = diag
    return plan, rows, diagnostics


def stock_inputs(row):
    return row["stock_restore_seconds"] + row["stock_prep_seconds"]


def verdict(stock, bazel, comparable):
    if not comparable or min(len(stock), len(bazel)) < 3:
        return "No verdict (insufficient matched blocks)"
    stock_median, bazel_median = statistics.median(stock), statistics.median(bazel)
    if bazel_median - stock_median >= 10 and max(stock) < min(bazel):
        return "Stock faster"
    if stock_median - bazel_median >= 10 and max(bazel) < min(stock):
        return "Bazel faster"
    return "No clear difference"


def interval(values):
    return f"{statistics.median(values):.1f} [{min(values):.1f}, {max(values):.1f}]"


def report(blocks, seeds, run_id, attempt):
    lines = [f"## Buzz and Smooth unchanged-warm `x86_64` APKs — run {run_id}, attempt {attempt}",
             "", "Each block is one VM. The apps retain their own pinned sources and toolchains.", "",
             "| Block | Order | Runner | Buzz stock / Bazel (s) | Smooth stock / Bazel (s) |",
             "|---:|---|---|---:|---:|"]
    cohorts = set()
    for plan, rows, _ in blocks:
        image, cpus, mem = (plan[key] for key in RUNNER)
        cohorts.add((image, cpus, round(mem / (1 << 20))))
        values = tuple(f"{rows[app + '-stock']['validated_seconds']:.1f} / {rows[app + '-bazel']['validated_seconds']:.1f}"
                       for app in APPS)
        lines.append(f"| {plan['number']} | {', '.join(plan['order'])} | {image}, {cpus} CPUs, {mem // 1024} MiB | "
                     f"{values[0]} | {values[1]} |")
    lines += ["", "Validated APK times exclude SDK setup, seed restore and dependency prep. Adding stock restore/prep "
              "shows their measured cost, not total provider job time.", "",
              "| App | Stock command (s) | Bazel command (s) | Stock validated (s) | Bazel validated (s) | "
              "Paired Bazel − stock (s) | Stock with restore/prep (s) | Build-window verdict | Restore-inclusive verdict |",
              "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for app in APPS:
        stock = [rows[f"{app}-stock"] for _, rows, _ in blocks]
        bazel = [rows[f"{app}-bazel"] for _, rows, _ in blocks]
        sv = [row["validated_seconds"] for row in stock]
        bv = [row["validated_seconds"] for row in bazel]
        with_inputs = [row["validated_seconds"] + stock_inputs(row) for row in stock]
        metrics = [interval([row["build_seconds"] for row in engine_rows]) for engine_rows in (stock, bazel)]
        paired = [b - s for s, b in zip(sv, bv)]
        metrics.extend(interval(values) for values in (sv, bv, paired, with_inputs))
        same = len(cohorts) == 1
        lines.append("| " + " | ".join((app, *metrics, verdict(sv, bv, same), verdict(with_inputs, bv, same))) + " |")
    lines += ["", "## Cache and packaging evidence", "",
              "| App | Stock restore (s) | Stock prep (s) | Stock / Bazel seed command (s) | "
              "Stock / Bazel APK (MiB) | Bazel remote hits |",
              "|---|---:|---:|---:|---:|---:|"]
    for app in APPS:
        stock_seed, bazel_seed = (seeds[f"{app}-{engine}"] for engine in ENGINES)
        stock = [rows[f"{app}-stock"] for _, rows, _ in blocks]
        bazel = [rows[f"{app}-bazel"] for _, rows, _ in blocks]
        restore = interval([row["stock_restore_seconds"] for row in stock])
        prep = interval([row["stock_prep_seconds"] for row in stock])
        stock_size, bazel_size = (statistics.median(row["apk_bytes"] for row in rows) / (1 << 20) for rows in (stock, bazel))
        hits = interval([row["remote_action_hits"] for row in bazel])
        lines.append(f"| {app} | {restore} | {prep} | {stock_seed['build_seconds']:.1f} / {bazel_seed['build_seconds']:.1f} | "
                     f"{stock_size:.1f} / {bazel_size:.1f} | {hits} |")
    lines += ["", "| App | Bazel repository span (s) | Bazel remote download span (s) | Bazel runner RX (MiB) | "
              "Largest APK compressed-size changes (Bazel − stock) |", "|---|---:|---:|---:|---|"]
    for app in APPS:
        bazel_diags = [diags[f"{app}-bazel"] for _, _, diags in blocks]
        spans = [interval([diag["bazel"]["event_spans"][key]["wall_coverage_seconds"] for diag in bazel_diags])
                 for key in ("repository_fetch", "remote_output_download")]
        network = [(diag["bazel"].get("runner_network_bytes") or {}).get("bytesRecv") for diag in bazel_diags]
        rx = interval([value / (1 << 20) for value in network]) if all(type(value) is int for value in network) else "not available"
        stock_groups = blocks[0][2][f"{app}-stock"]["groups"]
        bazel_groups = bazel_diags[0]["groups"]
        deltas = {key: bazel_groups.get(key, {}).get("compressed_bytes", 0) - stock_groups.get(key, {}).get("compressed_bytes", 0)
                  for key in stock_groups.keys() | bazel_groups.keys()}
        largest = sorted(deltas, key=lambda key: (-abs(deltas[key]), key))[:3]
        delta_text = ", ".join(f"{key}: {deltas[key] / (1 << 20):+.1f} MiB" for key in largest)
        lines.append(f"| {app} | {' | '.join(spans)} | {rx} | {delta_text} |")
    lines += ["", "Ranges are min–max around medians. Trace spans can overlap and may omit short events. RX includes all "
              "runner traffic counted by Bazel, not just CAS downloads. Inspect per-block artifacts for bounded critical-path "
              "names and ZIP entry data. APK sizes do not measure cache transfer."]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "block", "report"):
        command = sub.add_parser(name)
        if name != "report":
            command.add_argument("number", type=int, choices=ORDERS)
        command.add_argument("evidence", type=pathlib.Path)
        if name != "plan":
            command.add_argument("seeds", type=pathlib.Path)
            command.add_argument("--run-id", required=True, type=int)
            command.add_argument("--attempt", required=True, type=int)
    args = parser.parse_args()
    if args.command == "plan":
        order = ORDERS[args.number]
        mem = pathlib.Path("/proc/meminfo").read_text().split("MemTotal:", 1)[1].split()[0]
        plan = {"number": args.number, "order": order, "run_id": int(os.environ["GITHUB_RUN_ID"]),
                "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]), "cpus": os.cpu_count(), "mem_kib": int(mem),
                "image": f"{os.environ['ImageOS']}/{os.environ['ImageVersion']}"}
        args.evidence.mkdir(parents=True, exist_ok=True)
        (args.evidence / "block.json").write_text(json.dumps(plan) + "\n")
        for position, leg in enumerate(order, 1):
            print(f"leg{position}={leg}")
        return
    seeds = seeds_at(args.seeds, args.run_id, args.attempt)
    if args.command == "block":
        verify_block(args.number, args.evidence, seeds, args.run_id, args.attempt)
        print(f"Block {args.number}: all four exact `x86_64` warm APKs match their seeds.")
        return
    paths = [args.evidence / f"android-matched-block-{args.attempt}-{number}" for number in ORDERS]
    blocks = [verify_block(number, path, seeds, args.run_id, args.attempt) for number, path in zip(ORDERS, paths)]
    print(report(blocks, seeds, args.run_id, args.attempt))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"Matched benchmark evidence rejected: {error}", file=sys.stderr)
        raise SystemExit(2) from None
