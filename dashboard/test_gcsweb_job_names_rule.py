"""Verify AGENTS.md gcsweb job-names rule covers both config lists.

PR #305 added ``public_job_names`` as the primary job-name list and
emptied the original ``job_names``.  The rule must reference both keys
so that agents add new OTE jobs to the correct list.
"""

import os
import re


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


def _extract_rule():
    """Extract the "No wildcards in gcsweb job names" rule from AGENTS.md.

    The rule is located by title, not by number: rule numbers shift when
    other rules are added ahead of it.
    """
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    match = re.search(
        r'^\d+\.\s+\*\*No wildcards in gcsweb job names\.\*\*(.+?)(?=^\d+\.\s|\Z)',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, (
        'AGENTS.md rule "No wildcards in gcsweb job names" not found')
    return match.group(0)


class TestAgentsMdGcswebJobNamesRule:
    """The gcsweb job-names rule must mention both config lists."""

    def test_public_job_names_mentioned(self):
        """Rule must reference public_job_names."""
        rule = _extract_rule()
        assert 'public_job_names' in rule

    def test_job_names_still_mentioned(self):
        """Rule must still reference the original job_names key."""
        rule = _extract_rule()
        assert re.search(r'(?<!public_)job_names', rule)

    def test_both_lists_referenced_for_no_wildcards(self):
        """Rule must state the no-wildcards constraint applies
        to both lists."""
        rule = _extract_rule()
        assert 'both' in rule.lower() or (
            re.search(r'(?<!public_)job_names', rule)
            and 'public_job_names' in rule)
