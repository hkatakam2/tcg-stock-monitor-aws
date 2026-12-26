# TCG Stock & Restock Monitor — Executive & Technical Project Overview

This document gives leadership and stakeholders a complete picture of **`tcg-stock-monitor-aws`**: why it delivers business value, how it is built and deployed on AWS, what engineering problems were solved along the way, its cost and security profile, current limitations, and how it will expand over time.

---

## Executive Summary (60-Second Overview)

**TCG Stock & Restock Monitor** is a 100% cloud-hosted, serverless AWS automation that checks specialty Trading Card Game (TCG) retailer catalogs every hour for **brand-new in-stock listings** and **restocks of previously sold-out SKUs**. Whenever something actionable appears, it posts a clean, deduplicated alert with direct product links and pricing to Discord. It runs **without any AI/LLM agents in the runtime loop** (zero token cost, zero hallucinated alerts) and **without relying on anyone's laptop or an always-on server**.

### At a Glance

| Metric / Dimension | Current Production Setup |
| :--- | :--- |
| **Monitored Retailers** | 2 (Hobbiesville, Layton Gaming) |
| **Active Collections** | 5 (`targets.json`) |
| **Catalog Depth** | Full-catalog pagination (up to 40 pages × 250 items = 10,000 SKUs per collection) |
| **Check Frequency** | Hourly (`rate(1 hour)` via EventBridge Scheduler; configurable and pauseable) |
| **Compute Platform** | AWS Lambda (ARM64 Graviton container image: Playwright + Chromium, 2,048 MB RAM, 600s timeout) |
| **State & Logs** | Amazon S3 (private, AES256-encrypted bucket) + CloudWatch Logs (14-day retention) |
| **Alert Channels** | Discord: rich per-item buying cards (Product / Add-to-Cart / Collection links) on a stock channel, plus optional separate ops channel for errors, crashes, and hourly heartbeats |
| **Pricing** | All prices fetched and displayed in USD (currency enforced per store) |
| **Runtime AI / LLM Dependency** | None ($0 token cost; 100% deterministic) |
| **Estimated Cloud Cost** | ~$0.20–$1.50/month (often near-zero inside the AWS Always-Free Tier), guarded by a $5/month AWS Budget alert |
| **Automated Test Coverage** | 39 isolated unit tests (`tests/`, runs offline in ~1.5s) |

---

## How This Project Is Useful (Business Value)

### The Business Problem
High-demand sealed TCG products—such as Magic: The Gathering booster/collection boxes and Pokémon releases—routinely sell out quickly after dropping or restocking across specialty storefronts. Checking retailer sites manually around the clock does not scale: staff miss overnight and weekend restocks, spend repetitive time refreshing pages, and risk acting too late once inventory is gone.

### Before vs. After

| Dimension | Manual Checking | TCG Stock Monitor (AWS) |
| :--- | :--- | :--- |
| **Coverage** | Spot-checks a few top products on page 1 during work hours | Scans **entire retailer collections** 24/7 (up to 10,000 SKUs per collection) |
| **Speed & Consistency** | Irregular; misses overnight, weekend, and holiday drops | Automated **every hour on the hour** via EventBridge Scheduler |
| **Restock Detection on Older SKUs** | Frequently missed because older products sit past page 1 | Caught reliably via full-catalog `products.json` pagination and retained baseline history |
| **Alert Signal-to-Noise** | Ad-hoc links, duplicate sightings across pages | High-signal only: ignores unchanged stock and already-sold-out drops; deduplicates overlapping collections |
| **Infrastructure & Maintenance** | Relies on someone's time or a laptop left running | 100% serverless on AWS; no laptop, no EC2 patching, Infrastructure-as-Code (Terraform) |
| **Operating Cost** | Ongoing staff hours | ~$0.20–$1.50/month in AWS compute/storage; $0 AI/LLM fees |

