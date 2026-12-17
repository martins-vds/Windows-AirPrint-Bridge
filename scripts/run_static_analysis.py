"""Run cobra-nest-style Python checks: findings advise; tool failures block."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
LOCK_DIRECTORY = Path("scripts") / "analysis-locks" / "windows"


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""


def owned_python_files(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return sorted(
        {
            name
            for name in result.stdout.split("\0")
            if name.endswith(".py")
            and not name.startswith((".github/skills/", ".agents/skills/"))
            and (root / name).is_file()
        }
    )


def run_check(name: str, command: list[str], root: Path, output: Path, *, json_findings: bool = False) -> CheckResult:
    report = output / f"{name}.{'json' if json_findings else 'log'}"
    try:
        result = subprocess.run(command, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as error:
        report.write_text(str(error), encoding="utf-8")
        return CheckResult(name, "error", str(error))
    report.write_text(result.stdout, encoding="utf-8")
    (output / f"{name}.stderr.log").write_text(result.stderr, encoding="utf-8")
    if result.returncode not in (0, 1):
        return CheckResult(name, "error", f"Exit {result.returncode}; see {report}")
    if json_findings:
        try:
            findings = json.loads(result.stdout)
        except ValueError as error:
            return CheckResult(name, "error", f"Invalid JSON: {error}")
        if not isinstance(findings, list) or any(not isinstance(item, dict) for item in findings):
            return CheckResult(name, "error", "Invalid findings schema")
        if any(item.get("code") in ("invalid-syntax", "E999") for item in findings):
            return CheckResult(name, "error", f"Python syntax errors; see {report}")
        if result.returncode and not findings:
            return CheckResult(name, "error", f"Tool failed without findings; see {report}")
        return CheckResult(name, "findings" if findings else "ok", f"{len(findings)} findings")
    return CheckResult(name, "findings" if result.returncode else "ok", f"See {report}")


def audit_metadata(root: Path) -> dict[str, str]:
    return {
        f"{name}_sha256": hashlib.sha256((root / name).read_text(encoding="utf-8").encode("utf-8")).hexdigest()
        for name in ("pyproject.toml", "uv.lock")
    } | {
        "python": "3.13",
        "platform": "aarch64-pc-windows-msvc",
    }


def verify_audit_lock(root: Path) -> Path:
    directory = root / LOCK_DIRECTORY
    if not (directory / "requirements.txt").is_file() or not (directory / "inputs.json").is_file():
        raise RuntimeError("Missing runtime audit lock; run --tool refresh-locks")
    if json.loads((directory / "inputs.json").read_text(encoding="utf-8")) != audit_metadata(root):
        raise RuntimeError("Stale runtime audit lock; run --tool refresh-locks")
    return directory


def refresh_locks(root: Path) -> None:
    directory = root / LOCK_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="audit-export-") as temporary:
        exported = Path(temporary) / "requirements.txt"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--no-header",
                "--no-annotate",
                "--output-file",
                str(exported),
            ],
            cwd=root,
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "uv",
                "pip",
                "compile",
                str(exported),
                "--python-version",
                "3.13",
                "--python-platform",
                "aarch64-pc-windows-msvc",
                "--no-deps",
                "--generate-hashes",
                "--no-header",
                "--no-annotate",
                "--output-file",
                str(LOCK_DIRECTORY / "requirements.txt"),
            ],
            cwd=root,
            check=True,
        )
    (directory / "inputs.json").write_text(json.dumps(audit_metadata(root), indent=2) + "\n", encoding="utf-8")


def python_quality(root: Path, output: Path) -> list[CheckResult]:
    files = owned_python_files(root)
    if not files:
        raise RuntimeError("No owned Python sources found")
    python = sys.executable
    return [
        run_check(
            "ruff",
            [python, "-m", "ruff", "check", "--output-format", "json", "--", *files],
            root,
            output,
            json_findings=True,
        ),
        run_check(
            "ruff-security",
            [
                python,
                "-m",
                "ruff",
                "check",
                "--select",
                "S",
                "--ignore",
                "S101",
                "--output-format",
                "json",
                "--",
                *files,
            ],
            root,
            output,
            json_findings=True,
        ),
        run_check("ruff-format", [python, "-m", "ruff", "format", "--check", "--", *files], root, output),
        run_check(
            "mypy",
            [python, "-m", "mypy", "--follow-imports=skip", "--no-incremental", *files],
            root,
            output,
        ),
    ]


def python_audit(root: Path, output: Path) -> CheckResult:
    directory = verify_audit_lock(root)
    result = run_check(
        "pip-audit",
        [
            sys.executable,
            "-m",
            "pip_audit",
            "--requirement",
            str(directory / "requirements.txt"),
            "--no-deps",
            "--disable-pip",
            "--format",
            "json",
            "--progress-spinner",
            "off",
        ],
        root,
        output,
    )
    if result.status == "error":
        return result
    report = output / "pip-audit.log"
    data = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("error"):
        raise RuntimeError(f"Invalid pip-audit report: {report}")
    dependencies = data.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        raise RuntimeError(f"Invalid or empty pip-audit report: {report}")
    if any(not isinstance(item, dict) or item.get("skip_reason") for item in dependencies):
        raise RuntimeError(f"pip-audit skipped dependencies: {report}")
    locked = (directory / "requirements.txt").read_text(encoding="utf-8")
    expected = {
        (name.lower().replace("_", "-"), version)
        for name, version in re.findall(r"^([\w.-]+)==([^\s;\\]+)", locked, re.MULTILINE)
    }
    actual = {(item.get("name", "").lower().replace("_", "-"), item.get("version")) for item in dependencies}
    if actual != expected:
        raise RuntimeError(f"Incomplete pip-audit dependency coverage: {report}")
    findings = sum(len(item.get("vulns", [])) for item in dependencies)
    if result.status == "findings" and not findings:
        raise RuntimeError(f"pip-audit failed without vulnerability findings: {report}")
    return CheckResult("pip-audit", "findings" if findings else "ok", f"{findings} findings")


def codeql_analysis(root: Path, output: Path, executable: str) -> CheckResult:
    report = output / "codeql.sarif"
    report.unlink(missing_ok=True)
    with TemporaryDirectory(prefix="codeql-", dir=output) as temporary:
        database = str(Path(temporary) / "database")
        commands = [
            (
                "codeql-create",
                [
                    executable,
                    "database",
                    "create",
                    database,
                    "--language=python",
                    f"--source-root={root}",
                    f"--codescanning-config={root / '.github' / 'codeql' / 'codeql-config.yml'}",
                    "--threads=2",
                    "--ram=2048",
                ],
            ),
            (
                "codeql-analyze",
                [
                    executable,
                    "database",
                    "analyze",
                    database,
                    "--format=sarifv2.1.0",
                    f"--output={report}",
                    "--sarif-category=/language:python",
                    "--threads=2",
                    "--ram=2048",
                ],
            ),
        ]
        for name, command in commands:
            result = run_check(name, command, root, output)
            if result.status != "ok":
                report.unlink(missing_ok=True)
                return CheckResult("codeql", "error", f"{name} failed; {result.detail}")
    data = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != "2.1.0":
        raise ValueError(f"Invalid CodeQL SARIF report: {report}")
    runs = data.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError(f"Missing CodeQL analysis runs: {report}")
    findings = 0
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError(f"Invalid CodeQL analysis run: {report}")
        tool = run.get("tool")
        driver = tool.get("driver") if isinstance(tool, dict) else None
        results = run.get("results")
        invocations = run.get("invocations", [])
        if (
            not isinstance(driver, dict)
            or driver.get("name") != "CodeQL"
            or not isinstance(results, list)
            or any(not isinstance(result, dict) or not result.get("ruleId") for result in results)
            or not isinstance(invocations, list)
            or any(
                not isinstance(invocation, dict) or invocation.get("executionSuccessful") is not True
                for invocation in invocations
            )
        ):
            raise ValueError(f"Invalid or unsuccessful CodeQL analysis: {report}")
        findings += len(results)
    return CheckResult("codeql", "findings" if findings else "ok", f"{findings} findings; see {report}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tool", choices=("source", "python-quality", "python-audit", "codeql", "refresh-locks"), default="source"
    )
    parser.add_argument("--codeql", default=os.environ.get("CODEQL", "codeql"), help="CodeQL CLI executable or path")
    parser.add_argument("--output-dir", type=Path, default=ROOT / ".static-analysis")
    args = parser.parse_args()
    if args.tool == "refresh-locks":
        refresh_locks(ROOT)
        return 0
    args.output_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for tool in ("python-quality", "python-audit", "codeql") if args.tool == "source" else (args.tool,):
        try:
            if tool == "python-quality":
                results.extend(python_quality(ROOT, args.output_dir))
            elif tool == "python-audit":
                results.append(python_audit(ROOT, args.output_dir))
            else:
                results.append(codeql_analysis(ROOT, args.output_dir, args.codeql))
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            results.append(CheckResult(tool, "error", str(error)))
    (args.output_dir / "summary.json").write_text(
        json.dumps([asdict(result) for result in results], indent=2) + "\n", encoding="utf-8"
    )
    for result in results:
        print(f"{result.name}: {result.status}: {result.detail}")
    return int(any(result.status == "error" for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
