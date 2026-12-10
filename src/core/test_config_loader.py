"""Tests for job pattern parsing and pinned-version validation.

Covers the team yaml job_patterns normalization in TeamConfig.from_dict and
the validate() rules for mapping entries, including the negative cases:
entries without a version, and versions that are not tracked.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config_loader import TeamConfig


def _config(job_patterns, versions=("4.22", "5.1", "5.2")):
    """Minimal valid team config with the given job_patterns entries."""
    data = {
        "team": {"name": "test-team", "id": "test"},
        "reportportal": {"project": "prow", "job_patterns": job_patterns},
        "jira": {"project": "WINC"},
        "tracking": {"versions": list(versions), "platforms": ["aws"]},
    }
    return TeamConfig.from_dict(data)


def test_plain_patterns_stay_strings():
    config = _config(["periodic-ci-openshift-mycomponent-release-{version}-*"])

    assert config.job_patterns == ["periodic-ci-openshift-mycomponent-release-{version}-*"]
    assert config.job_pattern_versions == {}
    assert config.validate() == []


def test_mapping_entry_pins_pattern_to_version():
    config = _config([
        "periodic-ci-openshift-mycomponent-release-{version}-*",
        {"pattern": "branch-ci-openshift-mycomponent-master-ote-*", "version": "5.2"},
    ])

    assert "branch-ci-openshift-mycomponent-master-ote-*" in config.job_patterns
    assert config.job_pattern_versions["branch-ci-openshift-mycomponent-master-ote-*"] == "5.2"
    assert config.validate() == []


def test_mapping_entry_without_version_is_rejected():
    config = _config([{"pattern": "branch-ci-openshift-mycomponent-master-ote-*"}])

    errors = config.validate()

    assert any("needs a version" in err for err in errors)


def test_mapping_entry_with_untracked_version_is_rejected():
    config = _config([
        {"pattern": "branch-ci-openshift-mycomponent-fbc-main-*ote*", "version": "9.9"},
    ])

    errors = config.validate()

    assert any("is not in tracking.versions" in err for err in errors)
    # A tracked version on the same shape must not trip the rule.
    ok_config = _config([
        {"pattern": "branch-ci-openshift-mycomponent-fbc-main-*ote*", "version": "5.1"},
    ])
    assert not any("is not in tracking.versions" in err for err in ok_config.validate())


def test_mapping_entry_without_pattern_is_rejected():
    config = _config([{"version": "5.2"}])

    errors = config.validate()

    assert any("mapping entries need a pattern" in err for err in errors)
