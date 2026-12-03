"""Trusted rendering and staging utilities for the Instagram release workflow."""
from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import os
import re
import subprocess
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
REQUIRED_RELEASE_CHECKS = {"validate", "validate-local-scanner-windows"}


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


def check_destination(destination: Path) -> None:
    target = destination.resolve()
    if target == ROOT or (ROOT in target.parents and target.relative_to(ROOT).parts[0] != ".cache"):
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
) -> list[str]:
    """Require actual GitHub protections before any production mutation."""
    findings = branch_protection_findings(branch_protection)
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
        if not reviewers:
            findings.append("instagram_release_environment_requires_reviewer")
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
                                         "check-controls", "write-pages-manifest", "verify-pages"))
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--candidate-head", default="")
    parser.add_argument("--base-head", default="")
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--branch-protection", type=Path)
    parser.add_argument("--environment-json", type=Path)
    parser.add_argument("--branch-policies", type=Path)
    parser.add_argument("--branch-only", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--url")
    parser.add_argument("--revision")
    args = parser.parse_args()
    if args.mode == "check-controls":
        def read_control(path: Path | None):
            return json.loads(path.read_text(encoding="utf-8")) if path else None

        branch = read_control(args.branch_protection)
        environment = read_control(args.environment_json)
        policies = read_control(args.branch_policies)
        findings = branch_protection_findings(branch) if args.branch_only else release_control_findings(
            branch, environment, policies
        )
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
    config = policy.read_json(policy.POLICY_PATH)
    current = policy.read_json(policy.PROMOTIONS_PATH)
    now = datetime.now(detector.HONG_KONG_TZ)
    if args.mode in {"release", "rollback"}:
        if args.as_of or not re.fullmatch(r"[0-9a-f]{40}", args.base_head) or (
            args.mode == "release" and (not args.input or not re.fullmatch(r"[0-9a-f]{40}", args.candidate_head))
        ):
            raise ValueError("Release requires live evidence and pinned candidate/base revisions")
        if reasons := policy.production_gate_reasons(config):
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
    write_bundle(args.output, result, as_of=now, source_head=args.candidate_head, base_head=args.base_head)
    verify_bundle(args.output)
    print(json.dumps(result["preview"]["summary"]))


if __name__ == "__main__":
    main()
