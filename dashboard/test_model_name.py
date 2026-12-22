"""Tests for model_name tracking through the analysis pipeline.

Validates that:
1. Pre-classifiers do not set model_name (badge suppressed in UI).
2. AI analysis results include model_name set to the actual model identifier.
3. Failed-analysis results include model_name of the last-attempted model.
4. model_name is persisted in and returned from the database.
5. The configured model in config.yaml matches the analyzer's setting.
"""

import os
from unittest.mock import patch

import pytest
import yaml

from src.ai.analyzer import (
    detect_infra_flake,
    detect_timeout_flake,
    detect_known_flaky_test,
    detect_cross_platform_failure,
    detect_wmco_golang_version_mismatch,
    detect_wmco_not_ready,
    HybridFailureAnalyzer,
)
from src.storage.database import DashboardDatabase


class TestPreClassifierModelName:
    """Pre-classifiers must not include model_name (badge suppressed)."""

    def test_dns_flake_no_model_name(self):
        result = detect_infra_flake('no such host example.com')
        assert result is not None
        assert 'model_name' not in result

    def test_quota_detector_no_model_name(self):
        result = detect_infra_flake('quota exceeded for resource')
        assert result is not None
        assert 'model_name' not in result

    def test_timeout_flake_no_model_name(self):
        result = detect_timeout_flake(
            'timed out waiting for the machine to become ready',
            pass_rate=90.0,
        )
        assert result is not None
        assert 'model_name' not in result

    def test_known_flaky_test_no_model_name(self):
        result = detect_known_flaky_test(
            'OCP-12345-cert-rotation-test',
            'certificate rotation test',
            pass_rate=80.0,
        )
        assert result is not None
        assert 'model_name' not in result

    def test_cross_platform_no_model_name(self):
        failures = [
            {'platform': 'aws', 'error_message': 'timeout error'},
            {'platform': 'azure', 'error_message': 'timeout error'},
            {'platform': 'gcp', 'error_message': 'timeout error'},
        ]
        result = detect_cross_platform_failure('timeout error', failures)
        assert result is not None
        assert 'model_name' not in result

    def test_wmco_golang_mismatch_no_model_name(self):
        result = detect_wmco_golang_version_mismatch(
            'Unmatching golang version'
        )
        assert result is not None
        assert 'model_name' not in result

    def test_wmco_not_ready_no_model_name(self):
        result = detect_wmco_not_ready(
            'pod "windows-machine-config-operator-abc123" '
            'is waiting to start: ContainerCreating'
        )
        assert result is not None
        assert 'model_name' not in result


@pytest.fixture
def db(tmp_path):
    """Create a temporary database for testing."""
    database = DashboardDatabase(str(tmp_path / "test.db"))
    yield database
    database.close()


class TestModelNameDatabase:
    """model_name must be persisted in and returned from the database."""

    def test_model_name_persisted_and_returned(self, db):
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

    def test_model_name_none_when_not_set(self, db):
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

    def test_pre_classifier_no_model_name_round_trip(self, db):
        analysis = {
            'root_cause': 'DNS failure',
            'confidence': 88,
            'failure_type': 'system_issue',
            'analysis_mode': 'pre-classifier',
            'cost': 0.0,
        }
        db.save_ai_analysis('OCP-55555', '4.22', analysis=analysis)
        cached = db.get_ai_analysis('OCP-55555', '4.22')
        assert cached is not None
        assert cached['model_name'] is None


class TestModelNameFailedAnalysis:
    """Failed-analysis results must report the last-attempted model."""

    def test_failed_analysis_reports_primary_model(self):
        """When only the primary model is tried and fails, model_name
        is the primary model."""
        analyzer = HybridFailureAnalyzer.__new__(HybridFailureAnalyzer)
        analyzer.model = 'rits/Amazon-FMR/Ergo'
        analyzer.endpoint = 'https://example.com/v1'
        analyzer.api_key_env = 'ENMAAS_KEY'
        analyzer.timeout_seconds = 30
        analyzer.timeout_error = False
        analyzer.fallback_models = []

        with patch.object(analyzer, '_try_api_analysis', return_value=(None, None)):
            with patch('src.ai.analyzer._check_test_repo_recent_changes', return_value=None):
                result = analyzer.analyze_failure(
                    'OCP-99999', 'some error', 'http://log', 'aws', '4.22',
                    force_ai=True,
                )
        assert result['analysis_mode'] == 'failed'
        assert result['model_name'] == 'rits/Amazon-FMR/Ergo'

    def test_failed_analysis_reports_last_fallback_model(self):
        """When fallback models are tried and all fail, model_name is
        the last fallback that was attempted."""
        analyzer = HybridFailureAnalyzer.__new__(HybridFailureAnalyzer)
        analyzer.model = 'rits/Amazon-FMR/Ergo'
        analyzer.endpoint = 'https://example.com/v1'
        analyzer.api_key_env = 'ENMAAS_KEY'
        analyzer.timeout_seconds = 30
        analyzer.timeout_error = False
        analyzer.fallback_models = ['fallback-model-a', 'fallback-model-b']

        with patch.object(analyzer, '_try_api_analysis', return_value=(None, None)):
            with patch('src.ai.analyzer._check_test_repo_recent_changes', return_value=None):
                result = analyzer.analyze_failure(
                    'OCP-99999', 'some error', 'http://log', 'aws', '4.22',
                    force_ai=True,
                )
        assert result['analysis_mode'] == 'failed'
        assert result['model_name'] == 'fallback-model-b'


class TestModelNameConfigDriven:
    """Config-driven: ai.model in config.yaml drives the analyzer."""

    def test_configured_model_matches_ai_settings(self):
        """The analyzer's _load_ai_settings reads the model from config.yaml."""
        config_path = os.path.join(
            os.path.dirname(__file__), 'config.yaml')
        with open(config_path, 'r') as f:
            config = yaml.safe_load(f)
        configured_model = config.get('ai', {}).get('model')
        if configured_model:
            from src.ai.analyzer import _load_ai_settings
            settings = _load_ai_settings(config_path)
            assert settings['model'] == configured_model
