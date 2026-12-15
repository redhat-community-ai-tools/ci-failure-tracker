"""Tests for GCSWebCollector JUnit XML parsing and diagnostic logging.

Validates that nested testsuites are handled correctly without
double-counting test counts or duplicating test results, and that
the collector logs warnings when jobs return no builds.

Also validates version extraction for rehearse, postsubmit FBC, and
PR job names, job type derivation, and PR log path construction.
"""

import fnmatch
import logging
import os
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import urlparse
from unittest.mock import patch, MagicMock

import pytest
import requests
import yaml

from src.collectors.gcsweb import GCSWebCollector
from src.collectors.base import JobRun, TestResult as CollectorTestResult, TestStatus
from src.storage.database import DashboardDatabase


@pytest.fixture
def collector():
    """Create a GCSWebCollector with minimal config."""
    return GCSWebCollector({'url': 'https://example.com', 'bucket': 'test'})


@pytest.fixture
def collector_with_wmco_map():
    """Create a GCSWebCollector with WMCO version mapping config."""
    return GCSWebCollector({
        'url': 'https://example.com',
        'bucket': 'test',
        'branch_version_map': {'main': '5.1'},
        'wmco_version_map': {'10': '4', '11': '5'},
        'fbc_default_version': '5.1',
    })


@pytest.fixture
def collector_with_public_gcsweb():
    """Create a GCSWebCollector with public gcsweb config."""
    return GCSWebCollector({
        'url': 'https://gcsweb-private.example.com',
        'bucket': 'private-bucket',
        'branch_version_map': {'main': '5.1'},
        'wmco_version_map': {'10': '4', '11': '5'},
        'fbc_default_version': '5.1',
        'postsubmit_gcsweb': {
            'url': 'https://gcsweb-public.example.com',
            'bucket': 'public-bucket',
            'deck_url': 'https://prow.example.com',
        },
    })


FLAT_XML = """\
<testsuite name="suite" tests="3" failures="1" errors="0" skipped="0">
  <testcase name="OCP-1111 test one" time="1.0"/>
  <testcase name="OCP-2222 test two" time="2.0">
    <failure message="boom"/>
  </testcase>
  <testcase name="OCP-3333 test three" time="0.5"/>
</testsuite>
"""

NESTED_XML = """\
<testsuites>
  <testsuite name="parent" tests="10" failures="3" errors="0" skipped="1">
    <testsuite name="child1" tests="5" failures="2" errors="0" skipped="1">
      <testcase name="OCP-1111 test one" time="1.0">
        <failure message="fail1"/>
      </testcase>
      <testcase name="OCP-2222 test two" time="2.0">
        <failure message="fail2"/>
      </testcase>
      <testcase name="OCP-3333 test three" time="0.5">
        <skipped message="skip"/>
      </testcase>
      <testcase name="OCP-4444 test four" time="1.0"/>
      <testcase name="OCP-5555 test five" time="1.0"/>
    </testsuite>
    <testsuite name="child2" tests="5" failures="1" errors="0" skipped="0">
      <testcase name="OCP-6666 test six" time="1.0">
        <failure message="fail3"/>
      </testcase>
      <testcase name="OCP-7777 test seven" time="1.0"/>
      <testcase name="OCP-8888 test eight" time="1.0"/>
      <testcase name="OCP-9999 test nine" time="1.0"/>
      <testcase name="OCP-1010 test ten" time="1.0"/>
    </testsuite>
  </testsuite>
</testsuites>
"""

DEEPLY_NESTED_XML = """\
<testsuites>
  <testsuite name="root" tests="4" failures="1" errors="0" skipped="0">
    <testsuite name="mid" tests="4" failures="1" errors="0" skipped="0">
      <testsuite name="leaf" tests="4" failures="1" errors="0" skipped="0">
        <testcase name="OCP-0001 deep test" time="1.0">
          <failure message="deep fail"/>
        </testcase>
        <testcase name="OCP-0002 deep pass" time="1.0"/>
        <testcase name="OCP-0003 deep pass2" time="1.0"/>
        <testcase name="OCP-0004 deep pass3" time="1.0"/>
      </testsuite>
    </testsuite>
  </testsuite>
</testsuites>
"""

METADATA = {'version': '4.18', 'platform': 'vsphere'}


class TestParseJunitXml:
    """Tests for _parse_junit_xml handling of nested testsuites."""

    def test_flat_testsuite(self, collector):
        root = ET.fromstring(FLAT_XML)
        results = collector._parse_junit_xml(root, 'job1', '100', METADATA)

        assert len(results) == 3
        statuses = {r.test_name: r.status for r in results}
        assert statuses['OCP-1111'] == TestStatus.PASSED
        assert statuses['OCP-2222'] == TestStatus.FAILED
        assert statuses['OCP-3333'] == TestStatus.PASSED

    def test_nested_testsuites_no_duplicate_results(self, collector):
        """Nested testsuites must not produce duplicate TestResult entries."""
        root = ET.fromstring(NESTED_XML)
        results = collector._parse_junit_xml(root, 'job1', '100', METADATA)

        # 10 unique testcases in the XML
        assert len(results) == 10
        names = [r.test_name for r in results]
        assert len(set(names)) == 10

    def test_deeply_nested_no_duplicates(self, collector):
        root = ET.fromstring(DEEPLY_NESTED_XML)
        results = collector._parse_junit_xml(root, 'job1', '100', METADATA)
        assert len(results) == 4


class TestProcessJobRunCounts:
    """Tests for _process_job_run testsuite count aggregation."""

    def _count_from_xml(self, collector, xml_string):
        """Helper: compute counts the same way _process_job_run does."""
        root = ET.fromstring(xml_string)
        total = 0
        failed = 0
        skipped = 0
        all_suites = []
        if root.tag == 'testsuite':
            all_suites.append(root)
        all_suites.extend(root.findall('.//testsuite'))
        for ts in all_suites:
            if ts.findall('testsuite'):
                continue
            total += int(ts.get('tests', 0))
            failed += int(ts.get('failures', 0))
            failed += int(ts.get('errors', 0))
            skipped += int(ts.get('skipped', 0))
        passed = total - failed - skipped
        return total, passed, failed, skipped

    def test_flat_counts(self, collector):
        total, passed, failed, skipped = self._count_from_xml(collector, FLAT_XML)
        assert total == 3
        assert failed == 1
        assert passed == 2
        assert skipped == 0

    def test_nested_counts_no_double_counting(self, collector):
        """Parent testsuite counts must not be added to children's counts."""
        total, passed, failed, skipped = self._count_from_xml(collector, NESTED_XML)
        # Only leaf testsuites: child1 (5 tests, 2 fail, 1 skip) + child2 (5 tests, 1 fail)
        assert total == 10
        assert failed == 3
        assert skipped == 1
        assert passed == 6

    def test_deeply_nested_counts(self, collector):
        total, passed, failed, skipped = self._count_from_xml(collector, DEEPLY_NESTED_XML)
        # Only the leaf testsuite should be counted
        assert total == 4
        assert failed == 1
        assert passed == 3
        assert skipped == 0


