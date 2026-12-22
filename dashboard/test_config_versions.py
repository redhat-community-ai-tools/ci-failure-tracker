"""Config-driven tests for version tracking in config.yaml.

Validates that tracked versions, job patterns, and job names in
config.yaml include all expected version entries (AGENTS.md rule 11).
"""

import os

import yaml
import pytest


@pytest.fixture
def config():
    """Load the dashboard config.yaml."""
    config_path = os.path.join(os.path.dirname(__file__), 'config.yaml')
    with open(config_path) as f:
        return yaml.safe_load(f)


class TestVersion51InConfig:
    """Config-driven test: assert version 5.1 is tracked (rule 11)."""

    def test_version_5_1_in_tracking_versions(self, config):
        """tracking.versions includes 5.1."""
        versions = config['tracking']['versions']
        assert '5.1' in versions

    def test_version_5_1_is_derived_for_fbc_ote(self, config):
        gcsweb = config['collector']['gcsweb']

        assert gcsweb['fbc_default_version'] == '5.1'
        assert (
            'branch-ci-openshift-windows-machine-config-operator-fbc-'
            in gcsweb['postsubmit_job_prefixes'])


class TestBranchVersionMap:
    """Config-driven test: assert branch_version_map entries (rule 11)."""

    def test_main_maps_to_5_1(self, config):
        """branch_version_map maps main to 5.1 (WMCO 11.1.0 = OCP 5.1)."""
        branch_map = config['tracking']['branch_version_map']
        assert branch_map['main'] == '5.1'


class TestPostsubmitBucket:
    """Config-driven test: postsubmit bucket must be public (rule 11)."""

    def test_postsubmit_bucket_is_public(self, config):
        """postsubmit_gcsweb.bucket must be the public bucket.

        FBC postsubmit jobs are in the public origin-ci-test / test-platform-
        results-public bucket.  Anonymous access to the private bucket returns
        HTTP 401, preventing job discovery.
        """
        bucket = config['collector']['gcsweb']['postsubmit_gcsweb']['bucket']
        assert bucket == 'test-platform-results-public', (
            f"FBC postsubmit bucket must be public; got '{bucket}'"
        )


class TestOteTestNameConfig:
    """Config-driven checks for standard OTE test-name compatibility."""

    def test_suite_filter_uses_sig_windows_marker(self, config):
        assert config['tracking']['test_suite_filter'] == 'sig-windows'

    def test_ote_test_id_pattern_matches_structured_name(self, config):
        import re

        pattern = config['collector']['gcsweb']['ote_test_id_pattern']
        name = (
            '[OTP][sig-windows] Windows_Containers '
            'Author:rrasouli-Longduration-Smokerun-Medium-79100-'
            'Test description'
        )
        match = re.search(pattern, name)

        assert match is not None
        assert match.group(1) == '79100'

    def test_ote_test_id_pattern_rejects_unstructured_number(self, config):
        import re

        pattern = config['collector']['gcsweb']['ote_test_id_pattern']
        assert re.search(pattern, '[sig-windows] retry after 20261 seconds') is None


class TestNoWildcardsInGcswebJobNames:
    """Config-driven test: gcsweb job_names must not contain wildcards
    (AGENTS.md "No wildcards in gcsweb job names" rule).

    Wildcard resolution requires listing /gcs/<bucket>/logs/ which
    returns 502 on the private bucket, blocking all collection
    (issue #277). Exact names bypass this entirely.
    """

    def test_no_wildcards_in_job_names(self, config):
        """No job name in gcsweb.job_names may contain * or ?."""
        gcsweb = config['collector']['gcsweb']
        job_names = (gcsweb['job_names'] +
                     gcsweb.get('public_job_names', []))
        wildcards = [j for j in job_names if '*' in j or '?' in j]
        assert wildcards == [], (
            f"gcsweb job_names must use exact names, not wildcards "
            f"(issue #277). Found wildcards: {wildcards}"
        )


class TestOteOnlyJobConfiguration:
    """Only standard public OTE jobs remain configured."""

    def test_private_job_names_are_empty(self, config):
        assert config['collector']['gcsweb']['job_names'] == []

    def test_private_source_is_disabled(self, config):
        assert config['collector']['gcsweb']['private_source_enabled'] is False

    def test_public_discovery_requires_ote_marker(self, config):
        markers = config['collector']['gcsweb']['public_job_name_markers']
        assert markers == ['-ote']

    def test_legacy_purge_marker_is_literal_and_specific(self, config):
        markers = config['tracking']['purge_job_name_markers']
        assert markers == ['-winc-']
        assert '-winc-' in 'periodic-example-winc-f7'
        assert '-winc-' not in 'periodic-example-wincidental-f7'

    def test_legacy_disconnected_job_is_removed(self, config):
        serialized = str(config['collector']['gcsweb'])
        assert 'openshift-tests-private' not in serialized
        assert '-winc-' not in serialized

    def test_historical_version_and_platform_filters_remain(self, config):
        assert '5.0' in config['tracking']['versions']
        assert 'vsphere' in config['tracking']['platforms']


