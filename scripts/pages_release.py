"""Create and verify immutable GitHub Pages artifacts for an exact revision."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import urlopen

import update_menu


ASSETS = ("menu.json", "index.html", "data/promotions.json")
MANIFEST = "sushiro-deployment.json"
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
SAFE_REQUEST = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def write_manifest(root: Path, revision: str) -> dict:
    if not FULL_SHA.fullmatch(revision):
        raise ValueError("Pages deployment requires a full commit SHA")
    hashes = {asset: sha256_bytes((root / asset).read_bytes()) for asset in ASSETS}
    document = {"schemaVersion": 1, "revision": revision, "sha256": hashes}
    (root / MANIFEST).write_text(
        json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return document


def _asset_url(base: str, path: str, revision: str) -> str:
    url = urljoin(base, path.lstrip("/"))
    return f"{url}?revision={revision}"


def verify_deployment(
    base_url: str,
    revision: str,
    root: Path,
    *,
    fetcher=urlopen,
    attempts: int = 1,
    retry_delay: float = 0,
    sleeper=time.sleep,
) -> dict:
    """Read the served manifest and compare the menu and app bytes to checkout."""
    parsed = urlparse(base_url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError("Pages URL must be an absolute HTTP(S) URL")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("HTTP readback is limited to loopback staging")
    if not FULL_SHA.fullmatch(revision) or attempts < 1:
        raise ValueError("Invalid revision or retry count")
    expected = write_manifest(root, revision)
    base = base_url.rstrip("/") + "/"
    last_error: Exception | None = None

    for attempt in range(attempts):
        try:
            manifest_url = _asset_url(base, MANIFEST, revision)
            with fetcher(manifest_url, timeout=20) as response:
                served_manifest = json.loads(response.read().decode("utf-8"))
            if served_manifest != expected:
                raise RuntimeError("Served Pages manifest does not match the requested revision")

            served_hashes = {}
            for asset in ASSETS:
                with fetcher(_asset_url(base, asset, revision), timeout=20) as response:
                    content = response.read()
                digest = sha256_bytes(content)
                if digest != expected["sha256"][asset]:
                    raise RuntimeError(f"Served Pages asset differs from checkout: {asset}")
                if asset == "menu.json":
                    update_menu.validate_menu(json.loads(content.decode("utf-8")))
                elif asset == "data/promotions.json":
                    update_menu.validate_promotion_data(json.loads(content.decode("utf-8")))
                served_hashes[asset] = digest
            return {"revision": revision, "sha256": served_hashes, "verifiedUrl": base}
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                sleeper(retry_delay)
    raise RuntimeError(f"Pages readback failed: {last_error}") from last_error


def deployment_receipt(
    revision: str,
    request_id: str,
    deployment_outcome: str,
    verify_outcome: str,
    readback: dict | None,
    master_outcome: str = "success",
    error: str | None = None,
) -> dict:
    if not FULL_SHA.fullmatch(revision) or not SAFE_REQUEST.fullmatch(request_id):
        raise ValueError("Invalid Pages revision or request ID")
    verified = (
        deployment_outcome == "success"
        and verify_outcome == "success"
        and master_outcome == "success"
        and isinstance(readback, dict)
        and readback.get("revision") == revision
        and set(readback.get("sha256", {})) == set(ASSETS)
        and all(re.fullmatch(r"[0-9a-f]{64}", str(value)) for value in readback.get("sha256", {}).values())
        and urlparse(str(readback.get("verifiedUrl", ""))).scheme == "https"
    )
    receipt = {
        "schemaVersion": 1,
        "requestId": request_id,
        "expectedRevision": revision,
        "deploymentOutcome": deployment_outcome,
        # PR #13's waiter consumes this compatibility field.
        "deploymentConclusion": "success" if verified else "failure",
        "verificationOutcome": verify_outcome,
        "masterFreshnessOutcome": master_outcome,
        "status": "verified" if verified else "failed",
        "readback": readback if verified else None,
    }
    if not verified:
        receipt["error"] = (error or "Deployment or Pages readback did not succeed")[:2000]
    return receipt


def verify_receipt(receipt: dict, revision: str, request_id: str) -> dict:
    if (receipt.get("schemaVersion") != 1 or receipt.get("requestId") != request_id
            or receipt.get("expectedRevision") != revision):
        raise ValueError("Pages receipt does not match the requested revision and ID")
    if (receipt.get("status") != "verified" or receipt.get("deploymentOutcome") != "success"
            or receipt.get("deploymentConclusion") != "success"
            or receipt.get("verificationOutcome") != "success"
            or receipt.get("masterFreshnessOutcome") != "success"):
        raise RuntimeError(receipt.get("error", "Pages deployment is not verified"))
    readback = receipt.get("readback")
    if not isinstance(readback, dict) or readback.get("revision") != revision:
        raise ValueError("Pages receipt is missing the exact served revision")
    hashes = readback.get("sha256", {})
    if set(hashes) != set(ASSETS) or any(not re.fullmatch(r"[0-9a-f]{64}", str(value)) for value in hashes.values()):
        raise ValueError("Pages receipt does not cover every required asset")
    if urlparse(str(readback.get("verifiedUrl", ""))).scheme != "https":
        raise ValueError("Pages receipt URL must use HTTPS")
    return receipt


def artifact_name(run_id: int, run_attempt: int, prefix: str) -> str:
    if (isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1
            or isinstance(run_attempt, bool) or not isinstance(run_attempt, int) or run_attempt < 1):
        raise ValueError("Pages artifact identity must use positive run and attempt numbers")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", prefix):
        raise ValueError("Invalid artifact prefix")
    return f"{prefix}-{run_id}-{run_attempt}"


def select_pages_run(runs: list[dict], *, title: str) -> dict | None:
    """Choose the newest Pages dispatch for this exact revision/request title."""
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
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--root", type=Path, required=True)
    prepare.add_argument("--revision", required=True)
    verify = sub.add_parser("verify")
    verify.add_argument("--root", type=Path, required=True)
    verify.add_argument("--revision", required=True)
    verify.add_argument("--url", required=True)
    verify.add_argument("--output", type=Path, required=True)
    record = sub.add_parser("record")
    record.add_argument("--revision", required=True)
    record.add_argument("--request-id", required=True)
    record.add_argument("--deployment-outcome", required=True)
    record.add_argument("--verify-outcome", required=True)
    record.add_argument("--master-outcome", required=True)
    record.add_argument("--readback", type=Path, required=True)
    record.add_argument("--output", type=Path, required=True)
    receipt = sub.add_parser("verify-receipt")
    receipt.add_argument("--receipt", type=Path, required=True)
    receipt.add_argument("--revision", required=True)
    receipt.add_argument("--request-id", required=True)
    select = sub.add_parser("select-run")
    select.add_argument("--runs", type=Path, required=True)
    select.add_argument("--title", required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = write_manifest(args.root, args.revision)
        elif args.command == "verify":
            result = verify_deployment(args.url, args.revision, args.root, attempts=12, retry_delay=5)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        elif args.command == "record":
            readback = json.loads(args.readback.read_text(encoding="utf-8")) if args.readback.exists() else None
            result = deployment_receipt(
                args.revision, args.request_id, args.deployment_outcome, args.verify_outcome,
                readback, args.master_outcome, "See Pages deployment and readback steps in this run.",
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        elif args.command == "verify-receipt":
            result = verify_receipt(json.loads(args.receipt.read_text(encoding="utf-8")), args.revision, args.request_id)
        else:
            runs = json.loads(args.runs.read_text(encoding="utf-8"))
            result = select_pages_run(runs, title=args.title)
            if result is None:
                return 2
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
