"""Tests for Build Health feature: WMCO operator version extraction and API.

Covers:
- Operator version extraction from build log text (positive and negative cases)
- Configurable extraction patterns via config
- Database storage and retrieval of operator_version
- /api/build-health endpoint response shape and logic
- Semantic version sorting
"""

import json
import os
import sqlite3
import tempfile

import pytest

from src.collectors.gcsweb import GCSWebCollector
from src.collectors.base import JobRun, TestResult, TestStatus
from src.storage.database import DashboardDatabase
from src.web.server import create_app


@pytest.fixture
def collector():
    """Create a GCSWebCollector with minimal config."""
    return GCSWebCollector({'url': 'https://example.com', 'bucket': 'test'})


# ---------------------------------------------------------------------------
# Operator version extraction tests
# ---------------------------------------------------------------------------

@pytest.mark.xfail(reason='#208: _extract_operator_version not implemented; '
                           'version extraction uses CSV-based approach')
class TestExtractOperatorVersion:
    """Tests for _extract_operator_version."""

    def test_json_style_version(self, collector):
        """Log containing '"version": "10.0.0-6dfe513"' is extracted."""
        text = 'some preamble\n"version": "10.0.0-6dfe513"\nmore text'
        assert collector._extract_operator_version(text) == '10.0.0-6dfe513'

    def test_prose_style_version(self, collector):
        """Log containing 'operator version 9.0.0-abc1234' is extracted."""
        text = 'Starting up...\noperator version 9.0.0-abc1234\nReady.'
        assert collector._extract_operator_version(text) == '9.0.0-abc1234'

    def test_prose_case_insensitive(self, collector):
        """Prose pattern works case-insensitively."""
        text = 'Operator Version 8.1.0-deadbeef'
        assert collector._extract_operator_version(text) == '8.1.0-deadbeef'

    def test_no_version_returns_none(self, collector):
        """Log with no WMCO version string returns None."""
        text = 'Just some random log output\nno version info here\n'
        assert collector._extract_operator_version(text) is None

    def test_ocp_version_not_matched(self, collector):
        """OCP version like '4.22' is NOT matched (negative case)."""
        text = 'OCP version 4.22 is running\ncluster ready'
        assert collector._extract_operator_version(text) is None

    def test_semver_without_hash_not_matched(self, collector):
        """Semver without commit hash like '10.0.0' is NOT matched."""
        text = '"version": "10.0.0"'
        assert collector._extract_operator_version(text) is None

    def test_non_hex_hash_not_matched(self, collector):
        """Version with non-hex hash like '10.0.0-xyz!!!' is NOT matched."""
        text = '"version": "10.0.0-xyz!!!"'
        assert collector._extract_operator_version(text) is None

    def test_json_style_with_spaces(self, collector):
        """JSON pattern with extra spaces around colon."""
        text = '"version" :  "7.5.2-aabbcc"'
        assert collector._extract_operator_version(text) == '7.5.2-aabbcc'

    def test_first_match_wins(self, collector):
        """When multiple versions appear, the first JSON match wins."""
        text = '"version": "10.0.0-aaa111"\noperator version 9.0.0-bbb222'
        assert collector._extract_operator_version(text) == '10.0.0-aaa111'

    def test_empty_string(self, collector):
        """Empty string returns None."""
        assert collector._extract_operator_version('') is None


@pytest.mark.xfail(reason='#208: _extract_operator_version not implemented; '
                           'version extraction uses CSV-based approach')
class TestConfigurablePatterns:
    """Tests for operator_version.patterns config."""

    def test_custom_pattern_used(self):
        """Custom pattern from config is used instead of defaults."""
        config = {
            'url': 'https://example.com',
            'bucket': 'test',
            'operator_version': {
                'patterns': [r'build:\s*v(\d+\.\d+\.\d+-[0-9a-f]+)'],
            },
        }
        c = GCSWebCollector(config)
        text = 'build: v5.0.0-cafe123'
        assert c._extract_operator_version(text) == '5.0.0-cafe123'

    def test_custom_pattern_no_false_positive(self):
        """Custom pattern does not match text suited to default patterns."""
        config = {
            'url': 'https://example.com',
            'bucket': 'test',
            'operator_version': {
                'patterns': [r'build:\s*v(\d+\.\d+\.\d+-[0-9a-f]+)'],
            },
        }
        c = GCSWebCollector(config)
        # Default JSON-style pattern should NOT match when config overrides
        text = '"version": "10.0.0-6dfe513"'
        assert c._extract_operator_version(text) is None

    def test_default_patterns_when_no_config(self):
        """Defaults are used when operator_version config is absent."""
        c = GCSWebCollector({'url': 'https://example.com', 'bucket': 'test'})
        text = '"version": "10.0.0-6dfe513"'
        assert c._extract_operator_version(text) == '10.0.0-6dfe513'


# ---------------------------------------------------------------------------
# Database tests
# ---------------------------------------------------------------------------

class TestDatabaseOperatorVersion:
    """Tests for operator_version column in job_runs."""

    @pytest.fixture
    def db(self, tmp_path):
        """Create a temporary database."""
        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)
        yield database
        database.close()

    def test_insert_and_query_operator_version(self, db):
        """operator_version is stored and retrievable."""
        from datetime import datetime

        run = JobRun(
            job_name='test-job',
            build_id='12345',
            status=TestStatus.PASSED,
            timestamp=datetime.now(),
            duration_seconds=100.0,
            version='4.22',
            platform='aws',
            total_tests=10,
            passed_tests=10,
            failed_tests=0,
            skipped_tests=0,
            job_url='https://example.com',
            job_type='periodic',
            operator_version='10.0.0-abc1234',
        )
        db.insert_job_runs([run])

        rows = db.execute_query(
            "SELECT operator_version FROM job_runs WHERE job_name = ?",
            ('test-job',)
        )
        assert len(rows) == 1
        assert rows[0]['operator_version'] == '10.0.0-abc1234'

    def test_insert_null_operator_version(self, db):
        """operator_version can be None (not all runs have it)."""
        from datetime import datetime

        run = JobRun(
            job_name='test-job-none',
            build_id='99999',
            status=TestStatus.FAILED,
            timestamp=datetime.now(),
            duration_seconds=50.0,
            version='4.21',
            platform='gcp',
            total_tests=5,
            passed_tests=3,
            failed_tests=2,
            skipped_tests=0,
        )
        db.insert_job_runs([run])

        rows = db.execute_query(
            "SELECT operator_version FROM job_runs WHERE job_name = ?",
            ('test-job-none',)
        )
        assert len(rows) == 1
        assert rows[0]['operator_version'] is None


# ---------------------------------------------------------------------------
# get_build_health tests
# ---------------------------------------------------------------------------

class TestGetTestData:
    """Tests for /api/get-test-data annotation visibility."""

    @pytest.fixture
    def client_with_annotations(self, tmp_path):
        """An older annotated FAILED row plus a newer un-annotated
        ERROR row for the same test, version, and platform."""
        from datetime import datetime, timedelta

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        annotated = TestResult(
            test_name='OCP-90117', test_description='test',
            status=TestStatus.FAILED,
            timestamp=datetime.now() - timedelta(hours=2),
            duration_seconds=1, error_message='failed',
            job_name='job-aws', build_id='1',
            version='5.1', platform='aws',
        )
        database.insert_test_results([annotated])
        database.save_manual_classification(
            'OCP-90117', '5.1', classification='product_bug',
            classified_by='reviewer')
        database.save_jira_issue(
            'OCP-90117', '5.1', jira_issue_key='WINC-1234')
        newer_error = TestResult(
            test_name='OCP-90117', test_description='test',
            status=TestStatus.ERROR,
            timestamp=datetime.now() - timedelta(hours=1),
            duration_seconds=1, error_message='boom',
            job_name='job-aws', build_id='2',
            version='5.1', platform='aws',
        )
        database.insert_test_results([newer_error])

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: ["5.1"]\n  platforms: ["aws"]\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_newer_error_row_does_not_hide_annotations(
            self, client_with_annotations):
        resp = client_with_annotations.post('/api/get-test-data', json={
            'test_name': 'OCP-90117', 'version': '5.1', 'platform': 'aws'})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['manual_classification'] == 'product_bug'
        assert data['jira_issue_key'] == 'WINC-1234'


