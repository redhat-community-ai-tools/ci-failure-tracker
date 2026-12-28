"""Tests for AI failure analyzer.

Validates pre-classifiers (DNS, quota, cross-platform correlation),
confidence thresholds, is_product_bug derivation, and response parsing.
"""

import json
import os
import yaml

from src.ai import analyzer as analyzer_module
from src.ai.analyzer import (
    detect_infra_flake,
    detect_timeout_flake,
    detect_known_flaky_test,
    detect_cross_platform_failure,
    _error_signature,
    _apply_confidence_review,
    _derive_is_product_bug,
    LOW_CONFIDENCE_THRESHOLD,
    HybridFailureAnalyzer,
    AI_DEFAULT_FALLBACK_MODELS,
    AI_FALLBACK_TIMEOUT_MULTIPLIER,
    AI_MAX_TIMEOUT_SECONDS,
    AI_WORKER_TIMEOUT_BUDGET,
    OFFLINE_CLASSIFIER_MODEL_NAME,
)


class TestDetectTimeoutFlake:
    """Tests for timeout/precondition flake pre-classifier."""

    def test_provisioning_phase_timeout(self):
        """Precondition timeout waiting for Provisioning phase."""
        msg = (
            "Failed to check Windows machine should be in "
            "Provisioning phase and not reconciled after waiting "
            "up to 5 minutes"
        )
        result = detect_timeout_flake(msg, pass_rate=90.0)
        assert result is not None
        assert result['classification'] == 'transient'
        assert result['is_product_bug'] is False
        assert result['pre_classifier'] == 'timeout_flake_detector'

    def test_waiting_up_to_n_minutes(self):
        """Generic 'waiting up to N minutes' with high pass rate."""
        result = detect_timeout_flake(
            "condition not met after waiting up to 10 minutes",
            pass_rate=85.0,
        )
        assert result is not None
        assert result['failure_type'] == 'transient'

    def test_timed_out_waiting_for_node(self):
        """Timeout waiting for node readiness."""
        result = detect_timeout_flake(
            "timed out waiting for node to become ready",
            pass_rate=80.0,
        )
        assert result is not None
        assert result['classification'] == 'transient'

    def test_context_deadline_exceeded(self):
        """Context deadline exceeded pattern."""
        result = detect_timeout_flake(
            "context deadline exceeded", pass_rate=75.0
        )
        assert result is not None
        assert result['pre_classifier'] == 'timeout_flake_detector'

    def test_did_not_become_ready(self):
        """Did not become ready within timeout."""
        result = detect_timeout_flake(
            "pod did not become ready within 5m0s", pass_rate=92.0
        )
        assert result is not None

    def test_low_pass_rate_skips(self):
        """Low pass rate should not pre-classify as transient."""
        result = detect_timeout_flake(
            "timed out waiting for machine to become ready",
            pass_rate=40.0,
        )
        assert result is None

    def test_borderline_pass_rate_classifies(self):
        """66.7% pass rate (2/3 passing) should still pre-classify."""
        result = detect_timeout_flake(
            "Failed to check Windows machine should be in "
            "Provisioning phase and not reconciled after waiting "
            "up to 5 minutes",
            pass_rate=66.7,
        )
        assert result is not None
        assert result['classification'] == 'transient'
        assert 'WINC-1931' not in result['suggested_action']

    def test_cert_rotation_timeout(self):
        """Kubelet CA rotation timeout should match."""
        result = detect_timeout_flake(
            "Windows nodes remained not ready after 10-minute "
            "timeout following kubelet CA certificate rotation",
            pass_rate=75.0,
        )
        assert result is not None
        assert result['classification'] == 'transient'
        assert 'WINC-1931' not in result['suggested_action']

    def test_not_ready_after_minutes(self):
        """Node not ready after N minutes should match."""
        result = detect_timeout_flake(
            "node was not ready after 10-minute timeout",
            pass_rate=80.0,
        )
        assert result is not None

    def test_service_expected_running_got_stopped(self):
        """OCP-84267: service Expected Running Got Stopped during cert rotation."""
        result = detect_timeout_flake(
            'Expected: "Running"\n    Got: "Stopped\\r\\n"',
            pass_rate=75.0,
        )
        assert result is not None
        assert result['classification'] == 'transient'
        assert 'WINC-1931' not in result['suggested_action']

    def test_timed_out_waiting_for_the_condition(self):
        """OCP-84267: 'timed out waiting for the condition' with article."""
        result = detect_timeout_flake(
            "timed out waiting for the condition",
            pass_rate=87.0,
        )
        assert result is not None
        assert result['classification'] == 'transient'
        assert 'WINC-1931' not in result['suggested_action']

    def test_csi_daemonset_not_ready_5m0s(self):
        """OCP-66352: CSI daemonset 'not ready after waiting up to 5m0s'."""
        result = detect_timeout_flake(
            "Windows CSI Driver vmware-vsphere-csi-driver-node-windows "
            "daemonset is not ready after waiting up to 5m0s minutes",
            pass_rate=50.0,
        )
        assert result is not None
        assert result['classification'] == 'transient'
        assert 'WINC-1931' not in result['suggested_action']

    def test_no_pass_rate_skips(self):
        """Missing pass rate should not pre-classify."""
        result = detect_timeout_flake(
            "timed out waiting for node to become ready",
            pass_rate=None,
        )
        assert result is None

    def test_assertion_with_timeout_skips(self):
        """Timeout with assertion failure should fall through to AI."""
        msg = (
            "timed out waiting for condition\n"
            "Expected pod to be running\n"
            "o.Expect(status)"
        )
        result = detect_timeout_flake(msg, pass_rate=90.0)
        assert result is None

    def test_no_timeout_pattern(self):
        """Non-timeout error should not match."""
        result = detect_timeout_flake(
            "pod crashed with OOMKilled", pass_rate=90.0
        )
        assert result is None

    def test_empty_message(self):
        result = detect_timeout_flake("", pass_rate=90.0)
        assert result is None

    def test_none_message(self):
        result = detect_timeout_flake(None, pass_rate=90.0)
        assert result is None

    def test_product_assertion_not_matched(self):
        """Real product assertion with timeout wording should not match
        when assertion patterns are present."""
        msg = (
            "Expected \"Running\"\nGot: \"Stopped\\r\\n\"\n"
            "Unexpected error: unexpected output"
        )
        result = detect_timeout_flake(msg, pass_rate=90.0)
        assert result is None


class TestDetectInfraFlake:
    """Tests for DNS and quota pre-classifiers."""

    def test_dns_no_such_host(self):
        result = detect_infra_flake("dial tcp: lookup foo: no such host")
        assert result is not None
        assert result['classification'] == 'system_issue'
        assert result['pre_classifier'] == 'dns_flake_detector'
        assert result['is_product_bug'] is False

    def test_dns_temporary_failure(self):
        result = detect_infra_flake(
            "Temporary failure in name resolution"
        )
        assert result is not None
        assert result['failure_type'] == 'system_issue'

    def test_quota_exceeded(self):
        result = detect_infra_flake("Error: quota exceeded for project")
        assert result is not None
        assert result['classification'] == 'system_issue'
        assert result['pre_classifier'] == 'quota_detector'

    def test_insufficient_capacity(self):
        result = detect_infra_flake(
            "InsufficientInstanceCapacity: not enough capacity"
        )
        assert result is not None
        assert result['failure_type'] == 'system_issue'

    def test_broad_limit_exceeded_not_matched(self):
        """Generic 'limit exceeded' should not match quota patterns."""
        result = detect_infra_flake("timeout limit exceeded")
        assert result is None

    def test_resource_limit_exceeded_matched(self):
        """Resource-qualified 'limit exceeded' should match."""
        result = detect_infra_flake("cpu limit exceeded for instance")
        assert result is not None
        assert result['pre_classifier'] == 'quota_detector'

    def test_server_misbehaving_without_lookup_not_matched(self):
        """Plain 'server misbehaving' should not match DNS patterns."""
        result = detect_infra_flake("API server misbehaving")
        assert result is None

    def test_server_misbehaving_with_lookup_matched(self):
        """DNS-context 'lookup ... server misbehaving' should match."""
        result = detect_infra_flake(
            "dial tcp: lookup api.cluster on 10.0.0.1:53: server misbehaving"
        )
        assert result is not None
        assert result['pre_classifier'] == 'dns_flake_detector'

    def test_no_infra_pattern(self):
        result = detect_infra_flake("assertion failed: expected 3, got 5")
        assert result is None

    def test_empty_message(self):
        result = detect_infra_flake("")
        assert result is None

    def test_none_message(self):
        result = detect_infra_flake(None)
        assert result is None

    def test_dns_with_assertion_only_in_error_skips(self):
        """DNS only in logs + assertion in error message should skip."""
        msg = "Expected pod to be ready\no.Expect(status)"
        result = detect_infra_flake(msg)
        assert result is None