class TestDiagnosticLogging:
    """Tests for diagnostic logging when jobs return no builds."""

    def test_list_job_runs_logs_warning_when_no_builds(self, collector, caplog):
        """Collector should warn when a job directory has no builds."""
        with patch.object(collector, '_list_directory', return_value=[]):
            with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                start = datetime.now() - timedelta(days=30)
                end = datetime.now()
                runs = collector._list_job_runs('some-nonexistent-job', start, end)

        assert runs == []
        assert any(
            'No builds found for job: some-nonexistent-job' in msg
            for msg in caplog.messages
        )

    def test_list_job_runs_no_warning_when_builds_exist(self, collector, caplog):
        """Collector should NOT warn when builds are found."""
        ts = int((datetime.now() - timedelta(days=1)).timestamp())
        links = [(f'/gcs/test/logs/job/{ts}/', f'{ts}/')]
        with patch.object(collector, '_list_directory', return_value=links):
            with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                start = datetime.now() - timedelta(days=30)
                end = datetime.now()
                runs = collector._list_job_runs('some-job', start, end)

        assert len(runs) == 1
        assert not any(
            'No builds found' in msg
            for msg in caplog.messages
        )

    def test_list_job_runs_sorts_prow_ids_newest_first(self, collector):
        """Direct GCS listings are ascending, but collection needs newest runs."""
        links = [
            ('/gcs/test/logs/job/2132579106888355840/',
             '2132579106888355840/'),
            ('/gcs/test/logs/job/2132579522699071488/',
             '2132579522699071488/'),
        ]
        with patch.object(collector, '_list_directory', return_value=links):
            runs = collector._list_job_runs(
                'some-job', datetime.min, datetime.now(), max_results=1)

        assert [run['build_id'] for run in runs] == [
            '2132579522699071488',
        ]

    def test_list_directory_logs_warning_on_error(self, collector, caplog):
        """_list_directory should log a warning (not print) on HTTP errors."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = Exception('404 Not Found')
        with patch.object(collector.session, 'get', return_value=mock_response):
            with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                result = collector._list_directory('/gcs/test/logs/missing-job/')

        assert result == []
        assert any(
            'Error listing directory' in msg and '404 Not Found' in msg
            for msg in caplog.messages
        )

    def test_collect_job_runs_logs_empty_jobs_summary(self, collector, caplog):
        """collect_job_runs should log a summary of jobs with no builds."""
        with patch.object(collector, '_resolve_patterns', return_value=[
            'periodic-ci-release-4.23-aws-winc-f7',
            'periodic-ci-release-4.23-gcp-winc-f7',
        ]):
            with patch.object(collector, '_list_job_runs', return_value=[]):
                with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                    start = datetime.now() - timedelta(days=30)
                    end = datetime.now()
                    runs = collector.collect_job_runs(
                        start_date=start,
                        end_date=end,
                        job_patterns=['periodic-ci-release-4.23-*'],
                    )

        assert runs == []
        assert any(
            '2 job(s) returned no builds' in msg
            for msg in caplog.messages
        )

    def test_collect_job_runs_does_not_warn_for_jobs_with_data(self, collector, caplog):
        """Jobs that return builds should not appear in the empty-jobs warning."""
        from src.collectors.base import JobRun

        job_run = JobRun(
            job_name='periodic-ci-release-4.22-aws-winc-f7',
            build_id='123',
            status=TestStatus.PASSED,
            timestamp=datetime.now(),
            duration_seconds=100,
            version='4.22',
            platform='aws',
            total_tests=10,
            passed_tests=10,
            failed_tests=0,
            skipped_tests=0,
        )

        def mock_list_job_runs(job_name, start, end, max_results=100):
            if '4.22' in job_name:
                return [{'job_name': job_name, 'build_id': '123',
                         'path': '/gcs/test/logs/job/123', 'timestamp': datetime.now()}]
            return []

        with patch.object(collector, '_resolve_patterns', return_value=[
            'periodic-ci-release-4.22-aws-winc-f7',
            'periodic-ci-release-4.23-aws-winc-f7',
        ]):
            with patch.object(collector, '_list_job_runs', side_effect=mock_list_job_runs):
                with patch.object(collector, '_process_job_run', return_value=job_run):
                    with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                        start = datetime.now() - timedelta(days=30)
                        end = datetime.now()
                        runs = collector.collect_job_runs(
                            start_date=start,
                            end_date=end,
                            job_patterns=['periodic-ci-release-*'],
                        )

        # Only the 4.23 job should be in the warning
        assert len(runs) == 1
        warning_msgs = [m for m in caplog.messages if 'returned no builds' in m]
        assert len(warning_msgs) == 1
        assert '4.23' in warning_msgs[0]
        assert '4.22' not in warning_msgs[0]

    def test_collect_job_runs_logs_per_version_breakdown(self, collector, caplog):
        """Per-version breakdown should log separate warnings per version."""
        with patch.object(collector, '_resolve_patterns', return_value=[
            'periodic-ci-release-4.22-aws-winc-f7',
            'periodic-ci-release-4.23-gcp-winc-f7',
        ]):
            with patch.object(collector, '_list_job_runs', return_value=[]):
                with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                    start = datetime.now() - timedelta(days=30)
                    end = datetime.now()
                    runs = collector.collect_job_runs(
                        start_date=start,
                        end_date=end,
                        job_patterns=['periodic-ci-release-*'],
                    )

        assert runs == []
        # Each version should get its own per-version breakdown warning
        version_msgs = [
            m for m in caplog.messages if 'job(s) with no builds' in m
        ]
        assert len(version_msgs) == 2
        assert any('Version 4.22: 1 job(s) with no builds' in m for m in version_msgs)
        assert any('Version 4.23: 1 job(s) with no builds' in m for m in version_msgs)

    def test_collect_job_runs_per_version_breakdown_unknown_version(self, collector, caplog):
        """Jobs that don't match release-X.Y should be grouped under 'unknown'."""
        with patch.object(collector, '_resolve_patterns', return_value=[
            'periodic-ci-main-aws-winc',
        ]):
            with patch.object(collector, '_list_job_runs', return_value=[]):
                with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                    start = datetime.now() - timedelta(days=30)
                    end = datetime.now()
                    runs = collector.collect_job_runs(
                        start_date=start,
                        end_date=end,
                        job_patterns=['periodic-ci-main-*'],
                    )

        assert runs == []
        assert any(
            'Version unknown: 1 job(s) with no builds' in m
            for m in caplog.messages
        )

    def test_fetch_file_logs_warning_on_error(self, collector, caplog):
        """_fetch_file should log a warning (not print) on errors."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = Exception('Connection timeout')
        with patch.object(collector.session, 'get', return_value=mock_response):
            with caplog.at_level(logging.WARNING, logger='src.collectors.gcsweb'):
                result = collector._fetch_file('/gcs/test/logs/job/123/finished.json')

        assert result is None
        assert any(
            'Error fetching file' in msg and 'Connection timeout' in msg
            for msg in caplog.messages
        )


class TestRehearsePrefixStripping:
    """Tests for _strip_rehearse_prefix."""

    def test_strips_rehearse_prefix(self, collector):
        result = collector._strip_rehearse_prefix(
            'rehearse-81646-periodic-ci-openshift-openshift-tests-private-'
            'release-4.21-amd64-nightly-aws-ipi-ovn-winc-zstream-f14'
        )
        assert result == (
            'periodic-ci-openshift-openshift-tests-private-'
            'release-4.21-amd64-nightly-aws-ipi-ovn-winc-zstream-f14'
        )

    def test_preserves_non_rehearse_name(self, collector):
        name = 'periodic-ci-openshift-release-4.21-aws-winc-f14'
        assert collector._strip_rehearse_prefix(name) == name

    def test_does_not_strip_rehearse_without_number(self, collector):
        """Negative: 'rehearse-' without a numeric PR ID is not a rehearse prefix."""
        name = 'rehearse-abc-periodic-ci-release-4.21'
        assert collector._strip_rehearse_prefix(name) == name


class TestDeriveJobType:
    """Tests for _derive_job_type -- includes negative cases (AGENTS.md rule 8)."""

    def test_periodic_job(self, collector):
        assert collector._derive_job_type(
            'periodic-ci-openshift-release-4.21-aws-winc-f14'
        ) == 'periodic'

    def test_postsubmit_job(self, collector):
        assert collector._derive_job_type(
            'branch-ci-openshift-windows-machine-config-operator-fbc-main-v10-21-aws-winc'
        ) == 'postsubmit'

    def test_presubmit_job(self, collector):
        assert collector._derive_job_type(
            'pull-ci-openshift-openshift-tests-private-release-4.21-aws-winc'
        ) == 'presubmit'

    def test_rehearse_job(self, collector):
        assert collector._derive_job_type(
            'rehearse-81646-periodic-ci-release-4.21-aws-winc-f14'
        ) == 'rehearse'

    def test_unknown_prefix_defaults_to_periodic(self, collector):
        """Negative: unrecognized prefix should fall back to periodic."""
        assert collector._derive_job_type('custom-job-name-winc') == 'periodic'


class TestExtractMetadataNewPatterns:
    """Tests for _extract_metadata with rehearse, FBC postsubmit, and PR jobs.

    Includes negative test cases for similar-but-incorrect patterns
    (AGENTS.md rule 8).
    """

    def test_rehearse_job_extracts_version(self, collector):
        """Rehearse job: strip prefix, then release-4.21 pattern matches."""
        meta = collector._extract_metadata(
            'rehearse-81646-periodic-ci-openshift-openshift-tests-private-'
            'release-4.21-amd64-nightly-aws-ipi-ovn-winc-zstream-f14'
        )
        assert meta['version'] == '4.21'
        assert meta['platform'] == 'aws'

    def test_rehearse_job_gcp_platform(self, collector):
        meta = collector._extract_metadata(
            'rehearse-81646-periodic-ci-openshift-openshift-tests-private-'
            'release-4.21-amd64-nightly-gcp-ipi-ovn-winc-zstream-f14'
        )
        assert meta['version'] == '4.21'
        assert meta['platform'] == 'gcp'

    def test_rehearse_job_vsphere_platform(self, collector):
        meta = collector._extract_metadata(
            'rehearse-81646-periodic-ci-openshift-openshift-tests-private-'
            'release-4.21-amd64-nightly-vsphere-ipi-ovn-winc-zstream-f14'
        )
        assert meta['version'] == '4.21'
        assert meta['platform'] == 'vsphere'

    def test_fbc_postsubmit_wmco_v10_21(self, collector_with_wmco_map):
        """FBC postsubmit: v10-21 -> OCP 4.21 (WMCO 10 -> OCP major 4)."""
        meta = collector_with_wmco_map._extract_metadata(
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-v10-21-aws-winc'
        )
        assert meta['version'] == '4.21'
        assert meta['platform'] == 'aws'

    def test_fbc_postsubmit_wmco_v11_0(self, collector_with_wmco_map):
        """FBC postsubmit: v11-0 -> OCP 5.0 (WMCO 11 -> OCP major 5)."""
        meta = collector_with_wmco_map._extract_metadata(
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-v11-0-gcp-winc'
        )
        assert meta['version'] == '5.0'
        assert meta['platform'] == 'gcp'

    def test_fbc_postsubmit_no_wmco_map_uses_fallback(self, collector):
        """FBC postsubmit without wmco_version_map uses arithmetic fallback."""
        meta = collector._extract_metadata(
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-v10-21-aws-winc'
        )
        # Fallback: 10 - 6 = 4, so OCP 4.21
        assert meta['version'] == '4.21'

    def test_fbc_postsubmit_no_version_uses_fbc_default(self, collector_with_wmco_map):
        """FBC postsubmit without version segment uses fbc_default_version."""
        meta = collector_with_wmco_map._extract_metadata(
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-aws-winc'
        )
        # No v\d+-\d+ or release-X.Y; fbc_default_version takes precedence
        # over branch_version_map for FBC postsubmit jobs.
        assert meta['version'] == '5.1'
        assert meta['platform'] == 'aws'

    def test_fbc_default_version_not_applied_to_periodic(self, collector_with_wmco_map):
        """Negative: fbc_default_version must NOT apply to periodic main jobs."""
        meta = collector_with_wmco_map._extract_metadata(
            'periodic-ci-openshift-openshift-tests-private-'
            'main-amd64-nightly-aws-ipi-ovn-winc-f7'
        )
        # Periodic job with 'main' should use branch_version_map, not fbc_default
        assert meta['version'] == '5.1'

    def test_presubmit_job_extracts_version(self, collector):
        meta = collector._extract_metadata(
            'pull-ci-openshift-openshift-tests-private-'
            'release-4.21-amd64-aws-ipi-ovn-winc'
        )
        assert meta['version'] == '4.21'
        assert meta['platform'] == 'aws'

    def test_negative_no_version_pattern_returns_unknown(self, collector):
        """Negative: job name with no recognizable version -> 'unknown'."""
        meta = collector._extract_metadata('some-random-job-aws-winc')
        assert meta['version'] == 'unknown'
        assert meta['platform'] == 'aws'

    def test_negative_v_pattern_without_dash_not_matched(self, collector):
        """Negative: 'v1021' (no dash) should NOT match FBC pattern."""
        meta = collector._extract_metadata(
            'branch-ci-openshift-fbc-main-v1021-aws-winc'
        )
        # v1021 doesn't match v(\d+)-(\d+), so should fall through
        assert meta['version'] == 'unknown'

    def test_negative_release_without_version_number(self, collector):
        """Negative: 'release-main' should NOT match release-X.Y."""
        meta = collector._extract_metadata(
            'periodic-ci-openshift-release-main-aws-winc-f14'
        )
        assert meta['version'] == 'unknown'


class TestBuildJobUrl:
    """Tests for _build_job_url -- supports both logs/ and pr-logs/ paths."""

    def test_logs_path(self, collector):
        url = collector._build_job_url('/gcs/test/logs/some-job/12345')
        assert url == (
            'https://qe-private-deck-ci.apps.ci.l2s4.p1.openshiftapps.com'
            '/view/gs/test/logs/some-job/12345'
        )

    def test_pr_logs_path(self, collector):
        url = collector._build_job_url(
            '/gcs/test/pr-logs/pull/openshift_release/81646/'
            'rehearse-81646-periodic-ci-release-4.21-aws-winc/2075066861'
        )
        assert url == (
            'https://qe-private-deck-ci.apps.ci.l2s4.p1.openshiftapps.com'
            '/view/gs/test/pr-logs/pull/openshift_release/81646/'
            'rehearse-81646-periodic-ci-release-4.21-aws-winc/2075066861'
        )


class TestListRecentPrs:
    """Tests for _list_recent_prs."""

    def test_returns_sorted_pr_numbers(self, collector):
        links = [
            ('/gcs/test/pr-logs/pull/openshift_release/100/', '100/'),
            ('/gcs/test/pr-logs/pull/openshift_release/200/', '200/'),
            ('/gcs/test/pr-logs/pull/openshift_release/150/', '150/'),
        ]
        with patch.object(collector, '_list_directory', return_value=links):
            prs = collector._list_recent_prs('openshift_release', max_prs=10)

        assert prs == ['200', '150', '100']

    def test_respects_max_prs_limit(self, collector):
        links = [
            (f'/gcs/test/pr-logs/pull/repo/{i}/', f'{i}/')
            for i in range(1, 50)
        ]
        with patch.object(collector, '_list_directory', return_value=links):
            prs = collector._list_recent_prs('repo', max_prs=5)

        assert len(prs) == 5
        # Should be the 5 highest PR numbers
        assert prs == ['49', '48', '47', '46', '45']

    def test_ignores_non_numeric_entries(self, collector):
        """Negative: non-numeric directory names should be skipped."""
        links = [
            ('/gcs/test/pr-logs/pull/repo/100/', '100/'),
            ('/gcs/test/pr-logs/pull/repo/latest/', 'latest/'),
            ('/gcs/test/pr-logs/pull/repo/abc/', 'abc/'),
        ]
        with patch.object(collector, '_list_directory', return_value=links):
            prs = collector._list_recent_prs('repo', max_prs=10)

        assert prs == ['100']


class TestListPrJobs:
    """Tests for _list_pr_jobs -- fnmatch filtering and path construction."""

    def test_filters_by_pattern(self, collector):
        job_links = [
            ('/gcs/test/pr-logs/pull/repo/100/rehearse-100-aws-winc-f14/', 'rehearse-100-aws-winc-f14/'),
            ('/gcs/test/pr-logs/pull/repo/100/unrelated-job/', 'unrelated-job/'),
        ]
        build_links = [
            ('/gcs/test/pr-logs/pull/repo/100/rehearse-100-aws-winc-f14/2075/', '2075/'),
        ]

        def mock_list(path):
            if path.endswith('/100/'):
                return job_links
            if 'winc' in path:
                return build_links
            return []

        with patch.object(collector, '_list_directory', side_effect=mock_list):
            results = collector._list_pr_jobs('repo', '100', '*winc*')

        assert len(results) == 1
        assert results[0]['job_name'] == 'rehearse-100-aws-winc-f14'
        assert results[0]['build_id'] == '2075'

    def test_pattern_no_match_returns_empty(self, collector):
        """Negative: pattern that matches nothing returns empty list."""
        job_links = [
            ('/gcs/test/pr-logs/pull/repo/100/unrelated-job/', 'unrelated-job/'),
        ]
        with patch.object(collector, '_list_directory', return_value=job_links):
            results = collector._list_pr_jobs('repo', '100', '*winc*')

        assert results == []


class TestCollectAllWithPrSources:
    """Tests for collect_all with pr_log_sources integration."""

    def test_collect_all_works_without_pr_log_sources(self, collector):
        """Config backwards-compatibility: collect_all works when
        pr_log_sources is absent (empty/None)."""
        with patch.object(collector, '_resolve_patterns', return_value=[]):
            job_runs, test_results = collector.collect_all(
                start_date=datetime.now() - timedelta(days=7),
                end_date=datetime.now(),
                job_patterns=['some-pattern'],
                pr_log_sources=None,
            )

        assert job_runs == []
        assert test_results == []

    def test_collect_all_works_with_empty_pr_log_sources(self, collector):
        """Config backwards-compatibility: empty pr_log_sources list."""
        with patch.object(collector, '_resolve_patterns', return_value=[]):
            job_runs, test_results = collector.collect_all(
                start_date=datetime.now() - timedelta(days=7),
                end_date=datetime.now(),
                job_patterns=['some-pattern'],
                pr_log_sources=[],
            )

        assert job_runs == []
        assert test_results == []

    def test_collect_all_calls_pr_sources_when_configured(self, collector):
        """When pr_log_sources is non-empty, _collect_pr_sources is called."""
        pr_sources = [{'repo': 'openshift_release', 'job_pattern': '*winc*', 'max_prs': 5}]

        with patch.object(collector, '_resolve_patterns', return_value=[]):
            with patch.object(
                collector, '_collect_pr_sources',
                return_value=([], [])
            ) as mock_pr:
                collector.collect_all(
                    start_date=datetime.now() - timedelta(days=7),
                    end_date=datetime.now(),
                    job_patterns=['some-pattern'],
                    pr_log_sources=pr_sources,
                )

        mock_pr.assert_called_once()
        call_args = mock_pr.call_args
        assert call_args[0][0] == pr_sources


class TestOperatorToOcpVersion:
    def test_known_operator_versions(self, collector_with_wmco_map):
        assert collector_with_wmco_map.ocp_version_for_operator(
            '11.1.0') == '5.1'
        assert collector_with_wmco_map.ocp_version_for_operator(
            '11.2.0') == '5.2'
        assert collector_with_wmco_map.ocp_version_for_operator(
            '10.22.3-deadbeef') == '4.22'

    def test_invalid_operator_version_returns_none(
            self, collector_with_wmco_map):
        assert collector_with_wmco_map.ocp_version_for_operator(None) is None
        assert collector_with_wmco_map.ocp_version_for_operator(
            'unknown') is None


class TestProcessRunSinglePassJobType:
    """Tests for _process_run_single_pass setting job_type and job_url."""

    def test_sets_job_type_and_dynamic_url(self, collector):
        """Verify job_type is set and job_url is derived from run path."""
        run = {
            'job_name': 'rehearse-81646-periodic-ci-release-4.21-aws-winc-f14',
            'build_id': '2075066861',
            'path': '/gcs/test/pr-logs/pull/openshift_release/81646/'
                    'rehearse-81646-periodic-ci-release-4.21-aws-winc-f14/2075066861',
            'timestamp': None,
        }
        finished = {'timestamp': 1720500000, 'result': 'SUCCESS', 'duration': 3600}

        with patch.object(collector, '_fetch_finished_json', return_value=finished):
            with patch.object(collector, '_fetch_junit_xml_files', return_value=([], True)):
                with patch.object(collector, '_fetch_operator_version_from_csv',
                                  return_value=None):
                    result = collector._process_run_single_pass(run)

        assert result is not None
        job_run, test_results = result
        assert job_run.job_type == 'rehearse'
        assert 'pr-logs/pull' in job_run.job_url
        assert job_run.version == '4.21'

    def test_counts_only_tests_retained_by_suite_filter(self):
        collector = GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'test_suite_filter': 'sig-windows',
        })
        run = {
            'job_name': 'branch-ci-repo-main-ote-aws',
            'build_id': '123',
            'path': '/gcs/test/logs/job/123',
            'timestamp': None,
        }
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }
        root = ET.fromstring(
            '<testsuite tests="2" failures="1">'
            '<testcase name="[sig-windows] lifecycle OCP-91035"/>'
            '<testcase name="[sig-network] unrelated OCP-99999">'
            '<failure message="not a Windows test"/>'
            '</testcase>'
            '</testsuite>')

        with patch.object(collector, '_fetch_finished_json',
                          return_value=finished), \
                patch.object(collector, '_fetch_junit_xml_files',
                             return_value=([(root, '/junit.xml')], True)), \
                patch.object(collector, '_fetch_operator_version_from_csv',
                             return_value='11.1.0'):
            job_run, test_results = collector._process_run_single_pass(run)

        assert [result.test_name for result in test_results] == ['OCP-91035']
        assert job_run.total_tests == 1
        assert job_run.passed_tests == 1
        assert job_run.failed_tests == 0
        assert job_run.skipped_tests == 0
        assert job_run.pass_rate == 100.0

    def test_operator_version_overrides_master_branch_mapping(self):
        collector = GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'branch_version_map': {'master': '5.2'},
            'wmco_version_map': {'11': '5'},
        })
        run = {
            'job_name': 'pull-ci-repo-master-ote-aws',
            'build_id': '123',
            'path': '/gcs/test/logs/job/123',
            'timestamp': None,
        }
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }
        root = ET.fromstring(
            '<testsuite><testcase name="OCP-91035 test"/></testsuite>')

        with patch.object(collector, '_fetch_finished_json',
                          return_value=finished), \
                patch.object(collector, '_fetch_junit_xml_files',
                             return_value=([(root, '/junit.xml')], True)), \
                patch.object(collector, '_fetch_operator_version_from_csv',
                             return_value='11.1.0'):
            job_run, test_results = collector._process_run_single_pass(run)

        assert job_run.operator_version == '11.1.0'
        assert job_run.version == '5.1'
        assert {result.version for result in test_results} == {'5.1'}

    def _master_ote_run(self):
        return {
            'job_name': 'pull-ci-repo-master-ote-aws',
            'build_id': '123',
            'path': '/gcs/test/logs/job/123',
            'timestamp': None,
        }

    def _master_ote_collector(self):
        return GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'branch_version_map': {'master': '5.2'},
            'wmco_version_map': {'11': '5'},
        })

    @staticmethod
    @contextmanager
    def _master_ote_patches():
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }
        root = ET.fromstring(
            '<testsuite><testcase name="OCP-91035 test"/></testsuite>')
        with patch.object(
                GCSWebCollector, '_fetch_finished_json',
                return_value=finished), \
                patch.object(
                    GCSWebCollector, '_fetch_junit_xml_files',
                    return_value=([(root, '/junit.xml')], True)), \
                patch.object(
                    GCSWebCollector, '_fetch_operator_version_from_csv',
                    return_value='11.1.0'):
            yield

    def test_version_filter_uses_csv_override(self):
        """A 5.1 refresh keeps a master run whose CSV maps it to 5.1,
        even though the name-derived version is 5.2."""
        collector = self._master_ote_collector()

        with self._master_ote_patches():
            result = collector._process_run_single_pass(
                self._master_ote_run(), versions=['5.1'])

        assert result is not None
        job_run, _test_results = result
        assert job_run.version == '5.1'

    def test_version_filter_rejects_csv_override_mismatch(self):
        """Negative: a 5.2 refresh rejects the same run because its
        effective version is 5.1, not the requested 5.2."""
        collector = self._master_ote_collector()

        with self._master_ote_patches():
            result = collector._process_run_single_pass(
                self._master_ote_run(), versions=['5.2'])

        assert result is None

    def test_version_filter_falls_back_to_name_without_csv(self):
        """Without a usable CSV version, the name-derived version applies."""
        collector = self._master_ote_collector()
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }
        root = ET.fromstring(
            '<testsuite><testcase name="OCP-91035 test"/></testsuite>')

        with patch.object(
                GCSWebCollector, '_fetch_finished_json',
                return_value=finished), \
                patch.object(
                    GCSWebCollector, '_fetch_junit_xml_files',
                    return_value=([(root, '/junit.xml')], True)), \
                patch.object(
                    GCSWebCollector, '_fetch_operator_version_from_csv',
                    return_value=None):
            result = collector._process_run_single_pass(
                self._master_ote_run(), versions=['5.2'])

        assert result is not None
        job_run, _test_results = result
        assert job_run.version == '5.2'

    def test_failed_csv_read_leaves_build_for_retry(self):
        """A failed CSV read does not finalize the name-based fallback
        version; the build is left uncollected so the next run retries."""
        collector = self._master_ote_collector()
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }

        def failing_listing(path, errors=None):
            if errors is not None:
                errors.append(f"directory listing failed: {path}")
            return []

        with patch.object(
                GCSWebCollector, '_fetch_finished_json',
                return_value=finished), \
                patch.object(
                    GCSWebCollector, '_fetch_junit_xml_files',
                    return_value=([], True)), \
                patch.object(
                    GCSWebCollector, '_list_directory',
                    side_effect=failing_listing):
            result = collector._process_run_single_pass(
                self._master_ote_run())

        assert result is None

    def test_incomplete_junit_snapshot_is_not_persisted(self, collector):
        run = {
            'job_name': 'branch-ci-repo-master-ote-aws',
            'build_id': '123',
            'path': '/gcs/test/logs/job/123',
            'timestamp': None,
        }
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }

        with patch.object(collector, '_fetch_finished_json',
                          return_value=finished), \
                patch.object(collector, '_fetch_operator_version_from_csv',
                             return_value=None), \
                patch.object(collector, '_fetch_junit_xml_files',
                             return_value=([], False)):
            result = collector._process_run_single_pass(run)

        assert result is None

    def test_date_filtering_skips_old_pr_builds(self, collector):
        """Runs outside the date range are skipped when dates are supplied."""
        # finished.json timestamp: 2024-07-09 (old)
        run = {
            'job_name': 'rehearse-100-periodic-ci-release-4.21-aws-winc-f14',
            'build_id': '999',
            'path': '/gcs/test/pr-logs/pull/repo/100/job/999',
            'timestamp': None,
        }
        finished = {'timestamp': 1720500000, 'result': 'SUCCESS', 'duration': 100}

        start_date = datetime(2025, 1, 1)
        end_date = datetime(2025, 12, 31)

        with patch.object(collector, '_fetch_finished_json', return_value=finished):
            result = collector._process_run_single_pass(
                run, start_date=start_date, end_date=end_date
            )

        # Build is from 2024, outside 2025 range -> should be skipped
        assert result is None

    def test_date_filtering_keeps_in_range_builds(self, collector):
        """Runs inside the date range are kept when dates are supplied."""
        # finished.json timestamp: 2025-06-15
        ts = int(datetime(2025, 6, 15).timestamp())
        run = {
            'job_name': 'rehearse-100-periodic-ci-release-4.21-aws-winc-f14',
            'build_id': '999',
            'path': '/gcs/test/pr-logs/pull/repo/100/job/999',
            'timestamp': None,
        }
        finished = {'timestamp': ts, 'result': 'SUCCESS', 'duration': 100}

        start_date = datetime(2025, 1, 1)
        end_date = datetime(2025, 12, 31)

        with patch.object(collector, '_fetch_finished_json', return_value=finished):
            with patch.object(collector, '_fetch_junit_xml_files', return_value=([], True)):
                with patch.object(collector, '_fetch_operator_version_from_csv',
                                  return_value=None):
                    result = collector._process_run_single_pass(
                        run, start_date=start_date, end_date=end_date
                    )

        assert result is not None

    def test_no_date_filtering_by_default(self, collector):
        """Without date params, all runs are processed (backwards compat)."""
        run = {
            'job_name': 'rehearse-100-periodic-ci-release-4.21-aws-winc-f14',
            'build_id': '999',
            'path': '/gcs/test/pr-logs/pull/repo/100/job/999',
            'timestamp': None,
        }
        finished = {'timestamp': 1720500000, 'result': 'SUCCESS', 'duration': 100}

        with patch.object(collector, '_fetch_finished_json', return_value=finished):
            with patch.object(collector, '_fetch_junit_xml_files', return_value=([], True)):
                with patch.object(collector, '_fetch_operator_version_from_csv',
                                  return_value=None):
                    # No start_date/end_date -> old behavior, always processes
                    result = collector._process_run_single_pass(run)

        assert result is not None


class TestOteIncrementalRepair:
    """Legacy OTE rows are reprocessed once and then skipped normally."""

    @staticmethod
    def _job_run(build_id, total_tests, status=TestStatus.PASSED):
        return JobRun(
            job_name='branch-ci-repo-main-ote-aws',
            build_id=build_id,
            status=status,
            timestamp=datetime.now(),
            duration_seconds=60,
            version='5.1',
            platform='aws',
            total_tests=total_tests,
            passed_tests=total_tests if status == TestStatus.PASSED else 0,
            failed_tests=0 if status == TestStatus.PASSED else total_tests,
            skipped_tests=0,
            operator_version='11.1.0',
        )

    @staticmethod
    def _test_result(build_id, test_name, status=TestStatus.PASSED):
        return CollectorTestResult(
            test_name=test_name,
            test_description='test',
            status=status,
            timestamp=datetime.now(),
            duration_seconds=1,
            error_message='failed' if status == TestStatus.FAILED else None,
            job_name='branch-ci-repo-main-ote-aws',
            build_id=build_id,
            version='5.1',
            platform='aws',
        )

    def test_reconcile_versions_updates_job_and_test_rows(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        run = self._job_run('version-reconcile', 1)
        run.version = '5.2'
        run.operator_version = '11.1.0'
        result = self._test_result('version-reconcile', 'OCP-91035')
        result.version = '5.2'
        database.insert_job_runs([run])
        database.insert_test_results([result])

        updated = database.reconcile_build_versions(
            lambda operator: '5.1' if operator == '11.1.0' else None)

        assert updated == 1
        assert database.execute_query(
            'SELECT version FROM job_runs WHERE build_id = ?',
            ('version-reconcile',)) == [{'version': '5.1'}]
        assert database.execute_query(
            'SELECT version FROM test_results WHERE build_id = ?',
            ('version-reconcile',)) == [{'version': '5.1'}]
        database.close()

    def test_purge_deletes_only_literal_legacy_marker(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        legacy_job = 'periodic-ci-example-winc-f7'
        ote_job = 'periodic-ci-example-ote-periodic'
        lookalike_job = 'periodic-ci-example-wincidental-f7'
        runs = []
        results = []
        for job_name, build_id in (
                (legacy_job, 'legacy'),
                (ote_job, 'ote'),
                (lookalike_job, 'lookalike')):
            runs.append(JobRun(
                job_name=job_name, build_id=build_id,
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=1, version='5.2', platform='aws',
                total_tests=1, passed_tests=1, failed_tests=0,
                skipped_tests=0))
            results.append(CollectorTestResult(
                test_name='OCP-91035', test_description='test',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=1, error_message=None,
                job_name=job_name, build_id=build_id,
                version='5.2', platform='aws'))
        database.insert_job_runs(runs)
        database.insert_test_results(results)

        deleted_tests, deleted_jobs = (
            database.delete_job_data_containing(['-winc-']))

        assert (deleted_tests, deleted_jobs) == (1, 1)
        remaining_runs = database.execute_query(
            'SELECT job_name FROM job_runs ORDER BY job_name')
        remaining_tests = database.execute_query(
            'SELECT job_name FROM test_results ORDER BY job_name')
        expected = sorted([lookalike_job, ote_job])
        assert [row['job_name'] for row in remaining_runs] == expected
        assert [row['job_name'] for row in remaining_tests] == expected
        database.close()

    def test_empty_purge_markers_delete_nothing(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([self._job_run('kept', 0)])

        assert database.delete_job_data_containing([]) == (0, 0)
        assert database.get_existing_build_ids() == {
            ('branch-ci-repo-main-ote-aws', 'kept'),
        }
        database.close()

    def test_only_complete_or_legitimate_zero_test_builds_are_skipped(
            self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('complete', 1),
            self._job_run('legacy-raw', 1),
            self._job_run('mixed-format', 2),
            self._job_run('missing-results', 5),
            self._job_run('zero-tests', 0),
        ])
        database.insert_test_results([
            self._test_result('complete', 'OCP-91035'),
            self._test_result('legacy-raw',
                              'Author:rrasouli-Medium-90117-Test'),
            self._test_result('mixed-format', 'OCP-91035'),
            self._test_result(
                'mixed-format', 'Author:rrasouli-Medium-90117-Test'),
        ])

        existing = database.get_existing_build_ids()

        assert existing == {
            ('branch-ci-repo-main-ote-aws', 'complete'),
            ('branch-ci-repo-main-ote-aws', 'zero-tests'),
        }
        database.close()

    def test_repair_atomically_replaces_mixed_test_snapshot(
            self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([self._job_run('repair', 2)])
        database.insert_test_results([
            self._test_result('repair', 'OCP-91035'),
            self._test_result(
                'repair', 'Author:rrasouli-Medium-90117-Test'),
        ])
        repaired_run = self._job_run('repair', 99)
        repaired_results = [
            self._test_result('repair', 'OCP-91035'),
            self._test_result('repair', 'OCP-90117'),
        ]

        inserted = database.replace_collected_builds(
            [repaired_run], repaired_results)

        assert inserted == (1, 2)
        stored = database.execute_query(
            'SELECT test_name FROM test_results '
            'WHERE build_id = ? ORDER BY test_name', ('repair',))
        assert [row['test_name'] for row in stored] == [
            'OCP-90117', 'OCP-91035']
        counts = database.execute_query(
            'SELECT total_tests, passed_tests, failed_tests, skipped_tests '
            'FROM job_runs WHERE build_id = ?', ('repair',))[0]
        assert counts == {
            'total_tests': 2,
            'passed_tests': 2,
            'failed_tests': 0,
            'skipped_tests': 0,
        }
        assert database.get_existing_build_ids() == {
            ('branch-ci-repo-main-ote-aws', 'repair'),
        }
        database.close()

    def test_repair_preserves_retained_annotations(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('annotated-repair', 2, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result(
                'annotated-repair', 'OCP-90117', TestStatus.FAILED),
            self._test_result(
                'annotated-repair',
                'Author:rrasouli-Medium-90117-Test',
                TestStatus.FAILED),
        ])
        database.save_manual_classification(
            'OCP-90117', '5.1', classification='product_bug',
            classified_by='reviewer')
        database.save_jira_issue(
            'OCP-90117', '5.1', jira_issue_key='WINC-9999')
        before = database.execute_query(
            'SELECT classification_timestamp FROM test_results '
            'WHERE build_id = ? AND test_name = ?',
            ('annotated-repair', 'OCP-90117'))[0]

        database.replace_collected_builds(
            [self._job_run(
                'annotated-repair', 1, TestStatus.FAILED)],
            [self._test_result(
                'annotated-repair', 'OCP-90117', TestStatus.FAILED)])

        rows = database.execute_query(
            'SELECT test_name, manual_classification, classified_by, '
            'classification_timestamp, jira_issue_key FROM test_results '
            'WHERE build_id = ?', ('annotated-repair',))
        assert rows == [{
            'test_name': 'OCP-90117',
            'manual_classification': 'product_bug',
            'classified_by': 'reviewer',
            'classification_timestamp': before['classification_timestamp'],
            'jira_issue_key': 'WINC-9999',
        }]
        database.close()

    def test_duplicate_normalized_id_keeps_worst_status(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        run = self._job_run('duplicate', 2, TestStatus.FAILED)
        passed = self._test_result(
            'duplicate', 'OCP-91035', TestStatus.PASSED)
        failed = self._test_result(
            'duplicate', 'OCP-91035', TestStatus.FAILED)

        inserted = database.replace_collected_builds(
            [run], [passed, failed])

        assert inserted == (1, 1)
        rows = database.execute_query(
            'SELECT test_name, status FROM test_results WHERE build_id = ?',
            ('duplicate',))
        assert rows == [{'test_name': 'OCP-91035', 'status': 'failed'}]
        counts = database.execute_query(
            'SELECT total_tests, passed_tests, failed_tests, pass_rate '
            'FROM job_runs WHERE build_id = ?', ('duplicate',))[0]
        assert counts == {
            'total_tests': 1,
            'passed_tests': 0,
            'failed_tests': 1,
            'pass_rate': 0.0,
        }
        database.close()

    def test_error_status_counts_as_failed(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        run = self._job_run('error-build', 2, TestStatus.FAILED)
        results = [
            self._test_result('error-build', 'OCP-91035'),
            self._test_result(
                'error-build', 'OCP-90117', TestStatus.ERROR),
        ]

        inserted = database.replace_collected_builds(
            [run], results)

        assert inserted == (1, 2)
        counts = database.execute_query(
            'SELECT total_tests, passed_tests, failed_tests, '
            'skipped_tests, pass_rate FROM job_runs WHERE build_id = ?',
            ('error-build',))[0]
        assert counts == {
            'total_tests': 2,
            'passed_tests': 1,
            'failed_tests': 1,
            'skipped_tests': 0,
            'pass_rate': 50.0,
        }
        database.close()

    def test_error_survives_dedup_and_counts_as_failed(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        run = self._job_run('error-dedup', 2, TestStatus.FAILED)
        failed = self._test_result(
            'error-dedup', 'OCP-91035', TestStatus.FAILED)
        error = self._test_result(
            'error-dedup', 'OCP-91035', TestStatus.ERROR)

        inserted = database.replace_collected_builds(
            [run], [failed, error])

        assert inserted == (1, 1)
        rows = database.execute_query(
            'SELECT test_name, status FROM test_results '
            'WHERE build_id = ?', ('error-dedup',))
        assert rows == [{'test_name': 'OCP-91035', 'status': 'error'}]
        counts = database.execute_query(
            'SELECT total_tests, passed_tests, failed_tests, pass_rate '
            'FROM job_runs WHERE build_id = ?', ('error-dedup',))[0]
        assert counts == {
            'total_tests': 1,
            'passed_tests': 0,
            'failed_tests': 1,
            'pass_rate': 0.0,
        }
        database.close()

    def test_failed_fetch_build_is_not_replaced(self, tmp_path):
        """A build whose test fetch failed keeps its stored rows and
        counts; an empty snapshot cannot erase earlier data."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('failed-fetch', 2, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result('failed-fetch', 'OCP-90117',
                              TestStatus.FAILED),
        ])

        inserted = database.replace_collected_builds(
            [self._job_run('failed-fetch', 0, TestStatus.FAILED)],
            [self._test_result('failed-fetch', 'OCP-90117',
                               TestStatus.FAILED)],
            skip_builds={('branch-ci-repo-main-ote-aws', 'failed-fetch')})

        assert inserted == (0, 0)
        rows = database.execute_query(
            'SELECT test_name, status FROM test_results '
            'WHERE build_id = ?', ('failed-fetch',))
        assert rows == [{'test_name': 'OCP-90117', 'status': 'failed'}]
        counts = database.execute_query(
            'SELECT total_tests, failed_tests FROM job_runs '
            'WHERE build_id = ?', ('failed-fetch',))[0]
        assert counts == {'total_tests': 2, 'failed_tests': 2}
        database.close()

    def test_unskipped_zero_test_build_still_replaces(self, tmp_path):
        """Negative: builds outside the skip set are replaced normally."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('other-build', 1),
        ])
        database.insert_test_results([
            self._test_result('other-build', 'OCP-90117'),
        ])

        inserted = database.replace_collected_builds(
            [self._job_run('other-build', 0)],
            [],
            skip_builds={('branch-ci-repo-main-ote-aws', 'failed-fetch')})

        assert inserted == (1, 0)
        assert database.execute_query(
            'SELECT * FROM test_results WHERE build_id = ?',
            ('other-build',)) == []
        database.close()

    def test_repair_preserves_annotations_across_rename(self, tmp_path):
        """Annotations saved under a raw name survive repair that
        renames the testcase to its normalized OCP ID."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('rename-repair', 2, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result(
                'rename-repair',
                'Author:rrasouli-Medium-90117-Test',
                TestStatus.FAILED),
        ])
        database.save_manual_classification(
            'Author:rrasouli-Medium-90117-Test', '5.1',
            classification='product_bug', classified_by='reviewer')
        database.save_jira_issue(
            'Author:rrasouli-Medium-90117-Test', '5.1',
            jira_issue_key='WINC-8888')

        database.replace_collected_builds(
            [self._job_run('rename-repair', 1, TestStatus.FAILED)],
            [self._test_result('rename-repair', 'OCP-90117',
                               TestStatus.FAILED)])

        rows = database.execute_query(
            'SELECT test_name, manual_classification, jira_issue_key '
            'FROM test_results WHERE build_id = ?', ('rename-repair',))
        assert rows == [{
            'test_name': 'OCP-90117',
            'manual_classification': 'product_bug',
            'jira_issue_key': 'WINC-8888',
        }]
        database.close()

    def test_exact_annotation_key_wins_over_raw_form(self, tmp_path):
        """Negative: when both forms are annotated, the exact key wins."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('exact-repair', 2, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result('exact-repair', 'OCP-90117',
                              TestStatus.FAILED),
            self._test_result(
                'exact-repair',
                'Author:rrasouli-Medium-90117-Test',
                TestStatus.FAILED),
        ])
        database.save_manual_classification(
            'OCP-90117', '5.1', classification='exact',
            classified_by='reviewer')
        database.save_manual_classification(
            'Author:rrasouli-Medium-90117-Test', '5.1',
            classification='raw', classified_by='reviewer')

        database.replace_collected_builds(
            [self._job_run('exact-repair', 1, TestStatus.FAILED)],
            [self._test_result('exact-repair', 'OCP-90117',
                               TestStatus.FAILED)])

        rows = database.execute_query(
            'SELECT manual_classification FROM test_results '
            'WHERE build_id = ?', ('exact-repair',))
        assert rows == [{'manual_classification': 'exact'}]
        database.close()

    def test_unrelated_raw_annotation_is_not_carried(self, tmp_path):
        """Negative: annotations for a different ID do not transfer."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('no-carry', 1, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result(
                'no-carry', 'Author:rrasouli-Medium-90118-Test',
                TestStatus.FAILED),
        ])
        database.save_manual_classification(
            'Author:rrasouli-Medium-90118-Test', '5.1',
            classification='other', classified_by='reviewer')

        database.replace_collected_builds(
            [self._job_run('no-carry', 1, TestStatus.FAILED)],
            [self._test_result('no-carry', 'OCP-90117',
                               TestStatus.FAILED)])

        rows = database.execute_query(
            'SELECT manual_classification FROM test_results '
            'WHERE build_id = ?', ('no-carry',))
        assert rows == [{'manual_classification': None}]
        database.close()

    def test_replaced_snapshot_with_raw_names_is_complete(self, tmp_path):
        """A replaced build keeps raw testcase names (testcases without
        a Polarion ID) without being refetched every run."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.replace_collected_builds(
            [self._job_run('raw-replaced', 1)],
            [self._test_result('raw-replaced',
                               '[sig-windows] setup check')])

        assert ('branch-ci-repo-main-ote-aws', 'raw-replaced') in \
            database.get_existing_build_ids()
        database.close()

    def test_unrepaired_raw_snapshot_is_retried(self, tmp_path):
        """Negative: legacy snapshots written without replacement are
        still retried once so the current collector can repair them."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([self._job_run('raw-old', 1)])
        database.insert_test_results([
            self._test_result(
                'raw-old', 'Author:rrasouli-Medium-90117-Test'),
        ])

        assert ('branch-ci-repo-main-ote-aws', 'raw-old') not in \
            database.get_existing_build_ids()
        database.close()

    def test_pr_build_keys_are_in_unfiltered_skip_set(self, tmp_path):
        """PR-sourced builds (job names outside the logs/ pattern list)
        are part of the completed set only when the skip query is not
        filtered by job name; that is why the server passes no filter."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([self._job_run('presubmit-build', 1)])
        database.insert_test_results([
            self._test_result('presubmit-build', 'OCP-91035'),
        ])

        assert ('branch-ci-repo-main-ote-aws', 'presubmit-build') not in \
            database.get_existing_build_ids(['other-job'])
        assert ('branch-ci-repo-main-ote-aws', 'presubmit-build') in \
            database.get_existing_build_ids()
        database.close()

    def test_repair_with_no_tests_clears_stale_snapshot(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([self._job_run('empty-repair', 1)])
        database.insert_test_results([
            self._test_result(
                'empty-repair', 'Author:rrasouli-Medium-90117-Test'),
        ])

        database.replace_collected_builds(
            [self._job_run('empty-repair', 1)], [])

        assert database.execute_query(
            'SELECT * FROM test_results WHERE build_id = ?',
            ('empty-repair',)) == []
        counts = database.execute_query(
            'SELECT total_tests, passed_tests, failed_tests, skipped_tests '
            'FROM job_runs WHERE build_id = ?', ('empty-repair',))[0]
        assert counts == {
            'total_tests': 0,
            'passed_tests': 0,
            'failed_tests': 0,
            'skipped_tests': 0,
        }
        assert database.get_existing_build_ids() == {
            ('branch-ci-repo-main-ote-aws', 'empty-repair'),
        }
        database.close()

    def test_job_filter_still_applies_to_complete_builds(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('complete', 1),
            JobRun(
                job_name='other-job', build_id='other',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=1, version='5.1', platform='aws',
                total_tests=0, passed_tests=0, failed_tests=0,
                skipped_tests=0,
            ),
        ])
        database.insert_test_results([
            self._test_result('complete', 'OCP-91035'),
        ])

        existing = database.get_existing_build_ids(
            ['branch-ci-repo-main-ote-aws'])

        assert existing == {
            ('branch-ci-repo-main-ote-aws', 'complete'),
        }
        database.close()

    def test_raw_failure_is_listed_as_real_failure(self, tmp_path):
        """A raw (non-OCP) failure is no longer hidden by a prefix filter.

        The health lookups used to read only ``OCP-`` rows, so a build
        whose only failures had raw names vanished from both the passed
        and failed counts. All failed or errored testcases now count.
        """
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('legacy-failure', 1, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result(
                'legacy-failure',
                'Author:rrasouli-Medium-90117-Test',
                TestStatus.FAILED),
        ])

        details = database.get_build_health_details(
            '11.1.0', 'aws', version='5.1')

        assert len(details) == 1
        assert details[0]['classification'] == 'real'
        assert details[0]['failed_tests'] == [
            {'test_name': 'Author:rrasouli-Medium-90117-Test',
             'excluded': False},
        ]
        database.close()

    def test_excluded_ocp_failure_plus_raw_failure_stays_failed(
            self, tmp_path):
        """A raw failure beside an excluded OCP failure stays a failure.

        With the prefix filter removed, the lookup returns both rows;
        the exclusion check only matches the OCP ID, so the run cannot
        be treated as passed.
        """
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('mixed-failure', 2, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result(
                'mixed-failure', 'OCP-90117', TestStatus.FAILED),
            self._test_result(
                'mixed-failure',
                'Author:rrasouli-Medium-90117-Test',
                TestStatus.FAILED),
        ])

        details = database.get_build_health_details(
            '11.1.0', 'aws', version='5.1',
            excluded_test_ids=['OCP-90117'])

        assert len(details) == 1
        assert details[0]['classification'] == 'real'
        assert details[0]['failed_tests'] == [
            {'test_name': 'OCP-90117', 'excluded': True},
            {'test_name': 'Author:rrasouli-Medium-90117-Test',
             'excluded': False},
        ]
        database.close()

    def test_error_status_test_is_listed_as_failure(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_job_runs([
            self._job_run('error-failure', 1, TestStatus.FAILED),
        ])
        database.insert_test_results([
            self._test_result(
                'error-failure', 'OCP-90117', TestStatus.ERROR),
        ])

        details = database.get_build_health_details(
            '11.1.0', 'aws', version='5.1')

        assert len(details) == 1
        assert details[0]['classification'] == 'real'
        assert details[0]['failed_tests'] == [
            {'test_name': 'OCP-90117', 'excluded': False},
        ]
        database.close()


class TestOteTestNames:
    """OTE names use sig markers and may omit the OCP- ID prefix."""

    def test_bracket_tag_after_id_strips_separator(self, collector):
        """A bracket tag between the ID and the description must not
        leave its trailing dash on the description."""
        raw = (
            'Author:rrasouli-Medium-90117-[tls-adherence]-'
            'WMCO metrics endpoint uses default TLS profile'
        )

        test_id, description = collector._extract_test_name(raw)

        assert test_id == 'OCP-90117'
        assert description == (
            'WMCO metrics endpoint uses default TLS profile')

    def test_author_before_smokerun_id_is_normalized(self, collector):
        raw = (
            '[OTP][sig-windows] Windows_Containers '
            'Author:rrasouli-Smokerun-Medium-79100-'
            'Horizontal Pod Autoscaling with Windows containers'
        )

        test_id, description = collector._extract_test_name(raw)

        assert test_id == 'OCP-79100'
        assert description == (
            'Horizontal Pod Autoscaling with Windows containers')

    def test_author_after_smokerun_id_is_normalized(self, collector):
        raw = (
            '[OTP][sig-windows] Windows_Containers '
            'Smokerun-Author:rrasouli-Medium-42204-'
            'Create Windows pod with a Projected Volume'
        )

        test_id, description = collector._extract_test_name(raw)

        assert test_id == 'OCP-42204'
        assert description == 'Create Windows pod with a Projected Volume'

    @pytest.mark.parametrize(('raw', 'expected_id'), [
        (
            'Author:rrasouli-Longduration-Smokerun-Medium-76765-'
            'WICD Remove Services',
            'OCP-76765',
        ),
        (
            'Author:rrasouli-Medium-90117-[tls-adherence]-'
            'WMCO metrics endpoint uses default TLS profile',
            'OCP-90117',
        ),
        (
            'Longduration-Author:rrasouli-NonPreRelease-High-37096-'
            'Schedule Windows workloads with multiple OS variants',
            'OCP-37096',
        ),
    ])
    def test_metadata_variants_are_normalized(
            self, collector, raw, expected_id):
        test_id, _description = collector._extract_test_name(raw)

        assert test_id == expected_id

    def test_unstructured_bare_number_is_not_treated_as_test_id(
            self, collector):
        raw = '[sig-windows] retry after 20261 seconds'

        test_id, description = collector._extract_test_name(raw)

        assert test_id == raw
        assert description == raw

    def test_sig_windows_filter_accepts_new_ote_name(self):
        collector = GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'test_suite_filter': 'sig-windows',
        })
        root = ET.fromstring(
            '<testsuite>'
            '<testcase name="[sig-windows] lifecycle OCP-91035"/>'
            '<testcase name="[sig-network] unrelated OCP-99999"/>'
            '</testsuite>')

        results = collector._parse_junit_xml(
            root, 'job', 'build', {'version': '5.1', 'platform': 'aws'})

        assert [result.test_name for result in results] == ['OCP-91035']


class TestExtractTestNameLeadingHyphen:
    """Tests for _extract_test_name stripping leading hyphens from descriptions.

    Covers the bug reported in issue #79 where test descriptions like
    '-Cluster-wide proxy acceptance test' displayed with a spurious
    leading hyphen in the dashboard.

    Includes negative cases (AGENTS.md rule 8) to ensure intra-name
    hyphens are preserved.
    """

    def test_leading_hyphen_stripped_via_sig_bracket(self, collector):
        """Hyphen after [sig-windows] bracket should be stripped."""
        raw = (
            "OCP-65980:sgao:Windows_Containers:"
            "[sig-windows] -Cluster-wide proxy acceptance test"
        )
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-65980"
        assert desc == "Cluster-wide proxy acceptance test"

    def test_leading_hyphen_stripped_without_brackets(self, collector):
        """Hyphen directly after OCP ID should be stripped."""
        raw = "OCP-71173 -Test connectivity from Windows nodes behind proxy"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-71173"
        assert desc == "Test connectivity from Windows nodes behind proxy"

    def test_leading_hyphen_space_stripped(self, collector):
        """Hyphen-space prefix in description should be stripped."""
        raw = "OCP-68320:[sig-windows] -Import custom CA certificates"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-68320"
        assert desc == "Import custom CA certificates"

    def test_intra_name_hyphens_preserved(self, collector):
        """Negative: hyphens within the description must NOT be removed."""
        raw = "OCP-28632:[sig-windows] east-west network connectivity"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-28632"
        assert desc == "east-west network connectivity"

    def test_no_leading_hyphen_unchanged(self, collector):
        """Negative: descriptions without leading hyphens stay intact."""
        raw = "OCP-50924:[sig-windows] Windows instances react to kubelet CA rotation"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-50924"
        assert desc == "Windows instances react to kubelet CA rotation"

    def test_colon_separator_stripped(self, collector):
        """Leading colon separator after cleanup should be stripped."""
        raw = "OCP-12345: some test description"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-12345"
        assert desc == "some test description"

    def test_multiple_leading_separators_stripped(self, collector):
        """Multiple leading separator chars (:-space) all stripped."""
        raw = "OCP-99999:- test with mixed separators"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-99999"
        assert desc == "test with mixed separators"

    def test_with_test_suite_filter(self):
        """Leading hyphen stripped even after test_suite_filter removal."""
        c = GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'test_suite_filter': 'Windows_Containers',
        })
        raw = (
            "OCP-66670:[sig-windows] Windows_Containers "
            "-Cluster-wide proxy trusted-ca configmap tests"
        )
        test_id, desc = c._extract_test_name(raw)
        assert test_id == "OCP-66670"
        assert desc == "Cluster-wide proxy trusted-ca configmap tests"

    def test_bracket_adjacent_hyphen_no_space(self, collector):
        """Issue #134: bracket tag directly followed by hyphen (no space)
        must not leave a leading hyphen in the description."""
        raw = (
            "OCP-65980 [node-proxy]-Cluster-wide proxy "
            "acceptance test [Serial][Disruptive]"
        )
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-65980"
        assert desc == "Cluster-wide proxy acceptance test"

    def test_bracket_with_space_still_works(self, collector):
        """Regression guard: bracket tag with normal space separator
        still produces clean description."""
        raw = (
            "OCP-65980 [node-proxy] Cluster-wide proxy "
            "acceptance test [Serial]"
        )
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-65980"
        assert desc == "Cluster-wide proxy acceptance test"

    def test_bracket_adjacent_hyphen_preserves_internal(self, collector):
        """Negative: hyphens within description body are preserved
        even when bracket is adjacent to hyphen."""
        raw = "OCP-65980 [node-proxy]-east-west connectivity test"
        test_id, desc = collector._extract_test_name(raw)
        assert test_id == "OCP-65980"
        assert desc == "east-west connectivity test"


class TestPublicGCSWebSource:
    """Tests for public gcsweb instance support (issue #140).

    Validates that the collector resolves wildcard patterns against
    both the private and public gcsweb instances, and uses the correct
    base URL, bucket, and Deck URL for jobs from the public bucket.
    """

    def test_public_job_names_are_pre_registered(self):
        job = (
            'periodic-ci-openshift-windows-machine-config-operator-master-'
            'ote-gcp-ipi-ote-periodic')
        collector = GCSWebCollector({
            'url': 'https://gcsweb-private.example.com',
            'bucket': 'private-bucket',
            'postsubmit_gcsweb': {
                'url': 'https://gcsweb-public.example.com',
                'bucket': 'public-bucket',
            },
            'public_job_names': [job],
        })

        assert collector.public_jobs == [job]
        assert collector._get_bucket_for_job(job) == 'public-bucket'

    def test_public_discovery_filters_retired_winc_jobs(self):
        discovered = [
            'branch-ci-openshift-windows-machine-config-operator-fbc-'
            'main-aws-winc',
            'branch-ci-openshift-windows-machine-config-operator-fbc-'
            'main-ote-aws-ipi-postsubmit',
        ]
        with patch.object(GCSWebCollector, '_resolve_prefix',
                          return_value=discovered):
            collector = GCSWebCollector({
                'url': 'https://gcsweb-private.example.com',
                'bucket': 'private-bucket',
                'postsubmit_gcsweb': {
                    'url': 'https://gcsweb-public.example.com',
                    'bucket': 'public-bucket',
                },
                'postsubmit_job_prefixes': ['branch-ci-example-'],
                'public_job_name_markers': ['-ote'],
            })

        assert collector.public_jobs == [discovered[1]]

    def test_get_base_url_private_path(self, collector_with_public_gcsweb):
        """Private bucket paths use the private gcsweb URL."""
        url = collector_with_public_gcsweb._get_base_url(
            '/gcs/private-bucket/logs/some-job/')
        assert url == 'https://gcsweb-private.example.com'

    def test_get_base_url_public_path(self, collector_with_public_gcsweb):
        """Public bucket paths use the public gcsweb URL."""
        url = collector_with_public_gcsweb._get_base_url(
            '/gcs/public-bucket/logs/some-job/')
        assert url == 'https://gcsweb-public.example.com'

    def test_get_base_url_no_public_config(self, collector):
        """Without postsubmit_gcsweb, all paths use the primary URL."""
        url = collector._get_base_url('/gcs/origin-ci-test/logs/job/')
        assert url == 'https://example.com'

    def test_get_bucket_for_public_job(self, collector_with_public_gcsweb):
        """Jobs in _public_jobs use the public bucket."""
        collector_with_public_gcsweb._public_jobs.add('fbc-job-1')
        bucket = collector_with_public_gcsweb._get_bucket_for_job(
            'fbc-job-1')
        assert bucket == 'public-bucket'

    def test_get_bucket_for_private_job(self, collector_with_public_gcsweb):
        """Jobs not in _public_jobs use the private bucket."""
        bucket = collector_with_public_gcsweb._get_bucket_for_job(
            'private-job-1')
        assert bucket == 'private-bucket'

    def test_get_deck_url_for_public_bucket(
            self, collector_with_public_gcsweb):
        """Public bucket maps to the public Deck URL."""
        deck = collector_with_public_gcsweb._get_deck_url_for_bucket(
            'public-bucket')
        assert deck == 'https://prow.example.com'

    def test_get_deck_url_for_private_bucket(
            self, collector_with_public_gcsweb):
        """Private bucket maps to the private Deck URL."""
        deck = collector_with_public_gcsweb._get_deck_url_for_bucket(
            'private-bucket')
        assert 'qe-private-deck' in deck

    def test_resolve_patterns_queries_public_bucket(
            self, collector_with_public_gcsweb):
        """Wildcard patterns are resolved against both buckets."""
        private_links = [
            ('/gcs/private-bucket/logs/periodic-ci-winc-aws/',
             'periodic-ci-winc-aws/'),
        ]
        public_links = [
            ('/gcs/public-bucket/logs/'
             'branch-ci-openshift-wmco-fbc-main-aws-winc/',
             'branch-ci-openshift-wmco-fbc-main-aws-winc/'),
            ('/gcs/public-bucket/logs/'
             'branch-ci-openshift-wmco-fbc-main-gcp-winc/',
             'branch-ci-openshift-wmco-fbc-main-gcp-winc/'),
        ]

        def mock_list(path):
            if 'private-bucket' in path:
                return private_links
            if 'public-bucket' in path:
                return public_links
            return []

        with patch.object(collector_with_public_gcsweb,
                          '_list_directory', side_effect=mock_list):
            result = collector_with_public_gcsweb._resolve_patterns(
                ['branch-ci-openshift-wmco-fbc-main-*-winc'])

        assert 'branch-ci-openshift-wmco-fbc-main-aws-winc' in result
        assert 'branch-ci-openshift-wmco-fbc-main-gcp-winc' in result
        assert len(result) == 2

    def test_resolve_patterns_tracks_public_jobs(
            self, collector_with_public_gcsweb):
        """Jobs resolved from the public bucket are tracked."""
        public_links = [
            ('/gcs/public-bucket/logs/fbc-main-aws-winc/',
             'fbc-main-aws-winc/'),
        ]

        def mock_list(path):
            if 'public-bucket' in path:
                return public_links
            return []

        with patch.object(collector_with_public_gcsweb,
                          '_list_directory', side_effect=mock_list):
            collector_with_public_gcsweb._resolve_patterns(
                ['fbc-main-*-winc'])

        assert 'fbc-main-aws-winc' in \
            collector_with_public_gcsweb._public_jobs

    def test_resolve_patterns_no_public_without_config(self, collector):
        """Without postsubmit_gcsweb, only the primary bucket is queried."""
        primary_links = [
            ('/gcs/test/logs/periodic-ci-winc-aws/',
             'periodic-ci-winc-aws/'),
        ]

        with patch.object(collector, '_list_directory',
                          return_value=primary_links) as mock_list:
            collector._resolve_patterns(['periodic-ci-*'])

        # _list_directory should only be called once (primary bucket)
        mock_list.assert_called_once_with('/gcs/test/logs/')

    def test_build_job_url_public_path(self, collector_with_public_gcsweb):
        """Job URL for a public bucket path uses the public Deck URL."""
        url = collector_with_public_gcsweb._build_job_url(
            '/gcs/public-bucket/logs/fbc-main-aws-winc/12345')
        assert url == (
            'https://prow.example.com'
            '/view/gs/public-bucket/logs/fbc-main-aws-winc/12345')

    def test_build_job_url_private_path(self, collector_with_public_gcsweb):
        """Job URL for a private bucket path uses the private Deck URL."""
        url = collector_with_public_gcsweb._build_job_url(
            '/gcs/private-bucket/logs/periodic-job/12345')
        assert 'qe-private-deck' in url
        assert 'private-bucket' in url

    def test_list_job_runs_uses_public_bucket(
            self, collector_with_public_gcsweb):
        """_list_job_runs constructs path with public bucket for
        public jobs."""
        collector_with_public_gcsweb._public_jobs.add('fbc-main-aws-winc')

        with patch.object(collector_with_public_gcsweb,
                          '_list_directory',
                          return_value=[]) as mock_list:
            start = datetime.now() - timedelta(days=7)
            end = datetime.now()
            collector_with_public_gcsweb._list_job_runs(
                'fbc-main-aws-winc', start, end)

        mock_list.assert_called_once_with(
            '/gcs/public-bucket/logs/fbc-main-aws-winc/')

    def test_list_job_runs_uses_private_bucket_for_private_jobs(
            self, collector_with_public_gcsweb):
        """_list_job_runs constructs path with private bucket for
        non-public jobs."""
        with patch.object(collector_with_public_gcsweb,
                          '_list_directory',
                          return_value=[]) as mock_list:
            start = datetime.now() - timedelta(days=7)
            end = datetime.now()
            collector_with_public_gcsweb._list_job_runs(
                'periodic-ci-winc-aws', start, end)

        mock_list.assert_called_once_with(
            '/gcs/private-bucket/logs/periodic-ci-winc-aws/')

    def test_fbc_version_50(self, collector_with_public_gcsweb):
        """FBC postsubmit without version segment uses 5.1."""
        meta = collector_with_public_gcsweb._extract_metadata(
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-aws-ipi-ovn-winc')
        assert meta['version'] == '5.1'
        assert meta['platform'] == 'aws'

    def test_fbc_version_50_all_platforms(
            self, collector_with_public_gcsweb):
        """All 7 FBC postsubmit job names should resolve to 5.1."""
        jobs = [
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-aws-ipi-ovn-winc',
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-aws-upi-ovn-winc',
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-azure-ipi-ovn-winc',
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-gcp-ipi-ovn-winc',
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-nutanix-ipi-ovn-winc',
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-vsphere-ipi-ovn-winc',
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-vsphere-ipi-proxy-ovn-winc',
        ]
        for job in jobs:
            meta = collector_with_public_gcsweb._extract_metadata(job)
            assert meta['version'] == '5.1', f'{job} -> {meta}'

    def test_negative_non_fbc_not_tracked_as_public(
            self, collector_with_public_gcsweb):
        """Non-FBC jobs resolved from private bucket must not appear
        in _public_jobs."""
        private_links = [
            ('/gcs/private-bucket/logs/periodic-ci-winc-aws/',
             'periodic-ci-winc-aws/'),
        ]

        def mock_list(path):
            if 'private-bucket' in path:
                return private_links
            return []

        with patch.object(collector_with_public_gcsweb,
                          '_list_directory', side_effect=mock_list):
            collector_with_public_gcsweb._resolve_patterns(
                ['periodic-ci-*'])

        assert 'periodic-ci-winc-aws' not in \
            collector_with_public_gcsweb._public_jobs


class TestHealthCheckRetry:
    """Tests for health_check retry logic on transient HTTP 403.

    Validates that a single 403 does not immediately report token
    expiry (issue #161 false positive), and that persistent 403s
    still report the correct error after all retries are exhausted.
    """

    def test_health_check_succeeds_on_first_try(self, collector):
        """Health check passes immediately when the first request
        returns 200."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        with patch.object(collector.session, 'get',
                          return_value=mock_response):
            result = collector.health_check()

        assert result is True
        assert collector.health_error is None

    def test_health_check_retries_on_transient_403(self, collector):
        """Health check succeeds when the first request returns 403
        but a retry returns 200."""
        resp_403 = MagicMock()
        resp_403.status_code = 403
        resp_200 = MagicMock()
        resp_200.status_code = 200

        with patch.object(collector.session, 'get',
                          side_effect=[resp_403, resp_200]):
            with patch('src.collectors.gcsweb.time.sleep'):
                result = collector.health_check()

        assert result is True
        assert collector.health_error is None

    def test_health_check_fails_after_all_retries_exhausted(
            self, collector):
        """Health check fails with token-expiry message only after
        all 3 retries return 403."""
        resp_403 = MagicMock()
        resp_403.status_code = 403

        with patch.object(collector.session, 'get',
                          return_value=resp_403):
            with patch('src.collectors.gcsweb.time.sleep'):
                result = collector.health_check()

        assert result is False
        assert '403' in collector.health_error
        assert 'token' in collector.health_error.lower()

    def test_health_check_succeeds_on_last_retry(self, collector):
        """Health check succeeds when the last retry (3rd attempt)
        returns 200."""
        resp_403 = MagicMock()
        resp_403.status_code = 403
        resp_200 = MagicMock()
        resp_200.status_code = 200

        with patch.object(collector.session, 'get',
                          side_effect=[resp_403, resp_403, resp_200]):
            with patch('src.collectors.gcsweb.time.sleep'):
                result = collector.health_check()

        assert result is True
        assert collector.health_error is None

    def test_health_check_no_retry_on_non_403_error(self, collector):
        """Non-403 HTTP errors should fail immediately without
        retrying."""
        resp_500 = MagicMock()
        resp_500.status_code = 500

        with patch.object(collector.session, 'get',
                          return_value=resp_500) as mock_get:
            result = collector.health_check()

        assert result is False
        assert '500' in collector.health_error
        # Should only be called once -- no retry for 500
        mock_get.assert_called_once()

    def test_health_check_no_retry_on_connection_error(self, collector):
        """Connection errors should fail immediately without
        retrying."""
        with patch.object(collector.session, 'get',
                          side_effect=Exception('Connection refused')) \
                as mock_get:
            result = collector.health_check()

        assert result is False
        assert collector.health_error == (
            'Cannot reach GCSWeb at https://example.com')
        assert 'Connection refused' not in collector.health_error
        mock_get.assert_called_once()

    def test_health_check_logs_retry_attempts(self, collector, caplog):
        """Retry attempts are logged as warnings."""
        resp_403 = MagicMock()
        resp_403.status_code = 403

        with patch.object(collector.session, 'get',
                          return_value=resp_403):
            with patch('src.collectors.gcsweb.time.sleep'):
                with caplog.at_level(logging.WARNING,
                                     logger='src.collectors.gcsweb'):
                    collector.health_check()

        retry_msgs = [m for m in caplog.messages
                      if 'retrying' in m.lower()]
        # 2 retry warnings (attempts 1 and 2; attempt 3 is the
        # final failure, no retry log)
        assert len(retry_msgs) == 2


class TestHealthCheckDegradedSource:
    """Tests for continuing collection when the primary source is down.

    The private gcsweb instance can return HTTP 500 while its own
    server-side GCS credentials are broken. That must not block
    collection of public postsubmit jobs, which use a separate,
    healthy gcsweb instance.
    """

    @staticmethod
    def _response(status_code):
        response = MagicMock()
        response.status_code = status_code
        return response

    def test_public_only_health_skips_private_source(self):
        collector = GCSWebCollector({
            'url': 'https://gcsweb-private.example.com',
            'bucket': 'private-bucket',
            'private_source_enabled': False,
            'postsubmit_gcsweb': {
                'url': 'https://gcsweb-public.example.com',
                'bucket': 'public-bucket',
            },
        })
        with patch.object(collector.session, 'get') as private_get, \
                patch.object(collector._public_session, 'get',
                             return_value=self._response(200)):
            result = collector.health_check()

        assert result is True
        assert collector.health_error is None
        assert collector.health_warning is None
        private_get.assert_not_called()

    def test_public_only_gcs_fallback_is_not_partial_data(self):
        collector = GCSWebCollector({
            'url': 'https://gcsweb-private.example.com',
            'bucket': 'private-bucket',
            'private_source_enabled': False,
            'postsubmit_gcsweb': {
                'url': 'https://gcsweb-public.example.com',
                'bucket': 'public-bucket',
            },
        })
        with patch.object(collector.session, 'get') as private_get, \
                patch.object(collector._public_session, 'get',
                             return_value=self._response(503)), \
                patch.object(collector, '_check_public_bucket',
                             return_value=(True, None)):
            result = collector.health_check()

        assert result is True
        assert collector.health_error is None
        assert collector.health_warning is None
        assert collector._public_gcsweb_available is False
        private_get.assert_not_called()

    def test_public_only_fails_when_all_public_access_is_down(self):
        collector = GCSWebCollector({
            'url': 'https://gcsweb-private.example.com',
            'bucket': 'private-bucket',
            'private_source_enabled': False,
            'postsubmit_gcsweb': {
                'url': 'https://gcsweb-public.example.com',
                'bucket': 'public-bucket',
            },
        })
        with patch.object(collector._public_session, 'get',
                          return_value=self._response(503)), \
                patch.object(collector, '_check_public_bucket',
                             return_value=(False, 'HTTP 503')):
            result = collector.health_check()

        assert result is False
        assert 'Public GCSWeb unavailable' in collector.health_error
        assert 'public GCS API unavailable' in collector.health_error

    def test_private_500_falls_through_to_public(
            self, collector_with_public_gcsweb):
        """A private HTTP 500 is not fatal when the public source is
        healthy."""
        with patch.object(collector_with_public_gcsweb.session, 'get',
                          return_value=self._response(500)), \
                patch.object(collector_with_public_gcsweb
                             ._public_session, 'get',
                             return_value=self._response(200)):
            result = collector_with_public_gcsweb.health_check()

        assert result is True
        assert collector_with_public_gcsweb.health_error is None
        assert '500' in collector_with_public_gcsweb.health_warning

    def test_public_probe_uses_public_url_and_session(
            self, collector_with_public_gcsweb):
        """The fallback probe hits the public instance with the
        unauthenticated session, never the private token."""
        collector = collector_with_public_gcsweb
        with patch.object(collector.session, 'get',
                          return_value=self._response(500)), \
                patch.object(collector._public_session, 'get',
                             return_value=self._response(200)) \
                as public_get:
            collector.health_check()

        public_get.assert_called_once()
        url = public_get.call_args[0][0]
        parsed_url = urlparse(url)
        assert parsed_url.hostname == 'gcsweb-public.example.com'
        assert '/gcs/public-bucket/' in parsed_url.path
        assert 'private-bucket' not in url

    def test_private_500_without_public_source_still_fails(
            self, collector):
        """Without a configured public source, a private outage is
        still fatal -- no false success."""
        with patch.object(collector.session, 'get',
                          return_value=self._response(500)) \
                as mock_get:
            result = collector.health_check()

        assert result is False
        assert '500' in collector.health_error
        assert collector.health_warning is None
        mock_get.assert_called_once()

    def test_both_sources_down_fails(self, collector_with_public_gcsweb):
        """When both sources are unhealthy, the health check fails and
        reports both errors."""
        with patch.object(collector_with_public_gcsweb.session, 'get',
                          return_value=self._response(500)), \
                patch.object(collector_with_public_gcsweb
                             ._public_session, 'get',
                             return_value=self._response(503)), \
                patch.object(collector_with_public_gcsweb,
                             '_check_public_bucket',
                             return_value=(False, 'GCS API HTTP 503')):
            result = collector_with_public_gcsweb.health_check()

        assert result is False
        assert collector_with_public_gcsweb.health_warning is None
        error = collector_with_public_gcsweb.health_error
        assert '500' in error
        assert '503' in error
        assert 'public source also unavailable' in error

    def test_gcs_api_fallback_when_both_gcsweb_sources_are_down(
            self, collector_with_public_gcsweb):
        """Public collection continues when its bucket is directly readable."""
        collector = collector_with_public_gcsweb
        with patch.object(collector.session, 'get',
                          return_value=self._response(503)), \
                patch.object(collector._public_session, 'get',
                             return_value=self._response(503)), \
                patch.object(collector, '_check_public_bucket',
                             return_value=(True, None)) as check_bucket:
            result = collector.health_check()

        assert result is True
        assert collector.health_error is None
        assert 'public GCS API' in collector.health_warning
        assert collector._public_gcsweb_available is False
        check_bucket.assert_called_once_with('public-bucket')

    def test_private_403_falls_through_to_public(
            self, collector_with_public_gcsweb):
        """An expired private token also degrades to public collection
        rather than aborting."""
        with patch.object(collector_with_public_gcsweb.session, 'get',
                          return_value=self._response(403)), \
                patch.object(collector_with_public_gcsweb
                             ._public_session, 'get',
                             return_value=self._response(200)), \
                patch('src.collectors.gcsweb.time.sleep'):
            result = collector_with_public_gcsweb.health_check()

        assert result is True
        assert '403' in collector_with_public_gcsweb.health_warning
        assert 'token' in collector_with_public_gcsweb.health_warning.lower()

    def test_public_403_has_no_token_hint(
            self, collector_with_public_gcsweb):
        """A 403 from the public instance is not a token problem, so it
        must not tell the operator to renew API_KEY."""
        with patch.object(collector_with_public_gcsweb.session, 'get',
                          return_value=self._response(500)), \
                patch.object(collector_with_public_gcsweb
                             ._public_session, 'get',
                             return_value=self._response(403)), \
                patch.object(collector_with_public_gcsweb,
                             '_check_public_bucket',
                             return_value=(False, 'GCS API HTTP 403')):
            result = collector_with_public_gcsweb.health_check()

        assert result is False
        assert 'API_KEY' not in collector_with_public_gcsweb.health_error


class TestPublicGCSFallback:
    """Tests for direct public GCS access when gcsweb returns 5xx."""

    @staticmethod
    def _json_response(payload):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = payload
        return response

    def test_directory_listing_uses_json_api_and_paginates(
            self, collector_with_public_gcsweb):
        collector = collector_with_public_gcsweb
        collector._public_gcsweb_available = False
        first = self._json_response({
            'prefixes': [
                'logs/example-job/2132579106888355840/',
            ],
            'items': [
                {'name': 'logs/example-job/finished.json'},
                {'name': 'logs/example-job/nested/not-immediate.txt'},
            ],
            'nextPageToken': 'next-page',
        })
        second = self._json_response({
            'prefixes': [
                'logs/example-job/2132579522699071488/',
            ],
        })

        with patch.object(collector._public_session, 'get',
                          side_effect=[first, second]) as mock_get:
            links = collector._list_directory(
                '/gcs/public-bucket/logs/example-job/')

        assert links == [
            ('/gcs/public-bucket/logs/example-job/2132579106888355840/',
             '2132579106888355840/'),
            ('/gcs/public-bucket/logs/example-job/finished.json',
             'finished.json'),
            ('/gcs/public-bucket/logs/example-job/2132579522699071488/',
             '2132579522699071488/'),
        ]
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[0].kwargs['params'] == {
            'prefix': 'logs/example-job/',
            'delimiter': '/',
            'maxResults': 1000,
        }
        assert mock_get.call_args_list[1].kwargs['params']['pageToken'] == (
            'next-page')

    def test_gcsweb_503_falls_back_to_json_api(
            self, collector_with_public_gcsweb):
        collector = collector_with_public_gcsweb
        failed = MagicMock()
        failed.status_code = 503
        failed.raise_for_status.side_effect = RuntimeError('HTTP 503')
        direct_links = [('/gcs/public-bucket/logs/job/123/', '123/')]

        with patch.object(collector._public_session, 'get',
                          return_value=failed), \
                patch.object(collector, '_list_public_gcs_directory',
                             return_value=direct_links) as direct:
            links = collector._list_directory(
                '/gcs/public-bucket/logs/job/')

        assert links == direct_links
        assert collector._public_gcsweb_available is False
        direct.assert_called_once_with('/gcs/public-bucket/logs/job/', None)

    def test_direct_gcs_failure_marks_junit_snapshot_incomplete(
            self, collector_with_public_gcsweb):
        collector = collector_with_public_gcsweb
        collector._public_gcsweb_available = False
        failed = MagicMock()
        failed.raise_for_status.side_effect = RuntimeError('HTTP 503')

        with patch.object(collector._public_session, 'get',
                          return_value=failed):
            files, complete = collector._fetch_junit_xml_files(
                '/gcs/public-bucket/logs/job/123')

        assert files == []
        assert complete is False

    def test_file_fetch_uses_public_media_endpoint(
            self, collector_with_public_gcsweb):
        collector = collector_with_public_gcsweb
        collector._public_gcsweb_available = False
        response = MagicMock()
        response.content = b'<testsuite />'

        with patch.object(collector._public_session, 'get',
                          return_value=response) as mock_get:
            content = collector._fetch_file(
                '/gcs/public-bucket/logs/job/123/artifacts/'
                'junit results.xml')

        assert content == b'<testsuite />'
        url = mock_get.call_args.args[0]
        assert url == (
            'https://storage.googleapis.com/public-bucket/logs/job/123/'
            'artifacts/junit%20results.xml')
        assert mock_get.call_args.kwargs['timeout'] == 30

    def test_private_paths_do_not_use_public_gcs_fallback(
            self, collector_with_public_gcsweb):
        collector = collector_with_public_gcsweb
        collector._public_gcsweb_available = False
        response = MagicMock()
        response.status_code = 200
        response.text = (
            '<a href="/gcs/private-bucket/logs/job/123/">123/</a>')

        with patch.object(collector.session, 'get',
                          return_value=response), \
                patch.object(collector, '_list_public_gcs_directory') \
                as direct:
            links = collector._list_directory(
                '/gcs/private-bucket/logs/job/')

        assert links == [
            ('/gcs/private-bucket/logs/job/123/', '123/'),
        ]
        direct.assert_not_called()


class TestFbcPrefixBreadth:
    """Tests for FBC postsubmit prefix matching breadth (issue #167).

    The postsubmit_job_prefixes entry uses 'fbc-' (not 'fbc-main-')
    so that version-specific FBC branches (fbc-4.21-, fbc-5.0-) are
    auto-discovered alongside fbc-main- jobs.

    Includes negative test cases per AGENTS.md rule 8.
    """

    FBC_PREFIX = (
        "branch-ci-openshift-windows-machine-config-operator-fbc-"
    )

    def test_fbc_main_jobs_match(self):
        """Existing fbc-main jobs still match the broader prefix."""
        jobs = [
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-main-aws-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-main-azure-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-main-gcp-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-main-vsphere-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-main-nutanix-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-main-vsphere-ipi-proxy-ovn-winc",
        ]
        for job in jobs:
            assert job.startswith(self.FBC_PREFIX), (
                f"fbc-main job should match broader prefix: {job}")

    def test_fbc_version_specific_branches_match(self):
        """Future version-specific FBC branches match the prefix."""
        jobs = [
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-4.21-aws-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-5.0-gcp-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-4.22-azure-ipi-ovn-winc",
        ]
        for job in jobs:
            assert job.startswith(self.FBC_PREFIX), (
                f"version-specific FBC branch should match: {job}")

    def test_non_fbc_postsubmit_does_not_match(self):
        """Negative: non-FBC postsubmit jobs must not match."""
        non_fbc_jobs = [
            "branch-ci-openshift-windows-machine-config-operator-"
            "master-aws-ipi-ovn-winc",
            "branch-ci-openshift-windows-machine-config-operator-"
            "release-4.21-aws-ipi-ovn-winc",
        ]
        for job in non_fbc_jobs:
            assert not job.startswith(self.FBC_PREFIX), (
                f"non-FBC job should NOT match: {job}")

    def test_non_wmco_fbc_does_not_match(self):
        """Negative: FBC jobs from other operators must not match."""
        other_fbc = (
            "branch-ci-openshift-other-operator-fbc-main-aws-winc"
        )
        assert not other_fbc.startswith(self.FBC_PREFIX), (
            f"non-WMCO FBC job should NOT match: {other_fbc}")

    def test_version_specific_fbc_metadata_extraction(
            self, collector_with_wmco_map):
        """FBC postsubmit from a version branch with v10-21 variant
        still resolves to OCP 4.21."""
        meta = collector_with_wmco_map._extract_metadata(
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-4.21-v10-21-aws-ipi-ovn-winc"
        )
        assert meta['version'] == '4.21'
        assert meta['platform'] == 'aws'

    def test_version_specific_fbc_no_variant_uses_default(
            self, collector_with_wmco_map):
        """FBC postsubmit from a version branch without v10-XX
        variant uses fbc_default_version."""
        meta = collector_with_wmco_map._extract_metadata(
            "branch-ci-openshift-windows-machine-config-operator-"
            "fbc-4.21-aws-ipi-ovn-winc"
        )
        # No v\d+-\d+ segment and no release-X.Y, so
        # fbc_default_version applies.
        assert meta['version'] == '5.1'
        assert meta['platform'] == 'aws'


class TestSessionRouting:
    """Tests for _get_session routing public vs private paths.

    Validates that public GCS paths use the unauthenticated session
    (no Authorization header) while private paths use the authenticated
    session (with Bearer token).  Covers issue #165 scenario 1.
    """

    def test_get_session_routes_public_to_unauthenticated(
            self, collector_with_public_gcsweb):
        """Public bucket paths return _public_session with no Auth header."""
        public_path = "/gcs/public-bucket/logs/some-job/123/"
        session = collector_with_public_gcsweb._get_session(public_path)
        assert session is collector_with_public_gcsweb._public_session
        assert "Authorization" not in session.headers

    def test_get_session_routes_private_to_authenticated(
            self, collector_with_public_gcsweb):
        """Private bucket paths return self.session (with Bearer token)."""
        private_path = "/gcs/private-bucket/logs/some-periodic-job/123/"
        session = collector_with_public_gcsweb._get_session(private_path)
        assert session is collector_with_public_gcsweb.session

    def test_public_session_never_has_auth_header(
            self, collector_with_public_gcsweb):
        """Token isolation: the public session must never carry an
        Authorization header regardless of what the private session has."""
        # Ensure private session has a token
        collector_with_public_gcsweb.session.headers['Authorization'] = \
            'Bearer test-token-123'
        public_session = collector_with_public_gcsweb._public_session
        assert "Authorization" not in public_session.headers


class TestTokenExpiryWarning:
    """Tests for _warn_token_expired and 401/403 handling.

    Validates that _warn_token_expired logs exactly once, that the
    _token_expired_warned flag prevents duplicate warnings, and that
    _list_directory / _fetch_file return gracefully on private 401/403.
    Covers issue #165 scenarios 3 and 5.
    """

    def test_warn_token_expired_logs_once(
            self, collector_with_public_gcsweb, caplog):
        """First call to _warn_token_expired logs; second call does not."""
        c = collector_with_public_gcsweb
        assert c._token_expired_warned is False

        with caplog.at_level(logging.ERROR, logger='src.collectors.gcsweb'):
            c._warn_token_expired(403, 'https://gcsweb-private/some-path')

        assert c._token_expired_warned is True
        first_count = len(caplog.records)
        assert first_count >= 1

        # Second call must not add any new log records
        c._warn_token_expired(403, 'https://gcsweb-private/another-path')
        assert len(caplog.records) == first_count

    def test_warn_token_expired_handles_401(
            self, collector_with_public_gcsweb, caplog):
        """_warn_token_expired works for HTTP 401 as well."""
        c = collector_with_public_gcsweb
        with caplog.at_level(logging.ERROR, logger='src.collectors.gcsweb'):
            c._warn_token_expired(401, 'https://gcsweb-private/path')

        assert c._token_expired_warned is True
        assert any('401' in msg for msg in caplog.messages)

    def test_list_directory_returns_empty_on_private_403(
            self, collector_with_public_gcsweb, caplog):
        """_list_directory returns [] on a 403 for a private path and
        calls _warn_token_expired."""
        c = collector_with_public_gcsweb
        mock_response = MagicMock()
        mock_response.status_code = 403

        private_path = "/gcs/private-bucket/logs/some-job/"
        with patch.object(c.session, 'get', return_value=mock_response):
            with caplog.at_level(logging.ERROR,
                                 logger='src.collectors.gcsweb'):
                result = c._list_directory(private_path)

        assert result == []
        assert c._token_expired_warned is True
        assert any('token' in msg.lower() for msg in caplog.messages)

    def test_list_directory_returns_empty_on_private_401(
            self, collector_with_public_gcsweb):
        """_list_directory returns [] on a 401 for a private path."""
        c = collector_with_public_gcsweb
        mock_response = MagicMock()
        mock_response.status_code = 401

        private_path = "/gcs/private-bucket/logs/some-job/"
        with patch.object(c.session, 'get', return_value=mock_response):
            result = c._list_directory(private_path)

        assert result == []
        assert c._token_expired_warned is True

    def test_fetch_file_returns_none_on_private_403(
            self, collector_with_public_gcsweb, caplog):
        """_fetch_file returns None on a 403 for a private path and
        calls _warn_token_expired."""
        c = collector_with_public_gcsweb
        mock_response = MagicMock()
        mock_response.status_code = 403

        private_path = "/gcs/private-bucket/logs/job/123/finished.json"
        with patch.object(c.session, 'get', return_value=mock_response):
            with caplog.at_level(logging.ERROR,
                                 logger='src.collectors.gcsweb'):
                result = c._fetch_file(private_path)

        assert result is None
        assert c._token_expired_warned is True

    def test_fetch_file_returns_none_on_private_401(
            self, collector_with_public_gcsweb):
        """_fetch_file returns None on a 401 for a private path."""
        c = collector_with_public_gcsweb
        mock_response = MagicMock()
        mock_response.status_code = 401

        private_path = "/gcs/private-bucket/logs/job/123/finished.json"
        with patch.object(c.session, 'get', return_value=mock_response):
            result = c._fetch_file(private_path)

        assert result is None
        assert c._token_expired_warned is True

    def test_public_403_does_not_trigger_token_warning(
            self, collector_with_public_gcsweb, caplog):
        """Negative: 403 on a public path must NOT trigger
        _warn_token_expired. Public paths don't use tokens, so a 403
        there has a different cause (AGENTS.md rule 8)."""
        c = collector_with_public_gcsweb
        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.raise_for_status.side_effect = Exception('403 Forbidden')

        public_path = "/gcs/public-bucket/logs/some-job/"
        with patch.object(c._public_session, 'get',
                          return_value=mock_response):
            with caplog.at_level(logging.WARNING,
                                 logger='src.collectors.gcsweb'):
                result = c._list_directory(public_path)

        assert result == []
        # Must NOT have triggered token expiry warning
        assert c._token_expired_warned is False
        assert not any('token' in msg.lower() and 'expired' in msg.lower()
                       for msg in caplog.messages)

    def test_public_fetch_file_403_does_not_trigger_token_warning(
            self, collector_with_public_gcsweb):
        """Negative: 403 on a public path via _fetch_file must NOT
        trigger _warn_token_expired."""
        c = collector_with_public_gcsweb
        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.raise_for_status.side_effect = Exception('403 Forbidden')

        public_path = "/gcs/public-bucket/logs/job/123/finished.json"
        with patch.object(c._public_session, 'get',
                          return_value=mock_response):
            result = c._fetch_file(public_path)

        assert result is None
        assert c._token_expired_warned is False


class TestPublicContinuity:
    """Tests for public collection continuing when private token expires.

    Validates that after a private 403, public gcsweb paths still
    succeed via the unauthenticated session.  Covers issue #165
    scenario 4.
    """

    def test_public_collection_continues_when_private_token_expired(
            self, collector_with_public_gcsweb):
        """After a 403 on a private path, requests to public paths
        still succeed via _public_session."""
        c = collector_with_public_gcsweb

        # Simulate a 403 on a private path
        mock_403 = MagicMock()
        mock_403.status_code = 403

        private_path = "/gcs/private-bucket/logs/private-job/"
        with patch.object(c.session, 'get', return_value=mock_403):
            private_result = c._list_directory(private_path)

        assert private_result == []
        assert c._token_expired_warned is True

        # Now verify public path still works via _public_session
        mock_200 = MagicMock()
        mock_200.status_code = 200
        mock_200.text = (
            '<html><body>'
            '<a href="/gcs/public-bucket/logs/fbc-job/123/">123/</a>'
            '</body></html>'
        )
        mock_200.raise_for_status = MagicMock()

        public_path = "/gcs/public-bucket/logs/fbc-job/"
        with patch.object(c._public_session, 'get',
                          return_value=mock_200):
            public_result = c._list_directory(public_path)

        # Public listing should have returned parsed links
        assert len(public_result) == 1
        assert public_result[0][1] == '123/'

    def test_fetch_file_public_succeeds_after_private_403(
            self, collector_with_public_gcsweb):
        """_fetch_file on a public path succeeds even after a private
        403 has set the token-expired flag."""
        c = collector_with_public_gcsweb

        # Trigger token expiry on private path
        mock_403 = MagicMock()
        mock_403.status_code = 403

        with patch.object(c.session, 'get', return_value=mock_403):
            c._fetch_file("/gcs/private-bucket/logs/job/1/finished.json")

        assert c._token_expired_warned is True

        # Public fetch still works
        mock_200 = MagicMock()
        mock_200.status_code = 200
        mock_200.headers = {'Content-Type': 'application/json'}
        mock_200.content = b'{"result": "SUCCESS"}'
        mock_200.raise_for_status = MagicMock()

        with patch.object(c._public_session, 'get',
                          return_value=mock_200):
            result = c._fetch_file(
                "/gcs/public-bucket/logs/fbc-job/1/finished.json")

        assert result == b'{"result": "SUCCESS"}'


class TestDisconnectedJobPatterns:
    """Tests for disconnected/proxy job variant pattern matching (issue #249).

    Validates that the wildcard pattern for release-5.0 winc jobs
    correctly matches disconnected and proxy variants, and that
    _extract_metadata returns the expected version and platform.

    Includes negative test cases per AGENTS.md rule 8.
    """

    DISCONNECTED_JOB = (
        'periodic-ci-openshift-openshift-tests-private-release-5.0-'
        'amd64-nightly-vsphere-ipi-disconnected-ovn-winc-zstream-f7'
    )

    PROXY_JOB = (
        'periodic-ci-openshift-openshift-tests-private-release-5.0-'
        'amd64-nightly-vsphere-ipi-proxy-ovn-winc-f7'
    )

    REHEARSE_JOB = (
        'rehearse-86851-periodic-ci-openshift-openshift-tests-private-'
        'release-5.0-amd64-nightly-vsphere-ipi-disconnected-ovn-'
        'winc-zstream-f7'
    )

    # Wildcard pattern for isolated unit testing of fnmatch and metadata
    # extraction; config.yaml uses exact names (see issue #277).
    # Config-driven validation lives in TestDisconnectedJobInConfig
    # (test_config_versions.py).
    PATTERN = (
        'periodic-ci-openshift-openshift-tests-private-'
        'release-5.0-*-winc-*'
    )

    def test_disconnected_job_matches_pattern(self):
        """Disconnected zstream job matches the release-5.0 wildcard."""
        assert fnmatch.fnmatch(self.DISCONNECTED_JOB, self.PATTERN)

    def test_proxy_job_matches_pattern(self):
        """Proxy job variant also matches the release-5.0 wildcard."""
        assert fnmatch.fnmatch(self.PROXY_JOB, self.PATTERN)

    def test_disconnected_job_metadata(self, collector):
        """Metadata extraction returns version 5.0 and platform vsphere."""
        meta = collector._extract_metadata(self.DISCONNECTED_JOB)
        assert meta['version'] == '5.0'
        assert meta['platform'] == 'vsphere'

    def test_proxy_job_metadata(self, collector):
        """Proxy variant also extracts version 5.0 and platform vsphere."""
        meta = collector._extract_metadata(self.PROXY_JOB)
        assert meta['version'] == '5.0'
        assert meta['platform'] == 'vsphere'

    def test_disconnected_job_type_is_periodic(self, collector):
        """Disconnected job should be classified as periodic."""
        assert collector._derive_job_type(self.DISCONNECTED_JOB) == 'periodic'

    def test_rehearse_disconnected_job_metadata(self, collector):
        """Rehearse variant of the disconnected job extracts version
        after prefix stripping."""
        meta = collector._extract_metadata(self.REHEARSE_JOB)
        assert meta['version'] == '5.0'
        assert meta['platform'] == 'vsphere'

    def test_rehearse_disconnected_job_type(self, collector):
        """Rehearse variant should be classified as rehearse."""
        assert collector._derive_job_type(self.REHEARSE_JOB) == 'rehearse'

    def test_non_winc_disconnected_does_not_match(self):
        """Negative: disconnected job without 'winc' must not match."""
        non_winc = (
            'periodic-ci-openshift-openshift-tests-private-release-5.0-'
            'amd64-nightly-vsphere-ipi-disconnected-ovn-network-f7'
        )
        assert not fnmatch.fnmatch(non_winc, self.PATTERN)

    def test_wrong_version_does_not_match(self):
        """Negative: disconnected job for a different version must not
        match the 5.0 pattern."""
        wrong_version = (
            'periodic-ci-openshift-openshift-tests-private-release-4.18-'
            'amd64-nightly-vsphere-ipi-disconnected-ovn-winc-zstream-f7'
        )
        assert not fnmatch.fnmatch(wrong_version, self.PATTERN)


class TestJobVersion:
    """Tests for GCSWebCollector.job_version."""

    def test_release_job_returns_release_version(self, collector):
        """release-X.Y in the job name is the OCP version."""
        job = ('periodic-ci-openshift-openshift-tests-private-release-4.21-'
               'amd64-nightly-aws-ipi-ovn-winc-f14')
        assert collector.job_version(job) == '4.21'

    def test_fbc_wmco_version_maps_to_ocp(self, collector_with_wmco_map):
        """FBC jobs encode the WMCO version; wmco_version_map maps it
        to the OCP version."""
        job = ('branch-ci-openshift-windows-machine-config-operator-fbc-'
               'main-v10-22-aws-ipi-ovn-winc')
        assert collector_with_wmco_map.job_version(job) == '4.22'

    def test_fbc_branch_job_uses_default_version(self, collector_with_wmco_map):
        """FBC jobs without a version variant use fbc_default_version."""
        job = ('branch-ci-openshift-windows-machine-config-operator-fbc-'
               'main-aws-ipi-ovn-winc')
        assert collector_with_wmco_map.job_version(job) == '5.1'

    def test_unknown_when_no_version_in_name(self, collector):
        """No version token means 'unknown', never a wrong guess."""
        assert collector.job_version('some-other-job') == 'unknown'


class TestLastResolvedJobs:
    """collect_all must report what pattern resolution produced."""

    def test_records_resolved_jobs(self, collector):
        """Resolved job names are exposed for the caller to inspect."""
        assert collector.last_resolved_jobs is None

        with patch.object(collector, '_resolve_patterns',
                          return_value=['job-a', 'job-b']):
            collector.collect_all(
                start_date=datetime.now() - timedelta(days=1),
                end_date=datetime.now(),
                job_patterns=['job-*'],
            )

        assert collector.last_resolved_jobs == ['job-a', 'job-b']

    def test_records_empty_resolution(self, collector):
        """An empty resolution is recorded as an empty list, not None,
        so the caller can tell 'nothing resolved' from 'never ran'."""
        with patch.object(collector, '_resolve_patterns', return_value=[]):
            collector.collect_all(
                start_date=datetime.now() - timedelta(days=1),
                end_date=datetime.now(),
                job_patterns=['job-*'],
            )

        assert collector.last_resolved_jobs == []

class TestFbcDefaultVersionMatchesConfig:
    """Config-loading integration test for fbc_default_version.

    Ensures fbc_default_version in config.yaml matches expectations
    and that GcswebCollector uses it correctly (AGENTS.md rule 11).
    """

    @pytest.fixture
    def config(self):
        """Load the dashboard config.yaml."""
        config_path = os.path.join(os.path.dirname(__file__), 'config.yaml')
        with open(config_path) as f:
            return yaml.safe_load(f)

    def test_fbc_default_version_matches_config(self, config):
        """Ensure fbc_default_version in config.yaml matches
        expectations (AGENTS.md rule #11)."""
        fbc_default = config['collector']['gcsweb']['fbc_default_version']
        assert fbc_default == '5.1'

    def test_collector_with_production_config_resolves_fbc_version(
            self, config):
        """GcswebCollector initialized with the production gcsweb
        config resolves the correct version for an unsuffixed FBC
        postsubmit job name."""
        gcsweb_config = config['collector']['gcsweb']
        gcsweb_config['branch_version_map'] = (
            config['tracking']['branch_version_map']
        )
        collector = GCSWebCollector(gcsweb_config)

        meta = collector._extract_metadata(
            'branch-ci-openshift-windows-machine-config-operator-'
            'fbc-main-aws-winc'
        )
        expected = config['collector']['gcsweb']['fbc_default_version']
        assert meta['version'] == expected


class TestFetchFileMissingOk:
    """missing_ok suppresses confirmed-missing errors only.

    A confirmed missing file (404 or the gcsweb HTML viewer page) must
    not be recorded as a read failure; transient failures still are.
    """

    @staticmethod
    def _response(status, content_type=None):
        response = MagicMock()
        response.status_code = status
        response.headers = {'Content-Type': content_type or ''}
        if status == 200:
            response.raise_for_status.return_value = None
        else:
            response.raise_for_status.side_effect = requests.HTTPError(
                response=response)
        return response

    def test_404_suppressed_with_missing_ok(self, collector):
        errors = []
        with patch.object(collector.session, 'get',
                          return_value=self._response(404)):
            result = collector._fetch_file(
                '/gcs/test/logs/j/1/x.json', errors=errors, missing_ok=True)

        assert result is None
        assert errors == []

    def test_404_recorded_without_missing_ok(self, collector):
        """Negative: without the flag the 404 is still an error."""
        errors = []
        with patch.object(collector.session, 'get',
                          return_value=self._response(404)):
            result = collector._fetch_file(
                '/gcs/test/logs/j/1/x.json', errors=errors)

        assert result is None
        assert errors == ['file fetch failed: /gcs/test/logs/j/1/x.json']

    def test_html_viewer_suppressed_with_missing_ok(self, collector):
        response = self._response(200, 'text/html')
        response.text = '<html></html>'
        errors = []
        with patch.object(collector.session, 'get', return_value=response):
            result = collector._fetch_file(
                '/gcs/test/logs/j/1/x.json', errors=errors, missing_ok=True)

        assert result is None
        assert errors == []

    def test_503_still_recorded_with_missing_ok(self, collector):
        """Negative: transient server errors stay recorded."""
        errors = []
        with patch.object(collector.session, 'get',
                          return_value=self._response(503)):
            result = collector._fetch_file(
                '/gcs/test/logs/j/1/x.json', errors=errors, missing_ok=True)

        assert result is None
        assert errors == ['file fetch failed: /gcs/test/logs/j/1/x.json']


class TestPrivateSourceDisabled:
    """private_source_enabled: false must gate every private path.

    Wildcard resolution and private PR-log sources used to reach the
    private bucket even when the flag disabled the private source.
    """

    @pytest.fixture
    def public_only_collector(self):
        return GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'private_source_enabled': False,
        })

    def test_wildcard_resolution_skips_private_bucket(
            self, public_only_collector):
        """No private logs/ listing happens when the source is disabled."""
        with patch.object(public_only_collector, '_list_directory') as mock_list:
            result = public_only_collector._resolve_patterns(['job-*'])

        assert result == []
        mock_list.assert_not_called()

    def test_pr_logs_bucket_returns_none_for_private(
            self, public_only_collector):
        assert public_only_collector._pr_logs_bucket(public=False) is None

    def test_private_pr_listing_is_skipped(self, public_only_collector):
        """A non-public pr_log source lists nothing when disabled."""
        with patch.object(public_only_collector, '_list_directory') as mock_list:
            prs = public_only_collector._list_recent_prs('repo', max_prs=5)

        assert prs == []
        mock_list.assert_not_called()

    def test_public_paths_still_work(self, public_only_collector):
        """Negative: public discovery is unaffected by the flag."""
        links = [('/gcs/public-bucket/pr-logs/pull/repo/100/', '100/')]
        collector = GCSWebCollector({
            'url': 'https://example.com',
            'bucket': 'test',
            'private_source_enabled': False,
            'postsubmit_gcsweb': {
                'url': 'https://public.example.com',
                'bucket': 'public-bucket',
            },
        })
        with patch.object(collector, '_list_directory',
                          return_value=links) as mock_list:
            prs = collector._list_recent_prs('repo', max_prs=5, public=True)

        assert prs == ['100']
        assert mock_list.call_args[0][0].startswith(
            '/gcs/public-bucket/pr-logs/')