### Key Value Drivers
1. **24/7 Full-Catalog Coverage**: Monitors entire retailer collections automatically, catching both newly listed drops and older sold-out SKUs coming back into stock.
2. **High-Signal, Actionable Alerts**: Sends one rich buying card per item (thumbnail, USD price, previous/compare-at price, pre-order flag, and direct Product / Add-to-Cart / Collection links) only when something becomes buyable. Deduplicates items that appear in overlapping collections (for example, Hobbiesville `MTG (All)` vs. `MTG Booster Boxes`), and stays silent when nothing changed or when a brand-new listing is already sold out.
3. **Zero Workstation Dependency & Zero Babysitting**: Runs entirely in AWS using managed serverless services. No laptops need to stay awake, and there are no virtual machines to patch or restart.
4. **Deterministic & Zero AI Cost**: Because there are no AI agents or LLM calls in the hourly loop, runtime behavior is predictable, fast, free of token charges, and free of hallucinated stock alerts.
5. **Ultra-Low, Capped Operating Cost**: Deliberately architected without a VPC/NAT Gateway (avoiding the ~$32/month idle NAT charge), uses cheaper ARM64 Graviton Lambda compute, caps stored container images and log retention, and supports an AWS Budget email alert.
6. **Built to Scale**: Clean separation between configuration (`targets.json`), site extractors (`src/scraper.py`), pure diff engine (`src/monitor.py`), storage backend (`src/handler.py`), and notifications (`src/notifier.py`) makes adding stores, games, or new alert channels straightforward.

---

## Current Monitoring Scope & Operational Modes

### Active Targets (`targets.json`)

| Target ID | Retailer | Collection Name | Currency | S3 State File |
| :--- | :--- | :--- | :--- | :--- |
| `mtg_all` | Hobbiesville | Hobbiesville — MTG (All) | USD | `baselines/hobbiesville-mtg-all.json` |
| `mtg_booster_boxes` | Hobbiesville | Hobbiesville — MTG Booster Boxes | USD | `baselines/hobbiesville-mtg-booster-boxes.json` |
| `mtg_collection_boxes` | Hobbiesville | Hobbiesville — MTG Collection Boxes | USD | `baselines/hobbiesville-mtg-collection-boxes.json` |
| `magic_online` | Layton Gaming | Layton Gaming — Magic Online | USD | `baselines/laytongaming-magic-online.json` |
| `pokemon_online` | Layton Gaming | Layton Gaming — Pokémon Online | USD | `baselines/laytongaming-pokemon-online.json` |

### Supported Execution Modes

- **Automated Hourly Production Run** (`STATE_BACKEND=s3`): Invoked by EventBridge Scheduler; downloads baselines from S3, scrapes all active targets, uploads updated state, logs full run telemetry, and posts Discord alerts when actionable events occur.
- **Dry-Run Verification** (`{"dry_run": true}` payload or `--dry-run`): Executes full scraping and diff logic, returns a payload preview, and makes **zero** S3 writes and **zero** Discord posts.
- **Silent Baseline Resync** (`{"suppress_notifications": true}` payload, `--suppress-notifications`, or `SUPPRESS_NOTIFICATIONS` env var): Updates S3 baselines without sending Discord alerts—designed for safely expanding existing collections or onboarding large catalogs.
- **Scoped Debugging** (`enabled_sites`, `enabled_targets` in Terraform/env, or `--site` / `--target` CLI flags): Runs a subset of retailers or collections without touching unselected baseline files.
- **Health Inspection & Local Dev Mode** (`--status` and `./scripts/run_local.sh` with `STATE_BACKEND=local`): Lets engineers inspect baseline/error status and test scraper changes locally against `./state/` before building a Docker image.
- **Sample Alert Previews** (`sample_alert` Lambda payload or `--send-sample` CLI flag): Posts clearly labelled `[SAMPLE]` cards to Discord so stakeholders can preview exactly what real alerts look like.
- **Instant Pause / Resume** (`schedule_enabled = false` in `infra/terraform.tfvars`): Stops hourly runs cleanly via Terraform without destroying state or infrastructure.

---

## How It Is Implemented (Architecture & Technical Deep-Dive)

### System Architecture

```mermaid
flowchart LR
  EB["EventBridge Scheduler (rate(1 hour))"] --> L["AWS Lambda (ARM64 Docker: Playwright + Python)"]
  ECR["Amazon ECR (ARM64 Image Registry, Last 3 Images)"] --> L
  B["AWS Budgets ($5/mo Alert Guardrail)"] -.-> L
  L --> R["Retailers (Hobbiesville & Layton Gaming Shopify Endpoints)"]
  L --> S3["Amazon S3 (Private AES256 Baselines & Health State)"]
  L --> CW["CloudWatch Logs (Structured Alerts & Diagnostics, 14d)"]
  L --> DW["Discord (Stock Cards Channel + Ops Errors and Heartbeats Channel)"]
```

> **Note:** Lambda runs **outside a VPC with no NAT Gateway**, giving it direct outbound internet access to retailers and Discord without paying ~$32/month for an idle NAT Gateway.

### End-to-End Hourly Execution Lifecycle

