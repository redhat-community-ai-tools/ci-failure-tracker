# Agent Instructions -- CI Failure Tracker

These instructions apply to all fullsend agents operating on this repository.

## Project Context

This repository contains two tools for tracking CI test failures:

1. **Dashboard** (`dashboard/`) -- Flask web app for test health visualization
2. **Jira Bridge** (`ci_failure_tracker.py`) -- automated Jira ticket creation

Most agent work targets the dashboard.

## Rules

1. **Think before acting.** State your assumptions explicitly before making changes.
   If something is unclear, check the code rather than guessing.

2. **Simplicity first.** Make the smallest change that solves the problem. Do not
   refactor adjacent code, add abstractions, or "improve" things the issue does
   not authorize.

3. **Surgical changes.** Only modify files directly related to the issue. If you
   discover unrelated problems, note them but do not fix them.

4. **Commit message format.** Use Conventional Commits:
   - `fix(collector): handle empty JUnit XML`
   - `feat(dashboard): add version dropdown filter`
   - `docs: update deployment guide`

5. **No attribution.** Do not add Co-Authored-By lines, AI signatures, or any
   mention of Claude, Anthropic, or AI assistance in commits, PRs, or comments.

6. **Python conventions.** Follow PEP 8 and match the existing code style. Do
   not add type hints to files that do not already use them.

7. **Testing.** Run `cd dashboard && pip install -r requirements.txt -q && python -m pytest -v` after changes. If no
   tests exist for the changed module, create a test file. Then run
   `ruff check --select F` on any Python files you created or modified
   to catch unused imports, undefined names, and unused variables before
   committing.

8. **False-positive testing.** When writing pattern-matching logic (regex,
   string matching, SQL LIKE/GLOB wildcards, classifiers), always include
   negative test cases that verify similar-but-incorrect inputs are NOT
   matched. For SQL LIKE patterns using prefix wildcards (e.g.,
   `test_name LIKE 'OCP-11111%'`), test that adjacent IDs (e.g.,
   `OCP-111110`) are not incorrectly matched. For pre-classifiers
   that skip AI analysis, test that non-matching failure messages still
   fall through to AI.

9. **Config safety.** Changes to `config.yaml` must be backwards-compatible.
   New keys must have defaults. Never rename or remove existing keys.
   Domain-specific matching patterns (regex for log parsing, step name
   lists, URL templates) must be defined in `config.yaml` with built-in
   defaults in the code, so that format changes can be addressed via
   config updates rather than code changes.

10. **Config job-name verification.** When adding or modifying job names in
    `config.yaml`, first run `git log -p -- dashboard/config.yaml` to see
    how previous version entries were added. Use the most recent version-add
    commit as a template for job names, counts, and suffixes. Pay attention
    to correction commits (e.g., suffix changes, removed entries) as they
    indicate common pitfalls. Then compare each new entry against
    corresponding entries for adjacent versions in the current file. Do not
    assume uniform naming across all platforms for a given version. If an
    issue claims a naming change for a version, verify which specific
    platforms are affected by comparing the proposed names against the
    pattern used by neighboring versions. Flag any deviations in the commit
    message.

11. **Config-driven test assertions.** When a code change modifies
    `config.yaml`, at least one test must load and assert the actual
    configured value rather than duplicating it as a hardcoded constant.
    This ensures tests detect config regressions. Example: a test
    verifying prefix matching should read the prefix from `config.yaml`
    (e.g., via `yaml.safe_load`) and assert it matches expectations,
    not define its own copy of the expected prefix.

12. **Version-mapping readiness verification.** When an issue requests changes
    to `branch_version_map` or `tracking.versions` in `config.yaml`, the
    triage agent must ask the reporter to confirm: (a) the target version's
    CI infrastructure is bootstrapped and actively generating job results,
    and (b) no blocking tickets exist for the version's operator catalog or
    test framework setup. If the reporter cannot confirm both, label
    `needs-info` instead of `ready-to-code` and note the unresolved
    dependency. The code agent should also check the existing `config.yaml`
    job patterns for the target version — if no periodic jobs reference the
    version, that is a signal the infrastructure may not be ready.

