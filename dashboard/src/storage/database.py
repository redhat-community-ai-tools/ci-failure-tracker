"""
SQLite database for storing historical test results and metrics
"""

import logging
import re
import sqlite3
from datetime import datetime
from typing import List, Dict, Any, Optional
from pathlib import Path

from collectors.base import JobRun, TestResult

logger = logging.getLogger(__name__)

# Explicit Polarion IDs like "OCP-60944" or "OCP-60944:author:desc".
# The trailing \b rejects adjacent IDs such as "OCP-609440".
_EXPLICIT_OCP_ID = re.compile(r'OCP-(\d{5})\b')
# OTE metadata convention: Author:<owner>-<metadata>-<priority>-<ID>-<desc>
_PRIORITY_OCP_ID = re.compile(r'-(?:Critical|High|Medium|Low)-(\d{5})-')

# Chunk size for batch classification queries. Keeps parameter count
# under SQLite's SQLITE_MAX_VARIABLE_NUMBER (999 on older builds).
# 400 pairs × 2 params = 800, safely below the limit.
_CLASSIFICATION_CHUNK_SIZE = 400


def _normalized_test_identity(test_name: str) -> Optional[str]:
    """Return the OCP-XXXXX identity of a testcase name, or None.

    Handles explicit ``OCP-XXXXX`` names (with optional suffixes) and
    the OTE metadata convention ``...-<priority>-<ID>-<description>``.
    Names without a Polarion ID return None; adjacent IDs (e.g.
    ``OCP-609440``) do not match.
    """
    match = _EXPLICIT_OCP_ID.search(test_name)
    if match:
        return f'OCP-{match.group(1)}'
    match = _PRIORITY_OCP_ID.search(test_name)
    if match:
        return f'OCP-{match.group(1)}'
    return None


def _annotation_source(test_name: str, annotations: Dict[str, tuple]) -> Optional[str]:
    """Return the stored key whose annotations apply to *test_name*.

    An exact key match is authoritative. Otherwise the repaired name
    and stored raw names are matched through their normalized OCP
    identity, so annotations survive repair when a raw testcase name
    such as ``Author:...-Medium-90117-Test`` is replaced by
    ``OCP-90117``.
    """
    if test_name in annotations:
        return test_name
    identity = _normalized_test_identity(test_name)
    if identity is None:
        return None
    for stored_name in annotations:
        if _normalized_test_identity(stored_name) == identity:
            return stored_name
    return None


