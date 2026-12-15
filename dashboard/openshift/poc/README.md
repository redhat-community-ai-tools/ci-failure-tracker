# POC: Prow MCP Server Integration - Deployment Guide

Deploy WINC Dashboard POC to test prow-mcp-server integration in isolated namespace.

## Overview

This POC deploys:
1. **prow-mcp-server** - MCP server providing Prow/GCS data access
2. **winc-dashboard-poc** - Dashboard using prow_mcp collector

Both deployed to `winc-dashboard-poc` namespace, isolated from production instance.

## Prerequisites

1. Access to OpenShift cluster (build10)
2. `oc` CLI logged in
3. ReportPortal API token (for fallback)

## Quick Deploy

```bash
# 1. Create POC namespace
oc new-project winc-dashboard-poc \
  --display-name="WINC Dashboard POC - Prow MCP" \
  --description="Testing prow-mcp-server integration"

# 2. Create secrets (reuse from production or create new)
oc create secret generic reportportal-token \
  --from-literal=token="YOUR_REPORTPORTAL_API_TOKEN"

oc create secret generic webhook-secret \
  --from-literal=WebHookSecretKey=$(openssl rand -hex 20)

oc create secret generic oauth-proxy-secret \
  --from-literal=cookie-secret=$(openssl rand -base64 32)

# Jira integration (optional). Without JIRA_API_TOKEN the dashboard
# answers "Jira integration is not enabled" and the Create Jira button
# does nothing.
oc create secret generic jira-credentials \
  --from-literal=api-token="YOUR_JIRA_API_TOKEN" \
  --from-literal=email="you@redhat.com"
```

### Jira endpoint authorization

`POST /api/jira/create` acts with the shared Jira account, so it accepts a
request only when it arrives from the oauth-proxy sidecar in the same pod:
an `X-Forwarded-User` header **and** a loopback peer address. A caller that
reaches the Service port from another pod has its own address as the peer,
so a spoofed header gets `403`.

`--openshift-sar` is intentionally not configured. The proxy performs the
SubjectAccessReview with the dashboard's service account, which needs the
cluster-scoped `system:auth-delegator` role; without it every login is
rejected. Granting that role requires cluster-admin, so it is a follow-up
before promoting this deployment to production.

