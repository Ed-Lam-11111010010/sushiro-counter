"""Trusted rendering and staging utilities for the Instagram release workflow."""
from __future__ import annotations

import argparse
import copy
import html
import json
import os
import re
import subprocess
from datetime import date, datetime, time
from pathlib import Path
from typing import Callable

import detect_instagram_menu as detector
import instagram_autopublish as policy
import update_menu

ROOT = Path(__file__).resolve().parents[1]
PR27 = ROOT / "scripts/fixtures/instagram-pr27-campaign.json"
ARTIFACTS = ("data/promotions.json", "menu.json", "index.html", "data/instagram_release_audit.json")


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


def verified_ci_run(runs: dict, head: str, pr: int) -> int | None:
    """Select only a successful Validate app PR run for the exact generated head."""
    for run in runs["workflow_runs"]:
        if (run.get("head_sha") == head and run.get("event") == "pull_request"
                and run.get("conclusion") == "success"
                and any(pull.get("number") == pr for pull in run.get("pull_requests", []))):
            return run["id"]
    return None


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
    parser.add_argument("mode", choices=("fixture", "live-preview", "release", "revalidate", "rollback"))
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--candidate-head", default="")
    parser.add_argument("--base-head", default="")
    parser.add_argument("--as-of", type=date.fromisoformat)
    args = parser.parse_args()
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
    if args.mode == "release" and not result["preview"]["sourceReport"]["discoveryComplete"]:
        raise PermissionError("Publishing requires complete discovery")
    write_bundle(args.output, result, as_of=now, source_head=args.candidate_head, base_head=args.base_head)
    verify_bundle(args.output)
    print(json.dumps(result["preview"]["summary"]))


if __name__ == "__main__":
    main()
