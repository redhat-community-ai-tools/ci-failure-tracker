"""Tests for model_name tracking through the analysis pipeline.

Validates that model_name is included in pre-classifier results,
persisted in the database, and returned from get_ai_analysis.
"""

import os
import tempfile
import yaml

from src.ai.analyzer import (
    detect_infra_flake,
    detect_timeout_flake,
    detect_known_flaky_test,
    detect_cross_platform_failure,
    detect_wmco_golang_version_mismatch,
    detect_wmco_not_ready,
)
from src.storage.database import DashboardDatabase


class TestPreClassifierModelName:
    """Pre-classifiers must include model_name in their result."""

    def test_dns_flake_has_model_name(self):
        result = detect_infra_flake('no such host example.com')
        assert result is not None
        assert result['model_name'] == 'pre-classifier'

    def test_quota_detector_has_model_name(self):
        result = detect_infra_flake('quota exceeded for resource')
        assert result is not None
        assert result['model_name'] == 'pre-classifier'

    def test_timeout_flake_has_model_name(self):
        result = detect_timeout_flake(
            'timed out waiting for the machine to become ready',
            pass_rate=90.0,
        )
        assert result is not None
        assert result['model_name'] == 'pre-classifier'

    def test_known_flaky_test_has_model_name(self):
        result = detect_known_flaky_test(
            'OCP-12345-cert-rotation-test',
            'certificate rotation test',
            pass_rate=80.0,
        )
        assert result is not None
        assert result['model_name'] == 'pre-classifier'

    def test_cross_platform_has_model_name(self):
        failures = [
            {'platform': 'aws', 'error_message': 'timeout error'},
            {'platform': 'azure', 'error_message': 'timeout error'},
            {'platform': 'gcp', 'error_message': 'timeout error'},
        ]
        result = detect_cross_platform_failure('timeout error', failures)
        assert result is not None
        assert result['model_name'] == 'pre-classifier'

    def test_wmco_golang_mismatch_has_model_name(self):
        result = detect_wmco_golang_version_mismatch(
            'Unmatching golang version'
        )
        assert result is not None
        assert result['model_name'] == 'pre-classifier'

    def test_wmco_not_ready_has_model_name(self):
        result = detect_wmco_not_ready(
            'pod "windows-machine-config-operator-abc123" '
            'is waiting to start: ContainerCreating'
        )
        assert result is not None
        assert result['model_name'] == 'pre-classifier'


class TestModelNameDatabase:
    """model_name must be persisted in and returned from the database."""

    def _make_db(self):
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        return DashboardDatabase(path), path

    def test_model_name_persisted_and_returned(self):
        db, path = self._make_db()
        try:
            analysis = {
                'root_cause': 'test root cause',
                'component': 'test-component',
                'confidence': 85,
                'failure_type': 'transient',
                'platform_specific': False,
                'affected_platforms': [],
                'evidence': 'test evidence',
                'suggested_action': 'retry',
                'analysis_mode': 'glm-ai',
                'model_name': 'rits/Amazon-FMR/Ergo',
                'cost': 0.0,
            }
            db.save_ai_analysis('OCP-12345', '4.22', analysis=analysis)
            cached = db.get_ai_analysis('OCP-12345', '4.22')
            assert cached is not None
            assert cached['model_name'] == 'rits/Amazon-FMR/Ergo'
        finally:
            db.close()
            os.unlink(path)

    def test_model_name_none_when_not_set(self):
        db, path = self._make_db()
        try:
            analysis = {
                'root_cause': 'test',
                'confidence': 50,
                'failure_type': 'transient',
                'analysis_mode': 'glm-ai',
            }
            db.save_ai_analysis('OCP-99999', '4.21', analysis=analysis)
            cached = db.get_ai_analysis('OCP-99999', '4.21')
            assert cached is not None
            assert cached['model_name'] is None
        finally:
            db.close()
            os.unlink(path)

    def test_pre_classifier_model_name_round_trip(self):
        db, path = self._make_db()
        try:
            analysis = {
                'root_cause': 'DNS failure',
                'confidence': 88,
                'failure_type': 'system_issue',
                'analysis_mode': 'pre-classifier',
                'model_name': 'pre-classifier',
                'cost': 0.0,
            }
            db.save_ai_analysis('OCP-55555', '4.22', analysis=analysis)
            cached = db.get_ai_analysis('OCP-55555', '4.22')
            assert cached is not None
            assert cached['model_name'] == 'pre-classifier'
        finally:
            db.close()
            os.unlink(path)


class TestModelNameConfigDriven:
    """model_name value must reflect config.yaml's ai.model setting."""

    def test_analyzer_uses_configured_model(self):
        """The analyzer's model attribute comes from config.yaml."""
        config_path = os.path.join(
            os.path.dirname(__file__), 'config.yaml')
        with open(config_path, 'r') as f:
            config = yaml.safe_load(f)
        configured_model = config.get('ai', {}).get('model')
        if configured_model:
            from src.ai.analyzer import _load_ai_settings
            settings = _load_ai_settings(config_path)
            assert settings['model'] == configured_model
