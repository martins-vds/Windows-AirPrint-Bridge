"""Enforce deterministic concurrency, whole-production CRAP, and mutation gates."""

from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

import tomllib
from radon.complexity import cc_visit
from radon.visitors import Class, Function

from scripts.mutation_reviews import load_reviews, source_fingerprint, survivor_diffs, validate_reviews
from scripts.run_static_analysis import ROOT, owned_python_files


class FunctionScore(TypedDict):
    file: str
    function: str
    line: int
    complexity: int
    coverage_percent: float
    crap: float


def function_complexities(blocks: list[Class | Function]) -> dict[int, int]:
    result = {}
    for block in blocks:
        if isinstance(block, Class):
            result.update(function_complexities(block.methods))
        else:
            result[block.lineno] = block.complexity
            result.update(function_complexities(block.closures))
    return result


def function_scores(path: Path, covered_lines: set[int], missing_lines: set[int]) -> list[FunctionScore]:
    source = path.read_text(encoding="utf-8")
    complexities = function_complexities(cc_visit(source))
    scores: list[FunctionScore] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.lineno not in complexities or node.end_lineno is None:
            raise RuntimeError(f"Missing function complexity or extent: {path}:{node.lineno}")
        lines = set(range(node.lineno, node.end_lineno + 1)) & (covered_lines | missing_lines)
        fraction = len(lines & covered_lines) / len(lines) if lines else 0
        complexity = complexities[node.lineno]
        scores.append(
            FunctionScore(
                file=str(path),
                function=node.name,
                line=node.lineno,
                complexity=complexity,
                coverage_percent=100 * fraction,
                crap=complexity**2 * (1 - fraction) ** 3 + complexity,
            )
        )
    return scores


def mutation_score(report: dict[str, int], reviewed: int = 0) -> float:
    required = (
        "killed",
        "survived",
        "total",
        "no_tests",
        "skipped",
        "suspicious",
        "timeout",
        "check_was_interrupted_by_user",
        "segfault",
    )
    if any(type(report.get(key)) is not int or report[key] < 0 for key in required):
        raise ValueError("Invalid or missing mutation counts")
    if report["total"] == 0:
        raise ValueError("No mutants were evaluated")
    unresolved = sum(report[key] for key in required if key not in ("killed", "survived", "total"))
    if unresolved or report["killed"] + report["survived"] != report["total"]:
        raise ValueError("Mutation results are incomplete, untested, or unresolved")
    if type(reviewed) is not int or not 0 <= reviewed <= report["survived"] or reviewed == report["total"]:
        raise ValueError("Invalid reviewed mutation count")
    return 100 * report["killed"] / (report["total"] - reviewed)


def production_files(root: Path) -> list[str]:
    return [
        name
        for name in owned_python_files(root)
        if not name.startswith(("tests/", "scripts/")) and not Path(name).name.startswith(("test_", "conftest."))
    ]


def validate_mutation_scope(root: Path, files: list[str], config: dict) -> None:
    configured: set[str] = set()
    for entry in config["source_paths"]:
        path = root / entry
        paths = path.rglob("*.py") if path.is_dir() else [path]
        configured.update(source.relative_to(root).as_posix() for source in paths)
    if configured != set(files):
        raise ValueError("Mutmut source_paths must include every production Python file")
    if any(config.get(option) for option in ("only_mutate", "do_not_mutate")):
        raise ValueError("Repository-wide mutation gates cannot use source exclusions")


def run_tests(root: Path, output: Path) -> None:
    environment = {**os.environ, "COVERAGE_FILE": str(output / ".coverage")}
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--cov=.",
            "--cov-report=term",
            f"--cov-report=json:{output / 'coverage.json'}",
        ],
        cwd=root,
        env=environment,
        check=True,
    )


def concurrency_gate(root: Path, output: Path) -> None:
    report = output / "concurrency.xml"
    report.unlink(missing_ok=True)
    if sys.platform != "linux":
        raise RuntimeError("The Frontrun I/O suite requires Linux; run it in WSL or Linux CI")
    if sys.version_info < (3, 14):
        raise RuntimeError("Frontrun 0.8.0 SQL exploration requires Python 3.14; use uv sync --locked --python 3.14")
    subprocess.run(
        [
            str(Path(sys.executable).with_name("frontrun")),
            sys.executable,
            "-m",
            "pytest",
            "-v",
            "-s",
            "tests/concurrency.py",
            f"--junitxml={report}",
        ],
        cwd=root,
        check=True,
    )
    cases = list(ET.parse(report).getroot().iter("testcase"))
    if not cases or any(case.find("skipped") is not None for case in cases):
        raise RuntimeError("The concurrency gate requires executed tests; empty or skipped results cannot pass")
    print(f"Concurrency gate: {len(cases)} tests passed without skips")


