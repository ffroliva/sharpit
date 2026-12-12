"""CVSS v3 base score and severity buckets (ported from BootUI CvssV3BaseScoreTests / DependencyReports)."""

import math
from pathlib import Path

import pytest

from sharpit.engine.collectors.vulns.cvss import cvss3_base_score, parse_cvss, severity_for, severity_from_text

BASE_METRICS = "AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"
OPTIONAL = {
    "E": "XUPFH",
    "RL": "XOTWU",
    "RC": "XURC",
    "CR": "XHML",
    "IR": "XHML",
    "AR": "XHML",
    "MAV": "XNALP",
    "MAC": "XLH",
    "MPR": "XNLH",
    "MUI": "XNR",
    "MS": "XUC",
    "MC": "XHLN",
    "MI": "XHLN",
    "MA": "XHLN",
}


# ported: CvssV3BaseScoreTests.matchesNvdPublishedScoreForCve202011619ScopeUnchanged
def test_nvd_cve_2020_11619_scope_unchanged():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:H/A:H") == pytest.approx(8.1, abs=0.001)


# ported: CvssV3BaseScoreTests.matchesNvdPublishedScoreForCve202145046ScopeChanged
def test_nvd_cve_2021_45046_scope_changed():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:C/C:H/I:H/A:H") == pytest.approx(9.0, abs=0.001)


# ported: CvssV3BaseScoreTests.matchesNvdPublishedScoreForLog4Shell
def test_log4shell_is_ten():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H") == pytest.approx(10.0, abs=0.001)


# ported: CvssV3BaseScoreTests.computesTheCommonCriticalNetworkVector
def test_common_critical_network_vector():
    assert cvss3_base_score("CVSS:3.1/" + BASE_METRICS) == pytest.approx(9.8, abs=0.001)


# ported: CvssV3BaseScoreTests.computesARealModerateSeverityVectorObservedOnOsvDev
def test_real_moderate_vector():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:U/C:L/I:L/A:N") == pytest.approx(5.4, abs=0.001)


# ported: CvssV3BaseScoreTests.returnsZeroWhenThereIsNoConfidentialityIntegrityOrAvailabilityImpact
def test_zero_without_impact():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:N") == 0.0


# ported: CvssV3BaseScoreTests.supportsTheCvss30PrefixWithTheIdenticalFormula
def test_cvss30_prefix():
    assert cvss3_base_score("CVSS:3.0/" + BASE_METRICS) == pytest.approx(9.8, abs=0.001)


# ported: CvssV3BaseScoreTests.ignoresTrailingTemporalMetricsWhenComputingTheBaseScore
def test_ignores_trailing_temporal_metrics():
    assert cvss3_base_score("CVSS:3.1/" + BASE_METRICS + "/E:P/RL:O/RC:C") == pytest.approx(9.8, abs=0.001)


# ported: CvssV3BaseScoreTests.toleratesMetricsInNonPreferredOrder
def test_metrics_in_any_order():
    assert cvss3_base_score("CVSS:3.1/S:U/AV:N/AC:L/PR:H/UI:N/C:L/I:L/A:N") == pytest.approx(3.8, abs=0.001)


# ported: CvssV3BaseScoreTests.returnsNullForACvss40Vector
def test_cvss40_is_none():
    assert cvss3_base_score("CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:N/SC:N/SI:L/SA:N") is None


# ported: CvssV4ScoreTests.scoresFirstSpecificationExample
def test_cvss4_first_specification_example():
    vector = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"
    assert parse_cvss("CVSS_V4", vector) == (9.3, "4.0")
    maximum_impact = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:H/SI:H/SA:H"
    assert parse_cvss("CVSS_V4", maximum_impact) == (10.0, "4.0")


# ported: CvssV4ScoreTests.scoresRealGitHubAdvisoryVectorsLikeTheirPublishedSeverity
def test_cvss4_published_advisory_vector():
    assert parse_cvss("CVSS_V4", "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:N/SC:N/SI:L/SA:N") == (6.9, "4.0")
    assert parse_cvss("CVSS_V4", "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:L/VI:L/VA:N/SC:N/SI:N/SA:N") == (6.3, "4.0")
    assert parse_cvss("CVSS_V4", "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/E:U") == (7.2, "4.0")
    assert parse_cvss("CVSS_V4", "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N") == (9.2, "4.0")
    assert parse_cvss("CVSS_V4", "CVSS:4.0/AV:N/AC:L/AT:P/PR:L/UI:N/VC:N/VI:N/VA:H/SC:N/SI:N/SA:N/E:U") == (2.3, "4.0")


def test_cvss4_preserves_bootui_operation_order_for_base_vector():
    vector = "CVSS:4.0/AV:N/AC:L/AT:P/PR:H/UI:A/VC:L/VI:L/VA:L/SC:H/SI:H/SA:H"
    assert parse_cvss("CVSS_V4", vector) == (4.9, "4.0")