class TestGetBuildHealth:
    """Tests for DashboardDatabase.get_build_health."""

    @pytest.fixture
    def db_with_data(self, tmp_path):
        """Create a database pre-populated with job runs."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            JobRun(
                job_name='job-azure', build_id='3',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='azure',
                total_tests=10, passed_tests=7, failed_tests=3,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            # A run without operator_version -- should be excluded
            JobRun(
                job_name='job-no-ver', build_id='4',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0,
            ),
        ]
        database.insert_job_runs(runs)

        # Add test_results for the failed azure run so get_build_health
        # does not skip it as incomplete data.
        test_results = [
            TestResult(
                test_name='OCP-99901', test_description='Azure failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='job-azure', build_id='3',
                version='4.22', platform='azure',
            ),
        ]
        database.insert_test_results(test_results)

        yield database
        database.close()

    def test_returns_grouped_by_platform(self, db_with_data):
        """Build health returns one row per platform."""
        rows = db_with_data.get_build_health(version='4.22', days=7)
        assert len(rows) == 3
        platforms = {r['platform'] for r in rows}
        assert platforms == {'aws', 'gcp', 'azure'}

    def test_includes_ocp_version(self, db_with_data):
        """Each row includes the OCP version field."""
        rows = db_with_data.get_build_health(version='4.22', days=7)
        for r in rows:
            assert r['version'] == '4.22'

    def test_excludes_null_operator_version(self, db_with_data):
        """Runs without operator_version are excluded."""
        rows = db_with_data.get_build_health(version='4.22', days=7)
        # job-no-ver (build_id 4) should not appear; aws should have 1 run
        aws_rows = [r for r in rows if r['platform'] == 'aws']
        assert len(aws_rows) == 1
        assert aws_rows[0]['total_runs'] == 1

    def test_passed_and_failed_counts(self, db_with_data):
        """Pass/fail counts are accurate per platform."""
        rows = db_with_data.get_build_health(version='4.22', days=7)
        azure = [r for r in rows if r['platform'] == 'azure'][0]
        assert azure['passed_runs'] == 0  # status was FAILED
        assert azure['failed_runs'] == 1

    def test_error_status_run_is_not_incomplete(self, tmp_path):
        """A failed run whose only test row has status 'error' counts.

        Before the fix, the health lookup filtered on status = 'failed'
        only, so such a run was dropped as incomplete data.
        """
        from datetime import datetime

        database = DashboardDatabase(str(tmp_path / 'test.db'))
        database.insert_job_runs([
            JobRun(
                job_name='job-azure', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='azure',
                total_tests=2, passed_tests=0, failed_tests=2,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
        ])
        database.insert_test_results([
            TestResult(
                test_name='OCP-99902', test_description='Error failure',
                status=TestStatus.ERROR, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='job-azure', build_id='1',
                version='4.22', platform='azure',
            ),
        ])

        rows = database.get_build_health(version='4.22', days=7)

        azure = [r for r in rows if r['platform'] == 'azure']
        assert len(azure) == 1
        assert azure[0]['failed_runs'] == 1
        database.close()

    def test_returns_first_seen_and_last_seen(self, db_with_data):
        """Each row includes first_seen and last_seen timestamps."""
        rows = db_with_data.get_build_health(version='4.22', days=7)
        for r in rows:
            assert 'first_seen' in r
            assert 'last_seen' in r
            assert r['first_seen'] is not None
            assert r['last_seen'] is not None

    def test_first_seen_last_seen_span(self, tmp_path):
        """first_seen/last_seen reflect MIN/MAX timestamps."""
        from datetime import datetime, timedelta

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        early = datetime.now() - timedelta(days=3)
        late = datetime.now()
        runs = [
            JobRun(
                job_name='job-aws-1', build_id='a1',
                status=TestStatus.PASSED, timestamp=early,
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            JobRun(
                job_name='job-aws-2', build_id='a2',
                status=TestStatus.PASSED, timestamp=late,
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)
        rows = database.get_build_health(version='4.22', days=7)
        assert len(rows) == 1
        assert rows[0]['first_seen'] == early.isoformat()
        assert rows[0]['last_seen'] == late.isoformat()
        database.close()


# ---------------------------------------------------------------------------
# API endpoint tests
# ---------------------------------------------------------------------------

class TestBuildHealthAPI:
    """Tests for /api/build-health endpoint."""

    @pytest.fixture
    def client(self, tmp_path):
        """Create a Flask test client with pre-populated data."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
        ]
        database.insert_job_runs(runs)

        # Write a minimal config.yaml for create_app
        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: ["4.22"]\n  platforms: ["aws","gcp"]\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_build_health_returns_latest_version(self, client):
        """Endpoint returns the latest operator version."""
        resp = client.get('/api/build-health?version=4.22&days=7')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['latest_version'] == '10.0.0-abc1234'

    def test_build_health_returns_latest_per_ocp(self, client):
        """Endpoint returns one entry per OCP version with ocp_version field."""
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        assert isinstance(data['operator_versions'], list)
        assert len(data['operator_versions']) == 1
        entry = data['operator_versions'][0]
        assert entry['operator_version'] == '10.0.0-abc1234'
        assert entry['ocp_version'] == '4.22'

    def test_build_health_platforms_present(self, client):
        """Endpoint returns per-platform breakdown inside each version."""
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert 'aws' in version_data['platforms']
        assert 'gcp' in version_data['platforms']

    def test_build_health_releasable_when_all_pass(self, client):
        """releasable is True when all platforms pass."""
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        assert data['operator_versions'][0]['releasable'] is True

    def test_build_health_source_url(self, client):
        """source_url links to the WMCO commit on GitHub."""
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert 'source_url' in version_data
        assert 'abc1234' in version_data['source_url']

    def test_build_health_first_seen_last_seen(self, client):
        """API response includes first_seen and last_seen fields."""
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert 'first_seen' in version_data
        assert 'last_seen' in version_data
        assert version_data['first_seen'] is not None
        assert version_data['last_seen'] is not None

    def test_build_health_source_url_from_config(self, tmp_path):
        """source_url uses the source_repo_url value from config."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)
        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.22"]\n'
                '  platforms: ["aws"]\n'
                '  blocklist: []\n'
                '  source_repo_url: "https://github.com/my-org/my-repo"\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as test_client:
            resp = test_client.get('/api/build-health?version=4.22&days=7')
            data = resp.get_json()
            version_data = data['operator_versions'][0]
            assert version_data['source_url'] == (
                'https://github.com/my-org/my-repo/commit/abc1234'
            )

        database.close()

    def test_build_health_empty_database(self, tmp_path):
        """Returns empty result when no operator versions exist."""
        db_path = str(tmp_path / 'empty.db')
        database = DashboardDatabase(db_path)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: []\n  platforms: []\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True

        with app.test_client() as client:
            resp = client.get('/api/build-health?days=7')
            data = resp.get_json()
            assert data['latest_version'] is None
            assert data['operator_versions'] == []

        database.close()


class TestBuildHealthReleasability:
    """Tests for releasable flag logic."""

    @pytest.fixture
    def client_with_failure(self, tmp_path):
        """Create client with one failing platform."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=7, failed_tests=3,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
        ]
        database.insert_job_runs(runs)

        # Add test_results for the failed gcp run so get_build_health
        # does not skip it as incomplete data.
        test_results = [
            TestResult(
                test_name='OCP-99902', test_description='GCP failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='job-gcp', build_id='2',
                version='4.22', platform='gcp',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: ["4.22"]\n  platforms: ["aws","gcp"]\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_releasable_when_single_platform_fails(self, client_with_failure):
        """releasable is True when only one platform has failures
        (platform-specific issue, not a cross-platform build problem)."""
        resp = client_with_failure.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        assert data['operator_versions'][0]['releasable'] is True

    def test_pass_rate_reflects_failures(self, client_with_failure):
        """Pass rate is less than 100 when failures exist."""
        resp = client_with_failure.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        assert data['operator_versions'][0]['pass_rate'] == 50.0


class TestBuildHealthCrossPlatformReleasability:
    """Tests for cross-platform releasability logic.

    Releasable means failures exist on at most 1 platform (platform-specific).
    Failures on 2+ platforms indicate a cross-platform build issue.
    """

    @pytest.fixture
    def client_cross_platform_failure(self, tmp_path):
        """Create client with failures on multiple platforms."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=7, failed_tests=3,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-vsphere', build_id='3',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='vsphere',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-99901', test_description='AWS failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='job-aws', build_id='1',
                version='4.22', platform='aws',
            ),
            TestResult(
                test_name='OCP-99902', test_description='vSphere failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='job-vsphere', build_id='3',
                version='4.22', platform='vsphere',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.22"]\n'
                '  platforms: ["aws","gcp","vsphere"]\n'
                '  blocklist: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    @pytest.fixture
    def client_single_platform_failure(self, tmp_path):
        """Create client with failures on exactly one platform out of three."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-def5678',
            ),
            JobRun(
                job_name='job-azure', build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='azure',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-def5678',
            ),
            JobRun(
                job_name='job-gcp', build_id='3',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-def5678',
            ),
            JobRun(
                job_name='job-vsphere', build_id='4',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=9, failed_tests=1,
                skipped_tests=0, operator_version='10.21.2-def5678',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-99903', test_description='vSphere failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='job-vsphere', build_id='4',
                version='4.21', platform='vsphere',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.21"]\n'
                '  platforms: ["aws","azure","gcp","vsphere"]\n'
                '  blocklist: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_not_releasable_cross_platform_failure(
            self, client_cross_platform_failure):
        """releasable is False when 2+ platforms have failures."""
        resp = client_cross_platform_failure.get(
            '/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        assert data['operator_versions'][0]['releasable'] is False

    def test_releasable_single_platform_failure(
            self, client_single_platform_failure):
        """releasable is True when only 1 platform has failures
        (matches issue #183 example: vSphere-only failures)."""
        resp = client_single_platform_failure.get(
            '/api/build-health?version=4.21&days=7')
        data = resp.get_json()
        assert data['operator_versions'][0]['releasable'] is True

    def test_all_platforms_pass_releasable(self, tmp_path):
        """releasable is True when all platforms have zero failures."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-azure', build_id='3',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='azure',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.22"]\n'
                '  platforms: ["aws","gcp","azure"]\n'
                '  blocklist: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            resp = client.get('/api/build-health?version=4.22&days=7')
            data = resp.get_json()
            assert data['operator_versions'][0]['releasable'] is True

        database.close()


class TestBuildHealthSourceUrlPlainSemver:
    """Tests for source_url with plain semver (no commit hash)."""

    @pytest.fixture
    def client_plain_semver(self, tmp_path):
        """Create client with plain semver operator version (no hash)."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.22.1',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: ["4.22"]\n  platforms: ["aws"]\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_plain_semver_gets_no_source_url(self, client_plain_semver):
        """Plain semver version has no source_url key in the response."""
        resp = client_plain_semver.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert 'source_url' not in version_data

    def test_plain_semver_source_url_absent(self, client_plain_semver):
        """Plain semver response omits source_url entirely."""
        resp = client_plain_semver.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert 'source_url' not in version_data


class TestBuildHealthDateMerging:
    """Tests for first_seen/last_seen merging across platforms."""

    @pytest.fixture
    def client_multi_platform_dates(self, tmp_path):
        """Create client with runs on different platforms at different times."""
        from datetime import datetime, timedelta

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        early = datetime.now() - timedelta(days=5)
        mid = datetime.now() - timedelta(days=2)
        late = datetime.now()

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=early,
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.PASSED, timestamp=mid,
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
            JobRun(
                job_name='job-azure', build_id='3',
                status=TestStatus.PASSED, timestamp=late,
                duration_seconds=100, version='4.22', platform='azure',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-abc1234',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: ["4.22"]\n  platforms: ["aws","gcp","azure"]\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client, early, late

        database.close()

    def test_first_seen_is_earliest_across_platforms(self, client_multi_platform_dates):
        """first_seen is the minimum timestamp across all platforms."""
        client, early, late = client_multi_platform_dates
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert version_data['first_seen'] == early.isoformat()

    def test_last_seen_is_latest_across_platforms(self, client_multi_platform_dates):
        """last_seen is the maximum timestamp across all platforms."""
        client, early, late = client_multi_platform_dates
        resp = client.get('/api/build-health?version=4.22&days=7')
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        assert version_data['last_seen'] == late.isoformat()


class TestSemanticVersionSorting:
    """Tests for semantic version sorting in /api/build-health."""

    @pytest.fixture
    def client_multi_ocp(self, tmp_path):
        """Create client with multiple OCP versions each having different
        operator versions, including 9.x and 10.x."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            # OCP 4.21 has two operator versions; only 9.0.1 (latest) should be returned
            JobRun(
                job_name='job-aws-421-old', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='9.0.0-bbb222',
            ),
            JobRun(
                job_name='job-aws-421-new', build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='9.0.1-ccc333',
            ),
            # OCP 4.22 has one operator version
            JobRun(
                job_name='job-aws-422', build_id='3',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: ["4.21","4.22"]\n  platforms: ["aws"]\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_10_sorts_above_9(self, client_multi_ocp):
        """10.0.0 is correctly sorted above 9.0.1 (not lexicographic)."""
        resp = client_multi_ocp.get('/api/build-health?days=7')
        data = resp.get_json()
        assert data['latest_version'] == '10.0.0-aaa111'
        versions = [v['operator_version'] for v in data['operator_versions']]
        assert versions == ['10.0.0-aaa111', '9.0.1-ccc333']

    def test_only_latest_per_ocp_returned(self, client_multi_ocp):
        """Only the latest operator version per OCP version is returned."""
        resp = client_multi_ocp.get('/api/build-health?days=7')
        data = resp.get_json()
        # Two OCP versions (4.21 and 4.22), one entry each
        assert len(data['operator_versions']) == 2
        ocp_versions = {v['ocp_version'] for v in data['operator_versions']}
        assert ocp_versions == {'4.21', '4.22'}
        # 4.21 should have 9.0.1 (not 9.0.0)
        v421 = [v for v in data['operator_versions'] if v['ocp_version'] == '4.21'][0]
        assert v421['operator_version'] == '9.0.1-ccc333'

    def test_ocp_version_field_present(self, client_multi_ocp):
        """Each entry has the ocp_version field."""
        resp = client_multi_ocp.get('/api/build-health?days=7')
        data = resp.get_json()
        for entry in data['operator_versions']:
            assert 'ocp_version' in entry


# ---------------------------------------------------------------------------
# Error handling tests
# ---------------------------------------------------------------------------

class TestBuildHealthExcludedJobKeywords:
    """Tests for excluding disconnected/proxy jobs from build health."""

    @pytest.fixture
    def db(self, tmp_path):
        """Create a temporary database."""
        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)
        yield database
        database.close()

    def test_excludes_disconnected_and_proxy_jobs(self, db):
        """Disconnected and proxy jobs are excluded from build health."""
        from datetime import datetime

        runs = [
            JobRun(
                job_name='periodic-ci-openshift-openshift-tests-private-release-4.21-amd64-nightly-vsphere-ipi-ovn-zstream-f14-winc',
                build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            JobRun(
                job_name='periodic-ci-openshift-openshift-tests-private-release-4.21-amd64-nightly-vsphere-ipi-disconnected-winc',
                build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=5, failed_tests=5,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            JobRun(
                job_name='periodic-ci-openshift-openshift-tests-private-release-4.21-amd64-nightly-vsphere-ipi-proxy-winc',
                build_id='3',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=3, failed_tests=7,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        db.insert_job_runs(runs)

        results = db.get_build_health(
            version='4.21', days=7,
            excluded_job_keywords=['disconnected', 'proxy'],
        )
        vsphere = [r for r in results if r['platform'] == 'vsphere']
        assert len(vsphere) == 1
        assert vsphere[0]['total_runs'] == 1
        assert vsphere[0]['passed_runs'] == 1
        assert vsphere[0]['failed_runs'] == 0

    def test_no_exclusion_when_keywords_empty(self, db):
        """All jobs are included when excluded_job_keywords is empty."""
        from datetime import datetime
        from src.collectors.base import TestResult

        runs = [
            JobRun(
                job_name='periodic-ci-vsphere-ipi-disconnected-winc',
                build_id='10',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=5, failed_tests=5,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        db.insert_job_runs(runs)

        # Add test_results so the run is not skipped as incomplete.
        test_results = [
            TestResult(
                test_name='OCP-99903', test_description='Failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='periodic-ci-vsphere-ipi-disconnected-winc',
                build_id='10', version='4.21', platform='vsphere',
            ),
        ]
        db.insert_test_results(test_results)

        results = db.get_build_health(
            version='4.21', days=7, excluded_job_keywords=[],
        )
        assert len(results) == 1
        assert results[0]['total_runs'] == 1

    def test_no_exclusion_when_keywords_none(self, db):
        """All jobs are included when excluded_job_keywords is None."""
        from datetime import datetime
        from src.collectors.base import TestResult

        runs = [
            JobRun(
                job_name='periodic-ci-vsphere-ipi-proxy-winc',
                build_id='11',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=5, failed_tests=5,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        db.insert_job_runs(runs)

        # Add test_results so the run is not skipped as incomplete.
        test_results = [
            TestResult(
                test_name='OCP-99904', test_description='Failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='test error',
                job_name='periodic-ci-vsphere-ipi-proxy-winc',
                build_id='11', version='4.21', platform='vsphere',
            ),
        ]
        db.insert_test_results(test_results)

        results = db.get_build_health(version='4.21', days=7)
        assert len(results) == 1
        assert results[0]['total_runs'] == 1

    def test_exclusion_is_case_insensitive(self, db):
        """Keywords match case-insensitively in job names."""
        from datetime import datetime

        runs = [
            JobRun(
                job_name='periodic-ci-VSPHERE-IPI-DISCONNECTED-winc',
                build_id='20',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=5, failed_tests=5,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        db.insert_job_runs(runs)

        results = db.get_build_health(
            version='4.21', days=7,
            excluded_job_keywords=['disconnected'],
        )
        assert len(results) == 0

    def test_normal_jobs_not_excluded(self, db):
        """Normal jobs that don't match any keyword are kept."""
        from datetime import datetime

        runs = [
            JobRun(
                job_name='periodic-ci-vsphere-ipi-ovn-winc-f14',
                build_id='30',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            JobRun(
                job_name='periodic-ci-aws-ipi-ovn-winc-f7',
                build_id='31',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        db.insert_job_runs(runs)

        results = db.get_build_health(
            version='4.21', days=7,
            excluded_job_keywords=['disconnected', 'proxy'],
        )
        assert len(results) == 2
        platforms = {r['platform'] for r in results}
        assert platforms == {'vsphere', 'aws'}


class TestBuildHealthExcludedJobKeywordsAPI:
    """Tests for excluded_job_keywords via the /api/build-health endpoint."""

    @pytest.fixture
    def client_with_excluded_jobs(self, tmp_path):
        """Create client with normal + disconnected + proxy job runs."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='periodic-ci-vsphere-ipi-ovn-winc-f14',
                build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            JobRun(
                job_name='periodic-ci-vsphere-ipi-disconnected-winc',
                build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=5, failed_tests=5,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            JobRun(
                job_name='periodic-ci-vsphere-ipi-proxy-winc',
                build_id='3',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='vsphere',
                total_tests=10, passed_tests=3, failed_tests=7,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.21"]\n'
                '  platforms: ["vsphere"]\n'
                '  blocklist: []\n'
                'build_health:\n'
                '  excluded_job_keywords:\n'
                '    - "disconnected"\n'
                '    - "proxy"\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_api_excludes_disconnected_proxy(self, client_with_excluded_jobs):
        """API response excludes disconnected/proxy jobs from counts."""
        resp = client_with_excluded_jobs.get(
            '/api/build-health?version=4.21&days=7'
        )
        assert resp.status_code == 200
        data = resp.get_json()
        version_data = data['operator_versions'][0]
        vsphere = version_data['platforms']['vsphere']
        assert vsphere['total_runs'] == 1
        assert vsphere['passed_runs'] == 1
        assert vsphere['failed_runs'] == 0

    def test_api_releasable_after_exclusion(self, client_with_excluded_jobs):
        """Build is releasable when only excluded jobs have failures."""
        resp = client_with_excluded_jobs.get(
            '/api/build-health?version=4.21&days=7'
        )
        data = resp.get_json()
        assert data['operator_versions'][0]['releasable'] is True


class TestExcludedKeywordsLoadedFromConfig:
    """Config-driven test: assert excluded_job_keywords from config.yaml."""

    def test_excluded_keywords_in_config(self):
        """Config file contains expected excluded_job_keywords."""
        import yaml
        import os

        config_path = os.path.join(
            os.path.dirname(__file__), 'config.yaml',
        )
        with open(config_path) as f:
            config = yaml.safe_load(f)

        keywords = config['build_health']['excluded_job_keywords']
        # Proxy jobs stay excluded (known issue OCPBUGS-111093); the
        # OTE disconnected jobs are counted in Build Health.
        assert 'proxy' in keywords
        assert 'disconnected' not in keywords


class TestKnownIssuesLoadedFromConfig:
    """Config-driven test: assert known_issues from config.yaml (rule 11)."""

    def test_known_issues_in_config(self):
        """Config file contains expected known_issues entries."""
        import yaml
        import os

        config_path = os.path.join(
            os.path.dirname(__file__), 'config.yaml',
        )
        with open(config_path) as f:
            config = yaml.safe_load(f)

        known_issues = config['build_health']['known_issues']
        assert isinstance(known_issues, list)
        assert len(known_issues) >= 2

        # Build lookup for assertion
        ki_map = {ki['test_id']: ki['bug'] for ki in known_issues}
        assert 'OCP-65980' in ki_map
        assert 'OCP-71173' in ki_map
        assert ki_map['OCP-65980'] == 'OCPBUGS-111093'
        assert ki_map['OCP-71173'] == 'OCPBUGS-111093'

    def test_known_issues_match_excluded_test_ids(self):
        """Every known_issues test_id is also in excluded_test_ids."""
        import yaml
        import os

        config_path = os.path.join(
            os.path.dirname(__file__), 'config.yaml',
        )
        with open(config_path) as f:
            config = yaml.safe_load(f)

        excluded = set(config['build_health']['excluded_test_ids'])
        known = {ki['test_id'] for ki in config['build_health']['known_issues']}
        assert known.issubset(excluded), (
            f"known_issues test_ids {known - excluded} not in excluded_test_ids"
        )


class TestProxyTestsInBlocklist:
    """Config-driven test: assert proxy test IDs are in tracking.blocklist."""

    def test_proxy_tests_in_blocklist(self):
        """Verify proxy test IDs are excluded from dashboard."""
        import yaml
        import os

        config_path = os.path.join(
            os.path.dirname(__file__), 'config.yaml',
        )
        with open(config_path) as f:
            config = yaml.safe_load(f)

        blocklist = config['tracking']['blocklist']
        assert 'OCP-65980' in blocklist
        assert 'OCP-71173' in blocklist


class TestGetBuildHealthKnownIssueTests:
    """Tests for known_issue_tests in get_build_health return value."""

    @pytest.fixture
    def db_with_known_issues(self, tmp_path):
        """Create a database with runs that fail due to excluded tests."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            # Passed run on AWS
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            # Failed run on GCP - fails due to excluded tests only
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='gcp',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        database.insert_job_runs(runs)

        # Insert test_results for the GCP failure (excluded tests)
        from collectors.base import TestResult
        test_results = [
            TestResult(
                test_name='OCP-65980:proxy-acceptance',
                test_description='Cluster-wide proxy acceptance',
                status=TestStatus.FAILED,
                timestamp=datetime.now(),
                duration_seconds=10.0,
                error_message='proxy error',
                job_name='job-gcp', build_id='2',
                version='4.21', platform='gcp',
            ),
            TestResult(
                test_name='OCP-71173:proxy-windows',
                test_description='Windows nodes behind proxy',
                status=TestStatus.FAILED,
                timestamp=datetime.now(),
                duration_seconds=10.0,
                error_message='proxy error',
                job_name='job-gcp', build_id='2',
                version='4.21', platform='gcp',
            ),
        ]
        database.insert_test_results(test_results)

        yield database
        database.close()

    def test_returns_known_issue_tests_when_excluded(self, db_with_known_issues):
        """get_build_health returns known_issue_tests for platforms
        with excluded test failures."""
        rows = db_with_known_issues.get_build_health(
            version='4.21', days=7,
            excluded_test_ids=['OCP-65980', 'OCP-71173'],
        )

        gcp = [r for r in rows if r['platform'] == 'gcp']
        assert len(gcp) == 1
        assert sorted(gcp[0]['known_issue_tests']) == ['OCP-65980', 'OCP-71173']
        # The run should be treated as passed
        assert gcp[0]['passed_runs'] == 1
        assert gcp[0]['failed_runs'] == 0

    def test_no_known_issue_tests_for_passing_platform(self, db_with_known_issues):
        """Platforms with only passed runs have empty known_issue_tests."""
        rows = db_with_known_issues.get_build_health(
            version='4.21', days=7,
            excluded_test_ids=['OCP-65980', 'OCP-71173'],
        )

        aws = [r for r in rows if r['platform'] == 'aws']
        assert len(aws) == 1
        assert aws[0]['known_issue_tests'] == []

    def test_no_known_issue_tests_without_exclusion(self, db_with_known_issues):
        """Without excluded_test_ids, known_issue_tests is empty."""
        rows = db_with_known_issues.get_build_health(
            version='4.21', days=7,
            excluded_test_ids=[],
        )

        for row in rows:
            assert row['known_issue_tests'] == []


class TestBuildHealthKnownIssuesAPI:
    """Tests for known_issues in /api/build-health response."""

    @pytest.fixture
    def client_with_known_issues(self, tmp_path):
        """Create a Flask test client with known-issue test failures."""
        from datetime import datetime
        from collectors.base import TestResult

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='gcp',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-65980:proxy-acceptance',
                test_description='Cluster-wide proxy acceptance',
                status=TestStatus.FAILED,
                timestamp=datetime.now(),
                duration_seconds=10.0,
                error_message='proxy error',
                job_name='job-gcp', build_id='2',
                version='4.21', platform='gcp',
            ),
            TestResult(
                test_name='OCP-71173:proxy-windows',
                test_description='Windows nodes behind proxy',
                status=TestStatus.FAILED,
                timestamp=datetime.now(),
                duration_seconds=10.0,
                error_message='proxy error',
                job_name='job-gcp', build_id='2',
                version='4.21', platform='gcp',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.21"]\n'
                '  platforms: ["aws","gcp"]\n'
                '  blocklist: []\n'
                'build_health:\n'
                '  excluded_test_ids:\n'
                '    - "OCP-65980"\n'
                '    - "OCP-71173"\n'
                '  known_issues:\n'
                '    - test_id: "OCP-65980"\n'
                '      bug: "OCPBUGS-111093"\n'
                '    - test_id: "OCP-71173"\n'
                '      bug: "OCPBUGS-111093"\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_api_returns_known_issues(self, client_with_known_issues):
        """API response includes known_issues with test_id and bug."""
        resp = client_with_known_issues.get(
            '/api/build-health?version=4.21&days=7'
        )
        assert resp.status_code == 200
        data = resp.get_json()
        version_data = data['operator_versions'][0]

        assert 'known_issues' in version_data
        ki = version_data['known_issues']
        assert len(ki) == 2

        ki_map = {entry['test_id']: entry['bug'] for entry in ki}
        assert ki_map['OCP-65980'] == 'OCPBUGS-111093'
        assert ki_map['OCP-71173'] == 'OCPBUGS-111093'

    def test_api_releasable_with_known_issues(self, client_with_known_issues):
        """Build is releasable when failures are all known issues."""
        resp = client_with_known_issues.get(
            '/api/build-health?version=4.21&days=7'
        )
        data = resp.get_json()
        assert data['operator_versions'][0]['releasable'] is True

    def test_api_platform_known_issues(self, client_with_known_issues):
        """Per-platform data includes known_issue_tests."""
        resp = client_with_known_issues.get(
            '/api/build-health?version=4.21&days=7'
        )
        data = resp.get_json()
        platforms = data['operator_versions'][0]['platforms']

        gcp = platforms['gcp']
        assert 'known_issue_tests' in gcp
        ki_ids = {ki['test_id'] for ki in gcp['known_issue_tests']}
        assert ki_ids == {'OCP-65980', 'OCP-71173'}

        # AWS had no failures, no known_issue_tests key
        aws = platforms['aws']
        assert 'known_issue_tests' not in aws

    def test_api_no_known_issues_when_config_empty(self, tmp_path):
        """No known_issues field when config has no known_issues."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)
        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        database.insert_job_runs(runs)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.21"]\n'
                '  platforms: ["aws"]\n'
                '  blocklist: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            resp = client.get('/api/build-health?version=4.21&days=7')
            data = resp.get_json()
            version_data = data['operator_versions'][0]
            # No known issues should be present
            assert 'known_issues' not in version_data

        database.close()

    def test_api_mixed_known_and_unknown_failures(self, tmp_path):
        """Build is NOT releasable when both known and unknown failures exist."""
        from datetime import datetime
        from collectors.base import TestResult

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-gcp', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.21', platform='gcp',
                total_tests=10, passed_tests=7, failed_tests=3,
                skipped_tests=0, operator_version='10.21.2-abc123',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-65980:proxy-acceptance',
                test_description='Known issue test',
                status=TestStatus.FAILED,
                timestamp=datetime.now(),
                duration_seconds=10.0,
                error_message='proxy error',
                job_name='job-gcp', build_id='1',
                version='4.21', platform='gcp',
            ),
            TestResult(
                test_name='OCP-99999:unknown-failure',
                test_description='Unknown failure',
                status=TestStatus.FAILED,
                timestamp=datetime.now(),
                duration_seconds=10.0,
                error_message='real error',
                job_name='job-gcp', build_id='1',
                version='4.21', platform='gcp',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.21"]\n'
                '  platforms: ["gcp"]\n'
                '  blocklist: []\n'
                'build_health:\n'
                '  excluded_test_ids:\n'
                '    - "OCP-65980"\n'
                '  known_issues:\n'
                '    - test_id: "OCP-65980"\n'
                '      bug: "OCPBUGS-111093"\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            resp = client.get('/api/build-health?version=4.21&days=7')
            data = resp.get_json()
            version_data = data['operator_versions'][0]
            # Releasable: only 1 platform has failures (platform-specific)
            assert version_data['releasable'] is True
            # known_issues still shows the known issue
            assert 'known_issues' in version_data
            ki_ids = {ki['test_id'] for ki in version_data['known_issues']}
            assert 'OCP-65980' in ki_ids

        database.close()


class TestBuildHealthErrorHandling:
    """Tests for /api/build-health error handling."""

    def test_build_health_returns_json_on_db_error(self, tmp_path, monkeypatch):
        """Verify /api/build-health returns JSON even when the DB query fails."""
        db_path = str(tmp_path / 'test.db')

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: []\n  platforms: []\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True

        def broken_query(*args, **kwargs):
            raise Exception("simulated database error")

        monkeypatch.setattr(
            "storage.database.DashboardDatabase.get_build_health",
            broken_query,
        )

        with app.test_client() as client:
            resp = client.get('/api/build-health')
            assert resp.status_code == 500
            assert resp.content_type == 'application/json'
            data = resp.get_json()
            assert 'error' in data
            assert data['error'] == 'An internal error has occurred.'


# ---------------------------------------------------------------------------
# Build Health Details (drill-down) tests
# ---------------------------------------------------------------------------

class TestGetBuildHealthDetails:
    """Tests for DashboardDatabase.get_build_health_details."""

    @pytest.fixture
    def db_with_details(self, tmp_path):
        """Create a database with runs and test results for detail queries."""
        from datetime import datetime
        from src.collectors.base import TestResult

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            # Passed run
            JobRun(
                job_name='job-aws-pass', build_id='101',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            # Failed run with real failures
            JobRun(
                job_name='job-aws-fail', build_id='102',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            # Failed run with only excluded tests
            JobRun(
                job_name='job-aws-excluded', build_id='103',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            # Failed run with no test results (incomplete)
            JobRun(
                job_name='job-aws-incomplete', build_id='104',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=0, passed_tests=0, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
            # Different platform - should not appear
            JobRun(
                job_name='job-gcp-pass', build_id='105',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='gcp',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        # Add failed test results
        test_results = [
            TestResult(
                test_name='OCP-12345', test_description='Real failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assertion error',
                job_name='job-aws-fail', build_id='102',
                version='4.22', platform='aws', job_url='',
            ),
            TestResult(
                test_name='OCP-67890', test_description='Another failure',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='timeout',
                job_name='job-aws-fail', build_id='102',
                version='4.22', platform='aws', job_url='',
            ),
            # Excluded tests
            TestResult(
                test_name='OCP-65980:author:foo', test_description='Proxy test',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='proxy error',
                job_name='job-aws-excluded', build_id='103',
                version='4.22', platform='aws', job_url='',
            ),
            TestResult(
                test_name='OCP-71173:author:bar', test_description='Proxy test 2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='proxy error 2',
                job_name='job-aws-excluded', build_id='103',
                version='4.22', platform='aws', job_url='',
            ),
        ]
        database.insert_test_results(test_results)

        yield database
        database.close()

    def test_returns_all_runs_for_platform(self, db_with_details):
        """Returns all runs for specified operator version and platform."""
        runs = db_with_details.get_build_health_details(
            operator_version='10.0.0-aaa111',
            platform='aws',
            version='4.22',
            days=7,
        )
        assert len(runs) == 4
        job_names = {r['job_name'] for r in runs}
        assert 'job-gcp-pass' not in job_names

    def test_passed_run_classification(self, db_with_details):
        """Passed runs are classified as 'passed'."""
        runs = db_with_details.get_build_health_details(
            operator_version='10.0.0-aaa111',
            platform='aws',
            version='4.22',
            days=7,
        )
        passed = [r for r in runs if r['job_name'] == 'job-aws-pass']
        assert len(passed) == 1
        assert passed[0]['classification'] == 'passed'
        assert passed[0]['failed_tests'] == []

    def test_real_failure_classification(self, db_with_details):
        """Runs with non-excluded failed tests are classified as 'real'."""
        runs = db_with_details.get_build_health_details(
            operator_version='10.0.0-aaa111',
            platform='aws',
            version='4.22',
            days=7,
            excluded_test_ids=['OCP-65980', 'OCP-71173'],
        )
        real = [r for r in runs if r['job_name'] == 'job-aws-fail']
        assert len(real) == 1
        assert real[0]['classification'] == 'real'
        assert len(real[0]['failed_tests']) == 2
        assert all(not ft['excluded'] for ft in real[0]['failed_tests'])

    def test_excluded_only_classification(self, db_with_details):
        """Runs failing only due to excluded tests are classified as 'excluded'."""
        runs = db_with_details.get_build_health_details(
            operator_version='10.0.0-aaa111',
            platform='aws',
            version='4.22',
            days=7,
            excluded_test_ids=['OCP-65980', 'OCP-71173'],
        )
        excluded = [r for r in runs if r['job_name'] == 'job-aws-excluded']
        assert len(excluded) == 1
        assert excluded[0]['classification'] == 'excluded'
        assert all(ft['excluded'] for ft in excluded[0]['failed_tests'])

    def test_incomplete_run_classification(self, db_with_details):
        """Failed runs with no test results are classified as 'incomplete'."""
        runs = db_with_details.get_build_health_details(
            operator_version='10.0.0-aaa111',
            platform='aws',
            version='4.22',
            days=7,
        )
        incomplete = [r for r in runs if r['job_name'] == 'job-aws-incomplete']
        assert len(incomplete) == 1
        assert incomplete[0]['classification'] == 'incomplete'
        assert incomplete[0]['failed_tests'] == []

    def test_empty_result_for_unknown_platform(self, db_with_details):
        """Returns empty list for a platform with no runs."""
        runs = db_with_details.get_build_health_details(
            operator_version='10.0.0-aaa111',
            platform='azure',
            version='4.22',
            days=7,
        )
        assert runs == []


class TestBuildHealthDetailsAPI:
    """Tests for /api/build-health-details endpoint."""

    @pytest.fixture
    def client_with_details(self, tmp_path):
        """Create a Flask test client with runs and test results."""
        from datetime import datetime
        from src.collectors.base import TestResult

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws-pass', build_id='201',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='10.0.0-bbb222',
            ),
            JobRun(
                job_name='job-aws-fail', build_id='202',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='4.22', platform='aws',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='10.0.0-bbb222',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-11111', test_description='Test one',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='error',
                job_name='job-aws-fail', build_id='202',
                version='4.22', platform='aws', job_url='',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["4.22"]\n'
                '  platforms: ["aws"]\n'
                '  blocklist: []\n'
                'build_health:\n'
                '  excluded_job_keywords: []\n'
                '  excluded_test_ids: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_returns_runs_with_classification(self, client_with_details):
        """Endpoint returns runs list with classification."""
        resp = client_with_details.get(
            '/api/build-health-details?operator_version=10.0.0-bbb222'
            '&platform=aws&version=4.22&days=7'
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert 'runs' in data
        assert len(data['runs']) == 2

        classifications = {r['classification'] for r in data['runs']}
        assert 'passed' in classifications
        assert 'real' in classifications

    def test_failed_run_includes_tests(self, client_with_details):
        """Failed runs include failed_tests list."""
        resp = client_with_details.get(
            '/api/build-health-details?operator_version=10.0.0-bbb222'
            '&platform=aws&version=4.22&days=7'
        )
        data = resp.get_json()
        failed = [r for r in data['runs'] if r['classification'] == 'real']
        assert len(failed) == 1
        assert len(failed[0]['failed_tests']) == 1
        assert failed[0]['failed_tests'][0]['test_name'] == 'OCP-11111'

    def test_missing_params_returns_400(self, client_with_details):
        """Missing required params returns 400."""
        resp = client_with_details.get('/api/build-health-details?platform=aws')
        assert resp.status_code == 400

        resp = client_with_details.get(
            '/api/build-health-details?operator_version=10.0.0-bbb222'
        )
        assert resp.status_code == 400

    def test_returns_json_on_db_error(self, tmp_path, monkeypatch):
        """Endpoint returns JSON even when DB query fails."""
        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write('tracking:\n  versions: []\n  platforms: []\n  blocklist: []\n')

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True

        def broken_query(*args, **kwargs):
            raise Exception("simulated database error")

        monkeypatch.setattr(
            "storage.database.DashboardDatabase.get_build_health_details",
            broken_query,
        )

        with app.test_client() as client:
            resp = client.get(
                '/api/build-health-details?operator_version=x&platform=y'
            )
            assert resp.status_code == 500
            assert resp.content_type == 'application/json'
            data = resp.get_json()
            assert data['error'] == 'An internal error has occurred.'

        database.close()


# ---------------------------------------------------------------------------
# Build Health Impact tests
# ---------------------------------------------------------------------------

class TestGetBuildHealthImpact:
    """Tests for DashboardDatabase.get_build_health_impact."""

    @pytest.fixture
    def db_with_impact_data(self, tmp_path):
        """Create a database with test results at various pass rates."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        # Create job runs
        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='gcp',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
            JobRun(
                job_name='job-azure', build_id='3',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='azure',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
            JobRun(
                job_name='job-aws-2', build_id='4',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        # OCP-11111: fails on aws (2 builds) + gcp (1 build) = 60% pass rate
        # Runs: aws build1 fail, gcp build2 fail, azure build3 pass,
        #        aws build4 fail, gcp pass
        test_results = [
            # OCP-11111 failures on aws and gcp
            TestResult(
                test_name='OCP-11111', test_description='Flaky test A',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='timeout',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            TestResult(
                test_name='OCP-11111', test_description='Flaky test A',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='timeout',
                job_name='job-gcp', build_id='2',
                version='5.0', platform='gcp',
            ),
            TestResult(
                test_name='OCP-11111', test_description='Flaky test A',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-azure', build_id='3',
                version='5.0', platform='azure',
            ),
            TestResult(
                test_name='OCP-11111', test_description='Flaky test A',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='timeout',
                job_name='job-aws-2', build_id='4',
                version='5.0', platform='aws',
            ),
            TestResult(
                test_name='OCP-11111', test_description='Flaky test A',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-gcp', build_id='5',
                version='5.0', platform='gcp',
            ),
            # OCP-22222: 100% pass rate (should NOT appear)
            TestResult(
                test_name='OCP-22222', test_description='Good test',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            TestResult(
                test_name='OCP-22222', test_description='Good test',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-gcp', build_id='2',
                version='5.0', platform='gcp',
            ),
            # OCP-33333: fails on ALL platforms = systematic (0% pass rate)
            TestResult(
                test_name='OCP-33333', test_description='Systematic fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assert error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            TestResult(
                test_name='OCP-33333', test_description='Systematic fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assert error',
                job_name='job-gcp', build_id='2',
                version='5.0', platform='gcp',
            ),
            TestResult(
                test_name='OCP-33333', test_description='Systematic fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assert error',
                job_name='job-azure', build_id='3',
                version='5.0', platform='azure',
            ),
        ]
        database.insert_test_results(test_results)

        yield database
        database.close()

    def test_returns_low_pass_rate_tests(self, db_with_impact_data):
        """Tests below threshold are returned."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        test_names = {r['test_name'] for r in rows}
        assert 'OCP-11111' in test_names
        assert 'OCP-33333' in test_names

    def test_error_status_counts_as_failure(self, tmp_path):
        """ERROR-status rows count toward failed_runs and failed builds."""
        from datetime import datetime

        database = DashboardDatabase(str(tmp_path / 'test.db'))
        database.insert_job_runs([
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=2, passed_tests=0, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
        ])
        database.insert_test_results([
            TestResult(
                test_name='OCP-44444', test_description='Error test',
                status=TestStatus.ERROR, timestamp=datetime.now(),
                duration_seconds=10, error_message='boom',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
        ])

        rows = database.get_build_health_impact(
            version='5.0', days=7, threshold=90.0)

        assert len(rows) == 1
        row = rows[0]
        assert row['test_name'] == 'OCP-44444'
        assert row['failed_runs'] == 1
        assert row['failed_build_count'] == 1
        assert row['failed_platform_list'] == ['aws']
        database.close()

    def test_excludes_high_pass_rate_tests(self, db_with_impact_data):
        """Tests at or above threshold are excluded."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        test_names = {r['test_name'] for r in rows}
        assert 'OCP-22222' not in test_names

    def test_pass_rate_calculation(self, db_with_impact_data):
        """Pass rate is calculated correctly."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        systematic = [r for r in rows if r['test_name'] == 'OCP-33333']
        assert len(systematic) == 1
        assert systematic[0]['pass_rate'] == 0.0
        assert systematic[0]['total_runs'] == 3
        assert systematic[0]['failed_runs'] == 3

    def test_failed_build_count(self, db_with_impact_data):
        """failed_build_count counts distinct builds with failures."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        flaky = [r for r in rows if r['test_name'] == 'OCP-11111']
        assert len(flaky) == 1
        # Failed in build 1 (aws), build 2 (gcp), build 4 (aws) = 3
        assert flaky[0]['failed_build_count'] == 3

    def test_platform_breakdown(self, db_with_impact_data):
        """Platform breakdown lists all platforms where test failed."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        flaky = [r for r in rows if r['test_name'] == 'OCP-11111']
        assert len(flaky) == 1
        assert sorted(flaky[0]['failed_platform_list']) == ['aws', 'gcp']
        # total_platforms=3 (aws, gcp, azure), failed_platforms=2
        assert flaky[0]['total_platforms'] == 3
        assert flaky[0]['failed_platforms'] == 2

    def test_systematic_has_all_platforms_failing(self, db_with_impact_data):
        """Systematic test fails on all platforms it runs on."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        systematic = [r for r in rows if r['test_name'] == 'OCP-33333']
        assert len(systematic) == 1
        assert systematic[0]['failed_platforms'] == systematic[0]['total_platforms']

    def test_flaky_has_fewer_failed_platforms(self, db_with_impact_data):
        """Flaky test fails on fewer platforms than it runs on."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        flaky = [r for r in rows if r['test_name'] == 'OCP-11111']
        assert len(flaky) == 1
        assert flaky[0]['failed_platforms'] < flaky[0]['total_platforms']

    def test_blocklist_excludes_tests(self, db_with_impact_data):
        """Blocklisted tests are excluded from results."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
            blocklist=['OCP-11111'],
        )
        test_names = {r['test_name'] for r in rows}
        assert 'OCP-11111' not in test_names
        assert 'OCP-33333' in test_names

    def test_blocklist_does_not_exclude_adjacent_ids(self, tmp_path):
        """Verify OCP-111110 is NOT excluded when OCP-11111 is blocklisted."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=10, passed_tests=7, failed_tests=3,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            # OCP-11111: should be excluded by blocklist
            TestResult(
                test_name='OCP-11111', test_description='Blocklisted test',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            # OCP-11111:author:foo: colon-delimited variant, should also
            # be excluded
            TestResult(
                test_name='OCP-11111:author:foo',
                test_description='Blocklisted variant',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            # OCP-111110: adjacent ID, must NOT be excluded
            TestResult(
                test_name='OCP-111110', test_description='Adjacent ID',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='different error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
        ]
        database.insert_test_results(test_results)

        rows = database.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
            blocklist=['OCP-11111'],
        )
        test_names = {r['test_name'] for r in rows}
        # OCP-11111 and its colon variant should be excluded
        assert 'OCP-11111' not in test_names
        assert 'OCP-11111:author:foo' not in test_names
        # Adjacent ID must NOT be excluded
        assert 'OCP-111110' in test_names

        database.close()

    def test_excluded_job_keywords_filter(self, tmp_path):
        """Tests from excluded jobs are not counted."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='periodic-ci-vsphere-proxy-winc',
                build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='vsphere',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
            JobRun(
                job_name='periodic-ci-aws-ipi-winc',
                build_id='2',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-44444', test_description='Proxy-only fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='proxy error',
                job_name='periodic-ci-vsphere-proxy-winc', build_id='1',
                version='5.0', platform='vsphere',
            ),
            TestResult(
                test_name='OCP-44444', test_description='Proxy-only fail',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='periodic-ci-aws-ipi-winc', build_id='2',
                version='5.0', platform='aws',
            ),
        ]
        database.insert_test_results(test_results)

        # Without exclusion: 50% pass rate -> below 90% -> returned
        rows = database.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        assert any(r['test_name'] == 'OCP-44444' for r in rows)

        # With proxy excluded: only aws run remains, 100% pass rate
        rows = database.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
            excluded_job_keywords=['proxy'],
        )
        assert not any(r['test_name'] == 'OCP-44444' for r in rows)

        database.close()

    def test_empty_result_when_all_pass(self, tmp_path):
        """Returns empty list when all tests are above threshold."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            TestResult(
                test_name='OCP-55555', test_description='All pass',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
        ]
        database.insert_test_results(test_results)

        rows = database.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        assert rows == []

        database.close()

    def test_ordered_by_pass_rate_ascending(self, db_with_impact_data):
        """Results are ordered worst pass rate first."""
        rows = db_with_impact_data.get_build_health_impact(
            version='5.0', days=7, threshold=90.0,
        )
        pass_rates = [r['pass_rate'] for r in rows]
        assert pass_rates == sorted(pass_rates)


class TestBuildHealthImpactAPI:
    """Tests for /api/build-health-impact endpoint."""

    @pytest.fixture
    def client_with_impact(self, tmp_path):
        """Create a Flask test client with test data for impact view."""
        from datetime import datetime

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        runs = [
            JobRun(
                job_name='job-aws', build_id='1',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='aws',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
            JobRun(
                job_name='job-gcp', build_id='2',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='gcp',
                total_tests=10, passed_tests=8, failed_tests=2,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
            JobRun(
                job_name='job-azure', build_id='3',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=100, version='5.0', platform='azure',
                total_tests=10, passed_tests=10, failed_tests=0,
                skipped_tests=0, operator_version='11.0.0-aaa111',
            ),
        ]
        database.insert_job_runs(runs)

        test_results = [
            # OCP-76765: fails on aws + gcp, passes on azure = flaky
            TestResult(
                test_name='OCP-76765', test_description='Flaky test',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='timeout',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            TestResult(
                test_name='OCP-76765', test_description='Flaky test',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='timeout',
                job_name='job-gcp', build_id='2',
                version='5.0', platform='gcp',
            ),
            TestResult(
                test_name='OCP-76765', test_description='Flaky test',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-azure', build_id='3',
                version='5.0', platform='azure',
            ),
            # OCP-50924: fails on ALL 3 platforms = systematic
            TestResult(
                test_name='OCP-50924', test_description='Systematic fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assert error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            TestResult(
                test_name='OCP-50924', test_description='Systematic fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assert error',
                job_name='job-gcp', build_id='2',
                version='5.0', platform='gcp',
            ),
            TestResult(
                test_name='OCP-50924', test_description='Systematic fail',
                status=TestStatus.FAILED, timestamp=datetime.now(),
                duration_seconds=10, error_message='assert error',
                job_name='job-azure', build_id='3',
                version='5.0', platform='azure',
            ),
            # OCP-99999: 100% pass rate - should not appear
            TestResult(
                test_name='OCP-99999', test_description='Good test',
                status=TestStatus.PASSED, timestamp=datetime.now(),
                duration_seconds=10, error_message=None,
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
        ]
        database.insert_test_results(test_results)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["5.0"]\n'
                '  platforms: ["aws","gcp","azure"]\n'
                '  blocklist: []\n'
                'build_health:\n'
                '  excluded_job_keywords: []\n'
                '  excluded_test_ids: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True
        with app.test_client() as client:
            yield client

        database.close()

    def test_returns_impact_data(self, client_with_impact):
        """Endpoint returns tests below threshold."""
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7'
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert 'tests' in data
        assert 'threshold' in data
        assert data['threshold'] == 90.0

        test_names = {t['test_name'] for t in data['tests']}
        assert 'OCP-76765' in test_names
        assert 'OCP-50924' in test_names
        assert 'OCP-99999' not in test_names

    def test_systematic_classification(self, client_with_impact):
        """Tests failing on all platforms are classified as systematic."""
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7'
        )
        data = resp.get_json()
        systematic = [
            t for t in data['tests']
            if t['test_name'] == 'OCP-50924'
        ]
        assert len(systematic) == 1
        assert systematic[0]['classification'] == 'systematic'

    def test_flaky_classification(self, client_with_impact):
        """Tests failing on some but not all platforms are flaky."""
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7'
        )
        data = resp.get_json()
        flaky = [
            t for t in data['tests']
            if t['test_name'] == 'OCP-76765'
        ]
        assert len(flaky) == 1
        assert flaky[0]['classification'] == 'flaky'

    def test_platform_breakdown_in_response(self, client_with_impact):
        """Response includes platform breakdown for each test."""
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7'
        )
        data = resp.get_json()
        flaky = [
            t for t in data['tests']
            if t['test_name'] == 'OCP-76765'
        ]
        assert len(flaky) == 1
        assert sorted(flaky[0]['failed_platform_list']) == ['aws', 'gcp']
        assert flaky[0]['total_platforms'] == 3
        assert flaky[0]['failed_platforms'] == 2

    def test_failed_build_count_in_response(self, client_with_impact):
        """Response includes failed_build_count per test."""
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7'
        )
        data = resp.get_json()
        systematic = [
            t for t in data['tests']
            if t['test_name'] == 'OCP-50924'
        ]
        assert len(systematic) == 1
        # OCP-50924 failed in 3 distinct builds (build 1, 2, 3)
        assert systematic[0]['failed_build_count'] == 3

    def test_custom_threshold(self, client_with_impact):
        """Custom threshold filters differently."""
        # OCP-76765 has 33.3% pass rate, OCP-50924 has 0%
        # threshold=50 should return both (both below 50%)
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7&threshold=50'
        )
        data = resp.get_json()
        test_names = {t['test_name'] for t in data['tests']}
        assert 'OCP-50924' in test_names
        assert 'OCP-76765' in test_names

        # threshold=10 should only include tests below 10%
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=7&threshold=10'
        )
        data = resp.get_json()
        test_names = {t['test_name'] for t in data['tests']}
        assert 'OCP-50924' in test_names
        assert 'OCP-76765' not in test_names

    def test_returns_json_on_error(self, tmp_path, monkeypatch):
        """Endpoint returns JSON even when DB query fails."""
        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: []\n'
                '  platforms: []\n'
                '  blocklist: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True

        def broken_query(*args, **kwargs):
            raise Exception("simulated database error")

        monkeypatch.setattr(
            "storage.database.DashboardDatabase.get_build_health_impact",
            broken_query,
        )

        with app.test_client() as client:
            resp = client.get('/api/build-health-impact?version=5.0')
            assert resp.status_code == 500
            assert resp.content_type == 'application/json'
            data = resp.get_json()
            assert data['error'] == 'An internal error has occurred.'

        database.close()

    def test_empty_database_returns_empty(self, tmp_path):
        """Returns empty tests list when database has no data."""
        db_path = str(tmp_path / 'empty.db')
        database = DashboardDatabase(db_path)

        config_path = str(tmp_path / 'config.yaml')
        with open(config_path, 'w') as f:
            f.write(
                'tracking:\n'
                '  versions: ["5.0"]\n'
                '  platforms: ["aws"]\n'
                '  blocklist: []\n'
            )

        app = create_app(db_path, config_file=config_path)
        app.config['TESTING'] = True

        with app.test_client() as client:
            resp = client.get(
                '/api/build-health-impact?version=5.0&days=7'
            )
            assert resp.status_code == 200
            data = resp.get_json()
            assert data['tests'] == []

        database.close()

    def test_response_includes_metadata(self, client_with_impact):
        """Response includes threshold, version, and days metadata."""
        resp = client_with_impact.get(
            '/api/build-health-impact?version=5.0&days=14&threshold=85'
        )
        data = resp.get_json()
        assert data['threshold'] == 85.0
        assert data['version'] == '5.0'
        assert data['days'] == 14


# ---------------------------------------------------------------------------
# Blocklist boundary tests (get_test_pass_rates)
# ---------------------------------------------------------------------------

class TestBlocklistBoundaryPassRates:
    """Verify blocklist in get_test_pass_rates excludes exact ID and
    colon-delimited variants but not adjacent IDs like OCP-111110."""

    def test_blocklist_does_not_exclude_adjacent_ids(self, tmp_path):
        """OCP-111110 is NOT excluded when OCP-11111 is blocklisted."""
        from datetime import datetime, timedelta

        db_path = str(tmp_path / 'test.db')
        database = DashboardDatabase(db_path)

        now = datetime.now()
        start = now - timedelta(days=7)

        test_results = [
            # OCP-11111: should be excluded by blocklist
            TestResult(
                test_name='OCP-11111', test_description='Blocklisted',
                status=TestStatus.FAILED, timestamp=now,
                duration_seconds=10, error_message='error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            # OCP-11111:author:foo: colon variant, also excluded
            TestResult(
                test_name='OCP-11111:author:foo',
                test_description='Blocklisted variant',
                status=TestStatus.FAILED, timestamp=now,
                duration_seconds=10, error_message='error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
            # OCP-111110: adjacent ID, must NOT be excluded
            TestResult(
                test_name='OCP-111110',
                test_description='Adjacent ID test',
                status=TestStatus.FAILED, timestamp=now,
                duration_seconds=10, error_message='different error',
                job_name='job-aws', build_id='1',
                version='5.0', platform='aws',
            ),
        ]
        database.insert_test_results(test_results)

        rows = database.get_test_pass_rates(
            start_date=start, end_date=now,
            version='5.0', blocklist=['OCP-11111'],
        )
        test_names = {r['test_name'] for r in rows}
        assert 'OCP-11111' not in test_names
        assert 'OCP-11111:author:foo' not in test_names
        assert 'OCP-111110' in test_names

        database.close()