1. **Scheduled Trigger (`EventBridge Scheduler`)**
   The schedule `tcg-stock-monitor-hourly` (default timezone `America/Los_Angeles`, `flexible_time_window = OFF`) invokes the `tcg-stock-monitor` Lambda function using a dedicated least-privilege scheduler IAM role.
2. **State Download (`src/handler.py` → `S3StateStore.download_state`)**
   Lambda pulls the existing `baselines/*.json` files and `run_health.json` from the private S3 bucket into an ephemeral temporary directory under `/tmp`. Missing files (e.g., on first run or for a newly added target) are handled gracefully.
3. **Hybrid HTTP-First Scraping with Playwright Fallback (`src/scraper.py`)**
   For Shopify targets (Hobbiesville and Layton Gaming), the scraper first queries the store's first-party endpoint directly over Python stdlib HTTP (`urllib.request` + `http.cookiejar`): `/collections/<handle>/products.json?limit=250&page=N&currency=USD` (up to `max_pages: 40`, i.e., 10,000 SKUs per collection), verifying the active store currency via `/cart.js?currency=USD` and session cookies so every price is reported in USD without launching Chromium.
   - **Automatic Playwright fallback**: If page 1 direct HTTP is blocked or unavailable (e.g., HTTP 403/429, JS challenge, timeout, or non-JSON response), it automatically falls back to an **isolated headless Chromium subprocess** (built on `mcr.microsoft.com/playwright/python:v1.52.0-noble`), logging the transport used (`http`, `playwright`, or `playwright-fallback`).
   - **Hang protection**: Direct HTTP requests use a 20-second timeout; Playwright attempts run in an isolated child process with a hard 60-second watchdog (`DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 60`), atomic result persistence before teardown, a 5-second teardown guard, and per-stage watchdog diagnostics.
   - **Rich metadata**: Captures thumbnails, compare-at (previous) prices, available variant IDs/titles, product type, and pre-order flags with zero extra HTTP requests.
   - **Multi-variant pricing (`formatVariantPrice`)**: Considers available variants first (falling back to all variants if sold out), computes min/max prices, and renders clean output like `$149.99` or `from $24.99` when variants span a price range.
   - **Availability**: Marks a product `In Stock` if any variant reports `available === true`, otherwise `Sold Out`.
   - **Resilience & fallback**: Layton Gaming retains a DOM grid extraction fallback if page 1 `products.json` is unavailable. Both sites fail loudly on HTTP or fetch errors past page 1 (or on currency mismatch) so partial failures never silently truncate the catalog.
   - **Retries & diagnostics**: Each target allows 1 retry (`max_retries: 1`) with a 10-second wait (`retry_wait_seconds: 10`). Failures emit structured `[scrape-diag]` JSON logs (HTTP status, final URL, page title, selector counts, body snippet, HTTP/failed request samples, or stuck watchdog stage) to CloudWatch.
4. **Deterministic Diff Engine (`src/monitor.py`)**
   Pure Python standard library—zero third-party packages and zero network calls.
   - Canonicalizes product URLs/handles via `normalize_handle` (stripping query params, fragments, and trailing slashes).
   - Deduplicates items within each target by availability rank (`in_stock > out_of_stock > unknown`).
   - Normalizes status strings with **out-of-stock precedence** (`OUT_OF_STOCK_TERMS` checked before `IN_STOCK_TERMS` so phrases like `"Not in stock"` or `"Unavailable - Notify Me"` never trigger false positives).
   - Silently seeds missing baselines (`allow_init=True`) with zero alert burst.
   - Detects **restocks** (`out_of_stock` → `in_stock`) and **new in-stock listings** (separating newly seen sold-out/unknown items into `new_other`).
   - Preserves previous known availability if a scrape returns `unknown`, retains older off-page items in state history, and **never corrupts a baseline on scrape error**.
   - Tracks `consecutive_errors`, `last_success_at`, `last_error`, and `last_error_at` in `run_health.json`, writing all JSON files atomically (`NamedTemporaryFile` + `fsync` + `os.replace`) under an advisory `fcntl.flock` lock.
5. **State Upload (`S3StateStore.upload_state`)**
   Uploads updated baseline and health JSON files back to S3 with `ContentType="application/json"`. Skipped automatically when `dry_run=True`.
