"""Tests for classification badges in the test rankings.

Validates that:
1. /api/test-rankings returns a classification field for each test.
2. manual_classification from test_results takes precedence over
   failure_type from ai_analyses.
3. Tests without any classification return classification as None.
4. The updateTestRankings JS function renders classification badges
   using the classNames and classColors maps.
5. Unknown classification values do NOT match a known badge (negative
   test per AGENTS.md rule 8).
"""

import os
import re
import sys
import tempfile
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))

from conftest import extract_function_body
from storage.database import DashboardDatabase
from web.server import create_app


def _extract_update_test_rankings_body(html):
    """Extract the body of updateTestRankings from rendered HTML."""
    script_pattern = re.compile(
        r'<\s*script\b[^>]*>(.*?)<\s*/\s*script\b[^>]*>',
        re.IGNORECASE | re.DOTALL,
    )
    matches = script_pattern.findall(html)
    for block in reversed(matches):
        if 'updateTestRankings' in block:
            return extract_function_body(block, 'updateTestRankings')
    raise AssertionError("No <script> block containing updateTestRankings found")


@pytest.fixture
def db():
    """Create a temporary database with test data."""
    db_fd, db_path = tempfile.mkstemp(suffix='.db')
    database = DashboardDatabase(db_path)

    now = datetime.now()
    yesterday = now - timedelta(days=1)
    two_days_ago = now - timedelta(days=2)

    cursor = database.conn.cursor()

    # Helper to insert two test results (meets min_runs >= 2 threshold)
    def insert_test(test_name, description, build_prefix, manual_class=None):
        for i, ts in enumerate([yesterday, two_days_ago]):
            cursor.execute("""
                INSERT INTO test_results
                (test_name, test_description, status, timestamp,
                 duration_seconds, error_message, job_name, build_id,
                 version, platform, job_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (test_name, description, 'failed', ts.isoformat(),
                  10.0, 'some error', f'job-{build_prefix}',
                  f'{build_prefix}-{i}', '4.21', 'aws',
                  'http://example.com'))
        if manual_class:
            cursor.execute("""
                UPDATE test_results SET manual_classification = ?
                WHERE test_name = ? AND version = '4.21'
            """, (manual_class, test_name))

    # Test with manual classification
    insert_test('OCP-12345', 'Test with manual classification',
                'b1', manual_class='product_bug')

    # Test with AI analysis but no manual classification
    insert_test('OCP-67890', 'Test with AI analysis only', 'b2')
    cursor.execute("""
        INSERT INTO ai_analyses
        (test_name, version, platform, analysis_date, failure_type,
         root_cause, confidence)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, ('OCP-67890', '4.21', 'aws', yesterday.isoformat(),
          'transient', 'Network flake', 80))

    # Test with no classification at all
    insert_test('OCP-11111', 'Test with no classification', 'b3')

    # Test with BOTH manual classification and AI analysis
    # (manual should take precedence)
    insert_test('OCP-99999', 'Test with both classifications',
                'b4', manual_class='automation_bug')
    cursor.execute("""
        INSERT INTO ai_analyses
        (test_name, version, platform, analysis_date, failure_type,
         root_cause, confidence)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, ('OCP-99999', '4.21', 'aws', yesterday.isoformat(),
          'product_bug', 'Real bug', 90))

    database.conn.commit()

    yield database

    database.close()
    os.close(db_fd)
    os.unlink(db_path)


@pytest.fixture
def app(db):
    """Create a test Flask app using the pre-populated database."""
    config_path = os.path.join(os.path.dirname(__file__), 'config.yaml')
    application = create_app(db_path=db.db_path, config_file=config_path)
    application.config['TESTING'] = True
    return application


@pytest.fixture
def client(app):
    return app.test_client()


class TestClassificationAPI:
    """Test that /api/test-rankings returns classification data."""

    def test_rankings_include_classification_field(self, client, db):
        """Each test in the rankings response has a classification key."""
        response = client.get('/api/test-rankings?days=30&version=4.21')
        assert response.status_code == 200
        data = response.get_json()
        assert len(data) > 0
        for test in data:
            assert 'classification' in test

    def test_manual_classification_returned(self, client, db):
        """A test with manual_classification returns that value."""
        response = client.get('/api/test-rankings?days=30&version=4.21')
        data = response.get_json()
        test_12345 = next(
            (t for t in data if t['test_name'] == 'OCP-12345'), None
        )
        assert test_12345 is not None
        assert test_12345['classification'] == 'product_bug'

    def test_ai_fallback_classification(self, client, db):
        """A test with only AI analysis returns failure_type."""
        response = client.get('/api/test-rankings?days=30&version=4.21')
        data = response.get_json()
        test_67890 = next(
            (t for t in data if t['test_name'] == 'OCP-67890'), None
        )
        assert test_67890 is not None
        assert test_67890['classification'] == 'transient'

    def test_no_classification_returns_none(self, client, db):
        """A test with no classification returns None."""
        response = client.get('/api/test-rankings?days=30&version=4.21')
        data = response.get_json()
        test_11111 = next(
            (t for t in data if t['test_name'] == 'OCP-11111'), None
        )
        assert test_11111 is not None
        assert test_11111['classification'] is None

    def test_manual_overrides_ai(self, client, db):
        """manual_classification takes precedence over AI failure_type."""
        response = client.get('/api/test-rankings?days=30&version=4.21')
        data = response.get_json()
        test_99999 = next(
            (t for t in data if t['test_name'] == 'OCP-99999'), None
        )
        assert test_99999 is not None
        # Should be automation_bug (manual) not product_bug (AI)
        assert test_99999['classification'] == 'automation_bug'


class TestClassificationGracefulDegradation:
    """Test that classification enrichment degrades gracefully on errors."""

    def test_rankings_return_none_classification_on_db_error(self, client, db):
        """When get_test_classifications raises, all tests get classification=None."""
        with patch.object(
            DashboardDatabase, 'get_test_classifications',
            side_effect=RuntimeError('DB connection lost')
        ):
            response = client.get('/api/test-rankings?days=30&version=4.21')
        assert response.status_code == 200
        data = response.get_json()
        assert len(data) > 0
        for test in data:
            assert 'classification' in test
            assert test['classification'] is None


class TestClassificationBadgeRendering:
    """Test that the frontend renders classification badges correctly."""

    def test_badge_uses_class_colors(self, client):
        """updateTestRankings references classColors for badge styling."""
        response = client.get('/')
        func_body = _extract_update_test_rankings_body(response.data.decode('utf-8'))
        assert 'classColors' in func_body, \
            "updateTestRankings must use classColors for badge colors"
        assert 'classNames' in func_body, \
            "updateTestRankings must use classNames for badge labels"

    def test_badge_renders_for_known_classification(self, client):
        """Badge span is rendered when test.classification is set."""
        response = client.get('/')
        func_body = _extract_update_test_rankings_body(response.data.decode('utf-8'))
        # The badge should be conditional on test.classification existing
        assert 'test.classification' in func_body, \
            "Badge rendering must check test.classification"
        # Badge should be a styled span element
        assert 'border-radius' in func_body, \
            "Badge must be a styled element with border-radius"

    def test_no_badge_without_classification(self, client):
        """When classification is null, no badge span is rendered."""
        response = client.get('/')
        func_body = _extract_update_test_rankings_body(response.data.decode('utf-8'))
        # The badge rendering must be conditional (if test.classification)
        assert 'if (test.classification)' in func_body, \
            "Badge must only render when classification exists"

    def test_unknown_classification_uses_fallback_color(self, client):
        """Unknown classification values use a gray fallback color,
        not a known classification color (negative test per AGENTS.md rule 8)."""
        response = client.get('/')
        func_body = _extract_update_test_rankings_body(response.data.decode('utf-8'))
        # Should have a fallback color for unknown types
        assert '#6b7280' in func_body, \
            "Unknown classification must use fallback gray color #6b7280"

    def test_badge_has_overflow_constraints(self, client):
        """Badge span includes max-width and text-overflow for long values."""
        response = client.get('/')
        func_body = _extract_update_test_rankings_body(response.data.decode('utf-8'))
        assert 'max-width' in func_body, \
            "Badge must have max-width to constrain long labels"
        assert 'text-overflow: ellipsis' in func_body, \
            "Badge must use text-overflow: ellipsis for overflow"

    def test_unknown_classification_humanized(self, client):
        """Unknown classification values are humanized, not shown as raw snake_case
        (negative test per AGENTS.md rule 8)."""
        response = client.get('/')
        func_body = _extract_update_test_rankings_body(response.data.decode('utf-8'))
        # Should replace underscores and capitalize for unknown types
        assert 'replace(/_/g' in func_body, \
            "Unknown classification must have underscores replaced for display"
        assert 'toUpperCase' in func_body, \
            "Unknown classification must be title-cased for display"

    def test_table_has_classification_column(self, client):
        """The test rankings table header includes a Classification column."""
        response = client.get('/')
        html = response.data.decode('utf-8')
        assert '<th>Classification</th>' in html, \
            "Table must have a Classification column header"


class TestGetTestClassificationsDB:
    """Unit tests for DashboardDatabase.get_test_classifications."""

    def test_empty_input(self, db):
        """Empty input returns empty dict."""
        result = db.get_test_classifications([])
        assert result == {}

    def test_manual_classification(self, db):
        """Returns manual_classification when present."""
        result = db.get_test_classifications([('OCP-12345', '4.21')])
        assert result['OCP-12345::4.21'] == 'product_bug'

    def test_ai_classification_fallback(self, db):
        """Returns AI failure_type when no manual classification."""
        result = db.get_test_classifications([('OCP-67890', '4.21')])
        assert result['OCP-67890::4.21'] == 'transient'

    def test_no_classification(self, db):
        """Returns None when no classification exists."""
        result = db.get_test_classifications([('OCP-11111', '4.21')])
        assert result['OCP-11111::4.21'] is None

    def test_manual_overrides_ai(self, db):
        """Manual classification takes precedence over AI."""
        result = db.get_test_classifications([('OCP-99999', '4.21')])
        assert result['OCP-99999::4.21'] == 'automation_bug'

    def test_nonexistent_test(self, db):
        """Non-existent test returns None."""
        result = db.get_test_classifications([('OCP-00000', '4.21')])
        assert result['OCP-00000::4.21'] is None

    def test_multi_chunk_accumulation(self, db):
        """Verify get_test_classifications produces identical results
        when chunk_size forces multiple iterations."""
        pairs = [
            ('OCP-12345', '4.21'),
            ('OCP-67890', '4.21'),
            ('OCP-11111', '4.21'),
            ('OCP-99999', '4.21'),
        ]

        # Baseline: single chunk (default chunk_size=400)
        baseline = db.get_test_classifications(pairs)

        # Multi-chunk: patch chunk_size to 2 so 4 pairs require 2 chunks
        with patch(
            'storage.database._CLASSIFICATION_CHUNK_SIZE', 2
        ):
            multi_chunk = db.get_test_classifications(pairs)

        # Results must be identical regardless of chunking
        assert multi_chunk == baseline
        # Verify all pairs are present
        assert len(multi_chunk) == len(pairs)
        # Verify expected classifications survived chunking
        assert multi_chunk['OCP-12345::4.21'] == 'product_bug'
        assert multi_chunk['OCP-67890::4.21'] == 'transient'
        assert multi_chunk['OCP-11111::4.21'] is None
        assert multi_chunk['OCP-99999::4.21'] == 'automation_bug'

    def test_batch_query_efficiency(self, db):
        """Verify get_test_classifications uses at most 2 queries."""
        pairs = [
            ('OCP-12345', '4.21'),
            ('OCP-67890', '4.21'),
            ('OCP-11111', '4.21'),
            ('OCP-99999', '4.21'),
        ]

        execute_calls = []
        real_conn = db.conn

        class CountingConnection:
            """Wrapper that counts cursor().execute() calls."""

            def __init__(self, conn):
                self._conn = conn

            def cursor(self):
                real_cursor = self._conn.cursor()

                class TrackedCursor:
                    def execute(self_cursor, sql, *args, **kwargs):
                        execute_calls.append(sql)
                        return real_cursor.execute(sql, *args, **kwargs)

                    def fetchall(self_cursor):
                        return real_cursor.fetchall()

                    def fetchone(self_cursor):
                        return real_cursor.fetchone()

                return TrackedCursor()

        db.conn = CountingConnection(real_conn)
        try:
            result = db.get_test_classifications(pairs)
        finally:
            db.conn = real_conn

        assert len(result) == 4
        assert len(execute_calls) <= 2, (
            f"Expected at most 2 queries, got {len(execute_calls)}"
        )

        # Verify returned classifications match expected values
        assert result['OCP-12345::4.21'] == 'product_bug'
        assert result['OCP-67890::4.21'] == 'transient'
        assert result['OCP-11111::4.21'] is None
        assert result['OCP-99999::4.21'] == 'automation_bug'
