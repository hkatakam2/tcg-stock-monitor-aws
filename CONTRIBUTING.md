# Contributing & Trunk-Based Development Workflow

`main` is the single long-lived, always-operational branch for **`tcg-stock-monitor-aws`**. All changes go through a short-lived temporary branch and pull request gated by automated CI checks.

## Core Principles

- **`main` stays operational and deployable** — never push directly to `main`.
- **Every modification starts with an issue** containing a clear **Acceptance Criteria** checklist.
- **Short-lived branches only** — create a branch per issue, keep changes focused, and delete the branch automatically on merge.
- **Green CI before merge** — both `CI Gate` and `PR Hygiene` must pass before squash-merging into `main`.

## Step-by-Step Workflow

1. **Create a GitHub Issue with Acceptance Criteria**
   - Open a new issue using one of the templates in `.github/ISSUE_TEMPLATE/` (Feature / Modification, Bug Fix, or Chore / Infrastructure / Maintenance). Blank issues are disabled.
   - Fill out the **Acceptance Criteria Checklist** (`- [ ] ...`) with concrete, testable criteria.

2. **Create a Short-Lived Branch from `main`**
   ```bash
   git checkout main
   git pull --ff-only origin main
   git checkout -b "<type>/<issue-num>-<short-slug>"
   ```
   Examples: `feat/12-add-store`, `fix/18-timeout-retry`, `chore/21-update-docs`.

3. **Implement and Verify Locally**
   - Keep changes minimal and scoped to the linked issue.
   - Add or update unit tests for any behavior change.
   - Run the single-command local check runner before pushing:
     ```bash
     ./scripts/check.sh
     ```
   - For scraper/runtime changes, also run a local dry-run if Playwright is installed:
     ```bash
     ./scripts/run_local.sh --dry-run
     ```
   - Check off verified acceptance criteria on the GitHub issue.

4. **Open a Pull Request**
   - Push your branch and open a PR targeting `main` using `.github/PULL_REQUEST_TEMPLATE.md`.
   - Link the issue with a closing keyword (e.g., `Closes #12`).
   - Check off every item in the **Verification Checklist** once verified (draft PRs may leave checklist items unchecked while in progress, but ready-for-review PRs must complete them).

5. **Pass CI and Squash-Merge to `main`**
   - Wait for `CI Gate` and `PR Hygiene` to pass.
   - Squash-merge the PR into `main` (this maintains linear history, closes the linked issue automatically, and deletes the temporary branch).

6. **Sync Local `main` and Deploy Manually (If Needed)**
   ```bash
   git checkout main
   git pull --ff-only origin main
   ```

## Automated CI Checks

| Workflow / Job | What It Verifies |
| :--- | :--- |
| `CI` → `Python Lint & Tests` | `compileall`, `ruff check .`, `unittest` discovery, `pytest --cov=src` |
| `CI` → `Config & Shell Scripts` | `scripts/validate_config.py` (`targets.json`), GitHub YAML parsing, `bash -n`, executable bits, `shellcheck`, no tracked secrets/state |
| `CI` → `Terraform Format & Validate` | `terraform fmt -check`, `init -backend=false`, `validate` |
| `CI` → `Docker Image Build & Smoke Test` | `hadolint`, `docker build`, Python imports + `/app/targets.json` smoke test, runtime unit tests inside the container |
| `CI` → `CI Gate` | Single aggregate status check requiring all four CI jobs above to succeed |
| `PR Hygiene` | Requires a valid linked issue (`Closes #N`, not a PR) and all PR verification checkboxes checked on non-draft PRs (warns if linked issue still has unchecked acceptance criteria) |

## Deployment Note (No Auto-Deploy CD)

GitHub Actions CI intentionally does **not** deploy to AWS automatically because Terraform state is managed locally (`infra/terraform.tfstate` is gitignored). When a merged change affects runtime code, `targets.json`, `Dockerfile`, or `infra/`, deploy explicitly from an up-to-date `main` branch:

```bash
./scripts/deploy.sh
```
