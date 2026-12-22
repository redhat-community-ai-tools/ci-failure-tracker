"""Verify AGENTS.md includes SQLite batch query parameter limit rule.

This test ensures AGENTS.md rule 15 contains the required keywords so
that agents constructing dynamic IN clauses chunk input to stay under
SQLite's SQLITE_MAX_VARIABLE_NUMBER limit.
"""

import os


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


class TestAgentsMdSqliteParamLimitRule:
    """Verify AGENTS.md contains SQLite batch query parameter limit rule."""

    def _read_agents_md(self):
        with open(AGENTS_MD_PATH) as f:
            return f.read()

    def test_sqlite_max_variable_number_mentioned(self):
        """Rule must reference SQLITE_MAX_VARIABLE_NUMBER."""
        content = self._read_agents_md()
        assert 'SQLITE_MAX_VARIABLE_NUMBER' in content

    def test_chunk_mentioned(self):
        """Rule must mention chunking as the mitigation strategy."""
        content = self._read_agents_md()
        assert 'chunk' in content.lower()

    def test_param_limit_value(self):
        """Rule must specify the 999 parameter limit."""
        content = self._read_agents_md()
        assert '999' in content

    def test_chunk_size_specified(self):
        """Rule must specify 400 pairs as the chunk size."""
        content = self._read_agents_md()
        assert '400 pairs' in content

    def test_database_py_reference(self):
        """Rule must reference the established pattern in database.py."""
        content = self._read_agents_md()
        assert 'database.py' in content