```bash
# 3. Deploy prow-mcp-server
oc apply -f mcp-imagestream.yaml
oc apply -f mcp-buildconfig.yaml
oc apply -f mcp-service.yaml
oc apply -f mcp-deployment.yaml

# 4. Start prow-mcp-server build
oc start-build prow-mcp-server

# 5. Wait for MCP server build to complete
oc get builds -w

# 6. Deploy dashboard POC
oc apply -f dashboard-imagestream.yaml
oc apply -f dashboard-buildconfig.yaml
oc apply -f dashboard-configmap.yaml
oc apply -f dashboard-pvc.yaml
oc apply -f dashboard-serviceaccount.yaml
oc apply -f dashboard-service.yaml
oc apply -f dashboard-route.yaml
oc apply -f dashboard-deployment.yaml
oc apply -f cronjob.yaml

# 7. Start dashboard POC build
oc start-build winc-dashboard-poc

# 8. Wait for dashboard build to complete
oc get builds -w

# 9. Get POC dashboard URL
oc get route winc-dashboard-poc -o jsonpath='{.spec.host}'
```

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│ Namespace: winc-dashboard-poc                               │
│                                                              │
│  ┌────────────────────┐       ┌─────────────────────────────────┐  │
│  │ prow-mcp-server    │       │ winc-dashboard-poc (pod)         │  │
│  │                    │       │                                   │  │
│  │ Port: 8000         │       │  ┌───────────┐  ┌────────────┐  │  │
│  │ Service: 3000      │←─────│  │ oauth-    │  │ dashboard  │  │  │
│  │                    │       │  │ proxy     │→│ :8080      │  │  │
│  │ FROM: rrasouli/    │       │  │ :8443     │  │            │  │  │
│  │  prow-mcp-server   │       │  └───────────┘  └────────────┘  │  │
│  │  (main branch)     │       │        ↑ HTTPS        ↑          │  │
│  └────────────────────┘       └────────│──────────────│──────────┘  │
│           ↓                     Route (reencrypt)   SQLite (PVC)   │
│    Prow CI / GCS                                                    │
└─────────────────────────────────────────────────────────────┘
```

## Key Differences from Production

| Component | Production | POC |
|-----------|-----------|-----|
| Namespace | `winc-dashboard` | `winc-dashboard-poc` |
| Collector | ReportPortal | prow_mcp |
| Data Source | ReportPortal API | prow-mcp-server → GCS |
| Branch | `master` | `poc-prow-mcp` |
| URL | `winc-dashboard-winc-dashboard.apps.build10...` | `winc-dashboard-poc-winc-dashboard-poc.apps.build10...` |

## Design Decisions

### Authentication

The oauth-proxy sidecar uses `--provider=openshift` with a dedicated
ServiceAccount (`winc-dashboard-poc`) annotated with
`serviceaccounts.openshift.io/oauth-redirectreference.dashboard`. This
allows the OpenShift OAuth server to register the redirect URI for this
client. See `docs/SAML_AUTHENTICATION.md` for the full pattern.
Note: the POC diverges from `SAML_AUTHENTICATION.md` in two ways:
the cookie secret is delivered via a file mount
(`--cookie-secret-file`) rather than an environment variable
(`--cookie-secret=$(COOKIE_SECRET)`), and the TLS volume is named
`tls` rather than `oauth-tls`.

No `--openshift-sar` argument is configured. Any user who can
authenticate to the OpenShift cluster can access the POC dashboard.
This permissive model is intentional for the POC phase to simplify
testing. Add a SAR argument before promoting to production.

### Internal HTTP port

The Service exposes both port 8080 (HTTP) and 8443 (HTTPS). The Route
directs external traffic through the oauth-proxy on 8443, while port
8080 remains available for cluster-internal access (e.g., readiness
probes, debugging). Exposing this unauthenticated HTTP port internally
is intentional for the POC phase to allow direct container health
checks and debugging without TLS overhead. This matches the pattern in
`docs/SAML_AUTHENTICATION.md`.

## Deployment Details

### prow-mcp-server

**BuildConfig:**
- Source: `https://github.com/rrasouli/prow-mcp-server.git` (fork with amd64 fix)
- Branch: `main`
- Dockerfile: `Containerfile.sse`
- Platform: `linux/amd64` (forced to avoid exec format error)

**Service:**
- Internal port: 8000 (MCP server SSE)
- Service port: 3000 (mapped for dashboard config compatibility)
- Type: ClusterIP (internal only)

**Environment:**
- `MCP_TRANSPORT=sse`
- `MCP_HOST=0.0.0.0`
- `MCP_PORT=8000`

### winc-dashboard-poc

**BuildConfig:**
- Source: `https://github.com/rrasouli/ci-failure-tracker.git` (POC branch)
- Branch: `poc-prow-mcp`
- Context: `dashboard/`

**ConfigMap:**
- Collector type: `prow_mcp`
- MCP server URL: `http://prow-mcp-server:3000`
- Job names: Same WINC periodic jobs as production

**Storage:**
- PVC: 1Gi for SQLite database (`ReadWriteOnce`)
- Mount: `/data/dashboard.db`
- The Deployment uses `strategy.type: Recreate` because the PVC access
  mode is `ReadWriteOnce` (RWO). RWO volumes can only be mounted by one
  pod at a time, so a `RollingUpdate` strategy would leave the new pod
  stuck in `ContainerCreating` while the old pod still holds the mount.
  `Recreate` terminates the old pod before starting the new one,
  avoiding this conflict.

### Collector CronJob

The collector CronJob runs hourly and requests a 31-day discovery window.
This covers the 14-day and 30-day WMCO OTE periodics added by release PR
#90191 and repairs a run missed during dashboard or cluster downtime. The
endpoint starts collection asynchronously, so the CronJob only verifies that
the trigger request was accepted; incremental collection skips complete builds.

