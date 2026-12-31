from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import official_menu_gate as gate
import github_integration_acceptance as integration


ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
MASTER = "b" * 40
RUN_URL = "https://github.com/example/repo/actions/runs/123"
REPOSITORY = "example/repo"


def pr_fixture(**overrides):
    pr = {
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "master",
        "baseRefOid": MASTER,
        "headRefName": "chore/auto-menu-update",
        "headRefOid": HEAD,
        "headRepository": REPOSITORY,
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
    }
    pr.update(overrides)
    return pr


def status_fixture(**overrides):
    statuses = [
        {"id": 10, "context": "menu-validation/ubuntu", "state": "success", "target_url": RUN_URL},
        {"id": 11, "context": "menu-validation/windows", "state": "success", "target_url": RUN_URL},
    ]
    statuses.extend(overrides.pop("statuses", []))
    return {"sha": HEAD, "statuses": statuses, **overrides}


class OfficialMenuGateTests(unittest.TestCase):
    def test_live_acceptance_gh_runner_decodes_utf8_on_windows(self):
        completed = subprocess.CompletedProcess(["gh", "api"], 0, stdout="繁體中文", stderr="")
        with patch.object(integration.subprocess, "run", return_value=completed) as run:
            self.assertEqual(integration.run_gh("api", "repos/example/repo"), completed)
        self.assertEqual(run.call_args.kwargs.get("encoding"), "utf-8")

    def test_generated_pr_is_eligible_only_with_exact_head_statuses(self):
        gate.validate_merge_eligibility(
            pr_fixture(), repository=REPOSITORY, expected_sha=HEAD,
            expected_master_sha=MASTER, changed_paths=["index.html", "menu.json"],
            status_document=status_fixture(), validation_run_url=RUN_URL,
        )

    def test_generated_pr_creation_contract_rejects_unexpected_or_stale_data(self):
        valid = pr_fixture()
        gate.validate_generated_pr(
            valid, repository=REPOSITORY, expected_sha=HEAD,
            expected_master_sha=MASTER, changed_paths=["menu.json"],
        )
        cases = [
            (pr_fixture(isDraft=True), ["menu.json"]),
            (pr_fixture(headRefOid="c" * 40), ["menu.json"]),
            (pr_fixture(baseRefOid="d" * 40), ["menu.json"]),
            (pr_fixture(headRepository="attacker/fork"), ["menu.json"]),
            (valid, ["menu.json", ".github/workflows/validate.yml"]),
            (valid, []),
        ]
        for pr, paths in cases:
            with self.subTest(pr=pr, paths=paths), self.assertRaises(ValueError):
                gate.validate_generated_pr(
                    pr, repository=REPOSITORY, expected_sha=HEAD,
                    expected_master_sha=MASTER, changed_paths=paths,
                )

    def test_stale_or_failed_status_cannot_authorize_merge(self):
        variants = [
            status_fixture(sha="c" * 40),
            status_fixture(statuses=[{"id": 12, "context": "menu-validation/windows", "state": "failure", "target_url": RUN_URL}]),
            status_fixture(statuses=[{"id": 12, "context": "menu-validation/ubuntu", "state": "success", "target_url": "https://example/old-run"}]),
            {"sha": HEAD, "statuses": []},
        ]
        for statuses in variants:
            with self.subTest(statuses=statuses), self.assertRaises(ValueError):
                gate.validate_required_statuses(statuses, expected_sha=HEAD, validation_run_url=RUN_URL)

    def test_human_review_and_merge_conflicts_remain_server_gates(self):
        for pr in (pr_fixture(reviewDecision="REVIEW_REQUIRED"), pr_fixture(reviewDecision="CHANGES_REQUESTED"),
                   pr_fixture(mergeStateStatus="BLOCKED"), pr_fixture(mergeStateStatus="DIRTY")):
            with self.subTest(pr=pr), self.assertRaises(ValueError):
                gate.validate_merge_eligibility(
                    pr, repository=REPOSITORY, expected_sha=HEAD,
                    expected_master_sha=MASTER, changed_paths=["menu.json"],
                    status_document=status_fixture(), validation_run_url=RUN_URL,
                )

    def test_dispatch_run_selection_is_bound_to_title_and_event(self):
        runs = [
            {"databaseId": 1, "event": "push", "displayTitle": "the same", "createdAt": "2026-12-01"},
            {"databaseId": 2, "event": "workflow_dispatch", "displayTitle": "the same", "createdAt": "2026-12-02"},
            {"databaseId": 3, "event": "workflow_dispatch", "displayTitle": "other", "createdAt": "2026-12-03"},
        ]
        self.assertEqual(gate.select_workflow_run(runs, title="the same")["databaseId"], 2)
        self.assertIsNone(gate.select_workflow_run(runs, title="missing"))

    def test_live_acceptance_selector_uses_the_shared_dispatch_title_and_status_contexts(self):
        expected = "a" * 40
        title = integration.validation_title(27, expected, "instagram-acceptance")
        runs = [{
            "databaseId": 27, "event": "workflow_dispatch", "displayTitle": title,
            "headSha": MASTER, "status": "completed", "conclusion": "success",
            "url": RUN_URL, "createdAt": "2026-12-04T00:00:00Z",
        }]
        self.assertEqual(integration.select_validation_run(runs, title=title), runs[0])
        configured = {
            "required_status_checks": {
                "strict": True,
                "contexts": list(integration.STATUS_CONTEXTS),
            },
            "enforce_admins": {"enabled": True},
        }
        self.assertEqual(integration.branch_protection_blockers(configured), [])
        self.assertTrue(integration.branch_protection_blockers({
            "required_status_checks": {"strict": True, "contexts": ["validate", "validate-local-scanner-windows"]},
            "enforce_admins": {"enabled": True},
        }))
        configured["enforce_admins"] = {"enabled": False}
        self.assertIn("master_admin_bypass_not_disabled", integration.branch_protection_blockers(configured))

    def test_pages_acceptance_selector_accepts_only_verified_revision_run_receipt_identity(self):
        revision = "c" * 40
        run_id = 47289544780
        request_id = f"push-{run_id}"
        push_run = {
            "databaseId": run_id, "displayTitle": f"Sushiro Pages {revision} {request_id}",
            "event": "push", "headSha": revision, "status": "completed", "conclusion": "success",
            "url": RUN_URL, "createdAt": "2026-12-04T07:29:00Z",
        }
        self.assertEqual(
            integration.select_pages_acceptance_run([push_run], revision=revision, request_id=request_id),
            push_run,
        )
        self.assertIsNone(integration.select_pages_acceptance_run(
            [push_run], revision=revision, request_id="push-1",
        ))
        self.assertIsNone(integration.select_pages_acceptance_run(
            [push_run], revision="d" * 40, request_id=request_id,
        ))
        dispatch_run = {**push_run, "event": "workflow_dispatch", "databaseId": 42}
        self.assertEqual(
            integration.select_pages_acceptance_run([dispatch_run], revision=revision, request_id=request_id),
            dispatch_run,
        )

    def test_live_acceptance_dispatch_targets_master_with_exact_pr_sha(self):
        with patch.object(integration, "run_gh") as run:
            integration.dispatch_validation(REPOSITORY, 27, HEAD, "instagram-acceptance")
        args = run.call_args.args
        self.assertEqual(args[:5], ("workflow", "run", "validate-menu-head.yml", "--repo", REPOSITORY))
        self.assertIn("--ref", args)
        self.assertIn("master", args)
        self.assertIn(f"expected_sha={HEAD}", args)

    def test_actual_gh_run_list_fields_include_event_for_both_waiters(self):
        updater = (ROOT / ".github/workflows/update-menu.yml").read_text(encoding="utf-8")
        field_lines = [line.strip()[len("--json "):].split(" > ", 1)[0]
                       for line in updater.splitlines() if line.strip().startswith("--json ")]
        self.assertEqual(len(field_lines), 2)
        expected_fields = {
            "databaseId", "displayTitle", "event", "headSha", "status",
            "conclusion", "url", "createdAt",
        }
        for fields in field_lines:
            with self.subTest(fields=fields):
                self.assertEqual(set(fields.split(",")), expected_fields)

        # gh run list --json uses these exact property names and value forms.
        cli_json = json.loads("""[
          {"databaseId": 47264070794, "displayTitle": "Menu PR #42 @ aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa (official-42)",
           "event": "workflow_dispatch", "headSha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
           "status": "completed", "conclusion": "success", "url": "https://github.com/example/repo/actions/runs/42",
           "createdAt": "2026-12-04T04:00:00Z"}
        ]""")
        selected = gate.select_workflow_run(cli_json, title=cli_json[0]["displayTitle"])
        self.assertEqual(selected["event"], "workflow_dispatch")
        self.assertEqual(selected["databaseId"], 47264070794)
        self.assertEqual(selected["headSha"], "b" * 40)
        self.assertEqual(selected["conclusion"], "success")

    def test_workflows_use_exact_head_statuses_and_respect_branch_protection(self):
        validate = (ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8")
        dispatch = (ROOT / ".github/workflows/validate-menu-head.yml").read_text(encoding="utf-8")
        updater = (ROOT / ".github/workflows/update-menu.yml").read_text(encoding="utf-8")
        deploy = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_call:", validate)
        self.assertIn("runs-on: windows-latest", validate)
        self.assertIn("ref: ${{ inputs.expected_sha || github.event.pull_request.head.sha || github.sha }}", validate)
        self.assertIn("pull_request_target:", dispatch)
        self.assertIn("workflow_dispatch:", dispatch)
        self.assertIn("statuses: write", dispatch)
        self.assertIn('"menu-validation/ubuntu"', dispatch)
        self.assertIn('"menu-validation/windows"', dispatch)
        self.assertNotEqual(set(gate.STATUS_CONTEXTS), {"validate", "validate-local-scanner-windows"})
        self.assertIn("uses: ./.github/workflows/validate.yml", dispatch)
        self.assertIn("gh workflow run validate-menu-head.yml --ref master", updater)
        self.assertIn('expected_sha="$HEAD_SHA"', updater)
        self.assertIn("--match-head-commit \"$HEAD_SHA\"", updater)
        self.assertNotIn("--admin", updater)
        self.assertNotIn("--auto", updater)
        self.assertIn("peter-evans/create-pull-request@v7", updater)
        self.assertIn("if: github.ref == 'refs/heads/master'", updater)
        self.assertIn('cron: "0 22 * * *"', updater)
        self.assertIn("branches: [master]", updater)
        self.assertIn("branches: [master]", deploy)

    def test_gate_cli_reports_not_mergeable_without_complete_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pr_path = root / "pr.json"
            status_path = root / "status.json"
            paths_path = root / "paths.txt"
            pr_path.write_text(json.dumps(pr_fixture()), encoding="utf-8")
            status_path.write_text(json.dumps(status_fixture()), encoding="utf-8")
            paths_path.write_text("menu.json\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(Path(gate.__file__)), "gate", "--pr-json", str(pr_path),
                 "--status-json", str(status_path), "--paths-file", str(paths_path),
                 "--repository", REPOSITORY, "--expected-sha", HEAD,
                 "--expected-master-sha", MASTER, "--validation-run-url", RUN_URL],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            status_path.write_text(json.dumps({"sha": HEAD, "statuses": []}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(Path(gate.__file__)), "gate", "--pr-json", str(pr_path),
                 "--status-json", str(status_path), "--paths-file", str(paths_path),
                 "--repository", REPOSITORY, "--expected-sha", HEAD,
                 "--expected-master-sha", MASTER, "--validation-run-url", RUN_URL],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("Required status", result.stderr)


if __name__ == "__main__":
    unittest.main()
