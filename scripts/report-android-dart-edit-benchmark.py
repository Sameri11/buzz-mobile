#!/usr/bin/env python3
"""Validate and summarize warm Android APK benchmark rows and GitHub jobs."""

import argparse
import datetime as dt
import json
import math
import pathlib
import re
import statistics
import sys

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
        require(set(inputs) == {"app_sha", "rules_sha", "bazel_unsigned_sha256", "preflight_run"}, "inputs have wrong fields")
        require(isinstance(inputs["app_sha"], str) and REV.fullmatch(inputs["app_sha"]), "invalid app_sha")
        require(isinstance(inputs["rules_sha"], str) and REV.fullmatch(inputs["rules_sha"]), "invalid rules_sha")
        require(isinstance(inputs["bazel_unsigned_sha256"], str) and HEX.fullmatch(inputs["bazel_unsigned_sha256"]), "invalid preflight content hash")
        require(type(inputs["preflight_run"]) is int and inputs["preflight_run"] > 0, "invalid preflight_run")
        try:
            jobs_doc = json.loads(pathlib.Path(args.jobs).read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise Invalid(f"cannot read jobs JSON: {e}") from e
        jobs = jobs_doc.get("jobs") if isinstance(jobs_doc, dict) else jobs_doc
        require(isinstance(jobs, list), "jobs JSON must be an array or REST object with jobs array")
        require(len(jobs) == 8, f"expected exactly eight jobs, found {len(jobs)}")
        job_by_name = {}
        for job in jobs:
            require(isinstance(job, dict), "job entry must be object")
            name = job.get("name")
            require(isinstance(name, str) and (name in {"seed-stock", "seed-bazel"} or re.fullmatch(r"edit-(stock|bazel)-[012]", name)), f"unexpected job name {name!r}")
            require(name not in job_by_name, f"duplicate job {name}")
            job_by_name[name] = job

        rows_dir = pathlib.Path(args.rows)
        expected_names = {f"buzz-edit-{engine}-{repeat}" for engine in ENGINES for repeat in range(3)}
        require(rows_dir.is_dir(), f"rows path is not a directory: {rows_dir}")
        require({entry.name for entry in rows_dir.iterdir() if entry.is_dir()} == expected_names, "row artifact set has missing or extra directories")
        rows = []
        gib = 1024 * 1024
        for engine in sorted(ENGINES):
            for repeat in range(3):
                name = f"edit-{engine}-{repeat}"
                row = obj(rows_dir / f"buzz-{name}" / "row.json")
                require(set(row) == {"engine", "repeat", "attempt", "app_sha", "rules_sha", "sha256", "unsigned_sha256", "kernel_sha256", "build_seconds", "runner", "cache"}, f"{name}: wrong row fields")
                require(row["engine"] == engine and type(row["repeat"]) is int and row["repeat"] == repeat, f"{name}: row identity mismatch")
                require(type(row["attempt"]) is int and row["attempt"] == args.attempt, f"{name}: attempt mismatch")
                require(row["app_sha"] == inputs["app_sha"] and row["rules_sha"] == inputs["rules_sha"], f"{name}: revision mismatch")
                cache = row["cache"]
                if engine == "stock":
                    require(isinstance(cache, dict) and set(cache) == {"seed_restored"} and cache["seed_restored"] is True, f"{name}: invalid stock seed cache evidence")
                else:
                    require(isinstance(cache, dict) and set(cache) == {"remote_hits"} and type(cache["remote_hits"]) is int and cache["remote_hits"] > 0, f"{name}: invalid Bazel remote-hit evidence")
                for key in ("sha256", "unsigned_sha256", "kernel_sha256"):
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
                runner_class = (runner["image"], runner["cpus"], (runner["mem_kib"] + gib // 2) // gib)
                rows.append({**row, "name": name, "validated_seconds": validated_seconds, "runner_minutes": math.ceil((completed - started).total_seconds() / 60), "runner_class": runner_class})
        require(set(job_by_name) == {r["name"] for r in rows} | {"seed-stock", "seed-bazel"}, "job set does not match row and seed set")

        seeds = {}
        for engine in sorted(ENGINES):
            name = f"seed-{engine}"
            job = job_by_name[name]
            require(job.get("conclusion") == "success", f"{name}: seed job did not succeed")
            require(type(job.get("run_attempt")) is int and job["run_attempt"] == args.attempt, f"{name}: seed attempt mismatch")
            started = timestamp(job.get("started_at"), f"{name} job start")
            completed = timestamp(job.get("completed_at"), f"{name} job completion")
            require(completed >= started, f"{name}: job timestamps reversed")
            labels = job.get("labels")
            require(isinstance(labels, list) and all(isinstance(label, str) for label in labels), f"{name}: missing runner labels")
            require("ubuntu-26.04" in labels, f"{name}: provider runner is not ubuntu-26.04")
            seeds[engine] = (completed - started).total_seconds()

        bazel = [r for r in rows if r["engine"] == "bazel"]
        stock = [r for r in rows if r["engine"] == "stock"]
        require(inputs["bazel_unsigned_sha256"] not in {r["unsigned_sha256"] for r in bazel}, "edited Bazel APK equals the unedited seed")
        require(len({r["sha256"] for r in bazel}) == 1, "edited Bazel signed APK hashes differ")
        for group in (stock, bazel):
            for key in ("unsigned_sha256", "kernel_sha256"):
                require(len({r[key] for r in group}) == 1, f"{group[0]['engine']}: edited {key} differs between rows")

        def fmt(values):
            return f"median {statistics.median(values):.1f}s; range {min(values):.1f}–{max(values):.1f}s"

        def runner_label(rclass):
            return f"{rclass[0]} / {rclass[1]} CPUs / {rclass[2]} GiB"

        classes = {r["runner_class"] for r in rows}
        groups = {engine: [r for r in rows if r["engine"] == engine] for engine in ENGINES}
        shared_classes = sorted({r["runner_class"] for r in groups["stock"]} & {r["runner_class"] for r in groups["bazel"]})
        verdict = "No controlled speed verdict (no sufficiently matched cohort)"
        difference = None
        if shared_classes:
            cohort = shared_classes[0]
            stock_cohort = [r["validated_seconds"] for r in stock if r["runner_class"] == cohort]
            bazel_cohort = [r["validated_seconds"] for r in bazel if r["runner_class"] == cohort]
            if len(stock_cohort) >= 3 and len(bazel_cohort) >= 3:
                difference = statistics.median(stock_cohort) - statistics.median(bazel_cohort)
                if difference >= 10 and max(bazel_cohort) < min(stock_cohort):
                    verdict = f"Bazel faster in matched cohort ({runner_label(cohort)})"
                elif difference <= -10 and max(stock_cohort) < min(bazel_cohort):
                    verdict = f"Stock faster in matched cohort ({runner_label(cohort)})"
                else:
                    verdict = f"No clear difference in matched cohort ({runner_label(cohort)})"

        print("## Warm Android APK benchmark after a Dart edit")
        print(f"\nSingle onboarding label edit; frozen app `{inputs['app_sha']}`; rules `{inputs['rules_sha']}`; attempt {args.attempt}. No claims about unchanged warm builds, cold builds, or full CI.")
        print("\n### Seeds")
        print("| Engine | Seed duration | Rounded runner-minutes |\n|---|---:|---:|")
        for engine in ("stock", "bazel"):
            print(f"| {engine} | {seeds[engine]:.1f}s | {math.ceil(seeds[engine] / 60)} |")
        print("\n### Edited warm rows")
        print("| Engine / repeat | Runner class | Provider start → Validate APK | Build command | Runner-minutes | Cache evidence | APK SHA-256 | Unsigned content SHA-256 | Kernel SHA-256 |\n|---|---|---:|---:|---:|---|---|---|---|")
        for r in rows:
            cache = "seed restored" if r["engine"] == "stock" else f"{r['cache']['remote_hits']} remote hits"
            print(f"| {r['engine']} / {r['repeat']} | {runner_label(r['runner_class'])} | {r['validated_seconds']:.1f}s | {r['build_seconds']:.1f}s | {r['runner_minutes']} | {cache} | {r['sha256']} | {r['unsigned_sha256']} | {r['kernel_sha256']} |")
        print("\n### Per-engine descriptive results")
        print("| Engine | Provider start → Validate APK | Build command |\n|---|---:|---:|")
        for engine in ("stock", "bazel"):
            group = groups[engine]
            print(f"| {engine} | {fmt([r['validated_seconds'] for r in group])} | {fmt([r['build_seconds'] for r in group])} |")
        print(f"\n**Verdict: {verdict}.**")
        if difference is not None:
            print(f"Matched-cohort validated-APK median difference (stock − Bazel): {difference:.1f}s. A faster verdict requires at least three rows per engine, a median difference of at least 10 seconds, and strictly non-overlapping ranges.")
        print(f"\nRunner classes observed: {', '.join(runner_label(c) for c in sorted(classes))}.")
        return 0
    except Invalid as e:
        print(f"Invalid benchmark: {e}\nNo verdict.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
