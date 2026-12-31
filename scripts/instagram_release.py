"""Trusted rendering and staging utilities for the Instagram release workflow."""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import html
import json
import os
import re
import subprocess
import time as time_module
from datetime import date, datetime, time
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse
from urllib.request import urlopen

import detect_instagram_menu as detector
import instagram_autopublish as policy
import update_menu

ROOT = Path(__file__).resolve().parents[1]
PR27 = ROOT / "scripts/fixtures/instagram-pr27-campaign.json"
ARTIFACTS = ("data/promotions.json", "menu.json", "index.html", "data/instagram_release_audit.json")
PAGES_MANIFEST = "sushiro-deployment.json"
PAGES_ASSETS = ("menu.json", "data/promotions.json", "index.html")
REQUIRED_RELEASE_CHECKS = {"menu-validation/ubuntu", "menu-validation/windows"}


def fixture_document() -> tuple[dict, dict[str, str]]:
    """Rebuild metadata from exact archived caption rows (no network in CI)."""
    fixture = policy.read_json(PR27)
    posts, pages = [], {}
    for row in fixture["posts"]:
        url = row["url"]
        caption = " ".join(f"🍣{p['name']}｜{p['priceText']}" for p in row["priceRows"]) + " " + row["footer"]
        metadata = {"og:description": caption, "og:url": url, "author": "sushiro.hk",
                    "article:published_time": row["publishedAt"]}
        pages[url] = "".join(
            f'<meta property="{field}" content="{html.escape(value, quote=True)}">' for field, value in metadata.items()
        )
        post = detector.make_candidate(url, metadata, today=date(2026, 12, 3))
        post["observedAt"] = row["observedAt"]
        posts.append(post)
    return {"schemaVersion": 1, "account": "sushiro.hk", "requiresReview": True,
            "postDiscoveryStatus": "found", "profileFetchStatus": "success", "sourceStatus": "posts_found",
            "discoveryCoverage": "public-html-best-effort-not-exhaustive", "discoveryComplete": True, "posts": posts}, pages


def render_menu(previous: dict, promotions: dict, today: date) -> dict:
    """Regenerate structured promotions, preserving the existing official menu snapshot."""
    update_menu.validate_promotion_data(promotions)
    result = copy.deepcopy(previous)
    categories = result["categories"]
    for label in update_menu.managed_promotion_categories(promotions, today):
        categories.pop(label, None)
    categories.update(update_menu.active_promotion_categories(promotions, today))
    result["source"] = list(dict.fromkeys([*previous["source"], *update_menu.promotion_source_urls(promotions)]))
    if categories != previous["categories"]:
        result["updatedAt"] = today.isoformat()
    update_menu.validate_menu(result)
    return result


def check_destination(
    destination: Path,
    root: Path = ROOT,
    allowed_directories: tuple[str, ...] = (".cache",),
) -> None:
    target = destination.resolve()
    checkout = root.resolve()
    if target == checkout or (checkout in target.parents and target.relative_to(checkout).parts[0] not in allowed_directories):
        raise ValueError("Release output must be outside the tracked checkout or inside .cache")


