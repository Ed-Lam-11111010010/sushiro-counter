"""Fail-closed checks for the official menu updater's generated pull request."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


STATUS_CONTEXTS = ("menu-validation/ubuntu", "menu-validation/windows")
MENU_PATHS = {"index.html", "menu.json"}
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def validate_generated_pr(
    pr: dict,
    *,
    repository: str,
    expected_sha: str,
    expected_master_sha: str,
    changed_paths: list[str],
) -> None:
    """Reject draft, stale, wrong-base, cross-repo, or unexpected menu PRs."""
    if not FULL_SHA.fullmatch(expected_sha) or not FULL_SHA.fullmatch(expected_master_sha):
        raise ValueError("Expected full commit SHAs")
    if pr.get("state") != "OPEN" or pr.get("isDraft") is not False:
        raise ValueError("Generated menu PR must be open and ready for review")
    if pr.get("baseRefName") != "master" or pr.get("baseRefOid") != expected_master_sha:
        raise ValueError("Generated menu PR is not based on the current master revision")
    if pr.get("headRefName") != "chore/auto-menu-update" or pr.get("headRefOid") != expected_sha:
        raise ValueError("Generated menu PR head does not match the pinned branch and SHA")
    if pr.get("headRepository") != repository:
        raise ValueError("Generated menu PR must come from this repository")
    paths = set(changed_paths)
    if not paths or not paths <= MENU_PATHS:
        raise ValueError("Generated menu PR changed files outside index.html and menu.json")


def latest_statuses(status_document: dict) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for status in status_document.get("statuses", []):
        context = status.get("context")
        if not isinstance(context, str):
            continue
        previous = latest.get(context)
        if previous is None or int(status.get("id", 0)) > int(previous.get("id", 0)):
            latest[context] = status
    return latest


def validate_required_statuses(
    status_document: dict,
    *,
    expected_sha: str,
    validation_run_url: str,
) -> None:
    """Require both exact-SHA statuses from the validation run being awaited."""
    if status_document.get("sha") != expected_sha:
        raise ValueError("Commit status response is for a different SHA")
    statuses = latest_statuses(status_document)
    for context in STATUS_CONTEXTS:
        status = statuses.get(context)
        if not status or status.get("state") != "success":
            raise ValueError(f"Required status is not successful: {context}")
        if status.get("target_url") != validation_run_url:
            raise ValueError(f"Required status belongs to a different validation run: {context}")


def validate_merge_eligibility(
    pr: dict,
    *,
    repository: str,
    expected_sha: str,
    expected_master_sha: str,
    changed_paths: list[str],
    status_document: dict,
    validation_run_url: str,
) -> None:
    """Keep merge gated on exact evidence and GitHub's current mergeability."""
    validate_generated_pr(
        pr,
        repository=repository,
        expected_sha=expected_sha,
        expected_master_sha=expected_master_sha,
        changed_paths=changed_paths,
    )
    validate_required_statuses(
        status_document,
        expected_sha=expected_sha,
        validation_run_url=validation_run_url,
    )
    if pr.get("mergeStateStatus") != "CLEAN":
        raise ValueError(f"GitHub does not report this PR as mergeable: {pr.get('mergeStateStatus')}")
    if pr.get("reviewDecision") not in (None, "", "APPROVED"):
        raise ValueError(f"Human review is still required: {pr.get('reviewDecision')}")


def select_workflow_run(runs: list[dict], *, title: str) -> dict | None:
    """Select the newest exact-name workflow_dispatch run from a gh run list."""
    matches = [
        row for row in runs
        if isinstance(row, dict)
        and row.get("event") == "workflow_dispatch"
        and row.get("displayTitle") == title
        and isinstance(row.get("databaseId"), int)
    ]
    return max(matches, key=lambda row: (str(row.get("createdAt", "")), row["databaseId"])) if matches else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    gate = sub.add_parser("gate")
    gate.add_argument("--pr-json", required=True, type=Path)
    gate.add_argument("--status-json", required=True, type=Path)
    gate.add_argument("--paths-file", required=True, type=Path)
    gate.add_argument("--repository", required=True)
    gate.add_argument("--expected-sha", required=True)
    gate.add_argument("--expected-master-sha", required=True)
    gate.add_argument("--validation-run-url", required=True)
    select = sub.add_parser("select-run")
    select.add_argument("--runs-json", required=True, type=Path)
    select.add_argument("--title", required=True)
    args = parser.parse_args()
    try:
        if args.command == "select-run":
            runs = json.loads(args.runs_json.read_text(encoding="utf-8"))
            selected = select_workflow_run(runs, title=args.title)
            if selected is None:
                return 2
            print(json.dumps(selected, sort_keys=True))
            return 0
        pr = json.loads(args.pr_json.read_text(encoding="utf-8"))
        statuses = json.loads(args.status_json.read_text(encoding="utf-8"))
        paths = args.paths_file.read_text(encoding="utf-8").splitlines()
        validate_merge_eligibility(
            pr, repository=args.repository, expected_sha=args.expected_sha,
            expected_master_sha=args.expected_master_sha, changed_paths=paths,
            status_document=statuses, validation_run_url=args.validation_run_url,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Official menu PR is not eligible to merge: {exc}", file=sys.stderr)
        return 1
    print("Official menu PR passed the exact-head CI and mergeability gate")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
