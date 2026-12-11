#!/usr/bin/env python3
"""Validate and summarize Android JVM benchmark rows and JUnit inventories."""
import argparse
import json
import math
import os
import pathlib
import platform
import datetime
import statistics
import sys
import xml.etree.ElementTree as ET

SCENARIOS = ("standalone", "post-apk")

class Invalid(Exception):
    pass

def require(ok, message):
    if not ok:
        raise Invalid(message)

def inventory(paths):
    cases = []
    for path in sorted(pathlib.Path(paths).glob("TEST-*.xml"), key=lambda p: p.name):
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as exc:
            raise Invalid("JUnit result XML is unreadable") from exc
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        for suite in suites:
            for case in suite.findall("testcase"):
                require(case.find("failure") is None and case.find("error") is None and case.find("skipped") is None, "JUnit testcase did not pass")
                cases.append({"class": case.get("classname", ""), "name": case.get("name", "")})
    require(bool(cases), "JUnit inventory is empty")
    return sorted(cases, key=lambda c: (c["class"], c["name"]))

def summarize(rows):
    require(len(rows) == 6, "expected six JVM rows")
    by = {s: [] for s in SCENARIOS}
    for row in rows:
        require(row.get("scenario") in by, "unknown scenario")
        by[row["scenario"]].append(row)
        require(row.get("gradle_outcome") == "success", "Gradle JVM task did not succeed")
        require(row.get("task_execution") == "executed", "Gradle task was skipped or from-cache")
        require(type(row.get("gradle_seconds")) in (int, float) and row["gradle_seconds"] >= 0, "invalid Gradle duration")
        require(isinstance(row.get("inventory"), list) and row["inventory"], "empty testcase inventory")
        if row["scenario"] == "standalone":
            require(row.get("apk_outcome") == "skipped" and row.get("apk_seconds") is None, "standalone row ran an APK build")
        else:
            require(row.get("apk_outcome") == "success" and type(row.get("apk_seconds")) is int and row["apk_seconds"] >= 0, "post-APK row lacks a validated APK build")
    require(all(len(by[s]) == 3 for s in SCENARIOS), "each scenario requires three rows")
    expected = by["standalone"][0]["inventory"]
    require(all(row["inventory"] == expected for row in rows), "JUnit testcase inventories differ")
    result = {"valid": True, "inventory": expected}
    for scenario, group in by.items():
        values = [row["gradle_seconds"] for row in group]
        result[scenario] = {"gradle_seconds": sorted(values), "median_seconds": statistics.median(values),
                            "apk_seconds": sorted(row["apk_seconds"] for row in group if row.get("apk_seconds") is not None),
                            "runner_metadata": [row.get("runner", {}) for row in group]}
    return result

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory"); inv.add_argument("directory")
    row = sub.add_parser("row")
    row.add_argument("--scenario", choices=SCENARIOS, required=True); row.add_argument("--repeat", type=int, required=True)
    row.add_argument("--gradle-outcome", required=True); row.add_argument("--gradle-seconds", required=True)
    row.add_argument("--task-execution", choices=("executed", "skipped", "from-cache", "up-to-date", "unknown"), required=True)
    row.add_argument("--apk-outcome", required=True); row.add_argument("--apk-seconds", default="")
    row.add_argument("--inventory", required=True); row.add_argument("--output", required=True)
    report = sub.add_parser("report")
    report.add_argument("--rows", required=True)
    report.add_argument("--jobs", required=True)
    report.add_argument("--attempt", required=True, type=int)
    report.add_argument("--output")
    args = p.parse_args()
    try:
        if args.command == "inventory":
            print(json.dumps(inventory(args.directory), sort_keys=True)); return 0
        if args.command == "row":
            require(args.repeat in range(3), "repeat out of range")
            cases = json.loads(pathlib.Path(args.inventory).read_text())
            mem_mb = None
            try:
                mem_mb = int(next(line.split()[1] for line in pathlib.Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemTotal:"))) // 1024
            except (OSError, StopIteration, ValueError):
                pass
            row_obj = {"scenario": args.scenario, "repeat": args.repeat, "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]), "gradle_outcome": args.gradle_outcome,
                       "gradle_seconds": int(args.gradle_seconds), "task_execution": args.task_execution,
                       "apk_outcome": args.apk_outcome, "apk_seconds": int(args.apk_seconds) if args.apk_seconds else None,
                       "runner": {"image_os": os.getenv("ImageOS", "unknown"), "image_version": os.getenv("ImageVersion", "unknown"),
                                  "arch": platform.machine(), "cpu_count": os.cpu_count(), "memory_mb": mem_mb,
                                  "jdk_major": "17", "flutter_version": os.getenv("FLUTTER_VERSION", "unknown")}, "inventory": cases}
            pathlib.Path(args.output).write_text(json.dumps(row_obj, sort_keys=True) + "\n"); return 0
        rows_dir = pathlib.Path(args.rows)
        files = sorted(rows_dir.glob("buzz-jvm-*/row.json"))
        require({f.parent.name for f in files} == {f"buzz-jvm-{s}-{r}" for s in SCENARIOS for r in range(3)}, "missing or extra JVM rows")
        rows = [json.loads(f.read_text()) for f in files]
        for path, row in zip(files, rows):
            require(path.parent.name == f"buzz-jvm-{row.get('scenario')}-{row.get('repeat')}", "JVM artifact identity differs from its row")
            require(row.get("attempt") == args.attempt, "JVM row belongs to another attempt")
        result = summarize(rows)
        jobs_doc = json.loads(pathlib.Path(args.jobs).read_text())
        jobs = jobs_doc.get("jobs") if isinstance(jobs_doc, dict) else None
        require(isinstance(jobs, list), "jobs REST data must contain a jobs array")
        job_map = {job["name"].removeprefix("jvm-check / "): job for job in jobs if isinstance(job, dict) and isinstance(job.get("name"), str)}
        expected_jobs = {f"jvm-{scenario}-{repeat}" for scenario in SCENARIOS for repeat in range(3)}
        require(expected_jobs <= job_map.keys(), "REST data is missing JVM provider jobs")
        result["provider_jobs"] = {}
        for name in sorted(expected_jobs):
            job = job_map[name]
            require(job.get("conclusion") == "success" and job.get("run_attempt") == args.attempt, f"{name}: provider job failed or belongs to another attempt")
            require(isinstance(job.get("started_at"), str) and isinstance(job.get("completed_at"), str), f"{name} lacks completion timestamps")
            started = datetime.datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            completed = datetime.datetime.fromisoformat(job["completed_at"].replace("Z", "+00:00"))
            validating = [step for step in job.get("steps", []) if step.get("name") == "Measure Gradle JVM tests" and step.get("conclusion") == "success"]
            require(len(validating) == 1 and isinstance(validating[0].get("completed_at"), str), f"{name}: missing successful validation step")
            validated = datetime.datetime.fromisoformat(validating[0]["completed_at"].replace("Z", "+00:00"))
            require(started <= validated <= completed, f"{name} has invalid timestamps")
            seconds = (completed - started).total_seconds()
            result["provider_jobs"][name] = {"job_seconds": seconds, "runner_minutes": math.ceil(seconds / 60),
                                               "validated_seconds": (validated - started).total_seconds()}
        text = json.dumps(result, sort_keys=True, indent=2) + "\n"
        if args.output: pathlib.Path(args.output).write_text(text)
        else: print(text, end="")
    except (Invalid, OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"invalid JVM benchmark evidence: {exc}", file=sys.stderr); return 2
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
