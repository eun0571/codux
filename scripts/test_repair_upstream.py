"""Offline tests for paid-attempt limits, source isolation and update promotion."""
import base64
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import prepare_upstream as prepare
import repair_upstream as repair
import release_workflow as release_workflow
import track_upstream

BASE, TARGET, HEAD, MERGED = (char * 40 for char in "abcd")
NAME = "codex-rs/tui/src/card.rs"


def state(attempts=0):
    return {"schema": 1, "base": BASE, "target": TARGET, "tag": "rust-v0.2.0",
            "branch": f"automation/codex-0.2.0-{BASE[:12]}", "head": HEAD,
            "attempts": attempts, "history": [{"run_id": "9", "run_attempt": "1", "slot": "1", "attempt": n}
                                              for n in range(1, attempts + 1)],
            "patch_sha256": "patch", "status": "validation failed",
            "reservation": {"run_id": "10", "run_attempt": "1", "slot": "1", "attempt": attempts}}


def pull(value):
    return {"number": 7, "state": "open", "draft": True, "merged": False, "node_id": "node",
            "html_url": "https://github.com/owner/repo/pull/7", "body": repair.body(value),
            "head": {"sha": value["head"], "ref": value["branch"], "repo": {"full_name": "owner/repo"}},
            "base": {"sha": BASE, "ref": "main", "repo": {"full_name": "owner/repo"}}}


class Context(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="codux-repair-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "10",
            "GITHUB_RUN_ATTEMPT": "1", "REPAIR_SLOT": "1", "REPAIR_ENABLED": "true",
            "BASE_SHA": BASE, "TARGET_TAG": "rust-v0.2.0", "AUTO_MERGE": "true",
            "REPAIR_MODEL": "test-model",
            "PUBLISH_ENABLED": "true", "DEFAULT_BRANCH": "main", "CANDIDATE_RUN": "9"})
        env.start()
        self.addCleanup(env.stop)
        self.lock = {"version": "0.1.0", "patch_sha256": "patch", "patched_sha256": {NAME: "hash"}}
        repair.write_json(self.root / "upstream.lock.json", self.lock)
        repair.write_json(self.root / "release.json", {"version": "0.1.18"})
        for helper in ("output", "summary"):
            mock = patch.object(repair, helper)
            setattr(self, helper, mock.start())
            self.addCleanup(mock.stop)


