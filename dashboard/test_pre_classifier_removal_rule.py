"""Verify AGENTS.md includes the pre-classifier removal scope rule.

This test ensures the AGENTS.md "Pre-classifier removal scope" rule
instructs agents to scope pre-classifier removal as deleting the entire
detection feature — not merely stripping Jira ticket text — when an issue
states that a pre-classifier is no longer relevant (see issue #324).
"""

import os
import re


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


def _extract_rule():
    """Extract the "Pre-classifier removal scope" rule from AGENTS.md.

    The rule is located by title, not by number: rule numbers shift when
    other rules are added ahead of it.
    """
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    match = re.search(
        r'^\d+\.\s+\*\*Pre-classifier removal scope\.\*\*(.+?)'
        r'(?=^\d+\.\s|\Z)',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, (
        'AGENTS.md rule "Pre-classifier removal scope" not found')
    return match.group(0)


class TestAgentsMdPreClassifierRemovalRule:
    """Verify the pre-classifier removal scope rule contains required content."""

    def test_detection_function_referenced(self):
        """Rule must mention removing the detection function."""
        rule = _extract_rule()
        assert 'detection function' in rule

    def test_pattern_constants_referenced(self):
        """Rule must mention removing pattern constants."""
        rule = _extract_rule()
        assert 'pattern constants' in rule

    def test_call_site_referenced(self):
        """Rule must mention removing the call site in analyze_failure."""
        rule = _extract_rule()
        assert 'call site' in rule
        assert 'analyze_failure()' in rule

    def test_not_string_cleanup(self):
        """Rule must distinguish feature removal from string cleanup."""
        rule = _extract_rule()
        assert 'string cleanup' in rule

    def test_jira_ticket_is_label(self):
        """Rule must clarify that Jira tickets are labels, not scope."""
        rule = _extract_rule()
        assert 'label for the feature' in rule

    def test_defer_to_reporter_domain_knowledge(self):
        """Rule must instruct deferring to reporter's domain knowledge."""
        rule = _extract_rule()
        assert 'domain knowledge' in rule

    def test_example_functions_listed(self):
        """Rule must list example pre-classifier functions."""
        rule = _extract_rule()
        assert 'detect_ssh_flake' in rule
        assert 'detect_timeout_flake' in rule
        assert 'detect_known_flaky_test' in rule