class TestApplyConfidenceReview:
    """Tests for confidence threshold flagging."""

    def test_low_confidence_flagged(self):
        analysis = {'confidence': 40, 'is_product_bug': False}
        result = _apply_confidence_review(analysis)
        assert result['needs_human_review'] is True
        assert 'Low confidence' in result['review_reason']

    def test_high_confidence_not_flagged(self):
        analysis = {'confidence': 85, 'is_product_bug': False}
        result = _apply_confidence_review(analysis)
        assert result['needs_human_review'] is False

    def test_threshold_boundary_flagged(self):
        analysis = {'confidence': LOW_CONFIDENCE_THRESHOLD - 1}
        result = _apply_confidence_review(analysis)
        assert result['needs_human_review'] is True

    def test_threshold_boundary_not_flagged(self):
        analysis = {'confidence': LOW_CONFIDENCE_THRESHOLD}
        result = _apply_confidence_review(analysis)
        assert result['needs_human_review'] is False

    def test_low_confidence_clears_product_bug(self):
        analysis = {
            'confidence': 30,
            'is_product_bug': True,
        }
        result = _apply_confidence_review(analysis)
        assert result['is_product_bug'] is False
        assert 'Product bug flag cleared' in result['review_reason']

    def test_missing_confidence_treated_as_zero(self):
        analysis = {}
        result = _apply_confidence_review(analysis)
        assert result['needs_human_review'] is True

    def test_preserves_existing_review_reason(self):
        """Existing review_reason should not be overwritten."""
        analysis = {
            'confidence': 30,
            'review_reason': 'AI response could not be parsed as JSON.',
        }
        result = _apply_confidence_review(analysis)
        assert 'AI response could not be parsed as JSON.' in result['review_reason']
        assert 'Low confidence' in result['review_reason']


class TestDeriveIsProductBug:
    """Tests for is_product_bug derivation."""

    def test_product_bug_high_confidence(self):
        analysis = {
            'classification': 'product_bug',
            'confidence': 85,
        }
        result = _derive_is_product_bug(analysis)
        assert result['is_product_bug'] is True

    def test_product_bug_low_confidence(self):
        analysis = {
            'classification': 'product_bug',
            'confidence': 40,
        }
        result = _derive_is_product_bug(analysis)
        assert result['is_product_bug'] is False

    def test_transient_not_product_bug(self):
        analysis = {
            'classification': 'transient',
            'confidence': 95,
        }
        result = _derive_is_product_bug(analysis)
        assert result['is_product_bug'] is False

    def test_system_issue_not_product_bug(self):
        analysis = {
            'classification': 'system_issue',
            'confidence': 90,
        }
        result = _derive_is_product_bug(analysis)
        assert result['is_product_bug'] is False

    def test_automation_bug_not_product_bug(self):
        analysis = {
            'classification': 'automation_bug',
            'confidence': 80,
        }
        result = _derive_is_product_bug(analysis)
        assert result['is_product_bug'] is False

    def test_uses_failure_type_fallback(self):
        analysis = {
            'failure_type': 'product_bug',
            'confidence': 85,
        }
        result = _derive_is_product_bug(analysis)
        assert result['is_product_bug'] is True


class TestParseAnalysisResponse:
    """Tests for AI response JSON parsing."""

    def test_plain_json(self):
        response = json.dumps({
            'root_cause': 'Pod crashed',
            'failure_type': 'product_bug',
            'confidence': 80,
        })
        result = HybridFailureAnalyzer._parse_analysis_response(
            response, 'aws'
        )
        assert result['root_cause'] == 'Pod crashed'
        assert result['classification'] == 'product_bug'

    def test_json_in_code_fence(self):
        response = '```json\n{"root_cause": "DNS fail", "failure_type": "system_issue"}\n```'
        result = HybridFailureAnalyzer._parse_analysis_response(
            response, 'gcp'
        )
        assert result['root_cause'] == 'DNS fail'
        assert result['classification'] == 'system_issue'

    def test_json_in_plain_code_fence(self):
        response = '```\n{"root_cause": "test bug", "failure_type": "automation_bug"}\n```'
        result = HybridFailureAnalyzer._parse_analysis_response(
            response, 'azure'
        )
        assert result['root_cause'] == 'test bug'

    def test_unparseable_response(self):
        response = "I cannot determine the cause of this failure."
        result = HybridFailureAnalyzer._parse_analysis_response(
            response, 'vsphere'
        )
        assert result['classification'] == 'to_investigate'
        assert result['confidence'] == 30
        assert result['needs_human_review'] is True
        assert 'vsphere' in result['affected_platforms']

    def test_empty_response(self):
        result = HybridFailureAnalyzer._parse_analysis_response(
            '', 'aws'
        )
        assert result['classification'] == 'to_investigate'

    def test_classification_mapped_from_failure_type(self):
        response = json.dumps({
            'root_cause': 'Flaky',
            'failure_type': 'transient',
        })
        result = HybridFailureAnalyzer._parse_analysis_response(
            response, 'aws'
        )
        assert result['classification'] == 'transient'


class TestAnalyzeFailureIntegration:
    """Integration tests for the full analyze_failure flow."""

    def test_dns_flake_skips_ai(self):
        """DNS failure should be pre-classified."""
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-99999',
            error_message='dial tcp: lookup api.cluster: no such host',
            log_url='',
            platform='gcp',
            version='4.23',
        )
        assert result['pre_classified'] is True
        assert result['classification'] == 'system_issue'
        assert result['cost'] == 0.0

    def test_quota_flake_skips_ai(self):
        """Quota exceeded should be pre-classified."""
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-88888',
            error_message='QUOTA_EXCEEDED: cpu quota exceeded',
            log_url='',
            platform='gcp',
            version='4.22',
        )
        assert result['pre_classified'] is True
        assert result['classification'] == 'system_issue'
        assert result['pre_classifier'] == 'quota_detector'

    def test_timeout_flake_skips_ai(self):
        """Timeout flake should be pre-classified without GLM AI."""
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-55555',
            error_message=(
                'Failed to check Windows machine should be in '
                'Provisioning phase and not reconciled after '
                'waiting up to 5 minutes'
            ),
            log_url='',
            platform='gcp',
            version='X.Y',
            pass_rate=90.0,
        )
        assert result['pre_classified'] is True
        assert result['classification'] == 'transient'
        assert result['cost'] == 0.0
        assert result['pre_classifier'] == 'timeout_flake_detector'

    def test_timeout_low_pass_rate_falls_through(self, monkeypatch):
        """Timeout with low pass rate should NOT be pre-classified."""
        monkeypatch.delenv('ENMAAS_KEY', raising=False)
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-77777',
            error_message='timed out waiting for machine to become ready',
            log_url='',
            platform='azure',
            version='4.18',
            pass_rate=40.0,
        )
        # Should fall through to GLM AI (which fails without client)
        assert result.get('pre_classified') is not True

    def test_known_flaky_test_skips_ai(self):
        """Cert rotation test with corrupted output caught by test name."""
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-50924',
            error_message='CharChunk corrupted output garbage',
            log_url='',
            platform='vsphere',
            version='5.0',
            pass_rate=60.0,
            test_description='Windows instances react to kubelet CA rotation',
        )
        assert result['pre_classified'] is True
        assert result['pre_classifier'] == 'known_flaky_test_detector'
        assert 'WINC-1931' not in result['suggested_action']
        assert result['cost'] == 0.0

    def test_no_client_returns_failed(self, monkeypatch):
        """Without GLM AI client, non-infra failures return error."""
        monkeypatch.delenv('ENMAAS_KEY', raising=False)
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result['analysis_mode'] == 'failed'
        assert result['needs_human_review'] is True


