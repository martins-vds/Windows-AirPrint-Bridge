"""Regression tests for the static suite's report-only/error distinction."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts.run_static_analysis import (
    audit_metadata,
    codeql_analysis,
    owned_python_files,
    run_check,
    verify_audit_lock,
)


@pytest.mark.parametrize(
    ("payload", "returncode", "status"),
    [
        ([{"code": "F401", "message": "unused import"}], 1, "findings"),
        ([{"code": "invalid-syntax", "message": "invalid syntax"}], 1, "error"),
        ({"unexpected": "schema"}, 0, "error"),
        ([], 1, "error"),
    ],
)
def test_json_findings_are_advisory_but_invalid_reports_block(tmp_path, payload, returncode, status):
    completed = subprocess.CompletedProcess(["tool"], returncode, json.dumps(payload), "")
    with patch("scripts.run_static_analysis.subprocess.run", return_value=completed):
        result = run_check("ruff", ["tool"], tmp_path, tmp_path, json_findings=True)
    assert result.status == status
    assert json.loads((tmp_path / "ruff.json").read_text()) == payload


def test_missing_tool_is_an_error_not_an_empty_report(tmp_path):
    with patch("scripts.run_static_analysis.subprocess.run", side_effect=FileNotFoundError("missing tool")):
        result = run_check("missing", ["missing"], tmp_path, tmp_path)
    assert result.status == "error"
    assert "missing tool" in result.detail


def test_discovery_includes_untracked_sources_but_not_ignored_or_skill_sources(tmp_path):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored/\n")
    for name in ("source with spaces.py", "ignored/cache.py", ".github/skills/example/helper.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("pass\n")
    assert owned_python_files(tmp_path) == ["source with spaces.py"]


@pytest.mark.parametrize("changed", ["pyproject.toml", "uv.lock"])
def test_audit_rejects_stale_project_or_lock(tmp_path, changed):
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["Pillow>=10"]\n')
    (tmp_path / "uv.lock").write_text("version = 1\n")
    lock = tmp_path / "scripts" / "analysis-locks" / "windows"
    lock.mkdir(parents=True)
    (lock / "requirements.txt").write_text("pillow==13.0.0\n")
    (lock / "inputs.json").write_text(json.dumps(audit_metadata(tmp_path)))
    verify_audit_lock(tmp_path)
    path = tmp_path / changed
    path.write_text(path.read_text() + "# changed\n")
    with pytest.raises(RuntimeError, match="Stale"):
        verify_audit_lock(tmp_path)


@pytest.mark.parametrize(
    "original,checked_out",
    [(b"Pillow>=10\n", b"Pillow>=10\r\n"), (b"Pillow>=10\r\n", b"Pillow>=10\n")],
)
def test_audit_lock_survives_windows_and_linux_checkout_line_endings(tmp_path, original, checked_out):
    for name in ("pyproject.toml", "uv.lock"):
        (tmp_path / name).write_bytes(original)
    lock = tmp_path / "scripts" / "analysis-locks" / "windows"
    lock.mkdir(parents=True)
    (lock / "requirements.txt").write_text("pillow==13.0.0\n")
    (lock / "inputs.json").write_text(json.dumps(audit_metadata(tmp_path)))
    for name in ("pyproject.toml", "uv.lock"):
        (tmp_path / name).write_bytes(checked_out)
    assert verify_audit_lock(tmp_path) == lock


def test_nonzero_text_findings_preserve_diagnostics(tmp_path):
    result = run_check(
        "mypy",
        [sys.executable, "-c", "import sys; print('type finding'); sys.exit(1)"],
        tmp_path,
        tmp_path,
    )
    assert result.status == "findings"
    assert "type finding" in (tmp_path / "mypy.log").read_text()


@pytest.fixture
def codeql_cli(monkeypatch):
    state = SimpleNamespace(
        create_exit=0,
        analyze_exit=0,
        database=None,
        report={
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {"driver": {"name": "CodeQL"}},
                    "invocations": [{"executionSuccessful": True}],
                    "results": [],
                }
            ],
        },
    )

    def run(command, **options):
        state.database = Path(command[3])
        if command[1:3] == ["database", "create"]:
            state.database.mkdir()
            return subprocess.CompletedProcess(command, state.create_exit, "Database creation\n", "Creation log\n")
        assert command[1:3] == ["database", "analyze"]
        report = Path(
            next(argument.removeprefix("--output=") for argument in command if argument.startswith("--output="))
        )
        report.write_text(json.dumps(state.report), encoding="utf-8")
        return subprocess.CompletedProcess(command, state.analyze_exit, "Analysis\n", "Analysis log\n")

    monkeypatch.setattr(subprocess, "run", run)
    return state


@pytest.mark.parametrize("findings", [[], [{"ruleId": "py/example", "message": {"text": "Example warning"}}]])
def test_codeql_reports_findings_without_leaking_its_database(tmp_path, codeql_cli, findings):
    codeql_cli.report["runs"][0]["results"] = findings
    result = codeql_analysis(tmp_path, tmp_path, "codeql")
    assert result.status == ("findings" if findings else "ok")
    assert f"{len(findings)} findings" in result.detail
    assert json.loads((tmp_path / "codeql.sarif").read_text()) == codeql_cli.report
    assert codeql_cli.database is not None and not codeql_cli.database.exists()


@pytest.mark.parametrize("phase,exit_code", [("create", 1), ("create", 2), ("analyze", 1), ("analyze", 2)])
def test_codeql_tool_failures_block_and_cannot_reuse_stale_or_partial_results(tmp_path, codeql_cli, phase, exit_code):
    setattr(codeql_cli, f"{phase}_exit", exit_code)
    (tmp_path / "codeql.sarif").write_text(json.dumps(codeql_cli.report))
    result = codeql_analysis(tmp_path, tmp_path, "codeql")
    assert result.status == "error"
    assert not (tmp_path / "codeql.sarif").exists()
    assert codeql_cli.database is not None and not codeql_cli.database.exists()
    assert (tmp_path / f"codeql-{phase}.stderr.log").read_text()


@pytest.mark.parametrize(
    "report",
    [
        {"version": "2.1.0", "runs": []},
        {"version": "2.1.0", "runs": [{"tool": None, "results": []}]},
        {
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {"driver": {"name": "CodeQL"}},
                    "results": [],
                    "invocations": [{"executionSuccessful": False}],
                }
            ],
        },
    ],
)
def test_invalid_or_unsuccessful_codeql_reports_are_not_clean_scans(tmp_path, codeql_cli, report):
    codeql_cli.report = report
    with pytest.raises(ValueError, match="CodeQL"):
        codeql_analysis(tmp_path, tmp_path, "codeql")
    assert codeql_cli.database is not None and not codeql_cli.database.exists()


def test_codeql_cli_missing_tool_fails_explicitly_and_persists_its_status(tmp_path):
    runner = Path(__file__).resolve().parents[1] / "scripts" / "run_static_analysis.py"
    result = subprocess.run(
        [
            sys.executable,
            str(runner),
            "--tool",
            "codeql",
            "--codeql",
            str(tmp_path / "missing-codeql"),
            "--output-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 1
    assert "codeql: error:" in result.stdout
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert len(summary) == 1 and summary[0]["name"] == "codeql" and summary[0]["status"] == "error"
    assert not (tmp_path / "codeql.sarif").exists()
