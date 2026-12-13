#!/usr/bin/env python3
"""Plan and report Buzz Android Bazel flag-variant benchmarks against stock."""

import argparse
import json
import os
import pathlib
import statistics
import sys


LEGS = ("stock", "default", "jobs", "prebuilt-tools", "jobs-prebuilt-tools")
RUNNER = ("image", "cpus", "mem_kib")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(pathlib.Path(path).read_text())


def key_set(variant):
    """Variants that change action keys get their own remote-cache seed."""
    return "prebuilt-tools" if variant.endswith("prebuilt-tools") else "default"


def order(number):
    # Cyclic rotation: every leg runs once in every position across the blocks.
    return LEGS[number - 1:] + LEGS[:number - 1]


def interval(values):
    return f"{statistics.median(values):.1f} [{min(values):.1f}, {max(values):.1f}]"


def verdict(base, other, base_name, other_name):
    """README rule: n>=3 each, median at least 10 s lower, and non-overlapping ranges."""
    if min(len(base), len(other)) < 3:
        return "no verdict (n<3)"
    base_median, other_median = statistics.median(base), statistics.median(other)
    if base_median - other_median >= 10 and max(other) < min(base):
        return f"{other_name} faster"
    if other_median - base_median >= 10 and max(base) < min(other):
        return f"{base_name} faster"
    return "no clear difference"


def entry_diff(left, right):
    names = sorted(set(left) | set(right))
    return [name for name in names if left.get(name) != right.get(name)]


def plan(args):
    legs = order(args.number)
    meminfo = pathlib.Path("/proc/meminfo").read_text()
    record = {"run_id": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
              "number": args.number, "order": list(legs),
              "image": f"{os.environ['ImageOS']}/{os.environ['ImageVersion']}", "cpus": os.cpu_count(),
              "mem_kib": int(meminfo.split("MemTotal:", 1)[1].split()[0])}
    args.evidence.mkdir(parents=True, exist_ok=True)
    (args.evidence / "block.json").write_text(json.dumps(record, sort_keys=True) + "\n")
    for index, leg in enumerate(legs, 1):
        print(f"leg{index}={leg}")


def warm_seeds(directory, run_id, attempt):
    seeds = {"stock": read_json(directory / "buzz-variant-seed-stock" / "seed-stock.json")}
    for keys in ("default", "prebuilt-tools"):
        seeds[keys] = read_json(directory / f"buzz-variant-seed-{keys}" / "seed-bazel.json")
    for name, seed in seeds.items():
        engine = "stock" if name == "stock" else "bazel"
        require((seed["run_id"], seed["attempt"], seed["stage"], seed["engine"]) == (run_id, attempt, "seed", engine),
                f"seed {name}: wrong identity")
        require(engine == "stock" or (seed["variant"] == name and seed["remote_action_hits"] == 0),
                f"seed {name}: wrong variant or cache reuse")
    return seeds


def warm(args):
    seeds = warm_seeds(args.seeds, args.run_id, args.attempt)
    blocks = sorted(args.blocks.glob("android-variant-block-*"))
    require(blocks, "no block artifacts")
    rows = {leg: [] for leg in LEGS}
    stock_content = None
    for directory in blocks:
        block = read_json(directory / "block.json")
        require((block["run_id"], block["attempt"], tuple(block["order"])) == (args.run_id, args.attempt, order(block["number"])),
                f"{directory.name}: wrong identity or order")
        for position, leg in enumerate(block["order"], 1):
            row = read_json(directory / f"{leg}.json")
            label = f"block {block['number']} {leg}"
            engine = "stock" if leg == "stock" else "bazel"
            require((row["run_id"], row["attempt"], row["stage"], row["engine"]) == (args.run_id, args.attempt, "warm", engine),
                    f"{label}: wrong identity")
            require(all(row[key] == block[key] for key in RUNNER), f"{label}: runner differs from block")
            if engine == "stock":
                # The stock seed builds in a different checkout directory, so legs are compared with each other.
                stock_content = stock_content or row["unsigned_sha256"]
                require(row["unsigned_sha256"] == stock_content, f"{label}: content differs from other stock legs")
            else:
                require(row["variant"] == leg, f"{label}: wrong variant")
                require(row["apk_sha256"] == seeds[key_set(leg)]["apk_sha256"], f"{label}: APK differs from its seed")
                require(row["remote_action_hits"] > 0, f"{label}: no remote reuse")
            diag = read_json(directory / f"{leg}-diagnostics.json")
            phases = {phase["name"]: phase["seconds"] for phase in diag.get("bazel", {}).get("phases", [])}
            rows[leg].append({**row, "block": block["number"], "position": position,
                              "combined_phase_seconds": phases.get("Load, analyze dependencies and build artifacts")})
    same = seeds["default"]["unsigned_sha256"] == seeds["prebuilt-tools"]["unsigned_sha256"]
    differing = entry_diff(seeds["default"]["unsigned_entries"], seeds["prebuilt-tools"]["unsigned_entries"])
    lines = [f"## Buzz unchanged-warm `x86_64` APK, Bazel flag variants — run {args.run_id}, attempt {args.attempt}", "",
             f"Blocks: {len(blocks)}. Prebuilt-tools APK content equals default: **{same}**"
             + ("" if same else f" (differing entries: {', '.join(differing) or 'size or order only'})"), "",
             "| Leg | n | Validated s, median [range] | Build s | Combined phase s | Remote hits | vs default | vs stock |",
             "|---|---:|---|---|---|---|---|---|"]
    validated = {leg: [row["validated_seconds"] for row in rows[leg]] for leg in LEGS}
    for leg in LEGS:
        data = rows[leg]
        combined = [row["combined_phase_seconds"] for row in data if row["combined_phase_seconds"] is not None]
        hits = [row["remote_action_hits"] for row in data if row["remote_action_hits"] is not None]
        lines.append("| " + " | ".join((
            leg, str(len(data)), interval(validated[leg]), interval([row["build_seconds"] for row in data]),
            interval(combined) if combined else "—",
            f"{statistics.median(hits):.0f} [{min(hits)}, {max(hits)}]" if hits else "—",
            "—" if leg in ("stock", "default") else verdict(validated["default"], validated[leg], "default", leg),
            "—" if leg == "stock" else verdict(validated["stock"], validated[leg], "stock", leg),
        )) + " |")
    stock_inputs = [row["validated_seconds"] + row["stock_restore_seconds"] + row["stock_prep_seconds"] for row in rows["stock"]]
    lines += ["", f"Stock validated plus exact-seed restore and preparation: {interval(stock_inputs)} s.", "",
              "| Block | Order | " + " | ".join(LEGS) + " |", "|---:|---|" + "---:|" * len(LEGS)]
    for directory in blocks:
        block = read_json(directory / "block.json")
        cells = [f"{next(row['validated_seconds'] for row in rows[leg] if row['block'] == block['number']):.1f}" for leg in LEGS]
        lines.append(f"| {block['number']} | {' → '.join(block['order'])} | " + " | ".join(cells) + " |")
    report = "\n".join(lines) + "\n"
    args.output.write_text(json.dumps({"rows": rows, "content_equal": same, "differing_entries": differing,
                                       "seeds": {name: {k: v for k, v in seed.items() if k != "unsigned_entries"}
                                                 for name, seed in seeds.items()}}, sort_keys=True, indent=1) + "\n")
    print(report)