13. **External service identifier verification.** When an issue requires
    adding or changing external service identifiers — enMaas model slugs,
    GCSWeb job names, Jira project keys, API endpoint URLs, or any opaque
    identifier from an external service catalog — the triage agent must
    verify that the exact identifiers are provided in the issue body or
    comments before labeling `ready-to-code`. If the reporter has not
    provided exact identifiers, label `needs-info` and request them. The
    code agent must not fabricate, guess, or infer external identifiers
    by analogy — if exact identifiers are not available in the issue
    context or existing codebase, use clearly-marked placeholders (e.g.,
    `PLACEHOLDER_MODEL_SLUG`) that will fail loudly at runtime, and flag
    the gap in the PR description. This complements rule 12
    (version-mapping readiness) and rule 29 (no wildcards in GCSWeb job
    names) by generalizing the principle: external identifiers must come
    from authoritative sources, not agent inference.

14. **Collector interface.** New collectors must implement the full `BaseCollector`
   ABC from `dashboard/src/collectors/base.py`.

15. **Security.** No hardcoded credentials. Use environment variables for secrets.
    Use parameterized SQLite queries.

16. **Filter parameter flow.** When adding or modifying collector methods that
    accept filtering parameters (date ranges, version lists, platform lists),
    verify every filter parameter is either (a) used in a conditional check
    within the method body, or (b) forwarded to a callee that applies it. Do
    not add filter parameters to method signatures without implementing or
    forwarding the filter logic.

17. **Template-embedded JavaScript testing.** String-presence assertions
    (e.g., checking that a function name appears in rendered HTML) are not
    sufficient tests for JavaScript logic embedded in Jinja templates.
    Tests must verify structural correctness: that cache-check logic
    precedes network calls, that invalidation is called before refresh,
    that error paths are handled. If the JS logic is complex enough to
    require tests, consider extracting it into a separate `.js` file
    that can be tested independently.

18. **Case-insensitive HTML regex.** When writing regex patterns that
    match HTML tags (e.g., `<script>`, `<div>`), always include
    `re.IGNORECASE` since HTML tag names are case-insensitive per spec.
    Use flexible patterns for both opening and closing tags to avoid
    CodeQL "Bad HTML filtering regexp" findings. Reference pattern for
    matching script content:
    `re.compile(r'<\s*script\b[^>]*>(.*?)<\s*/\s*script\b[^>]*>', re.IGNORECASE | re.DOTALL)`.
    Key elements: `\b[^>]*>` handles attributes and whitespace in both
    opening and closing tags; `\s*` around `/` handles whitespace in
    closing tags.

19. **Version comparison.** When sorting or comparing version strings
    (OCP versions like `4.21`, operator versions like `10.0.0-abc`),
    always use semantic version comparison — split on dots and dashes,
    compare numeric components as integers. Never use lexicographic
    string sorting for versions, since `"9.0.0" > "10.0.0"`
    lexicographically but `10.0.0 > 9.0.0` semantically.

20. **Secure error responses.** Never interpolate exception content (`str(e)`,
    `{e}`, `e.args`) into HTTP/API responses. Return a static, generic error
    message to the client (e.g., `'Failed to create Jira issue'`) and log
    the full exception server-side via `logger.error()` or `logger.exception()`.
    This prevents CodeQL CWE-209 "Information exposure through an exception"
    findings and avoids review rework.