6. **Deduplicated Notification & Structured Logging (`src/notifier.py`)**
   - Deduplicates alerts across overlapping targets using `(site, handle)` so the same SKU appearing in multiple collections produces only one alert (prioritizing `Restocks` over `New In-Stock`).
   - Builds one color-coded buying card per item: Green (`#2ECC71`) for Restocks, Blue (`#3498DB`) for New In-Stock, Red (`#E74C3C`) for errors/crashes, and Gray (`#95A5A6`) for heartbeats. Cards include a lock-screen-friendly headline and direct Product / Add-to-Cart / Collection links.
   - Respects Discord limits automatically: up to 10 embeds per message, auto-chunking across messages, and capping large drops at 20 cards with an overflow summary.
   - **Channel routing**: Stock cards go to `DISCORD_WEBHOOK_URL`; errors, fatal crash alerts, and hourly "no changes" heartbeats go to `DISCORD_OPS_WEBHOOK_URL` (falling back to the main channel if unset).
   - **Configurable error alerting**: `discord_error_threshold` (default `2` = alert starting on the 2nd consecutive failure) and `discord_error_repeat_interval` (default `6` = reminder every 6 failing runs); heartbeats toggled by `discord_notify_on_no_change`.
   - Sends the webhook via stdlib `urllib` and prints the full structured JSON run output (`summary`, `alerts`, `targets`, `errors`, `notification`) to CloudWatch Logs for auditability.

### Repository & Component Map

| Path | Responsibility |
| :--- | :--- |
| `targets.json` | Declarative config for sites, extraction settings, retry behavior, and all 5 monitored collections |
| `src/handler.py` | AWS Lambda entrypoint (`STATE_BACKEND=s3`), local CLI (`STATE_BACKEND=local`), filtering, dry-run & silent resync orchestration |
| `src/scraper.py` | Hybrid direct-HTTP Shopify `products.json` scraper with headless Playwright/Chromium fallback, Layton Gaming DOM fallback, retries & stage diagnostics |
| `src/monitor.py` | Pure stdlib diff engine, handle/status normalization, health tracking, locking & atomic writes |
| `src/notifier.py` | Cross-target deduplication, rich buying cards, heartbeats, error/crash alerts, sample previews, Discord limit handling, stdlib HTTP sender |
| `Dockerfile` | Builds on `mcr.microsoft.com/playwright/python:v1.52.0-noble` with pinned `playwright==1.52.0`, `boto3`, and `awslambdaric` |
| `infra/` | Terraform IaC (`versions.tf`, `variables.tf`, `main.tf`, `outputs.tf`, `terraform.tfvars.example`) |
| `scripts/deploy.sh` | Automated ECR bootstrap, ARM64 Docker build/push (tagged with timestamp + Git SHA), and `terraform apply` |
| `scripts/run_local.sh` | Local developer wrapper writing state to `./state/` for testing before deployment |
| `tests/` | 39 offline unit tests covering diff engine, scraper, notifier, and Lambda/local handler |
| `docs/PROJECT_OVERVIEW.md` | This leadership and stakeholder overview document |

### Infrastructure-as-Code & Deployment (`infra/` + `scripts/deploy.sh`)

All cloud resources are defined declaratively in Terraform (`hashicorp/aws ~> 5.0`, Terraform `>= 1.5.0`):

- **Amazon ECR** (`tcg-stock-monitor`): Stores the ARM64 container image with `scan_on_push = true` and a lifecycle policy keeping only the **last 3 images**.
- **Amazon S3** (`tcg-stock-monitor-state-<account-id>`): Private bucket with AES256 server-side encryption and all 4 Public Access Block protections enabled.
- **AWS Lambda** (`tcg-stock-monitor`): Container-image function running `arm64`, `2048 MB` memory, `600s` timeout (sized for worst-case 5 targets × 2 attempts + retry waits), no VPC/NAT.
- **IAM Roles (2 separate least-privilege roles)**:
  - Lambda role: scoped strictly to `s3:GetObject`, `s3:PutObject`, `s3:ListBucket` on the state bucket and CloudWatch log stream writes to `/aws/lambda/tcg-stock-monitor`.
  - Scheduler role: scoped strictly to `lambda:InvokeFunction` on the monitor function ARN.
- **EventBridge Scheduler** (`tcg-stock-monitor-hourly`): Triggers Lambda on `rate(1 hour)` (configurable expression, timezone, and enable/disable switch).
- **CloudWatch Log Group** (`/aws/lambda/tcg-stock-monitor`): 14-day log retention to prevent unbounded storage charges.
- **Optional AWS Budget** (`tcg-stock-monitor-monthly-budget`): Enabled when `budget_alert_email` is configured; notifies at **>80% actual** and **>100% forecasted** monthly spend (default `$5/month`).

