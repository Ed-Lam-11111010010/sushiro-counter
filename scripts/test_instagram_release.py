import copy
import html
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import instagram_release as release
import instagram_autopublish as policy
import instagram_candidate_queue as candidate_queue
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
        self.assertGreater(result["preview"]["reasonCounts"].get("branch_scope_unknown_or_restricted", 0), 0)
        self.assertFalse(any(row["decision"] == "eligible" and row.get("sourcePostUrl") == url
                             for row in result["preview"]["decisions"]))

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
        partial = self.calculate()
        self.assertFalse(partial["preview"]["sourceReport"]["discoveryComplete"])
        self.assertEqual(partial["preview"]["summary"]["eligibleItems"], 10)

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

    def test_pr27_pr28_queue_processes_both_and_never_duplicates_the_scallop(self):
        fixture = policy.read_json(release.ROOT / "scripts/fixtures/instagram-pr27-pr28-queue.json")
        cases = fixture["cases"]
        api_rows = []
        for case in cases:
            api_rows.append({
                "number": case["pullRequest"], "state": "open", "draft": True,
                "created_at": case["createdAt"],
                "user": {"login": "Ed-Lam-11111010010"},
                "head": {"sha": case["headSha"], "ref": f"automation/instagram-local-{case['pullRequest']}",
                         "repo": {"full_name": "Ed-Lam-11111010010/sushiro-counter"}},
                "base": {"ref": "experiment/instagram-auto-publish-plan-b"},
            })
        ordered = candidate_queue.eligible_pull_requests(
            [api_rows[1], api_rows[0]], repository="Ed-Lam-11111010010/sushiro-counter",
            owner="Ed-Lam-11111010010", base="experiment/instagram-auto-publish-plan-b",
        )
        self.assertEqual([row["number"] for row in ordered], [27, 28])

        winter, winter_pages = release.fixture_document()
        scallop_case = next(case for case in cases if case["pullRequest"] == 28)
        scallop_document = scallop_case["candidateDocument"]
        scallop_post = scallop_document["posts"][0]
        caption = scallop_post["caption"]
        metadata = {
            "og:description": caption,
            "og:url": scallop_post["url"],
            "author": "sushiro.hk",
            "article:published_time": "2026-12-02T09:00:00+08:00",
        }
        page = "".join(
            f'<meta property="{key}" content="{html.escape(value, quote=True)}">'
            for key, value in metadata.items()
        )
        documents = candidate_queue.merge_candidate_documents([
            {"pullRequest": 28, "headSha": scallop_case["headSha"], "createdAt": scallop_case["createdAt"],
             "document": scallop_document},
            {"pullRequest": 27, "headSha": cases[0]["headSha"], "createdAt": cases[0]["createdAt"],
             "document": winter},
        ])
        pages = {**winter_pages, scallop_post["url"]: page}
        result = policy.evaluate_candidates(
            documents, self.promotions, self.menu, self.config, as_of=NOW,
            instagram_fetcher=pages.__getitem__,
        )
        campaign = next(row for row in result["nextPromotions"]["promotions"]
                        if "冬日拖羅祭" in row["category"])
        self.assertEqual(len(campaign["items"]), 10)
        self.assertEqual({item["name"]: item["price"] for item in campaign["items"]}, EXPECTED)
        scallop_rows = [item for row in result["nextPromotions"]["promotions"] for item in row["items"]
                        if item["name"] == scallop_case["expectedName"]]
        self.assertEqual(len(scallop_rows), 1)
        self.assertEqual(scallop_rows[0]["price"], 17)
        scallop_decisions = [row for row in result["preview"]["decisions"]
                             if row.get("postId") == scallop_case["expectedPostId"]]
        self.assertTrue(scallop_decisions)
        self.assertFalse(any(row["decision"] == "eligible" for row in scallop_decisions))
        self.assertTrue(any("protected_pr_10_candidate" in row["reasons"] for row in scallop_decisions))
        self.assertTrue(any("branch_scope_unknown_or_restricted" in row["reasons"] for row in scallop_decisions))
        self.assertTrue(any("duplicate_verified_item" in row["reasons"] for row in scallop_decisions))
        self.assertEqual(result["diff"]["removedPromotionIds"], [])
        self.assertEqual(len({item["id"] for row in result["nextPromotions"]["promotions"]
                              for item in row["items"]}),
                         sum(len(row["items"]) for row in result["nextPromotions"]["promotions"]))

        winter_ids = {row["postId"] for row in winter["posts"]}
        winter_decisions = [row for row in result["preview"]["decisions"] if row.get("postId") in winter_ids]
        self.assertEqual(sum(row.get("decision") == "eligible" for row in winter_decisions), 10)

        per_winter = {
            "summary": {"candidateItems": 10, "eligibleItems": 10, "quarantinedItems": 0},
            "sourceReport": {"discoveryComplete": True, "postCount": 2},
            "decisions": winter_decisions,
        }
        receipt = candidate_queue.receipt_from_preview(
            per_winter, pr_number=27, candidate_head=cases[0]["headSha"], base_head="a" * 40,
            policy_version=self.config["policyVersion"], processed_at=NOW,
        )
        comment = candidate_queue.format_receipt_comment(receipt)
        comment_id, stored = candidate_queue.latest_receipt([[{
            "id": 900, "updated_at": NOW.isoformat(), "body": comment,
            "user": {"login": "candidate-author"},
        }, {
            "id": 901, "updated_at": NOW.isoformat(), "body": comment,
            "user": {"login": "github-actions[bot]"},
        }]])
        self.assertEqual(comment_id, 901)
        self.assertEqual(stored, receipt)
        self.assertTrue(candidate_queue.receipt_is_fresh(
            stored, candidate_head=cases[0]["headSha"], base_head="a" * 40,
            policy_version=self.config["policyVersion"], now=NOW + timedelta(hours=19),
        ))
        self.assertFalse(candidate_queue.receipt_is_fresh(
            {**stored, "evidenceSha256": ""}, candidate_head=cases[0]["headSha"],
            base_head="a" * 40, policy_version=self.config["policyVersion"], now=NOW + timedelta(hours=1),
        ))
        edited_caption_preview = copy.deepcopy(per_winter)
        edited_caption_preview["decisions"][0]["contentFingerprint"] = "e" * 64
        changed_receipt = candidate_queue.receipt_from_preview(
            edited_caption_preview, pr_number=27, candidate_head=cases[0]["headSha"],
            base_head="a" * 40, policy_version=self.config["policyVersion"], processed_at=NOW,
        )
        self.assertNotEqual(changed_receipt["evidenceSha256"], stored["evidenceSha256"])
        failed_receipt = candidate_queue.receipt_from_preview(
            {"summary": {}, "sourceReport": {}, "decisions": []}, pr_number=27,
            candidate_head=cases[0]["headSha"], base_head="a" * 40,
            policy_version=self.config["policyVersion"], processed_at=NOW, failed=True,
        )
        self.assertFalse(candidate_queue.receipt_is_fresh(
            failed_receipt, candidate_head=cases[0]["headSha"], base_head="a" * 40,
            policy_version=self.config["policyVersion"], now=NOW + timedelta(minutes=1),
        ))
        self.assertFalse(candidate_queue.receipt_is_fresh(
            stored, candidate_head=cases[0]["headSha"], base_head="b" * 40,
            policy_version=self.config["policyVersion"], now=NOW + timedelta(hours=1),
        ))
        self.assertFalse(candidate_queue.receipt_is_fresh(
            stored, candidate_head=cases[0]["headSha"], base_head="a" * 40,
            policy_version=self.config["policyVersion"], now=NOW + timedelta(hours=21),
        ))
        duplicate_post = copy.deepcopy(winter["posts"][0])
        duplicate_post["observedAt"] = "2026-12-03T08:59:00+08:00"
        duplicate_post["contentFingerprint"] = "d" * 64
        duplicate_id = duplicate_post["postId"]
        merged_duplicates = candidate_queue.merge_candidate_documents([
            {"pullRequest": 27, "headSha": cases[0]["headSha"], "createdAt": cases[0]["createdAt"],
             "document": winter},
            {"pullRequest": 28, "headSha": cases[1]["headSha"], "createdAt": cases[1]["createdAt"],
             "document": {**winter, "discoveryComplete": False,
                          "posts": [duplicate_post]}},
        ])
        self.assertEqual(len(merged_duplicates["posts"]), len(winter["posts"]))
        selected_duplicate = next(row for row in merged_duplicates["posts"] if row["postId"] == duplicate_id)
        self.assertEqual(selected_duplicate["contentFingerprint"], "d" * 64)
        self.assertFalse(merged_duplicates["discoveryComplete"])
        self.assertEqual(len(merged_duplicates["candidatePullRequests"]), 2)

    def test_partial_discovery_refreshes_current_price_and_never_withdraws_missing_items(self):
        document = copy.deepcopy(self.document)
        document["discoveryComplete"] = False
        document["postDiscoveryStatus"] = "partial"
        document["profileFetchStatus"] = "partial"
        document["sourceStatus"] = "partial"
        target = "「悶絕」鹽燒厚切黑鮪吞拿魚鮫拖羅"
        candidate_post = next(post for post in document["posts"]
                              if any(item["name"] == target for item in post["items"]))
        candidate_post["contentFingerprint"] = "f" * 64
        candidate_post["observedAt"] = "2026-11-28T00:00:00+08:00"
        stale_item = next(item for item in candidate_post["items"] if item["name"] == target)
        stale_item.update(price=35, priceText="$35", priceEvidenceQuote="$35")
        existing = self.calculate()["nextPromotions"]
        result = policy.evaluate_candidates(document, existing, self.menu, self.config, as_of=NOW,
                                            instagram_fetcher=self.pages.__getitem__)
        current = next(row for row in result["preview"]["decisions"] if row.get("itemName") == target)
        self.assertEqual(result["preview"]["sourceReport"]["discoveryComplete"], False)
        self.assertEqual(current["decision"], "eligible")
        self.assertEqual(current["price"], 34)
        self.assertTrue(current["candidateEvidenceRefreshed"])
        self.assertNotEqual(current["price"], stale_item["price"])
        retained = next(row for row in result["nextPromotions"]["promotions"]
                        if "冬日拖羅祭" in row["category"])
        self.assertEqual(len(retained["items"]), 10)
        self.assertEqual({item["name"]: item["price"] for item in retained["items"]}, EXPECTED)
        self.assertEqual(result["diff"]["removedPromotionIds"], [])

    def test_repeated_announcement_appends_campaign_item_and_conflicting_price_is_quarantined(self):
        initial = self.calculate()
        original = next(row for row in initial["nextPromotions"]["promotions"] if "冬日拖羅祭" in row["category"])
        original_items = copy.deepcopy(original["items"])
        original_ids = {item["name"]: item["id"] for item in original_items}
        original_prices = {item["name"]: item["price"] for item in original_items}
        fixture = policy.read_json(release.PR27)
        footer = fixture["posts"][0]["footer"]
        name = "冬日蟹肉茶碗蒸"

        def announcement(post_id: str, price: int) -> tuple[dict, str]:
            url = f"https://www.instagram.com/p/{post_id}/"
            caption = f"🍣{name}｜${price} {footer}"
            metadata = {"og:description": caption, "og:url": url, "author": "sushiro.hk",
                        "article:published_time": "2026-12-03T10:00:00+08:00"}
            post = policy.detector.make_candidate(url, metadata, today=NOW.date())
            post["observedAt"] = NOW.isoformat()
            page = "".join(f'<meta property="{key}" content="{html.escape(value, quote=True)}">'
                           for key, value in metadata.items())
            return post, page

        post, page = announcement("DgIncremental19", 19)
        document = {"schemaVersion": 1, "account": "sushiro.hk", "requiresReview": True,
                    "postDiscoveryStatus": "found", "profileFetchStatus": "success", "sourceStatus": "posts_found",
                    "discoveryCoverage": "public-html-best-effort-not-exhaustive", "discoveryComplete": True,
                    "posts": [post]}
        pages = {**self.pages, post["url"]: page}
        limited_policy = {**self.config, "maximumItemsPerCampaign": 10}
        over_limit = policy.evaluate_candidates(
            document, initial["nextPromotions"], self.menu, limited_policy,
            as_of=NOW, instagram_fetcher=pages.__getitem__,
        )
        self.assertTrue(over_limit["preview"]["summary"]["batchChangeLimitExceeded"])
        self.assertFalse(over_limit["diff"]["wouldChangePromotions"])
        self.assertIn("batch_change_limit_exceeded", over_limit["preview"]["decisions"][0]["reasons"])

        extended = policy.evaluate_candidates(document, initial["nextPromotions"], self.menu, self.config,
                                              as_of=NOW, instagram_fetcher=pages.__getitem__)
        campaign = next(row for row in extended["nextPromotions"]["promotions"] if row["id"] == original["id"])
        self.assertEqual(len(campaign["items"]), 11)
        appended = next(row for row in campaign["items"] if row["name"] == name)
        self.assertEqual(appended["price"], 19)
        self.assertIn("currencyInference", appended["verificationEvidence"])
        self.assertEqual({item["name"]: item["id"] for item in campaign["items"] if item["name"] in original_ids}, original_ids)
        self.assertEqual({item["name"]: item["price"] for item in campaign["items"] if item["name"] in original_prices}, original_prices)
        self.assertEqual(campaign["items"][:10], original_items)
        self.assertIn("DgIncremental19", campaign["verificationAudit"]["sourcePostIds"])
        self.assertEqual(extended["diff"]["updatedVerifiedPromotionIds"], [original["id"]])
        self.assertEqual(extended["diff"]["removedPromotionIds"], [])

        staged_menu = release.render_menu(self.menu, extended["nextPromotions"], NOW.date())
        saved_items = {row["name"]: (row["id"], row["price"])
                       for rows in staged_menu["categories"].values() for row in rows if row["name"] in original_ids}
        self.assertEqual(saved_items, {item["name"]: (item["id"], item["price"]) for item in original_items})
        repeated = policy.evaluate_candidates(document, extended["nextPromotions"], self.menu, self.config,
                                             as_of=NOW, instagram_fetcher=pages.__getitem__)
        self.assertFalse(repeated["diff"]["wouldChangePromotions"])
        self.assertEqual(len(next(row for row in repeated["nextPromotions"]["promotions"]
                                  if row["id"] == original["id"])["items"]), 11)

        conflict_post, conflict_page = announcement("DgIncremental20", 20)
        conflicting = {**document, "posts": [conflict_post]}
        conflict_pages = {**pages, conflict_post["url"]: conflict_page}
        rejected = policy.evaluate_candidates(conflicting, extended["nextPromotions"], self.menu, self.config,
                                              as_of=NOW, instagram_fetcher=conflict_pages.__getitem__)
        decision = next(row for row in rejected["preview"]["decisions"] if row.get("itemName") == name)
        self.assertIn("verified_price_conflict", decision["reasons"])
        self.assertFalse(rejected["diff"]["wouldChangePromotions"])

    def test_release_controls_and_concurrent_master_moves_fail_closed(self):
        required = sorted(release.REQUIRED_RELEASE_CHECKS)
        protection = {"required_status_checks": {"strict": True, "contexts": required},
                      "enforce_admins": {"enabled": True}}
        self.assertEqual(release.branch_protection_findings(protection), [])
        environment = {"can_admins_bypass": False,
                       "protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "Team", "id": 7}]}],
                       "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
        self.assertEqual(release.release_control_findings(protection, environment,
                                                          {"branch_policies": [{"name": "master"}]}), [])
        missing = release.release_control_findings(None, None, None)
        self.assertIn("master_branch_protection_unavailable", missing)
        self.assertIn("instagram_release_environment_missing", missing)
        release.require_expected_head("a" * 40, "a" * 40)
        with self.assertRaisesRegex(RuntimeError, "master moved"):
            release.require_expected_head("a" * 40, "b" * 40)
        no_reviewers = copy.deepcopy(environment)
        no_reviewers["protection_rules"][0]["reviewers"] = []
        self.assertIn("instagram_release_environment_requires_reviewer",
                      release.release_control_findings(protection, no_reviewers,
                                                        {"branch_policies": [{"name": "master"}]}))
        for path in (".github/workflows/update-menu.yml", ".github/workflows/instagram-autopublish.yml",
                     ".github/workflows/deploy.yml"):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            self.assertIn("group: sushiro-menu-publish", text)
            self.assertIn("queue: max", text)
        deployment = (release.ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        self.assertGreaterEqual(deployment.count("git ls-remote origin refs/heads/master"), 2)
        self.assertIn("verify-pages --url", deployment)
        publisher_workflow = (release.ROOT / ".github/workflows/instagram-autopublish.yml").read_text(encoding="utf-8")
        revalidation_job = publisher_workflow.split("  revalidate-active-promotions:", 1)[1].split("  review-candidate-queue:", 1)[0]
        self.assertIn("contents: read", revalidation_job)
        self.assertIn("instagram_release.py revalidate", revalidation_job)
        self.assertIn("upload-artifact@v4", revalidation_job)
        self.assertNotIn("needs:", revalidation_job)
        self.assertNotIn("secrets.", revalidation_job)
        self.assertIn("schedule:", publisher_workflow)
        for path in (".github/workflows/update-menu.yml", ".github/workflows/detect-instagram-menu.yml"):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            self.assertIn("if: github.ref == 'refs/heads/master'", text)
        read_only = (release.ROOT / ".github/workflows/instagram-readonly-source-check.yml").read_text(encoding="utf-8")
        self.assertIn("contents: read", read_only)
        self.assertNotIn("contents: write", read_only)
        self.assertNotIn("secrets.", read_only)
        for path in (".github/workflows/update-menu.yml", ".github/workflows/instagram-autopublish.yml"):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            self.assertIn("SUSHIRO_RELEASE_CONTROLS_TOKEN", text)
        for path in (".github/workflows/detect-instagram-menu.yml",
                     ".github/workflows/review-local-instagram.yml",
                     ".github/workflows/instagram-readonly-source-check.yml"):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            self.assertNotIn("SUSHIRO_RELEASE_CONTROLS_TOKEN", text)

    def test_pages_readback_checks_revision_and_served_menu_and_promotion_bytes(self):
        import shutil

        self.assertEqual(release.PAGES_MANIFEST, "sushiro-deployment.json")
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            artifact = base / "artifact"
            served = base / "served"
            result = self.calculate()
            release.write_bundle(artifact, result, as_of=NOW, source_head="candidate", base_head="a" * 40)
            revision = "a" * 40
            release.write_deployment_manifest(artifact, revision)
            shutil.copytree(artifact, served)
            handler = partial(SimpleHTTPRequestHandler, directory=str(served))
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}/"
            try:
                checked = release.verify_pages_deployment(url, revision, artifact)
                self.assertEqual(checked["revision"], revision)
                self.assertEqual(checked["sha256"]["menu.json"], policy.file_digest(served / "menu.json"))
                with self.assertRaisesRegex(RuntimeError, "revision"):
                    release.verify_pages_deployment(url, "b" * 40, artifact)
                (served / "menu.json").write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "Served Pages asset differs"):
                    release.verify_pages_deployment(url, revision, artifact)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
