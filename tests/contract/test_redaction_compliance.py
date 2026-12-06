"""Contract compliance for 32 adversarial redaction vectors (V01..V32) and 4 benign controls."""

from __future__ import annotations

import time

from src.utils.execution_feedback import redact_diagnostic_content
from src.utils.logger import sanitize_log_text
from tools.anti_trick_gate_spec.compliance_redaction import assert_redaction_compliance


def test_execution_feedback_redactor_passes_32_vector_compliance_suite():
    report = assert_redaction_compliance(redact_diagnostic_content)
    assert report.passed is True
    assert report.passed_vectors == 32
    assert report.passed_benign == 4
    assert not report.leaked_vectors
    assert not report.corrupted_benign


def test_logger_sanitizer_passes_32_vector_compliance_suite():
    report = assert_redaction_compliance(lambda text: sanitize_log_text(text, truncate=False))
    assert report.passed is True
    assert report.passed_vectors == 32
    assert report.passed_benign == 4
    assert not report.leaked_vectors
    assert not report.corrupted_benign


def test_redactor_linear_time_on_adversarial_redos_inputs():
    """Ensure redaction patterns remain linear-time on long non-matching inputs."""
    cases = (
        ("A" * 8000, True),
        ("Authorization:" + (" " * 4000) + ",", True),
        ("Authorization: Bearer" + (" " * 4000) + ",", False),
        ("Bearer" + (" " * 4000) + ",", True),
        ("Basic" + (" " * 4000) + ",", True),
        ("A_" * 4000, True),
    )
    for sample, expect_unchanged in cases:
        started = time.perf_counter()
        output = redact_diagnostic_content(sample)
        elapsed = time.perf_counter() - started
        if expect_unchanged:
            assert output == sample
        assert (
            elapsed < 0.1
        ), f"Quadratic ReDoS regression ({elapsed:.3f}s) on sample len={len(sample)}"