def write_bundle(destination: Path, result: dict, *, as_of: datetime, source_head: str, base_head: str) -> dict:
    check_destination(destination)
    promotions = result["nextPromotions"]
    menu = render_menu(policy.read_json(policy.MENU_PATH), promotions, as_of.date())
    policy.write_json(destination / "data/promotions.json", promotions)
    (destination / "menu.json").write_text(json.dumps(menu, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Keep all calculator code identical; only replace the fallback assignment.
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    begin = source.index("const FALLBACK_OTHER_ITEMS = ")
    end = source.index("let OTHER_ITEMS = FALLBACK_OTHER_ITEMS;", begin)
    fallback = "const FALLBACK_OTHER_ITEMS = " + update_menu.format_fallback_menu(menu["categories"]) + ";\n\n"
    (destination / "index.html").write_text(source[:begin] + fallback + source[end:], encoding="utf-8")
    audit = {"schemaVersion": 1, "baseHead": base_head, "candidateHead": source_head,
             "verifiedAt": as_of.isoformat(), "policyVersion": result["preview"]["policyVersion"],
             "completeDiscovery": result["preview"]["sourceReport"]["discoveryComplete"],
             "candidatePullRequests": result["preview"]["sourceReport"].get("candidatePullRequests", []),
             "diff": result["diff"], "rollbackBase": base_head,
             "sha256": {path: policy.file_digest(destination / path) for path in ARTIFACTS[:-1]}}
    policy.write_json(destination / ARTIFACTS[-1], audit)
    policy.write_json(destination / "verification.json", result["preview"])
    return audit


def revalidate(promotions: dict, as_of: datetime, fetcher: Callable = detector.fetch_with_retries) -> list[dict]:
    """Recheck live item evidence; absence or changes request review, never removal."""
    reports = []
    pages = {}
    today = as_of.date()
    for promotion in promotions["promotions"]:
        if not promotion.get("lifecycle"):
            continue
        for item in promotion["items"]:
            evidence = item["verificationEvidence"]
            url = evidence["sourceUrl"]
            if detector.canonical_post_url(url) != url:
                raise ValueError("Revalidation requires a canonical Instagram post URL")
            row = {"campaignId": promotion["id"], "itemId": item["id"], "sourceUrl": url,
                   "checkedAt": as_of.isoformat()}
            if update_menu.withdrawn(promotion, today) or update_menu.withdrawn(item, today):
                state = "withdrawn"
            elif promotion.get("endDate") and today.isoformat() > promotion["endDate"]:
                state = "expired"
            else:
                if url not in pages:
                    pages[url] = policy.build_live_snapshot({"url": url}, as_of=as_of, instagram_fetcher=fetcher)
                post, error = pages[url]
                fresh = policy._live_item_by_name(post, item["name"]) if post else None
                if error:
                    state = "source-unavailable-retained"
                elif not fresh or (post.get("authorEvidence") or {}).get("account") != "sushiro.hk" or (
                    policy.json_digest(detector.caption_body(post["caption"])) != evidence.get("captionSha256")
                ):
                    state = "evidence-changed-review-required"
                else:
                    state = "evidence-unchanged-stock-not-proven"
            reports.append({**row, "status": state})
    return reports


def verify_bundle(bundle: Path) -> str:
    audit = policy.read_json(bundle / ARTIFACTS[-1])
    if set(audit["sha256"]) != set(ARTIFACTS[:-1]):
        raise ValueError("Missing release hashes")
    if any(policy.file_digest(bundle / path) != digest for path, digest in audit["sha256"].items()):
        raise ValueError("Generated release files changed after validation")
    update_menu.validate_menu(policy.read_json(bundle / "menu.json"))
    update_menu.validate_promotion_data(policy.read_json(bundle / "data/promotions.json"))
    return policy.file_digest(bundle / ARTIFACTS[-1])


def activate_staging(bundle: Path, pointer: Path, *, expected: str, health_probe: Callable[[Path], bool]) -> None:
    """Promote an immutable staging bundle only after its deployment probe passes."""
    if verify_bundle(bundle) != expected or not health_probe(bundle):
        raise RuntimeError("Staging release rejected; previous deployment retained")
    pending = pointer.with_suffix(".tmp")
    pending.write_text(json.dumps({"bundle": str(bundle.resolve()), "auditSha256": expected}), encoding="utf-8")
    os.replace(pending, pointer)


def verified_ci_run(runs: dict, head: str, pr: int | None = None, branch: str | None = None) -> int | None:
    """Select only successful Validate app CI tied to the exact head and target."""
    for run in runs["workflow_runs"]:
        pr_run = (
            run.get("event") == "pull_request"
            and isinstance(pr, int)
            and any(pull.get("number") == pr for pull in run.get("pull_requests", []))
        )
        dispatch_run = (
            run.get("event") == "workflow_dispatch"
            and isinstance(branch, str)
            and run.get("head_branch") == branch
        )
        if run.get("head_sha") == head and run.get("conclusion") == "success" and (pr_run or dispatch_run):
            return run["id"]
    return None


def validation_dispatch_title(pr: int, head: str, request_id: str) -> str:
    if pr < 1 or not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", request_id):
        raise ValueError("Invalid shared validation PR, head SHA, or request ID")
    return f"Menu PR #{pr} @ {head} ({request_id})"


def shared_validation_run(
    runs: dict | list,
    *,
    pr: int,
    head: str,
    request_id: str,
    master_head: str,
) -> dict | None:
    """Select the trusted master dispatcher for this exact candidate PR head."""
    expected_title = validation_dispatch_title(pr, head, request_id)
    pages = runs.get("workflow_runs", []) if isinstance(runs, dict) else runs
    rows = [row for page in pages for row in (page if isinstance(page, list) else [page])]
    matches = [row for row in rows if isinstance(row, dict)
               and row.get("event") == "workflow_dispatch"
               and row.get("head_branch") == "master"
               and row.get("head_sha") == master_head
               and row.get("display_title") == expected_title
               and isinstance(row.get("id"), int)]
    return max(matches, key=lambda row: (str(row.get("created_at", "")), row["id"])) if matches else None


def verify_shared_validation_statuses(status_document: dict, head: str, run_url: str) -> None:
    """Require both distinct commit-status contexts on the exact candidate SHA."""
    if status_document.get("sha") != head:
        raise RuntimeError("Commit status response is for a different candidate SHA")
    latest: dict[str, dict] = {}
    for status in status_document.get("statuses", []):
        context = status.get("context")
        if not isinstance(context, str):
            continue
        previous = latest.get(context)
        if previous is None or int(status.get("id", 0)) > int(previous.get("id", 0)):
            latest[context] = status
    for context in sorted(REQUIRED_RELEASE_CHECKS):
        status = latest.get(context)
        if not status or status.get("state") != "success":
            raise RuntimeError(f"Shared exact-head status is not successful: {context}")
        if status.get("target_url") != run_url:
            raise RuntimeError(f"Shared status points to a different validation run: {context}")


def require_expected_head(expected: str, actual: str) -> None:
    """Fail closed when a concurrent update moved the base revision."""
    if not re.fullmatch(r"[0-9a-f]{40}", expected) or actual != expected:
        raise RuntimeError(f"master moved from the verified revision: expected {expected}, found {actual}")


def branch_protection_findings(branch_protection: dict | None) -> list[str]:
    findings: list[str] = []
    if not isinstance(branch_protection, dict):
        findings.append("master_branch_protection_unavailable")
    else:
        required = branch_protection.get("required_status_checks") or {}
        contexts = set(required.get("contexts", [])) | {
            check.get("context") for check in required.get("checks", []) if isinstance(check, dict)
        }
        if required.get("strict") is not True:
            findings.append("master_requires_up_to_date_checks")
        for context in sorted(REQUIRED_RELEASE_CHECKS - contexts):
            findings.append(f"required_check_missing:{context}")
        if not (branch_protection.get("enforce_admins") or {}).get("enabled"):
            findings.append("master_admin_bypass_not_disabled")
    return findings


def release_control_findings(
    branch_protection: dict | None,
    environment: dict | None,
    deployment_branch_policies: list[dict] | None,
    *,
    mode: str = "supervised",
) -> list[str]:
    """Require actual GitHub protections before any production mutation."""
    findings = branch_protection_findings(branch_protection)
    if mode not in {"supervised", "unattended"}:
        findings.append("instagram_release_mode_invalid")
    if not isinstance(environment, dict):
        findings.append("instagram_release_environment_missing")
    else:
        if environment.get("can_admins_bypass") is not False:
            findings.append("instagram_release_environment_admin_bypass_enabled")
        rules = environment.get("protection_rules")
        reviewers = [
            reviewer
            for rule in (rules if isinstance(rules, list) else [])
            if isinstance(rule, dict) and rule.get("type") == "required_reviewers"
            for reviewer in rule.get("reviewers", [])
        ]
        if mode == "supervised" and not reviewers:
            findings.append("instagram_release_environment_requires_reviewer")
        if mode == "unattended" and reviewers:
            findings.append("instagram_unattended_environment_has_reviewers")
        if mode == "unattended" and environment.get("wait_timer", 0):
            findings.append("instagram_unattended_environment_has_wait_timer")
        branch_policy = environment.get("deployment_branch_policy") or {}
        if branch_policy.get("protected_branches") is not True and branch_policy.get("custom_branch_policies") is not True:
            findings.append("instagram_release_environment_branch_restriction_missing")
        if isinstance(deployment_branch_policies, dict):
            policies = deployment_branch_policies.get("branch_policies", [])
        else:
            policies = deployment_branch_policies or []
        if policies and {entry.get("name") for entry in policies if isinstance(entry, dict)} != {"master"}:
            findings.append("instagram_release_environment_not_master_only")
        elif branch_policy.get("custom_branch_policies") is True and not policies:
            findings.append("instagram_release_environment_branch_policy_unreadable")
    return findings


def write_deployment_manifest(root: Path, revision: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Pages deployment requires a full revision SHA")
    assets = {path: policy.file_digest(root / path) for path in PAGES_ASSETS}
    manifest = {"schemaVersion": 1, "revision": revision, "sha256": assets}
    policy.write_json(root / PAGES_MANIFEST, manifest)
    return manifest


def verify_pages_deployment(
    base_url: str,
    expected_revision: str,
    root: Path,
    *,
    fetcher: Callable = urlopen,
) -> dict:
    """Read back the deployed revision and exact menu/application bytes."""
    parsed = urlparse(base_url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError("Pages URL must be an absolute HTTP(S) URL")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("HTTP deployment verification is limited to loopback staging")
    base = base_url.rstrip("/") + "/"

    def get(path: str) -> bytes:
        response = fetcher(urljoin(base, path.lstrip("/")), timeout=20)
        return response.read()

    manifest = json.loads(get(PAGES_MANIFEST).decode("utf-8"))
    if manifest.get("schemaVersion") != 1 or manifest.get("revision") != expected_revision:
        raise RuntimeError("Served Pages revision does not match the expected commit")
    expected_assets = {path: policy.file_digest(root / path) for path in PAGES_ASSETS}
    if manifest.get("sha256") != expected_assets:
        raise RuntimeError("Local deployment artifact does not match its revision manifest")
    served = {}
    for path in PAGES_ASSETS:
        content = get(path)
        digest = hashlib.sha256(content).hexdigest()
        if digest != expected_assets[path]:
            raise RuntimeError(f"Served Pages asset differs from the requested revision: {path}")
        served[path] = digest
        if path == "menu.json":
            update_menu.validate_menu(json.loads(content.decode("utf-8")))
        elif path == "data/promotions.json":
            update_menu.validate_promotion_data(json.loads(content.decode("utf-8")))
    return {"revision": manifest["revision"], "sha256": served, "verifiedUrl": base}


def pages_run_name(revision: str, request_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", request_id):
        raise ValueError("Pages dispatch requires an exact revision and safe request ID")
    return f"Sushiro Pages {revision} {request_id}"


def pages_result_artifact_name(run_id: int, run_attempt: int) -> str:
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        raise ValueError("Pages workflow run ID must be a positive integer")
    if isinstance(run_attempt, bool) or not isinstance(run_attempt, int) or run_attempt <= 0:
        raise ValueError("Pages workflow run attempt must be a positive integer")
    return f"pages-deployment-{run_id}-{run_attempt}"


def select_pages_deployment_run(runs: dict | list, revision: str, request_id: str) -> dict | None:
    """Select only the workflow_dispatch run created for this exact merged revision."""
    expected_name = pages_run_name(revision, request_id)
    rows = []
    for page in runs if isinstance(runs, list) else [runs]:
        # gh api --paginate --slurp yields a list of {"workflow_runs": [...]} pages.
        if isinstance(page, dict) and "workflow_runs" in page:
            page = page["workflow_runs"]
        rows.extend(page if isinstance(page, list) else [page])
    matches = [row for row in rows if isinstance(row, dict)
               and row.get("event") == "workflow_dispatch"
               and row.get("head_branch") == "master"
               and row.get("head_sha") == revision
               and row.get("display_title") == expected_name
               and isinstance(row.get("id"), int)]
    return max(matches, key=lambda row: (str(row.get("created_at", "")), row["id"])) if matches else None


def verify_deployment_result(result: dict, revision: str, request_id: str) -> dict:
    """Validate a persisted receipt from the separately dispatched Pages workflow."""
    if result.get("schemaVersion") != 1 or result.get("requestId") != request_id:
        raise RuntimeError("Pages deployment receipt does not match the request")
    if result.get("expectedRevision") != revision:
        raise RuntimeError("Pages deployment receipt has a different expected revision")
    if result.get("status") != "verified":
        raise RuntimeError(f"Pages deployment did not verify: {result.get('status', 'missing status')}")
    readback = result.get("readback")
    if not isinstance(readback, dict) or readback.get("revision") != revision:
        raise RuntimeError("Pages readback is missing the requested revision")
    hashes = readback.get("sha256")
    if not isinstance(hashes, dict) or set(hashes) != set(PAGES_ASSETS):
        raise RuntimeError("Pages readback does not cover all expected assets")
    if any(not re.fullmatch(r"[0-9a-f]{64}", str(value)) for value in hashes.values()):
        raise RuntimeError("Pages readback contains an invalid asset hash")
    if urlparse(str(readback.get("verifiedUrl", ""))).scheme != "https":
        raise RuntimeError("Pages readback URL is not HTTPS")
    if (result.get("deploymentOutcome") != "success"
            or result.get("deploymentConclusion") != "success"
            or result.get("verificationOutcome") != "success"
            or result.get("masterFreshnessOutcome") != "success"):
        raise RuntimeError("Pages workflow did not complete successfully")
    return result


def deployment_result_document(
    revision: str,
    request_id: str,
    deployment_outcome: str,
    verify_outcome: str,
    readback: dict | None,
    error: str | None = None,
    master_outcome: str = "success",
) -> dict:
    verified = (deployment_outcome == "success" and verify_outcome == "success"
                and master_outcome == "success" and isinstance(readback, dict))
    result = {
        "schemaVersion": 1,
        "requestId": request_id,
        "expectedRevision": revision,
        "status": "verified" if verified else "failed",
        "deploymentOutcome": deployment_outcome,
        "deploymentConclusion": "success" if verified else "failure",
        "verificationOutcome": verify_outcome,
        "masterFreshnessOutcome": master_outcome,
        "readback": readback if verified else None,
    }
    if not verified:
        result["error"] = (error or f"deployment={deployment_outcome}; readback={verify_outcome}")[:2000]
    return result


def wait_for_pages_deployment(
    repository: str,
    revision: str,
    request_id: str,
    output: Path,
    *,
    attempts: int = 90,
    interval_seconds: int = 10,
    runner: Callable = subprocess.run,
    sleeper: Callable = time_module.sleep,
) -> dict:
    """Wait outside the publish lock for the exact Pages run and verify its artifact."""
    check_destination(output, allowed_directories=(".cache", "pages-wait"))
    output.mkdir(parents=True, exist_ok=True)
    name = pages_run_name(revision, request_id)

    def command(args: list[str]):
        return runner(args, cwd=ROOT, capture_output=True, text=True, check=True)

    try:
        run = None
        details = None
        for attempt in range(attempts):
            payload = command([
                "gh", "api", "--paginate", "--slurp",
                f"repos/{repository}/actions/workflows/deploy.yml/runs?event=workflow_dispatch&branch=master&per_page=100",
            ]).stdout
            run = select_pages_deployment_run(json.loads(payload), revision, request_id)
            if run:
                details = json.loads(command(["gh", "api", f"repos/{repository}/actions/runs/{run['id']}"]).stdout)
                if details.get("status") == "completed":
                    break
            if attempt + 1 < attempts:
                sleeper(interval_seconds)
        if not run or not details or details.get("status") != "completed":
            raise TimeoutError("Timed out waiting for the exact Pages workflow_dispatch run")

        artifact_dir = output / "deployment-artifact"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        artifact_name = pages_result_artifact_name(run["id"], details.get("run_attempt"))
        command(["gh", "run", "download", str(run["id"]), "--repo", repository,
                 "--name", artifact_name, "--dir", str(artifact_dir)])
        receipt_path = artifact_dir / "deployment-result.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        try:
            verify_deployment_result(receipt, revision, request_id)
            if details.get("conclusion") != "success":
                raise RuntimeError(f"Pages workflow conclusion was {details.get('conclusion')}")
            final = {
                "schemaVersion": 1, "status": "verified", "requestId": request_id,
                "expectedRevision": revision, "workflowRunId": run["id"],
                "workflowUrl": run.get("html_url"), "deploymentResult": receipt,
            }
        except (RuntimeError, ValueError) as exc:
            final = {
                "schemaVersion": 1, "status": "failed", "requestId": request_id,
                "expectedRevision": revision, "workflowRunId": run["id"],
                "workflowUrl": run.get("html_url"), "error": str(exc),
                "deploymentResult": receipt,
            }
            policy.write_json(output / "pages-verification.json", final)
            raise RuntimeError(str(exc)) from exc
        policy.write_json(output / "pages-verification.json", final)
        return final
    except Exception as exc:
        if not (output / "pages-verification.json").exists():
            policy.write_json(output / "pages-verification.json", {
                "schemaVersion": 1, "status": "failed", "requestId": request_id,
                "expectedRevision": revision, "error": str(exc)[:2000],
            })
        raise


def ephemeral_git_push_environment(token: str, base: dict[str, str] | None = None) -> dict[str, str]:
    """Return one-command git authentication without writing credentials to checkout config."""
    if not token.strip():
        raise ValueError("A job-scoped GitHub token is required to push the generated branch")
    result = dict(os.environ if base is None else base)
    for key in tuple(result):
        if key == "GH_TOKEN" or key == "GIT_CONFIG_COUNT" or key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
            result.pop(key, None)
    authorization = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    result.update({
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {authorization}",
    })
    return result


def create_release_proposal(
    bundle: Path,
    branch: str,
    token: str,
    *,
    root: Path = ROOT,
    runner: Callable = subprocess.run,
    base_environment: dict[str, str] | None = None,
) -> dict:
    """Create the generated-data PR using a narrowly scoped ephemeral token."""
    if not re.fullmatch(r"automation/instagram-release-[A-Za-z0-9._-]{1,100}", branch):
        raise ValueError("Generated Instagram proposal branch name is invalid")
    check_destination(bundle, root)
    verify_bundle(bundle)
    root.mkdir(parents=True, exist_ok=True)
    for path in ARTIFACTS:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((bundle / path).read_bytes())

    base_env = dict(os.environ if base_environment is None else base_environment)
    local_git_env = {key: value for key, value in base_env.items()
                     if key != "GH_TOKEN" and key != "GIT_CONFIG_COUNT"
                     and not key.startswith("GIT_CONFIG_KEY_") and not key.startswith("GIT_CONFIG_VALUE_")}
    gh_env = {**local_git_env, "GH_TOKEN": token}

    def run(args: list[str], env: dict[str, str]):
        return runner(args, cwd=root, env=env, capture_output=True, text=True, check=True)

    run(["git", "diff", "--check"], local_git_env)
    run(["git", "add", "--", *ARTIFACTS], local_git_env)
    run(["git", "switch", "-c", branch], local_git_env)
    run(["git", "-c", "user.name=Sushiro release", "-c", "user.email=sushiro-release@users.noreply.github.com",
         "commit", "-m", "chore: apply audited Instagram menu release"], local_git_env)
    head = run(["git", "rev-parse", "HEAD"], local_git_env).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise RuntimeError("Generated Instagram proposal did not produce a full commit revision")
    run(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], ephemeral_git_push_environment(token, base_env))
    run(["gh", "pr", "create", "--base", "master", "--head", branch,
         "--title", "chore: apply audited Instagram menu release",
         "--body", "Generated from public evidence re-fetched by trusted code; existing IDs and prices are preserved."], gh_env)
    details = json.loads(run(["gh", "pr", "view", branch, "--json", "number,url,headRefOid"], gh_env).stdout)
    if details.get("headRefOid") != head or not isinstance(details.get("number"), int):
        raise RuntimeError("Generated Instagram proposal PR does not point to the pushed commit")
    return {"number": details["number"], "url": details.get("url"), "headSha": head, "branch": branch}


def prepare_rollback(destination: Path, base_head: str, *, current_bundle: Path = ROOT) -> None:
    """Restore only the last release, refusing to overwrite newer official edits."""
    check_destination(destination)
    current = policy.read_json(current_bundle / ARTIFACTS[-1])
    if current.get("operation") == "rollback":
        raise ValueError("The last Instagram release is already rolled back")
    verify_bundle(current_bundle)
    rollback_base = current["rollbackBase"]
    if not re.fullmatch(r"[0-9a-f]{40}", rollback_base):
        raise ValueError("Missing prior trusted revision")
    subprocess.run(["git", "merge-base", "--is-ancestor", rollback_base, base_head], cwd=ROOT, check=True)
    for path in ARTIFACTS[:-1]:
        old = subprocess.check_output(["git", "show", f"{rollback_base}:{path}"], cwd=ROOT)
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old)
    policy.write_json(destination / ARTIFACTS[-1], {
        "schemaVersion": 1, "operation": "rollback", "baseHead": base_head,
        "restoredFrom": rollback_base, "revertedRelease": current,
        "sha256": {path: policy.file_digest(destination / path) for path in ARTIFACTS[:-1]},
    })
    verify_bundle(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fixture", "live-preview", "release", "revalidate", "rollback",
                                         "check-controls", "write-pages-manifest", "verify-pages",
                                         "wait-pages", "record-pages-result", "propose"))
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--candidate-head", default="")
    parser.add_argument("--base-head", default="")
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--branch-protection", type=Path)
    parser.add_argument("--environment-json", type=Path)
    parser.add_argument("--branch-policies", type=Path)
    parser.add_argument("--repo-vars-json", type=Path)
    parser.add_argument("--release-mode", choices=("supervised", "unattended"), default="supervised")
    parser.add_argument("--branch-only", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--policy", type=Path, default=policy.POLICY_PATH)
    parser.add_argument("--url")
    parser.add_argument("--revision")
    parser.add_argument("--request-id")
    parser.add_argument("--repository")
    parser.add_argument("--deployment-outcome")
    parser.add_argument("--verify-outcome")
    parser.add_argument("--master-outcome")
    parser.add_argument("--readback", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--branch")
    args = parser.parse_args()
    if args.mode == "wait-pages":
        if not args.repository or not args.revision or not args.request_id or args.output is None:
            parser.error("wait-pages requires --repository, --revision, --request-id, and --output")
        print(json.dumps(wait_for_pages_deployment(args.repository, args.revision, args.request_id, args.output)))
        return
    if args.mode == "record-pages-result":
        if (not args.revision or not args.request_id or not args.deployment_outcome
                or not args.verify_outcome or not args.master_outcome or args.output is None):
            parser.error("record-pages-result requires revision, request, outcomes, and output")
        readback = json.loads(args.readback.read_text(encoding="utf-8")) if args.readback and args.readback.exists() else None
        result = deployment_result_document(args.revision, args.request_id, args.deployment_outcome,
                                           args.verify_outcome, readback,
                                           master_outcome=args.master_outcome)
        policy.write_json(args.output, result)
        print(json.dumps(result))
        if result["status"] != "verified":
            raise SystemExit(1)
        return
    if args.mode == "propose":
        if args.bundle is None or not args.branch:
            parser.error("propose requires --bundle and --branch")
        token = os.environ.get("GH_TOKEN", "")
        print(json.dumps(create_release_proposal(args.bundle, args.branch, token, root=args.root)))
        return
    if args.mode == "check-controls":
        def read_control(path: Path | None):
            return json.loads(path.read_text(encoding="utf-8")) if path else None

        branch = read_control(args.branch_protection)
        environment = read_control(args.environment_json)
        policies = read_control(args.branch_policies)
        if args.branch_only:
            findings = branch_protection_findings(branch)
        else:
            findings = release_control_findings(branch, environment, policies, mode=args.release_mode)
            repo_vars = read_control(args.repo_vars_json)
            if not isinstance(repo_vars, dict):
                findings.append("instagram_release_variables_unavailable")
            else:
                findings.extend(policy.production_gate_reasons(
                    policy.read_json(args.policy), repo_vars, mode=args.release_mode
                ))
        print(json.dumps({"ready": not findings, "findings": findings}))
        if findings:
            raise SystemExit(2)
        return
    if args.mode == "write-pages-manifest":
        if not args.revision:
            parser.error("write-pages-manifest requires --revision")
        print(json.dumps(write_deployment_manifest(args.root, args.revision)))
        return
    if args.mode == "verify-pages":
        if not args.revision or not args.url:
            parser.error("verify-pages requires --url and --revision")
        print(json.dumps(verify_pages_deployment(args.url, args.revision, args.root)))
        return
    if args.output is None:
        parser.error(f"{args.mode} requires --output")
    check_destination(args.output)
    config = policy.read_json(args.policy)
    current = policy.read_json(policy.PROMOTIONS_PATH)
    now = datetime.now(detector.HONG_KONG_TZ)
    if args.mode in {"release", "rollback"}:
        if args.as_of or not re.fullmatch(r"[0-9a-f]{40}", args.base_head) or (
            args.mode == "release" and (not args.input or not re.fullmatch(r"[0-9a-f]{40}", args.candidate_head))
        ):
            raise ValueError("Release requires live evidence and pinned candidate/base revisions")
        release_mode = os.environ.get("SUSHIRO_INSTAGRAM_RELEASE_MODE", "supervised")
        if args.mode == "rollback" and release_mode != "supervised":
            raise PermissionError("rollback_requires_supervised_approval")
        if reasons := policy.production_gate_reasons(config, mode=release_mode):
            raise PermissionError(", ".join(reasons))
    if args.mode == "rollback":
        prepare_rollback(args.output, args.base_head)
        return
    if args.mode == "revalidate":
        policy.write_json(args.output / "revalidation.json", {"items": revalidate(current, now)})
        return
    if args.mode == "fixture":
        candidates, pages = fixture_document()
        fetcher = pages.__getitem__
        now = datetime(2026, 12, 3, 9, tzinfo=detector.HONG_KONG_TZ)
        args.candidate_head = policy.read_json(PR27)["head"]
    else:
        candidates = policy.read_json(args.input)
        fetcher = detector.fetch_with_retries
        if args.as_of:
            now = datetime.combine(args.as_of, time.min, tzinfo=detector.HONG_KONG_TZ)
    result = policy.evaluate_candidates(candidates, current, policy.read_json(policy.MENU_PATH), config,
                                        as_of=now, instagram_fetcher=fetcher)
    if args.mode == "release" and release_mode == "unattended":
        unattended = config.get("unattended", {})
        maximum = int(unattended.get("maximumItemsPerRun", 0))
        result = policy.limit_unattended_additions(result, current, maximum_items=maximum)
        reasons = policy.unattended_addition_reasons(
            result, current, maximum_items=maximum, allow_new=unattended.get("allowNewPromotions") is True,
        )
        if reasons:
            raise PermissionError(", ".join(reasons))
    write_bundle(args.output, result, as_of=now, source_head=args.candidate_head, base_head=args.base_head)
    verify_bundle(args.output)
    print(json.dumps(result["preview"]["summary"]))


if __name__ == "__main__":
    main()
