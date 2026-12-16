"""Tests for clearing stale classification badges on 100% pass rate tests.

Validates that:
1. Tests with 100% pass rate have classification cleared to None
   even if a historical classification exists in the database.
2. Tests with <100% pass rate retain their classification badge.
"""

import os
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))

from metrics.calculator import MetricsCalculator
from storage.database import DashboardDatabase


@pytest.fixture
def db():
    """Create a temporary database with mixed pass-rate test data."""
    db_fd, db_path = tempfile.mkstemp(suffix='.db')
    database = DashboardDatabase(db_path)

    now = datetime.now()
    yesterday = now - timedelta(days=1)
    two_days_ago = now - timedelta(days=2)

    cursor = database.conn.cursor()

    # Test A: 100% pass rate with a stale manual classification
    for i, ts in enumerate([yesterday, two_days_ago]):
        cursor.execute("""
            INSERT INTO test_results
            (test_name, test_description, status, timestamp,
             duration_seconds, error_message, job_name, build_id,
             version, platform, job_url, manual_classification)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ('OCP-25593', 'Prevent scheduling non Windows workloads',
              'passed', ts.isoformat(), 10.0, None,
              'job-a', f'a-{i}', '5.1', 'aws',
              'http://example.com', 'product_bug'))

    # Test B: 50% pass rate with a classification (should retain badge)
    cursor.execute("""
        INSERT INTO test_results
        (test_name, test_description, status, timestamp,
         duration_seconds, error_message, job_name, build_id,
         version, platform, job_url, manual_classification)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, ('OCP-28632', 'Windows and Linux east west network',
          'failed', yesterday.isoformat(), 10.0, 'timeout',
          'job-b', 'b-0', '5.1', 'aws',
          'http://example.com', 'transient'))
    cursor.execute("""
        INSERT INTO test_results
        (test_name, test_description, status, timestamp,
         duration_seconds, error_message, job_name, build_id,
         version, platform, job_url, manual_classification)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, ('OCP-28632', 'Windows and Linux east west network',
          'passed', two_days_ago.isoformat(), 10.0, None,
          'job-b', 'b-1', '5.1', 'aws',
          'http://example.com', 'transient'))

    # Test C: 100% pass rate with AI analysis classification (no manual)
    for i, ts in enumerate([yesterday, two_days_ago]):
        cursor.execute("""
            INSERT INTO test_results
            (test_name, test_description, status, timestamp,
             duration_seconds, error_message, job_name, build_id,
             version, platform, job_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ('OCP-32554', 'wmco run in a pod with HostNetwork',
              'passed', ts.isoformat(), 10.0, None,
              'job-c', f'c-{i}', '5.1', 'aws',
              'http://example.com'))
    cursor.execute("""
        INSERT INTO ai_analyses
        (test_name, version, platform, analysis_date, failure_type,
         root_cause, confidence)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, ('OCP-32554', '5.1', 'aws', two_days_ago.isoformat(),
          'automation_bug', 'Old flake', 70))

    database.conn.commit()

    yield database

    database.conn.close()
    os.close(db_fd)
    os.unlink(db_path)


class TestStaleClassificationBadge:
    """Tests with 100% pass rate must not show stale classification badges."""

    def test_no_classification_badge_on_100_percent_pass_rate(self, db):
        """A test with 100% pass rate and a stale manual classification
        should have classification cleared to None."""
        calc = MetricsCalculator(db)
        rankings = calc.get_test_rankings(days=30, version='5.1', limit=50)
        test_25593 = next(
            (t for t in rankings if t['test_name'] == 'OCP-25593'), None
        )
        assert test_25593 is not None, "OCP-25593 should appear in rankings"
        assert test_25593['pass_rate'] == 100.0
        assert test_25593['classification'] is None, \
            "100% pass rate test must not show stale classification badge"

    def test_classification_retained_on_failing_test(self, db):
        """A test with <100% pass rate retains its classification badge."""
        calc = MetricsCalculator(db)
        rankings = calc.get_test_rankings(days=30, version='5.1', limit=50)
        test_28632 = next(
            (t for t in rankings if t['test_name'] == 'OCP-28632'), None
        )
        assert test_28632 is not None, "OCP-28632 should appear in rankings"
        assert test_28632['pass_rate'] < 100.0
        assert test_28632['classification'] == 'transient', \
            "Failing test must retain its classification badge"

    def test_ai_classification_cleared_on_100_percent_pass_rate(self, db):
        """A test with 100% pass rate and a stale AI classification
        should also have classification cleared to None."""
        calc = MetricsCalculator(db)
        rankings = calc.get_test_rankings(days=30, version='5.1', limit=50)
        test_32554 = next(
            (t for t in rankings if t['test_name'] == 'OCP-32554'), None
        )
        assert test_32554 is not None, "OCP-32554 should appear in rankings"
        assert test_32554['pass_rate'] == 100.0
        assert test_32554['classification'] is None, \
            "100% pass rate test must not show stale AI classification badge"