class TestDetectKnownFlakyTest:
    """Tests for test-name-based pre-classifier."""

    def test_kubelet_ca_rotation(self):
        result = detect_known_flaky_test(
            'OCP-50924',
            'Windows instances react to kubelet CA rotation',
            pass_rate=60.0,
        )
        assert result is not None
        assert result['pre_classifier'] == 'known_flaky_test_detector'
        assert 'WINC-1931' not in result['suggested_action']

    def test_cert_rotation(self):
        result = detect_known_flaky_test(
            'OCP-84267',
            'Certificate rotation test for hybrid overlay',
            pass_rate=75.0,
        )
        assert result is not None
        assert result['pre_classifier'] == 'known_flaky_test_detector'

    def test_ca_rotation(self):
        result = detect_known_flaky_test(
            'OCP-99999',
            'Windows nodes handle CA rotation gracefully',
            pass_rate=80.0,
        )
        assert result is not None

    def test_no_match_normal_test(self):
        result = detect_known_flaky_test(
            'OCP-11111',
            'Windows pod networking basic connectivity',
            pass_rate=90.0,
        )
        assert result is None

    def test_low_pass_rate_still_classified(self):
        """Known flaky tests are classified regardless of pass rate."""
        result = detect_known_flaky_test(
            'OCP-50924',
            'Windows instances react to kubelet CA rotation',
            pass_rate=30.0,
        )
        assert result is not None
        assert result['classification'] == 'transient'

    def test_no_pass_rate_still_classified(self):
        """Known flaky tests are classified even without pass rate."""
        result = detect_known_flaky_test(
            'OCP-50924',
            'Windows instances react to kubelet CA rotation',
            pass_rate=None,
        )
        assert result is not None
        assert result['classification'] == 'transient'

    def test_name_contains_rotation_keyword(self):
        result = detect_known_flaky_test(
            'cert rotation during upgrade',
            '',
            pass_rate=70.0,
        )
        assert result is not None


class TestErrorSignature:
    """Tests for error message signature normalization."""

    def test_normalizes_hex_hashes(self):
        """Same error with different task hashes should match."""
        sig1 = _error_signature(
            'failed to load task: task '
            '1f932614e27f0b7494522ebd25e32aae'
            '3f0ed497dc6b1b3886e23b4aa7d25162 not found'
        )
        sig2 = _error_signature(
            'failed to load task: task '
            'aabbccdd11223344556677889900aabb'
            '11223344556677889900aabb11223344 not found'
        )
        assert sig1 == sig2

    def test_normalizes_ip_addresses(self):
        """Same error with different IPs should match."""
        sig1 = _error_signature('connection to 192.168.1.1 refused')
        sig2 = _error_signature('connection to 10.0.0.5 refused')
        assert sig1 == sig2

    def test_normalizes_uuids(self):
        """Same error with different UUIDs should match."""
        sig1 = _error_signature(
            'pod 12345678-1234-1234-1234-123456789abc failed'
        )
        sig2 = _error_signature(
            'pod aabbccdd-eeff-0011-2233-445566778899 failed'
        )
        assert sig1 == sig2

    def test_different_errors_different_signatures(self):
        """Fundamentally different errors should not match."""
        sig1 = _error_signature('task not found')
        sig2 = _error_signature('pod crashed with OOMKilled')
        assert sig1 != sig2

    def test_empty_message(self):
        assert _error_signature('') == ''

    def test_none_message(self):
        assert _error_signature(None) == ''

    def test_collapses_whitespace(self):
        sig1 = _error_signature('task   not   found')
        sig2 = _error_signature('task not found')
        assert sig1 == sig2

    def test_truncates_at_200_chars(self):
        """Long messages are truncated to focus on error class."""
        prefix = 'error: task not found'
        long_msg = prefix + ' x' * 200
        sig = _error_signature(long_msg)
        assert len(sig) <= 200 + 20  # some slack for normalization


