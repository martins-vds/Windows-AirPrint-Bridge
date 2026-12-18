"""The external gate refuses incomplete or ambiguous protocol evidence."""

import pytest

from scripts.run_ipp_conformance import diagnostic_suite, protocol_cases


def test_protocol_transcript_retains_pass_failure_and_profile_skip():
    transcript = """
    I-1. Bad request-id value 0 [PASS]
    I-10.1 Get-Printer-Attributes (all) [FAIL]
    I-20. media-needed [SKIP]
    Summary: 3 tests, 1 passed, 1 failed, 1 skipped
    """
    assert protocol_cases(transcript) == {"I-1": "PASS", "I-10.1": "FAIL", "I-20": "SKIP"}


@pytest.mark.parametrize(
    "transcript",
    [
        "",
        "I-1. Incomplete [PASS]",
        "I-1. Wrong summary [PASS]\nSummary: 1 tests, 0 passed, 1 failed, 0 skipped",
        "I-1. First [PASS]\nI-1. Duplicate [PASS]\nSummary: 2 tests, 2 passed, 0 failed, 0 skipped",
    ],
)
def test_incomplete_or_duplicate_protocol_evidence_cannot_pass(transcript):
    with pytest.raises(ValueError):
        protocol_cases(transcript)


def test_diagnostic_corrections_refuse_an_unreviewed_suite():
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        diagnostic_suite(b"A different version of the protocol tests")
