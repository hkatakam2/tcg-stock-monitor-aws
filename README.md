# TCG Stock & Restock Monitor (AWS Cloud-Only)

[![CI](https://github.com/hkatakam2/tcg-stock-monitor-aws/actions/workflows/ci.yml/badge.svg)](https://github.com/hkatakam2/tcg-stock-monitor-aws/actions/workflows/ci.yml)

100% cloud-hosted monitor that checks Trading Card Game (TCG) product pages every hour for **new in-stock listings** and **restocks**, with **zero AI agents** in the runtime loop and **nothing running on your laptop**.

> **Stakeholder & Leadership Overview:** See [docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md) for business value, end-to-end architecture, problems solved, cost breakdown, and the expansion roadmap.
>
> **Active Experiment (Source of Truth):** See [docs/SHADOW_TEST_HOBBIESVILLE_MTG.md](docs/SHADOW_TEST_HOBBIESVILLE_MTG.md) for the 3–5 day Hobbiesville MTG coverage comparison test (`mtg_pre_orders` live + `wotc_mtg` shadow, keeping all 5 existing targets including `pokemon_online`).

## Architecture

```text
EventBridge Scheduler (rate(1 hour))
        │
        ▼
AWS Lambda (ARM64 Docker image: Playwright + Chromium)
        │  1. Downloads baselines/*.json & run_health.json from S3 to /tmp
        │  2. Scrapes all configured targets via hybrid HTTP-first Shopify /products.json (with retry & Playwright fallback)
        │     • Hobbiesville: direct HTTP /products.json pagination (shared host cookies, 1.2s pacing, Playwright fallback; avoids storepass.co 403)
        │     • Layton Gaming: direct HTTP /products.json pagination (Playwright + DOM grid fallback)
        │  3. Runs pure stdlib monitor.batch_diff(..., allow_init=True)
        │  4. Uploads updated baselines & run_health.json back to S3
        │  5. Logs exact alerts & per-target stats to CloudWatch; sends deduplicated Discord alerts (skipping notify: false shadow targets)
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
| `targets.json` | Monitored collections, optional `notify` / `filters` rules, and site extraction/pacing rules |
| `src/monitor.py` | Pure Python stdlib diff & health engine (zero network calls) |
| `src/scraper.py` | Hybrid Shopify HTTP-first `products.json` scraper with headless Playwright/Chromium and DOM fallback |
| `src/notifier.py` | Deduplicated Discord webhook builder & sender (stdlib `urllib`) |
| `src/handler.py` | AWS Lambda entrypoint (`STATE_BACKEND=s3`) + optional local dev CLI (`STATE_BACKEND=local`) |
| `Dockerfile` | `mcr.microsoft.com/playwright/python:v1.52.0-noble` + `awslambdaric` + `boto3` |
| `infra/` | Terraform config for ECR, S3, IAM, Lambda, EventBridge Scheduler, Budget |
| `scripts/deploy.sh` | Bootstraps ECR, builds/pushes ARM64 image, applies Terraform stack |
| `scripts/run_local.sh` | Optional local dev/debug wrapper (writes to `./state/`) |
| `scripts/check.sh` | Single-command local pre-PR verification runner |
| `scripts/validate_config.py` | Validates `targets.json` schema, safe paths, HTTPS URLs, and USD pricing |
| `scripts/check_pr_hygiene.py` | Verifies linked issue and completed PR checklist in GitHub Actions |
| `pyproject.toml` | `ruff` and `pytest` configuration shared between local and CI checks |
| `.github/` | Issue forms, PR template, and GitHub Actions workflows (`ci.yml`, `pr-hygiene.yml`) |
| `CONTRIBUTING.md` | Trunk-based development workflow, CI checks, and manual deploy guide |
| `AGENTS.md` | Concise rules for AI coding agents working on this repo |
| `tests/` | Isolated unit tests (no AWS or internet required) |
| `docs/PROJECT_OVERVIEW.md` | Stakeholder overview: business value, architecture, challenges solved, costs, and roadmap |
| `docs/SHADOW_TEST_HOBBIESVILLE_MTG.md` | Source of truth for the Hobbiesville MTG Pre-Orders (live) & WotC MTG (shadow) coverage test |

## Deploying to AWS

1. **Create `infra/terraform.tfvars`** (gitignored):
   ```bash
   cp infra/terraform.tfvars.example infra/terraform.tfvars
   ```
   Fill in `discord_webhook_url` and (optionally) `budget_alert_email`.

   Discord notification controls in `infra/terraform.tfvars`:
   - `discord_ops_webhook_url = ""` — optional separate webhook for scraper errors, crashes, and hourly heartbeats (when empty, everything goes to `discord_webhook_url`). Later, point `discord_webhook_url` at your boss's `#stock-alerts` channel (stock cards only) and `discord_ops_webhook_url` at your private `#monitor-ops` channel.
   - `discord_notify_on_no_change = true` — sends a compact gray hourly heartbeat when a run completes with no stock changes (set `false` later for quiet boss mode).
   - `discord_error_threshold = 2` — ignore single-run transient blips and alert on the 2nd consecutive failure (set to `1` for immediate alerts or `3` for stricter filtering).
   - `discord_error_repeat_interval = 6` — repeat reminder interval (hours) while a target keeps failing.

   Optional schedule/target controls:
   - `schedule_enabled = false` — temporarily pause the EventBridge hourly schedule.
   - `enabled_sites` / `enabled_targets` — comma-separated filters for debugging (empty = all 5 targets).

2. **Deploy**:
   ```bash
   ./scripts/deploy.sh
   ```

3. **Preview sample Discord alerts** (no scraping, no S3 writes):
   ```bash
   # Via AWS Lambda (uses the deployed webhook env vars):
   aws lambda invoke \
     --region us-east-1 \
     --function-name tcg-stock-monitor \
     --payload '{"sample_alert": "all"}' \
     --cli-binary-format raw-in-base64-out \
     /tmp/lambda-sample.json && cat /tmp/lambda-sample.json

   # Or locally (replace with your webhook URL):
   ./scripts/run_local.sh --send-sample all --webhook-url "https://discord.com/api/webhooks/..."
   ```
   Supported values: `stock`, `heartbeat`, `error`, or `all`.

4. **Run a dry-run invocation** (no S3 writes, no Discord spam):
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

5. **Inspect logs & state**:
   ```bash
   aws logs tail /aws/lambda/tcg-stock-monitor --follow
   aws s3 ls s3://$(terraform -chdir=infra output -raw s3_bucket_name) --recursive
   ```

6. **Tear down cleanly**:
   ```bash
   terraform -chdir=infra destroy
   ```

## Development Workflow (Trunk-Based Development & CI)

`main` stays operational at all times. Every modification follows a short-lived branch workflow documented in [CONTRIBUTING.md](CONTRIBUTING.md):

1. Open a GitHub Issue using a template in `.github/ISSUE_TEMPLATE/` with an **Acceptance Criteria** checklist.
2. Create a temporary branch from `main` (`<type>/<issue-num>-<short-slug>`).
3. Run `./scripts/check.sh` locally before pushing.
4. Open a PR linking the issue (`Closes #<issue-num>`) and complete the verification checklist.
5. Wait for **`CI Gate`** and **`PR Hygiene`** to pass, then squash-merge to `main` (auto-deletes branch and closes the issue).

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
