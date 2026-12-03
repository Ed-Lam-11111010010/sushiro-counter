# Instagram release hardening: Phase 3

Status recorded 2026-12-03. This experimental branch still has
`productionEnabled: false` and `killSwitch: true`. No Instagram item has been
written to the production menu or merged to `master` by this work.

## Candidate queue and evidence

- The trusted queue reads every eligible draft from the configured candidate
  branch and orders them by creation time, then PR number. PR #28 therefore cannot
  starve PR #27. Candidate code is never checked out or executed in the publisher;
  only the bounded candidate JSON file is read and schema-validated.
- Each candidate PR receives a persistent receipt comment keyed by its head SHA,
  trusted base SHA, policy version, and refreshed-evidence digest. A failed source
  read is retryable. Only the Actions bot's receipt is accepted; a receipt becomes
  stale when the candidate/base/policy changes or after 20 hours, so the daily
  scheduled run cannot be suppressed by a slightly early next run.
- Every submitted URL is re-fetched from the public post before prices, dates,
  branch scope, or item type can qualify. Old candidate prices are discovery hints
  only. Partial profile coverage remains marked incomplete; its verified individual
  posts may be reviewed, while missing products never count as withdrawals.
- PR #27 and #28 are regression fixtures. The live PR #27 campaign preview contains
  ten distinct products, starts on 2026-12-02, applies to all Hong Kong branches,
  and records until-sold-out evidence. PR #28's HK$17 scallop is quarantined as an
  existing menu duplicate and restricted-branch item; it does not create a second
  scallop or replace its price.
- Existing campaign additions keep the campaign and product IDs, saved-order IDs,
  previous prices, and prior evidence. New source history is appended. A conflicting
  repeat price is quarantined and cannot update the existing product.

## Concurrent releases and deployment checks

The official updater, Instagram publisher, and Pages deployment share the
`sushiro-menu-publish` Actions concurrency group with `queue: max`; this queues up
to 100 runs instead of replacing an already-pending update. Both merge paths check
that `master` still matches the validated base and use an exact PR head SHA. The
official updater and candidate detector only execute on `master`; deployment is
also restricted to `master`.

The daily publisher workflow also runs a separate, contents-read-only lifecycle
revalidation job. It records unchanged evidence, changed evidence, unavailable
sources, withdrawals, and expirations as an Actions artifact. It does not edit the
menu or infer a sell-out date, and it has no dependency on candidate queue processing.

Generated releases carry hashes for `menu.json`, `data/promotions.json`, and
`index.html`, plus the exact Git revision. The deployment manifest uses a public
root-level filename so Pages artifact filtering cannot silently drop it. Deployment
checks that `master` is still at the expected commit before upload and after reading
back the served manifest and all three assets. The staging rollback test keeps the
previous bundle when health/readback fails and restores only the prior audited revision.

The release workflow uses an ephemeral `GITHUB_TOKEN`, scoped in that job to
`contents: write`, `pull-requests: write`, and `actions: write`; the read-only source
check has only `contents: read` and no repository secret. GitHub's
[`GITHUB_TOKEN` permissions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions)
do not include Administration, so trusted updater and publisher preflights also require
`SUSHIRO_RELEASE_CONTROLS_TOKEN`, a separate repository-scoped credential with only
Administration read access. It cannot write menu data or merge PRs and is referenced
only by the master-only updater/publisher jobs, never by candidate workflows. This
credential is not configured in the repository today; those jobs stop before any
menu write or merge until it is.

## Real read-only source check and current blockers

On 2026-12-03 the local Windows scanner fetched 12 public posts, reported profile
access successful and discovery complete, and persisted a local scan state/report.
A separate live preview re-fetched the PR #27/#28 submissions and found 63 candidate
rows: 10 eligible for a review preview, 53 quarantined, one campaign preview, and no
batch-limit overflow. The preview includes the ten PR #27 winter products and their
explicit source, price, date, branch, and availability evidence. The data remains
under ignored `.cache/phase3`; tracked `menu.json` and `data/promotions.json` were not
changed.

The current experimental checkout cannot run its new read-only workflow on GitHub
until that workflow exists on the default branch: GitHub only accepts
[`workflow_dispatch`](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch)
for a workflow file present on the default branch. Merging to
`master` to unlock that check is outside this review. Until then, the safe runner is
the local Windows scanner in read-only mode, writing only local state, candidate,
and report files. Any later candidate submission must use the separate review-only
bridge, never a release credential.

Repository settings were read directly from GitHub on 2026-12-03:

- `master` has no branch protection or ruleset. The required Ubuntu and Windows
  checks are defined and exercised by PR CI, but are not configured as required
  branch checks.
- The `instagram-autopublish` environment does not exist, so it has no required
  reviewers or master-only deployment policy.
- No stored Actions secrets or variables provide a separate release credential or
  enablement flag. The only existing Pages environment is not the Instagram release
  gate.
- The release preflight fails closed for these missing controls. No settings were
  bypassed or changed.

Production activation remains blocked pending independent review and repository
administrator configuration of branch protection, required checks, and a protected
release environment. Keep both policy flags closed until then.

## Checks

Run the Python policy, queue, lifecycle, rollback and Pages readback tests with:

```powershell
python -m unittest discover -s scripts -p 'test_instagram_autopublish.py'
python -m unittest discover -s scripts -p 'test_instagram_release.py'
```

The full repository validation and current GitHub CI results are reported with the
Phase 3 review PR description.
