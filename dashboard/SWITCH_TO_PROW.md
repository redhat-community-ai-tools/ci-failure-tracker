# How to Switch to Prow Artifacts (gcsweb)

> **Note:** This guide has been superseded. The dashboard now collects
> from OTE (Operator Test Environment) public periodic jobs instead of
> the retired private jobs. OTE job names are already configured in
> `config.yaml` under `gcsweb.public_job_names`. See the main
> [README.md](README.md) for current setup instructions.

## Step 1: Verify OTE Job Names

The current OTE job names are pre-configured in `config.yaml`. To see
the active list:

```bash
grep -A 20 'public_job_names:' config.yaml
```

These are exact Prow job names (no wildcards) from the
`openshift/release` repo. If new OTE jobs are added upstream, append
their exact names to the `public_job_names` list.

---

## Step 2: Update config.yaml

The collector is already configured for OTE jobs. If you need to
adjust settings:

```yaml
collector:
  type: "gcsweb"

  gcsweb:
    url: "https://gcsweb-qe-private-deck-ci.apps.ci.l2s4.p1.openshiftapps.com"
    bucket: "qe-private-deck"

    # OTE periodic jobs (public bucket, no auth needed)
    public_job_names:
      - "periodic-ci-openshift-windows-machine-config-operator-master-ote-aws-e2e-ote-periodic"
      - "periodic-ci-openshift-windows-machine-config-operator-master-ote-aws-e2e-ote-tls-periodic"
      # ... see config.yaml for the full list

    max_builds_per_job: 50
    max_workers: 5
```

---

## Step 3: Clear Sample Data (Optional)

If you want to remove the sample data and start fresh:

```bash
# Backup current database
mv data/dashboard.db data/dashboard.db.sample

# Or just delete it (will be recreated)
rm data/dashboard.db
```

---

## Step 4: Collect Real Data from Prow

```bash
# Activate virtual environment
source venv/bin/activate

# Collect data (dry run first)
./dashboard.py collect --days 14 --dry-run

# Collect real data
./dashboard.py collect --days 14
```

---

## Step 5: Restart Dashboard

```bash
# Stop current server
pkill -f "dashboard.py serve"

# Start with real data
./dashboard.py serve
```

Open: http://localhost:8080

---

## Advantages of gcsweb vs ReportPortal

| Feature | gcsweb | ReportPortal |
|---------|--------|--------------|
| **Authentication** | None for OTE public jobs | API token required |
| **VPN Required** | No | Yes |
| **Data Source** | Prow artifacts directly | ReportPortal aggregation |
| **Coverage** | All Prow jobs | Only jobs reported to RP |
| **Setup** | Pre-configured OTE job names | Need token + VPN |

---

## Troubleshooting

### "No builds found"
- Check job names are exact (no wildcards)
- Try with just one job first to test
- Verify job exists at: https://prow.ci.openshift.org/

### "Connection timeout"
- gcsweb might be slow with large directories
- Reduce `max_builds_per_job` to 20-30

### "Need exact job names"
- Cannot use wildcards (see issue #277)
- Must be complete job name
- Check `config.yaml` for the current list

---

## Quick Test

Test a single job from the configured list:

```bash
# Edit config.yaml to have just ONE job name for testing
# Then:
./dashboard.py collect --days 7 --dry-run
```

This will show you if the job name is correct before collecting full data.
