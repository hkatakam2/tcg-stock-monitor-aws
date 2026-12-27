# Hobbiesville MTG Coverage Comparison Test (Source of Truth)

- **Linked Issue:** [#9 — feat: add Hobbiesville MTG Pre-Orders (live) and WotC MTG (shadow) for coverage comparison test](https://github.com/hkatakam2/tcg-stock-monitor-aws/issues/9)
- **Configuration File:** [`targets.json`](../targets.json)
- **Status:** Active design / ready for 3–5 day parallel trial after merge and manual deploy
- **Scope:** Candidates 1 + 2 only (site-wide `/products.json` is intentionally excluded). All 5 existing targets remain active and unchanged, including **`pokemon_online`**.

---

## Why We Are Running This Test

Hobbiesville omitted two `(Early Access) MTG X Star Wars` bundles and two `MTG X Secret Lair x Dune` listings from `/collections/magic-the-gathering`. Because those items had an empty `product_type` and lacked the `Brands:Magicthegathering` tag, our original three Hobbiesville collection feeds never saw them:

| Missed Product (USD) | Status at Verification (Dec 27, 2026) | Original 3 MTG Feeds | `mtg_pre_orders` (Live) | `wotc_mtg` (Shadow) |
| :--- | :--- | :-: | :-: | :-: |
| `(Early Access) MTG X Star Wars Booster Box + Collector Booster Box (Pre Order)` (\$628.00) | Sold Out | Missed | Caught | Caught |
| `(Early Access) MTG x Star Wars Booster Box + 1 Collector Booster Pack (Pre Order)` (\$203.00) | In Stock | Missed | Caught | Caught |
| `MTG X Secret Lair x Dune: Deserts of Arrakis` (\$49.00) | In Stock | Missed | — | Caught |
| `MTG X Secret Lair x Dune: Balance of Power` (\$48.00) | In Stock | Missed | — | Caught |

Instead of running a split A/B test (which would drop coverage on alternating runs) or replacing existing feeds blindly, we run **both new candidate feeds in parallel inside the same hourly run** for 3–5 days and compare real CloudWatch results side by side.

---

## Active 7-Target Test Matrix

| Target ID | Role | Store & Collection | Mode | Pages | Live Baseline Size (Dec 27) |
| :--- | :--- | :--- | :--- | :-: | :-: |
| `mtg_all` | Control (existing) | Hobbiesville — MTG (All) | **Live** (`notify: true`) | 3 | 528 items |
| `mtg_booster_boxes` | Control (existing) | Hobbiesville — MTG Booster Boxes | **Live** (`notify: true`) | 1 | 116 items |
| `mtg_collection_boxes` | Control (existing) | Hobbiesville — MTG Collection Boxes | **Live** (`notify: true`) | 1 | 10 items |
| `magic_online` | Control (existing) | Layton Gaming — Magic Online | **Live** (`notify: true`) | 1 | 5 items |
| `pokemon_online` | Control (existing) | Layton Gaming — Pokémon Online | **Live** (`notify: true`) | 1 | 15 items |
| `mtg_pre_orders` | **Candidate 1** | Hobbiesville — MTG Pre-Orders | **Live, deduped** (`notify: true`) | 1 | 18 items |
| `wotc_mtg` | **Candidate 2** | Hobbiesville — WotC MTG (Shadow) | **Shadow** (`notify: false`) | 3 | 526 kept / 617 raw |

---

## How Shadow Mode Works (Plain English)

Setting `"notify": false` on `wotc_mtg` tells the monitor to:

1. **Scrape and track normally:** Fetches `/collections/wizards-of-the-coast`, applies the sealed-MTG filter, diffs against `baselines/hobbiesville-wotc-mtg.json`, and records every new item or restock in **CloudWatch Logs** (`result["alerts"]`) tagged with `"notify": false`.
2. **Stay completely quiet in Discord:** [`collect_alerts`](../src/notifier.py) skips any item with `notify: false`, so shadow targets **never** send Discord stock cards and **never** overwrite or duplicate a live target's card during cross-target deduplication.
3. **Keep existing live alerts clean:** Overlapping items seen by both `mtg_pre_orders` (Live) and `wotc_mtg` (Shadow) produce **one** Discord alert card from the live target, while CloudWatch logs record both detections for comparison.

---

## Sealed-MTG Filter Rules (`wotc_mtg`)

Hobbiesville's `/collections/wizards-of-the-coast` feed includes ~91 non-MTG or non-sealed items (mostly Dungeons & Dragons books, RPG reference cards, minis, board games, plus a few blankets, tins, playmats, and singles). [`_filter_scraped_items`](../src/scraper.py) runs identically on both direct HTTP and Playwright fallback paths:

- **Must match at least one `include_keywords` term** (in title, URL, tags, or product type):
  `mtg`, `magic: the gathering`, `magic the gathering`, `magicthegathering`, `secret lair`, `booster box`, `booster pack`, `commander deck`, `prerelease`
- **Excluded `exclude_product_types`:**
  `Books`, `Print Books`, `Comic Book`, `Role Playing Game`, `Miniature`, `Board Games`, `Dice`, `Single`, `Homeware`, `Playmat`, `Event`, `Sleeves`, `Binder`, `Tin`
  *(Note: `"Deck Box"` is intentionally **not** excluded because Hobbiesville mistagged `MTG - Secrets of Strixhaven - Commander Deck - Lorehold Spirit` with `product_type: "Deck Box"`.)*
- **Excluded `exclude_keywords`:**
  `dungeons & dragons - 5th edition`, `dungeons and dragons 5th edition`, `dungeons & dragons: 5e`, `d&d: 5e`, `d&d `, `fleece throw blanket`, `tin lunch box`, `categories:role playing games`, `categories:supplies`

**Live filter verification (Dec 27, 2026):** **617 raw products → 526 sealed MTG kept (85%), 91 non-MTG / accessories dropped (15%)**:
- Books & Print Books: 49 dropped
- Role Playing Game / Miniature / Board Games: 20 dropped
- Playmat / Homeware / Tin / Dice: 9 dropped
- D&D Tarokka Decks / Map / DM Packs: 10 dropped
- Singles & Comic Book: 3 dropped

---

## Rate-Limit Safeguards (Preventing Shopify `429`s)

To safely run 5 Hobbiesville targets in a single run without triggering Shopify `429 Too Many Requests`:

1. **Shared per-host HTTP session:** [`scrape_all_targets`](../src/scraper.py) reuses one `CookieJar` and opener per `(site_id, origin)`, so `/cart.js?currency=USD` is only called once per host instead of once per collection.
2. **Request pacing:** `sites.hobbiesville.request_delay_seconds = 1.2` spaces out `/cart.js`, page 2+ pagination, and consecutive Hobbiesville targets.
3. **Polite `429` retry:** On HTTP `429`, `_scrape_shopify_http_target` waits for `Retry-After` (clamped to `1.0–5.0s`, defaulting to `max(2.0, request_delay)`) and retries once before falling back to Playwright.
4. **Live result:** All **7 / 7** targets succeeded over direct HTTP in **14.9 seconds** with **0 Playwright fallbacks** and **0 HTTP `429` failures**.

---

## Verification Proof Screenshots

### 1. Live 7-Target Coverage Proof (Previously Missed Drops Caught)
![Live Coverage Proof — Previously Missed MTG Drops Caught](./images/shadow-test/01-coverage-comparison.png)

### 2. Shadow Mode Proof (Discord Clean vs. CloudWatch Full Scoreboard)
![Shadow Mode Proof — Zero Noise in Discord, Full Logs for Review](./images/shadow-test/02-shadow-mode-proof.png)

### 3. `wotc_mtg` Filter Accuracy & Local Check Summary
![MTG-Only Filter Accuracy & Automated Checks](./images/shadow-test/03-filter-and-checks.png)

---

## 3–5 Day Evaluation Scoreboard Template

After 3–5 days of hourly production runs, pull `/aws/lambda/tcg-stock-monitor` logs from CloudWatch and populate this table:

| Metric | Control (`mtg_all` + `booster_boxes` + `collection_boxes`) | Candidate 1 (`mtg_pre_orders`, Live) | Candidate 2 (`wotc_mtg`, Shadow) |
| :--- | :-: | :-: | :-: |
| Total runs completed (HTTP vs fallback) | TBD | TBD | TBD |
| Total HTTP `429` / scrape errors | TBD | TBD | TBD |
| Real MTG stock alerts detected | TBD | TBD | TBD |
| **Unique** real MTG drops missed by Control | 0 (baseline) | TBD | TBD |
| False positives (non-MTG / accessories) | TBD | TBD | TBD |

### Graduation & Rollback Criteria
- **Graduate `wotc_mtg` to Live (`notify: true`):** When it catches 100% of real sealed-MTG drops detected by the control targets (plus unique drops like Secret Lair / Early Access) with **0–1 non-MTG false positives** and stable direct-HTTP reliability.
- **Keep `mtg_pre_orders`:** Keep if it catches any pre-order listing lacking `vendor = Wizards Of The Coast`, or if we later move it to a faster cadence.
- **Prune redundant feeds:** Only remove `mtg_collection_boxes` / `mtg_booster_boxes` / `mtg_all` after reviewing the 3–5 day scoreboard in a follow-up issue/PR.
- **Rollback:** Set `"enabled": false` on `mtg_pre_orders` and/or `wotc_mtg` in `targets.json` (or revert the PR) and redeploy manually.

---

## Post-Merge Rollout Checklist (Manual)

GitHub Actions CI does **not** auto-deploy to AWS. After this PR is approved and squash-merged to `main`:

1. Sync local `main`:
   ```bash
   git checkout main && git pull --ff-only origin main
   ```
2. Deploy the updated image and `targets.json` to AWS Lambda:
   ```bash
   ./scripts/deploy.sh
   ```
3. Seed the two new baselines silently (one-time) so existing in-stock items (like the already-live Star Wars pack and Secret Lair Dune listings) don't trigger a burst on the first hourly run:
   ```bash
   aws lambda invoke \
     --region us-east-1 \
     --function-name tcg-stock-monitor \
     --payload '{"suppress_notifications": true}' \
     --cli-binary-format raw-in-base64-out \
     /tmp/lambda-seed.json && cat /tmp/lambda-seed.json
   ```
4. Let the hourly EventBridge schedule run for **3–5 days**, then review the CloudWatch logs against the scoreboard above.
