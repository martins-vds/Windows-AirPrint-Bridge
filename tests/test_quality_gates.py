"""Behavioral checks for whole-production-code quality gates."""

import hashlib
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from unittest import SkipTest

import pytest

from scripts.mutation_reviews import load_reviews, source_fingerprint, validate_reviews
from scripts.run_quality_gates import (
    concurrency_gate,
    crap_gate,
    function_scores,
    mutation_environment,
    mutation_score,
    validate_mutation_scope,
)


@pytest.mark.skipif(
    sys.platform != "linux" or sys.version_info < (3, 14),
    reason="The Frontrun SQLite gate requires Linux and Python 3.14",
)
@pytest.mark.parametrize("outcome", ["pass", "skip", "fail"])
def test_concurrency_gate_accepts_only_executed_passing_tests(tmp_path, outcome):
    suite = tmp_path / "tests"
    suite.mkdir()
    body = {
        "pass": "return",
        "skip": "pytest.skip('not executed')",
        "fail": "pytest.fail('deliberate fixture failure')",
    }[outcome]
    (suite / "concurrency.py").write_text(f"import pytest\n\ndef test_outcome():\n    {body}\n")
    output = tmp_path / "reports"
    output.mkdir()
    if outcome == "skip":
        with pytest.raises(RuntimeError, match="skipped"):
            concurrency_gate(tmp_path, output)
    elif outcome == "fail":
        with pytest.raises(subprocess.CalledProcessError):
            concurrency_gate(tmp_path, output)
    else:
        concurrency_gate(tmp_path, output)
        assert (output / "concurrency.xml").is_file()


def test_unmeasured_function_is_not_omitted_from_crap_report(tmp_path):
    source = tmp_path / "example.py"
    source.write_text("def choose(flag):\n    if flag:\n        return 1\n    return 0\n")
    scores = function_scores(source, set(), {1, 2, 3, 4})
    assert len(scores) == 1
    assert scores[0]["crap"] > 5
    assert scores[0]["coverage_percent"] == 0


def test_method_complexity_is_counted_even_with_full_coverage(tmp_path):
    source = tmp_path / "example.py"
    source.write_text(
        "class Example:\n"
        "    def choose(self, values):\n"
        "        result = 0\n"
        "        if 1 in values: result += 1\n"
        "        if 2 in values: result += 2\n"
        "        if 3 in values: result += 3\n"
        "        if 4 in values: result += 4\n"
        "        if 5 in values: result += 5\n"
        "        return result\n"
    )
    scores = function_scores(source, set(range(1, 11)), set())
    assert len(scores) == 1
    assert scores[0]["crap"] > 5
    assert scores[0]["complexity"] == 6


def test_nested_function_complexity_is_not_lost(tmp_path):
    source = tmp_path / "example.py"
    source.write_text("def outer():\n    def inner(flag):\n        return 1 if flag else 0\n    return inner\n")
    scores = function_scores(source, set(), {1, 2, 3, 4})
    assert len(scores) == 2
    assert max(score["crap"] for score in scores) > 5


def stats(killed=98, survived=2, **other):
    return {
        "killed": killed,
        "survived": survived,
        "total": 100,
        "no_tests": 0,
        "skipped": 0,
        "suspicious": 0,
        "timeout": 0,
        "check_was_interrupted_by_user": 0,
        "segfault": 0,
        **other,
    }


@pytest.mark.parametrize(("killed", "survived", "expected"), [(98, 2, 98.0), (97, 3, 97.0)])
def test_mutation_score_uses_all_mutants_not_just_successful_ones(killed, survived, expected):
    assert mutation_score(stats(killed=killed, survived=survived)) == expected


@pytest.mark.parametrize(
    "report",
    [
        stats(killed=0, survived=0, total=0),
        stats(killed=98, survived=0),
        stats(killed=98, survived=0, no_tests=2),
        stats(killed=98, survived=0, skipped=2),
        stats(killed=98, survived=0, timeout=2),
    ],
)
def test_incomplete_or_untested_mutations_cannot_pass(report):
    with pytest.raises(ValueError):
        mutation_score(report)


