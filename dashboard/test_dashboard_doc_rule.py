"""Verify AGENTS.md includes dashboard feature documentation rule.

This test ensures the AGENTS.md "Dashboard feature documentation" rule
instructs agents to update all three user-facing dashboard doc files
(USER_GUIDE.md, QUICKSTART.md, README.md) and to document every discrete
value and its meaning when adding user-visible features (see issue #318).
"""

import os
import re


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


def _extract_rule():
    """Extract the "Dashboard feature documentation" rule from AGENTS.md.

    The rule is located by title, not by number: rule numbers shift when
    other rules are added ahead of it.
    """
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    match = re.search(
        r'^\d+\.\s+\*\*Dashboard feature documentation\.\*\*(.+?)'
        r'(?=^\d+\.\s|\Z)',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, (
        'AGENTS.md rule "Dashboard feature documentation" not found')
    return match.group(0)


class TestAgentsMdDashboardDocRule:
    """Verify the dashboard feature documentation rule content."""

    def test_rule_exists(self):
        """Rule titled 'Dashboard feature documentation' must exist."""
        _extract_rule()

    def test_all_three_doc_files_referenced(self):
        """Rule must reference all three user-facing dashboard doc files."""
        rule = _extract_rule()
        assert 'USER_GUIDE.md' in rule
        assert 'QUICKSTART.md' in rule
        assert 'README.md' in rule

    def test_value_meaning_requirement(self):
        """Rule must require documenting every value and its meaning."""
        rule = _extract_rule()
        assert 'every value and its meaning' in rule

    def test_not_just_mention_by_name(self):
        """Rule must warn against just mentioning features by name."""
        rule = _extract_rule()
        assert 'do not just mention the feature by name' in rule

    def test_grep_verification_step(self):
        """Rule must require grep-based verification before committing."""
        rule = _extract_rule()
        assert 'grep -n' in rule

    def test_discrete_states_examples(self):
        """Rule must list examples of discrete values/states."""
        rule = _extract_rule()
        assert 'classification types' in rule
        assert 'status labels' in rule
        assert 'filter options' in rule

    def test_user_visible_scope(self):
        """Rule must scope to user-visible dashboard features."""
        rule = _extract_rule()
        assert 'user-visible' in rule
