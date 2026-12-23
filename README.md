# TCG Stock & Restock Monitor (AWS Cloud-Only)

100% cloud-hosted monitor that checks Trading Card Game (TCG) product pages every hour for **new in-stock listings** and **restocks**, with **zero AI agents** in the runtime loop and **nothing running on your laptop**.

## Architecture

```text
EventBridge Scheduler (rate(1 hour))
        │
        ▼
AWS Lambda (ARM64 Docker image: Playwright + Chromium)
        │  1. Downloads baselines/*.json & run_health.json from S3 to /tmp
        │  2. Scrapes all 5 targets in headless Chromium (with retry & isolation)
        │     • Hobbiesville: full-catalog Shopify /products.json pagination (avoids storepass.co 403)
        │     • Layton Gaming: full-catalog Shopify /products.json pagination (DOM grid fallback)
        │  3. Runs pure stdlib monitor.batch_diff(..., allow_init=True)
        │  4. Uploads updated baselines & run_health.json back to S3
        │  5. Logs exact alerts & per-target stats to CloudWatch; sends deduplicated Discord alerts
        ▼
  ┌───────────┬───────────────┐
  ▼           ▼               ▼
 S3       CloudWatch      Discord
(state)  (14-day logs)    (alerts)
```

### Cost & Safety Guardrails
- **No VPC / no NAT Gateway** (avoids the ~\$32/mo idle NAT charge; Lambda already has outbound internet).
- **ARM64 Graviton Lambda** (cheaper per GB-second than x86_64).
- **CloudWatch Log Group retention:** 14 days.
- **ECR lifecycle policy:** keeps only the last 3 images.
- **Optional AWS Budget alert:** notifies at 80% actual and 100% forecasted monthly spend (default `\$5`).

## Repository Layout

| Path | Purpose |
| :--- | :--- |
| `targets.json` | Monitored collections and site extraction rules |
| `src/monitor.py` | Pure Python stdlib diff & health engine (zero network calls) |
| `src/scraper.py` | Headless Playwright/Chromium scraper (full-catalog Shopify `products.json` pagination + Layton Gaming DOM fallback) |
| `src/notifier.py` | Deduplicated Discord webhook builder & sender (stdlib `urllib`) |
| `src/handler.py` | AWS Lambda entrypoint (`STATE_BACKEND=s3`) + optional local dev CLI (`STATE_BACKEND=local`) |
| `Dockerfile` | `mcr.microsoft.com/playwright/python:v1.52.0-noble` + `awslambdaric` + `boto3` |
| `infra/` | Terraform config for ECR, S3, IAM, Lambda, EventBridge Scheduler, Budget |
| `scripts/deploy.sh` | Bootstraps ECR, builds/pushes ARM64 image, applies Terraform stack |
| `scripts/run_local.sh` | Optional local dev/debug wrapper (writes to `./state/`) |
| `tests/` | Isolated unit tests (no AWS or internet required) |

## Deploying to AWS

1. **Create `infra/terraform.tfvars`** (gitignored):
   ```bash
   cp infra/terraform.tfvars.example infra/terraform.tfvars
   ```
   Fill in `discord_webhook_url` and (optionally) `budget_alert_email`.

   Optional controls in `infra/terraform.tfvars`:
   - `schedule_enabled = false` — temporarily pause the EventBridge hourly schedule.
   - `enabled_sites` / `enabled_targets` — comma-separated filters for debugging (empty = all 5 targets).

2. **Deploy**:
   ```bash
   ./scripts/deploy.sh
   ```

3. **Run a dry-run invocation** (no S3 writes, no Discord spam):
   ```bash
   aws lambda invoke \
     --region us-east-1 \
     --function-name tcg-stock-monitor \
     --payload '{"dry_run": true}' \
     --cli-binary-format raw-in-base64-out \
     /tmp/lambda-out.json && cat /tmp/lambda-out.json
   ```

   **Silent baseline resync** (updates S3 baselines without sending Discord alerts, useful when expanding or adding collections):
   ```bash
   aws lambda invoke \
     --region us-east-1 \
     --function-name tcg-stock-monitor \
     --payload '{"suppress_notifications": true}' \
     --cli-binary-format raw-in-base64-out \
     /tmp/lambda-out.json && cat /tmp/lambda-out.json
   ```

4. **Inspect logs & state**:
   ```bash
   aws logs tail /aws/lambda/tcg-stock-monitor --follow
   aws s3 ls s3://$(terraform -chdir=infra output -raw s3_bucket_name) --recursive
   ```

5. **Tear down cleanly**:
   ```bash
   terraform -chdir=infra destroy
   ```

## Developer Testing (Optional Local Dry-Run)

Unit tests and Terraform checks (no AWS or internet needed):

```bash
python3 -m unittest discover -s tests -v
bash -n scripts/deploy.sh
bash -n scripts/run_local.sh
terraform -chdir=infra fmt -check
terraform -chdir=infra validate
```

To test a scraper change on your laptop before pushing a Docker image to AWS:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-local.txt
./scripts/run_local.sh --dry-run
```

> **Security Note:** Avoid using AWS **root** credentials for day-to-day deployments. Create an IAM user or AWS IAM Identity Center (SSO) profile with least-privilege permissions instead of leaving root access keys active in `~/.aws`.
