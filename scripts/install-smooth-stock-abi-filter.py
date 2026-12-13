#!/usr/bin/env python3
"""Install the shared debug ABI filter in Smooth's isolated Gradle home."""

import argparse
import pathlib
import runpy

ROOT = pathlib.Path(__file__).resolve().parents[1]
FILTER = runpy.run_path(str(ROOT / "scripts/run-android-single-abi.py"))["STOCK_ABI_FILTER"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gradle-home", type=pathlib.Path, required=True)
    args = parser.parse_args()
    init_dir = args.gradle_home / "init.d"
    init_dir.mkdir(parents=True, exist_ok=True)
    target = init_dir / "matched-debug-abi.gradle"
    if target.exists() and target.read_text() != FILTER:
        raise SystemExit("unexpected existing Smooth ABI init script")
    target.write_text(FILTER)


if __name__ == "__main__":
    main()
