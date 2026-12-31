# Instagram release hardening: Phase 3

> **Update 2026-12-31:** the owner approved policy `sushiro-instagram-autopublish-v3` with
> unattended policy `sushiro-instagram-unattended-v2`. Literal caption listings may publish
> without carousel OCR or an end date, open-ended items are listed for 30 days
> (`displayUntil`), new promotions are allowed, and each run adds at most three items.
> The policy file is now armed; repository variables, `SUSHIRO_RELEASE_CONTROLS_TOKEN` and
> the master-only environment are the remaining gates. Text below that describes closed
> policy flags or a required pull-request review is historical.

Status recorded 2026-12-04. This experimental branch still has
`productionEnabled: false` and `killSwitch: true`. No Instagram item has been
written to the production menu or merged to `master` by this work; PR #29 already
published the ten-item winter campaign to master.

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

The official updater and Instagram publisher hold the
`sushiro-menu-publish` lock only while merging and dispatching Pages. The Pages
workflow uses the same group. Each merge dispatches `deploy.yml` with the exact
merge revision and a unique request ID; a separate job waits after the merge job
ends and releases its lock. The deployment workflow saves a readback receipt as an
Actions artifact, and the waiter selects that run by revision and request ID, then
checks the persisted receipt independently. A stale master revision cannot deploy.
The shared group uses `queue: max`, retaining queued updates instead of replacing
the pending run.

The lock coordinates these workflows, but it cannot serialize a direct
administrator merge. Before enabling Instagram publication, configure strict
`master` checks and disable administrator bypass so GitHub itself rejects a PR
whose base moves between the final check and merge. Those protections are absent
today. The official updater stays on its existing schedule and checks the exact
base and candidate head immediately before merge; missing repository protection
remains an administrator prerequisite for race-free merges.

The existing official-site updater remains enabled on its daily 06:00 HKT schedule.
It does not depend on the new Instagram release credential or environment. It keeps
its automatic official-menu merge behavior, with exact-head Ubuntu/Windows checks,
then explicitly dispatches Pages for the merged SHA. This prevents Instagram
administrator prerequisites from disabling existing official menu updates.

Instagram publication is supervised when the `instagram-autopublish` environment
has required reviewers: every scheduled or manually enabled run pauses at its
approval job before acquiring the publication lock. Because approval is requested
before candidate planning, a protected configuration would ask for approval on
each daily run even when no item qualifies. That is supervised operation, not
unattended publication. Unattended operation uses a separate master-only environment;
the supervised environment's reviewer rule remains intact. The actual repository
does not currently have either Instagram release environment, so neither approval
path is configured.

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

