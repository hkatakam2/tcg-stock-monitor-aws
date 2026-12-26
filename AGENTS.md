# Agent Guidelines

This repository uses **trunk-based development** with `main` always operational. Follow these rules for every modification:

- **Never push directly to `main`.**
- **Always start with a GitHub Issue** containing an Acceptance Criteria checklist (use `.github/ISSUE_TEMPLATE/`).
- **Work on a short-lived temporary branch** created from up-to-date `main`, named `<type>/<issue-num>-<short-slug>`.
- **Keep changes scoped** to the linked issue. Avoid modifying unrelated runtime, infrastructure, or config files.
- **Run `./scripts/check.sh`** locally before pushing and fix any failures.
- **Open a Pull Request against `main`** following `.github/PULL_REQUEST_TEMPLATE.md` with `Closes #<issue-num>` and a completed verification checklist.
- **Wait for green `CI Gate` and `PR Hygiene` checks** before squash-merging to `main`.
- **Never commit secrets or Terraform state**, including `.env`, `infra/terraform.tfvars`, `*.tfstate*`, or `*.tfplan`.
- **Never run `./scripts/deploy.sh` or `terraform apply`** unless the user explicitly asks to deploy to AWS.
