#!/usr/bin/env python3
"""Place Buzz's GitHub release archives in a Bazel --distdir through the authenticated GitHub API.

Anonymous github.com release downloads can fail with `GET returned 618`; Bazel uses a --distdir file
when its name and checksum match the repository rule, so the build itself never touches github.com.
"""

import argparse
import concurrent.futures
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import tempfile

RELEASE_RE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/releases/download/([^/]+)/([^/]+)$")
ATTEMPTS = 3


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(asset, name, scratch):
    mirror = asset.get("mirror")
    if mirror is None:
        # gh treats --pattern as a glob, so a literal name is matched exactly.
        repo, tag, _ = RELEASE_RE.fullmatch(asset["url"]).groups()
        return subprocess.run(["gh", "release", "download", tag, "--repo", repo, "--pattern", name,
                               "--dir", scratch], capture_output=True, text=True)
    # A release asset github.com cannot serve at all, kept as a file on a branch.
    with (pathlib.Path(scratch) / name).open("wb") as stream:
        return subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                               f"repos/{mirror['repo']}/contents/{mirror['path']}?ref={mirror['ref']}"],
                              stdout=stream, stderr=subprocess.PIPE, text=True)


def place(asset, output):
    name = RELEASE_RE.fullmatch(asset["url"]).group(3)
    target = output / name
    for attempt in range(1, ATTEMPTS + 1):
        with tempfile.TemporaryDirectory(dir=output) as scratch:
            result = download(asset, name, scratch)
            downloaded = pathlib.Path(scratch) / name
            if result.returncode == 0 and downloaded.is_file():
                actual = sha256(downloaded)
                if actual != asset["sha256"]:
                    raise SystemExit(f"{asset['url']}: sha256 {actual}, expected {asset['sha256']}")
                downloaded.replace(target)
                return f"{name} {actual}"
            error = result.stderr.strip() or "no file downloaded"
        print(f"{asset['url']}: attempt {attempt} failed: {error}", file=sys.stderr)
    raise SystemExit(f"{asset['url']}: download failed after {ATTEMPTS} attempts")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    assets = json.loads(args.assets.read_text())
    names = [RELEASE_RE.fullmatch(asset["url"]).group(3) for asset in assets]
    if len(set(names)) != len(names):
        raise SystemExit("distdir files are matched by name, so asset names must be unique")
    args.output.mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for line in pool.map(lambda asset: place(asset, args.output), assets):
            print(line)


if __name__ == "__main__":
    main()