21. **AI classification claims.** When an issue claims the AI analyzer
    incorrectly classifies a failure type (e.g., product_bug vs
    automation_bug), the triage agent must verify the claim before
    labeling ready-to-code. Verification means: (a) examine the actual
    test code or failure message to understand what the test validates,
    (b) check the analyzer's existing classification logic in
    `dashboard/src/ai/analyzer.py` to understand why it classified the
    way it did, and (c) note any referenced Jira tickets or sibling
    issues that provide context on the real root cause. If verification
    is inconclusive, add a `needs-info` label instead of `ready-to-code`
    and explain the uncertainty in the triage summary. A pre-classifier
    that suppresses correct classifications is worse than no change.

22. **Client-side HTML escaping.** When interpolating any data into
    `innerHTML`, template literals used for DOM insertion, or
    `onclick`/event-handler attribute strings in `dashboard.html`,
    always pass the value through `escapeHtml()` first. For URL values
    used in `href` attributes, validate the scheme against `https?://`
    before interpolation. The global `escapeHtml()` function is defined
    at the top of the main `<script>` block in `dashboard.html` — use
    it, do not redefine it locally.

23. **No-change justification.** If you determine that no file changes
    are needed for an issue that was triaged as requiring code, you must
    include a `no_change_reason` field in `agent-result.json` explaining
    why. For example: the issue was already resolved by a prior commit,
    the requested change is out of scope, or the needed change is blocked
    by a dependency. Do not silently produce zero changes.

24. **Accessible interactive UI components.** When adding new interactive
    elements (dropdowns, menus, modals, popovers) to `dashboard.html`:
    (a) dropdown/menu trigger buttons must include `aria-haspopup="true"`
    and an `aria-expanded` attribute toggled between `"true"` and
    `"false"` by the JavaScript handler, (b) dropdown/menu containers
    must include `role="menu"` and each item must include
    `role="menuitem"`, (c) pressing `Escape` must close any open
    dropdown or menu, and (d) links that open in a new tab
    (`target="_blank"`) must include `rel="noopener noreferrer"`. These
    requirements apply to new interactive components; retrofitting
    existing components (e.g., the export menu) is a separate task.

25. **OpenShift manifest reference.** When modifying files in
    `dashboard/openshift/poc/`, read `docs/SAML_AUTHENTICATION.md`
    first. It documents the complete oauth-proxy sidecar pattern
    including ServiceAccount, TLS volumes, and multi-container
    operational requirements. Use it as a checklist for completeness
    — any component described there should be included or its
    absence documented in the PR description. When adding or changing
    deployment-level configuration (strategy, replicas, resource
    constraints, volume mounts), also verify that
    `dashboard/openshift/poc/README.md` documents the change and its
    rationale in the appropriate subsection.

26. **CodeQL-safe URL assertions in tests.** When writing test assertions
    that verify URLs, hostnames, or domain names appear in file content
    (e.g., documentation coverage tests), do not use bare
    `assert 'url-or-hostname' in content` patterns. CodeQL's
    "Incomplete URL substring sanitization"
    (`py/incomplete-url-substring-sanitization`) flags these as
    high-severity findings regardless of whether the code performs
    actual URL validation. Adding an `https://` prefix does not resolve
    the alert — the concern is substring matching, not missing schemes.
    Instead: (a) assert a short, unique, non-URL text fragment that
    appears near the URL in the document (e.g., a heading, label, or
    description), or (b) if the full URL must be verified, assign it
    to a local variable and use `assert url_var in content` with an
    inline `# noqa` or CodeQL suppression comment
    (`# lgtm[py/incomplete-url-substring-sanitization]`) explaining
    the assertion is documentation coverage, not URL sanitization.

27. **Database schema consistency.** When adding, removing, or modifying
    columns in `database.py`, verify that ALL code paths defining the
    affected table's schema are updated consistently. The
    `_create_tables()` method contains multiple schema definition points
    for the same table: the initial `CREATE TABLE IF NOT EXISTS`, migration
    `CREATE TABLE` blocks that recreate tables when old schemas are
    detected, and `ALTER TABLE` migrations. All must agree on the column
    set. After making schema changes, search `_create_tables()` for every
    occurrence of the table name and confirm each `CREATE TABLE` statement
    includes the new column.