class TestDetectCrossPlatformFailure:
    """Tests for cross-platform failure correlation pre-classifier."""

    def test_same_failure_three_plus_platforms(self):
        """Same failure on 3+ platforms -> Automation Bug signal."""
        hash_a = 'a' * 64
        hash_b = 'b' * 64
        hash_c = 'c' * 64
        hash_d = 'd' * 64
        error = (
            f'failed to load task: no running task found: '
            f'task {hash_a} not found'
        )
        recent_failures = [
            {
                'platform': 'nutanix',
                'error_message': (
                    f'failed to load task: no running task found: '
                    f'task {hash_b} not found'
                ),
            },
            {
                'platform': 'vsphere',
                'error_message': (
                    f'failed to load task: no running task found: '
                    f'task {hash_c} not found'
                ),
            },
            {
                'platform': 'aws',
                'error_message': (
                    f'failed to load task: no running task found: '
                    f'task {hash_d} not found'
                ),
            },
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is not None
        assert result['classification'] == 'automation_bug'
        assert result['is_product_bug'] is False
        assert result['pre_classifier'] == 'cross_platform_detector'
        assert len(result['affected_platforms']) >= 3
        assert result['confidence'] == 88
        assert result['cost'] == 0.0

    def test_four_platforms_all_matching(self):
        """All 4 platforms with same error triggers detection."""
        error = 'connection reset by peer during exec'
        recent_failures = [
            {'platform': 'nutanix', 'error_message': error},
            {'platform': 'vsphere', 'error_message': error},
            {'platform': 'aws', 'error_message': error},
            {'platform': 'azure', 'error_message': error},
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is not None
        assert result['classification'] == 'automation_bug'
        assert set(result['affected_platforms']) == {
            'nutanix', 'vsphere', 'aws', 'azure'
        }

    def test_failure_one_platform_no_override(self):
        """Failure on only 1 platform -> no override."""
        error = 'failed to load task: no running task found'
        recent_failures = [
            {
                'platform': 'nutanix',
                'error_message': 'failed to load task: no running task found',
            },
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is None

    def test_different_errors_no_grouping(self):
        """Different errors across platforms -> no grouping."""
        error = 'failed to load task: no running task found'
        recent_failures = [
            {
                'platform': 'nutanix',
                'error_message': 'failed to load task: no running task found',
            },
            {
                'platform': 'vsphere',
                'error_message': 'pod crashed with OOMKilled',
            },
            {
                'platform': 'aws',
                'error_message': 'connection refused on port 8443',
            },
            {
                'platform': 'azure',
                'error_message': 'timeout waiting for node readiness',
            },
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is None

    def test_two_platforms_below_threshold(self):
        """Same error on 2 platforms (below threshold) -> no trigger."""
        error = 'failed to load task: no running task found'
        recent_failures = [
            {
                'platform': 'aws',
                'error_message': 'failed to load task: no running task found',
            },
            {
                'platform': 'azure',
                'error_message': 'failed to load task: no running task found',
            },
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is None

    def test_empty_recent_failures(self):
        """Empty recent failures list -> no trigger."""
        result = detect_cross_platform_failure('some error', [])
        assert result is None

    def test_none_recent_failures(self):
        """None recent failures -> no trigger."""
        result = detect_cross_platform_failure('some error', None)
        assert result is None

    def test_empty_error_message(self):
        """Empty current error -> no trigger."""
        recent_failures = [
            {'platform': 'aws', 'error_message': 'some error'},
            {'platform': 'azure', 'error_message': 'some error'},
            {'platform': 'gcp', 'error_message': 'some error'},
        ]
        result = detect_cross_platform_failure('', recent_failures)
        assert result is None

    def test_none_error_message(self):
        """None current error -> no trigger."""
        result = detect_cross_platform_failure(None, [
            {'platform': 'aws', 'error_message': 'err'},
        ])
        assert result is None

    def test_mixed_matching_below_threshold(self):
        """2 matching + 1 different -> below threshold."""
        error = 'task handle not stable'
        recent_failures = [
            {'platform': 'aws', 'error_message': 'task handle not stable'},
            {'platform': 'azure', 'error_message': 'task handle not stable'},
            {'platform': 'gcp', 'error_message': 'completely different error'},
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is None

    def test_case_insensitive_platform_names(self):
        """Platform names should be normalized to lowercase."""
        error = 'exec failed: task not found'
        recent_failures = [
            {'platform': 'AWS', 'error_message': 'exec failed: task not found'},
            {'platform': 'Azure', 'error_message': 'exec failed: task not found'},
            {'platform': 'NUTANIX', 'error_message': 'exec failed: task not found'},
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is not None
        assert result['classification'] == 'automation_bug'

    def test_result_fields_complete(self):
        """Verify all expected fields are present in the result."""
        error = 'some recurring error across platforms'
        recent_failures = [
            {'platform': 'aws', 'error_message': error},
            {'platform': 'azure', 'error_message': error},
            {'platform': 'gcp', 'error_message': error},
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is not None
        assert 'root_cause' in result
        assert 'component' in result
        assert 'confidence' in result
        assert 'failure_type' in result
        assert 'classification' in result
        assert 'platform_specific' in result
        assert 'affected_platforms' in result
        assert 'evidence' in result
        assert 'suggested_action' in result
        assert 'issue_title' in result
        assert 'issue_description' in result
        assert result['pre_classified'] is True
        assert result['analysis_mode'] == 'pre-classifier'

    def test_empty_error_messages_in_failures_skipped(self):
        """Failures with empty error messages should not match."""
        error = 'task not found'
        recent_failures = [
            {'platform': 'aws', 'error_message': ''},
            {'platform': 'azure', 'error_message': ''},
            {'platform': 'gcp', 'error_message': ''},
        ]
        result = detect_cross_platform_failure(error, recent_failures)
        assert result is None


class TestAnalyzeFailureForceAI:
    """Tests for force_ai flag that bypasses all pre-classifiers."""

    def test_force_ai_bypasses_timeout_pre_classifier(self, monkeypatch):
        """A timeout-shaped failure must reach GLM when force_ai=True."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': json.dumps({
                    'root_cause': 'Kubelet version mismatch',
                    'component': 'kubelet',
                    'confidence': 90,
                    'failure_type': 'product_bug',
                    'platform_specific': False,
                    'affected_platforms': [],
                    'evidence': 'Version mismatch in logs',
                    'suggested_action': 'Update kubelet',
                    'issue_title': 'Product Bug: kubelet mismatch',
                    'issue_description': 'Kubelet version mismatch',
                }),
            }),
        )

        result = analyzer.analyze_failure(
            test_name='OCP-33612',
            error_message='Expected: "Running"\n    Got: "Stopped"',
            log_url='',
            platform='vsphere',
            version='5.1',
            pass_rate=85.0,
            force_ai=True,
        )

        assert result['analysis_mode'] == 'glm-ai'
        assert result['root_cause'] == 'Kubelet version mismatch'
        assert result.get('pre_classified') is not True

    def test_force_ai_bypasses_dns_pre_classifier(self, monkeypatch):
        """DNS-shaped failure must reach GLM when force_ai=True."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': _sample_glm_response_text(),
            }),
        )

        result = analyzer.analyze_failure(
            test_name='OCP-99999',
            error_message='dial tcp: lookup api.cluster: no such host',
            log_url='',
            platform='gcp',
            version='4.23',
            force_ai=True,
        )

        assert result['analysis_mode'] == 'glm-ai'
        assert result.get('pre_classified') is not True

    def test_force_ai_bypasses_known_flaky_pre_classifier(self, monkeypatch):
        """Known-flaky test must reach GLM when force_ai=True."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': _sample_glm_response_text(),
            }),
        )

        result = analyzer.analyze_failure(
            test_name='OCP-50924',
            error_message='CharChunk corrupted output garbage',
            log_url='',
            platform='vsphere',
            version='5.0',
            pass_rate=60.0,
            test_description='Windows instances react to kubelet CA rotation',
            force_ai=True,
        )

        assert result['analysis_mode'] == 'glm-ai'
        assert result.get('pre_classified') is not True

    def test_normal_analysis_still_uses_timeout_pre_classifier(self):
        """Without force_ai, timeout-shaped failure is still pre-classified."""
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-33612',
            error_message='Expected: "Running"\n    Got: "Stopped"',
            log_url='',
            platform='vsphere',
            version='5.1',
            pass_rate=85.0,
        )

        assert result['pre_classified'] is True
        assert result['pre_classifier'] == 'timeout_flake_detector'
        assert result['analysis_mode'] == 'pre-classifier'

    def test_force_ai_default_false(self):
        """force_ai defaults to False, preserving existing behavior."""
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-55555',
            error_message=(
                'Failed to check Windows machine should be in '
                'Provisioning phase and not reconciled after '
                'waiting up to 5 minutes'
            ),
            log_url='',
            platform='gcp',
            version='X.Y',
            pass_rate=90.0,
        )

        assert result['pre_classified'] is True
        assert result['pre_classifier'] == 'timeout_flake_detector'

    def test_force_ai_bypasses_cross_platform_pre_classifier(self, monkeypatch):
        """Cross-platform failure must reach GLM when force_ai=True."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': _sample_glm_response_text(),
            }),
        )

        hash_a = 'a' * 64
        hash_b = 'b' * 64
        hash_c = 'c' * 64
        hash_d = 'd' * 64
        result = analyzer.analyze_failure(
            test_name='OCP-42204',
            error_message=(
                f'failed to load task: no running task found: '
                f'task {hash_a} not found'
            ),
            log_url='',
            platform='nutanix',
            version='4.18',
            recent_failures=[
                {
                    'platform': 'vsphere',
                    'error_message': (
                        f'failed to load task: no running task '
                        f'found: task {hash_b} not found'
                    ),
                },
                {
                    'platform': 'aws',
                    'error_message': (
                        f'failed to load task: no running task '
                        f'found: task {hash_c} not found'
                    ),
                },
                {
                    'platform': 'azure',
                    'error_message': (
                        f'failed to load task: no running task '
                        f'found: task {hash_d} not found'
                    ),
                },
            ],
            force_ai=True,
        )

        assert result['analysis_mode'] == 'glm-ai'
        assert result.get('pre_classified') is not True

    def test_force_ai_without_enmaas_key_returns_degraded(self, monkeypatch):
        """force_ai=True with no ENMAAS_KEY must return the degraded result."""
        monkeypatch.delenv('ENMAAS_KEY', raising=False)
        analyzer = HybridFailureAnalyzer()

        result = analyzer.analyze_failure(
            test_name='OCP-31276',
            error_message='Expected: "Running"\n    Got: "Stopped"',
            log_url='',
            platform='vsphere',
            version='5.1',
            pass_rate=85.0,
            force_ai=True,
        )

        assert result['analysis_mode'] == 'failed'
        assert result['confidence'] == 0
        assert result['needs_human_review'] is True


class TestAnalyzeFailureCrossPlatform:
    """Integration tests for cross-platform correlation in analyze_failure."""

    def test_cross_platform_skips_ai(self):
        """Cross-platform failure should be pre-classified."""
        analyzer = HybridFailureAnalyzer()
        hash_a = 'a' * 64
        hash_b = 'b' * 64
        hash_c = 'c' * 64
        hash_d = 'd' * 64
        result = analyzer.analyze_failure(
            test_name='OCP-42204',
            error_message=(
                f'failed to load task: no running task found: '
                f'task {hash_a} not found'
            ),
            log_url='',
            platform='nutanix',
            version='4.18',
            recent_failures=[
                {
                    'platform': 'vsphere',
                    'error_message': (
                        f'failed to load task: no running task '
                        f'found: task {hash_b} not found'
                    ),
                },
                {
                    'platform': 'aws',
                    'error_message': (
                        f'failed to load task: no running task '
                        f'found: task {hash_c} not found'
                    ),
                },
                {
                    'platform': 'azure',
                    'error_message': (
                        f'failed to load task: no running task '
                        f'found: task {hash_d} not found'
                    ),
                },
            ],
        )
        assert result['pre_classified'] is True
        assert result['classification'] == 'automation_bug'
        assert result['cost'] == 0.0
        assert result['pre_classifier'] == 'cross_platform_detector'

    def test_no_recent_failures_falls_through(self, monkeypatch):
        """Without recent_failures, cross-platform check is skipped."""
        # Deliberately exercise the no-key path so pytest is offline-safe
        # even when a developer has ENMAAS_KEY configured locally.
        monkeypatch.delenv('ENMAAS_KEY', raising=False)
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-42204',
            error_message='task not found in containerd',
            log_url='',
            platform='nutanix',
            version='4.18',
        )
        # Falls through to GLM AI (which fails without client)
        assert result.get('pre_classified') is not True

def _sample_glm_response_text():
    """Return a valid GLM analysis JSON string for mocked responses."""
    return json.dumps({
        'root_cause': 'bug in WMCO',
        'component': 'WMCO',
        'confidence': 85,
        'failure_type': 'product_bug',
        'platform_specific': False,
        'affected_platforms': ['aws'],
        'evidence': 'Error trace indicates product code',
        'suggested_action': 'File Jira',
        'issue_title': 'OCP-11111: WMCO bug',
        'issue_description': 'description',
    })


def _glm_fake_response(message):
    """Create a fake gateway response returning the given message dict."""
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': message}]}

    return FakeResponse()


class TestGlmApiCall:
    """Tests for the GLM (enMaas) API call path in HybridFailureAnalyzer."""

    def test_init_sets_client_when_key_present(self, monkeypatch):
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()
        assert analyzer.api_key == 'test-key'

    def test_init_without_key_is_offline_safe(self, monkeypatch):
        monkeypatch.delenv('ENMAAS_KEY', raising=False)
        analyzer = HybridFailureAnalyzer()
        assert analyzer.api_key is None

    def test_api_call_contract(self, monkeypatch):
        """Client sends the enMaas chat/completions contract and parses the response."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            captured['url'] = url
            captured['headers'] = headers
            captured['json'] = json
            captured['allow_redirects'] = allow_redirects
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        result, _fallback = analyzer._try_api_analysis(
            'OCP-11111',
            'pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result is not None
        assert captured['url'] == 'https://api.enmaas.devshift.net/v1/chat/completions'
        assert captured['headers']['Authorization'] == 'Bearer test-key'
        # The Bearer token must not be forwarded on redirects
        assert captured['allow_redirects'] is False
        assert captured['json']['model'] == analyzer.model
        assert captured['json']['max_tokens'] == 8192
        assert captured['json']['messages'][0]['role'] == 'system'
        assert captured['json']['messages'][1]['role'] == 'user'
        assert result['failure_type'] == 'product_bug'
        assert result['classification'] == 'product_bug'

    def test_no_key_falls_through_to_failed(self, monkeypatch):
        """Without ENMAAS_KEY, non-infra failures return the 'failed' dict."""
        monkeypatch.delenv('ENMAAS_KEY', raising=False)
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            'OCP-11111',
            'pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result['analysis_mode'] == 'failed'
        assert result['component'] == 'glm-ai'
        assert result['needs_human_review'] is True

    def test_http_error_returns_failed_mode(self, monkeypatch):
        """HTTP failure from the gateway falls through to the 'failed' dict."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        class HTTPErrorResponse:
            def raise_for_status(self):
                raise analyzer_module.requests.exceptions.HTTPError(
                    '503 Server Error'
                )

        monkeypatch.setattr(
            analyzer_module.requests, 'post', lambda *a, **k: HTTPErrorResponse()
        )
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            'OCP-11111',
            'pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result['analysis_mode'] == 'failed'
        assert result['component'] == 'glm-ai'
        assert result['needs_human_review'] is True

    def test_null_content_falls_back_to_reasoning(self, monkeypatch):
        """If content is null (reasoning overrun), use reasoning_content."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': None,
                'reasoning_content': 'partial {"root_cause": "x"}',
            })
        )
        analyzer = HybridFailureAnalyzer()
        result, fallback_reason = analyzer._try_api_analysis(
            'OCP-11111',
            'pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        # Parses from the reasoning stream instead of crashing on None
        assert result is not None
        # The degraded parse must carry its explanation back to the caller
        assert fallback_reason is not None
        assert 'reasoning stream' in fallback_reason

    def test_empty_content_falls_back_to_reasoning(self, monkeypatch):
        """An empty-string content must behave like missing content."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': '',
                'reasoning_content': 'partial {"root_cause": "x"}',
            })
        )
        analyzer = HybridFailureAnalyzer()
        result, fallback_reason = analyzer._try_api_analysis(
            'OCP-11111',
            'pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        # The degraded parse from the reasoning stream is used, and the
        # explanation is passed back to the caller for review flagging
        assert result is not None
        assert fallback_reason is not None
        assert 'reasoning stream' in fallback_reason

    def test_free_tier_result_metadata(self, monkeypatch):
        """Successful GLM results carry cost 0.0 and analysis_mode 'glm-ai'."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )
        )
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result['analysis_mode'] == 'glm-ai'
        assert result['cost'] == 0.0

    def test_config_ai_settings_match_code_defaults(self):
        """config.yaml 'ai' section must equal built-in defaults (rule 11)."""
        config_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), 'config.yaml'
        )
        with open(config_path) as f:
            config = yaml.safe_load(f)
        ai = config['ai']
        assert ai['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT
        assert ai['model'] == analyzer_module.AI_DEFAULT_MODEL

    def test_missing_config_file_falls_back_to_defaults(self, tmp_path):
        """A missing config.yaml must yield built-in defaults (rule 9)."""
        settings = analyzer_module._load_ai_settings(
            str(tmp_path / 'missing.yaml')
        )
        assert settings == {
            'provider': analyzer_module.AI_DEFAULT_PROVIDER,
            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
            'model': analyzer_module.AI_DEFAULT_MODEL,
            'api_key_env': analyzer_module.AI_DEFAULT_API_KEY_ENV,
            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
            'fallback_models': list(analyzer_module.AI_DEFAULT_FALLBACK_MODELS),
        }

    def test_partial_ai_section_preserves_defaults(self, tmp_path):
        """A partial 'ai' section must not zero out the other key."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai:\n  model: overridden-model\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT
        assert settings['model'] == 'overridden-model'

    def test_reasoning_fallback_flags_human_review(self, monkeypatch):
        """Degraded reasoning-stream parses must be flagged for review."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        monkeypatch.setattr(
            analyzer_module.requests, 'post',
            lambda *a, **k: _glm_fake_response({
                'content': None,
                'reasoning_content': 'partial {"root_cause": "x"}',
            })
        )
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result['analysis_mode'] == 'glm-ai'
        assert result['needs_human_review'] is True
        assert 'reasoning stream' in result['review_reason']

    def test_scalar_root_config_falls_back_to_defaults(self, tmp_path):
        """A non-mapping YAML document must not crash the loader (rule 8)."""
        path = tmp_path / 'config.yaml'
        path.write_text('just-a-scalar\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings == {
            'provider': analyzer_module.AI_DEFAULT_PROVIDER,
            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
            'model': analyzer_module.AI_DEFAULT_MODEL,
            'api_key_env': analyzer_module.AI_DEFAULT_API_KEY_ENV,
            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
            'fallback_models': list(analyzer_module.AI_DEFAULT_FALLBACK_MODELS),
        }

    def test_scalar_ai_section_falls_back_to_defaults(self, tmp_path):
        """A non-mapping 'ai' section must not crash the loader (rule 8)."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai: not-a-dict\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings == {
            'provider': analyzer_module.AI_DEFAULT_PROVIDER,
            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
            'model': analyzer_module.AI_DEFAULT_MODEL,
            'api_key_env': analyzer_module.AI_DEFAULT_API_KEY_ENV,
            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
            'fallback_models': list(analyzer_module.AI_DEFAULT_FALLBACK_MODELS),
        }

    def test_non_https_endpoint_rejected(self, tmp_path):
        """The API key must not be sent to non-https endpoints."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai:\n  endpoint: "http://evil.example.com/v1"\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT

    def test_non_devshift_endpoint_rejected(self, tmp_path):
        """The API key must not be sent to endpoints outside the gateway."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai:\n  endpoint: "https://evil.example.com/v1"\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT

    def test_sibling_devshift_subdomain_rejected(self, tmp_path):
        """Other *.devshift.net subdomains are not trusted hosts."""
        path = tmp_path / 'config.yaml'
        path.write_text(
            'ai:\n  endpoint: "https://attacker.devshift.net/v1"\n'
        )
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT

    def test_gateway_endpoint_accepted(self, tmp_path):
        """The enMaas gateway endpoint is accepted without modification."""
        gateway = 'https://api.enmaas.devshift.net/v1/chat/completions'
        path = tmp_path / 'config.yaml'
        path.write_text(f'ai:\n  endpoint: "{gateway}"\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['endpoint'] == gateway

    def test_non_string_ai_values_fall_back_to_defaults(self, tmp_path):
        """Numbers, booleans and empty strings in 'ai' are rejected."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai:\n  endpoint: 123\n  model: true\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings == {
            'provider': analyzer_module.AI_DEFAULT_PROVIDER,
            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
            'model': analyzer_module.AI_DEFAULT_MODEL,
            'api_key_env': analyzer_module.AI_DEFAULT_API_KEY_ENV,
            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
            'fallback_models': list(analyzer_module.AI_DEFAULT_FALLBACK_MODELS),
        }

    def test_empty_string_ai_values_fall_back_to_defaults(self, tmp_path):
        """Empty strings in 'ai' must not replace the defaults."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai:\n  endpoint: ""\n  model: ""\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings == {
            'provider': analyzer_module.AI_DEFAULT_PROVIDER,
            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
            'model': analyzer_module.AI_DEFAULT_MODEL,
            'api_key_env': analyzer_module.AI_DEFAULT_API_KEY_ENV,
            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
            'fallback_models': list(analyzer_module.AI_DEFAULT_FALLBACK_MODELS),
        }