**One-command deployment (`./scripts/deploy.sh`)**:
1. Initializes Terraform and bootstraps the ECR repository/lifecycle policy.
2. Logs into ECR and builds the ARM64 image with `--platform linux/arm64 --provenance=false` (ensuring Lambda compatibility).
3. Tags the image immutably with UTC timestamp + short Git commit SHA (`YYYYMMDDHHMMSS-<sha>`) and pushes it to ECR.
4. Applies the full Terraform stack pointing Lambda to the new image tag and prints output values.

### Testing & Verification

All 39 unit tests run completely offline in about 1.5 seconds (`python3 -m unittest discover -s tests -v`), using mocked Playwright pages, an in-memory fake S3 client, and mocked HTTP responses:

- `tests/test_monitor.py` (7 tests): path resolution, handle normalization, out-of-stock precedence, `allow_init` protection, new/restock/unknown/off-page diff behavior, metadata enrichment, and error isolation.
- `tests/test_scraper.py` (16 tests): retry/empty-item handling, browser crash isolation, subprocess watchdog timeouts, USD currency handling, extractor selectors, clean price selectors, full-catalog pagination, `[scrape-diag]` log structure, cross-platform launch args, and macOS Chrome fallback.
- `tests/test_notifier.py` (7 tests): quiet/transient-error suppression, error threshold & repeat cadence, cross-target deduplication, rich card building & chunking, heartbeats, and webhook User-Agent/HTTP error handling.
- `tests/test_handler.py` (9 tests): end-to-end seed → restock → dry-run flow on S3, local state store & path-traversal guard, site/target filtering, `.env` loading, CLI `--dry-run` / `--status`, `suppress_notifications`, channel routing, sample alerts, and Lambda event forwarding.

Before deploying container changes, engineers can also run `./scripts/run_local.sh --dry-run` locally and validate Terraform with `terraform -chdir=infra fmt -check` and `terraform -chdir=infra validate`.

---

## Cost Breakdown & Financial Guardrails

Estimates below assume the current 5 targets running hourly (~730 invocations/month) with ~30–60 seconds average runtime (45s midpoint) in `us-east-1`:

| AWS Service | Expected Monthly Usage | Estimated Cost (Free Tier / Standard) |
| :--- | :--- | :--- |
| **AWS Lambda (ARM64, 2,048 MB)** | ~730 invocations, ~65,700 GB-sec/month (at 45s avg) | **$0.00** within AWS Always-Free Tier (400,000 GB-sec/mo) / **~$0.88/mo** standard ($0.00001333/GB-sec) |
| **Amazon ECR** | ~0.5–1.5 GB across max 3 retained images | **~$0.15–$0.20/mo** (after free-tier image allowance) |
| **Amazon S3** | 6 small JSON files + ~4,400 GET/PUT calls/mo | **<$0.05/mo** |
| **EventBridge Scheduler** | 730 invocations/month | **$0.00** (14M invocations/mo Always-Free Tier) |
| **CloudWatch Logs** | Small structured JSON logs, 14-day retention | **$0.00–$0.10/mo** |
| **Total Estimated Monthly Cost** | | **~$0.20–$1.50/month** |

> *Note:* Actual runtime and image size depend on retailer catalog growth and response latency; these figures are engineering estimates derived from the Terraform configuration and published AWS pricing rather than pulled from a live AWS bill.

### Built-In Cost Protections
- **No VPC / No NAT Gateway**: Saves **~$32/month** in idle networking charges.
- **ARM64 (Graviton) Lambda**: Lower price per GB-second than x86_64 Lambda.
- **ECR lifecycle policy**: Automatically expires images beyond the 3 most recent builds.
- **CloudWatch log retention**: Automatically expires logs after 14 days.
- **AWS Budget alert**: Optional email warning at >80% actual and >100% forecasted spend against a `$5/month` default cap.

---

## Problems Faced & How They Were Solved

These challenges are drawn directly from the project's implementation and commit history (`c77986d` → `6b3b567` → `c43716c` → `6dcd0ab` → `5effff0` → `5fb5211` → `8b67f4f`):

1. **Third-Party Storefront Blocking (`storepass.co` HTTP 403 on Hobbiesville)**
   - *Problem*: Hobbiesville embeds a third-party catalog widget (`storepass.co`) that returns HTTP 403 to automated/cloud traffic, breaking DOM selector waits.
   - *Solution*: Bypassed `storepass.co` completely by issuing same-origin browser requests directly against first-party Shopify endpoints (`/collections/<handle>/products.json`).
