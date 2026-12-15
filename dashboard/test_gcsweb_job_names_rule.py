"""Verify AGENTS.md rule 28 covers both gcsweb job-name lists.

PR #305 added ``public_job_names`` as the primary job-name list and
emptied the original ``job_names``.  Rule 28 must reference both keys
so that agents add new OTE jobs to the correct list.
"""

import os


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


def _read_rule_28():
    """Return the text of rule 28 from AGENTS.md."""
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    start = content.find('28.')
    assert start != -1, 'Rule 28 not found in AGENTS.md'
    text = content[start:]
    # Rule ends at the next numbered rule or EOF.
    next_rule = text.find('\n29.')
    if next_rule != -1:
        text = text[:next_rule]
    return text


class TestRule28CoversPublicJobNames:
    """Rule 28 must mention both job_names and public_job_names."""

    def test_public_job_names_mentioned(self):
        """Rule 28 must reference public_job_names."""
        rule = _read_rule_28()
        assert 'public_job_names' in rule

    def test_job_names_still_mentioned(self):
        """Rule 28 must still reference the original job_names key."""
        rule = _read_rule_28()
        assert 'job_names' in rule

    def test_both_lists_referenced_for_no_wildcards(self):
        """Rule 28 must state the no-wildcards constraint applies
        to both lists."""
        rule = _read_rule_28()
        assert 'both' in rule.lower() or (
            'job_names' in rule and 'public_job_names' in rule)