class TestModelConfiguration:
    """The model is config-driven (AGENTS rule 11): assert against
    config.yaml rather than a hardcoded copy."""

    @staticmethod
    def _shipped_config():
        with open('config.yaml') as handle:
            return yaml.safe_load(handle)

    def test_default_model_matches_shipped_config(self):
        """The built-in default must stay in sync with config.yaml, so a
        deployment without the 'ai' section uses the same model."""
        configured = self._shipped_config()['ai']['model']
        assert analyzer_module.AI_DEFAULT_MODEL == configured

    def test_shipped_config_uses_ergo(self):
        """Regression: DeepSeek was removed; Ergo is the new default."""
        assert self._shipped_config()['ai']['model'] == \
            'rits/Amazon-FMR/Ergo'

    def test_analyzer_sends_configured_model(self, monkeypatch):
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        analyzer = HybridFailureAnalyzer()
        assert analyzer.model == self._shipped_config()['ai']['model']

    def test_api_key_env_configured_in_shipped_config(self):
        """Which variable holds the key is a ConfigMap value, so the
        key value itself never has to live in the repo."""
        assert self._shipped_config()['ai']['api_key_env'] == 'ENMAAS_KEY'
        assert analyzer_module.AI_DEFAULT_API_KEY_ENV == \
            self._shipped_config()['ai']['api_key_env']

    def test_analyzer_reads_key_from_configured_variable(self, monkeypatch):
        """The configured variable name is what gets consulted."""
        monkeypatch.setenv('MY_CUSTOM_KEY', 'custom-key')
        monkeypatch.setattr(analyzer_module, '_load_ai_settings',
                           lambda *a, **k: {'provider': 'enmaas',
                                            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
                                            'model': analyzer_module.AI_DEFAULT_MODEL,
                                            'api_key_env': 'MY_CUSTOM_KEY',
                                            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
                                            'fallback_models': []})
        analyzer = HybridFailureAnalyzer()
        assert analyzer.api_key_env == 'MY_CUSTOM_KEY'
        assert analyzer.api_key == 'custom-key'

    def test_configured_variable_wins_over_default(self, monkeypatch):
        """Negative: ENMAAS_KEY must NOT be used when the config names a
        different variable."""
        monkeypatch.setenv('ENMAAS_KEY', 'wrong-key')
        monkeypatch.delenv('OTHER_KEY', raising=False)
        monkeypatch.setattr(analyzer_module, '_load_ai_settings',
                           lambda *a, **k: {'provider': 'enmaas',
                                            'endpoint': analyzer_module.AI_DEFAULT_ENDPOINT,
                                            'model': analyzer_module.AI_DEFAULT_MODEL,
                                            'api_key_env': 'OTHER_KEY',
                                            'timeout_seconds': analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS,
                                            'fallback_models': []})
        analyzer = HybridFailureAnalyzer()
        assert analyzer.api_key is None

    def test_malformed_api_key_env_falls_back(self, tmp_path):
        """Negative: a non-string or empty api_key_env uses the default."""
        for value in ('', '   ', 42, None):
            path = tmp_path / 'config.yaml'
            path.write_text(yaml.safe_dump({'ai': {'api_key_env': value}}))
            settings = analyzer_module._load_ai_settings(str(path))
            assert settings['api_key_env'] == analyzer_module.AI_DEFAULT_API_KEY_ENV

    def test_endpoint_still_restricted_to_gateway(self):
        """Negative: a non-gateway endpoint falls back to the default."""
        settings = analyzer_module._load_ai_settings('/nonexistent.yaml')
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT


