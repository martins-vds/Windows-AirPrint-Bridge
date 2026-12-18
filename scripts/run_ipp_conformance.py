"""Require a clean run of the unmodified, pinned PWG protocol suite."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from scripts.mutation_reviews import source_fingerprint
from scripts.run_static_analysis import ROOT

SOURCE_COMMIT = "af2b5887854e86888b8bed25bf2c0dd3c5c25614"
SUITE_SHA256 = "919ea5a5ce3c89661696302a74e34df45852da9b3a0549c9a6d10926ca019610"
POSTED_ARCHIVE_SHA256 = "f2ebb14170a0161eca4790f4459a662ba0b277cec78869296db73e619fc98043"
LOGICAL_SKIPS = {"I-9", "I-20", "I-20.1"}


def verify_suite(source: bytes) -> None:
    if hashlib.sha256(source).hexdigest() != SUITE_SHA256:
        raise ValueError("PWG suite SHA256 mismatch; the exact unmodified source is required")


def verify_posted_client(archive: Path, executable: Path) -> None:
    if hashlib.sha256(archive.read_bytes()).hexdigest() != POSTED_ARCHIVE_SHA256:
        raise ValueError("Posted PWG distribution SHA256 mismatch")
    with tarfile.open(archive, "r:gz") as distribution:
        member = distribution.extractfile("sw-ippeveselfcert11-20220819/ipptool")
        if member is None or member.read() != executable.read_bytes():
            raise ValueError("The client differs from the unchanged posted PWG executable")


def protocol_cases(transcript: str) -> dict[str, str]:
    matches = re.findall(r"^\s*(I-\d+(?:\.\d+)?)\.?\s+.*\[(PASS|FAIL|SKIP)\]\s*$", transcript, re.MULTILINE)
    cases = dict(matches)
    summary = re.search(r"Summary: (\d+) tests, (\d+) passed, (\d+) failed, (\d+) skipped", transcript)
    if summary is None or not cases or len(matches) != len(cases):
        raise ValueError("Missing or duplicate PWG protocol results")
    counts = Counter(cases.values())
    actual = (len(cases), counts["PASS"], counts["FAIL"], counts["SKIP"])
    if actual != tuple(map(int, summary.groups())):
        raise ValueError("PWG case results disagree with the summary")
    return cases


def run_suite(
    suite: Path, executable: Path, mode: str, output: Path, prefix: list[str] | None = None
) -> dict[str, str]:
    transcript = output / f"ipp-everywhere-{mode}.log"
    junit = output / f"ipp-everywhere-{mode}.xml"
    transcript.unlink(missing_ok=True)
    junit.unlink(missing_ok=True)
    environment = {
        **os.environ,
        "IPPTOOL": str(executable),
        "IPP_EVERYWHERE_TEST": str(suite),
        "IPP_CONFORMANCE_LOG": str(transcript),
        "IPPTOOL_PREFIX": json.dumps(prefix or []),
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/official_ipp_conformance.py",
            "--tb=no",
            "--show-capture=no",
            f"--junitxml={junit}",
            f"--log-file={output / f'ipp-everywhere-{mode}-server.log'}",
        ],
        cwd=ROOT,
        env=environment,
        timeout=240,
    )
    cases = protocol_cases(transcript.read_text(encoding="utf-8"))
    failures = {name for name, status in cases.items() if status == "FAIL"}
    skips = {name for name, status in cases.items() if status == "SKIP"}
    tests = list(ET.parse(junit).getroot().iter("testcase"))
    if (
        len(cases) != 41
        or skips != LOGICAL_SKIPS
        or len(tests) != 1
        or tests[0].find("error") is not None
        or tests[0].find("skipped") is not None
        or result.returncode != int(bool(failures))
        or (tests[0].find("failure") is not None) != bool(failures)
    ):
        raise RuntimeError(f"Incomplete or inconsistent {mode} conformance execution; inspect {transcript} and {junit}")
    if failures:
        raise RuntimeError(f"PWG protocol failures: {sorted(failures)}; inspect {transcript}")
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Unmodified pinned istopwg/ippeveselfcert checkout")
    parser.add_argument("--ipptool", type=Path, help="Matching source-built client; defaults to SOURCE/tools/ipptool")
    parser.add_argument("--client-prefix", type=json.loads, default=[], help="JSON array of emulator command arguments")
    parser.add_argument(
        "--posted-archive", type=Path, help="Verify the client against the pinned posted Ubuntu archive"
    )
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(
        ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"], text=True
    )
    if commit != SOURCE_COMMIT or dirty:
        raise ValueError("The protocol gate requires the exact pinned, unmodified PWG source checkout")
    suite = source / "tests" / "ipp-tests.test"
    verify_suite(suite.read_bytes())
    executable = (args.ipptool or source / "tools" / "ipptool").resolve(strict=True)
    if not isinstance(args.client_prefix, list) or not all(isinstance(value, str) for value in args.client_prefix):
        raise ValueError("The client prefix must be a JSON array of strings")
    if args.posted_archive:
        verify_posted_client(args.posted_archive.resolve(strict=True), executable)
    output = ROOT / ".static-analysis"
    output.mkdir(exist_ok=True)
    report = output / "ipp-everywhere.json"
    report.unlink(missing_ok=True)
    original_cases = run_suite(suite, executable, "original", output, args.client_prefix)
    report.write_text(
        json.dumps(
            {
                "source_commit": commit,
                "bridge_source_sha256": source_fingerprint(ROOT),
                "suite_sha256": SUITE_SHA256,
                "client_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                "client_tls_profile": "TLS 1.2 only; legacy CUPS TLS 1.3 post-handshake retry defect",
                "original": original_cases,
                "profile": "logical server with operator-declared loaded stock; simulated Windows queue and GDI",
                "client_distribution": (
                    "unchanged posted Ubuntu v1.1 Update 4 executable"
                    if args.posted_archive
                    else "source-built development client, not the posted certification binary"
                ),
                "client_prefix": args.client_prefix,
                "posted_archive_sha256": POSTED_ARCHIVE_SHA256 if args.posted_archive else None,
                "certification": False,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print("Unmodified PWG protocol regression passed; this logical-server test is not certification.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
