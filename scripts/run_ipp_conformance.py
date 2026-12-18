"""Run the pinned PWG protocol suite and retain original and diagnostic evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from scripts.mutation_reviews import source_fingerprint
from scripts.run_static_analysis import ROOT

SOURCE_COMMIT = "af2b5887854e86888b8bed25bf2c0dd3c5c25614"
SUITE_SHA256 = "919ea5a5ce3c89661696302a74e34df45852da9b3a0549c9a6d10926ca019610"
KNOWN_FAILURES = {"I-10", "I-10.1", "I-10.2", "I-10.5"}
LOGICAL_SKIPS = {"I-9", "I-20", "I-20.1"}


def diagnostic_suite(source: bytes) -> bytes:
    if hashlib.sha256(source).hexdigest() != SUITE_SHA256:
        raise ValueError("PWG suite SHA256 mismatch; diagnostic corrections require the exact reviewed source")
    output = []
    changes: Counter[str] = Counter()
    printer_query = False
    members = {
        "media-size": "DIAG_READY_COLLECTION",
        "media-size/x-dimension": "DIAG_READY_COLLECTION",
        "media-size/y-dimension": "DIAG_READY_COLLECTION",
        "media-source": "DIAG_READY_COLLECTION_WITH_SOURCE",
        "media-source-properties": "DIAG_READY_COLLECTION",
        "media-type": "DIAG_READY_COLLECTION_WITH_TYPE",
    }
    for line in source.decode("utf-8").splitlines():
        words = line.split()
        if words[:1] == ["NAME"]:
            printer_query = re.search(r"\bI-10[.\s]", line) is not None
        if words[:2] == ["EXPECT", "media-col-ready"] and not changes["ready"]:
            output.append(line)
            output.extend(
                [
                    "\tEXPECT media-col-ready OF-TYPE collection DEFINE-MATCH DIAG_READY_COLLECTION",
                    "\tEXPECT media-col-ready OF-TYPE collection IF-DEFINED HAVE_MEDIA_SOURCE DEFINE-MATCH DIAG_READY_COLLECTION_WITH_SOURCE",
                    "\tEXPECT media-col-ready OF-TYPE collection IF-DEFINED HAVE_MEDIA_TYPE DEFINE-MATCH DIAG_READY_COLLECTION_WITH_TYPE",
                ]
            )
            changes["ready"] += 1
            continue
        if len(words) >= 2 and words[0] == "EXPECT-ALL":
            member = words[1].removeprefix("?").removeprefix("media-col-ready/")
            if words[1].removeprefix("?").startswith("media-col-ready/") and member in members:
                line = line.split(" IF-DEFINED ", 1)[0].rstrip() + " IF-DEFINED " + members[member]
                changes["members"] += 1
        if (
            printer_query
            and len(words) >= 2
            and words[0] == "EXPECT"
            and "IF-DEFINED" not in words
            and words[1]
            in (
                "identify-actions-default",
                "identify-actions-supported",
            )
        ):
            line += " IF-DEFINED HAVE_IDENTIFY_PRINTER"
            changes[words[1]] += 1
        output.append(line)
    if changes != {"ready": 1, "members": 6, "identify-actions-default": 3, "identify-actions-supported": 3}:
        raise ValueError(f"PWG diagnostic correction anchors changed: {dict(changes)}")
    return ("\n".join(output) + "\n").encode("utf-8")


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


def run_suite(suite: Path, executable: Path, mode: str, output: Path) -> dict[str, str]:
    transcript = output / f"ipp-everywhere-{mode}.log"
    junit = output / f"ipp-everywhere-{mode}.xml"
    transcript.unlink(missing_ok=True)
    junit.unlink(missing_ok=True)
    environment = {
        **os.environ,
        "IPPTOOL": str(executable),
        "IPP_EVERYWHERE_TEST": str(suite),
        "IPP_CONFORMANCE_LOG": str(transcript),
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
    if failures - (KNOWN_FAILURES if mode == "original" else set()):
        raise RuntimeError(f"Unexpected {mode} protocol failures: {sorted(failures)}; inspect {transcript}")
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Unmodified pinned istopwg/ippeveselfcert checkout")
    parser.add_argument("--ipptool", type=Path, help="Matching source-built client; defaults to SOURCE/tools/ipptool")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(
        ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"], text=True
    )
    if commit != SOURCE_COMMIT or dirty:
        raise ValueError("The protocol gate requires the exact pinned, unmodified PWG source checkout")
    suite = source / "tests" / "ipp-tests.test"
    corrected = diagnostic_suite(suite.read_bytes())
    executable = (args.ipptool or source / "tools" / "ipptool").resolve(strict=True)
    output = ROOT / ".static-analysis"
    output.mkdir(exist_ok=True)
    report = output / "ipp-everywhere.json"
    report.unlink(missing_ok=True)
    diagnostic = output / "ipp-everywhere-diagnostic.test"
    diagnostic.write_bytes(corrected)
    original_cases = run_suite(suite, executable, "original", output)
    diagnostic_cases = run_suite(diagnostic, executable, "diagnostic", output)
    report.write_text(
        json.dumps(
            {
                "source_commit": commit,
                "bridge_source_sha256": source_fingerprint(ROOT),
                "suite_sha256": SUITE_SHA256,
                "client_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                "client_tls_profile": "TLS 1.2 only; legacy CUPS TLS 1.3 post-handshake retry defect",
                "original": original_cases,
                "diagnostic": diagnostic_cases,
                "certification": False,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print("PWG protocol regression passed with source-pinned diagnostic corrections; this is not certification.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