`scripts/deploy-poc.sh` applies `dashboard/openshift/poc/cronjob.yaml` only
after the new image is rolled out and verified, so schedule and request-window
changes cannot trigger the previous dashboard image.

## Updating ConfigMap After Config Changes

The OpenShift BuildConfig only updates the **container image** (code). The
ConfigMap (`dashboard-config-poc`) is a separate Kubernetes resource that is
**not** updated automatically by the build pipeline.

If you merge a PR that changes `dashboard/config.yaml`, the new config will
not take effect until you manually update the ConfigMap and restart the pod.

**Symptoms of a stale ConfigMap:**
- Config changes from merged PRs don't appear in the dashboard
- Blocklist entries, version tracking, or other config-driven features
  are missing despite a successful build and deployment

### Update Procedure

After merging PRs that modify `dashboard/config.yaml`:

```bash
# 1. Update the ConfigMap from the latest config.yaml in git
oc create configmap dashboard-config-poc \
  --from-file=config.yaml=dashboard/config.yaml \
  --dry-run=client -o yaml | \
  oc replace -f - -n winc-dashboard-poc

# 2. Restart the pod to pick up the new ConfigMap
oc delete pod -n winc-dashboard-poc -l app=winc-dashboard-poc

# 3. Wait for the new pod to become ready
oc wait --for=condition=ready pod \
  -l app=winc-dashboard-poc -n winc-dashboard-poc
```

### Diagnosing a Stale ConfigMap

```bash
# Check which ConfigMap the deployment mounts
oc get deployment/winc-dashboard-poc -n winc-dashboard-poc \
  -o jsonpath='{.spec.template.spec.volumes[?(@.name=="config")].configMap.name}'
# Expected: dashboard-config-poc

# View the config currently mounted in the running pod
POD=$(oc get pod -n winc-dashboard-poc -l app=winc-dashboard-poc \
  -o jsonpath='{.items[0].metadata.name}')
oc exec -n winc-dashboard-poc "$POD" -c dashboard -- cat /app/config.yaml

# Compare mounted config with git
diff <(oc get configmap/dashboard-config-poc -n winc-dashboard-poc \
  -o jsonpath='{.data.config\.yaml}') dashboard/config.yaml
```

### Why This Happens

The deployment architecture separates code from configuration:

```yaml
deployment:
  containers:
    - name: dashboard
      image: winc-dashboard-poc:latest  # Updated by build
  volumes:
    - name: config
      configMap:
        name: dashboard-config-poc      # NOT updated by build
```

The webhook-triggered build pipeline rebuilds the container image and
rolls out the new deployment, but it does not touch the ConfigMap. This
is a standard Kubernetes pattern, but it means config changes require a
separate update step.

## Verification

### 1. Check MCP Server Health

```bash
# Port-forward to access MCP server locally
oc port-forward svc/prow-mcp-server 3000:3000

# Test health endpoint
curl http://localhost:3000/health

# Expected response: {"status": "ok"}
```

### 2. Test MCP Tools

```bash
# Call get_latest_job_run tool
curl -X POST http://localhost:3000/mcp/tools/get_latest_job_run \
  -H "Content-Type: application/json" \
  -d '{
    "job_name": "periodic-ci-openshift-openshift-tests-private-release-4.22-amd64-nightly-aws-ipi-ovn-winc-f7"
  }'
```

### 3. Check Dashboard Logs

```bash
# Watch dashboard logs for collection activity
oc logs -f deployment/winc-dashboard-poc -c dashboard

# Expected logs:
# INFO - Using collector type: prow_mcp
# INFO - Collecting job runs...
# INFO - Collected X job runs
# INFO - Collecting test results (fetching logs via MCP)...
```

### 4. Access POC Dashboard

```bash
# Get URL
POC_URL=$(oc get route winc-dashboard-poc -o jsonpath='{.spec.host}')
echo "https://${POC_URL}"

# Open in browser or curl
curl -I https://${POC_URL}
```