class DashboardDatabase:
    """SQLite database for historical test data"""

    def __init__(self, db_path: str):
        """
        Initialize database connection

        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        # Allow SQLite to be used across threads (safe for read-mostly workloads)
        # Use longer timeout to handle concurrent access
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row  # Return rows as dictionaries

        # Try to enable WAL mode for better concurrent access (ignore if fails)
        try:
            self.conn.execute('PRAGMA journal_mode=WAL')
        except sqlite3.OperationalError:
            # WAL mode might fail if database is on read-only filesystem or other constraints
            pass

        self._create_tables()

    def _create_tables(self):
        """Create database schema"""

        cursor = self.conn.cursor()

        # Job runs table - stores overall job statistics
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS job_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_name TEXT NOT NULL,
                build_id TEXT NOT NULL,
                status TEXT NOT NULL,
                timestamp DATETIME NOT NULL,
                duration_seconds REAL,
                version TEXT NOT NULL,
                platform TEXT NOT NULL,
                total_tests INTEGER NOT NULL,
                passed_tests INTEGER NOT NULL,
                failed_tests INTEGER NOT NULL,
                skipped_tests INTEGER NOT NULL,
                pass_rate REAL NOT NULL,
                job_url TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(job_name, build_id)
            )
        """)

        # Test results table - stores individual test results
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS test_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_name TEXT NOT NULL,
                test_description TEXT,
                status TEXT NOT NULL,
                timestamp DATETIME NOT NULL,
                duration_seconds REAL,
                error_message TEXT,
                job_name TEXT NOT NULL,
                build_id TEXT NOT NULL,
                version TEXT NOT NULL,
                platform TEXT NOT NULL,
                job_url TEXT,
                log_url TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(test_name, job_name, build_id)
            )
        """)

        # Snapshot normalization record - written when a build's
        # testcase snapshot is fully replaced by the current collector.
        # A recorded build is complete regardless of whether its rows
        # contain raw testcase names (some testcases have no Polarion
        # ID), so valid snapshots are not refetched every run while
        # old snapshots that still need repair are retried once.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS snapshot_normalization (
                job_name TEXT NOT NULL,
                build_id TEXT NOT NULL,
                PRIMARY KEY (job_name, build_id)
            )
        """)

        # Daily metrics table - pre-aggregated daily statistics
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date DATE NOT NULL,
                version TEXT NOT NULL,
                platform TEXT,
                total_runs INTEGER NOT NULL,
                passed_runs INTEGER NOT NULL,
                failed_runs INTEGER NOT NULL,
                total_tests INTEGER NOT NULL,
                passed_tests INTEGER NOT NULL,
                failed_tests INTEGER NOT NULL,
                overall_pass_rate REAL NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(date, version, platform)
            )
        """)

        # Test metrics table - per-test aggregated statistics
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS test_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_name TEXT NOT NULL,
                date DATE NOT NULL,
                version TEXT NOT NULL,
                platform TEXT,
                total_runs INTEGER NOT NULL,
                passed_runs INTEGER NOT NULL,
                failed_runs INTEGER NOT NULL,
                pass_rate REAL NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(test_name, date, version, platform)
            )
        """)

        # AI analyses table - stores AI-generated failure analyses
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ai_analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_name TEXT NOT NULL,
                version TEXT NOT NULL,
                platform TEXT,
                analysis_date DATETIME NOT NULL,
                root_cause TEXT,
                component TEXT,
                confidence INTEGER,
                failure_type TEXT,
                platform_specific INTEGER,
                affected_platforms TEXT,
                evidence TEXT,
                suggested_action TEXT,
                issue_title TEXT,
                issue_description TEXT,
                analysis_mode TEXT,
                cost REAL,
                error_message_hash TEXT,
                needs_human_review INTEGER,
                review_reason TEXT,
                model_name TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(test_name, version, analysis_date)
            )
        """)

        # Databases created before these columns existed need them added:
        # a cached analysis must carry the same review verdict as the
        # fresh one, and SQLite has no "ADD COLUMN IF NOT EXISTS".
        existing = {
            row[1] for row in
            cursor.execute("PRAGMA table_info(ai_analyses)").fetchall()
        }
        for column, ddl_type in (('needs_human_review', 'INTEGER'),
                                 ('review_reason', 'TEXT'),
                                 ('model_name', 'TEXT')):
            if column not in existing:
                cursor.execute(
                    f"ALTER TABLE ai_analyses ADD COLUMN {column} {ddl_type}"
                )

        # Create indexes for faster queries
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_job_runs_timestamp ON job_runs(timestamp)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_job_runs_version ON job_runs(version)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_test_results_timestamp ON test_results(timestamp)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_test_results_test_name ON test_results(test_name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_test_results_cross_platform ON test_results(test_name, version, status, timestamp)")
        # Correlated test-count updates in the collection path filter on
        # (job_name, build_id); without this index each row full-scans.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_test_results_job_build ON test_results(job_name, build_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_daily_metrics_date ON daily_metrics(date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_test_metrics_test_name ON test_metrics(test_name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ai_analyses_test_name ON ai_analyses(test_name)")

        # Add manual_classification column if it doesn't exist
        try:
            cursor.execute("ALTER TABLE test_results ADD COLUMN manual_classification TEXT")
            cursor.execute("ALTER TABLE test_results ADD COLUMN classified_by TEXT")
            cursor.execute("ALTER TABLE test_results ADD COLUMN classification_timestamp DATETIME")
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Add jira_issue_key column if it doesn't exist
        try:
            cursor.execute("ALTER TABLE test_results ADD COLUMN jira_issue_key TEXT")
        except sqlite3.OperationalError:
            pass

        # Add job_type column if it doesn't exist
        try:
            cursor.execute("ALTER TABLE job_runs ADD COLUMN job_type TEXT DEFAULT 'periodic'")
        except sqlite3.OperationalError:
            pass
        try:
            cursor.execute("ALTER TABLE test_results ADD COLUMN job_type TEXT DEFAULT 'periodic'")
        except sqlite3.OperationalError:
            pass

        # Add operator_version column if it doesn't exist
        try:
            cursor.execute("ALTER TABLE job_runs ADD COLUMN operator_version TEXT")
        except sqlite3.OperationalError:
            pass

        # Add error_message_hash column to ai_analyses if it doesn't exist
        try:
            cursor.execute("ALTER TABLE ai_analyses ADD COLUMN error_message_hash TEXT")
        except sqlite3.OperationalError:
            pass

        # Migrate ai_analyses: make platform nullable and fix UNIQUE constraint
        try:
            cursor.execute("SELECT sql FROM sqlite_master WHERE name='ai_analyses'")
            row = cursor.fetchone()
            if row and 'platform TEXT NOT NULL' in row[0]:
                cursor.execute("ALTER TABLE ai_analyses RENAME TO ai_analyses_old")
                cursor.execute("""
                    CREATE TABLE ai_analyses (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        test_name TEXT NOT NULL,
                        version TEXT NOT NULL,
                        platform TEXT,
                        analysis_date DATETIME NOT NULL,
                        root_cause TEXT,
                        component TEXT,
                        confidence INTEGER,
                        failure_type TEXT,
                        platform_specific INTEGER,
                        affected_platforms TEXT,
                        evidence TEXT,
                        suggested_action TEXT,
                        issue_title TEXT,
                        issue_description TEXT,
                        analysis_mode TEXT,
                        cost REAL,
                        error_message_hash TEXT,
                        needs_human_review INTEGER,
                        review_reason TEXT,
                        model_name TEXT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(test_name, version, analysis_date)
                    )
                """)
                cursor.execute("DROP TABLE ai_analyses_old")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_ai_analyses_test_name ON ai_analyses(test_name)")
                logger.info("Migrated ai_analyses table: platform now nullable, UNIQUE constraint updated")
        except Exception as e:
            logger.warning(f"ai_analyses migration check: {e}")

        self.conn.commit()

    def insert_job_runs(self, job_runs: List[JobRun]) -> int:
        """
        Insert job runs into database

        Args:
            job_runs: List of JobRun objects

        Returns:
            Number of rows inserted
        """
        cursor = self.conn.cursor()
        inserted = 0

        for run in job_runs:
            try:
                cursor.execute("""
                    INSERT OR REPLACE INTO job_runs (
                        job_name, build_id, status, timestamp, duration_seconds,
                        version, platform, total_tests, passed_tests, failed_tests,
                        skipped_tests, pass_rate, job_url, job_type, operator_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    run.job_name,
                    run.build_id,
                    run.status.value,
                    run.timestamp.isoformat(),
                    run.duration_seconds,
                    run.version,
                    run.platform,
                    run.total_tests,
                    run.passed_tests,
                    run.failed_tests,
                    run.skipped_tests,
                    run.pass_rate,
                    run.job_url,
                    getattr(run, 'job_type', None) or 'periodic',
                    getattr(run, 'operator_version', None)
                ))
                inserted += 1
            except sqlite3.IntegrityError:
                # Already exists, skip
                pass

        self.conn.commit()
        return inserted

    def insert_test_results(self, test_results: List[TestResult]) -> int:
        """
        Insert test results into database

        Args:
            test_results: List of TestResult objects

        Returns:
            Number of rows inserted
        """
        cursor = self.conn.cursor()
        inserted = 0

        for result in test_results:
            try:
                cursor.execute("""
                    INSERT OR REPLACE INTO test_results (
                        test_name, test_description, status, timestamp, duration_seconds, error_message,
                        job_name, build_id, version, platform, job_url, log_url, job_type
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    result.test_name,
                    result.test_description,
                    result.status.value,
                    result.timestamp.isoformat(),
                    result.duration_seconds,
                    result.error_message,
                    result.job_name,
                    result.build_id,
                    result.version,
                    result.platform,
                    result.job_url,
                    result.log_url,
                    getattr(result, 'job_type', None) or 'periodic'
                ))
                inserted += 1
            except sqlite3.IntegrityError:
                # Already exists, skip
                pass

        self.conn.commit()
        return inserted

    def replace_collected_builds(
            self, job_runs: List[JobRun],
            test_results: List[TestResult],
            skip_builds: Optional[set] = None) -> tuple:
        """Atomically replace collected build and testcase snapshots.

        Repaired OTE builds can contain raw legacy names whose normalized
        replacements have different unique keys. Delete every collected
        build's old testcase rows before inserting the current snapshot so
        recounts cannot include both forms. Duplicate normalized identities
        keep the worst status, and retained manual/Jira annotations survive.
        Error-status testcases count as failures, matching the collector.

        Builds listed in *skip_builds* (as ``(job_name, build_id)`` tuples)
        are left untouched: collectors use this to keep stored rows and
        counts when a build's test fetch failed, so an empty snapshot
        cannot erase earlier data.
        """
        severity = {
            'unknown': 0,
            'skipped': 1,
            'passed': 2,
            'failed': 3,
            'error': 4,
        }
        deduplicated = {}
        for result in test_results:
            key = (result.job_name, result.build_id, result.test_name)
            current = deduplicated.get(key)
            if current is None:
                deduplicated[key] = result
                continue
            current_severity = severity.get(current.status.value, 0)
            result_severity = severity.get(result.status.value, 0)
            if (result_severity > current_severity
                    or (result_severity == current_severity
                        and not current.error_message
                        and result.error_message)):
                deduplicated[key] = result

        retained_results = list(deduplicated.values())
        results_by_build = {}
        for result in retained_results:
            key = (result.job_name, result.build_id)
            results_by_build.setdefault(key, []).append(result)

        skip_builds = skip_builds or set()
        cursor = self.conn.cursor()
        annotations_by_build = {}
        skipped_builds = 0
        try:
            # Take the write lock before the first annotation read so a
            # concurrent classification or Jira save cannot be overwritten
            # by stale values reinserted from that read.
            if not self.conn.in_transaction:
                cursor.execute("BEGIN IMMEDIATE")
            for run in job_runs:
                key = (run.job_name, run.build_id)
                if key in skip_builds:
                    skipped_builds += 1
                    continue
                results = results_by_build.get(key, [])
                cursor.execute("""
                    SELECT test_name, manual_classification, classified_by,
                           classification_timestamp, jira_issue_key
                    FROM test_results
                    WHERE job_name = ? AND build_id = ?
                """, key)
                annotations_by_build[key] = {
                    row['test_name']: (
                        row['manual_classification'], row['classified_by'],
                        row['classification_timestamp'],
                        row['jira_issue_key'])
                    for row in cursor.fetchall()
                }
                cursor.execute(
                    "DELETE FROM test_results "
                    "WHERE job_name = ? AND build_id = ?", key)

                total_tests = sum(
                    result.status.value != 'skipped' for result in results)
                passed_tests = sum(
                    result.status.value == 'passed' for result in results)
                failed_tests = sum(
                    result.status.value in ('failed', 'error')
                    for result in results)
                skipped_tests = sum(
                    result.status.value == 'skipped' for result in results)
                pass_rate = (
                    passed_tests / total_tests * 100
                    if total_tests else 0.0)

                cursor.execute("""
                    INSERT OR REPLACE INTO job_runs (
                        job_name, build_id, status, timestamp, duration_seconds,
                        version, platform, total_tests, passed_tests,
                        failed_tests, skipped_tests, pass_rate, job_url,
                        job_type, operator_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    run.job_name, run.build_id, run.status.value,
                    run.timestamp.isoformat(), run.duration_seconds,
                    run.version, run.platform, total_tests, passed_tests,
                    failed_tests, skipped_tests, pass_rate, run.job_url,
                    getattr(run, 'job_type', None) or 'periodic',
                    run.operator_version,
                ))

                # Record that this build's snapshot came from the
                # current collector, so raw testcase names (testcases
                # without a Polarion ID) do not mark the build
                # incomplete forever.
                cursor.execute(
                    "INSERT OR REPLACE INTO snapshot_normalization "
                    "(job_name, build_id) VALUES (?, ?)", key)

            for result in retained_results:
                key = (result.job_name, result.build_id)
                if key in skip_builds:
                    continue
                build_annotations = annotations_by_build.get(key, {})
                stored_name = _annotation_source(
                    result.test_name, build_annotations)
                if stored_name is None:
                    annotations = (None, None, None, None)
                else:
                    annotations = build_annotations.get(
                        stored_name, (None, None, None, None))
                cursor.execute("""
                    INSERT OR REPLACE INTO test_results (
                        test_name, test_description, status, timestamp,
                        duration_seconds, error_message, job_name, build_id,
                        version, platform, job_url, log_url, job_type,
                        manual_classification, classified_by,
                        classification_timestamp, jira_issue_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    result.test_name, result.test_description,
                    result.status.value, result.timestamp.isoformat(),
                    result.duration_seconds, result.error_message,
                    result.job_name, result.build_id, result.version,
                    result.platform, result.job_url, result.log_url,
                    getattr(result, 'job_type', None) or 'periodic',
                    *annotations,
                ))

            self.conn.commit()
            skipped_results = sum(
                len(results_by_build.get(key, []))
                for key in skip_builds & results_by_build.keys())
            return (len(job_runs) - skipped_builds,
                    len(retained_results) - skipped_results)
        except Exception:
            self.conn.rollback()
            raise

    def reconcile_build_versions(self, version_for_operator) -> int:
        """Align stored job and testcase versions with operator versions."""
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT job_name, build_id, operator_version, version
            FROM job_runs
            WHERE operator_version IS NOT NULL
        """)
        updates = []
        for row in cursor.fetchall():
            version = version_for_operator(row['operator_version'])
            if version and version != row['version']:
                updates.append((
                    version, row['job_name'], row['build_id']))

        try:
            for version, job_name, build_id in updates:
                cursor.execute("""
                    UPDATE job_runs SET version = ?
                    WHERE job_name = ? AND build_id = ?
                """, (version, job_name, build_id))
                cursor.execute("""
                    UPDATE test_results SET version = ?
                    WHERE job_name = ? AND build_id = ?
                """, (version, job_name, build_id))
            self.conn.commit()
            return len(updates)
        except Exception:
            self.conn.rollback()
            raise

    def delete_job_data_containing(self, markers: List[str]) -> tuple:
        """Permanently delete job and test rows containing a marker.

        Markers are matched as literal substrings with SQLite ``instr``;
        callers cannot inject LIKE wildcards. Returns deleted test and job
        row counts.
        """
        markers = [marker for marker in markers if marker]
        if not markers:
            return 0, 0

        condition = ' OR '.join('instr(job_name, ?) > 0' for _ in markers)
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                f"DELETE FROM test_results WHERE {condition}", markers)
            deleted_tests = cursor.rowcount
            cursor.execute(
                f"DELETE FROM job_runs WHERE {condition}", markers)
            deleted_jobs = cursor.rowcount
            cursor.execute(
                f"DELETE FROM snapshot_normalization WHERE {condition}",
                markers)
            self.conn.commit()
            return deleted_tests, deleted_jobs
        except Exception:
            self.conn.rollback()
            raise

    def get_existing_build_ids(self, job_names: List[str] = None) -> set:
        """Return builds whose retained test collection is complete.

        Older OTE collection stored aggregate JUnit counts before applying
        the suite filter, so some builds have nonzero ``total_tests`` but no
        normalized OCP test rows. Exclude those builds from the incremental
        skip set once so the current collector can repair them. A legitimate
        zero-test build remains complete and is not retried indefinitely.

        Builds recorded in ``snapshot_normalization`` were replaced by the
        current collector and are complete even when their rows keep raw
        testcase names (testcases without a Polarion ID); they are not
        refetched every run.
        """
        cursor = self.conn.cursor()
        query = """
            SELECT jr.job_name, jr.build_id
            FROM job_runs jr
            WHERE (
                jr.total_tests = 0
                OR EXISTS (
                    SELECT 1 FROM snapshot_normalization sn
                    WHERE sn.job_name = jr.job_name
                    AND sn.build_id = jr.build_id
                )
                OR (
                    EXISTS (
                        SELECT 1 FROM test_results tr
                        WHERE tr.job_name = jr.job_name
                        AND tr.build_id = jr.build_id
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM test_results tr
                        WHERE tr.job_name = jr.job_name
                        AND tr.build_id = jr.build_id
                        AND tr.test_name NOT LIKE 'OCP-%'
                    )
                )
            )
        """
        params = []
        if job_names:
            placeholders = ','.join('?' * len(job_names))
            query += f" AND jr.job_name IN ({placeholders})"
            params.extend(job_names)
        cursor.execute(query, params)
        return {(row['job_name'], row['build_id']) for row in cursor.fetchall()}

    def get_daily_pass_rates(
        self,
        start_date: datetime,
        end_date: datetime,
        version: Optional[str] = None,
        platform: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get daily pass rates within date range

        Args:
            start_date: Start date
            end_date: End date
            version: Optional version filter
            platform: Optional platform filter

        Returns:
            List of daily metrics dictionaries
        """
        cursor = self.conn.cursor()

        query = """
            SELECT
                DATE(timestamp) as date,
                version,
                platform,
                COUNT(*) as total_runs,
                SUM(CASE WHEN status = 'passed' THEN 1 ELSE 0 END) as passed_runs,
                CAST(SUM(passed_tests) AS REAL) / SUM(total_tests) * 100 as avg_pass_rate
            FROM job_runs
            WHERE timestamp >= ? AND timestamp <= ?
            AND total_tests >= 10
        """

        params = [start_date.isoformat(), end_date.isoformat()]

        if version:
            query += " AND version = ?"
            params.append(version)

        if platform:
            query += " AND platform = ?"
            params.append(platform)

        query += " GROUP BY DATE(timestamp), version, platform ORDER BY date"

        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]

    def get_test_pass_rates(
        self,
        start_date: datetime,
        end_date: datetime,
        test_name: Optional[str] = None,
        version: Optional[str] = None,
        platform: Optional[str] = None,
        blocklist: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """
        Get per-test pass rates

        Args:
            start_date: Start date
            end_date: End date
            test_name: Optional test name filter
            version: Optional version filter
            platform: Optional platform filter
            blocklist: Optional list of test names to exclude

        Returns:
            List of test metrics dictionaries
        """
        cursor = self.conn.cursor()

        # Constrain the failure-sample subqueries to the requested
        # platform so a platform-filtered row cannot carry sample
        # fields from a different platform. Unfiltered queries keep
        # cross-platform sampling.
        sample_platform_filter = (
            "                 AND tr2.platform = ?\n" if platform else "")

        query = f"""
            SELECT
                test_name,
                MAX(test_description) as test_description,
                version,
                COUNT(*) as total_runs,
                SUM(CASE WHEN status = 'passed' THEN 1 ELSE 0 END) as passed_runs,
                CAST(SUM(CASE WHEN status = 'passed' THEN 1 ELSE 0 END) AS REAL) / COUNT(*) * 100 as pass_rate,
                GROUP_CONCAT(DISTINCT CASE WHEN status IN ('failed', 'error')
                    THEN platform END) as failed_platforms,
                (SELECT error_message FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.status IN ('failed', 'error')
                 AND tr2.error_message IS NOT NULL
{sample_platform_filter}                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as sample_error,
                (SELECT platform FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.status IN ('failed', 'error')
                 AND tr2.error_message IS NOT NULL
{sample_platform_filter}                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as sample_error_platform,
                (SELECT timestamp FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.status IN ('failed', 'error')
                 AND tr2.error_message IS NOT NULL
{sample_platform_filter}                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as sample_error_timestamp,
                (SELECT job_name FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.status IN ('failed', 'error')
                 AND tr2.error_message IS NOT NULL
{sample_platform_filter}                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as sample_error_job_name,
                (SELECT build_id FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.status IN ('failed', 'error')
                 AND tr2.error_message IS NOT NULL
{sample_platform_filter}                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as sample_error_build_id,
                (SELECT job_url FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.status IN ('failed', 'error')
                 AND tr2.error_message IS NOT NULL
{sample_platform_filter}                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as sample_error_job_url,
                (SELECT timestamp FROM test_results tr2
                 WHERE tr2.test_name = test_results.test_name
                 AND tr2.version = test_results.version
                 AND tr2.timestamp >= ?
                 AND tr2.timestamp <= ?
                 ORDER BY tr2.timestamp DESC
                 LIMIT 1) as last_run_timestamp
            FROM test_results
            WHERE timestamp >= ? AND timestamp <= ?
            AND status != 'skipped'
            AND test_name LIKE 'OCP-%'
        """

        params: list = []
        for _ in range(6):
            if platform:
                params.append(platform)
            params.extend([start_date.isoformat(), end_date.isoformat()])
        params.extend([start_date.isoformat(), end_date.isoformat()])
        params.extend([start_date.isoformat(), end_date.isoformat()])

        if test_name:
            query += " AND test_name = ?"
            params.append(test_name)

        if version:
            query += " AND version = ?"
            params.append(version)

        if platform:
            query += " AND platform = ?"
            params.append(platform)

        if blocklist:
            # Exclude exact test ID and colon-delimited variants (e.g., OCP-60944:author:...)
            # but NOT adjacent IDs (e.g., OCP-609440)
            blocklist_conditions = ' AND '.join(
                ["NOT (test_name = ? OR test_name LIKE ?)" for _ in blocklist]
            )
            query += f" AND ({blocklist_conditions})"
            for test_id in blocklist:
                params.extend([test_id, f"{test_id}:%"])

        query += " GROUP BY test_name, version ORDER BY pass_rate ASC"

        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]

    def get_version_comparison(
        self,
        start_date: datetime,
        end_date: datetime
    ) -> List[Dict[str, Any]]:
        """
        Compare pass rates across versions

        Args:
            start_date: Start date
            end_date: End date

        Returns:
            List of version comparison dictionaries
        """
        cursor = self.conn.cursor()

        query = """
            SELECT
                version,
                COUNT(*) as total_runs,
                SUM(CASE WHEN status = 'passed' THEN 1 ELSE 0 END) as passed_runs,
                CAST(SUM(passed_tests) AS REAL) / SUM(total_tests) * 100 as avg_pass_rate,
                AVG(total_tests) as avg_total_tests
            FROM job_runs
            WHERE timestamp >= ? AND timestamp <= ?
            AND total_tests >= 10
            GROUP BY version
            ORDER BY version
        """

        cursor.execute(query, [start_date.isoformat(), end_date.isoformat()])
        return [dict(row) for row in cursor.fetchall()]

    def execute_query(self, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
        """
        Execute a raw SQL query and return results

        Args:
            query: SQL query string
            params: Query parameters tuple

        Returns:
            List of result rows as dictionaries
        """
        cursor = self.conn.cursor()
        cursor.execute(query, params)
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def save_ai_analysis(
        self,
        test_name: str,
        version: str,
        platform: str = None,
        analysis: Dict[str, Any] = None,
        error_message_hash: str = None
    ) -> int:
        """
        Save AI analysis to database (shared across all platforms)

        Args:
            test_name: Test name
            version: OpenShift version
            platform: Platform name (ignored - analysis is shared across platforms)
            analysis: Analysis dictionary with keys like root_cause, component, etc.
            error_message_hash: SHA-256 hash of the error message that triggered
                this analysis, used for cache invalidation when the error changes.

        Returns:
            Number of rows inserted (1 if successful)
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("""
                INSERT OR REPLACE INTO ai_analyses (
                    test_name, version, platform, analysis_date,
                    root_cause, component, confidence, failure_type,
                    platform_specific, affected_platforms, evidence,
                    suggested_action, issue_title, issue_description,
                    analysis_mode, cost, error_message_hash,
                    needs_human_review, review_reason, model_name
                ) VALUES (?, ?, NULL, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                test_name,
                version,
                analysis.get('root_cause'),
                analysis.get('component'),
                analysis.get('confidence', 0),
                analysis.get('failure_type'),
                1 if analysis.get('platform_specific') else 0,
                ','.join(analysis.get('affected_platforms', [])),
                analysis.get('evidence'),
                analysis.get('suggested_action'),
                analysis.get('issue_title'),
                analysis.get('issue_description'),
                analysis.get('analysis_mode'),
                analysis.get('cost', 0.0),
                error_message_hash,
                1 if analysis.get('needs_human_review') else 0,
                analysis.get('review_reason'),
                analysis.get('model_name'),
            ))

            self.conn.commit()
            return 1

        except sqlite3.IntegrityError:
            return 0

    def get_ai_analysis(
        self,
        test_name: str,
        version: str,
        platform: str = None,
        days: int = 30,
        current_error_hash: str = None
    ) -> Optional[Dict[str, Any]]:
        """
        Get most recent AI analysis for a test (shared across all platforms)

        Args:
            test_name: Test name
            version: OpenShift version
            platform: Platform name (ignored - analysis is shared across platforms)
            days: How many days back to look
            current_error_hash: SHA-256 hash of the current error message.
                When provided, if the cached analysis was generated from a
                different error message (different hash), returns None to
                force re-analysis.

        Returns:
            Analysis dictionary or None if not found or stale
        """
        cursor = self.conn.cursor()

        cursor.execute("""
            SELECT * FROM ai_analyses
            WHERE test_name = ?
            AND version = ?
            AND analysis_date >= datetime('now', ? || ' days')
            AND (analysis_mode IS NULL OR analysis_mode != 'failed')
            ORDER BY analysis_date DESC
            LIMIT 1
        """, (test_name, version, f'-{days}'))

        row = cursor.fetchone()
        if row:
            analysis = dict(row)

            # Invalidate cache when error message has changed
            if current_error_hash and analysis.get('error_message_hash'):
                if analysis['error_message_hash'] != current_error_hash:
                    return None

            # Convert affected_platforms back to list
            if analysis.get('affected_platforms'):
                analysis['affected_platforms'] = analysis['affected_platforms'].split(',')
            # Convert platform_specific back to boolean
            analysis['platform_specific'] = bool(analysis.get('platform_specific'))
            # The review verdict must survive the cache round-trip: a
            # cached analysis has to answer the same as a fresh one.
            analysis['needs_human_review'] = bool(
                analysis.get('needs_human_review'))
            if not analysis.get('review_reason'):
                analysis.pop('review_reason', None)
            return analysis
        return None

    def get_test_classifications(
        self,
        test_names_versions: List[tuple]
    ) -> Dict[str, Optional[str]]:
        """
        Get the most recent classification for each (test_name, version) pair.

        Prefers manual_classification from test_results; falls back to
        failure_type from ai_analyses.

        Uses batch queries with chunking to stay under SQLite
        parameter limits. Each chunk produces up to 2 queries (one
        for manual classifications, one for AI fallback), so total
        query count scales with input size.

        Args:
            test_names_versions: List of (test_name, version) tuples

        Returns:
            Dict mapping 'test_name::version' to classification string or None
        """
        if not test_names_versions:
            return {}

        cursor = self.conn.cursor()
        result = {
            f"{test_name}::{version}": None
            for test_name, version in test_names_versions
        }

        chunk_size = _CLASSIFICATION_CHUNK_SIZE

        manual_found = set()

        # Batch query 1: manual classifications from test_results
        for i in range(0, len(test_names_versions), chunk_size):
            chunk = test_names_versions[i:i + chunk_size]
            placeholders = ','.join(['(?,?)'] * len(chunk))
            batch_params = [v for pair in chunk for v in pair]

            cursor.execute(f"""
                SELECT test_name, version, manual_classification
                FROM (
                    SELECT test_name, version, manual_classification,
                           ROW_NUMBER() OVER (
                               PARTITION BY test_name, version
                               ORDER BY timestamp DESC
                           ) AS rn
                    FROM test_results
                    WHERE (test_name, version) IN (VALUES {placeholders})
                    AND manual_classification IS NOT NULL
                )
                WHERE rn = 1
            """, batch_params)

            for row in cursor.fetchall():
                key = f"{row['test_name']}::{row['version']}"
                if row['manual_classification']:
                    result[key] = row['manual_classification']
                    manual_found.add((row['test_name'], row['version']))

        # Batch query 2: AI classifications for remaining pairs
        remaining = [
            pair for pair in test_names_versions
            if pair not in manual_found
        ]
        for i in range(0, len(remaining), chunk_size):
            chunk = remaining[i:i + chunk_size]
            placeholders = ','.join(['(?,?)'] * len(chunk))
            batch_params = [v for pair in chunk for v in pair]

            cursor.execute(f"""
                SELECT test_name, version, failure_type
                FROM (
                    SELECT test_name, version, failure_type,
                           ROW_NUMBER() OVER (
                               PARTITION BY test_name, version
                               ORDER BY analysis_date DESC
                           ) AS rn
                    FROM ai_analyses
                    WHERE (test_name, version)
                        IN (VALUES {placeholders})
                    AND failure_type IS NOT NULL
                )
                WHERE rn = 1
            """, batch_params)

            for row in cursor.fetchall():
                key = f"{row['test_name']}::{row['version']}"
                if row['failure_type']:
                    result[key] = row['failure_type']

        return result

    def save_manual_classification(
        self,
        test_name: str,
        version: str,
        platform: str = None,
        classification: str = None,
        classified_by: str = 'user'
    ) -> int:
        """
        Save manual classification for a test failure (applies to ALL platforms)

        Args:
            test_name: Test name
            version: OpenShift version
            platform: Platform name (ignored - classification applies to all platforms)
            classification: Classification (product_bug, automation_bug, system_issue, transient, to_investigate)
            classified_by: Who classified it (default: 'user')

        Returns:
            Number of rows updated
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("""
                UPDATE test_results
                SET manual_classification = ?,
                    classified_by = ?,
                    classification_timestamp = datetime('now')
                WHERE test_name = ?
                AND version = ?
                AND status IN ('failed', 'error')
            """, (classification, classified_by, test_name, version))

            self.conn.commit()
            return cursor.rowcount

        except Exception as e:
            print(f"Error saving manual classification: {e}")
            return 0

    def save_jira_issue(
        self,
        test_name: str,
        version: str,
        platform: str = None,
        jira_issue_key: str = None
    ) -> int:
        """
        Save Jira issue key for a test failure (applies to ALL platforms)

        Args:
            test_name: Test name
            version: OpenShift version
            platform: Platform name (ignored - Jira issue applies to all platforms)
            jira_issue_key: Jira issue key (e.g., WINC-1866)

        Returns:
            Number of rows updated
        """
        cursor = self.conn.cursor()

        try:
            # Log for debugging
            print(f"Saving Jira issue: {jira_issue_key} for test={test_name}, version={version} (all platforms)")

            cursor.execute("""
                UPDATE test_results
                SET jira_issue_key = ?
                WHERE test_name = ?
                AND version = ?
                AND status IN ('failed', 'error')
            """, (jira_issue_key, test_name, version))

            self.conn.commit()
            rows_updated = cursor.rowcount
            print(f"Updated {rows_updated} rows with Jira issue key {jira_issue_key}")
            return rows_updated

        except Exception as e:
            print(f"Error saving Jira issue key: {e}")
            return 0

    def get_analysis_stats(self) -> Dict[str, Any]:
        """
        Get statistics about AI analyses

        Returns:
            Dictionary with analysis statistics
        """
        cursor = self.conn.cursor()

        cursor.execute("""
            SELECT
                COUNT(*) as total_analyses,
                SUM(CASE WHEN analysis_mode = 'local-claude-code' THEN 1 ELSE 0 END) as local_count,
                SUM(CASE WHEN analysis_mode IN (
                    'anthropic-api', 'vertex-ai', 'glm-ai'
                ) THEN 1 ELSE 0 END) as api_count,
                SUM(cost) as total_cost
            FROM ai_analyses
        """)

        row = cursor.fetchone()
        if row:
            stats = dict(row)
            # The enMaas gateway costs nothing per analysis.
            stats['savings'] = 0.0
            return stats

        return {
            'total_analyses': 0,
            'local_count': 0,
            'api_count': 0,
            'total_cost': 0.0,
            'savings': 0.0
        }

    def get_affected_platforms(
        self,
        test_name: str,
        version: str,
        days: int = 7
    ) -> List[str]:
        """
        Get all platforms where a test has failed

        Args:
            test_name: Test name
            version: OpenShift version
            days: How many days back to look

        Returns:
            List of platform names
        """
        cursor = self.conn.cursor()

        cursor.execute("""
            SELECT DISTINCT platform
            FROM test_results
            WHERE test_name = ?
            AND version = ?
            AND status IN ('failed', 'error')
            AND timestamp >= datetime('now', ? || ' days')
            ORDER BY platform
        """, (test_name, version, f'-{days}'))

        return [row[0] for row in cursor.fetchall()]

    def get_recent_failures_by_platform(
        self,
        test_name: str,
        version: str,
        days: int = 7,
    ) -> List[Dict[str, str]]:
        """Get the most recent failure per platform for a test.

        Used by the cross-platform failure correlation pre-classifier
        to detect when the same error appears across multiple
        platforms.

        Args:
            test_name: Test name (e.g. OCP-42204)
            version: OpenShift version
            days: How many days back to look

        Returns:
            List of dicts with 'platform' and 'error_message' keys,
            one entry per platform (most recent failure).
        """
        cursor = self.conn.cursor()

        cursor.execute("""
            SELECT platform, error_message, timestamp
            FROM test_results
            WHERE test_name = ?
            AND version = ?
            AND status IN ('failed', 'error')
            AND error_message IS NOT NULL
            AND error_message != ''
            AND timestamp >= datetime('now', ? || ' days')
            ORDER BY timestamp DESC
        """, (test_name, version, f'-{days}'))

        seen = set()
        results = []
        for row in cursor.fetchall():
            platform = row[0]
            if platform not in seen:
                seen.add(platform)
                results.append({
                    'platform': platform,
                    'error_message': row[1],
                })
        return results

    def get_build_health(self, version=None, days=30,
                         excluded_job_keywords=None, excluded_test_ids=None):
        """Get build health summary grouped by operator (WMCO) version.

        Returns per-platform pass/fail breakdown for each operator version,
        including the OCP version each run belongs to.  Only job runs that
        have a non-null operator_version are included.

        Excludes:
        - Jobs with excluded keywords in their name (e.g., "proxy", "disconnected")
        - Runs that failed ONLY due to excluded test IDs (known infrastructure issues)

        Args:
            version: Optional OCP version filter (e.g. "4.22")
            days: Number of days to look back
            excluded_job_keywords: Optional list of substrings. Job names
                containing any of these keywords (case-insensitive) are
                excluded from the results.
            excluded_test_ids: List of test IDs to exclude (runs failing only these tests are treated as passed)

        Returns:
            List of dicts with keys: operator_version, version (OCP),
            platform, total_runs, passed_runs, failed_runs
        """
        excluded_test_ids = excluded_test_ids or []

        cursor = self.conn.cursor()

        # First, get all individual runs
        query = """
            SELECT
                operator_version,
                version,
                platform,
                job_name,
                build_id,
                status,
                timestamp
            FROM job_runs
            WHERE operator_version IS NOT NULL
            AND timestamp >= datetime('now', ? || ' days')
        """
        params = [f'-{days}']

        if excluded_job_keywords:
            for keyword in excluded_job_keywords:
                query += " AND LOWER(job_name) NOT LIKE ?"
                params.append(f'%{keyword.lower()}%')

        if version:
            query += " AND version = ?"
            params.append(version)

        query += " ORDER BY operator_version DESC, platform"

        cursor.execute(query, params)
        runs = [dict(row) for row in cursor.fetchall()]

        # Batch lookup of failed tests to avoid N+1 queries
        # This is needed both for excluding incomplete runs and for checking excluded test IDs
        failed_run_keys = [(run['job_name'], run['build_id'])
                          for run in runs if run['status'] != 'passed']

        failed_tests_by_run = {}
        if failed_run_keys:
            # Build query with placeholders for all (job_name, build_id) pairs
            placeholders = ','.join(['(?,?)'] * len(failed_run_keys))
            batch_params = [item for pair in failed_run_keys for item in pair]

            cursor.execute(f"""
                SELECT job_name, build_id, test_name
                FROM test_results
                WHERE (job_name, build_id) IN (VALUES {placeholders})
                AND status IN ('failed', 'error')
            """, batch_params)

            # Group results by (job_name, build_id)
            for row in cursor.fetchall():
                key = (row['job_name'], row['build_id'])
                if key not in failed_tests_by_run:
                    failed_tests_by_run[key] = []
                failed_tests_by_run[key].append(row['test_name'])

        # Post-process to exclude runs that failed only due to excluded tests
        # Also skip failed runs with no test results (incomplete data)
        processed_runs = []
        for run in runs:
            status = run['status']
            excluded_found = set()
            if status != 'passed':
                run_key = (run['job_name'], run['build_id'])
                failed_tests = failed_tests_by_run.get(run_key, [])

                # Skip failed runs with no test results (incomplete/corrupted data)
                if not failed_tests:
                    continue

                # Check if this run failed only due to excluded tests
                if excluded_test_ids:
                    # Use prefix matching: test names can have suffixes (e.g., OCP-65980:author:...)
                    for test in failed_tests:
                        for exc_id in excluded_test_ids:
                            if test.startswith(exc_id):
                                excluded_found.add(exc_id)
                    if all(
                        any(test.startswith(exc_id) for exc_id in excluded_test_ids)
                        for test in failed_tests
                    ):
                        # Treat as passed for releasability purposes
                        status = 'passed'

            processed_runs.append({
                **run,
                'processed_status': status,
                'known_issue_tests': excluded_found,
            })

        # Now aggregate the processed runs
        aggregated = {}
        for run in processed_runs:
            key = (run['operator_version'], run['version'], run['platform'])
            if key not in aggregated:
                aggregated[key] = {
                    'operator_version': run['operator_version'],
                    'version': run['version'],
                    'platform': run['platform'],
                    'total_runs': 0,
                    'passed_runs': 0,
                    'failed_runs': 0,
                    'first_seen': None,
                    'last_seen': None,
                    'known_issue_tests': set(),
                }

            entry = aggregated[key]
            entry['total_runs'] += 1
            if run['processed_status'] == 'passed':
                entry['passed_runs'] += 1
            else:
                entry['failed_runs'] += 1

            # Track known-issue tests encountered in this platform
            entry['known_issue_tests'].update(run.get('known_issue_tests', set()))

            # Track first_seen and last_seen
            ts = run['timestamp']
            if entry['first_seen'] is None or ts < entry['first_seen']:
                entry['first_seen'] = ts
            if entry['last_seen'] is None or ts > entry['last_seen']:
                entry['last_seen'] = ts

        # Convert to list and sort
        result = list(aggregated.values())
        # Convert known_issue_tests sets to sorted lists for serialisation
        for entry in result:
            entry['known_issue_tests'] = sorted(entry['known_issue_tests'])
        result.sort(key=lambda x: (x['operator_version'], x['platform']), reverse=True)

        return result

    def get_build_health_details(self, operator_version, platform, version=None,
                                    days=30, excluded_job_keywords=None,
                                    excluded_test_ids=None):
        """Get per-run details for a specific operator version and platform.

        Returns individual job runs with their failed tests and failure
        classification, enabling drill-down from the Build Health summary.

        Args:
            operator_version: Operator (WMCO) version to filter by.
            platform: Platform to filter by.
            version: Optional OCP version filter.
            days: Number of days to look back.
            excluded_job_keywords: Job name substrings to exclude.
            excluded_test_ids: Test IDs whose failures do not block release.

        Returns:
            List of dicts, one per run, with keys: job_name, build_id,
            status, timestamp, job_url, failed_tests (list of dicts with
            test_name and excluded), classification ('real', 'excluded',
            'incomplete', 'passed').
        """
        excluded_test_ids = excluded_test_ids or []

        cursor = self.conn.cursor()

        query = """
            SELECT job_name, build_id, status, timestamp, job_url
            FROM job_runs
            WHERE operator_version = ?
            AND platform = ?
            AND operator_version IS NOT NULL
            AND timestamp >= datetime('now', ? || ' days')
        """
        params = [operator_version, platform, f'-{days}']

        if excluded_job_keywords:
            for keyword in excluded_job_keywords:
                query += " AND LOWER(job_name) NOT LIKE ?"
                params.append(f'%{keyword.lower()}%')

        if version:
            query += " AND version = ?"
            params.append(version)

        query += " ORDER BY timestamp DESC"

        cursor.execute(query, params)
        runs = [dict(row) for row in cursor.fetchall()]

        if not runs:
            return []

        # Batch-fetch failed tests for all non-passed runs
        failed_run_keys = [(r['job_name'], r['build_id'])
                           for r in runs if r['status'] != 'passed']

        failed_tests_by_run = {}
        if failed_run_keys:
            placeholders = ','.join(['(?,?)'] * len(failed_run_keys))
            batch_params = [item for pair in failed_run_keys for item in pair]

            cursor.execute(f"""
                SELECT job_name, build_id, test_name
                FROM test_results
                WHERE (job_name, build_id) IN (VALUES {placeholders})
                AND status IN ('failed', 'error')
            """, batch_params)

            for row in cursor.fetchall():
                key = (row['job_name'], row['build_id'])
                if key not in failed_tests_by_run:
                    failed_tests_by_run[key] = []
                failed_tests_by_run[key].append(row['test_name'])

        # Build result with classification
        result = []
        for run in runs:
            run_key = (run['job_name'], run['build_id'])
            entry = {
                'job_name': run['job_name'],
                'build_id': run['build_id'],
                'status': run['status'],
                'timestamp': run['timestamp'],
                'job_url': run['job_url'],
                'failed_tests': [],
                'classification': 'passed',
            }

            if run['status'] != 'passed':
                failed_tests = failed_tests_by_run.get(run_key, [])

                if not failed_tests:
                    entry['classification'] = 'incomplete'
                else:
                    # Annotate each failed test with exclusion status
                    all_excluded = True
                    for test_name in failed_tests:
                        is_excluded = any(
                            test_name.startswith(exc_id)
                            for exc_id in excluded_test_ids
                        ) if excluded_test_ids else False
                        entry['failed_tests'].append({
                            'test_name': test_name,
                            'excluded': is_excluded,
                        })
                        if not is_excluded:
                            all_excluded = False

                    if all_excluded:
                        entry['classification'] = 'excluded'
                    else:
                        entry['classification'] = 'real'

            result.append(entry)

        return result

    def get_runs_without_operator_version(self):
        """Return job runs that have no operator_version set.

        Returns:
            List of dicts with job_name and build_id for runs where
            operator_version IS NULL.
        """
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT job_name, build_id FROM job_runs WHERE operator_version IS NULL"
        )
        return [dict(row) for row in cursor.fetchall()]

    def update_operator_version(self, job_name, build_id, operator_version):
        """Update operator_version for a specific job run.

        Args:
            job_name: The job name to match.
            build_id: The build ID to match.
            operator_version: The operator version string to set.

        Returns:
            Number of rows updated (0 or 1).
        """
        cursor = self.conn.cursor()
        cursor.execute(
            "UPDATE job_runs SET operator_version = ? WHERE job_name = ? AND build_id = ?",
            (operator_version, job_name, build_id),
        )
        self.conn.commit()
        return cursor.rowcount

    def get_build_health_impact(self, version=None, days=7, threshold=90.0,
                                blocklist=None, excluded_job_keywords=None):
        """Get tests below a pass rate threshold with build impact data.

        Returns per-test aggregation showing which tests are responsible
        for dragging down build health, with platform breakdown and
        failed-build count.

        Args:
            version: OCP version filter
            days: Number of days to look back
            threshold: Pass rate threshold; tests below this are returned
            blocklist: List of test ID prefixes to exclude
            excluded_job_keywords: Job name keywords to exclude
                (e.g. proxy, disconnected)

        Returns:
            List of dicts with keys: test_name, test_description,
            total_runs, passed_runs, failed_runs, pass_rate,
            total_platforms, failed_platforms, failed_platform_list,
            failed_build_count
        """
        cursor = self.conn.cursor()

        query = """
            SELECT
                test_name,
                MAX(test_description) AS test_description,
                COUNT(*) AS total_runs,
                SUM(CASE WHEN status = 'passed' THEN 1 ELSE 0 END)
                    AS passed_runs,
                SUM(CASE WHEN status IN ('failed', 'error')
                    THEN 1 ELSE 0 END) AS failed_runs,
                CAST(SUM(CASE WHEN status = 'passed' THEN 1 ELSE 0 END)
                     AS REAL) / COUNT(*) * 100 AS pass_rate,
                COUNT(DISTINCT platform) AS total_platforms,
                COUNT(DISTINCT CASE WHEN status IN ('failed', 'error')
                      THEN platform END) AS failed_platforms,
                GROUP_CONCAT(DISTINCT CASE WHEN status IN ('failed', 'error')
                             THEN platform END) AS failed_platform_list,
                COUNT(DISTINCT CASE WHEN status IN ('failed', 'error')
                      THEN job_name || '|' || build_id END)
                    AS failed_build_count
            FROM test_results
            WHERE timestamp >= datetime('now', ? || ' days')
              AND status != 'skipped'
              AND test_name LIKE 'OCP-%'
        """
        params: list = [f'-{days}']

        if version:
            query += " AND version = ?"
            params.append(version)

        if excluded_job_keywords:
            for keyword in excluded_job_keywords:
                query += " AND LOWER(job_name) NOT LIKE ?"
                params.append(f'%{keyword.lower()}%')

        if blocklist:
            for test_id in blocklist:
                query += " AND NOT (test_name = ? OR test_name LIKE ?)"
                params.extend([test_id, f"{test_id}:%"])

        query += """
            GROUP BY test_name
            HAVING pass_rate < ?
            ORDER BY pass_rate ASC
        """
        params.append(threshold)

        cursor.execute(query, params)
        results = []
        for row in cursor.fetchall():
            entry = dict(row)
            fpl = entry.get('failed_platform_list')
            entry['failed_platform_list'] = (
                sorted(fpl.split(',')) if fpl else []
            )
            results.append(entry)

        return results

    def close(self):
        """Close database connection"""
        self.conn.close()
