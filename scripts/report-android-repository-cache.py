#!/usr/bin/env python3
"""Validate and compare cold vs primed Bazel repository caches within each VM."""

import argparse
import json
import math
import pathlib
import re
import statistics
import sys


REMOTE_HITS = 6017
REPEATS = range(4)
PAIR_JOB = re.compile(r"(?:repository-cache-pairs / )?repository-cache-pair-([0-3])")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def read_json(path):
    return json.loads(path.read_text())


def validate(rows, jobs, inputs, run_id, attempt):
    require(type(jobs) is list, "missing GitHub jobs array")
    accepted = {}
    for job in jobs:
        name = job["name"]
        match = PAIR_JOB.fullmatch(name)
        if name != "seed-bazel" and not match:
            continue
        key = int(match[1]) if match else name
        require(key not in accepted, f"duplicate provider job: {name}")
        require(job["run_id"] == run_id and job["run_attempt"] == attempt
                and job["conclusion"] == "success", f"wrong or unsuccessful provider job: {name}")
        accepted[key] = job["id"]
    require(accepted.keys() == {"seed-bazel", *REPEATS}, "missing seed or paired provider jobs")
    require(len(set(accepted.values())) == len(accepted), "duplicate provider job IDs")
    require(len(rows) == len(REPEATS), "expected four pair artifacts")

    pairs = []
    for repeat in REPEATS:
        row = rows.get(f"buzz-repository-cache-{repeat}")
        prefix = f"pair {repeat}: "
        require(type(row) is dict, prefix + "missing pair artifact")
        require((row["run_id"], row["attempt"], row["repeat"]) == (run_id, attempt, repeat),
                prefix + "run, attempt, or repeat differs from artifact identity")
        require(all(row[key] == inputs[key] for key in ("app_sha", "rules_sha")), prefix + "frozen revision differs")
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", row["image"])
                and "unknown" not in row["image"].lower(), prefix + "missing actual runner image")
        require(all(type(row[key]) is int and row[key] > 0 for key in ("cpus", "mem_kib")),
                prefix + "missing runner capacity")
        require(seconds(row["prewarm_seconds"]) and row["prewarm_seconds"] > 0, prefix + "invalid prewarm duration")
        expected = ["warm", "cold"] if repeat % 2 else ["cold", "warm"]
        require([leg["condition"] for leg in row["legs"]] == expected, prefix + "wrong leg order")
        for leg in row["legs"]:
            condition = leg["condition"]
            entries = leg["cache_entries_before"]
            require(type(entries) is int and (entries > 0 if condition == "warm" else entries == 0),
                    prefix + f"incorrect initial {condition} cache state")
            require(leg["apk_sha256"] == inputs["bazel_apk_sha256"], prefix + "signed APK hash differs")
            require(type(leg["remote_action_hits"]) is int and leg["remote_action_hits"] == REMOTE_HITS,
                    prefix + "unexpected remote action reuse")
            build, validated = leg["build_seconds"], leg["validated_seconds"]
            require(seconds(build) and build > 0 and seconds(validated) and validated >= build,
                    prefix + "invalid build or validation duration")
            for name in ("repository_fetch", "remote_output_download"):
                span = leg["event_spans"][name]
                require(type(span["count"]) is int and span["count"] >= 0
                        and seconds(span["wall_coverage_seconds"])
                        and span["wall_coverage_seconds"] <= build + 0.01,
                        prefix + f"invalid {name} profile span")
            require(condition != "cold" or leg["event_spans"]["repository_fetch"]["count"] > 0,
                    prefix + "no cold repository fetch spans")
        pairs.append((row, {leg["condition"]: leg for leg in row["legs"]}))
    return pairs


def span(leg, name):
    return leg["event_spans"][name]["wall_coverage_seconds"]


def report(pairs, run_id, attempt):
    lines = [
        "## Paired Bazel repository cache benchmark",
        "",
        f"Run {run_id}, attempt {attempt}. Four VMs, each running both conditions; order alternates. "
        f"All APKs matched the frozen signed SHA-256 and all legs reported {REMOTE_HITS:,} remote action hits.",
        "",
        "| Pair / order | Runner | Cold build (s) | Warm build (s) | Build saved (s) | Cold / warm to validated APK (s) | Prime (s) | Warm cache entries |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    traces, builds, validated, primes = [], [], [], []
    for row, legs in pairs:
        cold, warm = legs["cold"], legs["warm"]
        order = " → ".join(leg["condition"] for leg in row["legs"])
        runner = f'{row["image"]} / {row["cpus"]} CPUs / {row["mem_kib"] // 1024} MiB'
        build_saved = cold["build_seconds"] - warm["build_seconds"]
        valid_saved = cold["validated_seconds"] - warm["validated_seconds"]
        prime = row["prewarm_seconds"]
        builds.append(build_saved)
        validated.append(valid_saved)
        primes.append(prime)
        lines.append(f'| {row["repeat"]} / {order} | {runner} | {cold["build_seconds"]:.1f} | '
                     f'{warm["build_seconds"]:.1f} | {build_saved:+.1f} | '
                     f'{cold["validated_seconds"]:.1f} / {warm["validated_seconds"]:.1f} | '
                     f'{prime:.1f} | {warm["cache_entries_before"]} |')
        traces.append(f'| {row["repeat"]} | {span(cold, "repository_fetch"):.1f} / {span(warm, "repository_fetch"):.1f} | '
                      f'{span(cold, "remote_output_download"):.1f} / {span(warm, "remote_output_download"):.1f} |')
    net = [saved - prime for saved, prime in zip(builds, primes)]
    lines += [
        "",
        f"Median seconds saved (positive favors warm): **{statistics.median(builds):+.1f}** build "
        f"(range {min(builds):+.1f}–{max(builds):+.1f}), **{statistics.median(validated):+.1f}** to validation. "
        f"Priming median: {statistics.median(primes):.1f}s; build savings minus priming: {statistics.median(net):+.1f}s median.",
        "",
        "| Pair | Repository fetch (cold / warm s) | Remote output download (cold / warm s) |",
        "|---|---:|---:|",
        *traces,
        "",
        "Trace spans are union wall coverage within each category; categories can overlap. "
        "Priming ran outside both timers. This measures reuse of local repository caches with a warm action cache, "
        "not the cost to restore a cache across VMs or a comparison to Flutter.",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("inputs", "rows", "jobs"):
        parser.add_argument(f"--{key}", type=pathlib.Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()
    try:
        inputs = read_json(args.inputs)
        jobs = read_json(args.jobs)["jobs"]
        rows = {path.parent.name: read_json(path) for path in args.rows.glob("buzz-repository-cache-*/pair.json")}
        pairs = validate(rows, jobs, inputs, args.run_id, args.attempt)
        print(report(pairs, args.run_id, args.attempt))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"repository-cache evidence rejected: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
