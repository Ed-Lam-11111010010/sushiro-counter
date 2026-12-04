# Instagram Phase 2: evidence, staging and release (historical)

> This records the initial Phase 2 design. The current implementation, release
> settings and verified blockers are documented in
> [instagram-release-phase3.md](instagram-release-phase3.md).

This experiment keeps `productionEnabled: false` and `killSwitch: true`. PR #27 is read-only
input, and the tracked menu and promotion files on this branch are the merged `master`
baseline. Generated winter prices are available in staging artifacts for review.

## Evidence and lifecycle

- The December 1 post and reel identify the same named campaign. A final, explicit
  campaign footer associates December 2, 2026 with all Hong Kong branches and
  limited stock until sold out. Item-scoped or multiple dates do not use this rule.
- Accept an inferred HKD dollar price in the campaign only when the canonical public
  Instagram page independently confirms the official author, the complete saved caption,
  and a literal matching name-and-price row. The audit records the quotation, URL,
  normalized caption digest, author evidence, date, branch and stock wording.
  Images are not the evidence for those prices. A caption or price change requires review.
- Stable campaign and product IDs are independent of whether the source is a post or reel.
  Equivalent normalized names are deduplicated; conflicting prices are quarantined.
  Existing catalog matches keep their IDs and prices. The caps are 12 distinct items per
  campaign, 24 total, and five campaigns per release; exceeding any cap blocks the batch.
- A partial scan stays review-only and cannot advance the complete checkpoint or trigger
  publication. Missing posts never constitute withdrawal evidence.
- After an eligible campaign is published, a daily read-only check re-fetches its evidence.
  An unavailable or changed post is reported for review and leaves menu state alone.
  An unchanged caption does not prove stock remains. Remove an item or campaign only
  via a reviewed `withdrawal` record with HTTPS evidence, reason, and effective date,
  or an explicitly verified `endDate`. Retain the IDs and evidence. The official menu
  updater will regenerate the online and offline menus when the date becomes effective.

## Staging and repeatable tests

`scripts/fixtures/instagram-pr27-campaign.json` keeps the literal price rows and footer
from the pinned PR #27 head. CI reconstructs the metadata rather than relying on
Instagram connectivity during regression tests.

    python -m unittest discover -s scripts -p "test_instagram_release.py"
    python scripts/instagram_release.py fixture --output .cache/instagram-staging

The live Windows staging run independently re-fetched both real public captions and
rendered 10 unique products. The Node stage test exercises actual staged prices,
offline reload, and saved-order totals after removal. Failure and restoration are
tested against isolated bundles; no GitHub Pages production deployment is involved.

## Future production activation

1. Independently review the policy, the generated artifacts, and the workflow. Install
   protection on `master` requiring up-to-date Ubuntu and Windows validation. Configure
   the protected `instagram-autopublish` environment and a narrowly scoped GitHub App
   credential (`INSTAGRAM_RELEASE_PR_TOKEN`) for opening generated PRs so their CI runs.
   Keep credentials and the approval variables out of the review workflows.
2. The release runs only from trusted `master` code after both checked-in and repository
   gates approve the same policy version. It reads repository-owner Windows candidate
   drafts as JSON at their exact head; candidate executable files are never checked out.
   The protected job independently fetches the public source. If hosted Instagram access
   is incomplete, stale, unavailable or conflicting, keep the candidate for review.
3. Release regenerates promotion data, menu and offline fallback together, and writes
   base/candidate revisions and hashes. The generated master PR is merged only after
   both CI jobs pass on its exact head. The merge supplies that SHA to GitHub, and the
   Pages dispatch pins the resulting master revision. A failed deployment fails the job
   and keeps the receipts for review.
4. If an independently approved rollback is needed, dispatch the same release with
   `rollback: true`. It restores only the last Instagram release and refuses if any
   controlled files have changed since. The restoration uses its own generated PR,
   exact-head CI, and Pages verification. If official updates have intervened, prepare
   a reviewed targeted rollback instead.

The production workflow, token, and Pages path remain unexercised by this experiment.
Successful local HTTP staging and hosted read-only CI are not evidence that GitHub-hosted
runners can reliably fetch the live Instagram pages.
