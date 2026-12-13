"""Security scan summaries preserve a clear release gate without leaking findings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.security_report import ScanSummary, main, summarize


def test_fixable_high_severity_and_secrets_fail_the_gate() -> None:
    report: object = {
        "SchemaVersion": 2,
        "Results": [
            {
                "Vulnerabilities": [
                    {"Severity": "HIGH", "FixedVersion": "2.0"},
                    {"Severity": "CRITICAL", "FixedVersion": ""},
                    {"Severity": "MEDIUM", "FixedVersion": "3.0"},
                ],
                "Secrets": [{"RuleID": "generic-api-key", "Match": "must-not-print"}],
            }
        ],
    }

    summary = summarize(report)

    assert summary == ScanSummary(secrets=1, high_or_critical=2, fixable_high_or_critical=1)
    assert not summary.passes_gate
    assert "must-not-print" not in str(summary)


def test_unfixed_findings_are_reported_but_do_not_fail_fixable_gate() -> None:
    report: object = {
        "SchemaVersion": 2,
        "Results": [{"Vulnerabilities": [{"Severity": "HIGH", "FixedVersion": ""}]}],
    }

    summary = summarize(report)

    assert summary.high_or_critical == 1
    assert summary.fixable_high_or_critical == 0
    assert summary.passes_gate


@pytest.mark.parametrize("report", [{}, {"SchemaVersion": 2, "Results": "invalid"}])
def test_invalid_scanner_output_fails_closed(report: object) -> None:
    with pytest.raises(ValueError):
        summarize(report)


def test_image_upgrade_summary_only_prints_deduplicated_safe_package_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = {"Severity": "HIGH", "PkgName": "libexample3", "FixedVersion": "1:2.0+deb12u1"}
    report = tmp_path / "scan.json"
    report.write_text(
        json.dumps(
            {
                "SchemaVersion": 2,
                "Results": [
                    {
                        "Secrets": [{"Match": "must-not-print"}],
                        "Vulnerabilities": [
                            target,
                            target,
                            dict(target, Severity="LOW", PkgName="low"),
                            dict(target, PkgName="unsafe\n::warning::message"),
                            dict(target, FixedVersion="2\n::warning::message"),
                        ],
                    }
                ],
            }
        )
    )
    assert main([str(report), "--label", "runtime", "--updates"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "runtime: secrets=1, high/critical=4, fixable high/critical=4",
        "runtime update libexample3=1:2.0+deb12u1",
    ]
    assert main([str(report), "--label", "runtime"]) == 1
    assert "libexample3" not in capsys.readouterr().out