28. **Documented POC design decisions.** When reviewing changes to files in
    `dashboard/openshift/poc/`, do not flag security posture choices
    (missing authorization controls, permissive access, unauthenticated
    internal ports) as review findings if the README's Design Decisions
    section or inline YAML comments document them as intentional POC
    trade-offs. The suppression applies only when the referenced
    documentation exists on the target branch prior to the PR under
    review — documentation introduced by the same changeset does not
    qualify, since the PR author could add both a security weakness and
    its justification simultaneously. Before accepting the choice,
    confirm the README's Design Decisions section or the inline YAML
    comment names this specific control and explains the rationale;
    if it does not, flag both the undocumented security choice and
    the documentation gap. If documentation is present but inaccurate,
    flag the documentation gap — not the security choice itself. This
    suppression applies only while the POC is in an exploratory phase
    and should be re-evaluated or removed before any POC component is
    promoted to production use.


29. **No wildcards in gcsweb job names.** The `collector.gcsweb.job_names`
    and `collector.gcsweb.public_job_names` lists in `config.yaml` must
    contain exact Prow job names only — no glob wildcards (`*`, `?`).
    Wildcard resolution requires listing `/gcs/<bucket>/logs/` which
    returns 502 on the private bucket, blocking all collection (see
    issue #277). Exact names pass through `_resolve_patterns()` without
    any HTTP request. When adding new jobs, use `public_job_names` for
    new OTE jobs (`job_names` is currently empty and private collection
    is disabled). Append the exact Prow job name to the list. The
    `TestNoWildcardsInGcswebJobNames` test enforces this constraint on
    both lists.

30. **Dashboard feature documentation.** When adding or modifying user-visible
    dashboard features (new table columns, UI sections, filters, badges,
    or indicators), update ALL documentation files that describe the
    affected area. The dashboard has three user-facing docs:
    `dashboard/USER_GUIDE.md`, `dashboard/QUICKSTART.md`, and
    `dashboard/README.md`. For features introducing discrete values or
    states (classification types, status labels, filter options), document
    every value and its meaning — do not just mention the feature by name.
    Check each file with `grep -n` for the affected UI area before
    committing.

31. **Pre-classifier removal scope.** When an issue states that a
    pre-classifier (`detect_ssh_flake`, `detect_timeout_flake`,
    `detect_known_flaky_test`, or similar) is no longer relevant —
    because the infrastructure it detects no longer exists, the
    deployment environment changed, or the detection category is
    obsolete — scope the work as removing the entire pre-classifier:
    the detection function, its pattern constants (e.g.,
    `SSH_PATTERNS`), its call site in `analyze_failure()`, related AI
    prompt domain-knowledge mentions, all tests exercising it, and
    documentation references. Do not merely strip Jira ticket
    identifiers or tracking text from the pre-classifier's output —
    that is string cleanup, not feature removal. If the issue
    references a Jira ticket (e.g., WINC-1931) when describing a
    pre-classifier, the ticket is a label for the feature, not the
    scope of the change. When the issue body provides
    deployment-environment context (e.g., "OTE has no SSH bastion
    hosts"), defer to the reporter's domain knowledge rather than
    making independent assumptions about whether the analysis is
    still useful.

32. **Vendor-neutral documentation.** Do not use internal infrastructure
    paths (e.g., `rits/...` model routing paths), vendor-specific branding
    (e.g., "GLM AI"), or gateway implementation names (e.g., "enMaas") in
    user-facing documentation, UI strings, or test docstrings. Use
    vendor-neutral, user-friendly names (e.g., "Amazon Ergo" instead of
    `rits/Amazon-FMR/Ergo`; "AI analysis" instead of "GLM AI analysis").
    Config values like `ai.model` are internal routing identifiers, not
    display names. When documenting model-specific behavior, derive the
    user-facing name from the model's public product name, not from the
    config path.
