"""Verify AGENTS.md "OpenShift manifest reference" rule references both
SAML_AUTHENTICATION.md and POC README.

The rule must guide agents to check both the oauth-proxy sidecar docs
and the POC README when modifying deployment manifests, so that
deployment-level changes are documented in the same commit.
"""

import os
import re


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')


def _extract_rule():
    """Extract the "OpenShift manifest reference" rule from AGENTS.md.

    The rule is located by title, not by number: rule numbers shift when
    other rules are added ahead of it.
    """
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    match = re.search(
        r'^\d+\.\s+\*\*OpenShift manifest reference\.\*\*(.+?)(?=^\d+\.\s|\Z)',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, (
        'AGENTS.md rule "OpenShift manifest reference" not found')
    return match.group(0)


class TestAgentsMdPocReadmeRule:
    """Verify AGENTS.md OpenShift manifest reference rule covers POC README."""

    def test_mentions_saml_authentication(self):
        """Rule must reference docs/SAML_AUTHENTICATION.md."""
        rule_text = _extract_rule()
        assert 'SAML_AUTHENTICATION.md' in rule_text

    def test_mentions_poc_readme(self):
        """Rule must reference the POC README for deployment-level changes."""
        rule_text = _extract_rule()
        assert 'dashboard/openshift/poc/README.md' in rule_text

    def test_mentions_deployment_level_config(self):
        """Rule must mention deployment-level configuration examples."""
        rule_text = _extract_rule()
        # Normalize whitespace so phrases split across lines are matched.
        normalized = ' '.join(rule_text.lower().split())
        assert 'strategy' in normalized
        assert 'replicas' in normalized
        assert 'resource constraints' in normalized
        assert 'volume mounts' in normalized