def test_reviewed_score_retains_the_threshold_and_raw_result():
    report = stats(killed=97, survived=3)
    assert mutation_score(report) == 97
    assert mutation_score(report, reviewed=2) >= 98
    assert mutation_score(stats(killed=96, survived=4), reviewed=2) < 98


@pytest.mark.parametrize(
    "report,reviewed",
    [(stats(), 3), (stats(killed=0, survived=100), 100), (stats(killed=98, survived=1, timeout=1), 1)],
)
def test_reviews_cannot_hide_unresolved_results_or_exceed_survivors(report, reviewed):
    with pytest.raises(ValueError):
        mutation_score(report, reviewed)


@pytest.mark.parametrize("change", ["none", "diff", "missing", "duplicate", "category", "reason", "source"])
def test_reviews_accept_only_the_exact_documented_surviving_diff(tmp_path, change):
    diff = "--- example.py\n+++ example.py\n-    return value.encode('utf-8')\n+    return value.encode('UTF-8')\n"
    review = {
        "mutant": "example.x_encode__mutmut_1",
        "sha256": hashlib.sha256(diff.encode()).hexdigest(),
        "category": "equivalent",
        "reason": "Python codec names are case-insensitive.",
    }
    survivors = {review["mutant"]: diff}
    if change == "diff":
        survivors[review["mutant"]] = diff.replace("UTF-8", "ascii")
    elif change == "missing":
        survivors.clear()
    elif change == "category":
        review["category"] = "untested"
    elif change == "reason":
        review["reason"] = ""
    reviews = [review, review] if change == "duplicate" else [review]
    path = tmp_path / "reviews.json"
    path.write_text(json.dumps({"version": 1, "source_sha256": "a" * 64, "reviews": reviews}))
    source_hash = ("b" if change == "source" else "a") * 64
    if change == "none":
        validate_reviews(load_reviews(path, source_hash=source_hash), survivors)
    else:
        with pytest.raises(ValueError):
            validate_reviews(load_reviews(path, source_hash=source_hash), survivors)


def test_source_review_fingerprint_changes_when_an_unmutated_caller_changes(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["application"]\n')
    package = tmp_path / "application"
    package.mkdir()
    (package / "helper.py").write_text("def encode(value): return value.encode('utf-8')\n")
    caller = package / "caller.py"
    caller.write_text("from .helper import encode\nresult = encode('A4')\n")
    before = source_fingerprint(tmp_path)
    caller.write_text("from .helper import encode\nresult = encode('Letter')\n")
    assert source_fingerprint(tmp_path) != before


@pytest.mark.parametrize(
    "program,invocation,expected_coverage",
    [
        (
            "def choose(values):\n"
            "    return [\n"
            "        value * 2\n"
            "        for value in values\n"
            "        if value > 0\n"
            "        and value < 10\n"
            "    ]\n",
            "choose([-1, 1, 11]) == [2]",
            100,
        ),
        (
            "def choose(\n"
            "    first: bool,\n"
            "    second: bool,\n"
            "    third: bool,\n"
            ") -> bool:\n"
            "    # Formatting does not make executed code untested.\n"
            "\n"
            "    return first or second or third\n",
            "choose(False, False, True) is True",
            100,
        ),
        (
            "def choose(flag):\n    if flag:\n        return 1\n    return 0\n",
            "choose(True) == 1",
            75,
        ),
    ],
)
def test_crap_gate_uses_executable_coverage_for_multiline_sources(tmp_path, program, invocation, expected_coverage):
    source = tmp_path / "example.py"
    source.write_text(program)
    (tmp_path / "test_example.py").write_text(
        f"from example import choose\ndef test_values():\n    assert {invocation}\n"
    )
    output = tmp_path / "reports"
    output.mkdir()
    assert crap_gate(tmp_path, output, ["example.py"], 5)
    report = json.loads((output / "crap.json").read_text())
    assert report["functions"][0]["coverage_percent"] == expected_coverage


def test_mutation_scope_includes_nested_production_modules(tmp_path):
    package = tmp_path / "application"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "logic.py").write_text("def answer(): return 42\n")
    files = ["application/__init__.py", "application/logic.py"]
    validate_mutation_scope(tmp_path, files, {"source_paths": ["application/"]})
    with pytest.raises(ValueError, match="every production"):
        validate_mutation_scope(tmp_path, files, {"source_paths": ["application/logic.py"]})


