# Official menu updater release flow

The official menu updater still runs daily at **06:00 Hong Kong time**. It continues to create a PR containing only generated `menu.json` and `index.html` changes. It now pins the source master revision and PR head, validates both exact revisions, and refuses to merge if either moved.

## Exact-head validation and branch protection

The trusted `validate-menu-head.yml` workflow runs from `master` for manual dispatches and trusted `pull_request_target` events. Its Ubuntu and Windows jobs check out the exact PR head SHA and run with read-only repository permissions. A separate status-writing job rechecks that the PR remains open on `master` at the same SHA, then writes these commit status contexts to that SHA:

- `menu-validation/ubuntu`
- `menu-validation/windows`

The status publisher does not check out or execute PR code. This matters because GitHub Actions check runs from `workflow_dispatch` do not satisfy required status checks by themselves. The exact-SHA commit statuses can satisfy branch protection when an administrator requires these contexts; the updater also verifies both statuses link to the validation run it dispatched. See GitHub's [required-check troubleshooting](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks) and [commit-status API](https://docs.github.com/en/rest/commits/statuses).

At the time this change was prepared, GitHub reported that `master` has no classic branch protection and the repository has no rulesets. The workflow does not modify those settings, so administrators must require both status contexts above from the **GitHub Actions** app before treating GitHub branch protection as active. These names are deliberately distinct from the `validate` and `validate-local-scanner-windows` check-run names, avoiding GitHub's same-name check/status collision. The official updater independently refuses to merge unless both exact-head statuses pass.

Automated status checks and human PR reviews are separate controls. If master requires a human approval for every PR, the official updater will leave its menu PR open and will not bypass review or use administrator privileges. To keep fully unattended official menu updates, do not require human approval for that update path; if policy requires approval, treat menu updates as supervised.

## Merge and Pages deployment

The updater merges only after the exact PR head has both successful statuses, the PR still targets the original master revision, and GitHub reports the PR clean and eligible. It uses a head-SHA match on the merge request. A stale PR, required review, failed check, or conflict remains unmerged for a later retry or review.

The updater and Pages deployment share a FIFO concurrency queue. The updater releases the queue after it dispatches Pages; a separate job waits outside the queue, avoiding a deployment deadlock. The Pages workflow requires the exact merged SHA to still be `master`, names its build and receipt artifacts with both run ID and attempt, and reads back a revision manifest plus the served menu, promotions, and app files. Receipts retain `deploymentConclusion` for compatibility with PR #13 and include the stricter master-freshness result. A failed deployment/readback/freshness check leaves a failed receipt and fails the workflow.

For manual recovery after a failed Pages run, dispatch **Deploy to GitHub Pages** on `master` with the current full master SHA and a fresh request ID. Verify the new run's receipt before treating the site as updated. This retries the deployment only; it does not merge a PR.

## Integration acceptance without menu publication

After this workflow is available on `master` and an administrator has required the two `menu-validation/*` status contexts, run the live acceptance check from a trusted checkout with `gh` authenticated:

```powershell
python scripts/github_integration_acceptance.py `
  --repository Ed-Lam-11111010010/sushiro-counter `
  --pr 13 `
  --expected-sha <exact-open-PR-head-sha> `
  --request-id acceptance-<unique-id> `
  --pages-revision <revision-with-an-existing-verified-pages-receipt> `
  --pages-request-id <matching-pages-request-id> `
  --dispatch-validation
```

The check dispatches only exact-head validation, verifies the resulting commit statuses and branch protection, then downloads and validates an already-created Pages receipt. It never dispatches Pages, changes menu data, merges a PR, or enables Instagram publishing. It exits blocked while the trusted workflow, required contexts, exact statuses, or matching Pages receipt are unavailable.

## Existing safeguards

No production menu data or calculator code is part of this compatibility change. The update schedule remains daily at 06:00 HKT. No Instagram publication controls or repository protection settings are changed. The existing official source updater remains the only automated menu publisher in this PR.