class TestEnmaasOnlyProvider:
    """enMaas is the only supported AI API; every other provider id is
    rejected rather than attempted."""

    @staticmethod
    def _settings(tmp_path, ai):
        path = tmp_path / 'config.yaml'
        path.write_text(yaml.safe_dump({'ai': ai}))
        return analyzer_module._load_ai_settings(str(path))

    def test_shipped_provider_is_enmaas(self):
        with open('config.yaml') as handle:
            ai = yaml.safe_load(handle)['ai']
        assert ai['provider'] == 'enmaas'
        assert ai['api_key_env'] == 'ENMAAS_KEY'

    def test_only_enmaas_is_supported(self):
        assert analyzer_module.AI_SUPPORTED_PROVIDERS == ('enmaas',)

    def test_defaults_match_the_enmaas_gateway(self, tmp_path):
        settings = self._settings(tmp_path, {'provider': 'enmaas'})
        assert settings['provider'] == 'enmaas'
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT
        assert settings['model'] == analyzer_module.AI_DEFAULT_MODEL
        assert settings['api_key_env'] == 'ENMAAS_KEY'

    def test_vertex_is_rejected(self, tmp_path):
        """Negative: Vertex AI is no longer supported."""
        settings = self._settings(tmp_path, {'provider': 'vertex'})
        assert settings['provider'] == 'enmaas'
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT
        assert settings['api_key_env'] == 'ENMAAS_KEY'

    def test_openai_is_rejected(self, tmp_path):
        """Negative: only the enMaas gateway may receive the key."""
        settings = self._settings(tmp_path, {'provider': 'openai',
                                            'model': 'gpt-4o-mini'})
        assert settings['provider'] == 'enmaas'
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT
        # the enMaas key variable is kept, not OPENAI_API_KEY
        assert settings['api_key_env'] == 'ENMAAS_KEY'

    def test_vertex_endpoint_is_ignored(self, tmp_path):
        """Negative (key leakage): a Vertex endpoint must never be used,
        even if the ConfigMap points at one."""
        url = ('https://us-central1-aiplatform.googleapis.com/v1beta1/projects/p'
               '/locations/us-central1/endpoints/openapi/chat/completions')
        settings = self._settings(tmp_path, {'provider': 'vertex', 'endpoint': url})
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT

    def test_openai_endpoint_is_ignored(self, tmp_path):
        """Negative: the enMaas key is not sent to api.openai.com."""
        settings = self._settings(tmp_path, {
            'provider': 'enmaas',
            'endpoint': 'https://api.openai.com/v1/chat/completions',
        })
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT

    def test_http_scheme_rejected(self, tmp_path):
        """Negative: plain http is never used for the key-bearing call."""
        settings = self._settings(tmp_path, {
            'endpoint': 'http://api.enmaas.devshift.net/v1/chat/completions',
        })
        assert settings['endpoint'] == analyzer_module.AI_DEFAULT_ENDPOINT

    def test_gateway_endpoint_is_accepted(self, tmp_path):
        url = 'https://api.enmaas.devshift.net/v1/chat/completions'
        settings = self._settings(tmp_path, {'endpoint': url})
        assert settings['endpoint'] == url

    def test_analyzer_uses_the_enmaas_key(self, monkeypatch):
        monkeypatch.setenv('ENMAAS_KEY', 'sk-test')
        analyzer = HybridFailureAnalyzer()
        assert analyzer.provider == 'enmaas'
        assert analyzer.api_key == 'sk-test'
        assert analyzer.model == analyzer_module.AI_DEFAULT_MODEL

