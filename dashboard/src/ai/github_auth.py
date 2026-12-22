"""GitHub authentication for AI source retrieval.

Provides a layered token-selection strategy:
1. User OAuth token (per-session, from the Flask OAuth flow)
2. GitHub App installation token (server-side, minted from app credentials)
3. GITHUB_TOKEN environment variable (legacy fallback)

GitHub App credentials are read from environment variables that map to
Kubernetes Secret keys:
  GITHUB_APP_ID            — numeric app ID
  GITHUB_APP_PRIVATE_KEY   — PEM-encoded RSA private key
  GITHUB_APP_INSTALLATION_ID — numeric installation ID

Installation tokens are cached in-process and refreshed when they
expire (GitHub issues them for 1 hour; we refresh at 55 minutes).
"""

import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Installation tokens last 60 minutes; refresh 5 minutes early.
_TOKEN_REFRESH_MARGIN = 300


class _CachedInstallationToken:
    """In-process cache for a GitHub App installation token."""

    def __init__(self):
        self.token: Optional[str] = None
        self.expires_at: float = 0.0


_cached = _CachedInstallationToken()


def _build_jwt(app_id: str, private_key_pem: str) -> Optional[str]:
    """Build a signed JWT for GitHub App authentication.

    Returns the encoded JWT string, or None if the jwt library is
    unavailable or the key is invalid.
    """
    try:
        import jwt as pyjwt
    except ImportError:
        logger.debug("PyJWT not installed; GitHub App auth unavailable")
        return None

    now = int(time.time())
    payload = {
        'iat': now - 60,       # issued at (clock drift allowance)
        'exp': now + 600,      # 10-minute max for GitHub App JWTs
        'iss': app_id,
    }
    try:
        return pyjwt.encode(payload, private_key_pem, algorithm='RS256')
    except Exception as e:
        logger.warning("Failed to sign GitHub App JWT: %s", e)
        return None


def _mint_installation_token(
    app_id: str,
    private_key_pem: str,
    installation_id: str,
    timeout: float = 10,
) -> Optional[str]:
    """Mint a new GitHub App installation token.

    Returns the token string on success, None on failure.  Failures are
    logged but never raised — retrieval must fail open.
    """
    encoded_jwt = _build_jwt(app_id, private_key_pem)
    if not encoded_jwt:
        return None

    import requests

    url = (
        f'https://api.github.com/app/installations/'
        f'{installation_id}/access_tokens'
    )
    headers = {
        'Authorization': f'Bearer {encoded_jwt}',
        'Accept': 'application/vnd.github+json',
    }
    try:
        resp = requests.post(url, headers=headers, timeout=timeout)
        if resp.status_code != 201:
            logger.warning(
                "GitHub App token mint returned %d: %s",
                resp.status_code, resp.text[:200],
            )
            return None
        data = resp.json()
        return data.get('token')
    except Exception as e:
        logger.debug("GitHub App token mint failed: %s", e)
        return None


def get_app_installation_token(timeout: float = 10) -> Optional[str]:
    """Return a valid GitHub App installation token, minting if needed.

    Uses in-process caching; thread-safe enough for a gunicorn
    pre-fork worker (each worker has its own cache).
    """
    now = time.time()
    if _cached.token and now < _cached.expires_at:
        return _cached.token

    app_id = os.environ.get('GITHUB_APP_ID', '').strip()
    private_key = os.environ.get('GITHUB_APP_PRIVATE_KEY', '').strip()
    installation_id = os.environ.get(
        'GITHUB_APP_INSTALLATION_ID', ''
    ).strip()

    if not (app_id and private_key and installation_id):
        return None

    token = _mint_installation_token(
        app_id, private_key, installation_id, timeout=timeout,
    )
    if token:
        _cached.token = token
        # Refresh 5 minutes before the 1-hour expiry.
        _cached.expires_at = now + 3600 - _TOKEN_REFRESH_MARGIN
        logger.debug("Minted new GitHub App installation token")
    return token


def get_github_token(
    user_oauth_token: Optional[str] = None,
    timeout: float = 10,
) -> Optional[str]:
    """Select the best available GitHub token.

    Priority:
      1. ``user_oauth_token`` — per-session user OAuth token
      2. GitHub App installation token (minted from env-var credentials)
      3. ``GITHUB_TOKEN`` environment variable (legacy PAT)

    Returns the token string, or None if no auth is available.
    """
    if user_oauth_token:
        return user_oauth_token

    app_token = get_app_installation_token(timeout=timeout)
    if app_token:
        return app_token

    env_token = os.environ.get('GITHUB_TOKEN', '').strip()
    return env_token or None


def reset_cached_token():
    """Clear the cached installation token (for testing)."""
    _cached.token = None
    _cached.expires_at = 0.0