class TestEmptyJunitSnapshot:
    """An empty JUnit body is incomplete data, not a zero-test build."""

    def test_empty_junit_body_marks_snapshot_incomplete(self, collector):
        links = [('/gcs/test/logs/job/1/artifacts/step/junit/e2e.xml',
                  'e2e.xml')]
        with patch.object(collector, '_list_directory',
                          return_value=links), \
                patch.object(collector, '_fetch_file', return_value=b''):
            junit_files, complete = collector._fetch_junit_xml_files(
                '/gcs/test/logs/job/1')

        assert junit_files == []
        assert complete is False

    def test_valid_empty_testsuite_stays_complete(self, collector):
        """Negative: a valid <testsuite/> document with no testcases
        remains a complete snapshot."""
        links = [('/gcs/test/logs/job/1/artifacts/step/junit/e2e.xml',
                  'e2e.xml')]
        content = b'<testsuite tests="0" failures="0"></testsuite>'
        with patch.object(collector, '_list_directory',
                          return_value=links), \
                patch.object(collector, '_fetch_file', return_value=content):
            junit_files, complete = collector._fetch_junit_xml_files(
                '/gcs/test/logs/job/1')

        assert complete is True
        assert len(junit_files) == 1

    def test_empty_junit_body_blocks_replacement(self, collector):
        """_process_run_single_pass returns None for an empty body so
        stored rows are not replaced by a zero-test snapshot."""
        run = {
            'job_name': 'branch-ci-repo-main-ote-aws',
            'build_id': '123',
            'path': '/gcs/test/logs/job/123',
            'timestamp': None,
        }
        finished = {
            'timestamp': 1720500000,
            'result': 'SUCCESS',
            'duration': 100,
        }
        links = [('/gcs/test/logs/job/123/artifacts/step/junit/e2e.xml',
                  'e2e.xml')]

        with patch.object(collector, '_fetch_finished_json',
                          return_value=finished), \
                patch.object(collector, '_fetch_operator_version_from_csv',
                             return_value=None), \
                patch.object(collector, '_list_directory',
                             return_value=links), \
                patch.object(collector, '_fetch_file', return_value=b''):
            result = collector._process_run_single_pass(run)

        assert result is None