class TestAiTimeout:
    """Thinking models need more than the old fixed 120s, and a timeout
    must be reported as a timeout rather than as a credential problem."""

    @staticmethod
    def _settings(tmp_path, ai):
        path = tmp_path / 'config.yaml'
        path.write_text(yaml.safe_dump({'ai': ai}))
        return analyzer_module._load_ai_settings(str(path))

    def test_shipped_config_sets_timeout(self):
        with open('config.yaml') as handle:
            ai = yaml.safe_load(handle)['ai']
        assert ai['timeout_seconds'] == analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS

    def test_default_is_above_the_old_hardcoded_value(self):
        """Regression: 120s killed legitimate analyses."""
        assert analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS > 120

    def test_configured_timeout_used(self, tmp_path):
        settings = self._settings(tmp_path, {'timeout_seconds': 480})
        assert settings['timeout_seconds'] == 480

    def test_too_small_timeout_rejected(self, tmp_path):
        """Negative: an unusably small timeout falls back, so a typo
        cannot make every analysis fail instantly."""
        settings = self._settings(tmp_path, {'timeout_seconds': 1})
        assert settings['timeout_seconds'] == analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS

    def test_too_large_timeout_rejected(self, tmp_path):
        settings = self._settings(tmp_path, {'timeout_seconds': 999999})
        assert settings['timeout_seconds'] == analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS

    def test_non_integer_timeout_rejected(self, tmp_path):
        for value in ('300', 300.5, True, None):
            settings = self._settings(tmp_path, {'timeout_seconds': value})
            assert settings['timeout_seconds'] == \
                analyzer_module.AI_DEFAULT_TIMEOUT_SECONDS

    def test_request_uses_configured_timeout(self, monkeypatch):
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        captured = {}

        def fake_post(url, headers=None, payload=None, timeout=None,
                      allow_redirects=None, **kwargs):
            # The analyzer passes the body as `json=`, which would shadow
            # the json module inside this spy; capture it explicitly.
            captured['timeout'] = timeout
            captured['payload'] = payload if payload is not None \
                else kwargs.get('json')
            return _glm_fake_response({
                'content': _sample_glm_response_text()})

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analysis, _fallback = analyzer._try_api_analysis(
            'OCP-1', 'boom', log_url='', platform='aws', version='4.22')

        # The analysis must actually succeed, otherwise the timeout
        # assertion below would pass vacuously.
        assert analysis is not None
        assert analysis['failure_type'] == 'product_bug'
        assert captured['payload']['model'] == analyzer.model
        connect, read = captured['timeout']
        assert connect == analyzer_module.AI_MIN_TIMEOUT_SECONDS
        assert read == analyzer.timeout_seconds

    def test_timeout_returns_actionable_error(self, monkeypatch):
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        def fake_post(*args, **kwargs):
            raise analyzer_module.requests.exceptions.Timeout('slow model')

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        result = analyzer.analyze_failure(
            'OCP-1', 'pod CrashLoopBackOff', log_url='',
            platform='aws', version='4.22', force_ai=True)

        assert result['error'] == 'AI analysis timed out'
        assert 'timed out' in result['root_cause']
        assert 'ai.timeout_seconds' in result['root_cause']
        # Negative: a timeout must not be blamed on the API key
        assert 'ENMAAS_KEY' not in result['root_cause']
        assert 'quota' not in result['root_cause']


