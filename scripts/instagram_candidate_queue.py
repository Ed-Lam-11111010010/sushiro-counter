"""Deterministic queue ordering and persistent review receipts for Instagram PRs."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

RECEIPT_MARKER = "<!-- sushiro-instagram-candidate-receipt:v1 -->"
RECEIPT_AUTHOR = "github-actions[bot]"
RECEIPT_MAX_AGE = timedelta(hours=20)
RETRYABLE_REASONS = {
    "live_source_not_verified",
    "public_post_author_not_verified",
    "instagram_profile_unavailable",
    "candidate_source_status_partial",
    "source_fingerprint_missing",
    "source_fingerprint_changed_since_scan",
}


def _pull_pages(value: Any) -> list[dict[str, Any]]:
    """Flatten gh api --paginate --slurp output while ignoring malformed rows."""
    pages = value if isinstance(value, list) else [value]
    rows: list[dict[str, Any]] = []
    for page in pages:
        if isinstance(page, list):
            rows.extend(row for row in page if isinstance(row, dict))
        elif isinstance(page, dict):
            rows.append(page)
    return rows


def eligible_pull_requests(value: Any, *, repository: str, owner: str, base: str) -> list[dict[str, Any]]:
    """Return owner-created local scanner drafts in oldest-first stable order."""
    eligible = []
    for pr in _pull_pages(value):
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        target = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        source_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
        user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
        number = pr.get("number")
        if (
            isinstance(number, int)
            and pr.get("state") == "open"
            and pr.get("draft") is True
            and user.get("login", "").casefold() == owner.casefold()
            and source_repo.get("full_name", "").casefold() == repository.casefold()
            and target.get("ref") == base
            and str(head.get("ref", "")).startswith("automation/instagram-local-")
            and isinstance(head.get("sha"), str)
        ):
            eligible.append(pr)
    return sorted(eligible, key=lambda pr: (str(pr.get("created_at", "")), pr["number"]))


def merge_candidate_documents(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine validated PR JSON as data, retaining partial-coverage truth."""
    ordered = sorted(entries, key=lambda row: (str(row.get("createdAt", "")), int(row.get("pullRequest", 0))))
    by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    complete = bool(ordered)
    sources = []
    for row in ordered:
        document = row.get("document")
        if not isinstance(document, dict) or not isinstance(document.get("posts"), list):
            raise ValueError("Queue entry must contain a candidate document with posts")
        complete = complete and document.get("discoveryComplete") is True
        sources.append({
            "pullRequest": row.get("pullRequest"),
            "headSha": row.get("headSha"),
            "discoveryComplete": document.get("discoveryComplete") is True,
            "postDiscoveryStatus": document.get("postDiscoveryStatus"),
            "sourceStatus": document.get("sourceStatus"),
            "postCount": len(document["posts"]),
        })
        for post in document["posts"]:
            if not isinstance(post, dict):
                continue
            post_id = str(post.get("postId") or post.get("url") or "")
            if not post_id:
                continue
            observed = str(post.get("observedAt") or row.get("updatedAt") or "")
            previous = by_id.get(post_id)
            if previous is None or observed >= previous[0]:
                by_id[post_id] = (observed, post)
    posts = [by_id[key][1] for key in sorted(by_id)]
    return {
        "schemaVersion": 1,
        "account": "sushiro.hk",
        "requiresReview": True,
        "postDiscoveryStatus": "found" if posts else "none",
        "profileFetchStatus": "success" if any(
            row["document"].get("profileFetchStatus") == "success" for row in ordered
        ) else "partial",
        "sourceStatus": "posts_found" if complete and posts else "partial",
        "discoveryCoverage": "public-html-best-effort-not-exhaustive",
        "discoveryComplete": complete,
        "posts": posts,
        "candidatePullRequests": sources,
    }


def parse_receipt_comment(body: str) -> dict[str, Any] | None:
    if not isinstance(body, str) or not body.startswith(RECEIPT_MARKER + "\n"):
        return None
    line = body.splitlines()[1] if len(body.splitlines()) > 1 else ""
    try:
        receipt = json.loads(line)
    except (TypeError, json.JSONDecodeError):
        return None
    return receipt if isinstance(receipt, dict) and receipt.get("schemaVersion") == 1 else None


def latest_receipt(comments: list[dict[str, Any]]) -> tuple[int | None, dict[str, Any] | None]:
    matches = []
    for comment in _pull_pages(comments):
        if not isinstance(comment, dict):
            continue
        author = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        if author.get("login") != RECEIPT_AUTHOR:
            continue
        receipt = parse_receipt_comment(comment.get("body", ""))
        if receipt:
            matches.append((str(comment.get("updated_at", comment.get("created_at", ""))), comment, receipt))
    if not matches:
        return None, None
    _, comment, receipt = max(matches, key=lambda row: (row[0], int(row[1].get("id", 0))))
    comment_id = comment.get("id")
    return (comment_id if isinstance(comment_id, int) else None), receipt


def receipt_is_fresh(
    receipt: dict[str, Any] | None,
    *,
    candidate_head: str,
    base_head: str,
    policy_version: str,
    now: datetime,
    max_age: timedelta = RECEIPT_MAX_AGE,
) -> bool:
    if not isinstance(receipt, dict) or receipt.get("retryable") is True:
        return False
    if receipt.get("status") not in {"review-ready", "reviewed-no-change"}:
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("evidenceSha256", ""))):
        return False
    if any(receipt.get(key) != value for key, value in (
        ("candidateHead", candidate_head), ("baseHead", base_head), ("policyVersion", policy_version)
    )):
        return False
    try:
        processed = datetime.fromisoformat(str(receipt["processedAt"]).replace("Z", "+00:00"))
        current = now if now.tzinfo else now.replace(tzinfo=processed.tzinfo)
        return timedelta(0) <= current - processed < max_age
    except (KeyError, TypeError, ValueError):
        return False


