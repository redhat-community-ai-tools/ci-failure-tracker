"""Verify AGENTS.md includes SQLite batch query parameter limit rule.

This test ensures the AGENTS.md "SQLite batch query parameter limits"
rule contains the required keywords so that agents constructing dynamic
IN clauses chunk input to stay under SQLite's SQLITE_MAX_VARIABLE_NUMBER
limit.
"""

import os
import re


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


def _extract_rule():
    """Extract the "SQLite batch query parameter limits" rule from AGENTS.md.

    The rule is located by title, not by number: rule numbers shift when
    other rules are added ahead of it.
    """
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    match = re.search(
        r'^\d+\.\s+\*\*SQLite batch query parameter limits\.\*\*(.+?)(?=^\d+\.\s|\Z)',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, (
        'AGENTS.md rule "SQLite batch query parameter limits" not found')
    return match.group(0)


class TestAgentsMdSqliteParamLimitRule:
    """Verify AGENTS.md contains SQLite batch query parameter limit rule."""

    def test_sqlite_max_variable_number_mentioned(self):
        """Rule must reference SQLITE_MAX_VARIABLE_NUMBER."""
        rule_text = _extract_rule()
        assert 'SQLITE_MAX_VARIABLE_NUMBER' in rule_text

    def test_chunk_mentioned(self):
        """Rule must mention chunking as the mitigation strategy."""
        rule_text = _extract_rule()
        assert 'chunk' in rule_text.lower()

    def test_param_limit_value(self):
        """Rule must specify the 999 parameter limit."""
        rule_text = _extract_rule()
        assert '999' in rule_text

    def test_chunk_size_specified(self):
        """Rule must specify 400 pairs as the chunk size."""
        rule_text = _extract_rule()
        assert '400 pairs' in rule_text

    def test_database_py_reference(self):
        """Rule must reference the established pattern in database.py."""
        rule_text = _extract_rule()
        assert 'database.py' in rule_text