class TestModelFallback:
    """Tests for model fallback rotation (issue #326)."""

    def test_model_fallback_on_failure(self, monkeypatch):
        """Primary model fails -> analyzer tries next model in list."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        call_count = {'n': 0}

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            call_count['n'] += 1
            if call_count['n'] == 1:
                # Primary model fails
                raise analyzer_module.requests.exceptions.HTTPError(
                    '404 Model Not Found'
                )
            # Fallback model succeeds
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = ['rits/zai-org/glm-5-3']

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert result['analysis_mode'] == 'glm-ai'
        assert call_count['n'] == 2
        assert result['needs_human_review'] is True
        assert 'fallback model' in result['review_reason']

    def test_fallback_timeout_doubled(self, monkeypatch):
        """Fallback attempts use min(2x, remaining worker budget)."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        captured_timeouts = []

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            captured_timeouts.append(timeout)
            if len(captured_timeouts) == 1:
                raise analyzer_module.requests.exceptions.HTTPError(
                    '404 Model Not Found'
                )
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = ['rits/zai-org/glm-5-3']

        analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert len(captured_timeouts) == 2
        # Primary uses normal timeout
        _, primary_read = captured_timeouts[0]
        assert primary_read == analyzer.timeout_seconds
        # Fallback uses doubled timeout capped at remaining budget
        _, fallback_read = captured_timeouts[1]
        doubled = min(
            analyzer.timeout_seconds * AI_FALLBACK_TIMEOUT_MULTIPLIER,
            AI_MAX_TIMEOUT_SECONDS,
        )
        # Must not exceed the doubled value
        assert fallback_read <= doubled
        # Must not exceed the worker budget
        assert fallback_read <= AI_WORKER_TIMEOUT_BUDGET

    def test_fallback_timeout_capped_at_budget(self, monkeypatch):
        """Fallback timeout is capped at remaining worker budget."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        captured_timeouts = []

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            captured_timeouts.append(timeout)
            if len(captured_timeouts) == 1:
                raise analyzer_module.requests.exceptions.HTTPError(
                    '404 Model Not Found'
                )
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        # Set timeout_seconds high enough that 2x would exceed budget
        analyzer.timeout_seconds = 1000
        analyzer.fallback_models = ['rits/zai-org/glm-5-3']

        analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert len(captured_timeouts) == 2
        _, fallback_read = captured_timeouts[1]
        # 1000 * 2 = 2000, but must be capped at the worker budget
        assert fallback_read <= AI_WORKER_TIMEOUT_BUDGET
        # Also must not exceed the absolute max
        assert fallback_read <= AI_MAX_TIMEOUT_SECONDS

    def test_all_models_fail(self, monkeypatch):
        """All models fail -> standard error result returned."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            raise analyzer_module.requests.exceptions.HTTPError(
                '404 Model Not Found'
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = [
            'rits/zai-org/glm-5-3',
            'rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4',
        ]

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert result['analysis_mode'] == 'failed'
        assert result['needs_human_review'] is True

    def test_all_models_timeout(self, monkeypatch):
        """All models time out -> error reports timeout."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            raise analyzer_module.requests.exceptions.Timeout(
                'read timed out'
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = [
            'rits/zai-org/glm-5-3',
            'rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4',
        ]

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert result['analysis_mode'] == 'failed'
        assert result['needs_human_review'] is True
        # The error must report a timeout value
        assert 'timed out after' in result['root_cause']

    def test_single_model_backwards_compat(self, monkeypatch):
        """Only ai.model set (no fallback list) -> works as before."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = []

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert result['analysis_mode'] == 'glm-ai'
        # No fallback note when primary succeeds
        assert result.get('review_reason') is None or \
            'fallback' not in result.get('review_reason', '')

    def test_fallback_models_loaded_from_config(self, tmp_path):
        """fallback_models list loaded from config.yaml."""
        path = tmp_path / 'config.yaml'
        path.write_text(
            'ai:\n'
            '  fallback_models:\n'
            '    - "rits/zai-org/glm-5-3"\n'
            '    - "rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4"\n'
        )
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['fallback_models'] == [
            'rits/zai-org/glm-5-3',
            'rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4',
        ]

    def test_fallback_models_empty_strings_filtered(self, tmp_path):
        """Empty strings in fallback_models are filtered out."""
        path = tmp_path / 'config.yaml'
        path.write_text(
            'ai:\n'
            '  fallback_models:\n'
            '    - "rits/zai-org/glm-5-3"\n'
            '    - ""\n'
            '    - "   "\n'
        )
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['fallback_models'] == ['rits/zai-org/glm-5-3']

    def test_fallback_models_non_list_ignored(self, tmp_path):
        """Non-list fallback_models uses default (empty)."""
        path = tmp_path / 'config.yaml'
        path.write_text('ai:\n  fallback_models: "not-a-list"\n')
        settings = analyzer_module._load_ai_settings(str(path))
        assert settings['fallback_models'] == \
            list(AI_DEFAULT_FALLBACK_MODELS)

    def test_shipped_config_has_fallback_models(self):
        """config.yaml must include fallback_models (rule 11)."""
        with open('config.yaml') as handle:
            config = yaml.safe_load(handle)
        fallback = config['ai']['fallback_models']
        assert isinstance(fallback, list)
        assert len(fallback) > 0

    def test_fallback_skips_to_next_on_timeout(self, monkeypatch):
        """Timeout on first fallback -> tries second fallback."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        call_models = []

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            call_models.append(json['model'])
            if len(call_models) <= 2:
                # Primary and first fallback both fail
                raise analyzer_module.requests.exceptions.Timeout(
                    'slow model'
                )
            # Second fallback succeeds
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = [
            'rits/zai-org/glm-5-3',
            'rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4',
        ]

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert result['analysis_mode'] == 'glm-ai'
        assert len(call_models) == 3
        assert call_models[0] == analyzer.model  # primary
        assert call_models[1] == 'rits/zai-org/glm-5-3'
        assert call_models[2] == 'rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4'
        assert 'fallback model' in result['review_reason']
        assert 'Muse-Spark-Open' in result['review_reason']

    def test_no_fallback_when_primary_succeeds(self, monkeypatch):
        """Primary model succeeds -> no fallback attempted."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        call_count = {'n': 0}

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            call_count['n'] += 1
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = ['rits/zai-org/glm-5-3']

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        assert call_count['n'] == 1
        assert result['analysis_mode'] == 'glm-ai'

    def test_fallback_skipped_when_budget_exhausted(self, monkeypatch):
        """Fallback models are skipped when worker budget is used up."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        call_count = {'n': 0}

        # Simulate a primary attempt that takes nearly all the budget
        real_monotonic = analyzer_module.time.monotonic
        fake_start = [None]

        def fake_monotonic():
            t = real_monotonic()
            if fake_start[0] is None:
                fake_start[0] = t
                return t
            # After the first call, pretend budget-5 seconds elapsed
            return fake_start[0] + AI_WORKER_TIMEOUT_BUDGET - 5

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            call_count['n'] += 1
            raise analyzer_module.requests.exceptions.HTTPError(
                '404 Model Not Found'
            )

        monkeypatch.setattr(analyzer_module.time, 'monotonic',
                            fake_monotonic)
        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = [
            'rits/zai-org/glm-5-3',
            'rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4',
        ]

        result = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )

        # Only primary attempt — remaining budget too low for fallbacks
        assert call_count['n'] == 1
        assert result['analysis_mode'] == 'failed'

    def test_timeout_error_reset_between_calls(self, monkeypatch):
        """timeout_error flag is reset at the start of each call."""
        monkeypatch.setenv('ENMAAS_KEY', 'test-key')
        call_count = {'n': 0}

        def fake_post(url, headers=None, json=None, timeout=None,
                      allow_redirects=None):
            call_count['n'] += 1
            if call_count['n'] == 1:
                # First call times out
                raise analyzer_module.requests.exceptions.Timeout(
                    'read timed out'
                )
            # Second call succeeds
            return _glm_fake_response(
                {'content': _sample_glm_response_text()}
            )

        monkeypatch.setattr(analyzer_module.requests, 'post', fake_post)
        analyzer = HybridFailureAnalyzer()
        analyzer.fallback_models = []

        # First call — should timeout
        result1 = analyzer.analyze_failure(
            test_name='OCP-11111',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result1['analysis_mode'] == 'failed'
        assert 'timed out' in result1['root_cause']

        # Second call — should succeed, not inherit the timeout flag
        result2 = analyzer.analyze_failure(
            test_name='OCP-22222',
            error_message='pod CrashLoopBackOff',
            log_url='',
            platform='aws',
            version='4.22',
        )
        assert result2['analysis_mode'] == 'glm-ai'
        assert 'timed out' not in result2.get('root_cause', '')


class TestOfflineClassifierConstant:
    """Tests for the OFFLINE_CLASSIFIER_MODEL_NAME constant."""

    def test_constant_value(self):
        """Constant has the expected value."""
        assert OFFLINE_CLASSIFIER_MODEL_NAME == 'offline-classifier'

    def test_no_magic_string_in_analyzer(self):
        """The literal appears only once in analyzer.py (the constant def)."""
        import inspect
        import re
        source = inspect.getsource(analyzer_module)
        matches = re.findall(r"'offline-classifier'", source)
        assert len(matches) == 1, (
            f"Expected 1 occurrence (constant def), found {len(matches)}"
        )

    def test_preclassifiers_use_constant(self):
        """Pre-classifier results use the constant, not a hardcoded value."""
        # DNS flake
        result = detect_infra_flake(
            "dial tcp: lookup foo on 10.0.0.1:53: no such host"
        )
        assert result is not None
        assert result['model_name'] == OFFLINE_CLASSIFIER_MODEL_NAME

        # Timeout flake
        result = detect_timeout_flake(
            "Failed to check Windows machine should be in "
            "Provisioning phase and not reconciled after waiting "
            "up to 5 minutes",
            pass_rate=90.0,
        )
        assert result is not None
        assert result['model_name'] == OFFLINE_CLASSIFIER_MODEL_NAME

    def test_model_name_not_similar_strings(self):
        """Pre-classifiers do not use similar-but-wrong model names."""
        result = detect_infra_flake(
            "dial tcp: lookup foo on 10.0.0.1:53: no such host"
        )
        assert result is not None
        assert result['model_name'] != 'offline_classifier'
        assert result['model_name'] != 'offlineclassifier'
        assert result['model_name'] != 'offline-classifer'
