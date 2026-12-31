import base64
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
from unittest.mock import patch

import instagram_release as release
import instagram_autopublish as policy
import instagram_candidate_queue as candidate_queue
import pages_release
import update_menu

NOW = datetime.fromisoformat("2026-12-03T09:00:00+08:00")
EXPECTED = {
    "「悶絕」鹽燒厚切黑鮪吞拿魚鮫拖羅": 34, "炙燒焦糖鵝肝": 17,
    "碳烤雞頸肉海苔包配柚子胡椒": 12, "赤鯥雙味（炙燒・醬烤）": 17,
    "梳乎厘焦糖醬芭菲": 38, "周打蜆肉烏冬": 36, "寒鰤魚": 17,
    "寒鰤魚配柚子醋啫喱拌麻油蘿蔔蓉": 22, "寒鰤魚腩": 17, "柚子胡椒炸軟殼蝦天婦羅": 25,
}

# Live menu data changes with every automatic release, so these tests use a snapshot.
FIXTURES = Path(__file__).resolve().parent / "fixtures"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        for name, file in (("PROMOTIONS_PATH", "release-baseline-promotions.json"),
                           ("MENU_PATH", "release-baseline-menu.json")):
            patcher = patch.object(policy, name, FIXTURES / file)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.document, self.pages = release.fixture_document()
        self.menu = policy.read_json(policy.MENU_PATH)
        self.promotions = policy.read_json(policy.PROMOTIONS_PATH)
        self.config = policy.read_json(policy.POLICY_PATH)
        self.config.update({"productionEnabled": False, "killSwitch": True, "approvedPolicyVersion": None})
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

    def test_published_campaign_state_is_idempotent_and_keeps_item_ids(self):
        fresh = self.calculate()
        published_promotions = copy.deepcopy(fresh["nextPromotions"])
        published_menu = release.render_menu(self.menu, published_promotions, NOW.date())
        [published] = [row for row in published_promotions["promotions"]
                       if row["category"] == "期間限定・冬日拖羅祭・2026-12-02"]
        expected_ids = {item["name"]: item["id"] for item in published["items"]}
        expected_prices = {item["name"]: item["price"] for item in published["items"]}

        repeated = policy.evaluate_candidates(
            self.document, published_promotions, published_menu, self.config, as_of=NOW,
            instagram_fetcher=self.pages.__getitem__,
        )
        self.assertFalse(repeated["diff"]["wouldChangePromotions"])
        rerendered = release.render_menu(published_menu, repeated["nextPromotions"], NOW.date())
        self.assertEqual(rerendered["categories"][published["category"]],
                         published_menu["categories"][published["category"]])
        current = next(row for row in repeated["nextPromotions"]["promotions"] if row["id"] == published["id"])
        self.assertEqual({item["name"]: item["id"] for item in current["items"]}, expected_ids)
        self.assertEqual({item["name"]: item["price"] for item in current["items"]}, expected_prices)

    def test_unattended_mode_only_appends_fresh_evidence_to_existing_winter_campaign(self):
        candidates, pages = release.fixture_document()
        promotions = policy.read_json(policy.PROMOTIONS_PATH)
        menu = policy.read_json(policy.MENU_PATH)
        [campaign] = [row for row in promotions["promotions"] if row["id"].startswith("instagram-campaign-ea41")]
        category = campaign["category"]
        removed = campaign["items"].pop()
        menu["categories"][category] = [row for row in menu["categories"][category] if row["id"] != removed["id"]]
        result = policy.evaluate_candidates(candidates, promotions, menu, self.config, as_of=NOW,
                                            instagram_fetcher=pages.__getitem__)
        self.assertEqual(policy.unattended_addition_reasons(result, promotions), [])
        next_campaign = next(row for row in result["nextPromotions"]["promotions"] if row["id"] == campaign["id"])
        self.assertEqual(len(next_campaign["items"]), 10)
        added_id = next(item["id"] for item in next_campaign["items"]
                        if item["id"] not in {row["id"] for row in campaign["items"]})

        partial_candidates = copy.deepcopy(candidates)
        partial_candidates.update({"discoveryComplete": False, "postDiscoveryStatus": "partial"})
        partial = policy.evaluate_candidates(partial_candidates, promotions, menu, self.config, as_of=NOW,
                                             instagram_fetcher=pages.__getitem__)
        self.assertEqual(policy.unattended_addition_reasons(partial, promotions), [])
        self.assertFalse(partial["preview"]["sourceReport"]["discoveryComplete"])

        repeated_menu = release.render_menu(menu, result["nextPromotions"], NOW.date())
        repeated = policy.evaluate_candidates(candidates, result["nextPromotions"], repeated_menu, self.config,
                                              as_of=NOW, instagram_fetcher=pages.__getitem__)
        self.assertFalse(repeated["diff"]["wouldChangePromotions"])
        self.assertEqual(policy.unattended_addition_reasons(repeated, result["nextPromotions"]), [])

        new_campaign = self.calculate()
        self.assertIn("unattended_new_or_withdrawn_promotion",
                      policy.unattended_addition_reasons(new_campaign, self.promotions))
        for field, value, expected_reason in (
            ("branchScope", "restricted", "unattended_branch_or_date_evidence_uncertain"),
            ("priceEvidenceSource", "ocr", "unattended_price_evidence_ambiguous_or_ocr"),
        ):
            altered = copy.deepcopy(result)
            eligible = next(row for row in altered["preview"]["decisions"]
                            if row.get("verifiedItemId") == added_id and row.get("decision") == "eligible")
            eligible[field] = value
            self.assertIn(expected_reason, policy.unattended_addition_reasons(altered, promotions))
        price_change = copy.deepcopy(result)
        old_campaign = next(row for row in price_change["nextPromotions"]["promotions"] if row["id"] == campaign["id"])
        old_campaign["items"][0]["price"] += 1
        self.assertIn("unattended_existing_item_changed_or_removed",
                      policy.unattended_addition_reasons(price_change, promotions))

    def test_unattended_withdrawal_and_rollback_require_supervised_approval(self):
        item = {"id": "stable-item", "name": "Verified dish", "price": 17}
        campaign = {
            "id": "verified-campaign", "verificationStatus": "verified", "branchScope": "all-hk",
            "startDate": "2026-12-02", "endDate": None, "items": [item], "sourceUrls": [],
            "verificationAudit": {"sourceHistory": [], "sourcePostIds": []},
        }
        current = {"promotions": [campaign]}
        for withdraw in (True, False):
            changed = copy.deepcopy(current)
            if withdraw:
                changed["promotions"][0]["items"][0]["withdrawal"] = {
                    "effectiveDate": "2026-12-04", "sourceUrl": "https://www.instagram.com/p/example/",
                }
            else:
                changed["promotions"][0]["items"] = []
            result = {"diff": {"wouldChangePromotions": True}, "nextPromotions": changed,
                      "preview": {"decisions": []}}
            reasons = policy.unattended_addition_reasons(result, current)
            self.assertIn("unattended_withdrawal_requires_supervised_approval", reasons)

        env = os.environ.copy()
        env["SUSHIRO_INSTAGRAM_RELEASE_MODE"] = "unattended"
        with tempfile.TemporaryDirectory() as folder:
            completed = subprocess.run(
                [sys.executable, str(release.ROOT / "scripts/instagram_release.py"), "rollback",
                 "--output", str(Path(folder) / "rollback"), "--base-head", "a" * 40],
                cwd=release.ROOT, env=env, capture_output=True, text=True,
            )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("rollback_requires_supervised_approval", completed.stderr)

    def test_future_promotion_stays_out_of_rendered_menu_until_its_start_date(self):
        promotions = policy.read_json(policy.PROMOTIONS_PATH)
        menu = policy.read_json(policy.MENU_PATH)
        [campaign] = [row for row in promotions["promotions"] if row["id"].startswith("instagram-campaign-ea41")]
        campaign["startDate"] = "2026-12-05"
        menu["categories"].pop(campaign["category"], None)
        before = release.render_menu(menu, promotions, date(2026, 12, 4))
        self.assertNotIn(campaign["category"], before["categories"])
        on_start = release.render_menu(before, promotions, date(2026, 12, 5))
        self.assertEqual(len(on_start["categories"][campaign["category"]]), 10)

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

    def test_withdrawn_item_is_removed_from_menu_but_retained_in_campaign_history(self):
        promotions = self.calculate()["nextPromotions"]
        campaign = next(row for row in promotions["promotions"]
                        if row["category"] == "期間限定・冬日拖羅祭・2026-12-02")
        withdrawn_item = campaign["items"][0]
        withdrawal = {"effectiveDate": "2026-12-04", "sourceUrl": campaign["sourceUrls"][0],
                      "reason": "Reviewed official withdrawal (fixture)"}
        withdrawn_item["withdrawal"] = withdrawal
        update_menu.validate_promotion_data(promotions)

        before = release.render_menu(self.menu, promotions, date(2026, 12, 3))
        after = release.render_menu(before, promotions, date(2026, 12, 4))
        self.assertEqual(len(before["categories"][campaign["category"]]), 10)
        self.assertEqual(len(after["categories"][campaign["category"]]), 9)
        retained = next(item for item in campaign["items"] if item["id"] == withdrawn_item["id"])
        self.assertEqual(retained["withdrawal"], withdrawal)
        self.assertEqual(len(campaign["items"]), 10)

    def test_exact_head_ci_must_match_head_pr_event_and_success(self):
        row = {"id": 12, "head_sha": "a" * 40, "event": "pull_request",
               "conclusion": "success", "pull_requests": [{"number": 27}]}
        self.assertEqual(release.verified_ci_run({"workflow_runs": [row]}, "a" * 40, 27), 12)
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [row]}, "b" * 40, 27))
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [row]}, "a" * 40, 28))
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [{**row, "conclusion": "failure"}]}, "a" * 40, 27))
        dispatch = {**row, "id": 13, "event": "workflow_dispatch", "head_branch": "chore/auto-menu-update",
                    "pull_requests": []}
        self.assertEqual(release.verified_ci_run({"workflow_runs": [dispatch]}, "a" * 40,
                                                 branch="chore/auto-menu-update"), 13)
        self.assertIsNone(release.verified_ci_run({"workflow_runs": [dispatch]}, "a" * 40,
                                                  branch="automation/other"))

    def test_shared_validation_run_and_exact_commit_statuses_are_bound_to_candidate(self):
        candidate = "a" * 40
        master = "b" * 40
        request_id = "instagram-acceptance-13"
        title = release.validation_dispatch_title(27, candidate, request_id)
        run = {
            "id": 13, "event": "workflow_dispatch", "head_branch": "master", "head_sha": master,
            "display_title": title, "status": "completed", "conclusion": "success",
            "html_url": "https://github.com/example/repo/actions/runs/13",
            "created_at": "2026-12-04T06:00:00Z",
        }
        self.assertEqual(release.shared_validation_run(
            {"workflow_runs": [run]}, pr=27, head=candidate, request_id=request_id, master_head=master,
        ), run)
        self.assertIsNone(release.shared_validation_run(
            {"workflow_runs": [run]}, pr=28, head=candidate, request_id=request_id, master_head=master,
        ))
        statuses = {"sha": candidate, "statuses": [
            {"id": 1, "context": "menu-validation/ubuntu", "state": "success", "target_url": run["html_url"]},
            {"id": 2, "context": "menu-validation/windows", "state": "success", "target_url": run["html_url"]},
        ]}
        release.verify_shared_validation_statuses(statuses, candidate, run["html_url"])
        with self.assertRaisesRegex(RuntimeError, "different validation run"):
            release.verify_shared_validation_statuses(statuses, candidate, "https://example/old-run")
        with self.assertRaisesRegex(RuntimeError, "different candidate SHA"):
            release.verify_shared_validation_statuses(statuses, master, run["html_url"])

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

    def test_rollback_after_campaign_extension_preserves_the_published_winter_items(self):
        published = self.calculate()
        campaign = next(row for row in published["nextPromotions"]["promotions"]
                        if "冬日拖羅祭" in row["category"])
        published_ids = {item["name"]: item["id"] for item in campaign["items"]}
        published_prices = {item["name"]: item["price"] for item in campaign["items"]}
        name = "冬日蟹肉茶碗蒸"
        url = "https://www.instagram.com/p/DgRollbackExtension/"
        caption = f"🍣{name}｜$19 {policy.read_json(release.PR27)['posts'][0]['footer']}"
        metadata = {"og:description": caption, "og:url": url, "author": "sushiro.hk",
                    "article:published_time": "2026-12-03T10:00:00+08:00"}
        post = policy.detector.make_candidate(url, metadata, today=NOW.date())
        post["observedAt"] = NOW.isoformat()
        page = "".join(f'<meta property="{key}" content="{html.escape(value, quote=True)}">'
                       for key, value in metadata.items())
        document = {"schemaVersion": 1, "account": "sushiro.hk", "requiresReview": True,
                    "postDiscoveryStatus": "found", "profileFetchStatus": "success", "sourceStatus": "posts_found",
                    "discoveryCoverage": "public-html-best-effort-not-exhaustive", "discoveryComplete": True,
                    "posts": [post]}
        extension = policy.evaluate_candidates(
            document, published["nextPromotions"], self.menu, self.config,
            as_of=NOW, instagram_fetcher={url: page}.__getitem__,
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            baseline = root / "published"
            current = root / "extended-release"
            rollback = root / "rollback"
            baseline_head = "b" * 40
            released_head = "c" * 40
            release.write_bundle(baseline, published, as_of=NOW, source_head="PR27", base_head=baseline_head)
            release.write_bundle(current, extension, as_of=NOW, source_head="extension", base_head=released_head)
            baseline_files = {path: (baseline / path).read_bytes() for path in release.ARTIFACTS[:-1]}

            def show_baseline(command, **_kwargs):
                path = command[2].split(":", 1)[1]
                return baseline_files[path]

            with patch.object(release.subprocess, "run") as merge_base, \
                 patch.object(release.subprocess, "check_output", side_effect=show_baseline):
                release.prepare_rollback(rollback, "d" * 40, current_bundle=current)
            merge_base.assert_called_once()

            restored = policy.read_json(rollback / "data/promotions.json")
            restored_campaign = next(row for row in restored["promotions"] if row["id"] == campaign["id"])
            self.assertEqual({item["name"]: item["id"] for item in restored_campaign["items"]}, published_ids)
            self.assertEqual({item["name"]: item["price"] for item in restored_campaign["items"]}, published_prices)
            self.assertEqual(len(policy.read_json(rollback / "menu.json")["categories"][campaign["category"]]), 10)
            self.assertNotIn(name, published_ids)

    def test_disabled_policy_fixture_stays_closed_even_with_environment_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            closed_policy = Path(folder) / "closed-policy.json"
            config = {**self.config, "productionEnabled": False, "killSwitch": True}
            closed_policy.write_text(json.dumps(config), encoding="utf-8")
            environment = {
                **os.environ,
                "SUSHIRO_INSTAGRAM_AUTOPUBLISH_ENABLED": "true",
                "SUSHIRO_INSTAGRAM_AUTOPUBLISH_KILL_SWITCH": "false",
                "SUSHIRO_INSTAGRAM_AUTOPUBLISH_APPROVED_POLICY_VERSION": config["policyVersion"],
            }
            result = subprocess.run(
                [sys.executable, str(release.ROOT / "scripts/instagram_release.py"), "rollback",
                 "--output", folder, "--base-head", "a" * 40, "--policy", str(closed_policy)],
                capture_output=True, text=True, env=environment,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("policy_production_flag_disabled", result.stderr)
            self.assertEqual(set(Path(folder).iterdir()), {closed_policy})

    def test_pages_run_is_found_in_every_github_response_shape(self):
        run = {"id": 7, "event": "workflow_dispatch", "head_branch": "master", "head_sha": "a" * 40,
               "display_title": release.pages_run_name("a" * 40, "instagram-1"), "created_at": "2026-12-31T07:21:55Z"}
        other = {**run, "id": 8, "head_sha": "b" * 40}
        for runs in ([{"workflow_runs": [other]}, {"workflow_runs": [run]}], {"workflow_runs": [other, run]},
                     [other, run], [[other], [run]]):
            self.assertEqual(release.select_pages_deployment_run(runs, "a" * 40, "instagram-1"), run)
        self.assertIsNone(release.select_pages_deployment_run([{"workflow_runs": [other]}], "a" * 40, "instagram-1"))

    def test_deployment_run_and_persisted_readback_are_exact_and_fail_closed(self):
        revision = "a" * 40
        request_id = "instagram-4703"
        run = {
            "id": 7, "event": "workflow_dispatch", "head_branch": "master",
            "head_sha": revision, "display_title": release.pages_run_name(revision, request_id),
            "html_url": "https://github.com/example/repo/actions/runs/7",
        }
        self.assertEqual(release.select_pages_deployment_run({"workflow_runs": [run]}, revision, request_id), run)
        self.assertIsNone(release.select_pages_deployment_run({"workflow_runs": [run]}, revision, "other"))
        readback = {"revision": revision, "verifiedUrl": "https://ed-lam-11111010010.github.io/sushiro-counter/",
                    "sha256": {path: "b" * 64 for path in release.PAGES_ASSETS}}
        receipt = release.deployment_result_document(revision, request_id, "success", "success", readback)
        self.assertEqual(receipt["deploymentConclusion"], "success")
        self.assertEqual(receipt["masterFreshnessOutcome"], "success")
        self.assertEqual(release.verify_deployment_result(receipt, revision, request_id), receipt)
        stale_master = release.deployment_result_document(
            revision, request_id, "success", "success", readback, master_outcome="failure",
        )
        with self.assertRaisesRegex(RuntimeError, "did not verify"):
            release.verify_deployment_result(stale_master, revision, request_id)
        failed = release.deployment_result_document(revision, request_id, "failure", "skipped", None, "deployment action failed")
        with self.assertRaisesRegex(RuntimeError, "did not verify"):
            release.verify_deployment_result(failed, revision, request_id)

    def test_shared_pages_workflow_receipt_is_accepted_by_instagram_waiter(self):
        revision = "c" * 40
        request_id = "official-merge-acceptance"
        readback = {
            "revision": revision,
            "verifiedUrl": "https://ed-lam-11111010010.github.io/sushiro-counter/",
            "sha256": {path: "d" * 64 for path in release.PAGES_ASSETS},
        }
        receipt = pages_release.deployment_receipt(
            revision, request_id, "success", "success", readback, master_outcome="success",
        )
        self.assertEqual(release.verify_deployment_result(receipt, revision, request_id), receipt)

    def test_waiter_releases_publish_lock_and_persists_success_and_failure_receipts(self):
        revision = "a" * 40
        request_id = "official-4704"
        row = {
            "id": 8, "event": "workflow_dispatch", "head_branch": "master", "head_sha": revision,
            "display_title": release.pages_run_name(revision, request_id),
            "html_url": "https://github.com/example/repo/actions/runs/8",
        }
        readback = {"revision": revision, "verifiedUrl": "https://example.github.io/app/",
                    "sha256": {path: "c" * 64 for path in release.PAGES_ASSETS}}

        def run_waiter(*, conclusion="success", status="verified"):
            cache = release.ROOT / ".cache"
            cache.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=cache) as folder:
                calls = []

                def fake_runner(command, **kwargs):
                    calls.append((command, kwargs.get("env", {})))
                    if command[:3] == ["gh", "api", "--paginate"]:
                        stdout = json.dumps({"workflow_runs": [row]})
                    elif command[:3] == ["gh", "api", "repos/example/repo/actions/runs/8"]:
                        stdout = json.dumps({"status": "completed", "conclusion": conclusion, "run_attempt": 2})
                    elif command[:3] == ["gh", "run", "download"]:
                        directory = Path(command[command.index("--dir") + 1])
                        directory.mkdir(parents=True, exist_ok=True)
                        result = release.deployment_result_document(
                            revision, request_id, "success" if status == "verified" else "failure",
                            "success" if status == "verified" else "failure", readback if status == "verified" else None,
                        )
                        (directory / "deployment-result.json").write_text(json.dumps(result), encoding="utf-8")
                        stdout = ""
                    else:
                        raise AssertionError(command)
                    return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

                output = Path(folder) / "wait"
                if status == "verified" and conclusion == "success":
                    result = release.wait_for_pages_deployment(
                        "example/repo", revision, request_id, output, attempts=1, interval_seconds=0,
                        runner=fake_runner, sleeper=lambda _: None,
                    )
                    self.assertTrue((output / "pages-verification.json").exists())
                    self.assertEqual(result["status"], "verified")
                else:
                    with self.assertRaisesRegex(RuntimeError, "did not verify|workflow conclusion"):
                        release.wait_for_pages_deployment(
                            "example/repo", revision, request_id, output, attempts=1, interval_seconds=0,
                            runner=fake_runner, sleeper=lambda _: None,
                        )
                    saved = policy.read_json(output / "pages-verification.json")
                    self.assertEqual(saved["status"], "failed")
                return calls

        success_calls = run_waiter()
        downloads = [command for command, _ in success_calls if command[:3] == ["gh", "run", "download"]]
        self.assertEqual(downloads[0][downloads[0].index("--name") + 1], "pages-deployment-8-2")
        self.assertNotEqual(release.pages_result_artifact_name(8, 1), release.pages_result_artifact_name(8, 2))
        run_waiter(conclusion="failure", status="failed")

        for path in (".github/workflows/update-menu.yml", ".github/workflows/instagram-autopublish.yml"):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            waiter = text.split("  wait-for-pages:", 1)[1]
            self.assertNotIn("concurrency:", waiter)
            if path.endswith("update-menu.yml"):
                self.assertIn("pages_release.py select-run", waiter)
                self.assertIn("pages_release.py verify-receipt", waiter)
                self.assertIn("deployment-result.json", waiter)
            else:
                self.assertIn("instagram_release.py wait-pages", waiter)

    def test_generated_instagram_pr_push_uses_ephemeral_auth_and_pins_exact_head(self):
        token = "ephemeral-test-token"
        head = "d" * 40
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "repo"
            root.mkdir()
            bundle = Path(folder) / "bundle"
            release.write_bundle(bundle, self.calculate(), as_of=NOW, source_head="candidate", base_head="a" * 40)
            calls = []

            def fake_runner(command, **kwargs):
                calls.append((command, kwargs.get("env", {})))
                if command[:3] == ["git", "rev-parse", "HEAD"]:
                    stdout = head + "\n"
                elif command[:3] == ["gh", "pr", "view"]:
                    stdout = json.dumps({"number": 42, "url": "https://github.com/example/repo/pull/42", "headRefOid": head})
                else:
                    stdout = ""
                return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

            result = release.create_release_proposal(
                bundle, "automation/instagram-release-test-run", token, root=root,
                runner=fake_runner, base_environment={"PATH": os.environ.get("PATH", ""), "GH_TOKEN": token},
            )
            self.assertEqual(result["number"], 42)
            self.assertEqual(result["headSha"], head)
            push = next((command, env) for command, env in calls if command[:2] == ["git", "push"])
            push_command, push_env = push
            self.assertEqual(push_command, ["git", "push", "origin", "HEAD:refs/heads/automation/instagram-release-test-run"])
            self.assertEqual(push_env["GIT_CONFIG_COUNT"], "1")
            self.assertIn(".extraheader", push_env["GIT_CONFIG_KEY_0"])
            decoded = base64.b64decode(push_env["GIT_CONFIG_VALUE_0"].split(" ", 2)[2]).decode("utf-8")
            self.assertEqual(decoded, f"x-access-token:{token}")
            self.assertNotIn("GH_TOKEN", push_env)
            gh_create_env = next(env for command, env in calls if command[:3] == ["gh", "pr", "create"])
            self.assertEqual(gh_create_env.get("GH_TOKEN"), token)
            self.assertFalse((root / ".git" / "config").exists())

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
        self.assertEqual(release.release_control_findings(
            protection, no_reviewers, {"branch_policies": [{"name": "master"}]}, mode="unattended"), [])
        self.assertIn("instagram_unattended_environment_has_reviewers",
                      release.release_control_findings(
                          protection, environment, {"branch_policies": [{"name": "master"}]}, mode="unattended"))
        official = (release.ROOT / ".github/workflows/update-menu.yml").read_text(encoding="utf-8")
        self.assertIn("group: sushiro-menu-publish", official)
        self.assertIn("queue: max", official)
        self.assertNotIn("SUSHIRO_RELEASE_CONTROLS_TOKEN", official)
        self.assertIn("gh pr merge \"$PR\" --squash --match-head-commit \"$HEAD_SHA\"", official)
        self.assertIn("gh workflow run deploy.yml --ref master -f expected_sha=\"$MERGED_SHA\"", official)
        self.assertIn("actions/checkout", official)
        self.assertIn("wait-for-pages:", official)
        self.assertIn('cron: "0 22 * * *"', official)
        pin_step = official.split("      - name: Pin the generated PR and its exact changed files", 1)[1].split(
            "      - name: Dispatch exact-head Ubuntu and Windows validation", 1)[0]
        self.assertIn("mkdir -p .cache", pin_step)
        self.assertIn("baseRefOid", pin_step)
        self.assertIn("changed-paths.txt", pin_step)

        publisher_workflow = (release.ROOT / ".github/workflows/instagram-autopublish.yml").read_text(encoding="utf-8")
        release_job = publisher_workflow.split("  release:", 1)[1].split("  wait-for-pages:", 1)[0]
        self.assertIn("group: sushiro-menu-publish", release_job)
        self.assertIn("queue: max", release_job)
        self.assertIn("gh workflow run deploy.yml --ref master -f expected_sha=\"$MERGED_SHA\"", release_job)
        self.assertIn("instagram_release.py propose", release_job)
        self.assertIn("gh pr merge \"$PR\" --squash --match-head-commit \"$HEAD_SHA\"", release_job)
        self.assertIn("SUSHIRO_RELEASE_CONTROLS_TOKEN", release_job)
        self.assertIn("statuses: read", release_job)
        self.assertIn("gh workflow run validate-menu-head.yml --ref master", release_job)
        self.assertIn("verify_shared_validation_statuses", release_job)
        self.assertEqual(release.REQUIRED_RELEASE_CHECKS,
                         {"menu-validation/ubuntu", "menu-validation/windows"})
        self.assertNotIn('gh workflow run validate.yml --ref "$BRANCH"', release_job)
        self.assertIn("CONTROL_TOKEN: ${{ secrets.SUSHIRO_RELEASE_CONTROLS_TOKEN }}", release_job)
        self.assertIn("GH_TOKEN: ${{ github.token }}", release_job)
        self.assertIn('GH_TOKEN="$CONTROL_TOKEN" gh api "repos/$GITHUB_REPOSITORY/branches/master/protection"', release_job)
        self.assertIn('GH_TOKEN="$CONTROL_TOKEN" gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/actions/variables?per_page=30"', release_job)
        self.assertIn('gh api "repos/$GITHUB_REPOSITORY/environments/$ENVIRONMENT"', release_job)
        self.assertNotIn('actions/variables?per_page=100', release_job)
        self.assertNotIn('echo "$CONTROL_TOKEN"', release_job)
        self.assertNotIn('--verbose', release_job)
        self.assertNotIn("concurrency:", publisher_workflow.split("jobs:", 1)[0])
        release_wait = publisher_workflow.split("  wait-for-pages:", 1)[1]
        self.assertNotIn("concurrency:", release_wait)
        approval_job = publisher_workflow.split("  release-approval:", 1)[1].split("  release:", 1)[0]
        self.assertIn("instagram-autopublish-unattended", approval_job)
        self.assertIn("instagram-autopublish", approval_job)
        self.assertIn("default: supervised", publisher_workflow)
        self.assertIn("SUSHIRO_INSTAGRAM_UNATTENDED_ENABLED", release_job)
        self.assertIn("--release-mode \"$RELEASE_MODE\"", release_job)
        self.assertNotIn("concurrency:", approval_job)
        self.assertIn("required reviewers", (release.ROOT / "docs/instagram-release-phase3.md").read_text(encoding="utf-8"))

        deployment = (release.ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        self.assertIn("request_id:", deployment)
        self.assertIn("run-name: Sushiro Pages", deployment)
        self.assertIn("EXPECTED_SHA: ${{ inputs.expected_sha || github.sha }}", deployment)
        self.assertIn("pages_release.py record", deployment)
        self.assertIn("--master-outcome \"$MASTER_OUTCOME\"", deployment)
        self.assertIn("pages-deployment-", deployment)
        self.assertIn("sushiro-pages-${{ github.run_id }}-${{ github.run_attempt }}", deployment)
        self.assertIn("artifact_name: sushiro-pages-${{ github.run_id }}-${{ github.run_attempt }}", deployment)
        self.assertGreaterEqual(deployment.count("git ls-remote origin refs/heads/master"), 2)
        self.assertIn("pages_release.py verify --root . --revision", deployment)
        self.assertIn("queue: max", deployment)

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
        self.assertIn("pull_request:", read_only)
        self.assertIn("github.event.pull_request.base.sha", read_only)
        self.assertIn("include-hidden-files: true", read_only)
        self.assertNotIn("contents: write", read_only)
        self.assertNotIn("secrets.", read_only)
        candidate_review = (release.ROOT / ".github/workflows/review-local-instagram.yml").read_text(encoding="utf-8")
        self.assertIn("pull_request_target:", candidate_review)
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", candidate_review)
        self.assertIn("contents: read", candidate_review)
        self.assertIn("cancel-in-progress: true", candidate_review)
        self.assertIn("git show \"$CANDIDATE_HEAD:data/instagram_candidates.json\"", candidate_review)
        self.assertNotIn("contents: write", candidate_review)
        queue_job = publisher_workflow.split("  review-candidate-queue:", 1)[1].split("  release-approval:", 1)[0]
        self.assertIn("sushiro-instagram-candidate-review-queue", queue_job)
        self.assertIn("queue: max", queue_job)
        for path in (".github/workflows/instagram-autopublish.yml",):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            self.assertIn("SUSHIRO_RELEASE_CONTROLS_TOKEN", text)
        for path in (".github/workflows/update-menu.yml", ".github/workflows/detect-instagram-menu.yml",
                     ".github/workflows/review-local-instagram.yml",
                     ".github/workflows/instagram-readonly-source-check.yml"):
            text = (release.ROOT / path).read_text(encoding="utf-8")
            self.assertNotIn("SUSHIRO_RELEASE_CONTROLS_TOKEN", text)

    def test_release_workflow_checks_matching_mode_at_preflight_and_immediately_before_merge(self):
        workflow = (release.ROOT / ".github/workflows/instagram-autopublish.yml").read_text(encoding="utf-8")
        preflight = workflow.split("      - name: Fail closed unless master checks and release protections exist", 1)[1].split(
            "      - name:", 1)[0]
        final_merge = workflow.split("      - name: Require shared commit statuses and current release protections", 1)[1].split(
            "      - name: Dispatch Pages", 1)[0]
        mode_expression = "RELEASE_MODE: ${{ inputs.release_mode || vars.SUSHIRO_INSTAGRAM_RELEASE_MODE || 'supervised' }}"
        environment_selector = (
            'if [[ "$RELEASE_MODE" == unattended ]]; then ENVIRONMENT=instagram-autopublish-unattended; '
            'else ENVIRONMENT=instagram-autopublish; fi'
        )
        for step in (preflight, final_merge):
            self.assertIn(mode_expression, step)
            self.assertIn(environment_selector, step)
            self.assertIn('--release-mode "$RELEASE_MODE"', step)
            self.assertIn("--repo-vars-json .cache/release-controls/repo-vars.json", step)
            self.assertIn("--policy data/instagram_autopublish_policy.json", step)
            self.assertIn('GH_TOKEN="$CONTROL_TOKEN" gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/actions/variables?per_page=30"', step)
            self.assertNotIn('actions/variables?per_page=100', step)
            self.assertIn("set +x", step)
        self.assertLess(final_merge.index("check-controls"), final_merge.index('gh pr merge "$PR"'))
        self.assertIn("the supervised release mode", workflow)
        self.assertIn("read_only_preflight:", workflow)
        self.assertIn("inputs.read_only_preflight != true", workflow)
        readonly_preflight = workflow.split("  read-only-control-preflight:", 1)[1].split("  release-approval:", 1)[0]
        self.assertIn("github.ref == 'refs/heads/master' && inputs.read_only_preflight == true", readonly_preflight)
        self.assertIn("CONTROL_TOKEN: ${{ secrets.SUSHIRO_RELEASE_CONTROLS_TOKEN }}", readonly_preflight)
        self.assertIn("gh api \"repos/$GITHUB_REPOSITORY/branches/master/protection\"", readonly_preflight)
        self.assertIn('GH_TOKEN="$CONTROL_TOKEN" gh api --paginate --slurp', readonly_preflight)
        self.assertIn('actions/variables?per_page=30', readonly_preflight)
        self.assertIn("set +x", readonly_preflight)
        self.assertNotIn("pull-requests: write", readonly_preflight)
        self.assertNotIn("contents: write", readonly_preflight)
        self.assertNotIn("echo \"$CONTROL_TOKEN\"", readonly_preflight)
        self.assertNotIn("--verbose", readonly_preflight)

        branch = {
            "required_status_checks": {"strict": True, "contexts": sorted(release.REQUIRED_RELEASE_CHECKS)},
            "enforce_admins": {"enabled": True},
        }
        branch_policies = {"branch_policies": [{"name": "master"}]}
        base_policy = policy.read_json(policy.POLICY_PATH)
        variables = {
            "SUSHIRO_INSTAGRAM_AUTOPUBLISH_ENABLED": "true",
            "SUSHIRO_INSTAGRAM_AUTOPUBLISH_KILL_SWITCH": "false",
            "SUSHIRO_INSTAGRAM_AUTOPUBLISH_APPROVED_POLICY_VERSION": base_policy["policyVersion"],
        }
        for mode in ("supervised", "unattended"):
            config = copy.deepcopy(base_policy)
            environment = {
                "can_admins_bypass": False,
                "protection_rules": ([{"type": "required_reviewers", "reviewers": [{"type": "Team", "id": 7}]}]
                                     if mode == "supervised" else []),
                "wait_timer": 0,
                "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
            }
            run_variables = copy.deepcopy(variables)
            if mode == "unattended":
                config["unattended"].update({
                    "enabled": True,
                    "approvedPolicyVersion": config["unattended"]["policyVersion"],
                })
                run_variables.update({
                    "SUSHIRO_INSTAGRAM_UNATTENDED_ENABLED": "true",
                    "SUSHIRO_INSTAGRAM_UNATTENDED_APPROVED_POLICY_VERSION": config["unattended"]["policyVersion"],
                })
            config.update({
                "productionEnabled": True, "killSwitch": False,
                "approvedPolicyVersion": config["policyVersion"],
            })
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                inputs = {
                    "branch.json": branch, "environment.json": environment,
                    "branch-policies.json": branch_policies, "repo-vars.json": run_variables,
                    "policy.json": config,
                }
                for name, value in inputs.items():
                    (root / name).write_text(json.dumps(value), encoding="utf-8")
                command = [
                    sys.executable, str(release.ROOT / "scripts/instagram_release.py"), "check-controls",
                    "--branch-protection", str(root / "branch.json"),
                    "--environment-json", str(root / "environment.json"),
                    "--branch-policies", str(root / "branch-policies.json"),
                    "--repo-vars-json", str(root / "repo-vars.json"),
                    "--policy", str(root / "policy.json"), "--release-mode", mode,
                ]
                # Exercise the same trusted control command used by both workflow gates.
                for _phase in ("preflight", "final-pre-merge"):
                    completed = subprocess.run(command, cwd=release.ROOT, capture_output=True, text=True)
                    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                    self.assertTrue(json.loads(completed.stdout)["ready"])
                run_variables["SUSHIRO_INSTAGRAM_AUTOPUBLISH_KILL_SWITCH"] = "true"
                (root / "repo-vars.json").write_text(json.dumps(run_variables), encoding="utf-8")
                stopped = subprocess.run(command, cwd=release.ROOT, capture_output=True, text=True)
                self.assertEqual(stopped.returncode, 2, stopped.stdout + stopped.stderr)
                self.assertIn("environment_kill_switch_active", json.loads(stopped.stdout)["findings"])

    def test_checked_in_policy_still_needs_every_repository_variable(self):
        config = policy.read_json(policy.POLICY_PATH)
        policy.validate_policy(config)
        self.assertEqual(config["captionListing"], {"enabled": True, "displayDays": 30})
        workflow = (release.ROOT / ".github/workflows/instagram-autopublish.yml").read_text(encoding="utf-8")
        self.assertIn(f"POLICY_VERSION: {config['policyVersion']}\n", workflow)
        approved = {
            "SUSHIRO_INSTAGRAM_AUTOPUBLISH_ENABLED": "true",
            "SUSHIRO_INSTAGRAM_AUTOPUBLISH_KILL_SWITCH": "false",
            "SUSHIRO_INSTAGRAM_AUTOPUBLISH_APPROVED_POLICY_VERSION": config["policyVersion"],
            "SUSHIRO_INSTAGRAM_UNATTENDED_ENABLED": "true",
            "SUSHIRO_INSTAGRAM_UNATTENDED_APPROVED_POLICY_VERSION": config["unattended"]["policyVersion"],
        }
        self.assertEqual(policy.production_gate_reasons(config, approved, mode="unattended"), [])
        for name in approved:
            closed = {key: value for key, value in approved.items() if key != name}
            self.assertTrue(policy.production_gate_reasons(config, closed, mode="unattended"), name)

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