2. **Missed Restocks on Older SKUs (Top-30 / Page-1 Blind Spot)**
   - *Problem*: The initial implementation only read the newest 30 items on Hobbiesville (`limit: 30`) and page 1 DOM cards on Layton Gaming. When older out-of-stock products restocked, they lived past page 1 and went completely undetected.
   - *Solution*: Upgraded both extractors to paginate **every page** of `/collections/<handle>/products.json?limit=250&page=N` (up to `max_pages: 40`), retained Layton Gaming's DOM grid as a fallback if page 1 JSON is unavailable, and enforced fail-loudly errors past page 1 so transient failures never silently truncate a catalog.
3. **Alert Floods During Baseline Expansion**
   - *Problem*: Switching from top-30 snapshots to full-catalog tracking makes hundreds of existing in-stock SKUs look "new" relative to old baselines, risking a massive Discord notification burst.
   - *Solution*: Added the `suppress_notifications` flag (Lambda event payload, CLI `--suppress-notifications`, `SUPPRESS_NOTIFICATIONS` env var) for silent baseline resyncs, building on `allow_init=True` silent seeding for newly added collections.
4. **Messy DOM Prices & Multi-Variant Product Pricing**
   - *Problem*: Raw text from Layton Gaming's `<dl class="price">` element mixed regular prices, sale prices, and labels together; meanwhile, Shopify products with multiple variants (e.g., packs vs. boxes) had different prices and mixed stock status.
   - *Solution*: Narrowed Layton Gaming's DOM fallback selectors to `.price--on-sale`, `.price__sale .price-item--sale`, and `.price__regular .price-item--regular`, and built `formatVariantPrice` in JSON extraction to compute min/max across available variants first (producing clean `$XX.XX` or `from $XX.XX` labels), and later enriched items with compare-at prices, thumbnails, and variant IDs used for direct Add-to-Cart links.
5. **Running Headless Chromium Reliably in AWS Lambda & Cross-Platform Dev**
   - *Problem*: Chromium crashes inside Lambda's constrained container sandbox (`/dev/shm`, user namespaces, zygote processes); modern Docker Buildx OCI provenance manifests fail Lambda image validation; and macOS developer environments differ from Linux containers.
   - *Solution*: Detected Lambda automatically (`AWS_LAMBDA_FUNCTION_NAME` / `AWS_EXECUTION_ENV`) to apply `--no-sandbox --disable-setuid-sandbox --disable-dev-shm-usage --disable-gpu --single-process --no-zygote` only inside Lambda; set `HOME=/tmp`; provisioned 2,048 MB RAM; isolated each target inside a fresh Chromium launch; built container images with `--platform linux/arm64 --provenance=false`; and added local macOS Google Chrome fallback (`/Applications/Google Chrome.app`) for developer testing.
6. **Duplicate Alerts, URL Tracking Noise, Ambiguous Availability Text & Flaky Outages**
   - *Problem*: Overlapping collections emit duplicate alerts for the same product; URLs carry changing query parameters (like `?srsltid=` or `?variant=`); phrases like `"Not in stock"` contain `"in stock"` and `"Unavailable"` contains `"available"`; and transient retailer glitches risk corrupting baselines or spamming error alerts.
   - *Solution*: Implemented canonical handle normalization (`normalize_handle`), cross-target `(site, handle)` deduplication, out-of-stock-first phrase matching, `unknown` availability preservation (keeping the last known status), strict non-mutation of baselines on error, 1 retry with a 10-second wait, structured `[scrape-diag]` telemetry, and configurable error alerting (threshold and repeat interval) routed to a separate ops channel so stock alerts stay clean.
7. **Operational Visibility Into Production Alerts**
   - *Problem*: Early Lambda run logs reported summary counts (`restock_count`, `new_in_stock_count`) without printing the exact items that triggered or per-target breakdowns, making run verification slower.
   - *Solution*: Expanded `run_monitor` return and CloudWatch JSON output to include full `alerts` and `targets` objects alongside `[scrape]` timing and sample item logs, then added hourly "no changes" heartbeats, immediate fatal-crash alerts, and `[SAMPLE]` previews so silence always means "checked, nothing new" rather than "broken".
8. **Mixed Currencies (CA$ vs. USD)**
   - *Problem*: Hobbiesville is a Canadian store and returned CA$ prices by default, making alerts inconsistent and harder to act on.
   - *Solution*: Configured `currency: "USD"` per site, requested `&currency=USD` on catalog fetches, switched the store session currency via `/cart.js`, and fail loudly if the active currency does not match—so every price is reported in USD.