class TestErrorStatusConsumers:
    """ERROR-status rows must remain visible to every failure consumer."""

    @staticmethod
    def _error_result(test_name='OCP-91035', build_id='1',
                      platform='aws', error_message='boom'):
        return CollectorTestResult(
            test_name=test_name,
            test_description='test',
            status=TestStatus.ERROR,
            timestamp=datetime.now(),
            duration_seconds=1,
            error_message=error_message,
            job_name='branch-ci-repo-main-ote-aws',
            build_id=build_id,
            version='5.1',
            platform=platform,
        )

    def test_pass_rate_diagnostics_include_error_rows(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_test_results([self._error_result()])

        rows = database.get_test_pass_rates(
            datetime.now() - timedelta(days=1),
            datetime.now() + timedelta(days=1))

        assert len(rows) == 1
        row = rows[0]
        assert row['test_name'] == 'OCP-91035'
        assert row['failed_platforms'] == 'aws'
        assert row['sample_error'] == 'boom'
        assert row['sample_error_platform'] == 'aws'
        database.close()

    def test_cross_platform_history_includes_error_rows(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_test_results([
            self._error_result(platform='aws'),
            self._error_result(build_id='2', platform='gcp',
                               error_message='gcp boom'),
        ])

        platforms = database.get_affected_platforms('OCP-91035', '5.1')
        assert platforms == ['aws', 'gcp']

        failures = database.get_recent_failures_by_platform(
            'OCP-91035', '5.1')
        by_platform = {f['platform']: f['error_message'] for f in failures}
        assert by_platform == {'aws': 'boom', 'gcp': 'gcp boom'}
        database.close()

    def test_classification_and_jira_save_on_error_rows(self, tmp_path):
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        database.insert_test_results([self._error_result()])

        saved = database.save_manual_classification(
            'OCP-91035', '5.1', classification='product_bug',
            classified_by='reviewer')
        assert saved == 1
        database.save_jira_issue(
            'OCP-91035', '5.1', jira_issue_key='WINC-1234')

        row = database.execute_query(
            'SELECT manual_classification, jira_issue_key '
            'FROM test_results WHERE test_name = ?',
            ('OCP-91035',))[0]
        assert row == {
            'manual_classification': 'product_bug',
            'jira_issue_key': 'WINC-1234',
        }
        database.close()

    def test_platform_filtered_samples_stay_on_platform(self, tmp_path):
        """A platform-filtered query cannot carry sample fields from a
        different platform."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        aws_failure = CollectorTestResult(
            test_name='OCP-91035', test_description='test',
            status=TestStatus.FAILED,
            timestamp=datetime.now() - timedelta(hours=2),
            duration_seconds=1, error_message='aws boom',
            job_name='job-a', build_id='1', version='5.1', platform='aws')
        gcp_error = CollectorTestResult(
            test_name='OCP-91035', test_description='test',
            status=TestStatus.ERROR,
            timestamp=datetime.now() - timedelta(hours=1),
            duration_seconds=1, error_message='gcp boom',
            job_name='job-b', build_id='2', version='5.1', platform='gcp')
        database.insert_test_results([aws_failure, gcp_error])

        rows = database.get_test_pass_rates(
            datetime.now() - timedelta(days=1),
            datetime.now() + timedelta(days=1),
            platform='aws')

        assert len(rows) == 1
        assert rows[0]['sample_error'] == 'aws boom'
        assert rows[0]['sample_error_platform'] == 'aws'
        assert rows[0]['failed_platforms'] == 'aws'
        database.close()

    def test_unfiltered_samples_stay_cross_platform(self, tmp_path):
        """Negative: without a platform filter, samples keep
        cross-platform selection (newest eligible row overall)."""
        database = DashboardDatabase(str(tmp_path / 'dashboard.db'))
        aws_failure = CollectorTestResult(
            test_name='OCP-91035', test_description='test',
            status=TestStatus.FAILED,
            timestamp=datetime.now() - timedelta(hours=2),
            duration_seconds=1, error_message='aws boom',
            job_name='job-a', build_id='1', version='5.1', platform='aws')
        gcp_error = CollectorTestResult(
            test_name='OCP-91035', test_description='test',
            status=TestStatus.ERROR,
            timestamp=datetime.now() - timedelta(hours=1),
            duration_seconds=1, error_message='gcp boom',
            job_name='job-b', build_id='2', version='5.1', platform='gcp')
        database.insert_test_results([aws_failure, gcp_error])

        rows = database.get_test_pass_rates(
            datetime.now() - timedelta(days=1),
            datetime.now() + timedelta(days=1))

        assert len(rows) == 1
        assert rows[0]['sample_error'] == 'gcp boom'
        assert rows[0]['sample_error_platform'] == 'gcp'
        database.close()


class TestResolvePatternsExactNames:
    """Tests for _resolve_patterns with exact (non-wildcard) names.

    Validates that exact job names pass through without listing the
    logs/ directory (issue #277). Wildcard resolution requires an HTTP
    request to /gcs/<bucket>/logs/ which returns 502 on the private
    bucket, blocking all collection. Exact names bypass this entirely.

    Includes negative test cases per AGENTS.md rule 8.
    """

    def test_exact_names_skip_listing(self, collector):
        """Exact job names must be returned without any HTTP request."""
        exact_names = [
            'periodic-ci-openshift-openshift-tests-private-'
            'release-4.22-amd64-nightly-aws-ipi-ovn-winc-f7',
            'periodic-ci-openshift-openshift-tests-private-'
            'release-4.22-amd64-nightly-gcp-ipi-ovn-winc-f7',
        ]
        with patch.object(collector, '_list_directory') as mock_list:
            result = collector._resolve_patterns(exact_names)

        assert result == exact_names
        mock_list.assert_not_called()

    def test_exact_names_preserves_order(self, collector):
        """Exact names are returned in the same order they were given."""
        names = ['job-c', 'job-a', 'job-b']
        with patch.object(collector, '_list_directory') as mock_list:
            result = collector._resolve_patterns(names)

        assert result == names
        mock_list.assert_not_called()

    def test_empty_list_returns_empty(self, collector):
        """Empty input returns empty output without listing."""
        with patch.object(collector, '_list_directory') as mock_list:
            result = collector._resolve_patterns([])

        assert result == []
        mock_list.assert_not_called()

    def test_mixed_exact_and_wildcard_only_lists_for_wildcards(
            self, collector):
        """Only wildcard patterns trigger a logs/ listing; exact names
        are passed through."""
        exact = 'periodic-ci-release-4.22-aws-ipi-ovn-winc-f7'
        wildcard = 'periodic-ci-release-4.23-*-winc-*'

        mock_links = [
            ('/gcs/test/logs/periodic-ci-release-4.23-gcp-winc-f7/',
             'periodic-ci-release-4.23-gcp-winc-f7/'),
        ]

        with patch.object(collector, '_list_directory',
                          return_value=mock_links) as mock_list:
            result = collector._resolve_patterns([exact, wildcard])

        # _list_directory called once for the primary bucket listing
        mock_list.assert_called_once_with('/gcs/test/logs/')
        assert exact in result
        assert 'periodic-ci-release-4.23-gcp-winc-f7' in result

    def test_wildcards_trigger_listing(self, collector):
        """Negative: patterns with wildcards must trigger listing."""
        mock_links = [
            ('/gcs/test/logs/periodic-ci-aws-winc-f7/',
             'periodic-ci-aws-winc-f7/'),
        ]

        with patch.object(collector, '_list_directory',
                          return_value=mock_links) as mock_list:
            result = collector._resolve_patterns(
                ['periodic-ci-*-winc-*'])

        mock_list.assert_called_once()
        assert 'periodic-ci-aws-winc-f7' in result

    def test_question_mark_is_wildcard(self, collector):
        """Negative: '?' is also a wildcard and must trigger listing."""
        mock_links = [
            ('/gcs/test/logs/periodic-ci-f7/',
             'periodic-ci-f7/'),
        ]

        with patch.object(collector, '_list_directory',
                          return_value=mock_links) as mock_list:
            result = collector._resolve_patterns(['periodic-ci-f?'])

        mock_list.assert_called_once()
        assert 'periodic-ci-f7' in result


class TestPublicPrLogSources:
    """Tests for pr_log_sources entries with public: true.

    OTE presubmits and their rehearsals run on the public Prow, so their
    PR logs live in the public bucket. Public sources must list that bucket
    and register the discovered jobs as public so artifact fetches follow.
    Private sources must be unaffected.
    """

    def test_list_recent_prs_public_uses_public_bucket(self, collector_with_public_gcsweb):
        links = [('/gcs/public-bucket/pr-logs/pull/repo/100/', '100/')]
        with patch.object(collector_with_public_gcsweb, '_list_directory',
                          return_value=links) as mock_list:
            prs = collector_with_public_gcsweb._list_recent_prs(
                'repo', max_prs=5, public=True)

        assert prs == ['100']
        assert mock_list.call_args[0][0].startswith(
            '/gcs/public-bucket/pr-logs/pull/repo/')

    def test_list_recent_prs_private_uses_private_bucket(self, collector_with_public_gcsweb):
        """Negative: private sources keep using the private bucket."""
        links = [('/gcs/private-bucket/pr-logs/pull/repo/100/', '100/')]
        with patch.object(collector_with_public_gcsweb, '_list_directory',
                          return_value=links) as mock_list:
            prs = collector_with_public_gcsweb._list_recent_prs('repo', max_prs=5)

        assert prs == ['100']
        assert mock_list.call_args[0][0].startswith(
            '/gcs/private-bucket/pr-logs/')

    def test_list_recent_prs_public_without_public_instance(self, collector):
        """Negative: a public source is skipped when no public gcsweb is configured."""
        with patch.object(collector, '_list_directory') as mock_list:
            prs = collector._list_recent_prs('repo', max_prs=5, public=True)

        assert prs == []
        mock_list.assert_not_called()

    def test_list_pr_jobs_public_builds_public_paths(self, collector_with_public_gcsweb):
        ote_job = ('pull-ci-openshift-windows-machine-config-operator'
                   '-master-ote-aws-e2e-ote')
        images_job = ('pull-ci-openshift-windows-machine-config-operator'
                      '-master-images')
        job_links = [
            (f'/gcs/public-bucket/pr-logs/pull/repo/100/{ote_job}/',
             f'{ote_job}/'),
            (f'/gcs/public-bucket/pr-logs/pull/repo/100/{images_job}/',
             f'{images_job}/'),
        ]
        build_links = [
            (f'/gcs/public-bucket/pr-logs/pull/repo/100/{ote_job}/123/',
             '123/'),
        ]

        def mock_list(path):
            if path.endswith('/100/'):
                return job_links
            if ote_job in path:
                return build_links
            return []

        with patch.object(collector_with_public_gcsweb, '_list_directory',
                          side_effect=mock_list):
            results = collector_with_public_gcsweb._list_pr_jobs(
                'repo', '100', '*-ote-*', public=True)

        # Negative: the images job does not match the pattern.
        assert [r['job_name'] for r in results] == [ote_job]
        assert results[0]['path'].startswith(
            f'/gcs/public-bucket/pr-logs/pull/repo/100/{ote_job}/')

    def test_list_pr_jobs_private_paths_unchanged(self, collector_with_public_gcsweb):
        """Negative: private listing does not gain the public bucket."""
        job_links = [
            ('/gcs/private-bucket/pr-logs/pull/repo/100/some-winc-job/',
             'some-winc-job/'),
        ]
        build_links = [
            ('/gcs/private-bucket/pr-logs/pull/repo/100/some-winc-job/7/',
             '7/'),
        ]

        def mock_list(path):
            if path.endswith('/100/'):
                return job_links
            return build_links

        with patch.object(collector_with_public_gcsweb, '_list_directory',
                          side_effect=mock_list):
            results = collector_with_public_gcsweb._list_pr_jobs(
                'repo', '100', '*winc*')

        assert results[0]['path'].startswith('/gcs/private-bucket/')

    def test_collect_pr_sources_registers_public_jobs(self, collector_with_public_gcsweb):
        ote_job = ('pull-ci-openshift-windows-machine-config-operator'
                   '-master-ote-aws-e2e-ote')
        public_run = {
            'job_name': ote_job,
            'build_id': '123',
            'path': (f'/gcs/public-bucket/pr-logs/pull/repo/100/'
                     f'{ote_job}/123'),
            'timestamp': None,
        }
        private_run = {
            'job_name': 'some-winc-job',
            'build_id': '7',
            'path': ('/gcs/private-bucket/pr-logs/pull/repo/200/'
                     'some-winc-job/7'),
            'timestamp': None,
        }

        with patch.object(
                collector_with_public_gcsweb, '_list_recent_prs',
                side_effect=lambda repo, max_prs=30, public=False:
                    ['100'] if public else ['200']) as mock_prs, \
            patch.object(
                collector_with_public_gcsweb, '_list_pr_jobs',
                side_effect=lambda repo, pr, pattern, public=False:
                    [public_run] if public else [private_run]), \
            patch.object(
                collector_with_public_gcsweb, '_process_run_single_pass',
                return_value=None):
            collector_with_public_gcsweb._collect_pr_sources(
                [
                    {'repo': 'repo', 'job_pattern': '*-ote-*',
                     'max_prs': 5, 'public': True},
                    {'repo': 'repo', 'job_pattern': '*winc*', 'max_prs': 5},
                ],
                datetime.now() - timedelta(days=1),
                datetime.now(),
                skip_builds=set(),
            )

        assert ote_job in collector_with_public_gcsweb._public_jobs
        # Negative: private runs are not registered as public jobs.
        assert 'some-winc-job' not in collector_with_public_gcsweb._public_jobs
        # The public source scanned in public mode, the private one did not.
        assert [c.kwargs.get('public')
                for c in mock_prs.call_args_list] == [True, False]