def test_mutation_scope_cannot_hide_source_files_with_exclusions(tmp_path):
    (tmp_path / "logic.py").write_text("def answer(): return 42\n")
    with pytest.raises(ValueError, match="exclusions"):
        validate_mutation_scope(tmp_path, ["logic.py"], {"source_paths": ["logic.py"], "do_not_mutate": ["logic.py"]})


@pytest.mark.parametrize("outcome", ["success", "failure", "interrupt"])
def test_mutation_runs_remove_caches_but_keep_results_and_unrelated_files(tmp_path, outcome):
    root = tmp_path / "source"
    files = (
        "client_module.py",
        "airprint/source.py",
        "mutants/airprint/source.py",
        "mutants/airprint/source.py.meta",
        "mutants/mutmut-cicd-stats.json",
        "unrelated/__pycache__/keep.pyc",
    )
    caches = (
        "__pycache__",
        "tests/__pycache__",
        "scripts/__pycache__",
        "mutants/.pytest_cache",
        "mutants/airprint/__pycache__",
        ".mypy_cache",
        ".ruff_cache",
    )
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    for name in caches:
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "old-cache").write_text("stale")
    outside = tmp_path / "outside" / "__pycache__"
    outside.mkdir(parents=True)
    retained = outside / "keep.pyc"
    retained.write_bytes(b"unrelated cached module")
    before = os.environ.get("PYTHONDONTWRITEBYTECODE")
    expected_error = (
        pytest.raises(subprocess.CalledProcessError)
        if outcome == "failure"
        else pytest.raises(KeyboardInterrupt)
        if outcome == "interrupt"
        else nullcontext()
    )
    with expected_error as error, mutation_environment(root) as environment:
        assert all(not (root / name).exists() for name in caches)
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import client_module, pathlib, sys; "
                    "assert not pathlib.Path('__pycache__').exists(); "
                    "cache = pathlib.Path('tests/__pycache__'); "
                    "cache.mkdir(parents=True); "
                    "(cache / 'new-cache').write_text('generated by child'); "
                    "sys.exit(int(sys.argv[1]))"
                ),
                "7" if outcome == "failure" else "0",
            ],
            cwd=root,
            env=environment,
            check=True,
        )
        if outcome == "interrupt":
            raise KeyboardInterrupt
    if outcome == "failure":
        assert error is not None
        assert isinstance(error.value, subprocess.CalledProcessError)
        assert error.value.returncode == 7
    assert all(not (root / name).exists() for name in caches)
    assert all((root / name).is_file() for name in files)
    assert retained.read_bytes() == b"unrelated cached module"
    assert os.environ.get("PYTHONDONTWRITEBYTECODE") == before


def test_mutation_resource_budget_is_inherited_by_child_without_changing_parent():
    if sys.platform == "win32":
        raise SkipTest("Mutation resource limits are POSIX-only")
    import resource

    before = resource.getrlimit(resource.RLIMIT_AS)
    child = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.limited_process",
            "-c",
            "import json, resource, sys; print(json.dumps([resource.getrlimit(resource.RLIMIT_AS), sys.argv[1]]))",
            "a single argument; not a shell command",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    (soft, hard), argument = json.loads(child.stdout)
    assert 0 < soft <= 1024**3 and soft == hard
    assert argument == "a single argument; not a shell command"
    assert resource.getrlimit(resource.RLIMIT_AS) == before