def test_cvss4_preserves_bootui_operation_order_for_environmental_vector():
    vector = "CVSS:4.0/AV:L/AC:H/AT:N/PR:L/UI:N/VC:L/VI:L/VA:N/SC:H/SI:N/SA:L/E:U/CR:H/MVC:N/MSC:X/MSI:S"
    assert parse_cvss("CVSS_V4", vector) == (2.4, "4.0")


# ported: CvssV4ScoreTests.matchesFirstReferenceCalculatorForEveryMacroVectorAndSampledVectors
def test_cvss4_matches_first_reference_vectors():
    mismatches = []
    checked = 0
    for line in Path(__file__).with_name("cvss-v4-first-reference.csv").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        vector, expected_text = line.rsplit(",", 1)
        actual = parse_cvss("CVSS_V4", f"CVSS:4.0/{vector}")
        expected = float(expected_text)
        checked += 1
        if actual != (expected, "4.0"):
            mismatches.append(f"{line} -> {actual}")
    assert checked > 350
    assert not mismatches


# ported: CvssV4ScoreTests.acceptsAnyMetricOrderAndIgnoresSupplementalMetrics
def test_cvss4_accepts_metric_order_and_supplemental_metrics():
    vector = "CVSS:4.0/SA:N/SI:N/SC:N/VA:H/VI:H/VC:H/UI:N/PR:N/AT:N/AC:L/AV:N"
    assert parse_cvss("CVSS_V4", vector) == (9.3, "4.0")
    supplemental = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/S:P/AU:Y/R:I/V:C/RE:H/U:Red"
    assert parse_cvss("CVSS_V4", supplemental) == (9.3, "4.0")


# ported: CvssV4ScoreTests.appliesThreatAndEnvironmentalMetricsWhenSupplied
def test_cvss4_scores_supplied_threat_and_environmental_metrics():
    vector = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"
    assert parse_cvss("CVSS_V4", vector + "/E:U")[0] < 9.3
    assert parse_cvss("CVSS_V4", vector + "/MAV:P")[0] < 9.3


# ported: CvssV4ScoreTests.noImpactOnAnySystemScoresZero
def test_cvss4_no_impact_scores_zero():
    vector = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:N/SC:N/SI:N/SA:N"
    assert parse_cvss("CVSS_V4", vector) == (0.0, "4.0")


# ported: CvssV4ScoreTests.rejectsMalformedVectors
@pytest.mark.parametrize(
    "vector",
    [
        "AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N",
        "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H",
        "CVSS:4.1/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/AV:N",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/XX:Y",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:S",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/E:Z",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/U:red",
        "CVSS:4.0/AV:n/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N",
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N:N",
        "CVSS:4.0/AV:N//AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N",
        "9.3",
        "",
    ],
)
def test_cvss4_rejects_malformed_vectors(vector: str):
    assert parse_cvss("CVSS_V4", vector) is None
    assert parse_cvss("CVSS_V4", None) is None


# ported: CvssV3BaseScoreTests.returnsNullForNull
def test_none_is_none():
    assert cvss3_base_score(None) is None


# ported: CvssV3BaseScoreTests.returnsNullWhenTheVectorHasNoCvssPrefix
def test_unprefixed_v2_is_none():
    assert cvss3_base_score("AV:N/AC:L/Au:N/C:P/I:P/A:P") is None


# ported: CvssV3BaseScoreTests.returnsNullWhenAMandatoryBaseMetricIsMissing
def test_missing_base_metric_is_none():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H") is None


# ported: CvssV3BaseScoreTests.returnsNullWhenAMetricValueIsNotRecognized
def test_unrecognised_value_is_none():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:X/C:H/I:H/A:H") is None


# ported: CvssV3BaseScoreTests.returnsNullForAMalformedSegmentWithNoColon
def test_segment_without_colon_is_none():
    assert cvss3_base_score("CVSS:3.1/AV:N/GARBAGE/PR:N/UI:N/S:U/C:H/I:H/A:H") is None


# ported: CvssV3BaseScoreTests.returnsNullWhenAMetricAppearsMoreThanOnce
def test_duplicate_metric_is_none():
    assert cvss3_base_score("CVSS:3.1/AV:N/AV:L/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") is None


# ported: CvssV3BaseScoreTests.returnsNullWhenASegmentContainsMoreThanOneColon
def test_segment_with_two_colons_is_none():
    assert cvss3_base_score("CVSS:3.1/AV:N:EXTRA/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") is None