def edit(args):
    records = {keys: read_json(args.seeds / f"buzz-edit-seed-{keys}" / "seed-record.json") for keys in ("default", "prebuilt-tools")}
    require(records["default"]["matches_preflight"], "default seed differs from the pinned content")
    differing = entry_diff(records["default"]["unsigned_entries"], records["prebuilt-tools"]["unsigned_entries"])
    rows = {leg: [] for leg in LEGS}
    for path in sorted(args.rows.glob("buzz-edit-*/row.json")):
        row = read_json(path)
        leg = row["variant"] or "stock"
        require(row["attempt"] == args.attempt and row["engine"] == ("stock" if leg == "stock" else "bazel"),
                f"{path}: wrong identity")
        rows[leg].append(row)
    edited = {leg: sorted({row["unsigned_sha256"] for row in rows[leg]}) for leg in LEGS if leg != "stock"}
    seconds = {leg: [row["build_seconds"] for row in rows[leg]] for leg in LEGS}
    lines = [f"## Buzz three-ABI Dart edit, Bazel flag variants — run {args.run_id}, attempt {args.attempt}", "",
             f"Prebuilt-tools seed content equals the pinned default content: **{records['prebuilt-tools']['matches_preflight']}**"
             + ("" if not differing else f" (differing entries: {', '.join(differing)})"),
             f"Edited Bazel APK unsigned content per variant: "
             + "; ".join(f"{leg} {', '.join(sha[:12] for sha in shas)}" for leg, shas in edited.items()), "",
             "| Row | n | Build s, median [range] | Remote hits | vs default | vs stock |", "|---|---:|---|---|---|---|"]
    for leg in LEGS:
        hits = [row["cache"]["remote_hits"] for row in rows[leg] if "remote_hits" in row["cache"]]
        lines.append("| " + " | ".join((
            leg, str(len(rows[leg])), interval(seconds[leg]) if seconds[leg] else "—",
            f"{statistics.median(hits):.0f} [{min(hits)}, {max(hits)}]" if hits else "—",
            "—" if leg in ("stock", "default") else verdict(seconds["default"], seconds[leg], "default", leg),
            "—" if leg == "stock" else verdict(seconds["stock"], seconds[leg], "stock", leg),
        )) + " |")
    lines += ["", "Runners: " + "; ".join(sorted({f"{row['runner']['image']} {row['runner']['cpus']} CPU"
                                                for leg in LEGS for row in rows[leg]}))]
    args.output.write_text(json.dumps({"rows": rows, "differing_entries": differing,
                                       "seed_content": {keys: {k: v for k, v in record.items() if k != "unsigned_entries"}
                                                        for keys, record in records.items()}},
                                      sort_keys=True, indent=1) + "\n")
    print("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("number", type=int, choices=range(1, len(LEGS) + 1))
    p.add_argument("evidence", type=pathlib.Path)
    w = sub.add_parser("warm")
    w.add_argument("--blocks", type=pathlib.Path, required=True)
    w.add_argument("--seeds", type=pathlib.Path, required=True)
    e = sub.add_parser("edit")
    e.add_argument("--rows", type=pathlib.Path, required=True)
    e.add_argument("--seeds", type=pathlib.Path, required=True)
    for command in (w, e):
        command.add_argument("--run-id", type=int, required=True)
        command.add_argument("--attempt", type=int, required=True)
        command.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    try:
        {"plan": plan, "warm": warm, "edit": edit}[args.command](args)
    except (KeyError, ValueError, OSError, StopIteration) as error:
        print(f"Invalid benchmark: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
