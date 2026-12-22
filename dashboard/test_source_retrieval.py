"""Tests for AI source retrieval and GitHub auth.

Validates:
- Corrected test repo defaults (no OTP references)
- Token selection priority (user OAuth > App > env var)
- GitHub App installation token minting and caching
- Test source retrieval from ote/test/e2e
- Component context retrieval
- Truncation and size bounds
- Fail-open behavior on API errors
- Config-driven settings with built-in defaults
"""

import base64
import os
import tempfile
from unittest.mock import patch, MagicMock

import yaml

from src.ai.analyzer import (
    _check_test_repo_recent_changes,
    _fetch_test_source,
    _fetch_component_context,
    _detect_component,
    _extract_test_function,
    _load_source_retrieval_settings,
    AI_DEFAULT_SOURCE_TEST_REPO,
    AI_DEFAULT_SOURCE_TEST_PATH,
    AI_DEFAULT_SOURCE_MAX_CHARS,
    AI_DEFAULT_SOURCE_REQUEST_TIMEOUT,
)
from src.ai.github_auth import (
    get_github_token,
    get_app_installation_token,
    reset_cached_token,
    _build_jwt,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_config(tmpdir, ai_section=None):
    """Write a minimal config.yaml and return its path."""
    config = {}
    if ai_section is not None:
        config['ai'] = ai_section
    path = os.path.join(tmpdir, 'config.yaml')
    with open(path, 'w') as f:
        yaml.dump(config, f)
    return path


SAMPLE_GO_SOURCE = '''\
package e2e

import (
    "testing"
)

func TestOCPExample(t *testing.T) {
    // OCP-42204 test case
    t.Run("OCP-42204 should validate WMCO reconciliation", func(t *testing.T) {
        result := reconcileWindows()
        if result != expected {
            t.Fatalf("expected %v, got %v", expected, result)
        }
    })
}

func TestOtherTest(t *testing.T) {
    t.Log("unrelated test")
}
'''


# ---------------------------------------------------------------------------
# Test: Default repo/path are correct (no OTP references)
# ---------------------------------------------------------------------------

class TestNoOTPReferences:
    """Verify the retired OTP location is not referenced in defaults."""

    def test_default_test_repo_is_wmco(self):
        assert AI_DEFAULT_SOURCE_TEST_REPO == (
            'openshift/windows-machine-config-operator'
        )

    def test_default_test_path_is_ote(self):
        assert AI_DEFAULT_SOURCE_TEST_PATH == 'ote/test/e2e'

    def test_defaults_do_not_reference_otp(self):
        assert 'openshift-tests-private' not in AI_DEFAULT_SOURCE_TEST_REPO
        assert 'openshift-tests-private' not in AI_DEFAULT_SOURCE_TEST_PATH

    def test_check_test_repo_uses_config_defaults(self):
        """_check_test_repo_recent_changes reads from config, not OTP."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir, ai_section={
                'source_retrieval': {
                    'test_repo': 'org/custom-repo',
                    'test_path': 'custom/path',
                }
            })
            # No token → returns None, but we can verify via
            # _load_source_retrieval_settings.
            sr = _load_source_retrieval_settings(config_path)
            assert sr['test_repo'] == 'org/custom-repo'
            assert sr['test_path'] == 'custom/path'

    def test_config_yaml_source_retrieval_uses_wmco(self):
        """The shipped config.yaml must reference WMCO, not OTP."""
        with open('config.yaml', 'r') as f:
            config = yaml.safe_load(f)
        sr = config.get('ai', {}).get('source_retrieval', {})
        assert sr.get('test_repo') == (
            'openshift/windows-machine-config-operator'
        )
        assert sr.get('test_path') == 'ote/test/e2e'


# ---------------------------------------------------------------------------
# Test: Source retrieval config loading
# ---------------------------------------------------------------------------

class TestLoadSourceRetrievalSettings:

    def test_defaults_when_no_config(self):
        sr = _load_source_retrieval_settings('/nonexistent/config.yaml')
        assert sr['test_repo'] == AI_DEFAULT_SOURCE_TEST_REPO
        assert sr['test_path'] == AI_DEFAULT_SOURCE_TEST_PATH
        assert sr['max_source_chars'] == AI_DEFAULT_SOURCE_MAX_CHARS
        assert sr['request_timeout'] == AI_DEFAULT_SOURCE_REQUEST_TIMEOUT

    def test_overrides_from_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir, ai_section={
                'source_retrieval': {
                    'test_repo': 'my-org/my-repo',
                    'test_path': 'tests/',
                    'max_source_chars': 5000,
                    'request_timeout': 30,
                    'component_repos': {
                        'widget': 'my-org/widget',
                    },
                }
            })
            sr = _load_source_retrieval_settings(config_path)
            assert sr['test_repo'] == 'my-org/my-repo'
            assert sr['test_path'] == 'tests/'
            assert sr['max_source_chars'] == 5000
            assert sr['request_timeout'] == 30
            assert sr['component_repos'] == {'widget': 'my-org/widget'}

    def test_invalid_max_chars_uses_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir, ai_section={
                'source_retrieval': {'max_source_chars': 10}
            })
            sr = _load_source_retrieval_settings(config_path)
            assert sr['max_source_chars'] == AI_DEFAULT_SOURCE_MAX_CHARS

    def test_missing_source_retrieval_section(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir, ai_section={
                'model': 'test-model',
            })
            sr = _load_source_retrieval_settings(config_path)
            assert sr['test_repo'] == AI_DEFAULT_SOURCE_TEST_REPO


# ---------------------------------------------------------------------------
# Test: Token selection
# ---------------------------------------------------------------------------

class TestTokenSelection:

    def setup_method(self):
        reset_cached_token()

    def test_prefers_user_oauth_token(self):
        """User OAuth token takes priority over all others."""
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'env-token'}):
            token = get_github_token(user_oauth_token='user-token')
        assert token == 'user-token'

    def test_falls_back_to_app_token(self):
        """GitHub App token is used when no user token is available."""
        with patch(
            'src.ai.github_auth._mint_installation_token',
            return_value='app-token',
        ):
            with patch.dict(os.environ, {
                'GITHUB_APP_ID': '12345',
                'GITHUB_APP_PRIVATE_KEY': 'fake-key',
                'GITHUB_APP_INSTALLATION_ID': '67890',
            }):
                token = get_github_token()
        assert token == 'app-token'

    def test_falls_back_to_env_token(self):
        """GITHUB_TOKEN env var is the last resort."""
        with patch.dict(os.environ, {
            'GITHUB_TOKEN': 'env-fallback',
        }, clear=False):
            # No app credentials → no app token
            token = get_github_token()
        assert token == 'env-fallback'

    def test_returns_none_when_no_auth(self):
        """None is returned when no auth source is available."""
        with patch.dict(os.environ, {}, clear=True):
            token = get_github_token()
        assert token is None


# ---------------------------------------------------------------------------
# Test: GitHub App installation token
# ---------------------------------------------------------------------------

class TestGitHubAppToken:

    def setup_method(self):
        reset_cached_token()

    def test_caches_token(self):
        """Installation token is cached and reused within expiry."""
        call_count = 0

        def mock_mint(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return f'token-{call_count}'

        with patch(
            'src.ai.github_auth._mint_installation_token',
            side_effect=mock_mint,
        ):
            with patch.dict(os.environ, {
                'GITHUB_APP_ID': '1',
                'GITHUB_APP_PRIVATE_KEY': 'k',
                'GITHUB_APP_INSTALLATION_ID': '2',
            }):
                t1 = get_app_installation_token()
                t2 = get_app_installation_token()
        assert t1 == 'token-1'
        assert t2 == 'token-1'  # cached, not re-minted
        assert call_count == 1

    def test_returns_none_without_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            assert get_app_installation_token() is None

    def test_mint_failure_returns_none(self):
        with patch(
            'src.ai.github_auth._mint_installation_token',
            return_value=None,
        ):
            with patch.dict(os.environ, {
                'GITHUB_APP_ID': '1',
                'GITHUB_APP_PRIVATE_KEY': 'k',
                'GITHUB_APP_INSTALLATION_ID': '2',
            }):
                assert get_app_installation_token() is None


# ---------------------------------------------------------------------------
# Test: _build_jwt
# ---------------------------------------------------------------------------

class TestBuildJWT:

    def test_returns_none_without_pyjwt(self):
        """When PyJWT is not installed, returns None gracefully."""
        with patch.dict('sys.modules', {'jwt': None}):
            result = _build_jwt('123', 'fake-key')
            assert result is None

    def test_returns_none_on_invalid_key(self):
        """Invalid PEM key produces None, not an exception."""
        result = _build_jwt('123', 'not-a-valid-pem-key')
        assert result is None


# ---------------------------------------------------------------------------
# Test: Test source retrieval
# ---------------------------------------------------------------------------

class TestFetchTestSource:

    def test_returns_none_without_test_id(self):
        """Non-OCP test names return None."""
        result = _fetch_test_source(
            'some-random-test', github_token='tok',
        )
        assert result is None

    def test_returns_none_without_token(self):
        result = _fetch_test_source('OCP-42204 test', github_token=None)
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_retrieves_source_successfully(self, mock_get):
        """Happy path: code search finds a file, content is fetched."""
        # Mock code search response
        search_resp = MagicMock()
        search_resp.status_code = 200
        search_resp.json.return_value = {
            'total_count': 1,
            'items': [{
                'path': 'ote/test/e2e/wmco_test.go',
                'url': 'https://api.github.com/repos/o/r/contents/test.go',
            }],
        }

        # Mock file content response
        encoded_source = base64.b64encode(
            SAMPLE_GO_SOURCE.encode()
        ).decode()
        content_resp = MagicMock()
        content_resp.status_code = 200
        content_resp.json.return_value = {
            'encoding': 'base64',
            'content': encoded_source,
        }

        mock_get.side_effect = [search_resp, content_resp]

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_test_source(
                'OCP-42204 test', github_token='tok',
                config_path=config_path,
            )

        assert result is not None
        assert result['test_id'] == 'OCP-42204'
        assert 'OCP-42204' in result['source']
        assert result['repo'] == AI_DEFAULT_SOURCE_TEST_REPO

    @patch('src.ai.analyzer.requests.get')
    def test_fail_open_on_api_error(self, mock_get):
        """API errors return None instead of raising."""
        mock_get.side_effect = Exception("network error")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_test_source(
                'OCP-42204 test', github_token='tok',
                config_path=config_path,
            )
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_fail_open_on_404(self, mock_get):
        """404 from code search returns None."""
        resp = MagicMock()
        resp.status_code = 404
        mock_get.return_value = resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_test_source(
                'OCP-42204 test', github_token='tok',
                config_path=config_path,
            )
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_rejects_non_github_url(self, mock_get):
        """SSRF guard: file URLs not on api.github.com are rejected."""
        search_resp = MagicMock()
        search_resp.status_code = 200
        search_resp.json.return_value = {
            'total_count': 1,
            'items': [{
                'path': 'test.go',
                'url': 'https://evil.example.com/repos/o/r/contents/test.go',
            }],
        }
        mock_get.return_value = search_resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_test_source(
                'OCP-42204 test', github_token='tok',
                config_path=config_path,
            )

        assert result is None
        # Only the code-search request should have been made;
        # the malicious file URL must NOT be fetched.
        assert mock_get.call_count == 1

    @patch('src.ai.analyzer.requests.get')
    def test_truncation(self, mock_get):
        """Source content is truncated to max_source_chars via function extraction."""
        # Build a large Go source that contains the test ID inside a
        # function so the function-extraction path is exercised.
        large_body = "    // filler line\n" * 500
        large_source = (
            "func TestBigFunc() {\n"
            f"    // OCP-12345 is validated here\n"
            f"{large_body}"
            "}\n"
        )
        search_resp = MagicMock()
        search_resp.status_code = 200
        search_resp.json.return_value = {
            'total_count': 1,
            'items': [{
                'path': 'test.go',
                'url': 'https://api.github.com/repos/o/r/contents/test.go',
            }],
        }
        content_resp = MagicMock()
        content_resp.status_code = 200
        content_resp.json.return_value = {
            'encoding': 'base64',
            'content': base64.b64encode(large_source.encode()).decode(),
        }
        mock_get.side_effect = [search_resp, content_resp]

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir, ai_section={
                'source_retrieval': {'max_source_chars': 500}
            })
            result = _fetch_test_source(
                'OCP-12345 test', github_token='tok',
                config_path=config_path,
            )

        assert result is not None
        # Source is truncated (500 chars + truncation marker)
        assert len(result['source']) <= 520
        assert '... [truncated]' in result['source']


# ---------------------------------------------------------------------------
# Test: Extract test function
# ---------------------------------------------------------------------------

class TestExtractTestFunction:

    def test_extracts_function_containing_test_id(self):
        snippet = _extract_test_function(SAMPLE_GO_SOURCE, 'OCP-42204', 2000)
        assert 'OCP-42204' in snippet
        assert 'func TestOCPExample' in snippet

    def test_fallback_when_id_not_found(self):
        snippet = _extract_test_function(SAMPLE_GO_SOURCE, 'OCP-99999', 100)
        # Returns first max_chars of source as fallback
        assert len(snippet) <= 100

    def test_truncates_long_function(self):
        long_func = "func Test() {\n" + "line\n" * 5000 + "}\n"
        snippet = _extract_test_function(long_func, 'line', 200)
        assert len(snippet) <= 220  # 200 + truncation marker


# ---------------------------------------------------------------------------
# Test: Component detection
# ---------------------------------------------------------------------------

class TestDetectComponent:

    def test_detects_wmco(self):
        assert _detect_component(
            'windows-machine-config-operator pod crashed'
        ) == 'wmco'

    def test_detects_wmco_abbreviation(self):
        assert _detect_component('WMCO reconciliation failed') == 'wmco'

    def test_detects_csi_proxy(self):
        assert _detect_component('csi-proxy daemonset not ready') == 'csi-proxy'

    def test_detects_hybrid_overlay(self):
        assert _detect_component(
            'hybrid-overlay-node certificate rotation'
        ) == 'hybrid-overlay'

    def test_detects_kubelet(self):
        assert _detect_component('kubelet not responding') == 'kubelet'

    def test_returns_none_for_unknown(self):
        assert _detect_component('some random error') is None

    def test_returns_none_for_empty(self):
        assert _detect_component('') is None

    def test_no_false_positive_kubelet_substring(self):
        """'kubelet' word-boundary regex must not match 'kubeletconfig'."""
        # Positive case: standalone 'kubelet' matches.
        assert _detect_component('the kubelet crashed') == 'kubelet'
        # Negative case: 'kubeletconfig' should NOT match.
        assert _detect_component('kubeletconfig error') is None


# ---------------------------------------------------------------------------
# Test: Component context retrieval
# ---------------------------------------------------------------------------

class TestFetchComponentContext:

    def test_returns_none_without_token(self):
        result = _fetch_component_context('wmco', github_token=None)
        assert result is None

    def test_returns_none_for_unknown_component(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_component_context(
                'unknown-thing', github_token='tok',
                config_path=config_path,
            )
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_retrieves_commits_successfully(self, mock_get):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = [
            {
                'sha': 'abc12345678',
                'commit': {
                    'message': 'Fix WMCO reconciliation\nDetails here',
                    'committer': {'date': '2026-12-01T10:00:00Z'},
                },
            },
        ]
        mock_get.return_value = resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_component_context(
                'wmco', github_token='tok', config_path=config_path,
            )

        assert result is not None
        assert result['component'] == 'wmco'
        assert len(result['commits']) == 1
        assert result['commits'][0]['sha'] == 'abc12345'
        assert result['commits'][0]['message'] == 'Fix WMCO reconciliation'

    @patch('src.ai.analyzer.requests.get')
    def test_fail_open_on_error(self, mock_get):
        mock_get.side_effect = Exception("connection refused")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _fetch_component_context(
                'wmco', github_token='tok', config_path=config_path,
            )
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_partial_match_component(self, mock_get):
        """Component names are matched partially."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = []
        mock_get.return_value = resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            # 'windows-machine-config-operator' should match the 'wmco' key
            # or 'windows-machine-config-operator' key
            result = _fetch_component_context(
                'windows-machine-config-operator',
                github_token='tok', config_path=config_path,
            )
        # Empty commits list → None
        assert result is None


# ---------------------------------------------------------------------------
# Test: _check_test_repo_recent_changes with new defaults
# ---------------------------------------------------------------------------

class TestCheckTestRepoRecentChanges:

    @patch('src.ai.analyzer.requests.get')
    def test_uses_wmco_defaults(self, mock_get):
        """Default repo is WMCO, not OTP."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {'total_count': 0}
        mock_get.return_value = resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            _check_test_repo_recent_changes(
                'OCP-42204 test',
                github_token='tok',
                config_path=config_path,
            )

        # Verify the search URL uses the correct repo
        call_url = mock_get.call_args[0][0]
        assert 'windows-machine-config-operator' in call_url
        assert 'openshift-tests-private' not in call_url
        assert 'ote/test/e2e' in call_url or 'ote%2Ftest%2Fe2e' in call_url

    @patch.dict(os.environ, {}, clear=True)
    def test_returns_none_without_token(self):
        reset_cached_token()
        result = _check_test_repo_recent_changes('OCP-42204')
        assert result is None

    def test_returns_none_for_non_ocp_test(self):
        result = _check_test_repo_recent_changes(
            'random-test', github_token='tok',
        )
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_fail_open_on_exception(self, mock_get):
        mock_get.side_effect = Exception("timeout")
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            result = _check_test_repo_recent_changes(
                'OCP-42204 test',
                github_token='tok',
                config_path=config_path,
            )
        assert result is None

    @patch('src.ai.analyzer.requests.get')
    def test_respects_explicit_repo_override(self, mock_get):
        """Explicit repo= parameter overrides config."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {'total_count': 0}
        mock_get.return_value = resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            _check_test_repo_recent_changes(
                'OCP-42204 test',
                repo='custom/repo',
                path='custom/path',
                github_token='tok',
                config_path=config_path,
            )

        call_url = mock_get.call_args[0][0]
        assert 'custom/repo' in call_url


# ---------------------------------------------------------------------------
# Test: Auth integration with _check_test_repo_recent_changes
# ---------------------------------------------------------------------------

class TestAuthIntegration:

    def setup_method(self):
        reset_cached_token()

    @patch('src.ai.analyzer.requests.get')
    @patch.dict(os.environ, {'GITHUB_TOKEN': 'env-token'}, clear=False)
    def test_uses_env_token_when_no_app_creds(self, mock_get):
        """Falls back to GITHUB_TOKEN when app creds are absent."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {'total_count': 0}
        mock_get.return_value = resp

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = _write_config(tmpdir)
            _check_test_repo_recent_changes(
                'OCP-42204 test', config_path=config_path,
            )

        # Verify the token was used in the Authorization header
        call_kwargs = mock_get.call_args
        headers = call_kwargs[1].get('headers', call_kwargs.kwargs.get('headers', {}))
        assert 'env-token' in headers.get('Authorization', '')