9. **Hung Browsers Eating the Lambda Timeout**
   - *Problem*: A single stuck Chromium page or slow fetch could block for minutes and risk timing out the entire run, delaying alerts for every other store.
   - *Solution*: Each scrape attempt now runs in an isolated child process killed after 60 seconds, with 20-second fetch timeouts inside the page, so one bad store can never stall the rest.

---

## Security, Reliability & Known Current Limitations

### Security Controls
- **Least-Privilege IAM**: Separate IAM roles for Lambda (scoped only to its S3 state bucket and its own CloudWatch Log Group) and EventBridge Scheduler (scoped only to invoking the monitor Lambda).
- **Private Encrypted State**: S3 state bucket enforces AES256 encryption and blocks all public access across all four AWS S3 Public Access Block flags.
- **Image Vulnerability Scanning**: ECR runs `scan_on_push = true` on every pushed container build.
- **Secret Hygiene**: `infra/terraform.tfvars` and `.env` are gitignored; `discord_webhook_url` and `discord_ops_webhook_url` are marked `sensitive = true` in Terraform.
- **Path-Traversal Protection**: `LocalStateStore._target_path` verifies resolved paths remain inside `state_dir` using `relative_to`.
- **Credential Guidance**: Repository documentation explicitly advises using IAM users or IAM Identity Center (SSO) instead of root AWS credentials.

### Day-2 Operational Controls
- **Pause monitoring**: Set `schedule_enabled = false` in `infra/terraform.tfvars` and run `terraform apply`.
- **Dry-run test**: Invoke Lambda with `{"dry_run": true}` (zero S3 writes, zero Discord messages).
- **Resync baselines safely**: Invoke Lambda with `{"suppress_notifications": true}` after changing or expanding collections.
- **Inspect live logs & state**: Tail `/aws/lambda/tcg-stock-monitor` in CloudWatch or list objects in the S3 state bucket.
- **Clean teardown**: Run `terraform -chdir=infra destroy` to remove all provisioned AWS resources.

### Known Limitations (Honest Tradeoffs Today)
- **Sequential target execution**: A single Lambda scrapes targets one after another. This is fast and simple for 5 targets (~30–60s vs. the 600s timeout), but scaling to 20+ collections will call for parallel fan-out.
- **Hourly polling cadence**: Ultra-brief flash drops that sell out inside a single hour can be missed between checks (interval is easily configurable in Terraform).
- **Shopify-oriented extractors & Discord-only delivery**: Built around two Shopify retailers and Discord webhooks today; non-Shopify sites and Slack/Teams/Email adapters are future additions.
- **No filtering or price-drop logic yet**: Alerts trigger on all new in-stock items and restocks within a tracked collection—no keyword include/exclude rules, MSRP/price caps, or price-drop alerts yet.
- **Webhooks stored as Lambda environment variables**: Works cleanly with Terraform `sensitive = true`, though upgrading to AWS Secrets Manager or SSM Parameter Store is recommended as team access grows.
- **Local Terraform state & manual deploy script**: Simple for a single owner today; multi-engineer teams should migrate to S3 remote Terraform state and GitHub Actions CI/CD.

---

## Expansion Roadmap (How It Will Grow)

```mermaid
flowchart LR
  P0["Today (5 Targets, Hourly, Shopify, Discord, ~$1/mo)"] --> P1["Phase 1: Quick Wins (More Stores, Filters, Fast Polling, CI/Secrets)"]
  P1 --> P2["Phase 2: Multi-Channel & Analytics (Slack/Teams/Email, Non-Shopify, Price History)"]
  P2 --> P3["Phase 3: Platform Scale (SQS Fan-Out, DynamoDB, Dashboard, 20-100+ Targets)"]
```

### Phase 1 — Quick Wins & Immediate Business Expansion (Low Effort, High Impact)
- **Expand retailer & game coverage**: Onboard additional Shopify TCG retailers and new game lines (e.g., Pokémon on Hobbiesville, One Piece, Disney Lorcana, Yu-Gi-Oh!, Flesh and Blood, sports cards) via `targets.json` followed by a silent baseline resync.
- **Smart alert filters**: Add keyword include/exclude rules (e.g., sealed boxes only, ignore singles/accessories), MSRP/max-price thresholds, and price-drop alerts.
- **Release-window polling tiers**: Temporarily tighten `schedule_expression` (e.g., `rate(5 minutes)` or `rate(15 minutes)`) for high-priority drop windows without changing code.
- **Production hardening**: Move `DISCORD_WEBHOOK_URL` into AWS Secrets Manager or SSM Parameter Store, enable encrypted S3 remote Terraform state, and add GitHub Actions CI (`unittest`, `terraform fmt -check`, `terraform validate`, `bash -n`).

