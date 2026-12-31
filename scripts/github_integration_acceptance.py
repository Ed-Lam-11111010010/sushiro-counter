"""Read-only GitHub acceptance check for exact-head validation and Pages receipts.

With --dispatch-validation, this may dispatch the trusted validator and create
commit statuses. It never merges a PR or dispatches a deployment.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import official_menu_gate
import pages_release


FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
STATUS_CONTEXTS = ("menu-validation/ubuntu", "menu-validation/windows")


def run_gh(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", check=False)
    if check and result.returncode:
        raise RuntimeError(f"GitHub CLI request failed ({result.returncode}): {args[0]}")
    return result


def gh_json(*args: str) -> dict | list:
    return json.loads(run_gh(*args).stdout)


def validation_title(pr_number: int, expected_sha: str, request_id: str) -> str:
    if pr_number < 1 or not FULL_SHA.fullmatch(expected_sha) or not SAFE_ID.fullmatch(request_id):
        raise ValueError("Invalid validation PR, SHA, or request ID")
    return f"Menu PR #{pr_number} @ {expected_sha} ({request_id})"


def branch_protection_blockers(protection: dict | None) -> list[str]:
    if not isinstance(protection, dict):
        return ["master_branch_protection_unavailable"]
    required = protection.get("required_status_checks") or {}
    contexts = set(required.get("contexts", [])) | {
        row.get("context") for row in required.get("checks", []) if isinstance(row, dict)
    }
    blockers = [f"required_status_missing:{name}" for name in STATUS_CONTEXTS if name not in contexts]
    if required.get("strict") is not True:
        blockers.append("required_status_checks_not_strict")
    if not (protection.get("enforce_admins") or {}).get("enabled"):
        blockers.append("master_admin_bypass_not_disabled")
    return blockers


def select_validation_run(runs: list[dict], *, title: str) -> dict | None:
    return official_menu_gate.select_workflow_run(runs, title=title)


def select_pages_acceptance_run(runs: list[dict], *, revision: str, request_id: str) -> dict | None:
    """Select an exact-revision Pages run with a receipt, whether push or dispatch."""
    title = f"Sushiro Pages {revision} {request_id}"
    matches = []
    for row in runs:
        if (not isinstance(row, dict) or row.get("displayTitle") != title
                or row.get("headSha") != revision or not isinstance(row.get("databaseId"), int)):
            continue
        event = row.get("event")
        if event == "workflow_dispatch":
            matches.append(row)
        elif event == "push" and request_id == f"push-{row['databaseId']}":
            matches.append(row)
    return max(matches, key=lambda row: (str(row.get("createdAt", "")), row["databaseId"])) if matches else None


def dispatch_validation(repository: str, pr_number: int, expected_sha: str, request_id: str) -> None:
    run_gh(
        "workflow", "run", "validate-menu-head.yml", "--repo", repository, "--ref", "master",
        "-f", f"pull_request_number={pr_number}", "-f", f"expected_sha={expected_sha}",
        "-f", f"request_id={request_id}",
    )


def read_validation_runs(repository: str) -> list[dict]:
    result = gh_json(
        "run", "list", "--repo", repository, "--workflow", "validate-menu-head.yml",
        "--event", "workflow_dispatch", "--branch", "master", "--limit", "100",
        "--json", "event,databaseId,displayTitle,headSha,status,conclusion,url,createdAt",
    )
    if not isinstance(result, list):
        raise RuntimeError("gh run list returned an unexpected JSON shape")
    return result


def acceptance(args: argparse.Namespace) -> dict:
    blockers: list[str] = []
    report: dict = {
        "repository": args.repository,
        "pullRequest": args.pr,
        "expectedSha": args.expected_sha,
        "validation": {"dispatched": False, "run": None, "statuses": "not_verified"},
        "branchProtection": {"requiredContexts": [], "eligible": False},
        "pages": {"requestId": args.pages_request_id, "status": "not_verified"},
        "mutations": {"menuData": False, "merge": False, "deploy": False},
    }
    expected_title = validation_title(args.pr, args.expected_sha, args.request_id)

    pr = gh_json(
        "pr", "view", str(args.pr), "--repo", args.repository,
        "--json", "state,isDraft,baseRefName,headRefOid,mergeStateStatus,reviewDecision",
    )
    report["pullRequestState"] = pr
    if (pr.get("state") != "OPEN" or pr.get("baseRefName") != "master"
            or pr.get("headRefOid") != args.expected_sha):
        blockers.append("pull_request_target_or_head_mismatch")

    workflow = run_gh(
        "api", f"repos/{args.repository}/contents/.github/workflows/validate-menu-head.yml?ref=master",
        check=False,
    )
    workflow_available = workflow.returncode == 0
    report["validation"]["workflowOnMaster"] = workflow_available
    if args.dispatch_validation:
        if not workflow_available:
            report["validation"]["dispatchReason"] = "trusted workflow is not available on master"
        elif not any(blocker.startswith("pull_request_target") for blocker in blockers):
            dispatch_validation(args.repository, args.pr, args.expected_sha, args.request_id)
            report["validation"]["dispatched"] = True

    if workflow_available:
        title = expected_title
        selected = None
        deadline = time.monotonic() + args.timeout_seconds
        while True:
            runs = read_validation_runs(args.repository)
            selected = select_validation_run(runs, title=title)
            if selected and selected.get("status") == "completed":
                break
            if not report["validation"]["dispatched"] or time.monotonic() >= deadline:
                break
            time.sleep(args.poll_seconds)
        report["validation"]["run"] = selected
        if not selected or selected.get("status") != "completed" or selected.get("conclusion") != "success":
            blockers.append("exact_head_validation_run_missing_or_failed")
        else:
            try:
                statuses = gh_json("api", f"repos/{args.repository}/commits/{args.expected_sha}/status")
                official_menu_gate.validate_required_statuses(
                    statuses, expected_sha=args.expected_sha, validation_run_url=selected["url"],
                )
                report["validation"]["statuses"] = "both exact-head contexts passed"
            except (RuntimeError, ValueError, KeyError, TypeError) as error:
                blockers.append(f"exact_head_commit_statuses_failed:{error}")
    else:
        blockers.append("validation_workflow_not_on_master")

    try:
        protection = gh_json("api", f"repos/{args.repository}/branches/master/protection")
        protection_findings = branch_protection_blockers(protection)
        required = protection.get("required_status_checks") or {}
        report["branchProtection"]["requiredContexts"] = sorted(
            set(required.get("contexts", [])) | {
                row.get("context") for row in required.get("checks", []) if isinstance(row, dict)
            }
        )
        report["branchProtection"]["eligible"] = not protection_findings
        blockers.extend(protection_findings)
    except RuntimeError:
        blockers.append("master_branch_protection_unavailable")

    merge_state = pr.get("mergeStateStatus")
    if pr.get("isDraft") or merge_state != "CLEAN":
        blockers.append("pull_request_not_merge_eligible_without_review_or_conflict")
    if pr.get("reviewDecision") not in (None, "", "APPROVED"):
        blockers.append("human_review_not_satisfied")

    try:
        page_runs = gh_json(
            "run", "list", "--repo", args.repository, "--workflow", "deploy.yml",
            "--branch", "master", "--limit", "100",
            "--json", "event,databaseId,displayTitle,headSha,status,conclusion,url,createdAt",
        )
        selected_page = select_pages_acceptance_run(
            page_runs, revision=args.pages_revision, request_id=args.pages_request_id,
        )
        if not selected_page or selected_page.get("status") != "completed" or selected_page.get("conclusion") != "success":
            raise RuntimeError("matching successful Pages dispatch not found")
        if selected_page.get("headSha") != args.pages_revision:
            raise RuntimeError("Pages run used a different revision")
        details = gh_json("api", f"repos/{args.repository}/actions/runs/{selected_page['databaseId']}")
        artifact = pages_release.artifact_name(
            selected_page["databaseId"], details.get("run_attempt"), "pages-deployment",
        )
        with tempfile.TemporaryDirectory(prefix="sushiro-pages-acceptance-") as folder:
            run_gh("run", "download", str(selected_page["databaseId"]), "--repo", args.repository,
                   "--name", artifact, "--dir", folder)
            receipt = json.loads((Path(folder) / "deployment-result.json").read_text(encoding="utf-8"))
        pages_release.verify_receipt(receipt, args.pages_revision, args.pages_request_id)
        report["pages"].update({"status": "verified", "run": selected_page["url"]})
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        blockers.append(f"pages_receipt_unavailable_or_invalid:{error}")

    report["blockers"] = blockers
    report["result"] = "passed" if not blockers else "blocked"
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--pages-revision", required=True)
    parser.add_argument("--pages-request-id", required=True)
    parser.add_argument("--dispatch-validation", action="store_true")
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--poll-seconds", type=int, default=15)
    args = parser.parse_args()
    if (not re.fullmatch(r"[^/]+/[^/]+", args.repository)
            or not FULL_SHA.fullmatch(args.expected_sha)
            or not FULL_SHA.fullmatch(args.pages_revision)
            or not SAFE_ID.fullmatch(args.request_id)
            or not SAFE_ID.fullmatch(args.pages_request_id)
            or args.timeout_seconds < 1 or args.poll_seconds < 1):
        parser.error("Invalid repository, SHA, request ID, or timeout")
    try:
        report = acceptance(args)
    except (RuntimeError, ValueError, json.JSONDecodeError) as error:
        report = {"result": "blocked", "blockers": [str(error)]}
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if report.get("result") == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
