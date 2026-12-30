"""Verify AGENTS.md includes vendor-neutral documentation rule.

This test ensures the AGENTS.md "Vendor-neutral documentation" rule
instructs agents to use user-friendly names instead of internal
infrastructure paths, vendor branding, or gateway implementation
names in user-facing documentation, UI strings, and test docstrings
(see issue #333).
"""

import os
import re

import yaml


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')
CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'config.yaml')


def _extract_rule():
    """Extract the "Vendor-neutral documentation" rule from AGENTS.md.

    The rule is located by title, not by number: rule numbers shift when
    other rules are added ahead of it.
    """
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    match = re.search(
        r'^\d+\.\s+\*\*Vendor-neutral documentation\.\*\*(.+?)'
        r'(?=^\d+\.\s|\Z)',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, (
        'AGENTS.md rule "Vendor-neutral documentation" not found')
    return match.group(0)


class TestAgentsMdVendorNeutralRule:
    """Verify the vendor-neutral documentation rule contains required content."""

    def test_rits_paths_referenced(self):
        """Rule must reference rits/ infrastructure paths as an example."""
        rule = _extract_rule()
        assert 'rits/' in rule

    def test_vendor_branding_referenced(self):
        """Rule must reference vendor-specific branding as something to avoid."""
        rule = _extract_rule()
        assert 'GLM AI' in rule

    def test_gateway_names_referenced(self):
        """Rule must reference gateway implementation names as something to avoid."""
        rule = _extract_rule()
        assert 'enMaas' in rule

    def test_user_friendly_names_guidance(self):
        """Rule must instruct using user-friendly names."""
        rule = _extract_rule()
        assert 'user-friendly' in rule or 'vendor-neutral' in rule

    def test_config_values_not_display_names(self):
        """Rule must state config values are routing identifiers, not display names."""
        rule = _extract_rule()
        assert 'ai.model' in rule
        assert 'routing identifier' in rule or 'display name' in rule

    def test_covers_docs_ui_and_docstrings(self):
        """Rule must cover documentation, UI strings, and test docstrings."""
        rule = _extract_rule()
        assert 'documentation' in rule
        assert 'UI string' in rule
        assert 'docstring' in rule

    def test_public_product_name_guidance(self):
        """Rule must instruct deriving names from public product names."""
        rule = _extract_rule()
        assert 'public product name' in rule

    def test_config_model_key_matches_agents_md(self):
        """Rule references ai.model; config must have that key."""
        with open(CONFIG_PATH) as f:
            config = yaml.safe_load(f)
        assert 'ai' in config
        assert 'model' in config['ai']