### Phase 2 — Multi-Channel Alerting, Non-Shopify Retailers & Analytics (Medium Effort)
- **Pluggable notification adapters**: Add Slack, Microsoft Teams, Email (AWS SES), and SMS (AWS SNS), plus finer per-category routing (e.g., MTG channel vs. Pokémon channel), building on the existing stock vs. ops channel split.
- **Non-Shopify retailer support**: Extend `SITE_EXTRACTORS` with adapters for WooCommerce, BigCommerce, custom storefronts, or official distributor/partner APIs while respecting retailer terms and anti-bot limits.
- **Historical inventory & pricing analytics**: Record restock and price-change events in S3/Parquet or DynamoDB to analyze sell-out velocity, restock cadence, and retailer pricing trends over time.

### Phase 3 — Horizontal Scale & Self-Service Platform (20–100+ Targets)
- **Parallel fan-out architecture**: Introduce a dispatcher Lambda + Amazon SQS (or Step Functions) so each retailer/collection executes concurrently with independent timeouts and blast-radius isolation.
- **DynamoDB state store**: Replace per-target S3 JSON files with DynamoDB for safe concurrent updates, TTL cleanup, and fast SKU lookups.
- **Self-service configuration & visibility**: Move target definitions out of the Docker image into S3/DynamoDB so non-engineers can add or pause collections via a lightweight status dashboard or Slack/Discord slash commands.
- **Hybrid fast-path scraping**: Use lightweight direct HTTP fetches (no Chromium) for storefronts that allow it, reducing Lambda memory/duration by 80–90% on those targets while keeping Playwright for JS-gated sites.

---

## Boss Briefing Cheatsheet

### 30-Second Verbal Elevator Pitch
> "I built a fully automated, serverless stock and restock monitor on AWS that watches entire Magic: The Gathering and Pokémon catalogs across Hobbiesville and Layton Gaming every hour—and alerts us in Discord the moment something new drops or an older sold-out SKU restocks. It runs 100% in the cloud with zero AI costs, zero laptops left on, and costs around a dollar a month—with built-in cost guardrails and Terraform automation so we can add new stores, games, and alert channels whenever we're ready."

### Anticipated Q&A

| Likely Question | Concise Answer |
| :--- | :--- |
| **"What does this actually save or make us?"** | Eliminates hours of manual storefront checking, catches overnight/weekend drops and older-SKU restocks before they sell out, and keeps the team focused on high-value decisions with clean, zero-spam alerts. |
| **"What does it cost to run, and can the bill spike?"** | Estimated ~$0.20–$1.50/month (often near $0 inside AWS Free Tier). We avoided the ~$32/month NAT Gateway cost, capped ECR to 3 images and CloudWatch to 14 days, and built in a `$5/month` AWS Budget alert that emails at >80% actual or >100% forecasted spend. |
| **"Why AWS Lambda instead of a laptop or an EC2 server?"** | Laptops sleep, lose Wi-Fi, and fail when someone travels; EC2 runs and bills 24/7 and needs OS patching. Lambda runs only ~1 minute per hour, scales to zero, restarts cleanly on every run, and is version-controlled via Terraform. |
| **"Why didn't we use an AI agent to browse the sites?"** | Stock checks are deterministic data extraction and diffing. Skipping AI agents saves ongoing token fees, avoids latency spikes, guarantees repeatable results, and eliminates hallucinated "in stock" alerts. |
| **"What happens if a store changes its site or blocks us?"** | Each target runs in an isolated browser with retries and never corrupts saved baselines on error. Layton Gaming has a DOM fallback if JSON fails. Each attempt has a hard 60-second watchdog. Failures post an error alert to a separate ops Discord channel (starting on the 2nd consecutive failure by default, with reminders every 6 runs) backed by structured CloudWatch diagnostics, so we fix only that retailer while the others keep running. |
| **"How quickly can we add a new retailer or card game?"** | Adding another collection on an existing Shopify store is a small config change: add an entry to `targets.json`, redeploy with `./scripts/deploy.sh`, and run one silent baseline resync. Adding a brand-new Shopify store is similarly quick; non-Shopify sites just need one new extractor function in `src/scraper.py`. |
| **"How do we pause it or shut it down if priorities change?"** | Pause immediately by setting `schedule_enabled = false` and running `terraform apply`, or remove all cloud resources cleanly with one command: `terraform -chdir=infra destroy`. |
