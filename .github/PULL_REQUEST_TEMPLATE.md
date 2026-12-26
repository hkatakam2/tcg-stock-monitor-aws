## Linked Issue

Closes #<issue-number>
<!-- Replace <issue-number> with the GitHub issue ID. Merging this PR to main automatically closes the linked issue. -->

## Summary of Changes

- 

## Acceptance Criteria Verification

<!-- Briefly note how each acceptance criterion on the linked issue was verified (test output, dry-run summary, screenshot, etc.). -->

- 

## Verification Checklist

- [ ] All acceptance criteria on the linked issue are verified and checked off
- [ ] Local checks pass (`./scripts/check.sh`)
- [ ] Unit tests added or updated for behavior changes (or N/A for non-code changes)
- [ ] Runtime / Terraform / local dry-run verification completed (if applicable, else N/A)
- [ ] No secrets, `.env`, `infra/terraform.tfvars`, or Terraform state files committed

## Operational Impact & Rollout

- **Requires AWS redeploy (`./scripts/deploy.sh`) after merge?** No / Yes (explain)
- **Requires silent baseline resync (`suppress_notifications: true`)?** No / Yes (explain)