The Instagram publisher uses an ephemeral `GITHUB_TOKEN`, scoped in its release job
to `contents: write`, `pull-requests: write`, and `actions: write`. Generated branch
push authentication is supplied only to that `git push` process and is not written
to the checkout's Git config. The official menu updater retains its pre-existing
repository-scoped token behavior and does not need the new release-controls secret.
The read-only source check has only `contents: read` and no repository secret. GitHub's
[`GITHUB_TOKEN` permissions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions)
do not include Administration, so the Instagram publisher preflight requires
`SUSHIRO_RELEASE_CONTROLS_TOKEN`, a repository-scoped fine-grained token with only
`Administration: read` and `Variables: read`. It is used for GET-only reads of
master branch protection and repository Actions variables. The variables endpoint
uses its documented maximum page size of 30 with pagination. The job's ephemeral
`GITHUB_TOKEN` supplies the separate `Actions: read` permission needed to inspect
environment rules. The stored token cannot write menu data, merge PRs, or deploy,
and is referenced only by the master-only publisher, never by candidate workflows.
It is not configured today, so the live authenticated preflight has not been run and
Instagram publication remains blocked while official menu synchronization
continues. See GitHub's [branch protection API](https://docs.github.com/en/rest/branches/branch-protection)
and [repository variables API](https://docs.github.com/en/rest/actions/variables).
Once this workflow is on `master` and the token is installed, manual dispatch with
`read_only_preflight=true` runs only those GET requests, skips candidate processing
and release jobs, and prints only endpoint success and the number of variables read.
The token and variable values are not printed or uploaded.

## Real read-only source check and current blockers

On 2026-12-03 the local Windows scanner fetched 12 public posts, reported profile
access successful and discovery complete, and persisted a local scan state/report.
A separate live preview re-fetched the PR #27/#28 submissions and found 63 candidate
rows: 10 eligible for a review preview, 53 quarantined, one campaign preview, and no
batch-limit overflow. The preview includes the ten PR #27 winter products and their
explicit source, price, date, branch, and availability evidence. The data remains
under ignored `.cache/phase3`; tracked `menu.json` and `data/promotions.json` were not
changed.

GitHub will not dispatch a workflow that exists only on the experimental branch;
`workflow_dispatch` requires the workflow file on the default branch. A separate
minimal workflow PR is therefore used for a `pull_request` read-only probe. That
workflow checks out the trusted `master` scanner and has only `contents: read`; it
does not need to merge the full publisher implementation. Until its hosted run
completes, the proven alternative is the local Windows scanner in read-only mode,
writing only local state, candidate, and report files. Candidate submission uses
the review-only bridge, never a production release credential.

On 2026-12-04, the installed Windows task was run once with its temporary dry-run
option. It exposed 12 profile links, completed discovery, and wrote a fresh report
and checkpoint without submitting a candidate PR. The exact-head GitHub read-only
source-check workflow also completed, but its report said the Instagram profile was
unavailable and that the checkpoint was not advanced. A green workflow therefore
does not imply that hosted Instagram discovery succeeded; the local Windows path
remains the reliable source in this environment.

Repository settings were read directly from GitHub on 2026-12-04:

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

## Targeted release modes and scan cadence

- **Supervised** remains the default for manual and scheduled publication. It uses
  the existing `instagram-autopublish` environment and waits for its required
  reviewer before the release job can start.
- **Unattended** is a separate, opt-in mode with its own policy version and a
  separate `instagram-autopublish-unattended` environment. It only permits one to
  three evidence-backed additions to one already verified, all-Hong-Kong campaign.
  Existing promotion fields, item IDs, prices, saved-order IDs, and evidence cannot
  change. New campaigns, withdrawals, restricted branches, conflicting prices,
  ambiguous currency, OCR-derived prices, merchandise, and conditional add-ons are
  rejected. Partial discovery can contribute directly verified additions, but never
  proves an item was withdrawn.
- Unattended eligibility requires current public post evidence, a high-confidence
  `sushiro.hk` author record, a clear item-specific start date, all-HK availability,
  explicit HKD evidence or the separately recorded official-account `$` inference,
  and stable source provenance. Future start dates remain in promotions and enter
  `menu.json` only on their start date. Until-sold-out items remain active until
  independently withdrawn or expired; source outages do not remove them.
- `productionEnabled=false`, `killSwitch=true`, `unattended.enabled=false`, and the
  unattended approved policy version is unset. These are independent gates and must
  remain closed until a separate release review approves the policy.
- Candidate PR events run the read-only staging verifier with trusted base code and
  data-only candidate input. A daily stable-order recovery queue remains in place;
  event runs for the same PR replace obsolete in-flight previews. Neither path
  publishes or merges candidate changes.
- The local Windows task uses eight daily triggers spaced three hours apart from
  its configured local start time. Task Scheduler ignores overlapping instances;
  previously verified post pages are re-fetched no more often than every 12 hours,
  while profile discovery and newly exposed links are checked each run.
- Pages artifacts now include both workflow run ID and attempt number for the
  upload, deploy selection, and persisted result receipt. The Dec 4 master deployment
  completed successfully; served `index.html`, `menu.json`, and `data/promotions.json`
  matched master byte-for-byte. The served catalog contained 88 unique products and
  one winter campaign with ten unique items.

### Final gate, rollback, and withdrawal policy

The release preflight and the last pre-merge check resolve the same selected mode
to the same protected environment. Both fetch the current repository Actions
variables and run the same policy and environment checks. The final check happens
immediately before `gh pr merge`; if the production kill switch, enable flag, or
approved policy version changed during the run, the merge stops. A change racing
after that final read cannot be made atomic with GitHub's PR merge operation. Keep
the final variable read in the same step immediately before merge, and keep
unattended publication disabled until administrators accept that boundary or
provide an external atomic release gate. Master protection is also still required.

Rollback and item withdrawals are supervised operations. The rollback command
rejects unattended mode, while the unattended policy rejects item removals and
withdrawal evidence. A withdrawal can proceed only through the supervised
environment and its required reviewer approval.

### New campaign policy proposal (not enabled)

The initial unattended pilot remains limited to adding at most three products to
one existing, independently verified all-Hong-Kong campaign. It cannot publish a
new seasonal campaign. A future new-campaign policy should have its own disabled
feature flag and separately approved policy version. Before any new campaign is
eligible, trusted code must verify the official account and canonical post IDs,
fresh source evidence, explicit campaign dates and Hong Kong availability, and
traceable per-item names and prices. It must check every item against existing
menu and promotion IDs, quarantine conflicting or ambiguous prices and OCR-only
evidence, preserve future start dates and until-sold-out conditions, and enforce a
separately approved campaign-size limit. The new-campaign policy needs its own
staging fixtures and independent review; it is not part of this pilot.

### Event-driven release proposal (not enabled)

Candidate PR events should continue to run only the trusted, read-only verifier:
check out code from the trusted base, read candidate JSON at an immutable head SHA,
and use no production credential. A separate trusted `workflow_run` release may
react to a successful verifier run only after checking its workflow identity,
default-branch revision, PR number, candidate head SHA, base SHA, and report digest.
That release must re-fetch public evidence, apply the same release-mode environment
and policy gates, and never check out or execute candidate-branch code. The existing
scheduled queue remains recovery for missed events and must use the same checks.
This trigger is a proposal only; the publisher remains schedule/manual driven.

### Administrator setup checklist (not applied)

1. Protect `master`, require it to be up to date, disable administrator bypass,
   and require both `validate` and `validate-local-scanner-windows` checks.
2. Keep `instagram-autopublish` restricted to `master`, disallow admin bypass, and
   configure the designated required reviewer(s) for supervised releases.
3. If unattended mode is approved later, create the separate
   `instagram-autopublish-unattended` environment restricted to `master`, with admin
   bypass disabled and no reviewer or wait timer. Do not reuse the supervised
   environment or remove its reviewer rule.
4. Configure the least-privilege repository token `SUSHIRO_RELEASE_CONTROLS_TOKEN`
   with only `Administration: read` and `Variables: read`. Do not put it in scanner
   or candidate workflows.
5. Leave `SUSHIRO_INSTAGRAM_AUTOPUBLISH_ENABLED` unset/false,
   `SUSHIRO_INSTAGRAM_AUTOPUBLISH_KILL_SWITCH=true`,
   `SUSHIRO_INSTAGRAM_UNATTENDED_ENABLED` unset/false,
   and both approved policy-version variables unset until separate approval.
6. To activate supervised publication, independently approve the current base policy,
   set only its matching approved version, and confirm the reviewer environment and
   branch controls through a dry run. Each scheduled release will still require a
   reviewer.
7. Unattended mode requires an additional independent policy review and matching
   unattended version approval. Only then may an administrator explicitly enable
   both production flags and choose unattended mode. It is not enabled by this PR.

The official menu updater remains enabled at its existing daily 06:00 HKT schedule;
these scanner and release-mode changes do not alter that workflow.

### Safe administrator rollout order (not performed)

1. Keep Instagram publication flags disabled and leave the current official menu
   updater on its existing schedule. Do not require the Windows check yet.
2. First land an independently approved compatibility-only updater/validation
   change. Current `master` still auto-merges its official menu PR, and its
   validation workflow has no Windows job. Requiring that check now would block
   official menu updates. The experimental branch contains the exact-head
   Ubuntu/Windows wait path, but it has not been merged; extract that compatibility
   change separately if PR #13 remains unmerged.
3. After compatible workflows reach `master`, dispatch validation for the exact
   current master revision and confirm both `validate` and
   `validate-local-scanner-windows` pass. Confirm the official updater waits for
   those same check names on its pinned menu-PR head before merging.
4. Then protect `master`: require up-to-date branches, both checks and pull-request
   review, and disable administrator bypass. Keep the official updater's schedule
   and Pages dispatch unchanged.
5. Add `SUSHIRO_RELEASE_CONTROLS_TOKEN` only after branch protection is active, then
   run a read-only preflight and confirm the protected-branch and variables GETs
   succeed. Do not expose this credential to pull-request or scanner workflows.
6. Keep every Instagram enable flag off, the kill switch on and approved policy
   versions unset. Any supervised or unattended activation requires separate
   approval; this setup does not activate either mode.

## Checks

Run the Python policy, queue, lifecycle, rollback and Pages readback tests with:

```powershell
python -m unittest discover -s scripts -p 'test_instagram_autopublish.py'
python -m unittest discover -s scripts -p 'test_instagram_release.py'
```

The full repository validation and current GitHub CI results are reported with the
Phase 3 review PR description.
