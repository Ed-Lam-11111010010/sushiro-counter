from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from functools import partial

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pages_release as pages


ROOT = Path(__file__).resolve().parents[1]
REVISION = "a" * 40


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class PagesReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.served_root = self.root / "served"
        for asset in pages.ASSETS:
            destination = self.root / asset
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / asset, destination)
            served = self.served_root / asset
            served.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / asset, served)
        handler = partial(QuietHandler, directory=str(self.served_root))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()
        self.temp.cleanup()

    def serve_manifest(self):
        pages.write_manifest(self.root, REVISION)
        shutil.copyfile(self.root / pages.MANIFEST, self.served_root / pages.MANIFEST)

    def test_real_loopback_pages_readback_matches_revision_and_all_assets(self):
        manifest = pages.write_manifest(self.root, REVISION)
        shutil.copyfile(self.root / pages.MANIFEST, self.served_root / pages.MANIFEST)
        self.assertEqual(manifest["revision"], REVISION)
        result = pages.verify_deployment(self.url, REVISION, self.root)
        self.assertEqual(result["revision"], REVISION)
        self.assertEqual(set(result["sha256"]), set(pages.ASSETS))
        self.assertTrue((self.root / pages.MANIFEST).exists())

    def test_wrong_served_revision_and_changed_asset_fail_readback(self):
        self.serve_manifest()
        stale = json.loads((self.served_root / pages.MANIFEST).read_text(encoding="utf-8"))
        stale["revision"] = "c" * 40
        (self.served_root / pages.MANIFEST).write_text(json.dumps(stale), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "readback failed"):
            pages.verify_deployment(self.url, REVISION, self.root)

        self.serve_manifest()
        with (self.served_root / "menu.json").open("ab") as menu:
            menu.write(b" ")
        with self.assertRaisesRegex(RuntimeError, "readback failed"):
            pages.verify_deployment(self.url, REVISION, self.root)

    def test_failed_deployment_receipt_stays_failed_and_retry_is_distinct(self):
        failed = pages.deployment_receipt(REVISION, "official-1", "failure", "skipped", None)
        self.assertEqual(failed["status"], "failed")
        with self.assertRaisesRegex(RuntimeError, "did not succeed"):
            pages.verify_receipt(failed, REVISION, "official-1")

        self.serve_manifest()
        readback = pages.verify_deployment(self.url, REVISION, self.root)
        readback["verifiedUrl"] = "https://pages.example.com/"
        stale_master = pages.deployment_receipt(
            REVISION, "official-stale-master", "success", "success", readback,
            master_outcome="failure",
        )
        self.assertEqual(stale_master["status"], "failed")
        with self.assertRaises(RuntimeError):
            pages.verify_receipt(stale_master, REVISION, "official-stale-master")
        stale_master["status"] = "verified"
        with self.assertRaises(RuntimeError):
            pages.verify_receipt(stale_master, REVISION, "official-stale-master")
        retried = pages.deployment_receipt(REVISION, "official-2", "success", "success", readback)
        self.assertEqual(pages.verify_receipt(retried, REVISION, "official-2")["status"], "verified")
        self.assertNotEqual(pages.artifact_name(42, 1, "pages-deployment"),
                            pages.artifact_name(42, 2, "pages-deployment"))

    def test_receipt_is_bound_to_revision_request_id_and_https_readback(self):
        self.serve_manifest()
        readback = pages.verify_deployment(self.url, REVISION, self.root)
        readback["verifiedUrl"] = "https://pages.example.com/"
        verified = pages.deployment_receipt(REVISION, "official-3", "success", "success", readback)
        self.assertEqual(verified["deploymentConclusion"], "success")
        with self.assertRaisesRegex(ValueError, "does not match"):
            pages.verify_receipt(verified, "b" * 40, "official-3")
        verified["readback"]["verifiedUrl"] = "http://pages.example.com/"
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            pages.verify_receipt(verified, REVISION, "official-3")

    def test_pr13_pages_waiter_receipt_fields_remain_compatible(self):
        self.serve_manifest()
        readback = pages.verify_deployment(self.url, REVISION, self.root)
        readback["verifiedUrl"] = "https://pages.example.com/"
        receipt = pages.deployment_receipt(REVISION, "instagram-13", "success", "success", readback)
        self.assertEqual(receipt["schemaVersion"], 1)
        self.assertEqual(receipt["requestId"], "instagram-13")
        self.assertEqual(receipt["expectedRevision"], REVISION)
        self.assertEqual(receipt["status"], "verified")
        self.assertEqual(receipt["deploymentConclusion"], "success")
        self.assertEqual(receipt["readback"]["revision"], REVISION)
        self.assertEqual(set(receipt["readback"]["sha256"]), set(pages.ASSETS))
        self.assertEqual(pages.verify_receipt(receipt, REVISION, "instagram-13"), receipt)

        incompatible = dict(receipt)
        incompatible.pop("deploymentConclusion")
        with self.assertRaises(RuntimeError):
            pages.verify_receipt(incompatible, REVISION, "instagram-13")

    def test_run_attempt_and_pages_dispatch_are_exact_and_unique(self):
        self.assertEqual(pages.artifact_name(42, 3, "sushiro-pages"), "sushiro-pages-42-3")
        runs = [
            {"databaseId": 1, "event": "push", "displayTitle": "Sushiro Pages", "createdAt": "2026-12-01"},
            {"databaseId": 2, "event": "workflow_dispatch", "displayTitle": "Sushiro Pages exact", "createdAt": "2026-12-02"},
        ]
        self.assertEqual(pages.select_pages_run(runs, title="Sushiro Pages exact")["databaseId"], 2)
        self.assertIsNone(pages.select_pages_run(runs, title="wrong"))
        deployment = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        updater = (ROOT / ".github/workflows/update-menu.yml").read_text(encoding="utf-8")
        self.assertIn("sushiro-pages-${{ github.run_id }}-${{ github.run_attempt }}", deployment)
        self.assertIn("pages-deployment-${{ github.run_id }}-${{ github.run_attempt }}", deployment)
        self.assertIn("artifact_name: sushiro-pages-${{ github.run_id }}-${{ github.run_attempt }}", deployment)
        self.assertIn("pages_release.py verify --root . --revision", deployment)
        self.assertIn("id: freshness", deployment)
        self.assertIn("--master-outcome \"$MASTER_OUTCOME\"", deployment)
        self.assertIn("gh workflow run deploy.yml --ref master -f expected_sha", updater)
        self.assertIn("pages_release.py verify-receipt", updater)
        self.assertIn("queue: max", updater)
        self.assertIn("queue: max", deployment)

    def test_http_pages_readback_is_restricted_to_local_staging(self):
        self.serve_manifest()
        with self.assertRaisesRegex(ValueError, "loopback staging"):
            pages.verify_deployment("http://pages.example.com/", REVISION, self.root)


if __name__ == "__main__":
    unittest.main()
