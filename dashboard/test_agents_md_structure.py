"""Verify AGENTS.md structural integrity.

Guards against numbering collisions when multiple PRs append rules
concurrently (see issue #234).
"""

import os
import re


AGENTS_MD_PATH = os.path.join(os.path.dirname(__file__), '..', 'AGENTS.md')
DASHBOARD_DIR = os.path.dirname(__file__)


def _get_rules_section():
    """Extract the ## Rules section text from AGENTS.md."""
    with open(AGENTS_MD_PATH) as f:
        content = f.read()
    rules_match = re.search(r'^## Rules\s*$', content, re.MULTILINE)
    assert rules_match is not None, '## Rules section not found in AGENTS.md'
    rules_section = content[rules_match.end():]
    next_heading = re.search(r'^#', rules_section, re.MULTILINE)
    if next_heading:
        rules_section = rules_section[:next_heading.start()]
    return rules_section


class TestAgentsMdRuleNumbering:
    """Verify AGENTS.md rules under ## Rules are numbered sequentially."""

    def _get_rule_numbers(self):
        """Extract rule numbers from the ## Rules section of AGENTS.md."""
        rules_section = _get_rules_section()
        # Extract top-level rule numbers (lines starting with digits
        # followed by a dot at the start of a line)
        numbers = [
            int(m.group(1))
            for m in re.finditer(r'^(\d+)\.\s', rules_section, re.MULTILINE)
        ]
        return numbers

    def test_rule_numbers_are_sequential(self):
        """Rule numbers must increase by 1 with no gaps or duplicates."""
        numbers = self._get_rule_numbers()
        assert len(numbers) > 0, 'No numbered rules found in AGENTS.md'
        for i in range(1, len(numbers)):
            assert numbers[i] == numbers[i - 1] + 1, (
                f'Rule numbering not sequential: rule {numbers[i - 1]} '
                f'followed by {numbers[i]}'
            )

    def test_first_rule_starts_at_one(self):
        """The first rule should be numbered 1."""
        numbers = self._get_rule_numbers()
        assert len(numbers) > 0, 'No numbered rules found in AGENTS.md'
        assert numbers[0] == 1, (
            f'First rule should be numbered 1, got {numbers[0]}'
        )

    def test_no_duplicate_rule_numbers(self):
        """No two rules should share the same number."""
        numbers = self._get_rule_numbers()
        duplicates = [n for n in set(numbers) if numbers.count(n) > 1]
        assert len(duplicates) == 0, (
            f'Duplicate rule numbers found: {sorted(duplicates)}'
        )


class TestAgentsMdLintingRule:
    """Verify AGENTS.md rule 7 includes ruff linting step."""

    def _get_rule7_text(self):
        """Extract the text of rule 7 from AGENTS.md."""
        rules_section = _get_rules_section()
        # Match rule 7 up to the next rule number
        match = re.search(
            r'^7\.\s.*?(?=^\d+\.\s|\Z)',
            rules_section,
            re.MULTILINE | re.DOTALL,
        )
        assert match is not None, 'Rule 7 not found in AGENTS.md'
        return match.group(0)

    def test_rule7_includes_ruff_check(self):
        """Rule 7 should instruct agents to run ruff check --select F."""
        rule7 = self._get_rule7_text()
        assert 'ruff check --select F' in rule7, (
            'AGENTS.md rule 7 should include ruff check --select F step'
        )

    def test_ruff_in_requirements(self):
        """ruff must be listed in dashboard/requirements.txt."""
        req_path = os.path.join(DASHBOARD_DIR, 'requirements.txt')
        with open(req_path) as f:
            content = f.read()
        assert re.search(r'^ruff\b', content, re.MULTILINE), (
            'ruff should be listed in dashboard/requirements.txt'
        )


class TestAgentsMdConfigExampleAccuracyRule:
    """Verify AGENTS.md has a rule about preserving config key names in docs."""

    def _get_rule_text(self):
        """Find the Config example accuracy rule in AGENTS.md."""
        rules_section = _get_rules_section()
        match = re.search(
            r'^\d+\.\s+\*\*Config example accuracy\.\*\*.*?(?=^\d+\.\s|\Z)',
            rules_section,
            re.MULTILINE | re.DOTALL,
        )
        return match.group(0) if match else None

    def test_config_example_accuracy_rule_exists(self):
        """AGENTS.md must have a rule about config example accuracy."""
        rule_text = self._get_rule_text()
        assert rule_text is not None, (
            'AGENTS.md must contain a "Config example accuracy" rule'
        )

    def test_rule_mentions_structural_identifiers(self):
        """The rule must explain config keys are structural identifiers."""
        rule_text = self._get_rule_text()
        assert rule_text is not None, (
            'Config example accuracy rule not found in AGENTS.md'
        )
        assert 'structural identifiers' in rule_text, (
            'Config example accuracy rule must state that config keys '
            'are structural identifiers'
        )

    def test_rule_mentions_config_key_verification(self):
        """The rule must require verifying keys match config.yaml."""
        rule_text = self._get_rule_text()
        assert rule_text is not None, (
            'Config example accuracy rule not found in AGENTS.md'
        )
        assert 'config key names' in rule_text.lower(), (
            'Config example accuracy rule must mention verifying '
            'config key names'
        )
