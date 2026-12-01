"""Bind verified npm archives to the exact repository tree and build run."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "build-provenance.json"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git_value(root, value):
    return subprocess.check_output(["git", "rev-parse", value], cwd=root, text=True).strip()


def inputs(root):
    return {name: json.loads((root / name).read_bytes())
            for name in ("release.json", "upstream.lock.json")}


def archive_hashes(directory):
    files = sorted([*directory.rglob("*.tgz"), *directory.rglob("SHA256SUMS.txt")])
    if not any(path.suffix == ".tgz" for path in files) or sum(path.name == "SHA256SUMS.txt" for path in files) != 1:
        raise ValueError("Expected release archives and exactly one checksum manifest")
    if any(path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()) for path in files):
        raise ValueError("Unsafe candidate archive path")
    return {path.relative_to(directory).as_posix(): digest(path) for path in files}


def record(directory, root=ROOT):
    value = {"schema": 1, "repository": os.environ["GITHUB_REPOSITORY"],
             "run_id": os.environ["GITHUB_RUN_ID"],
             "source_sha": git_value(root, "HEAD"), "source_tree": git_value(root, "HEAD^{tree}"),
             "inputs": inputs(root), "archives": archive_hashes(directory)}
    (directory / MANIFEST).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return value


def verify(directory, source_sha, run_id, root=ROOT):
    manifests = list(directory.rglob(MANIFEST))
    if len(manifests) != 1 or manifests[0].is_symlink():
        raise ValueError("Expected exactly one verified build provenance manifest")
    value = json.loads(manifests[0].read_bytes())
    expected = {"schema": 1, "repository": os.environ["GITHUB_REPOSITORY"],
                "run_id": str(run_id), "source_sha": source_sha,
                "source_tree": git_value(root, "HEAD^{tree}"), "inputs": inputs(root),
                "archives": archive_hashes(manifests[0].parent)}
    if value != expected:
        raise ValueError("Candidate provenance differs from the trusted run, source tree, or archive bytes")
    # Do not allow additional archives outside the verified directory.
    if len(list(directory.rglob("*.tgz"))) != len(list(manifests[0].parent.rglob("*.tgz"))):
        raise ValueError("Unverified archives outside the candidate directory")
    print(f"Verified identical source tree and archives from run {run_id}, commit {source_sha}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("record", "verify"))
    parser.add_argument("--artifacts", required=True, type=Path)
    parser.add_argument("--source")
    parser.add_argument("--run")
    args = parser.parse_args()
    if args.action == "record":
        record(args.artifacts)
    else:
        if not args.source or not args.run:
            parser.error("Verification requires --source and --run from release selection")
        verify(args.artifacts, args.source, args.run)