def receipt_from_preview(
    preview: dict[str, Any],
    *,
    pr_number: int,
    candidate_head: str,
    base_head: str,
    policy_version: str,
    processed_at: datetime,
    failed: bool = False,
) -> dict[str, Any]:
    decisions = preview.get("decisions") if isinstance(preview.get("decisions"), list) else []
    reasons = sorted({reason for row in decisions if isinstance(row, dict)
                      for reason in row.get("reasons", []) if isinstance(reason, str)})
    summary = preview.get("summary") if isinstance(preview.get("summary"), dict) else {}
    source_report = preview.get("sourceReport") if isinstance(preview.get("sourceReport"), dict) else {}
    evidence = [
        {key: row.get(key) for key in (
            "postId", "sourcePostUrl", "contentFingerprint", "itemName", "price", "currency",
            "startDate", "endDate", "branchScope", "supplyCondition", "decision", "reasons",
        ) if key in row}
        for row in decisions if isinstance(row, dict)
    ]
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False,
                                       separators=(",", ":")).encode("utf-8")).hexdigest()
    retryable = failed or bool(RETRYABLE_REASONS.intersection(reasons))
    if failed:
        status = "retryable-error"
    elif int(summary.get("eligibleItems", 0)) > 0:
        status = "review-ready"
    else:
        status = "reviewed-no-change"
    return {
        "schemaVersion": 1,
        "pullRequest": pr_number,
        "candidateHead": candidate_head,
        "baseHead": base_head,
        "policyVersion": policy_version,
        "processedAt": processed_at.isoformat(),
        "status": status,
        "retryable": retryable,
        "sourceDiscoveryComplete": source_report.get("discoveryComplete") is True,
        "postCount": int(source_report.get("postCount", 0)),
        "candidateItems": int(summary.get("candidateItems", 0)),
        "eligibleItems": int(summary.get("eligibleItems", 0)),
        "quarantinedItems": int(summary.get("quarantinedItems", 0)),
        "evidenceSha256": digest,
        "reasons": reasons,
    }


def format_receipt_comment(receipt: dict[str, Any]) -> str:
    body = json.dumps(receipt, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    coverage = "complete" if receipt.get("sourceDiscoveryComplete") else "partial or best-effort"
    lines = [
        RECEIPT_MARKER,
        body,
        "",
        "## Instagram candidate refresh (review only)",
        f"- Candidate PR: #{receipt['pullRequest']} at `{receipt['candidateHead']}`",
        f"- Trusted base: `{receipt['baseHead']}`; coverage: {coverage}",
        f"- Current source refresh: {receipt['eligibleItems']} reviewable; {receipt['quarantinedItems']} quarantined",
        f"- Status: `{receipt['status']}`. This receipt does not approve, merge, or publish menu data.",
        "- Prices and dates were re-read from the public post. Partial discovery is not withdrawal evidence.",
    ]
    if receipt.get("reasons"):
        lines.append("- Review reasons: " + ", ".join(receipt["reasons"]))
    return "\n".join(lines)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    order = sub.add_parser("order")
    order.add_argument("--input", type=Path, required=True)
    order.add_argument("--repository", required=True)
    order.add_argument("--owner", required=True)
    order.add_argument("--base", required=True)
    receipt = sub.add_parser("receipt")
    receipt.add_argument("--preview", type=Path, required=True)
    receipt.add_argument("--pull-request", type=int, required=True)
    receipt.add_argument("--candidate-head", required=True)
    receipt.add_argument("--base-head", required=True)
    receipt.add_argument("--policy-version", required=True)
    receipt.add_argument("--processed-at", required=True)
    receipt.add_argument("--failed", action="store_true")
    receipt.add_argument("--output", type=Path, required=True)
    render = sub.add_parser("render-comment")
    render.add_argument("--receipt", type=Path, required=True)
    comment_id = sub.add_parser("comment-id")
    comment_id.add_argument("--comments", type=Path, required=True)
    aggregate = sub.add_parser("aggregate")
    aggregate.add_argument("--input", type=Path, required=True)
    aggregate.add_argument("--output", type=Path, required=True)
    freshness = sub.add_parser("receipt-fresh")
    freshness.add_argument("--comments", type=Path, required=True)
    freshness.add_argument("--candidate-head", required=True)
    freshness.add_argument("--base-head", required=True)
    freshness.add_argument("--policy-version", required=True)
    freshness.add_argument("--now", required=True)
    args = parser.parse_args()

    if args.command == "order":
        for pr in eligible_pull_requests(read_json(args.input), repository=args.repository,
                                         owner=args.owner, base=args.base):
            print(pr["number"])
    elif args.command == "receipt":
        value = receipt_from_preview(read_json(args.preview), pr_number=args.pull_request,
                                     candidate_head=args.candidate_head, base_head=args.base_head,
                                     policy_version=args.policy_version,
                                     processed_at=datetime.fromisoformat(args.processed_at), failed=args.failed)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif args.command == "render-comment":
        print(format_receipt_comment(read_json(args.receipt)))
    elif args.command == "comment-id":
        comment_id, _ = latest_receipt(read_json(args.comments))
        if comment_id is not None:
            print(comment_id)
    elif args.command == "aggregate":
        merged = merge_candidate_documents(read_json(args.input))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif args.command == "receipt-fresh":
        _, old = latest_receipt(read_json(args.comments))
        now = datetime.fromisoformat(args.now)
        print("true" if receipt_is_fresh(old, candidate_head=args.candidate_head,
                                         base_head=args.base_head, policy_version=args.policy_version,
                                         now=now) else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