class AttemptBudget(Context):
    def reserve(self, old):
        pr = pull(old)
        writes = []

        def api(endpoint, data=None, method=None):
            if "/pulls?" in endpoint:
                return [pr]
            if endpoint.endswith("/pulls/7"):
                if data:
                    writes.append(copy.deepcopy(data))
                return pr
            raise AssertionError(endpoint)

        with patch.object(repair, "api", side_effect=api), \
                patch.object(repair, "official_target", return_value=TARGET), \
                patch.object(repair, "unchanged_base", return_value=("main", {})), \
                patch.object(repair, "git", return_value=BASE):
            result = repair.claim(self.root)
        return result, writes

    def test_reserves_before_paid_work_and_persists_across_runs(self):
        first, writes = self.reserve(state())
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(len(writes), 1)
        self.assertEqual(json.loads((self.root / ".build/repair/claim.json").read_bytes())["attempts"], 1)
        with patch.dict(os.environ, GITHUB_RUN_ID="11"):
            second, _ = self.reserve(first)
        self.assertEqual(second["attempts"], 2)
        self.assertEqual(second["history"][0]["run_id"], "10")
        self.assertEqual(second["history"][1]["run_id"], "11")
        exhausted, writes = self.reserve(second)
        self.assertIsNone(exhausted)
        self.assertEqual(writes, [])

    def test_disabled_never_reserves_or_calls_api(self):
        with patch.dict(os.environ, REPAIR_ENABLED="false"), patch.object(repair, "api") as api:
            self.assertIsNone(repair.claim(self.root))
            api.assert_not_called()

    def test_verified_candidate_does_not_spend_again(self):
        value = state(1)
        value["status"] = "verified"
        self.assertEqual(self.reserve(value), (None, []))

    def test_different_patch_does_not_reset_existing_budget(self):
        value = state(1)
        value["patch_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "different source"):
            self.reserve(value)

    def test_closed_or_foreign_pr_is_not_reopened(self):
        for key in ("closed", "fork"):
            pr = pull(state(1))
            if key == "closed":
                pr["state"] = "closed"
            else:
                pr["head"]["repo"]["full_name"] = "other/repo"
            with self.assertRaises(ValueError):
                repair.read_state(pr)

    def test_invalid_counter_and_duplicate_marker_rejected(self):
        for value in (-1, 3, True, "1"):
            record = state()
            record["attempts"] = value
            with self.assertRaises(ValueError):
                repair.read_state(pull(record))
        pr = pull(state())
        pr["body"] *= 2
        with self.assertRaises(ValueError):
            repair.read_state(pr)

    def test_rerunning_only_agent_cannot_reuse_a_paid_reservation(self):
        value = {**state(1), "pr_number": 7}
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2"), patch.object(repair, "api") as api:
            with self.assertRaisesRegex(ValueError, "Stale API reservation"):
                repair.check_claim(value)
            api.assert_not_called()

    def test_manual_edits_and_superseded_reservations_are_preserved(self):
        value = {**state(1), "pr_number": 7}
        for change in ("head", "reservation"):
            pr = pull(value)
            if change == "head":
                pr["head"]["sha"] = MERGED
            else:
                other = copy.deepcopy(value)
                other["reservation"]["run_id"] = "99"
                pr["body"] = repair.body(other)
            with patch.object(repair, "api", return_value=pr), self.assertRaises(ValueError):
                repair.check_claim(value)


class SourceIsolation(Context):
    def bundle(self, files=None):
        claim = state(1)
        entries = files if files is not None else {NAME: b"fn codux_card() {}\n"}
        return claim, {"schema": 1, "claim": claim,
                       "files": {name: base64.b64encode(data).decode() for name, data in entries.items()}}

    def test_only_source_in_existing_crates_is_transferred(self):
        claim, bundle = self.bundle({NAME: b"fn codux_card() {}", "codex-rs/tui/src/new_card.rs": b"// adapter"})
        self.assertEqual(len(repair.validate_bundle(bundle, claim, self.lock)), 2)

    def test_workflows_dependencies_paths_and_other_crates_cannot_be_transferred(self):
        for name in ("../secret.rs", "codex-rs/tui/../../evil.rs", "C:/file.rs", ".github/workflows/test.yml",
                     "codex-rs/tui/.git/config.rs", "codex-rs/core/src/lib.rs", "codex-rs/Cargo.lock",
                     "codex-rs/tui/Cargo.toml", "codex-rs/tui/src/new.rs.rej", "scripts/manage.py"):
            with self.subTest(name=name):
                claim, bundle = self.bundle({NAME: b"ok", name: b"bad"})
                with self.assertRaises(ValueError):
                    repair.validate_bundle(bundle, claim, self.lock)

    def test_missing_custom_module_and_wrong_reservation_are_rejected(self):
        claim, bundle = self.bundle({"codex-rs/tui/src/new.rs": b"new"})
        with self.assertRaisesRegex(ValueError, "dropped existing"):
            repair.validate_bundle(bundle, claim, self.lock)
        claim, bundle = self.bundle()
        bundle["claim"] = state(2)
        with self.assertRaisesRegex(ValueError, "reservation"):
            repair.validate_bundle(bundle, claim, self.lock)

    def test_corrupt_encoding_and_oversized_transfer_rejected(self):
        claim, bundle = self.bundle()
        bundle["files"][NAME] = "not base64!"
        with self.assertRaises(ValueError):
            repair.validate_bundle(bundle, claim, self.lock)
        claim, bundle = self.bundle()
        with patch.object(repair, "MAX_BYTES", 2), self.assertRaisesRegex(ValueError, "too large"):
            repair.validate_bundle(bundle, claim, self.lock)

    def test_no_false_success_when_one_verification_fails(self):
        for native, browser in (("failure", "success"), ("success", "failure"), ("skipped", "success")):
            with self.subTest(native=native, browser=browser):
                value = {**state(2), "pr_number": 7}
                repair.write_json(self.root / ".build/repair/claim.json", value)
                with patch.dict(os.environ, NATIVE_RESULT=native, BROWSER_RESULT=browser, CANDIDATE_HEAD=HEAD), \
                        patch.object(repair, "check_claim", return_value=(pull(value), value)), \
                        patch.object(repair, "save_state") as save, patch.object(repair, "api") as api:
                    self.assertFalse(repair.report(self.root))
                    self.assertEqual(save.call_args.args[1]["status"], "stopped")
                    self.assertEqual(api.call_args.args[1]["state"], "failure")

    def test_success_is_bound_to_current_head_and_run(self):
        value = {**state(1), "pr_number": 7}
        repair.write_json(self.root / ".build/repair/claim.json", value)
        with patch.dict(os.environ, NATIVE_RESULT="success", BROWSER_RESULT="success", CANDIDATE_HEAD=HEAD), \
                patch.object(repair, "check_claim", return_value=(pull(value), value)), \
                patch.object(repair, "save_state"), patch.object(repair, "api") as api:
            self.assertTrue(repair.report(self.root))
            self.assertEqual(api.call_args.args[1]["target_url"], "https://github.com/owner/repo/actions/runs/10")

    def test_missing_or_moved_candidate_cannot_record_verification(self):
        for head in ("", MERGED):
            with self.subTest(head=head):
                value = {**state(1), "pr_number": 7}
                repair.write_json(self.root / ".build/repair/claim.json", value)
                with patch.dict(os.environ, NATIVE_RESULT="success", BROWSER_RESULT="success", CANDIDATE_HEAD=head), \
                        patch.object(repair, "check_claim", return_value=(pull(value), value)), \
                        patch.object(repair, "save_state") as save, patch.object(repair, "api") as api:
                    with self.assertRaisesRegex(ValueError, "Verified head"):
                        repair.report(self.root)
                    save.assert_not_called()
                    api.assert_not_called()


class RealPatchRoundTrip(Context):
    def setUp(self):
        super().setUp()
        self.upstream = self.root / "official"
        self.upstream.mkdir()
        prepare.git(self.upstream, "init", "--quiet")
        prepare.git(self.upstream, "config", "user.name", "Fixture")
        prepare.git(self.upstream, "config", "user.email", "fixture@example.invalid")
        path = self.upstream / NAME
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fn upstream() { old(); }\n")
        (self.upstream / "codex-rs/Cargo.lock").write_bytes(b'[[package]]\nname = "codex-tui"\nversion = "0.0.0"\n')
        (self.upstream / "codex-rs/rust-toolchain.toml").write_bytes(b'[toolchain]\nchannel = "1.99.1"\n')
        prepare.git(self.upstream, "add", ".")
        prepare.git(self.upstream, "commit", "-qm", "old upstream")
        self.old = prepare.git(self.upstream, "rev-parse", "HEAD")
        prepare.git(self.upstream, "tag", "rust-v0.1.0")
        self.before = path.read_bytes()
        patched = b"fn upstream() { old(); }\nfn codux_card() {}\n"
        patch_bytes = prepare.patch_for({NAME: self.before}, {NAME: patched})
        (self.root / "patches").mkdir()
        (self.root / "patches/ui.patch").write_bytes(patch_bytes)
        self.lock.update(repository=prepare.UPSTREAM, commit=self.old, patch="patches/ui.patch",
                         patch_version=1, patch_sha256=prepare.digest(patch_bytes),
                         source_sha256={NAME: prepare.digest(self.before)}, patched_sha256={NAME: prepare.digest(patched)})
        repair.write_json(self.root / "upstream.lock.json", self.lock)

    def target(self, changed=False):
        if changed:
            (self.upstream / NAME).write_bytes(b"fn upstream_new() { new_api(); }\n")
        else:
            (self.upstream / "unrelated.rs").write_bytes(b"// upstream feature\n")
        prepare.git(self.upstream, "add", ".")
        prepare.git(self.upstream, "commit", "-qm", "new upstream")
        prepare.git(self.upstream, "tag", "rust-v0.2.0")
        return prepare.git(self.upstream, "rev-parse", "HEAD")

    def test_existing_clean_update_still_round_trips(self):
        target = self.target()
        result = prepare.prepare(self.root, "rust-v0.2.0", fetch_repository=str(self.upstream))
        lock = json.loads((self.root / "upstream.lock.json").read_bytes())
        self.assertEqual(result["commit"], target)
        self.assertEqual(result["codux_version"], "0.1.19")
        self.assertEqual(lock["patch_version"], 2)
        source = Path(result["checkout"])
        prepare.git(source, "apply", "--reverse", str(self.root / "patches/ui.patch"))
        self.assertEqual(prepare.git(source, "status", "--porcelain"), "")

    def test_real_conflict_is_classified_and_does_not_change_release(self):
        self.target(changed=True)
        before = (self.root / "release.json").read_bytes()
        with self.assertRaises(prepare.PatchConflict):
            prepare.prepare(self.root, "rust-v0.2.0", fetch_repository=str(self.upstream))
        self.assertEqual((self.root / "release.json").read_bytes(), before)

    def test_repaired_source_gets_fresh_hashes_and_preserves_new_upstream(self):
        target = self.target(changed=True)
        source = repair.checkout(self.root / "candidate", str(self.upstream), target)
        before = {NAME: (source / NAME).read_bytes()}
        after = before[NAME] + b"fn codux_card() {}\n"
        (source / NAME).write_bytes(after)
        result = prepare.finalize(self.root, source, "rust-v0.2.0", target, before,
                                  {NAME: source / NAME}, self.lock, {"version": "0.1.18"})
        updated = json.loads((self.root / "upstream.lock.json").read_bytes())
        self.assertEqual(updated["source_sha256"][NAME], prepare.digest(before[NAME]))
        self.assertEqual(updated["patched_sha256"][NAME], prepare.digest(after))
        self.assertEqual(result["codux_version"], "0.1.19")
        self.assertIn(b"new_api", (source / NAME).read_bytes())


class ArtifactReuse(Context):
    def select(self, run_change=None, status_change=None, expired=False):
        run = {"id": 9, "head_sha": BASE, "head_branch": "main", "path": ".github/workflows/repair-upstream.yml",
               "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
               "head_repository": {"full_name": "owner/repo"}}
        run.update(run_change or {})
        status = {"context": "Codux / Windows native", "state": "success",
                  "target_url": "https://github.com/owner/repo/actions/runs/9"}
        status.update(status_change or {})

        def api(endpoint):
            if "/pulls?" in endpoint:
                return [{"merged_at": "date", "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
                         "head": {"sha": HEAD, "repo": {"full_name": "owner/repo"}}}]
            if "/git/commits/" in endpoint:
                return {"tree": {"sha": "tree"}}
            if "/workflows/verify-pr.yml/" in endpoint:
                return {"workflow_runs": []}
            if "/status?" in endpoint:
                return {"statuses": [status]}
            if endpoint.endswith("/runs/9"):
                return run
            if "/artifacts?" in endpoint:
                return {"artifacts": [{"name": "npm-release-candidate", "expired": expired}]}
            raise AssertionError(endpoint)

        with patch.object(release_workflow, "api", side_effect=api), \
                patch.object(release_workflow.subprocess, "check_output", return_value="tree\n"):
            return release_workflow.verified_pr_candidate("owner/repo", MERGED)

    def test_automation_run_reuses_exact_candidate_without_rust_rebuild(self):
        self.assertEqual(self.select(), ("9", HEAD))

    def test_foreign_incomplete_failed_or_unrelated_run_cannot_be_promoted(self):
        for change in ({"head_repository": {"full_name": "fork/repo"}}, {"status": "in_progress"},
                       {"conclusion": "failure"}, {"path": ".github/workflows/other.yml"},
                       {"head_branch": "other"}, {"event": "pull_request"}):
            with self.subTest(change=change):
                self.assertEqual(self.select(run_change=change), ("", ""))

    def test_status_must_bind_success_to_same_repository_run(self):
        for change in ({"state": "failure"}, {"state": "pending"},
                       {"target_url": "https://github.com/fork/repo/actions/runs/9"}, {"target_url": None}):
            self.assertEqual(self.select(status_change=change), ("", ""))
        self.assertEqual(self.select(expired=True), ("", ""))


class Promotion(Context):
    def setUp(self):
        super().setUp()
        self.events = []
        self.record = {"changed": True, "head_sha": HEAD, "pr_number": 7,
                       "codux_version": "0.1.19", "upstream_version": "0.2.0"}
        self.pr = pull(state(1))
        self.run = {"id": 9, "head_sha": BASE, "head_branch": "main", "status": "completed", "conclusion": "success",
                    "head_repository": {"full_name": "owner/repo"}, "path": ".github/workflows/repair-upstream.yml",
                    "event": "workflow_dispatch"}
        self.current = BASE
        self.status = {"context": "Codux / Windows native", "state": "success",
                       "target_url": "https://github.com/owner/repo/actions/runs/9"}
        self.existing_runs = []
        self.has_artifact = True
        self.tree = "same"
        self.candidate_root = self.root / "candidate-public"
        self.candidate_root.mkdir()
        repair.write_json(self.candidate_root / "upstream.lock.json", {"version": "0.2.0"})

    def api(self, endpoint, data=None, method=None):
        self.events.append((endpoint, data, method))
        if endpoint.endswith("/actions/runs/9"):
            return self.run
        if endpoint == "repos/owner/repo":
            return {"default_branch": "main"}
        if endpoint.endswith("/commits/main"):
            return {"sha": self.current}
        if endpoint.endswith("/pulls/7"):
            return self.pr
        if endpoint.endswith("/status?per_page=100"):
            return {"statuses": [self.status]}
        if endpoint == "graphql":
            return {"data": {}}
        if endpoint.endswith("/pulls/7/merge"):
            return {"merged": True, "sha": MERGED}
        if "/git/commits/" in endpoint:
            return {"tree": {"sha": self.tree if endpoint.endswith(MERGED) else "same"}}
        if "/actions/runs?head_sha=" in endpoint:
            return {"workflow_runs": self.existing_runs}
        if endpoint.endswith("/dispatches"):
            return None
        raise AssertionError(endpoint)

    def command(self, args, **kwargs):
        if "upstream-report" in args:
            repair.write_json(self.root / ".build/promotion/upstream-report.json", self.record)
        return subprocess.CompletedProcess(args, 0)

    def complete(self, provenance_error=None):
        with patch.object(repair, "api", side_effect=self.api), \
                patch.object(repair, "artifact", return_value={} if self.has_artifact else None), \
                patch.object(repair.subprocess, "run", side_effect=self.command), \
                patch.object(repair, "checkout", return_value=self.candidate_root), \
                patch("candidate_provenance.verify", side_effect=provenance_error) as verify, \
                patch("publish_npm.validate", return_value=({"version": "0.1.19"}, [])):
            # A nonempty artifact record is required by the controller.
            with patch.object(repair, "artifact", return_value={"id": 1} if self.has_artifact else None):
                repair.complete(self.root)
        return verify

    def writes(self):
        return [event for event in self.events if event[1] is not None]

    def test_verifies_provenance_before_exact_head_merge_and_dispatches_both_deliveries(self):
        verify = self.complete()
        verify.assert_called_once()
        merge = next(event for event in self.writes() if event[0].endswith("/merge"))
        self.assertEqual(merge[1]["sha"], HEAD)
        self.assertEqual(merge[2], "PUT")
        dispatches = [event[0] for event in self.writes() if event[0].endswith("/dispatches")]
        self.assertEqual(len(dispatches), 2)
        self.assertIn("publish-npm.yml", dispatches[0])
        self.assertIn("playground.yml", dispatches[1])

    def test_failed_foreign_or_nondefault_run_never_merges(self):
        original = copy.deepcopy(self.run)
        for update in ({"conclusion": "failure"}, {"head_repository": {"full_name": "fork/repo"}},
                       {"head_branch": "feature"}, {"path": ".github/workflows/unknown.yml"}):
            self.run = {**original, **update}
            self.events.clear()
            with self.assertRaises(ValueError):
                self.complete()
            self.assertEqual(self.writes(), [])

    def test_moved_head_or_base_cannot_be_promoted(self):
        self.pr["head"]["sha"] = MERGED
        with self.assertRaises(ValueError):
            self.complete()
        self.assertEqual(self.writes(), [])
        self.pr["head"]["sha"] = HEAD
        self.current = MERGED
        self.events.clear()
        with self.assertRaises(ValueError):
            self.complete()
        self.assertEqual(self.writes(), [])

    def test_absent_archive_or_wrong_status_cannot_be_promoted(self):
        self.has_artifact = False
        with self.assertRaises(ValueError):
            self.complete()
        self.assertEqual(self.writes(), [])
        self.has_artifact = True
        self.status["target_url"] = "https://github.com/owner/repo/actions/runs/8"
        self.events.clear()
        with self.assertRaises(ValueError):
            self.complete()
        self.assertEqual(self.writes(), [])

    def test_bad_archive_provenance_stops_before_merge(self):
        with self.assertRaisesRegex(ValueError, "bad provenance"):
            self.complete(ValueError("bad provenance"))
        self.assertEqual(self.writes(), [])

    def test_promotion_retry_after_merge_does_not_merge_or_dispatch_twice(self):
        self.pr.update(state="closed", merged=True, merge_commit_sha=MERGED)
        self.current = MERGED
        self.existing_runs = [{"path": ".github/workflows/publish-npm.yml"}, {"path": ".github/workflows/playground.yml"}]
        self.complete()
        self.assertEqual(self.writes(), [])

    def test_changed_merge_tree_stops_publication(self):
        self.tree = "different"
        with self.assertRaisesRegex(ValueError, "Merged tree changed"):
            self.complete()
        self.assertFalse(any(event[0].endswith("/dispatches") for event in self.writes()))


class RepairTrigger(Context):
    def test_conflict_dispatch_requires_opt_in_and_preserves_release(self):
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled):
                before = (self.root / "release.json").read_bytes()
                with patch.dict(os.environ, REPAIR_ENABLED=enabled), \
                        patch.object(track_upstream, "describe", return_value={"label": "current"}), \
                        patch.object(track_upstream, "track", side_effect=prepare.PatchConflict("patch does not apply")), \
                        patch.object(track_upstream, "git", return_value=BASE), \
                        patch.object(track_upstream, "identity", return_value={"label": "current"}), \
                        patch.object(repair, "dispatch_repair") as dispatch, \
                        patch.object(release_workflow, "summary"):
                    # The normal tracker resolves the target before apply fails.
                    def fail(root, attempt):
                        attempt['target_upstream'] = '0.2.0'
                        raise prepare.PatchConflict('patch does not apply')
                    with patch.object(track_upstream, "track", side_effect=fail):
                        self.lock['patch_version'] = 1
                        repair.write_json(self.root / 'upstream.lock.json', self.lock)
                        if enabled == "true":
                            track_upstream.main(self.root)
                            dispatch.assert_called_once_with("rust-v0.2.0", BASE)
                        else:
                            with self.assertRaises(prepare.PatchConflict):
                                track_upstream.main(self.root)
                            dispatch.assert_not_called()
                self.assertEqual((self.root / "release.json").read_bytes(), before)


if __name__ == "__main__":
    # Fixture versions must not appear as the real workflow's outputs or summary.
    with patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY=""):
        unittest.main()
