"""
gcsweb HTML Scraper Collector

Scrapes OpenShift CI's gcsweb interface to get Prow test results.
Supports both public (gcsweb-ci) and private (gcsweb-qe-private-deck-ci) instances.
Private instances require an API token via API_KEY environment variable.
"""

import os
import re
import json
import time
import fnmatch
import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import List, Dict, Any, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from urllib.parse import quote

import requests

from .base import BaseCollector, TestResult, JobRun, TestStatus

logger = logging.getLogger(__name__)


class GCSWebLinkParser(HTMLParser):
    """HTML parser to extract directory/file links from gcsweb"""

    def __init__(self):
        super().__init__()
        self.links = []
        self.current_link = None

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            for attr, value in attrs:
                if attr == 'href' and value.startswith('/gcs/'):
                    self.current_link = value

    def handle_data(self, data):
        # Capture link text (build IDs, file names, etc.)
        if self.current_link:
            self.links.append((self.current_link, data.strip()))
            self.current_link = None


class GCSWebCollector(BaseCollector):
    """Collector for gcsweb web interface"""

    DEFAULT_OTE_TEST_ID_PATTERN = (
        r'Author:[^-]+-(?:[A-Za-z][A-Za-z0-9]*-)*'
        r'(?:Critical|High|Medium|Low)-(\d{5})-'
    )

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)

        self.GCSWEB_BASE_URL = config.get('url', 'https://gcsweb-qe-private-deck-ci.apps.ci.l2s4.p1.openshiftapps.com')
        self.BUCKET = config.get('bucket', 'qe-private-deck')
        self._private_source_enabled = config.get(
            'private_source_enabled', True)

        # Optional public gcsweb instance for postsubmit jobs from
        # public repos (e.g. test-platform-results bucket).
        self._postsubmit_gcsweb = config.get('postsubmit_gcsweb')
        # Set of job names resolved from the public bucket.
        self._public_jobs: set = set()

        # Pre-register exact jobs that live in the public bucket. Keep the
        # legacy postsubmit key for backwards compatibility.
        for key in ('postsubmit_job_names', 'public_job_names'):
            for job in config.get(key, []):
                if self._postsubmit_gcsweb:
                    self._public_jobs.add(job)

        # Resolve prefix-based postsubmit job discovery via GCS JSON API.
        # This avoids listing the entire logs/ directory (times out on
        # large public buckets) by using prefix+delimiter filtering.
        if self._postsubmit_gcsweb:
            markers = config.get('public_job_name_markers', [])
            for prefix in config.get('postsubmit_job_prefixes', []):
                discovered = self._resolve_prefix(
                    self._postsubmit_gcsweb['bucket'], prefix)
                if markers:
                    discovered = [
                        job for job in discovered
                        if any(marker in job for marker in markers)
                    ]
                self._public_jobs.update(discovered)

        self._token_expired_warned = False

        # Set by health_check(): details when the primary (private)
        # source is down but collection continues from the public one.
        self.health_warning: Optional[str] = None
        self.health_error: Optional[str] = None

        # Job names produced by the last pattern resolution. None until
        # collection runs; an empty list means the run resolved nothing.
        self.last_resolved_jobs: Optional[List[str]] = None

        self.session = requests.Session()
        headers = {'User-Agent': 'CI-Dashboard-Collector/1.0'}

        api_token = config.get('api_token') or os.environ.get('API_KEY')
        if api_token and self._private_source_enabled:
            headers['Authorization'] = f'Bearer {api_token}'
            logger.info("[gcsweb] Using API token for authentication")
        elif self._private_source_enabled:
            logger.warning("[gcsweb] No API token found - private gcsweb instances will return 403")

        self.session.headers.update(headers)

        self._public_session = requests.Session()
        self._public_session.headers.update({
            'User-Agent': 'CI-Dashboard-Collector/1.0'
        })
        # None until probed, then records whether public gcsweb should be
        # used. When it is down, public bucket reads fall back to the GCS
        # JSON/media APIs instead of retrying a known-broken frontend.
        self._public_gcsweb_available: Optional[bool] = None

    @staticmethod
    def _resolve_prefix(bucket: str, prefix: str) -> List[str]:
        """Discover job names in a GCS bucket matching a prefix.

        Uses the GCS JSON API with prefix+delimiter to list only matching
        job directories, avoiding a full listing of the logs/ directory.
        """
        url = (f"https://storage.googleapis.com/storage/v1/b/{bucket}/o"
               f"?prefix=logs/{prefix}&delimiter=/")
        try:
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            prefixes = resp.json().get('prefixes', [])
            jobs = [p.removeprefix('logs/').rstrip('/') for p in prefixes]
            if jobs:
                logger.info(f"[gcsweb] Prefix '{prefix}' resolved "
                            f"{len(jobs)} job(s) from {bucket}")
            return jobs
        except Exception as exc:
            logger.warning(f"[gcsweb] Prefix resolution failed for "
                           f"'{prefix}' in {bucket}: {exc}")
            return []

    @property
    def public_jobs(self) -> List[str]:
        """Return configured and discovered public job names."""
        return sorted(self._public_jobs)

    @property
    def name(self) -> str:
        return "gcsweb"

    def _check_source(self, session: requests.Session, base_url: str,
                      bucket: str, token_hint: bool = True) -> tuple:
        """Probe a single gcsweb instance.

        Returns ``(ok, error_message)``. Retries up to 3 times on HTTP
        403 to avoid false positives from transient errors (stale
        connections, rate limiting, server hiccups). Only reports token
        expiry after all retries are exhausted.
        """
        max_retries = 3
        url = f"{base_url}/gcs/{bucket}/"

        for attempt in range(max_retries):
            try:
                response = session.get(url, timeout=30)
                if response.status_code == 403:
                    if attempt < max_retries - 1:
                        logger.warning(
                            "[gcsweb] Health check got HTTP 403 "
                            "(attempt %d/%d), retrying...",
                            attempt + 1, max_retries)
                        time.sleep(2)
                        continue
                    error = (f"GCSWeb returned HTTP 403 for "
                             f"{base_url} - API token expired or missing.")
                    if token_hint:
                        error += (
                            " Renew at: https://oauth-openshift.apps.ci.l2s4"
                            ".p1.openshiftapps.com/oauth/token/request "
                            "then set API_KEY environment variable on the "
                            "deployment.")
                    return False, error
                if response.status_code != 200:
                    return False, (f"GCSWeb returned HTTP "
                                   f"{response.status_code}"
                                   f" - check URL: {base_url}")
                return True, None
            except Exception:
                logger.exception("[gcsweb] Health check failed for %s",
                                 base_url)
                return False, f"Cannot reach GCSWeb at {base_url}"

        return False, f"Cannot reach GCSWeb at {base_url}"

    def health_check(self) -> bool:
        """Check that at least one configured gcsweb source is usable.

        Sets ``self.health_error`` when no source is usable, and
        ``self.health_warning`` when the primary (private) instance is
        unavailable but the public instance still works.

        The primary instance is only a hard requirement when no public
        source is configured: a private gcsweb outage (HTTP 500 from the
        service itself, or an expired token) must not block collection
        of public postsubmit jobs. Failures for individual private jobs
        already degrade to empty listings in ``_list_directory``.
        """
        self.health_error = None
        self.health_warning = None

        if not self._private_source_enabled:
            if not self._postsubmit_gcsweb:
                self.health_error = "No public GCS source configured"
                return False
            public_url = self._postsubmit_gcsweb['url']
            public_bucket = self._postsubmit_gcsweb['bucket']
            public_ok, public_error = self._check_source(
                self._public_session, public_url, public_bucket,
                token_hint=False)
            self._public_gcsweb_available = public_ok
            if public_ok:
                return True
            gcs_ok, gcs_error = self._check_public_bucket(public_bucket)
            if gcs_ok:
                logger.warning(
                    "[gcsweb] Public GCSWeb unavailable (%s). "
                    "Continuing through the public GCS API.", public_error)
                return True
            self.health_error = (
                f"Public GCSWeb unavailable: {public_error}; "
                f"public GCS API unavailable: {gcs_error}")
            return False

        primary_ok, primary_error = self._check_source(
            self.session, self.GCSWEB_BASE_URL, self.BUCKET)
        if primary_ok:
            return True

        self.health_error = primary_error

        if not self._postsubmit_gcsweb:
            return False

        public_url = self._postsubmit_gcsweb['url']
        public_bucket = self._postsubmit_gcsweb['bucket']
        public_ok, public_error = self._check_source(
            self._public_session, public_url, public_bucket,
            token_hint=False)
        self._public_gcsweb_available = public_ok
        if not public_ok:
            gcs_ok, gcs_error = self._check_public_bucket(public_bucket)
            if not gcs_ok:
                self.health_error = (
                    f"{primary_error}; public source also unavailable: "
                    f"{public_error}; public GCS API unavailable: "
                    f"{gcs_error}")
                return False

            self.health_warning = (
                f"{primary_error}; public GCSWeb unavailable: "
                f"{public_error}. Continuing through the public GCS API; "
                "private jobs will be skipped until the primary source "
                "recovers.")
            self.health_error = None
            logger.warning("[gcsweb] %s", self.health_warning)
            return True

        self.health_warning = primary_error
        self.health_error = None
        logger.warning(
            f"[gcsweb] Primary source {self.GCSWEB_BASE_URL} is "
            f"unavailable ({primary_error}). Continuing with public "
            f"source {public_url} - private jobs will be skipped until "
            "the primary source recovers.")
        return True

    def _map_status(self, status: str) -> TestStatus:
        """Map Prow status to normalized TestStatus"""
        status_map = {
            'SUCCESS': TestStatus.PASSED,
            'FAILURE': TestStatus.FAILED,
            'ABORTED': TestStatus.ERROR,
            'UNSTABLE': TestStatus.FAILED,
        }
        return status_map.get(status, TestStatus.UNKNOWN)

    def _strip_rehearse_prefix(self, job_name: str) -> str:
        """Strip rehearse-NNNNN- prefix from rehearse job names.

        Rehearse jobs have names like:
          rehearse-81646-periodic-ci-...-release-4.21-...
        Stripping the prefix lets the existing version regex work.
        """
        match = re.match(r'^rehearse-\d+-(.+)$', job_name)
        if match:
            return match.group(1)
        return job_name

    def _derive_job_type(self, job_name: str) -> str:
        """Derive job type from job name prefix.

        Returns one of: periodic, postsubmit, presubmit, rehearse.
        """
        if job_name.startswith('rehearse-'):
            return 'rehearse'
        if job_name.startswith('branch-ci-'):
            return 'postsubmit'
        if job_name.startswith('pull-ci-'):
            return 'presubmit'
        return 'periodic'

    def _is_public_path(self, path: str) -> bool:
        """Return True if *path* routes to the public gcsweb bucket."""
        if self._postsubmit_gcsweb:
            pub_bucket = self._postsubmit_gcsweb['bucket']
            if f'/gcs/{pub_bucket}/' in path:
                return True
        return False

    def _get_session(self, path: str) -> requests.Session:
        """Return the session for a GCS path.

        Public paths use an unauthenticated session so the private
        API token is never sent to the public gcsweb instance.
        """
        if self._is_public_path(path):
            return self._public_session
        return self.session

    def _get_base_url(self, path: str) -> str:
        """Return the gcsweb base URL for a GCS path.

        Paths containing the public bucket prefix use the public gcsweb
        instance when configured; all others use the primary instance.
        """
        if self._is_public_path(path):
            return self._postsubmit_gcsweb['url']
        return self.GCSWEB_BASE_URL

    @staticmethod
    def _gcs_api_url(bucket: str) -> str:
        """Return the object-listing endpoint for a public GCS bucket."""
        return f"https://storage.googleapis.com/storage/v1/b/{bucket}/o"

    def _check_public_bucket(self, bucket: str) -> tuple:
        """Check whether the anonymous GCS JSON API can read *bucket*."""
        try:
            response = self._public_session.get(
                self._gcs_api_url(bucket),
                params={'prefix': 'logs/', 'maxResults': 1},
                timeout=30)
            if response.status_code != 200:
                return False, (f"Public GCS API returned HTTP "
                               f"{response.status_code}")
            return True, None
        except Exception:
            logger.exception("[gcsweb] Public GCS API health check failed")
            return False, "Cannot reach public GCS API"

    def _public_gcs_object(self, path: str) -> Optional[tuple]:
        """Return ``(bucket, object_name)`` for a configured public path."""
        if not self._is_public_path(path):
            return None
        match = re.match(r'^/gcs/([^/]+)/(.*)$', path)
        if not match:
            return None
        return match.group(1), match.group(2)

    def _list_public_gcs_directory(
            self, path: str, errors: Optional[List[str]] = None) -> List[tuple]:
        """List a public bucket directory through the GCS JSON API."""
        parsed = self._public_gcs_object(path)
        if not parsed:
            return []
        bucket, prefix = parsed
        if prefix and not prefix.endswith('/'):
            prefix += '/'

        links = []
        page_token = None
        try:
            while True:
                params = {
                    'prefix': prefix,
                    'delimiter': '/',
                    'maxResults': 1000,
                }
                if page_token:
                    params['pageToken'] = page_token
                response = self._public_session.get(
                    self._gcs_api_url(bucket), params=params, timeout=120)
                response.raise_for_status()
                payload = response.json()

                for child_prefix in payload.get('prefixes', []):
                    relative = child_prefix[len(prefix):]
                    if relative and '/' not in relative.rstrip('/'):
                        links.append((f'/gcs/{bucket}/{child_prefix}',
                                      relative))

                for item in payload.get('items', []):
                    name = item.get('name', '')
                    relative = name[len(prefix):]
                    if relative and '/' not in relative:
                        links.append((f'/gcs/{bucket}/{name}', relative))

                page_token = payload.get('nextPageToken')
                if not page_token:
                    break
            return links
        except Exception as exc:
            logger.warning(
                f"[gcsweb] Error listing public GCS directory {path}: "
                f"{exc}")
            if errors is not None:
                errors.append(f"directory listing failed: {path}")
            return []

    def _fetch_public_gcs_file(
            self, path: str, errors: Optional[List[str]] = None,
            missing_ok: bool = False
    ) -> Optional[bytes]:
        """Fetch an object directly from a configured public GCS bucket."""
        parsed = self._public_gcs_object(path)
        if not parsed:
            return None
        bucket, object_name = parsed
        url = (f"https://storage.googleapis.com/{bucket}/"
               f"{quote(object_name, safe='/')}")
        try:
            response = self._public_session.get(url, timeout=30)
            response.raise_for_status()
            return response.content
        except Exception as exc:
            if (missing_ok and isinstance(exc, requests.HTTPError)
                    and exc.response is not None
                    and exc.response.status_code == 404):
                return None
            logger.warning(f"[gcsweb] Error fetching public GCS file "
                           f"{path}: {exc}")
            if errors is not None:
                errors.append(f"file fetch failed: {path}")
            return None

    def _warn_token_expired(self, status_code: int, url: str):
        """Log a single warning when the private API token is rejected."""
        if self._token_expired_warned:
            return
        self._token_expired_warned = True
        logger.error(
            f"[gcsweb] Private API token rejected (HTTP {status_code}) "
            f"for {url}. Renew at: "
            "https://oauth-openshift.apps.ci.l2s4.p1.openshiftapps.com"
            "/oauth/token/request -- then set API_KEY on the deployment. "
            "Public gcsweb collection will continue."
        )

    def _get_bucket_for_job(self, job_name: str) -> str:
        """Return the GCS bucket for a job name.

        Jobs resolved from the public bucket use that bucket; all
        others use the primary (private) bucket.
        """
        if self._postsubmit_gcsweb and job_name in self._public_jobs:
            return self._postsubmit_gcsweb['bucket']
        return self.BUCKET

    def _get_deck_url_for_bucket(self, bucket: str) -> str:
        """Return the Deck base URL for a given GCS bucket."""
        if (self._postsubmit_gcsweb
                and bucket == self._postsubmit_gcsweb.get('bucket')):
            return self._postsubmit_gcsweb.get(
                'deck_url', 'https://prow.ci.openshift.org')
        return ('https://qe-private-deck-ci.apps.ci.l2s4.p1'
                '.openshiftapps.com')

    def ocp_version_for_operator(
            self, operator_version: Optional[str]) -> Optional[str]:
        """Map a WMCO operator version to its target OCP version."""
        if not operator_version:
            return None
        match = re.match(r'^(\d+)\.(\d+)', operator_version)
        if not match:
            return None
        wmco_major, wmco_minor = match.groups()
        ocp_major = self.config.get('wmco_version_map', {}).get(wmco_major)
        if ocp_major is None:
            major = int(wmco_major)
            if major <= 6:
                return None
            ocp_major = str(major - 6)
        return f'{ocp_major}.{wmco_minor}'

    def job_version(self, job_name: str) -> str:
        """Return the OCP version a job name maps to.

        Uses the same derivation as collection, so FBC postsubmit jobs
        named with a WMCO version (``-v10-22-``) map to their OCP
        version (4.22) and branch jobs use ``branch_version_map``.
        Returns ``'unknown'`` when nothing in the name identifies a
        version.
        """
        return self._extract_metadata(job_name).get('version', 'unknown')

    def _extract_metadata(self, job_name: str) -> Dict[str, str]:
        """Extract version and platform from job name"""
        metadata = {'version': 'unknown', 'platform': 'unknown'}

        # Strip rehearse prefix so existing patterns can match
        effective_name = self._strip_rehearse_prefix(job_name)

        # Extract version from release-X.Y pattern
        version_match = re.search(r'release-(\d+\.\d+)', effective_name)
        if version_match:
            metadata['version'] = version_match.group(1)
        else:
            # Try WMCO FBC postsubmit version format: v10-21, v11-0
            wmco_match = re.search(r'-v(\d+)-(\d+)-', effective_name)
            if wmco_match:
                wmco_major = wmco_match.group(1)
                wmco_minor = wmco_match.group(2)
                wmco_map = self.config.get('wmco_version_map', {})
                ocp_major = wmco_map.get(wmco_major)
                if ocp_major:
                    metadata['version'] = f'{ocp_major}.{wmco_minor}'
                else:
                    # Fallback: WMCO major - 6 = OCP major
                    ocp_major = str(int(wmco_major) - 6)
                    metadata['version'] = f'{ocp_major}.{wmco_minor}'
            else:
                # FBC postsubmit jobs without a version variant use a
                # dedicated config key because their target OCP version
                # may differ from the branch_version_map default.
                fbc_default = self.config.get('fbc_default_version')
                if fbc_default and effective_name.startswith('branch-ci-') and '-fbc-' in effective_name:
                    metadata['version'] = fbc_default
                else:
                    # Check branch_version_map for branch-based jobs (e.g., "main" -> "5.0")
                    branch_map = self.config.get('branch_version_map', {})
                    for branch, version in branch_map.items():
                        if f'-{branch}-' in effective_name or effective_name.endswith(f'-{branch}'):
                            metadata['version'] = version
                            break

        # Extract platform
        platforms = ['aws', 'gcp', 'azure', 'vsphere', 'nutanix', 'metal', 'ovirt', 'openstack']
        for platform in platforms:
            if platform in job_name.lower():
                metadata['platform'] = platform
                break

        return metadata

    def _list_directory(
            self, path: str, errors: Optional[List[str]] = None) -> List[tuple]:
        """
        List contents of a directory in gcsweb

        Returns: List of (link_path, link_text) tuples
        """
        if (self._is_public_path(path)
                and self._public_gcsweb_available is False):
            return self._list_public_gcs_directory(path, errors)

        url = f"{self._get_base_url(path)}{path}"
        session = self._get_session(path)

        try:
            response = session.get(url, timeout=120)
            if response.status_code in (401, 403) and not self._is_public_path(path):
                self._warn_token_expired(response.status_code, url)
                if errors is not None:
                    errors.append(f"directory access denied: {path}")
                return []
            response.raise_for_status()

            # Parse HTML to extract links
            parser = GCSWebLinkParser()
            parser.feed(response.text)
            if self._is_public_path(path):
                self._public_gcsweb_available = True

            # Filter out parent directory link (..)
            return [(link, text) for link, text in parser.links if text != '..']

        except Exception as e:
            if self._is_public_path(path):
                self._public_gcsweb_available = False
                logger.warning(
                    f"[gcsweb] Public gcsweb listing failed for {path}: "
                    f"{e}; falling back to the GCS JSON API")
                return self._list_public_gcs_directory(path, errors)
            logger.warning(f"[gcsweb] Error listing directory {path}: {e}")
            if errors is not None:
                errors.append(f"directory listing failed: {path}")
            return []

    def _list_job_runs(
        self,
        job_name: str,
        start_date: datetime,
        end_date: datetime,
        max_results: int = 100
    ) -> List[Dict[str, Any]]:
        """
        List job runs for a specific job within date range

        Returns list of run info: [{'job_name': ..., 'build_id': ..., 'path': ...}, ...]
        """
        bucket = self._get_bucket_for_job(job_name)
        job_path = f"/gcs/{bucket}/logs/{job_name}/"
        links = self._list_directory(job_path)

        runs = []
        for link_path, link_text in links:
            # Build IDs are directory names (usually timestamps)
            build_id = link_text.rstrip('/')

            # Try to parse as timestamp
            try:
                if build_id.isdigit() and len(build_id) == 10:
                    # Unix timestamp
                    build_timestamp = datetime.fromtimestamp(int(build_id))
                else:
                    # Try parsing as date format
                    build_timestamp = datetime.strptime(build_id[:10], '%Y-%m-%d') if '-' in build_id else None
            except (ValueError, OSError):
                build_timestamp = None

            # Filter by date if timestamp available
            if build_timestamp:
                if not (start_date <= build_timestamp <= end_date):
                    continue

            runs.append({
                'job_name': job_name,
                'build_id': build_id,
                'path': link_path.rstrip('/'),
                'timestamp': build_timestamp
            })

        # Prow build IDs are monotonic 19-digit values rather than Unix
        # timestamps. Direct GCS listings are ascending, so use the numeric
        # build ID when no timestamp can be derived to keep newest runs first.
        def run_order(run):
            if run['timestamp']:
                return run['timestamp'].timestamp()
            if run['build_id'].isdigit():
                return int(run['build_id'])
            return 0

        runs = sorted(runs, key=run_order, reverse=True)

        if not runs:
            logger.warning(f"[gcsweb] No builds found for job: {job_name}")

        return runs[:max_results]

    def _fetch_file(
            self, path: str, errors: Optional[List[str]] = None,
            missing_ok: bool = False
    ) -> Optional[bytes]:
        """Fetch a file from gcsweb.

        Returns None when the response is an HTML viewer page (gcsweb
        returns 200 OK with its directory-browser UI instead of 404
        when a file does not exist). With *missing_ok*, a confirmed
        missing file (404 or the HTML viewer page) is not recorded as
        an error; transient failures still are.
        """
        if (self._is_public_path(path)
                and self._public_gcsweb_available is False):
            return self._fetch_public_gcs_file(path, errors,
                                               missing_ok=missing_ok)

        url = f"{self._get_base_url(path)}{path}"
        session = self._get_session(path)

        try:
            response = session.get(url, timeout=30)
            if response.status_code in (401, 403) and not self._is_public_path(path):
                self._warn_token_expired(response.status_code, url)
                if errors is not None:
                    errors.append(f"file access denied: {path}")
                return None
            response.raise_for_status()
            ct = response.headers.get('Content-Type', '')
            if 'text/html' in ct:
                if errors is not None and not missing_ok:
                    errors.append(f"file returned HTML: {path}")
                return None
            if self._is_public_path(path):
                self._public_gcsweb_available = True
            return response.content
        except Exception as e:
            if (missing_ok and isinstance(e, requests.HTTPError)
                    and e.response is not None
                    and e.response.status_code == 404):
                return None
            if self._is_public_path(path):
                self._public_gcsweb_available = False
                logger.warning(
                    f"[gcsweb] Public gcsweb fetch failed for {path}: "
                    f"{e}; falling back to the GCS media endpoint")
                return self._fetch_public_gcs_file(path, errors,
                                                   missing_ok=missing_ok)
            logger.warning(f"[gcsweb] Error fetching file {path}: {e}")
            if errors is not None:
                errors.append(f"file fetch failed: {path}")
            return None

    def _fetch_finished_json(self, run_path: str) -> Optional[Dict[str, Any]]:
        """Fetch finished.json for a job run"""
        content = self._fetch_file(f"{run_path}/finished.json")
        if content:
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                return None
        return None

    def _fetch_junit_xml_files(
            self, run_path: str) -> tuple[List[tuple], bool]:
        """Fetch JUnit XML files and report snapshot completeness.

        Returns ``(junit_files, collection_complete)``: junit_files is a
        list of (ET.Element, file_path) tuples; collection_complete is
        False when any listing or fetch error occurred. Callers that
        ignore completeness can discard the second value.
        """
        junit_files = []
        errors = []
        self._find_xml_recursive(
            f"{run_path}/artifacts/", junit_files, depth=0, max_depth=6,
            errors=errors)
        return junit_files, not errors

    def _derive_log_url(self, xml_path: str) -> str:
        """Derive the step-level build-log.txt URL from the JUnit XML path.
        XML at: /gcs/bucket/logs/job/build/artifacts/{step}/.../junit/file.xml
        Log at: {GCSWEB_BASE_URL}/gcs/bucket/logs/job/build/artifacts/{step}/build-log.txt"""
        artifacts_idx = xml_path.find('/artifacts/')
        if artifacts_idx == -1:
            return ''
        after_artifacts = xml_path[artifacts_idx + len('/artifacts/'):]
        step_name = after_artifacts.split('/')[0]
        step_dir = xml_path[:artifacts_idx] + '/artifacts/' + step_name
        return f"{self._get_base_url(xml_path)}{step_dir}/build-log.txt"

    def _find_xml_recursive(
            self, path: str, results: list, depth: int, max_depth: int,
            errors: Optional[List[str]] = None):
        """Recursively search for XML test result files in artifacts.
        Appends (ET.Element, file_path) tuples to results."""
        if depth >= max_depth:
            return

        links = self._list_directory(path, errors)

        for link_path, link_text in links:
            if link_text.endswith('.xml'):
                content = self._fetch_file(link_path, errors)
                if content:
                    try:
                        root = ET.fromstring(content)
                        if root.tag in ('testsuites', 'testsuite'):
                            results.append((root, link_path))
                            logger.info(f"[gcsweb] Found JUnit XML: {link_text} at depth {depth}")
                    except ET.ParseError:
                        if errors is not None:
                            errors.append(f"invalid JUnit XML: {link_path}")
                        continue
                elif content == b'' and errors is not None:
                    # HTTP 200 with an empty body: the snapshot is
                    # incomplete, not empty. Recording an error keeps the
                    # stored rows from being replaced by a zero-test run.
                    errors.append(f"empty JUnit XML: {link_path}")
            elif link_text.endswith('/') and link_text not in ('../', './'):
                self._find_xml_recursive(
                    link_path, results, depth + 1, max_depth, errors)

    def _parse_junit_xml(self, junit_root: ET.Element, job_name: str, build_id: str, metadata: Dict[str, str], log_url: str = '', job_url: str = '', job_type: str = None) -> List[TestResult]:
        """Parse JUnit XML and extract test results"""
        results = []

        # Fallback job_url for callers that don't provide one
        if not job_url:
            bucket = self._get_bucket_for_job(job_name)
            deck_url = self._get_deck_url_for_bucket(bucket)
            job_url = (
                f"{deck_url}"
                f"/view/gs/{bucket}/logs/{job_name}/{build_id}"
            )

        # Find all testcase elements directly to avoid visiting the same
        # testcase multiple times when testsuites are nested.
        for testcase in junit_root.findall('.//testcase'):
            name = testcase.get('name', 'unknown')

            test_filter = self.config.get('test_suite_filter', '')
            if test_filter and test_filter not in name:
                continue

            time = float(testcase.get('time', 0))

            failure = testcase.find('failure')
            error = testcase.find('error')
            skipped = testcase.find('skipped')

            if skipped is not None:
                status = TestStatus.SKIPPED
                error_msg = skipped.get('message')
            elif failure is not None:
                status = TestStatus.FAILED
                error_msg = self._build_error_message(failure, testcase)
            elif error is not None:
                status = TestStatus.ERROR
                error_msg = self._build_error_message(error, testcase)
            else:
                status = TestStatus.PASSED
                error_msg = None

            test_name, test_description = self._extract_test_name(name)

            result = TestResult(
                test_name=test_name,
                status=status,
                timestamp=datetime.now(),
                duration_seconds=time,
                error_message=error_msg,
                job_name=job_name,
                build_id=build_id,
                version=metadata['version'],
                platform=metadata['platform'],
                test_description=test_description,
                job_url=job_url,
                log_url=log_url or None,
                job_type=job_type
            )
            results.append(result)

        return results

    def _build_error_message(self, element: ET.Element, testcase: ET.Element) -> str:
        """Build full error message from JUnit failure/error element and testcase output."""
        parts = []
        msg = element.get('message')
        if msg:
            parts.append(msg)
        if element.text and element.text.strip():
            text = element.text.strip()
            if text != msg:
                parts.append(text)
        system_out = testcase.find('system-out')
        if system_out is not None and system_out.text and system_out.text.strip():
            parts.append('\nTest Output:\n' + system_out.text.strip())
        return '\n'.join(parts) if parts else 'Unknown error'

    def _extract_test_name(self, raw_name: str) -> tuple[str, str]:
        """
        Extract clean test name and description from raw name

        Returns: (test_id, description)
        """
        ocp_match = re.search(r'OCP-\d+', raw_name)

        if not ocp_match:
            pattern = self.config.get(
                'ote_test_id_pattern', self.DEFAULT_OTE_TEST_ID_PATTERN)
            try:
                ote_match = re.search(pattern, raw_name)
            except re.error:
                logger.warning("[gcsweb] Invalid ote_test_id_pattern")
                ote_match = None
            if ote_match:
                test_id = f"OCP-{ote_match.group(1)}"
                description = raw_name[ote_match.end(1):]
                description = re.sub(r'^[:\-\s]+', '', description)
                description = re.sub(r'[:\-\s]*\[[\w-]+\]', '',
                                     description)
                # Strip separators again: removing a bracket tag that
                # sat between the ID and the description leaves the
                # dash that followed the tag (e.g. "90117-[tag]-desc").
                return test_id, (description.strip(':- \t') or test_id)

        if ocp_match:
            test_id = ocp_match.group(0)

            # Look for [sig-windows] or similar bracket pattern and extract everything after it
            sig_match = re.search(r'\[sig-[\w-]+\]\s+[:\-\s]*(.+)', raw_name)
            if sig_match:
                description = sig_match.group(1)
            else:
                # Try other bracket patterns like [wmco]
                bracket_match = re.search(r'\[[\w-]+\]\s+[:\-\s]*(.+)', raw_name)
                if bracket_match:
                    description = bracket_match.group(1)
                else:
                    # No brackets, extract after OCP ID
                    after_id = raw_name.split(test_id, 1)[-1]
                    description = after_id.strip(':- \t')

            # Remove test suite prefix (if configured)
            test_suite_filter = self.config.get('test_suite_filter', '')
            if test_suite_filter:
                description = re.sub(rf'^{re.escape(test_suite_filter)}[-\s]+', '', description)
            description = re.sub(r'^Smokerun-[^\s]+\s+', '', description)

            # Remove [wmco] or similar prefixes at the start
            description = re.sub(r'^\[[\w-]+\][:\-\s]*', '', description)

            # Remove all bracketed tags like [Slow], [Disruptive], [Serial]
            description = re.sub(r'[:\-\s]*\[[\w-]+\]', '', description)

            return (test_id, description.strip(':- \t') if description else test_id)

        return (raw_name.strip(), raw_name.strip())

    def _fetch_operator_version_from_csv(
            self, run_path: str, errors: Optional[List[str]] = None
    ) -> Optional[str]:
        """Extract WMCO operator version from the ClusterServiceVersion artifact.

        The gather-extra CI step captures ``clusterserviceversions.json``
        which lists all installed CSVs including the WMCO operator.
        The file lives at::

            {run_path}/artifacts/{chain_dir}/gather-extra/artifacts/clusterserviceversions.json

        Returns the version string (e.g. "10.22.1") or None. A confirmed
        missing CSV file is not an error; a failed read (listing or
        fetch) is recorded in *errors* so callers can distinguish the
        two and retry failed reads.
        """
        artifacts_path = f"{run_path}/artifacts/"
        links = self._list_directory(artifacts_path, errors)

        skip_dirs = {'build-resources', 'release'}
        for link_path, link_text in links:
            if not link_text.endswith('/'):
                continue
            dir_name = link_text.rstrip('/')
            if dir_name in skip_dirs:
                continue

            csv_path = f"{link_path}gather-extra/artifacts/clusterserviceversions.json"
            content = self._fetch_file(csv_path, errors, missing_ok=True)
            if not content:
                continue

            try:
                data = json.loads(content)
                for item in data.get('items', []):
                    name = item.get('metadata', {}).get('name', '')
                    if name.startswith('windows-machine-config-operator'):
                        version = item.get('spec', {}).get('version')
                        if version:
                            return version
            except (json.JSONDecodeError, KeyError):
                continue

        return None

    def _resolve_patterns(self, patterns: List[str]) -> List[str]:
        """
        Resolve wildcard patterns to actual job names by listing the logs directory.
        Exact names (no wildcards) are passed through unchanged.

        When a public gcsweb instance is configured via
        ``postsubmit_gcsweb``, wildcard patterns are also resolved
        against its logs directory.  Jobs found in the public bucket
        are tracked in ``self._public_jobs`` so that subsequent
        methods use the correct base URL and bucket.
        """
        exact = []
        wildcards = []
        for p in patterns:
            if '*' in p or '?' in p:
                wildcards.append(p)
            else:
                exact.append(p)

        if not wildcards:
            return exact

        logger.info(f"[gcsweb] Resolving {len(wildcards)} wildcard pattern(s)...")
        matched = set()
        if self._private_source_enabled:
            logs_path = f"/gcs/{self.BUCKET}/logs/"
            all_jobs = self._list_directory(logs_path)

            for link_path, link_text in all_jobs:
                job_dir = link_text.rstrip('/')
                for pattern in wildcards:
                    if fnmatch.fnmatch(job_dir, pattern):
                        matched.add(job_dir)
                        break

            logger.info(f"[gcsweb] Wildcard patterns matched {len(matched)} job(s) "
                        f"in primary bucket")
        else:
            logger.info(
                "[gcsweb] Private source disabled; skipping primary "
                "bucket wildcard resolution")

        # Also resolve against the public bucket when configured.
        if self._postsubmit_gcsweb:
            pub_bucket = self._postsubmit_gcsweb['bucket']
            pub_logs_path = f"/gcs/{pub_bucket}/logs/"
            pub_jobs = self._list_directory(pub_logs_path)

            pub_matched = set()
            for link_path, link_text in pub_jobs:
                job_dir = link_text.rstrip('/')
                for pattern in wildcards:
                    if fnmatch.fnmatch(job_dir, pattern):
                        pub_matched.add(job_dir)
                        break

            if pub_matched:
                logger.info(
                    f"[gcsweb] Wildcard patterns matched "
                    f"{len(pub_matched)} job(s) in public bucket")
                self._public_jobs.update(pub_matched)
                matched.update(pub_matched)

        logger.info(f"[gcsweb] Wildcard patterns matched {len(matched)} "
                     f"job(s) total")
        return exact + sorted(matched)

    def _pr_logs_bucket(self, public: bool) -> Optional[str]:
        """Return the bucket that holds pr-logs for this mode.

        private  -> the primary (private) bucket
        public   -> the public bucket, or None when no public gcsweb
                    instance is configured
        """
        if public:
            if self._postsubmit_gcsweb:
                return self._postsubmit_gcsweb['bucket']
            return None
        if not self._private_source_enabled:
            return None
        return self.BUCKET

    def _list_recent_prs(self, repo: str, max_prs: int = 30, public: bool = False) -> List[str]:
        """List recent PR numbers under pr-logs/pull/{repo}/.

        Returns PR numbers sorted descending (most recent first), limited
        to *max_prs*. With *public*, the listing goes to the public bucket,
        so PR jobs that ran on the public Prow can be discovered.
        """
        bucket = self._pr_logs_bucket(public)
        if bucket is None:
            logger.warning(
                "[gcsweb] Skipping public pr-log source "
                f"{repo}: no public gcsweb instance configured"
            )
            return []
        path = f"/gcs/{bucket}/pr-logs/pull/{repo}/"
        links = self._list_directory(path)

        pr_numbers = []
        for _link_path, link_text in links:
            pr_num = link_text.rstrip('/')
            if pr_num.isdigit():
                pr_numbers.append(pr_num)

        # Sort descending (most recent PRs have higher numbers)
        pr_numbers.sort(key=int, reverse=True)
        return pr_numbers[:max_prs]

    def _list_pr_jobs(self, repo: str, pr_number: str, pattern: str, public: bool = False) -> List[Dict[str, Any]]:
        """List jobs under a PR directory that match *pattern* (fnmatch).

        Returns list of dicts with job_name, build_id, and path keys --
        same shape as ``_list_job_runs`` output so ``_process_run_single_pass``
        can consume them directly. With *public*, the paths are built from
        the public bucket.
        """
        bucket = self._pr_logs_bucket(public)
        if bucket is None:
            return []
        pr_path = f"/gcs/{bucket}/pr-logs/pull/{repo}/{pr_number}/"
        job_links = self._list_directory(pr_path)

        results = []
        for job_link_path, job_link_text in job_links:
            job_dir = job_link_text.rstrip('/')
            if not fnmatch.fnmatch(job_dir, pattern):
                continue

            # Each job directory contains build-ID sub-directories
            build_links = self._list_directory(job_link_path)
            for build_link_path, build_link_text in build_links:
                build_id = build_link_text.rstrip('/')
                results.append({
                    'job_name': job_dir,
                    'build_id': build_id,
                    'path': build_link_path.rstrip('/'),
                    'timestamp': None,  # will be read from finished.json
                })

        return results

    def _collect_pr_sources(
        self,
        pr_log_sources: List[Dict[str, Any]],
        start_date: datetime,
        end_date: datetime,
        skip_builds: Optional[set] = None,
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None,
        progress_callback=None
    ) -> tuple:
        """Scan pr-logs/ for rehearse and PR jobs.

        Returns (list[JobRun], list[TestResult]) -- same shape as
        ``collect_all``.
        """
        skip_builds = skip_builds or set()
        all_job_runs = []
        all_test_results = []
        max_workers = self.config.get('max_workers', 5)

        for source in pr_log_sources:
            repo = source.get('repo', '')
            pattern = source.get('job_pattern', '*')
            max_prs = source.get('max_prs', 30)
            public = bool(source.get('public', False))

            logger.info(
                f"[gcsweb] Scanning PR logs for repo={repo}, "
                f"pattern={pattern}, public={public}"
            )

            pr_numbers = self._list_recent_prs(repo, max_prs=max_prs, public=public)
            if not pr_numbers:
                logger.info(f"[gcsweb] No PRs found for repo={repo}")
                continue

            logger.info(f"[gcsweb] Found {len(pr_numbers)} PR(s) for {repo}")

            # Collect runs from all PRs
            all_runs = []
            for pr_num in pr_numbers:
                runs = self._list_pr_jobs(repo, pr_num, pattern, public=public)
                all_runs.extend(runs)

            # Jobs discovered from the public bucket must be registered as
            # public jobs, so _get_bucket_for_job() and friends route their
            # artifact fetches to the public gcsweb instance.
            if public:
                for run in all_runs:
                    self._public_jobs.add(run['job_name'])

            # Filter out already-collected builds
            new_runs = [
                r for r in all_runs
                if (r['job_name'], r['build_id']) not in skip_builds
            ]

            logger.info(f"[gcsweb] {repo}: {len(all_runs)} total builds, "
                         f"{len(new_runs)} new")

            if not new_runs:
                continue

            # Process runs in parallel, reusing _process_run_single_pass
            def _process(run):
                return self._process_run_single_pass(
                    run, versions, platforms,
                    start_date=start_date, end_date=end_date
                )

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(_process, run): run for run in new_runs
                }
                for future in as_completed(futures):
                    try:
                        result = future.result()
                        if result:
                            jr, tr = result
                            all_job_runs.append(jr)
                            all_test_results.extend(tr)
                    except Exception as e:
                        run = futures[future]
                        logger.warning(
                            f"[gcsweb] Error processing PR build "
                            f"{run['job_name']}/{run['build_id']}: {e}"
                        )

            if progress_callback:
                progress_callback(
                    f'PR logs ({repo}): {len(all_job_runs)} builds collected'
                )

        logger.info(
            f"[gcsweb] PR log scan complete: {len(all_job_runs)} job runs, "
            f"{len(all_test_results)} test results"
        )
        return all_job_runs, all_test_results

    def collect_all(
        self,
        start_date: datetime,
        end_date: datetime,
        job_patterns: Optional[List[str]] = None,
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None,
        skip_builds: Optional[set] = None,
        progress_callback=None,
        pr_log_sources: Optional[List[Dict[str, Any]]] = None
    ) -> tuple:
        """Single-pass collection: fetch JUnit XMLs once, return both job runs
        and test results. Skips builds already in the database.

        Args:
            skip_builds: set of (job_name, build_id) tuples to skip
            progress_callback: callable(message) for status updates
            pr_log_sources: optional list of PR log source configs to scan

        Returns:
            (list[JobRun], list[TestResult])
        """
        if not job_patterns:
            raise ValueError("job_patterns is required")

        skip_builds = skip_builds or set()
        resolved_jobs = self._resolve_patterns(job_patterns)
        self.last_resolved_jobs = resolved_jobs
        logger.info(f"[gcsweb] Single-pass collection for {len(resolved_jobs)} job(s), "
                     f"{len(skip_builds)} builds already in DB")

        all_job_runs = []
        all_test_results = []
        max_workers = self.config.get('max_workers', 5)
        jobs_with_no_runs = []
        skipped_count = 0
        fetched_count = 0

        def _process_job(job_name):
            runs = self._list_job_runs(job_name, start_date, end_date, max_results=50)
            if not runs:
                return job_name, [], [], 0, 0

            job_runs = []
            test_results = []
            skipped = 0
            fetched = 0

            for run in runs:
                if (run['job_name'], run['build_id']) in skip_builds:
                    skipped += 1
                    continue

                result = self._process_run_single_pass(run, versions, platforms)
                if result:
                    jr, tr = result
                    job_runs.append(jr)
                    test_results.extend(tr)
                    fetched += 1

            return None, job_runs, test_results, skipped, fetched

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_process_job, jn): jn
                for jn in resolved_jobs
            }

            completed = 0
            for future in as_completed(futures):
                job_name = futures[future]
                completed += 1
                try:
                    empty_job, runs, results, skip_n, fetch_n = future.result()
                    if empty_job:
                        jobs_with_no_runs.append(empty_job)
                    all_job_runs.extend(runs)
                    all_test_results.extend(results)
                    skipped_count += skip_n
                    fetched_count += fetch_n

                    if progress_callback:
                        progress_callback(
                            f'Jobs: {completed}/{len(resolved_jobs)}, '
                            f'{fetched_count} new builds fetched, '
                            f'{skipped_count} skipped (already in DB)'
                        )
                except Exception as e:
                    logger.warning(f"[gcsweb] Error processing job {job_name}: {e}")

        # Scan PR log sources (rehearse, presubmit jobs)
        if pr_log_sources:
            if progress_callback:
                progress_callback('Scanning PR logs...')
            pr_runs, pr_results = self._collect_pr_sources(
                pr_log_sources,
                start_date=start_date,
                end_date=end_date,
                skip_builds=skip_builds,
                versions=versions,
                platforms=platforms,
                progress_callback=progress_callback
            )
            all_job_runs.extend(pr_runs)
            all_test_results.extend(pr_results)
            fetched_count += len(pr_runs)

        logger.info(
            f"[gcsweb] Done: {fetched_count} new builds fetched, "
            f"{skipped_count} skipped, {len(all_job_runs)} job runs, "
            f"{len(all_test_results)} test results"
        )

        if all_job_runs:
            version_counts = {}
            for run in all_job_runs:
                version_counts[run.version] = version_counts.get(run.version, 0) + 1
            for v, count in sorted(version_counts.items()):
                logger.info(f"[gcsweb] Version {v}: {count} new job run(s)")

        if jobs_with_no_runs:
            logger.warning(
                f"[gcsweb] {len(jobs_with_no_runs)} job(s) had no builds "
                f"in window {start_date.strftime('%Y-%m-%d')} to "
                f"{end_date.strftime('%Y-%m-%d')}"
            )

        return all_job_runs, all_test_results

    def _build_job_url(self, run_path: str) -> str:
        """Build the Deck job URL from a run's GCS path.

        Works for both ``logs/`` and ``pr-logs/`` paths by stripping the
        ``/gcs/{bucket}/`` prefix and appending to the Deck base URL.
        Automatically selects the correct Deck instance for public vs
        private buckets.
        """
        # Extract bucket from path: /gcs/{bucket}/...
        bucket_match = re.match(r'^/gcs/([^/]+)/', run_path)
        if bucket_match:
            bucket = bucket_match.group(1)
            relative = run_path[len(f'/gcs/{bucket}/'):]
        else:
            bucket = self.BUCKET
            relative = run_path.lstrip('/')

        deck_url = self._get_deck_url_for_bucket(bucket)
        return f"{deck_url}/view/gs/{bucket}/{relative}"

    @staticmethod
    def _count_test_results(results: List[TestResult]) -> tuple:
        """Return total, passed, failed, and skipped retained tests.

        Total excludes skipped tests, matching the counts stored by
        ``replace_collected_builds``.
        """
        skipped = sum(r.status == TestStatus.SKIPPED for r in results)
        total = len(results) - skipped
        passed = sum(r.status == TestStatus.PASSED for r in results)
        failed = sum(
            r.status in (TestStatus.FAILED, TestStatus.ERROR)
            for r in results)
        return total, passed, failed, skipped

    def _process_run_single_pass(
        self,
        run: Dict[str, Any],
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None
    ) -> Optional[tuple]:
        """Process a single run, returning (JobRun, [TestResult]) or None.

        When *start_date*/*end_date* are supplied the run is skipped if
        its ``finished.json`` timestamp falls outside the range.  This is
        used by ``_collect_pr_sources`` where ``_list_pr_jobs`` cannot
        pre-filter by date.
        """
        metadata = self._extract_metadata(run['job_name'])
        if platforms and metadata['platform'] not in platforms:
            return None

        finished = self._fetch_finished_json(run['path'])
        if not finished:
            return None

        timestamp = finished.get('timestamp')
        if timestamp:
            timestamp = datetime.fromtimestamp(timestamp)
        else:
            timestamp = run.get('timestamp') or datetime.now()

        # Date-range filtering for PR-sourced runs
        if start_date and timestamp < start_date:
            return None
        if end_date and timestamp > end_date:
            return None

        # The CSV operator version can override the name-derived OCP
        # version (e.g. a master OTE run with WMCO 11.1.0 belongs to
        # 5.1), so resolve the effective version before applying the
        # requested version filter. The name-based version remains the
        # fallback when the CSV has no usable operator version. A
        # failed read is distinct from a confirmed missing CSV: saving
        # the fallback version would pin the build to a possibly wrong
        # OCP version forever, so the build is left for retry instead.
        csv_errors: list = []
        operator_version = self._fetch_operator_version_from_csv(
            run['path'], errors=csv_errors)
        if csv_errors:
            logger.warning(
                "[gcsweb] Operator CSV read failed for %s/%s; "
                "leaving the build for retry",
                run['job_name'], run['build_id'])
            return None
        operator_ocp_version = self.ocp_version_for_operator(operator_version)
        effective_version = operator_ocp_version or metadata['version']
        if versions and effective_version not in versions:
            return None

        result_status = finished.get('result', 'UNKNOWN')
        status = self._map_status(result_status)
        job_type = self._derive_job_type(run['job_name'])
        job_url = self._build_job_url(run['path'])

        junit_files, collection_complete = self._fetch_junit_xml_files(
            run['path'])
        if not collection_complete:
            logger.warning(
                "[gcsweb] Incomplete JUnit snapshot for %s/%s; "
                "leaving stored data unchanged for retry",
                run['job_name'], run['build_id'])
            return None

        all_results = []

        for junit_root, xml_path in junit_files:
            log_url = self._derive_log_url(xml_path)
            results = self._parse_junit_xml(
                junit_root, run['job_name'], run['build_id'], metadata,
                log_url=log_url, job_url=job_url, job_type=job_type
            )
            for r in results:
                r.timestamp = timestamp
            all_results.extend(results)

        total_tests, passed_tests, failed_tests, skipped_tests = (
            self._count_test_results(all_results))

        if operator_ocp_version:
            metadata['version'] = operator_ocp_version
            for result in all_results:
                result.version = operator_ocp_version

        job_run = JobRun(
            job_name=run['job_name'],
            build_id=run['build_id'],
            status=status,
            timestamp=timestamp,
            duration_seconds=finished.get('duration'),
            version=metadata['version'],
            platform=metadata['platform'],
            total_tests=total_tests,
            passed_tests=passed_tests,
            failed_tests=failed_tests,
            skipped_tests=skipped_tests,
            job_url=job_url,
            job_type=job_type,
            operator_version=operator_version
        )

        return job_run, all_results

    def collect_job_runs(
        self,
        start_date: datetime,
        end_date: datetime,
        job_patterns: Optional[List[str]] = None,
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None
    ) -> List[JobRun]:
        """Collect job runs from gcsweb"""

        if not job_patterns:
            raise ValueError("job_patterns is required")

        resolved_jobs = self._resolve_patterns(job_patterns)
        logger.info(f"[gcsweb] Collecting job runs for {len(resolved_jobs)} job(s)")

        job_runs = []
        max_workers = self.config.get('max_workers', 5)
        jobs_with_no_runs = []

        # For each job, list recent runs
        for job_name in resolved_jobs:
            runs = self._list_job_runs(job_name, start_date, end_date, max_results=50)

            if not runs:
                jobs_with_no_runs.append(job_name)

            # Process each run in parallel
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(self._process_job_run, run, versions, platforms): run
                    for run in runs
                }

                for future in as_completed(futures):
                    try:
                        job_run = future.result()
                        if job_run:
                            job_runs.append(job_run)
                    except Exception as e:
                        run = futures[future]
                        logger.warning(f"[gcsweb] Error processing run {run['build_id']}: {e}")

        # Log summary by version
        if job_runs:
            version_counts = {}
            for run in job_runs:
                version_counts[run.version] = version_counts.get(run.version, 0) + 1
            for v, count in sorted(version_counts.items()):
                logger.info(f"[gcsweb] Version {v}: {count} job run(s) collected")
        if jobs_with_no_runs:
            logger.warning(
                f"[gcsweb] {len(jobs_with_no_runs)} job(s) returned no builds "
                f"in the lookback window ({start_date.strftime('%Y-%m-%d')} to "
                f"{end_date.strftime('%Y-%m-%d')}): "
                + ", ".join(jobs_with_no_runs)
            )
            # Log per-version breakdown of empty jobs
            empty_by_version = {}
            for job in jobs_with_no_runs:
                meta = self._extract_metadata(job)
                ver = meta['version']
                empty_by_version.setdefault(ver, []).append(job)
            for ver, jobs in sorted(empty_by_version.items()):
                logger.warning(
                    f"[gcsweb] Version {ver}: {len(jobs)} job(s) with no builds"
                )

        return job_runs

    def _process_job_run(
        self,
        run: Dict[str, Any],
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None
    ) -> Optional[JobRun]:
        """Process a single job run"""

        metadata = self._extract_metadata(run['job_name'])

        # Filter by version/platform
        if versions and metadata['version'] not in versions:
            return None
        if platforms and metadata['platform'] not in platforms:
            return None

        # Fetch finished.json
        finished = self._fetch_finished_json(run['path'])
        if not finished:
            return None

        # Parse timestamps
        timestamp = finished.get('timestamp')
        if timestamp:
            timestamp = datetime.fromtimestamp(timestamp)
        else:
            timestamp = run.get('timestamp') or datetime.now()

        # Fetch JUnit XML to count tests
        junit_files, _complete = self._fetch_junit_xml_files(run['path'])

        retained_results = []
        for junit_root, _xml_path in junit_files:
            retained_results.extend(self._parse_junit_xml(
                junit_root, run['job_name'], run['build_id'], metadata))

        total_tests, passed_tests, failed_tests, skipped_tests = (
            self._count_test_results(retained_results))

        # Overall job status
        result = finished.get('result', 'UNKNOWN')
        status = self._map_status(result)

        job_run = JobRun(
            job_name=run['job_name'],
            build_id=run['build_id'],
            status=status,
            timestamp=timestamp,
            duration_seconds=finished.get('duration'),
            version=metadata['version'],
            platform=metadata['platform'],
            total_tests=total_tests,
            passed_tests=passed_tests,
            failed_tests=failed_tests,
            skipped_tests=skipped_tests,
            job_url=self._build_job_url(run['path']),
            job_type=self._derive_job_type(run['job_name'])
        )

        return job_run

    def collect_test_results(
        self,
        start_date: datetime,
        end_date: datetime,
        job_patterns: Optional[List[str]] = None,
        test_names: Optional[List[str]] = None,
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None
    ) -> List[TestResult]:
        """Collect individual test results from gcsweb"""

        if not job_patterns:
            raise ValueError("job_patterns is required")

        resolved_jobs = self._resolve_patterns(job_patterns)
        logger.info(f"[gcsweb] Collecting test results for {len(resolved_jobs)} job(s)")

        all_results = []
        max_workers = self.config.get('max_workers', 5)
        jobs_with_no_results = []

        for job_name in resolved_jobs:
            runs = self._list_job_runs(job_name, start_date, end_date, max_results=50)

            if not runs:
                jobs_with_no_results.append(job_name)

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(self._process_test_results, run, test_names, versions, platforms): run
                    for run in runs
                }

                for future in as_completed(futures):
                    try:
                        results = future.result()
                        all_results.extend(results)
                    except Exception as e:
                        run = futures[future]
                        logger.warning(f"[gcsweb] Error processing test results for {run['build_id']}: {e}")

        # Log summary
        if all_results:
            version_counts = {}
            for r in all_results:
                version_counts[r.version] = version_counts.get(r.version, 0) + 1
            for v, count in sorted(version_counts.items()):
                logger.info(f"[gcsweb] Version {v}: {count} test result(s) collected")
        if jobs_with_no_results:
            logger.warning(
                f"[gcsweb] {len(jobs_with_no_results)} job(s) returned no builds "
                f"for test result collection: "
                + ", ".join(jobs_with_no_results)
            )

        return all_results

    def _process_test_results(
        self,
        run: Dict[str, Any],
        test_names: Optional[List[str]] = None,
        versions: Optional[List[str]] = None,
        platforms: Optional[List[str]] = None
    ) -> List[TestResult]:
        """Process test results for a single job run"""

        metadata = self._extract_metadata(run['job_name'])

        # Filter by version/platform
        if versions and metadata['version'] not in versions:
            return []
        if platforms and metadata['platform'] not in platforms:
            return []

        # Fetch finished.json for timestamp
        finished = self._fetch_finished_json(run['path'])
        timestamp = run.get('timestamp') or datetime.now()
        if finished and finished.get('timestamp'):
            timestamp = datetime.fromtimestamp(finished['timestamp'])

        # Fetch and parse JUnit XML
        junit_files, _complete = self._fetch_junit_xml_files(run['path'])

        all_results = []
        for junit_root, xml_path in junit_files:
            log_url = self._derive_log_url(xml_path)
            results = self._parse_junit_xml(junit_root, run['job_name'], run['build_id'], metadata, log_url=log_url)

            # Update timestamps
            for result in results:
                result.timestamp = timestamp

            # Filter by test name
            if test_names:
                results = [r for r in results if r.test_name in test_names]

            all_results.extend(results)

        return all_results
