#!/usr/bin/env python3
"""Validate and summarize cold Android APK benchmark rows and GitHub jobs."""

import argparse
import datetime as dt
import json
import math
import pathlib
import re
import statistics
import sys

RULES_SHA = "2cacb7a65b48bef985b439216d6b045d96d14fce"
ENGINES = {"stock", "bazel"}
HEX = re.compile(r"^[0-9a-f]{64}$")
REV = re.compile(r"^[0-9a-f]{40}$")


class Invalid(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Invalid(message)


def obj(path):
    try:
        value = json.loads(pathlib.Path(path).read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise Invalid(f"cannot read JSON {path}: {e}") from e
    require(isinstance(value, dict), f"{path} must contain a JSON object")
    return value


def timestamp(value, label):
    require(isinstance(value, str), f"{label} missing or non-string timestamp")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(parsed.tzinfo is not None, f"{label} timestamp lacks timezone")
        return parsed
    except ValueError as e:
        raise Invalid(f"{label} has invalid timestamp {value!r}") from e


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--inputs", required=True)
    p.add_argument("--rows", required=True)
    p.add_argument("--jobs", required=True, help="JSON file containing this attempt's REST jobs array")
    p.add_argument("--attempt", required=True, type=int)
    args = p.parse_args()
    try:
        require(args.attempt > 0, "attempt must be positive")
        inputs = obj(args.inputs)
        require(set(inputs) == {"app_sha", "rules_sha", "bazel_apk_sha256", "preflight_run"}, "inputs have wrong fields")
        require(isinstance(inputs["app_sha"], str) and REV.fullmatch(inputs["app_sha"]), "invalid app_sha")
        require(inputs["rules_sha"] == RULES_SHA, "rules_sha differs from frozen revision")
        require(isinstance(inputs["bazel_apk_sha256"], str) and HEX.fullmatch(inputs["bazel_apk_sha256"]), "invalid preflight hash")
        require(type(inputs["preflight_run"]) is int and inputs["preflight_run"] > 0, "invalid preflight_run")
        try:
            jobs_doc = json.loads(pathlib.Path(args.jobs).read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise Invalid(f"cannot read jobs JSON: {e}") from e
        jobs = jobs_doc.get("jobs") if isinstance(jobs_doc, dict) else jobs_doc
        require(isinstance(jobs, list), "jobs JSON must be an array or REST object with jobs array")
        require(len(jobs) == 6, f"expected exactly six jobs, found {len(jobs)}")
        job_by_name = {}
        for job in jobs:
            require(isinstance(job, dict), "job entry must be object")
            name = job.get("name")
            require(isinstance(name, str) and re.fullmatch(r"cold-(stock|bazel)-[012]", name), f"unexpected job name {name!r}")
            require(name not in job_by_name, f"duplicate job {name}")
            job_by_name[name] = job

        rows_dir = pathlib.Path(args.rows)
        expected_names = {f"buzz-cold-{engine}-{repeat}" for engine in ENGINES for repeat in range(3)}
        require(rows_dir.is_dir(), f"rows path is not a directory: {rows_dir}")
        require({entry.name for entry in rows_dir.iterdir() if entry.is_dir()} == expected_names, "row artifact set has missing or extra directories")
        rows = []
        for engine in sorted(ENGINES):
            for repeat in range(3):
                name = f"cold-{engine}-{repeat}"
                artifact_name = f"buzz-{name}"
                row = obj(rows_dir / artifact_name / "row.json")
                require(set(row) == {"engine", "repeat", "attempt", "app_sha", "rules_sha", "sha256", "unsigned_sha256", "build_seconds", "runner"}, f"{name}: wrong row fields")
                require(row["engine"] == engine and type(row["repeat"]) is int and row["repeat"] == repeat, f"{name}: row identity mismatch")
                require(type(row["attempt"]) is int and row["attempt"] == args.attempt, f"{name}: attempt mismatch")
                require(row["app_sha"] == inputs["app_sha"] and row["rules_sha"] == inputs["rules_sha"], f"{name}: revision mismatch")
                for key in ("sha256", "unsigned_sha256"):
                    require(isinstance(row[key], str) and HEX.fullmatch(row[key]), f"{name}: invalid {key}")
                val = row["build_seconds"]
                require(type(val) in (int, float) and math.isfinite(val) and val >= 0, f"{name}: invalid build_seconds")
                runner = row["runner"]
                require(isinstance(runner, dict) and set(runner) == {"image", "cpus", "mem_kib"}, f"{name}: invalid runner")
                require(isinstance(runner["image"], str) and runner["image"], f"{name}: invalid runner image")
                require(type(runner["cpus"]) is int and runner["cpus"] > 0 and type(runner["mem_kib"]) is int and runner["mem_kib"] > 0, f"{name}: invalid runner resources")
                job = job_by_name[name]
                require(job.get("conclusion") == "success", f"{name}: job did not succeed")
                require(type(job.get("run_attempt")) is int and job["run_attempt"] == args.attempt, f"{name}: job attempt mismatch")
                started = timestamp(job.get("started_at"), f"{name} job start")
                completed = timestamp(job.get("completed_at"), f"{name} job completion")
                require(completed >= started, f"{name}: job timestamps reversed")
                steps = job.get("steps")
                require(isinstance(steps, list), f"{name}: missing steps")
                validates = [s for s in steps if isinstance(s, dict) and s.get("name") == "Validate APK"]
                require(len(validates) == 1 and validates[0].get("conclusion") == "success", f"{name}: missing, duplicate, or failed Validate APK step")
                validated_at = timestamp(validates[0].get("completed_at"), f"{name} Validate APK")
                require(started <= validated_at <= completed, f"{name}: validation time outside job duration")
                labels = job.get("labels")
                require(isinstance(labels, list) and all(isinstance(label, str) for label in labels), f"{name}: missing runner labels")
                require("ubuntu-26.04" in labels, f"{name}: provider runner is not ubuntu-26.04")
                validated_seconds = (validated_at - started).total_seconds()
                require(row["build_seconds"] <= validated_seconds + 1, f"{name}: build command exceeds validated time by more than timestamp precision")
                rows.append({**row, "name": name, "validated_seconds": validated_seconds, "runner_minutes": math.ceil((completed - started).total_seconds() / 60)})
        require(set(job_by_name) == {r["name"] for r in rows}, "job set does not match row set")
        gib = 1024 * 1024
        runner_classes = {(r["runner"]["image"], r["runner"]["cpus"], (r["runner"]["mem_kib"] + gib // 2) // gib) for r in rows}
        require(len(runner_classes) == 1, "runner image/CPU/nominal RAM class differs between rows")
        bazel = [r for r in rows if r["engine"] == "bazel"]
        stock = [r for r in rows if r["engine"] == "stock"]
        require(all(r["sha256"] == inputs["bazel_apk_sha256"] for r in bazel), "Bazel signed APK hash differs from preflight")
        require(len({r["unsigned_sha256"] for r in stock}) == 1, "stock unsigned APK content hashes differ")

        def fmt(values):
            return f"median {statistics.median(values):.1f}s; range {min(values):.1f}–{max(values):.1f}s"

        stock_valid = [r["validated_seconds"] for r in stock]
        bazel_valid = [r["validated_seconds"] for r in bazel]
        stock_faster = (statistics.median(bazel_valid) - statistics.median(stock_valid) >= 10
                        and max(stock_valid) < min(bazel_valid))
        bazel_faster = (statistics.median(stock_valid) - statistics.median(bazel_valid) >= 10
                        and max(bazel_valid) < min(stock_valid))
        verdict = "Stock faster" if stock_faster else "Bazel faster" if bazel_faster else "No clear difference"
        print("## Cold Android APK benchmark")
        print(f"\nFrozen app `{inputs['app_sha']}`; rules `{inputs['rules_sha']}`; attempt {args.attempt}. Three validated rows per engine on runner class `{next(iter(runner_classes))[0]}` ({next(iter(runner_classes))[1]} CPUs, {next(iter(runner_classes))[2]} GiB RAM).")
        print("\n| Engine | Validated APK time (provider start → Validate APK completion) | Build-command time (median) | Runner-minutes (sum of per-job round-up) | APK SHA-256s | Unsigned content SHA-256s |\n|---|---:|---:|---:|---|---|")
        for engine, group in (("stock", stock), ("bazel", bazel)):
            print(f"| {engine} | {fmt([r['validated_seconds'] for r in group])} | {statistics.median(r['build_seconds'] for r in group):.1f}s | {sum(r['runner_minutes'] for r in group)} | {'; '.join(r['sha256'] for r in group)} | {'; '.join(r['unsigned_sha256'] for r in group)} |")
        print(f"\n**Verdict: {verdict}.** Validated-APK median difference (stock − Bazel): {statistics.median(stock_valid) - statistics.median(bazel_valid):.1f}s. A faster verdict requires at least 10 seconds and strictly non-overlapping ranges. APK hash equality across engines is not required. This is a cold-only result; it supports no Android-lane or warm/edit conclusion.")
        return 0
    except Invalid as e:
        print(f"Invalid benchmark: {e}\nNo verdict.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
