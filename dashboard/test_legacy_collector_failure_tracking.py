"""Failed test fetches must flag their builds so the save skips them.

The legacy collectors (prow_gcs, prow_mcp, reportportal) log a failed
test fetch and keep going. Without a flag on the build, the collector
returns it with no test results and the save path replaces stored rows
with an empty snapshot, erasing data collected earlier.
"""

from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

from src.collectors.base import JobRun, TestStatus
from src.collectors.prow_gcs import ProwGCSCollector
from src.collectors.prow_mcp import ProwMCPCollector
from src.collectors.reportportal import ReportPortalCollector


def _job_run(job_name='job-a', build_id='123'):
    return JobRun(
        job_name=job_name, build_id=build_id,
        status=TestStatus.PASSED, timestamp=datetime.now(),
        duration_seconds=1, version='5.1', platform='aws',
        total_tests=0, passed_tests=0, failed_tests=0, skipped_tests=0,
    )


def _response(status=200, html='', content=b''):
    response = MagicMock()
    response.status_code = status
    response.text = html
    response.content = content
    if status == 200:
        response.raise_for_status.return_value = None
    return response


class TestProwGcsFailedFetchTracking:

    def test_outer_fetch_failure_flags_build(self):
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        with patch.object(collector, 'collect_job_runs',
                          return_value=[_job_run()]), \
                patch.object(collector, '_fetch_test_results_for_job',
                             side_effect=Exception('boom')):
            results = collector.collect_test_results(
                datetime.now() - timedelta(days=1), datetime.now(),
                job_patterns=['job-a'])

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch

    def test_inner_fetch_failure_flags_build(self):
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        run = _job_run()
        with patch.object(collector, '_find_junit_files',
                          side_effect=Exception('boom')):
            results = collector._fetch_test_results_for_job(run, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch


class TestProwGcsArtifactFailureTracking:
    """Listing and JUnit fetch/parse failures flag the build, even when
    other files for the build succeed."""

    def test_non_200_listing_flags_build(self):
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        run = _job_run()
        with patch.object(collector.session, 'get',
                          return_value=_response(503)):
            results = collector._fetch_test_results_for_job(run, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch

    def test_non_200_junit_fetch_flags_build(self):
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        run = _job_run()
        listing = _response(html='<a href="junit.xml">junit.xml</a>')
        with patch.object(collector.session, 'get',
                          side_effect=[listing, _response(404)]):
            results = collector._fetch_test_results_for_job(run, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch

    def test_invalid_junit_flags_build(self):
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        run = _job_run()
        listing = _response(html='<a href="junit.xml">junit.xml</a>')
        bad_xml = _response(content=b'not-xml')
        with patch.object(collector.session, 'get',
                          side_effect=[listing, bad_xml]):
            results = collector._fetch_test_results_for_job(run, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch

    def test_successful_listing_without_junit_files_does_not_flag(self):
        """Negative: an empty but successful listing is a valid
        zero-test snapshot, not a failure."""
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        run = _job_run()
        with patch.object(collector.session, 'get',
                          return_value=_response(html='<html></html>')):
            results = collector._fetch_test_results_for_job(run, None)

        assert results == []
        assert collector.builds_with_failed_test_fetch == set()


class TestProwMcpFailedFetchTracking:

    def test_fetch_failure_flags_build(self):
        collector = ProwMCPCollector({'job_names': ['job-a']})

        def fake_call(tool, args):
            if tool == 'get_latest_job_run':
                return {'build_id': '123'}
            raise Exception('boom')

        with patch.object(collector, '_call_mcp_tool',
                          side_effect=fake_call):
            results = collector._fetch_test_results_for_job(
                'job-a', None, None, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch


class TestProwMcpTransportFailureTracking:
    """Transport failures and error bodies are distinguishable from
    successful responses with no failing tests."""

    @staticmethod
    def _collector():
        return ProwMCPCollector({'job_names': ['job-a']})

    @staticmethod
    def _fake_post(failures_json=None, failures_exc=None):
        def post(url, json=None, timeout=None):
            if 'get_test_failures_from_artifacts' in url:
                if failures_exc is not None:
                    raise failures_exc
                response = MagicMock()
                response.raise_for_status.return_value = None
                response.json.return_value = failures_json
                return response
            response = MagicMock()
            response.raise_for_status.return_value = None
            response.json.return_value = {'build_id': '123'}
            return response

        return post

    def test_transport_failure_via_real_call_flags_build(self):
        """Runs the real _call_mcp_tool against a failing request."""
        collector = self._collector()
        with patch.object(collector.session, 'post',
                          side_effect=self._fake_post(
                              failures_exc=ConnectionError('boom'))):
            results = collector._fetch_test_results_for_job(
                'job-a', None, None, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch

    def test_error_body_flags_build(self):
        collector = self._collector()
        with patch.object(collector.session, 'post',
                          side_effect=self._fake_post(
                              failures_json={'error': 'tool failed'})):
            results = collector._fetch_test_results_for_job(
                'job-a', None, None, None)

        assert results == []
        assert ('job-a', '123') in collector.builds_with_failed_test_fetch

    def test_successful_empty_snapshot_does_not_flag(self):
        """Negative: a successful response with no failing tests is a
        valid empty snapshot and still replaces stored rows."""
        collector = self._collector()
        with patch.object(collector.session, 'post',
                          side_effect=self._fake_post(
                              failures_json={'tests': []})):
            results = collector._fetch_test_results_for_job(
                'job-a', None, None, None)

        assert results == []
        assert collector.builds_with_failed_test_fetch == set()


class TestReportPortalFailedFetchTracking:

    def test_fetch_failure_flags_launch(self):
        collector = ReportPortalCollector({
            'url': 'https://reportportal.example.com',
            'project': 'prow',
            'api_token': 'test-token',
        })
        launch = {'id': 555, 'name': 'job-a'}

        with patch.object(collector.session, 'get',
                          side_effect=Exception('boom')):
            results = collector._fetch_test_items(launch)

        assert results == []
        assert ('job-a', '555') in collector.builds_with_failed_test_fetch


class TestFailedFetchFlagIsolation:
    """Successful fetches must not populate the flag set."""

    def test_successful_fetch_leaves_flag_empty(self):
        collector = ProwGCSCollector({'job_names': ['job-a'], 'max_workers': 1})
        run = _job_run()
        with patch.object(collector, '_find_junit_files',
                          return_value=[]):
            collector._fetch_test_results_for_job(run, None)

        assert collector.builds_with_failed_test_fetch == set()
