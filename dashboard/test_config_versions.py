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

    def test_version_5_1_in_gcsweb_job_names(self, config):
        """gcsweb job_names includes a release-5.1 pattern."""
        job_names = config['collector']['gcsweb']['job_names']
        assert any('release-5.1' in j for j in job_names)

    def test_version_5_1_in_prow_gcs_openshift_tests_private(self, config):
        """prow_gcs job_patterns includes openshift-tests-private 5.1."""
        patterns = config['collector']['prow_gcs']['job_patterns']
        assert any(
            'openshift-tests-private-release-5.1' in p for p in patterns
        )

    def test_version_5_1_in_prow_gcs_wmco(self, config):
        """prow_gcs job_patterns includes WMCO 5.1."""
        patterns = config['collector']['prow_gcs']['job_patterns']
        assert any(
            'windows-machine-config-operator-release-5.1' in p
            for p in patterns
        )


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


class TestNoWildcardsInGcswebJobNames:
    """Config-driven test: gcsweb job_names must not contain wildcards
    (AGENTS.md rule 25).

    Wildcard resolution requires listing /gcs/<bucket>/logs/ which
    returns 502 on the private bucket, blocking all collection
    (issue #277). Exact names bypass this entirely.
    """

    def test_no_wildcards_in_job_names(self, config):
        """No job name in gcsweb.job_names may contain * or ?."""
        job_names = config['collector']['gcsweb']['job_names']
        wildcards = [j for j in job_names if '*' in j or '?' in j]
        assert wildcards == [], (
            f"gcsweb job_names must use exact names, not wildcards "
            f"(issue #277). Found wildcards: {wildcards}"
        )


class TestGcswebJobNamesAreWincOnly:
    """Config-driven test: all gcsweb job_names must be WINC jobs
    (AGENTS.md rule 11).

    The gcsweb collector is dedicated to WINC CI tracking; non-WINC
    entries would pollute the dashboard with unrelated failures.
    """

    def test_all_job_names_contain_winc(self, config):
        """Every gcsweb job name must contain '-winc-' to ensure only
        WINC jobs are tracked."""
        job_names = config['collector']['gcsweb']['job_names']
        non_winc = [j for j in job_names if '-winc-' not in j]
        assert non_winc == [], (
            f"All gcsweb job_names must be WINC jobs (contain '-winc-'). "
            f"Found non-WINC entries: {non_winc}"
        )


class TestDisconnectedJobInConfig:
    """Config-driven test: disconnected job is listed in config.

    Validates that the disconnected job name reported in issue #249
    is present as an exact entry in gcsweb job_names from config.yaml
    (AGENTS.md rule 11). Also verifies version 5.0 and platform vsphere
    are tracked.
    """

    DISCONNECTED_JOB = (
        'periodic-ci-openshift-openshift-tests-private-release-5.0-'
        'amd64-nightly-vsphere-ipi-disconnected-ovn-winc-zstream-f7'
    )

    def test_disconnected_job_in_configured_job_names(self, config):
        """The disconnected job name must be listed as an exact entry
        in gcsweb job_names."""
        job_names = config['collector']['gcsweb']['job_names']
        assert self.DISCONNECTED_JOB in job_names, (
            f"Job '{self.DISCONNECTED_JOB}' not found in "
            f"gcsweb job_names in config.yaml"
        )

    def test_version_5_0_is_tracked(self, config):
        """Version 5.0 (extracted from the disconnected job) must be
        in tracking.versions."""
        versions = config['tracking']['versions']
        assert '5.0' in versions

    def test_platform_vsphere_is_tracked(self, config):
        """Platform vsphere (extracted from the disconnected job) must
        be in tracking.platforms."""
        platforms = config['tracking']['platforms']
        assert 'vsphere' in platforms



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
            assert source['job_pattern'] == '*-ote-*'
            assert source['max_prs'] >= 100

        # Negative: the private -winc- sources must not be public.
        private_sources = [s for s in sources if not s.get('public')]
        assert private_sources
        assert all(s['job_pattern'] == '*winc*' for s in private_sources)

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

    def test_five_5_2_nightly_names_and_no_4_18(self, config):
        job_names = config['collector']['gcsweb']['job_names']

        five_two = [name for name in job_names if '-5.2-' in name]
        assert len(five_two) == 5
        assert all(name.endswith('-ovn-winc-f7') for name in five_two)
        expected_lanes = {
            'aws-ipi-ovn-winc-f7',
            'azure-ipi-ovn-winc-f7',
            'gcp-ipi-ovn-winc-f7',
            'vsphere-ipi-disconnected-ovn-winc-f7',
            'aws-upi-ovn-winc-f7',
        }
        actual_lanes = {name.split('amd64-nightly-')[1] for name in five_two}
        assert actual_lanes == expected_lanes

        # Negative: every 4.18 job name is gone.
        assert not [name for name in job_names if '-4.18-' in name]

    def test_prow_gcs_patterns_cover_ote_and_5_2_without_4_18(self, config):
        patterns = config['collector']['prow_gcs']['job_patterns']

        assert any(p == ('periodic-ci-openshift-windows-machine-config-operator'
                         '-master-ote-*')
                   for p in patterns)
        assert any('release-5.2-' in p for p in patterns)

        # Negative: the 4.18 patterns are gone.
        assert not [p for p in patterns if '4.18' in p]

    def test_postsubmit_prefix_covers_master_ote(self, config):
        prefixes = config['collector']['gcsweb']['postsubmit_job_prefixes']

        assert ('branch-ci-openshift-windows-machine-config-operator-master-'
                in prefixes)
        assert ('branch-ci-openshift-windows-machine-config-operator-fbc-'
                in prefixes)
