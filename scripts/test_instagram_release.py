import copy
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import instagram_release as release
import instagram_autopublish as policy
import update_menu

NOW = datetime.fromisoformat("2026-12-03T09:00:00+08:00")
EXPECTED = {
    "「悶絕」鹽燒厚切黑鮪吞拿魚鮫拖羅": 34, "炙燒焦糖鵝肝": 17,
    "碳烤雞頸肉海苔包配柚子胡椒": 12, "赤鯥雙味（炙燒・醬烤）": 17,
    "梳乎厘焦糖醬芭菲": 38, "周打蜆肉烏冬": 36, "寒鰤魚": 17,
    "寒鰤魚配柚子醋啫喱拌麻油蘿蔔蓉": 22, "寒鰤魚腩": 17, "柚子胡椒炸軟殼蝦天婦羅": 25,
}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.document, self.pages = release.fixture_document()
        self.menu = policy.read_json(policy.MENU_PATH)
        self.promotions = policy.read_json(policy.PROMOTIONS_PATH)
        self.config = policy.read_json(policy.POLICY_PATH)
        # This fixture still tests a fresh release after the campaign exists.
        self.menu["categories"].pop("期間限定・冬日拖羅祭・2026-12-02", None)
        self.promotions["promotions"] = [
            p for p in self.promotions["promotions"] if p["category"] != "期間限定・冬日拖羅祭・2026-12-02"
        ]

    def calculate(self, *, promotions=None, config=None):
        return policy.evaluate_candidates(self.document, promotions or self.promotions,
                                          self.menu, config or self.config, as_of=NOW,
                                          instagram_fetcher=self.pages.__getitem__)

    def test_real_campaign_union_is_exact_traceable_and_repeatable(self):
        result = self.calculate()
        [campaign] = result["preview"]["eligiblePromotions"]
        self.assertEqual({i["name"]: i["price"] for i in campaign["items"]}, EXPECTED)
        self.assertEqual((campaign["startDate"], campaign["endDate"], campaign["branchScope"], campaign["supplyCondition"]),
                         ("2026-12-02", None, "all-hk", "until-sold-out"))
        self.assertEqual(len(campaign["sourceUrls"]), 2)
        self.assertEqual(result["preview"]["reasonCounts"], {"duplicate_candidate_name": 6})
        for row in campaign["items"]:
            self.assertIn("currencyInference", row["verificationEvidence"])
            self.assertIn("authorEvidence", row["verificationEvidence"])
            self.assertIn("全線分店", row["saleEvidence"]["branchText"])
        self.document["posts"].reverse()
        self.assertEqual(result, self.calculate())
        self.assertFalse(self.calculate(promotions=result["nextPromotions"])["diff"]["wouldChangePromotions"])

    def test_wrong_price_changed_source_and_branches_cannot_pass(self):
        self.document["posts"][0]["items"][0]["priceText"] = "$340"
        result = self.calculate()
        self.assertFalse(any(row["decision"] == "eligible" and row.get("price") == 340
                             for row in result["preview"]["decisions"]))
        url = self.document["posts"][0]["url"]
        self.pages[url] = self.pages[url].replace("於全線分店有售", "只限指定分店")
        result = self.calculate()
        self.assertIn("source_fingerprint_changed_since_scan", result["preview"]["reasonCounts"])
        self.assertIn("campaign_product_has_unverified_parallel_evidence", result["preview"]["reasonCounts"])

    def test_conflicting_independently_reproduced_prices_cannot_win_by_order(self):
        url = self.document["posts"][1]["url"]
        live = self.pages[url].replace("$34", "$35")
        self.pages[url] = live
        post, err = policy.build_live_snapshot({"url": url}, as_of=NOW, instagram_fetcher=self.pages.__getitem__)
        self.assertIsNone(err)
        post["observedAt"] = self.document["posts"][1]["observedAt"]
        self.document["posts"][1] = post
        result = self.calculate()
        self.assertEqual(result["preview"]["reasonCounts"]["conflicting_product_evidence"], 2)
        self.assertEqual(result["preview"]["summary"]["eligibleItems"], 9)

    def test_existing_menu_keeps_stable_id_and_price(self):
        category = next(iter(self.menu["categories"]))
        original = {"id": "customer_saved_goose", "name": "炙燒焦糖鵝肝", "price": 17}
        self.menu["categories"][category].append(original)
        result = self.calculate()
        self.assertEqual(result["preview"]["summary"]["eligibleItems"], 9)
        rendered = release.render_menu(self.menu, result["nextPromotions"], NOW.date())
        found = [row for rows in rendered["categories"].values() for row in rows if row["name"] == original["name"]]
        self.assertEqual(found, [original])

    def test_campaign_limit_and_incomplete_discovery_fail_closed(self):
        config = {**self.config, "maximumItemsPerCampaign": 9}
        self.assertTrue(self.calculate(config=config)["preview"]["summary"]["batchChangeLimitExceeded"])
        self.document["discoveryComplete"] = False
        self.document["postDiscoveryStatus"] = "partial"
        self.assertFalse(self.calculate()["diff"]["wouldChangePromotions"])

    def test_revalidation_outage_change_withdrawal_and_expiry(self):
        next_promotions = self.calculate()["nextPromotions"]
        original = copy.deepcopy(next_promotions)
        def unavailable(_):
            raise TimeoutError()
        reports = release.revalidate(next_promotions, NOW, unavailable)
        self.assertEqual({r["status"] for r in reports}, {"source-unavailable-retained"})
        self.assertEqual(next_promotions, original)
        self.assertEqual({r["status"] for r in release.revalidate(next_promotions, NOW, self.pages.__getitem__)},
                         {"evidence-unchanged-stock-not-proven"})
        changed = {url: page.replace("$34", "$35") for url, page in self.pages.items()}
        self.assertEqual({r["status"] for r in release.revalidate(next_promotions, NOW, changed.__getitem__)},
                         {"evidence-changed-review-required"})
        campaign = next_promotions["promotions"][-1]
        campaign["items"][0]["withdrawal"] = {"effectiveDate": "2026-12-04", "sourceUrl": campaign["sourceUrls"][0],
                                              "reason": "Reviewed official withdrawal (fixture)"}
        update_menu.validate_promotion_data(next_promotions)
        before = release.render_menu(self.menu, next_promotions, NOW.date())
        self.assertEqual(len(before["categories"][campaign["category"]]), 10)
        after = release.render_menu(before, next_promotions, date(2026, 12, 4))
        self.assertEqual(len(after["categories"][campaign["category"]]), 9)
        campaign["endDate"] = "2026-12-04"
        expired = release.render_menu(after, next_promotions, date(2026, 12, 5))
        self.assertNotIn(campaign["category"], expired["categories"])

    def test_exact_head_ci_must_match_head_pr_event_and_success(self):
        row = {"id": 12, "head_sha": "a" * 40, "event": "pull_request",
               "conclusion": "success", "pull_requests": [{"number": 27}]}
        self.assertEqual(release.verified_ci_run({"workflow_runs": [row]}, "a" * 40, 27), 12)
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [row]}, "b" * 40, 27))
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [row]}, "a" * 40, 28))
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [{**row, "conclusion": "failure"}]}, "a" * 40, 27))

    def test_failed_deploy_and_tamper_preserve_previous_then_can_rollback(self):
        result = self.calculate()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "base"
            live = root / "next"
            pointer = root / "current.json"
            baseline = {**result, "nextPromotions": self.promotions}
            release.write_bundle(old, baseline, as_of=NOW, source_head="input", base_head="base")
            release.write_bundle(live, result, as_of=NOW, source_head="input", base_head="base")
            old_digest = release.verify_bundle(old)
            new_digest = release.verify_bundle(live)
            release.activate_staging(old, pointer, expected=old_digest, health_probe=lambda _: True)
            with self.assertRaisesRegex(RuntimeError, "previous deployment retained"):
                release.activate_staging(live, pointer, expected=new_digest, health_probe=lambda _: False)
            self.assertEqual(policy.read_json(pointer)["auditSha256"], old_digest)
            release.activate_staging(live, pointer, expected=new_digest, health_probe=lambda _: True)
            self.assertEqual(policy.read_json(pointer)["auditSha256"], new_digest)
            release.activate_staging(old, pointer, expected=old_digest, health_probe=lambda _: True)
            self.assertEqual(policy.read_json(pointer)["auditSha256"], old_digest)
            (live / "menu.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "changed after validation"):
                release.activate_staging(live, pointer, expected=new_digest, health_probe=lambda _: True)

    def test_rollback_restores_tracked_baseline_and_rejects_subsequent_edits(self):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=release.ROOT, text=True).strip()
        result = self.calculate()
        with tempfile.TemporaryDirectory() as folder:
            released = Path(folder) / "release"
            restored = Path(folder) / "rollback"
            release.write_bundle(released, result, as_of=NOW, source_head="candidate", base_head=head)
            release.prepare_rollback(restored, head, current_bundle=released)
            for path in release.ARTIFACTS[:-1]:
                self.assertEqual((restored / path).read_bytes(),
                                 subprocess.check_output(["git", "show", f"{head}:{path}"], cwd=release.ROOT))
            audit = policy.read_json(restored / release.ARTIFACTS[-1])
            self.assertEqual(audit["operation"], "rollback")
            (released / "menu.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "changed after validation"):
                release.prepare_rollback(Path(folder) / "blocked", head, current_bundle=released)

    def test_production_gate_stays_closed_even_with_environment_override(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [sys.executable, str(release.ROOT / "scripts/instagram_release.py"), "rollback",
                 "--output", folder, "--base-head", "a" * 40], capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("policy_production_flag_disabled", result.stderr)
            self.assertEqual(list(Path(folder).iterdir()), [])