# ported: CvssV3BaseScoreTests.validatesEveryOptionalMetricValueWithoutChangingTheBaseScore
def test_every_optional_metric_value_validated():
    for prefix in ("CVSS:3.0/", "CVSS:3.1/"):
        for metric, values in OPTIONAL.items():
            for value in values:
                vector = f"{prefix}{metric}:{value}/{BASE_METRICS}"
                assert cvss3_base_score(vector) == 9.8, vector
            invalid = f"{prefix}{BASE_METRICS}/{metric}:Z"
            assert cvss3_base_score(invalid) is None, invalid


# ported: CvssV3BaseScoreTests.acceptsACompleteEnvironmentalVectorButStillComputesOnlyBaseMetrics
def test_complete_environmental_vector_scores_base_only():
    optional = "/E:U/RL:O/RC:U/CR:L/IR:L/AR:L/MAV:P/MAC:H/MPR:H/MUI:R/MS:C/MC:N/MI:N/MA:N"
    assert cvss3_base_score("CVSS:3.1/" + BASE_METRICS + optional) == 9.8
    assert cvss3_base_score("CVSS:3.0/" + BASE_METRICS + optional) == 9.8


# ported: CvssV3BaseScoreTests.rejectsEmptySegmentsUnknownMetricsMalformedOptionalValuesAndDuplicates
@pytest.mark.parametrize(
    "vector",
    [
        "CVSS:3.1/" + BASE_METRICS + "/",
        "CVSS:3.1//" + BASE_METRICS,
        "CVSS:3.1/" + BASE_METRICS.replace("/AC:", "//AC:"),
        "CVSS:3.1/" + BASE_METRICS + "/UNKNOWN:N",
        "CVSS:3.1/" + BASE_METRICS + "/E:",
        "CVSS:3.1/" + BASE_METRICS + "/E:UP",
        "CVSS:3.1/" + BASE_METRICS + "/E:p",
        "CVSS:3.1/" + BASE_METRICS + "/E:P/E:H",
        "CVSS:3.1/" + BASE_METRICS + "/E:P:extra",
        "CVSS:3.1/" + BASE_METRICS + "/MS:H",
        "CVSS:3.1/" + BASE_METRICS + "/RL:O ",
        "CVSS:3.1/",
    ],
)
def test_rejects_malformed_vectors(vector: str):
    assert cvss3_base_score(vector) is None


# ported: CvssV3BaseScoreTests.optionalMetricsCannotSubstituteForMissingBaseMetrics
def test_optional_metrics_cannot_substitute_base_metrics():
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/MA:H") is None
    assert cvss3_base_score("CVSS:3.1/" + BASE_METRICS.replace("AV:N", "AV:X")) is None


# ported: CvssV3BaseScore.roundUp (Java Math.round is half-up)
def test_roundup_is_half_up_not_bankers():
    # Java Math.round is half-up; Python round() is banker's. 8.1 (CVE-2020-11619) and 3.8 depend on it.
    assert cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:L/I:L/A:N") == 3.8


# ported: DependencyReports.normalizeSeverity(double) (thresholds used by every scanner test)
@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (10.0, "CRITICAL"),
        (9.0, "CRITICAL"),
        (8.99, "HIGH"),
        (7.0, "HIGH"),
        (6.9, "MEDIUM"),
        (4.0, "MEDIUM"),
        (3.9, "LOW"),
        (0.1, "LOW"),
        (0.0, "NONE"),
        (-0.1, "UNKNOWN"),
        (10.1, "UNKNOWN"),
        (math.nan, "UNKNOWN"),
        (math.inf, "UNKNOWN"),
        (None, "UNKNOWN"),
    ],
)
def test_severity_for_bootui_thresholds(score: float | None, expected: str):
    assert severity_for(score) == expected


# ported: DependencyReports.normalizeSeverity(String)
# (OsvVulnerabilityScannerTests.fallsBackToDatabaseSpecificSeverity...)
@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("MODERATE", "MEDIUM"),
        (" moderate ", "MEDIUM"),
        ("high", "HIGH"),
        ("CRITICAL", "CRITICAL"),
        ("LOW", "LOW"),
        ("NONE", "NONE"),
        ("UNSUPPORTED", "UNKNOWN"),
        ("", "UNKNOWN"),
        (None, "UNKNOWN"),
    ],
)
def test_severity_from_text(label: str | None, expected: str):
    assert severity_from_text(label) == expected


# ported: OsvVulnerabilityScannerTests.usesOnlyTypedCvssV3EntriesAndChoosesTheHighestScore (parseScore half)
def test_parse_cvss_only_reads_typed_cvss_v3():
    assert parse_cvss("Ubuntu", "9.9") is None
    assert parse_cvss("CVSS_V2", "10.0") is None
    assert parse_cvss("CVSS_V3", "9.8") is None
    assert parse_cvss("CVSS_V3", None) is None
    assert parse_cvss("CVSS_V3", "CVSS:3.1/" + BASE_METRICS) == (9.8, "3.1")