class TestWmcoOteRollout:
    """Config-driven tests for the WMCO OTE rollout (5.2, master mapping,
    public OTE PR-log sources, 5.2 nightlies, 4.18 removal)."""

    def test_tracks_5_2_and_not_4_18(self, config):
        versions = config['tracking']['versions']

        assert '5.2' in versions
        # Negative: 4.18 is unsupported and must be gone.
        assert '4.18' not in versions

    def test_branch_version_map_covers_master(self, config):
        branch_map = config['tracking']['branch_version_map']

        assert branch_map.get('master') == '5.2'
        assert branch_map.get('main') == '5.1'

    def test_public_pr_log_sources_for_ote_jobs(self, config):
        sources = config['collector']['gcsweb']['pr_log_sources']

        public_sources = {s['repo']: s for s in sources if s.get('public')}
        assert set(public_sources) == {
            'openshift_windows-machine-config-operator',
            'openshift_release',
        }
        for source in public_sources.values():
            assert source['job_pattern'] == '*-ote*'
            assert source['max_prs'] >= 100

        assert all(source.get('public') for source in sources)
        assert not any('winc' in source['job_pattern'] for source in sources)

    def test_ote_pattern_does_not_match_promote_jobs(self, config):
        import fnmatch

        sources = config['collector']['gcsweb']['pr_log_sources']
        pattern = next(s['job_pattern'] for s in sources if s.get('public'))

        ote_presubmit = ('pull-ci-openshift-windows-machine-config-operator'
                         '-master-ote-aws-e2e-ote')
        ote_rehearse = ('rehearse-12345-pull-ci-openshift-windows-machine-config'
                        '-operator-master-ote-aws-e2e-ote')
        promote_job = ('rehearse-12345-periodic-ci-openshift-release-master'
                       '-promote-4.2')
        images_job = ('pull-ci-openshift-windows-machine-config-operator'
                      '-master-images')

        assert fnmatch.fnmatch(ote_presubmit, pattern)
        assert fnmatch.fnmatch(ote_rehearse, pattern)
        # Negative: promote and non-OTE presubmits must not match.
        assert not fnmatch.fnmatch(promote_job, pattern)
        assert not fnmatch.fnmatch(images_job, pattern)

    def test_legacy_nightlies_are_removed(self, config):
        gcsweb = config['collector']['gcsweb']

        assert gcsweb['job_names'] == []
        assert not any(
            '-winc-' in name for name in gcsweb['public_job_names'])

    def test_release_90191_public_periodics_are_exact(self, config):
        public_jobs = config['collector']['gcsweb']['public_job_names']
        expected = {
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-aws-e2e-ote-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-aws-e2e-ote-tls-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-aws-upi-e2e-byoh-ote-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-aws-upi-ote-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-azure-ipi-ote-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-gcp-ipi-ote-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-vsphere-ipi-ote-periodic',
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-vsphere-proxy-e2e-ote-periodic',
        }

        assert set(public_jobs) == expected
        assert all('*' not in job and '?' not in job for job in public_jobs)
        assert all(
            'openshift-windows-machine-config-operator-master-ote-' in job
            for job in public_jobs)

    def test_release_90191_deliberate_exclusions_stay_absent(self, config):
        public_jobs = config['collector']['gcsweb']['public_job_names']

        for excluded in ('nutanix', 'disconnected', 'csi-storage', 'multi-os'):
            assert not any(excluded in job for job in public_jobs)

    def test_prow_gcs_patterns_are_ote_only(self, config):
        patterns = config['collector']['prow_gcs']['job_patterns']

        assert patterns
        assert all('windows-machine-config-operator-master-ote-' in pattern
                   for pattern in patterns)
        assert not any('winc' in pattern for pattern in patterns)
        assert not any('openshift-tests-private' in pattern
                       for pattern in patterns)

    def test_postsubmit_prefix_covers_master_ote(self, config):
        prefixes = config['collector']['gcsweb']['postsubmit_job_prefixes']

        assert ('branch-ci-openshift-windows-machine-config-operator-master-'
                in prefixes)
        assert ('branch-ci-openshift-windows-machine-config-operator-fbc-'
                in prefixes)
