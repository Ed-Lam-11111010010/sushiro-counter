#!/usr/bin/env python3
"""Local public-Instagram scanner -> review-only Draft PR on an experimental base.

Never writes menu.json/promotions.json, never merges PRs, and never publishes.
Uses the existing checkout and a separate Git index for candidate-only commits.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from detect_instagram_menu import HONG_KONG_TZ, OVERLAP_DAYS, canonical_post_url, validate_candidates

REPO = "Ed-Lam-11111010010/sushiro-counter"
BASE = "experiment/instagram-auto-publish-plan-b"
REMOTE = f"https://github.com/{REPO}.git"
CANDIDATES = Path("data/instagram_candidates.json")
BRANCH_PREFIX = "automation/instagram-local-"


def require_executables(submit: bool) -> None:
    missing = [name for name in (["git", "gh"] if submit else ["git"]) if not shutil.which(name)]
    if missing:
        raise RuntimeError("Missing executable(s) on PATH: " + ", ".join(missing))


def command(*argv: str, cwd: Path | None = None, timeout: int = 240, check: bool = True,
            input_text: str | None = None, index: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_PROMPT_DISABLED"] = "1"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            list(argv), cwd=cwd, env=env, text=True, encoding="utf-8",
            input=input_text, capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out: {argv[0]}") from exc
    if check and result.returncode:
        # Deliberately avoid echoing command output (which might contain credentials).
        raise RuntimeError(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed (exit {result.returncode})")
    return result


def read_json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object: {path.name}")
    return data


def atomic_json(path: Path, data: dict) -> None:
    target = path.with_name(path.name + ".tmp")
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(target, path)


def post_signature(post: dict) -> str:
    # Stable across counters, CDN tokens, run dates and presentation changes.
    # A change to the actual extracted menu evidence is a new review.
    fields = ("name", "price", "priceText", "itemType", "purchaseCondition",
              "startDate", "endDate", "supplyCondition", "branchScope", "branchExclusions")
    rows = [{key: item.get(key) for key in fields} for item in post.get("items", [])]
    raw = json.dumps([post.get("postId"), sorted(
        json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows
    )], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def candidate_signature(data: dict) -> str:
    raw = "\n".join(sorted(post_signature(post) for post in data["posts"]))
    return hashlib.sha256(raw.encode()).hexdigest()


def is_reviewable_post(post: dict) -> bool:
    author = post.get("authorEvidence") or {}
    return (
        post.get("requiresReview") is True and post.get("reviewStatus") == "review-only"
        and post.get("verificationStatus") == "unverified"
        and (post.get("extractionMethod") or "").startswith("public-html-meta-caption")
        and author.get("account") == "sushiro.hk" and author.get("confidence") == "high"
        and post.get("status") not in {"expired", "unavailable"}
        and bool(post.get("items"))
        and all(item.get("verificationStatus", "unverified") == "unverified" for item in post["items"])
        and canonical_post_url(post.get("url", "")) == post.get("url")
        and len(post.get("contentFingerprint") or "") == 64
    )


def validate_review_submission(document: dict) -> None:
    validate_candidates(document)
    if (
        document.get("account") != "sushiro.hk" or document.get("requiresReview") is not True
        or document.get("postDiscoveryStatus") not in {"found", "partial"}
        or not document["posts"] or not all(map(is_reviewable_post, document["posts"]))
    ):
        raise ValueError("Expected only directly verified public post evidence for human review")


def select_candidates(report: dict, saved: dict, *, today: date) -> dict:
    verified = set(report["attempt"]["verifiedPublicPostIds"])
    cutoff = (today - timedelta(days=OVERLAP_DAYS)).isoformat()
    return {
        **{key: value for key, value in saved.items() if key != "attempt"},
        **{key: report[key] for key in ("sourceStatus", "postDiscoveryStatus", "profileFetchStatus",
                                      "discoveryComplete", "sourceFailures")},
        "posts": sorted((
            post for post in saved["posts"] if post.get("postId") in verified
            and is_reviewable_post(post) and cutoff <= (post.get("publishedAt") or "") <= today.isoformat()
        ), key=lambda post: (post["publishedAt"], post["postId"]), reverse=True),
    }


def review_branch(signature: str) -> str:
    return BRANCH_PREFIX + signature[:20]


def review_refs(repo_dir: Path) -> dict[str, str]:
    refs = command("git", "ls-remote", "--heads", "origin", BASE, BRANCH_PREFIX + "*", cwd=repo_dir)
    return {ref.removeprefix("refs/heads/"): sha for sha, ref in
            (line.split() for line in refs.stdout.splitlines())}


def review_history() -> dict[str, dict]:
    run = command("gh", "pr", "list", "--repo", REPO, "--base", BASE, "--state", "all",
                  "--limit", "1000", "--json", "headRefName,headRefOid,url,state,isDraft")
    return {row["headRefName"]: row for row in json.loads(run.stdout)
            if row["headRefName"].startswith(BRANCH_PREFIX)}


def ref_document(repo_dir: Path, sha: str) -> dict:
    if command("git", "cat-file", "-e", sha, cwd=repo_dir, check=False).returncode:
        command("git", "fetch", "--no-write-fetch-head", "--no-tags", "origin", sha, cwd=repo_dir)
    return json.loads(command("git", "show", f"{sha}:{CANDIDATES.as_posix()}", cwd=repo_dir).stdout)


def push_candidate_branch(repo_dir: Path, state_dir: Path, base_sha: str, branch: str, document: dict) -> None:
    with tempfile.TemporaryDirectory(dir=state_dir, prefix="git-index-") as scratch:
        index = Path(scratch) / "index"
        command("git", "read-tree", base_sha, cwd=repo_dir, index=index)
        raw = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        blob = command("git", "hash-object", "-w", "--stdin", cwd=repo_dir, input_text=raw).stdout.strip()
        command("git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{CANDIDATES.as_posix()}",
                cwd=repo_dir, index=index)
        tree = command("git", "write-tree", cwd=repo_dir, index=index).stdout.strip()
        commit = command("git", "-c", "user.name=Sushiro local scan", "-c",
                         "user.email=sushiro-scan@users.noreply.github.com", "commit-tree",
                         tree, "-p", base_sha, "-m", "chore: record local public Instagram candidates",
                         cwd=repo_dir).stdout.strip()
        if command("git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit,
                   cwd=repo_dir).stdout.splitlines() != [CANDIDATES.as_posix()]:
            raise RuntimeError("Candidate commit must change exactly one review file")
        command("git", "push", "origin", f"{commit}:refs/heads/{branch}", cwd=repo_dir, timeout=120)


def existing_pr(branch: str) -> dict | None:
    result = command(
        "gh", "pr", "list", "--repo", REPO, "--head", branch, "--state", "all",
        "--json", "number,url,state,isDraft",
    )
    entries = json.loads(result.stdout)
    return entries[0] if entries else None


@contextmanager
def exclusive_lock(directory: Path):
    """Use an OS-held lock, released even when the process is killed.

    The persistent file is NOT a running-process indicator. Never delete it
    to unlock: doing so can give concurrent scanners different file handles.
    A new filename isolates this implementation from legacy scan.lock files.
    """
    lock_file = directory / "scan.v2.lock"
    try:
        handle = lock_file.open("a+b")
    except OSError as exc:
        raise RuntimeError(f"Cannot open scan lock {lock_file}: {exc}") from exc
    with handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                # Windows supports locking a range beyond EOF. No stale PID
                # or exclusive-create flag is needed, even for an empty file.
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) == 33:
                raise RuntimeError(f"Another scanner holds the OS lock: {lock_file}") from exc
            raise RuntimeError(f"Cannot acquire scan lock {lock_file}: {exc}") from exc
        try:
            yield
        finally:
            # Closing the descriptor also releases the lock on process exit,
            # including exceptions and forced termination.
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def record_run(directory: Path, result: dict) -> None:
    """Append a timestamped, credential-free status for scheduled runs."""
    directory.mkdir(parents=True, exist_ok=True)
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), **result}
    with (directory / "scan_runs.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def execute(state_dir: Path, *, submit: bool, repo_dir: Path) -> dict:
    require_executables(submit)
    origin = command("git", "remote", "get-url", "origin", cwd=repo_dir).stdout.strip()
    push_origin = command("git", "remote", "get-url", "--push", "origin", cwd=repo_dir).stdout.strip()
    branch = command("git", "branch", "--show-current", cwd=repo_dir).stdout.strip()
    if origin != REMOTE or push_origin != REMOTE or branch != BASE:
        raise RuntimeError("Scanner requires the Sushiro experimental checkout and origin")
    state_dir.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(state_dir):
        candidate_file = state_dir / "instagram_candidates.json"
        state_file = state_dir / "instagram_scan_state.json"
        report_file = state_dir / "latest_scan_report.json"
        # A unique path proves that the child wrote a fresh report. An old
        # successful report can never stand in for a missing current one.
        with tempfile.TemporaryDirectory(dir=state_dir, prefix="scan-") as scratch:
            pending = Path(scratch) / report_file.name
            head = command("git", "rev-parse", "HEAD", cwd=repo_dir).stdout.strip()
            detector_hash = hashlib.sha256((repo_dir / "scripts/detect_instagram_menu.py").read_bytes()).hexdigest()
            record_run(state_dir, {"status": "scan-start", "reportPath": str(report_file),
                                   "checkoutHead": head, "detectorSha256": detector_hash})
            run = command(
                sys.executable, "scripts/detect_instagram_menu.py",
                "--output", str(candidate_file), "--state", str(state_file),
                "--report", str(pending), cwd=repo_dir, timeout=360, check=False,
            )
            if not pending.is_file():
                raise RuntimeError(f"Detector exited without writing this attempt's report (exit {run.returncode})")
            report = read_json(pending)
            if not isinstance(report.get("attempt", {}).get("verifiedPublicPostIds"), list):
                raise RuntimeError("Detector report is missing current attempt evidence")
            pending.replace(report_file)
            if run.returncode:
                raise RuntimeError(f"Detector returned exit {run.returncode}; see fresh scan report")
        result = {
            "status": "no-new-candidates" if report["discoveryComplete"] else "source-incomplete",
            "submitted": False, "discoveryComplete": report["discoveryComplete"],
            "reportPath": str(report_file), "sourceFailures": report["sourceFailures"],
            **report["attempt"],
        }
        record_run(state_dir, {**result, "status": "scan-reported"})
        if not report["attempt"]["verifiedPublicPostIds"]:
            return result
        if not candidate_file.is_file():
            raise RuntimeError("Detector verified posts but did not persist its candidate archive")
        saved = read_json(candidate_file)
        validate_candidates(saved)
        candidates = select_candidates(report, saved, today=datetime.now(HONG_KONG_TZ).date())
        if not candidates["posts"]:
            return result

        refs = {}
        if submit:
            command("gh", "auth", "status")
            refs = review_refs(repo_dir)
            history = review_history()
            documents = {ref: ref_document(repo_dir, sha) for ref, sha in refs.items()}
            if BASE not in documents:
                raise RuntimeError("Remote experimental review base was not found")
            prior_reviews = {post_signature(post): None for post in documents[BASE]["posts"]}
            for ref, pr in history.items():
                document = ref_document(repo_dir, pr["headRefOid"])
                for post in document["posts"]:
                    prior_reviews[post_signature(post)] = pr["url"]
            seen = [post_signature(post) for post in candidates["posts"]]
            if all(signature in prior_reviews for signature in seen):
                return {**result, "status": "already-reviewed-or-submitted",
                        "prUrls": sorted({prior_reviews[s] for s in seen if prior_reviews[s]})}
            candidates["posts"] = [post for post in candidates["posts"]
                                   if post_signature(post) not in prior_reviews]

        validate_review_submission(candidates)
        selected_file = state_dir / "latest_review_candidates.json"
        atomic_json(selected_file, candidates)
        preview_path = state_dir / "latest_autopublish_preview.json"
        diff_path = state_dir / "latest_autopublish_diff.json"
        with tempfile.TemporaryDirectory(dir=state_dir, prefix="preview-") as scratch:
            preview_tmp = Path(scratch) / preview_path.name
            diff_tmp = Path(scratch) / diff_path.name
            command(sys.executable, "scripts/instagram_autopublish.py", "--candidates", str(selected_file),
                    "--preview", str(preview_tmp), "--diff", str(diff_tmp), "--dry-run", cwd=repo_dir)
            preview = read_json(preview_tmp)
            if preview.get("dryRunOnly") is not True or preview.get("productionAutoPublishEnabled") is not False:
                raise RuntimeError("Unexpected publishing mode")
            read_json(diff_tmp)
            preview_tmp.replace(preview_path)
            diff_tmp.replace(diff_path)

        signature = candidate_signature(candidates)
        branch = review_branch(signature)
        summary = preview["summary"]
        result.update(status="preview-ready", signature=signature, branch=branch,
                      candidatePosts=len(candidates["posts"]), candidateItems=summary["candidateItems"],
                      eligiblePreviewItems=summary["eligibleItems"], quarantinedItems=summary["quarantinedItems"],
                      previewPath=str(preview_path))
        if not submit:
            return result
        if branch in refs:
            if candidate_signature(documents[branch]) != signature:
                raise RuntimeError("Unexpected remote candidate branch content")
        else:
            push_candidate_branch(repo_dir, state_dir, refs[BASE], branch, candidates)
        command("gh", "pr", "create", "--repo", REPO, "--draft", "--base", BASE, "--head", branch,
                "--title", "review: Windows public Instagram menu candidates", "--body",
                f"Human review only. **Do not merge automatically.** Coverage complete: "
                f"{report['discoveryComplete']}. {result['candidatePosts']} directly verified public posts, "
                f"{result['candidateItems']} unverified item observations. Only the candidate JSON changed.",
                cwd=repo_dir)
        pr = existing_pr(branch)
        if not pr or not pr["isDraft"] or pr["state"] != "OPEN":
            raise RuntimeError("Could not verify open draft candidate PR")
        atomic_json(state_dir / "last_submitted.json", {"signature": signature, "url": pr["url"], "branch": branch})
        return {**result, "status": "review-pr-created", "submitted": True, "prUrl": pr["url"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Local public Instagram scan -> optional Draft PR")
    parser.add_argument("--repo-dir", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--submit-pr", action="store_true")
    args = parser.parse_args()
    repo_dir = args.repo_dir.resolve()
    state_dir = (args.state_dir or repo_dir / ".cache" / "windows-instagram").resolve()
    try:
        record_run(state_dir, {"status": "started", "stateDir": str(state_dir),
                               "python": sys.executable, "runner": str(Path(__file__).resolve()),
                               "runnerSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
        result = execute(state_dir, submit=args.submit_pr, repo_dir=repo_dir)
        record_run(state_dir, result)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Local Instagram scan failed: {exc}", file=sys.stderr)
        try:
            record_run(state_dir, {"status": "failed", "errorType": type(exc).__name__, "error": str(exc)})
        except OSError as log_exc:
            print(f"Could not write scan log: {log_exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True, indent=2))
    # Partial discovery is distinguishable even when its review submission succeeds.
    return 0 if result["discoveryComplete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