### 5. Trigger Data Collection

Visit dashboard and click "Refresh Data" button. Watch logs:

```bash
oc logs -f deployment/winc-dashboard-poc -c dashboard | grep -i "prow_mcp\|collection"
```

## Troubleshooting

### MCP Server Build Fails (Architecture Error)

**Error:** `exec format error` or `platform mismatch`

**Solution:**
The fork already has the fix. Verify Containerfile.sse has:
```dockerfile
FROM --platform=linux/amd64 registry.access.redhat.com/ubi9/python-312
```

### MCP Server Pod CrashLoopBackOff

```bash
# Check logs
oc logs deployment/prow-mcp-server --tail=50

# Check if port 8000 is bound
oc exec deployment/prow-mcp-server -- netstat -tlnp | grep 8000
```

### Dashboard Cannot Connect to MCP Server

```bash
# Verify MCP server service exists
oc get svc prow-mcp-server

# Test connectivity from dashboard pod
oc exec deployment/winc-dashboard-poc -c dashboard -- curl -v http://prow-mcp-server:3000/health

# Expected: HTTP 200 OK
```

### Dashboard Shows No Data

```bash
# Check collection status via API
curl https://$(oc get route winc-dashboard-poc -o jsonpath='{.spec.host}')/api/collection-status

# Manually trigger collection
curl -X POST https://$(oc get route winc-dashboard-poc -o jsonpath='{.spec.host}')/api/trigger-collection \
  -H "Content-Type: application/json" \
  -d '{"days": 7}'
```

### Build Fails

```bash
# Check build logs
oc logs -f build/prow-mcp-server-1
oc logs -f build/winc-dashboard-poc-1

# Retry build
oc start-build prow-mcp-server
oc start-build winc-dashboard-poc
```

## Comparison Testing

### Side-by-Side Comparison

**Production (ReportPortal):**
```bash
PROD_URL="winc-dashboard-winc-dashboard.apps.build10.ci.devcluster.openshift.com"
curl -s "https://${PROD_URL}/api/summary?days=7" | jq
```

**POC (Prow MCP):**
```bash
POC_URL=$(oc get route winc-dashboard-poc -o jsonpath='{.spec.host}')
curl -s "https://${POC_URL}/api/summary?days=7" | jq
```

### Metrics to Compare

1. **Data Collection Speed:**
   - Production: Time to collect from ReportPortal
   - POC: Time to collect via MCP server

2. **Data Accuracy:**
   - Compare test counts
   - Compare pass rates
   - Compare failed test lists

3. **Log Quality:**
   - Production: AI-generated summaries
   - POC: Actual stdout/stderr from build logs

4. **Reliability:**
   - Monitor collection success rates
   - Check for timeouts or errors

## Cleanup

To remove the POC deployment:

```bash
# Delete entire namespace
oc delete project winc-dashboard-poc

# Or delete individual resources
oc delete -f .
```

## Success Criteria

POC is successful if:

- [x] MCP server builds without architecture errors
- [ ] MCP server responds to health checks
- [ ] MCP tools return valid data
- [ ] Dashboard collects test results
- [ ] Dashboard displays OCP-* tests
- [ ] Test logs are actual stdout/stderr (not AI summaries)
- [ ] Collection completes in reasonable time (<5 minutes)
- [ ] Data matches production accuracy

## Next Steps

If POC succeeds:
1. Compare POC vs production data quality
2. Measure performance differences
3. Document benefits and tradeoffs
4. Consider merging prow_mcp support to master
5. Potentially make prow_mcp the default collector

If POC has issues:
1. Debug with prow-mcp-server team
2. Contribute fixes to upstream
3. Fall back to ReportPortal or direct GCS

## Related Documentation

- POC Overview: `../../POC_PROW_MCP.md`
- prow-mcp-server: https://github.com/redhat-community-ai-tools/prow-mcp-server
- Fork with fixes: https://github.com/rrasouli/prow-mcp-server
- Production deployment: `../README.md`