def crap_gate(root: Path, output: Path, files: list[str], maximum: float) -> bool:
    run_tests(root, output)
    coverage = json.loads((output / "coverage.json").read_text(encoding="utf-8"))["files"]
    if not coverage:
        raise RuntimeError("No executed-line coverage data found")
    measured = {(root / name).resolve(): data for name, data in coverage.items()}
    scores = []
    for name in files:
        path = root / name
        if path.resolve() not in measured:
            raise RuntimeError(f"No production coverage data found: {path}")
        data = measured[path.resolve()]
        scores.extend(function_scores(path, set(data["executed_lines"]), set(data["missing_lines"])))
    if not scores:
        raise RuntimeError("No production functions were analyzed")
    scores.sort(key=lambda score: score["crap"], reverse=True)
    passed = all(score["crap"] <= maximum for score in scores)
    report = {"maximum": maximum, "functions": scores, "passed": passed}
    (output / "crap.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    violations = [score for score in scores if score["crap"] > maximum]
    for score in violations[:20]:
        print(f"CRAP {score['crap']:.2f} > {maximum}: {score['file']}:{score['line']} {score['function']}")
    print(f"CRAP gate: {len(violations)} violations across {len(scores)} functions")
    return passed


def clean_mutation_caches(root: Path) -> None:
    caches = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
    for name in caches:
        path = root / name
        if path.is_dir() and not path.is_symlink() and not path.is_junction():
            shutil.rmtree(path)
    for name in ("airprint", "tools", "tests", "scripts", "mutants"):
        directory = root / name
        if directory.is_symlink() or directory.is_junction():
            continue
        for parent, directories, _ in os.walk(directory, followlinks=False):
            for child in list(directories):
                path = Path(parent) / child
                if path.is_symlink() or path.is_junction():
                    directories.remove(child)
                elif child in caches:
                    shutil.rmtree(path)
                    directories.remove(child)


@contextmanager
def mutation_environment(root: Path) -> Iterator[dict[str, str]]:
    try:
        clean_mutation_caches(root)
        yield {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    finally:
        clean_mutation_caches(root)


def mutation_gate(root: Path, output: Path, minimum: float) -> bool:
    if sys.platform == "win32":
        raise RuntimeError("Mutmut requires fork support; use WSL or Linux CI")
    with mutation_environment(root) as environment:
        return _mutation_gate(root, output, minimum, environment)


def _mutation_gate(root: Path, output: Path, minimum: float, environment: dict[str, str]) -> bool:
    stats = root / "mutants" / "mutmut-cicd-stats.json"
    stats.unlink(missing_ok=True)
    subprocess.run(
        [sys.executable, "-m", "scripts.limited_process", "-m", "mutmut", "run", "--max-children", "2"],
        cwd=root,
        env=environment,
        check=True,
    )
    subprocess.run([sys.executable, "-m", "mutmut", "results"], cwd=root, env=environment, check=True)
    subprocess.run([sys.executable, "-m", "mutmut", "export-cicd-stats"], cwd=root, env=environment, check=True)
    data = json.loads(stats.read_text(encoding="utf-8"))
    raw_score = mutation_score(data)
    survivors = survivor_diffs(root)
    if len(survivors) != data["survived"]:
        raise ValueError("Mutation metadata and exported counts disagree")
    source_hash = source_fingerprint(root)
    reviews = load_reviews(root / "mutation-reviews.json", source_hash=source_hash)
    validate_reviews(reviews, survivors)
    score = mutation_score(data, len(reviews))
    passed = score >= minimum
    report = {
        "minimum": minimum,
        "raw_score": raw_score,
        "score": score,
        "counts": data,
        "source_sha256": source_hash,
        "reviews": reviews,
        "passed": passed,
    }
    (output / "mutation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Raw mutation score: {raw_score:.2f}% killed/all mutants")
    print(f"Mutation gate: {score:.2f}% after {len(reviews)} fingerprinted reviews; required >= {minimum}%")
    return passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=("all", "concurrency", "crap", "mutation"), default="all")
    parser.add_argument("--output-dir", type=Path, default=ROOT / ".static-analysis")
    args = parser.parse_args()
    root = ROOT
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    files = production_files(root)
    if not files:
        raise RuntimeError("No production Python sources found")
    validate_mutation_scope(root, files, config["mutmut"])
    limits = config["quality-gates"]
    if args.tool in ("all", "concurrency"):
        concurrency_gate(root, output)
    if args.tool in ("all", "crap") and not crap_gate(root, output, files, limits["max-crap"]):
        return 1
    if args.tool == "mutation":
        run_tests(root, output)
    if args.tool in ("all", "mutation"):
        return int(not mutation_gate(root, output, limits["min-mutation-score"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
