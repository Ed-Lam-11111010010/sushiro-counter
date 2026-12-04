"""Offline tests for the local-to-GitHub Instagram review bridge."""
import copy
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_instagram_bridge as bridge


class BridgeUnitTests(unittest.TestCase):
    def setUp(self):
        recent = datetime.now(bridge.HONG_KONG_TZ).date().isoformat()
        self.post = {
            "postId": "TEST123", "url": "https://www.instagram.com/p/TEST123/",
            "contentFingerprint": "a" * 64, "publishedAt": recent,
            "extractionMethod": "public-html-meta-caption",
            "authorEvidence": {"account": "sushiro.hk", "confidence": "high"},
            "requiresReview": True, "reviewStatus": "review-only",
            "verificationStatus": "unverified", "status": "needs_review",
            "items": [{"id": "candidate_1", "name": "test sushi",
                       "priceText": "$17", "verificationStatus": "unverified"}],
        }
        self.candidate = {
            "schemaVersion": 1, "account": "sushiro.hk", "requiresReview": True,
            "profileFetchStatus": "success", "postDiscoveryStatus": "found",
            "sourceStatus": "posts_found", "posts": [self.post],
        }
        self.report = {
            **self.candidate, "discoveryComplete": False, "sourceStatus": "partial",
            "postDiscoveryStatus": "partial", "sourceFailures": ["public-search-rss"],
            "attempt": {"verifiedPublicPostIds": ["TEST123"], "linksDiscovered": 2,
                        "postsAttempted": 2, "previousCompleteCheckpoint": "prior",
                        "completeCheckpoint": "prior"},
        }
        self.preview = {
            "dryRunOnly": True, "productionAutoPublishEnabled": False,
            "summary": {"candidateItems": 1, "eligibleItems": 0, "quarantinedItems": 1},
        }
        self.events = []
        self.write_report = True

    def simulated_command(self, *argv, **kwargs):
        self.events.append(argv)
        output = ""
        if argv[:3] == ("git", "remote", "get-url"):
            output = bridge.REMOTE
        if argv[:2] == ("git", "branch"):
            output = bridge.BASE
        if len(argv) > 1 and argv[1] == "scripts/detect_instagram_menu.py":
            bridge.atomic_json(Path(argv[argv.index("--output") + 1]), self.candidate)
            if self.write_report:
                bridge.atomic_json(Path(argv[argv.index("--report") + 1]), self.report)
        if len(argv) > 1 and argv[1] == "scripts/instagram_autopublish.py":
            bridge.atomic_json(Path(argv[argv.index("--preview") + 1]), self.preview)
            bridge.atomic_json(Path(argv[argv.index("--diff") + 1]), {})
        return subprocess.CompletedProcess(argv, 0, output, "")

    def run_bridge(self, state, *, submit=False):
        with patch.object(bridge, "require_executables"), patch.object(
            bridge, "command", side_effect=self.simulated_command
        ):
            return bridge.execute(state, submit=submit, repo_dir=Path("."))

    def test_partial_scan_previews_directly_verified_posts(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            result = self.run_bridge(state)
            self.assertEqual(result["status"], "preview-ready")
            self.assertEqual(result["candidateItems"], 1)
            self.assertFalse(result["discoveryComplete"])
            self.assertEqual(result["completeCheckpoint"], result["previousCompleteCheckpoint"])
            for name in ("scan_runs.jsonl", "latest_scan_report.json", "latest_review_candidates.json",
                         "latest_autopublish_preview.json", "latest_autopublish_diff.json"):
                self.assertTrue((state / name).is_file(), name)
            self.assertFalse(any(cmd[0] == "gh" for cmd in self.events))

    def test_missing_fresh_report_cannot_use_prior_report(self):
        self.write_report = False
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            old = state / "latest_scan_report.json"
            bridge.atomic_json(old, {"old": True})
            with self.assertRaisesRegex(RuntimeError, "without writing this attempt"):
                self.run_bridge(state, submit=True)
            self.assertEqual(bridge.read_json(old), {"old": True})
            self.assertFalse(any(cmd[0] == "gh" for cmd in self.events))

    def test_partial_scan_never_submits_stale_or_unattributed_posts(self):
        historical = copy.deepcopy(self.post)
        today = datetime.now(bridge.HONG_KONG_TZ).date()
        historical["publishedAt"] = (today - timedelta(days=8)).isoformat()
        self.assertEqual(bridge.select_candidates(self.report, {"posts": [historical]}, today=today)["posts"], [])
        self.post["authorEvidence"] = None
        with tempfile.TemporaryDirectory() as folder:
            result = self.run_bridge(Path(folder), submit=True)
            self.assertEqual(result["status"], "source-incomplete")
            self.assertFalse(any(cmd[0] == "gh" for cmd in self.events))

    def test_partial_scan_submits_draft_only(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bridge, "review_refs", return_value={bridge.BASE: "BASE_SHA"}
        ), patch.object(bridge, "review_history", return_value={}), patch.object(
            bridge, "ref_document", return_value={"posts": []}
        ), patch.object(
            bridge, "push_candidate_branch"
        ) as push, patch.object(bridge, "existing_pr", return_value={
            "state": "OPEN", "isDraft": True, "url": "https://github.com/example/pull/99",
        }):
            state = Path(folder)
            result = self.run_bridge(state, submit=True)
            self.assertTrue(result["submitted"])
            self.assertFalse(push.call_args.args[-1]["discoveryComplete"])
            [request] = [cmd for cmd in self.events if cmd[:3] == ("gh", "pr", "create")]
            self.assertIn("--draft", request)
            self.assertEqual(request[request.index("--base") + 1], bridge.BASE)
            self.assertTrue((state / "last_submitted.json").is_file())

    def test_duplicate_in_prior_review_skips_push_even_if_report_changes(self):
        previous = copy.deepcopy(self.candidate)
        previous["posts"][0]["contentFingerprint"] = "c" * 64
        previous["posts"][0]["observedAt"] = "old"
        for status in ("OPEN", "CLOSED"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder, patch.object(
                bridge, "review_refs", return_value={bridge.BASE: "base"}
            ), patch.object(bridge, "review_history", return_value={"automation/instagram-local-old": {
                "state": status, "headRefOid": "old", "url": "https://github.com/example/pull/42",
            }}), patch.object(
                bridge, "ref_document", side_effect=lambda repo, sha: previous if sha == "old" else {"posts": []}
            ), patch.object(bridge, "push_candidate_branch") as push, patch.object(
                bridge, "existing_pr", return_value={"state": status, "url": "https://github.com/example/pull/42"}
            ):
                result = self.run_bridge(Path(folder), submit=True)
                self.assertEqual(result["status"], "already-reviewed-or-submitted")
                self.assertEqual(result["prUrls"], ["https://github.com/example/pull/42"])
                push.assert_not_called()

    def test_review_signature_changes_on_item_edit(self):
        initial = bridge.post_signature(self.post)
        self.post["items"][0]["priceText"] = "$22"
        self.assertNotEqual(initial, bridge.post_signature(self.post))

    def test_unexpected_auto_publish_mode_is_rejected(self):
        self.preview["productionAutoPublishEnabled"] = True
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(RuntimeError, "Unexpected publishing mode"):
                self.run_bridge(Path(folder))

    def test_review_validation_rejects_manual_and_unverified_authorship(self):
        bridge.validate_review_submission(self.report)
        self.post["extractionMethod"] = "manual-source"
        with self.assertRaisesRegex(ValueError, "directly verified public"):
            bridge.validate_review_submission(self.report)


@unittest.skipUnless(os.name == "nt", "Windows PowerShell launcher")
class ScheduledLauncherTests(unittest.TestCase):
    def test_launch_failure_creates_diagnostic_log_and_nonzero_exit(self):
        launcher = Path(__file__).with_name("run_windows_instagram_task.ps1")
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state with spaces"
            process = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                 "-ExecutionPolicy", "RemoteSigned", "-File", str(launcher),
                 "-PythonExe", str(state / "missing.exe"), "-StateDir", str(state), "-DryRun"],
                capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(process.returncode, 1)
            log = (state / "scheduler.log").read_text(encoding="utf-8-sig")
            self.assertIn("start;", log)
            self.assertIn("launch failed:", log)
            self.assertFalse((state / "scan_runs.jsonl").exists())


class LockRecoveryTests(unittest.TestCase):
    def test_legacy_marker_and_persistent_os_file_do_not_block(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "scan.lock").write_text("999999", encoding="utf-8")
            (directory / "scan.v2.lock").touch()
            with bridge.exclusive_lock(directory):
                self.assertTrue((directory / "scan.v2.lock").exists())
            with bridge.exclusive_lock(directory):
                pass
            self.assertTrue((directory / "scan.lock").exists())

    def test_live_process_blocks_and_forced_exit_releases_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            code = (
                "import sys,time; from pathlib import Path; "
                "sys.path.insert(0,sys.argv[1]); import local_instagram_bridge as b\n"
                "with b.exclusive_lock(Path(sys.argv[2])):\n"
                " print('LOCKED',flush=True)\n"
                " time.sleep(90)\n"
            )
            process = subprocess.Popen(
                [sys.executable, "-c", code, str(Path(bridge.__file__).parent), folder],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(process.stdout.readline().strip(), "LOCKED")
                with self.assertRaisesRegex(RuntimeError, "Another scanner holds"):
                    with bridge.exclusive_lock(directory):
                        self.fail("Two processes acquired one lock")
            finally:
                process.kill()
                process.communicate(timeout=10)
            with bridge.exclusive_lock(directory):
                pass

    def test_exception_releases_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with self.assertRaisesRegex(ValueError, "test failure"):
                with bridge.exclusive_lock(directory):
                    raise ValueError("test failure")
            with bridge.exclusive_lock(directory):
                pass

    def test_run_history_records_incomplete_scan(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            bridge.record_run(directory, {"status": "source-incomplete", "submitted": False})
            bridge.record_run(directory, {"status": "failed", "errorType": "RuntimeError"})
            rows = [json.loads(line) for line in (directory / "scan_runs.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["status"] for row in rows], ["source-incomplete", "failed"])
            self.assertTrue(all(row["timestamp"] for row in rows))


if __name__ == "__main__":
    unittest.main()
