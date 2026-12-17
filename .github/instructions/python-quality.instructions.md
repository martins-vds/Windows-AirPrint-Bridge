---
description: Python validation, refactoring, and test-quality requirements
applyTo: "**/*.py"
---

# Python quality

Use the repository-local environment and the `python-crap` and `python-mutmut`
skills. The hard project limits in `pyproject.toml` override the skills' generic
advisory defaults: every production function must have CRAP <= 5, and the complete
production mutation run must kill >= 98% of non-reviewed mutants. Always report
the raw score as well. Measure function coverage using coverage.py's executable
statements, so signatures, comments, and whitespace do not change the result.
Individually reviewed equivalent or presentation-only
survivors must have an exact diff fingerprint, category, and rationale in
`mutation-reviews.json`, anchored to the complete production source fingerprint.
Changed or stale reviews fail the gate. Reviews cannot
excuse missing behavior, lost diagnostic context, or unresolved test results.

Tests assert observable behavior through stable interfaces, not helper layout or
implementation call order. Use independent expected results rather than
reimplementing the calculation being tested. Exercise real parsers, files, and
protocol payloads where possible. Substitutes for Windows, printer, and network
interfaces must match documented behavior, including errors and resource lifetime;
import-only placeholders must fail if exercised.

Refactor to make the code simpler and more obvious while preserving observable
behavior. Avoid trivial forwarding helpers and metric-driven exclusions. Keep
untested, skipped, timed-out, suspicious, and incomplete mutation results visible;
none count as killed.
