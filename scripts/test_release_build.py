"""Offline regressions for lean packages and verified PR artifact promotion."""
import copy
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import candidate_provenance as provenance
import manage
import native_package
import release_workflow as workflow
import v8_inputs


class V8Inputs(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.cache = self.root / "cache"
        (self.source / "codex-rs").mkdir(parents=True)
        (self.source / "codex-rs/Cargo.lock").write_text(
            '[[package]]\nname = "v8"\nversion = "152.2.0"\n', encoding="utf-8")
        self.pins = self.source / "third_party/v8/rusty_v8_152_2_0_release_manifests.sha256"
        self.pins.parent.mkdir(parents=True)
        self.target = "x86_64-pc-windows-msvc"

    def fixture(self, target=None, manifest=None):
        self.target = target or self.target
        profile = "ptrcomp_sandbox_release"
        self.archive = (f"rusty_v8_{profile}_{self.target}.lib.gz" if "windows" in self.target
                        else f"librusty_v8_{profile}_{self.target}.a.gz")
        self.binding = f"src_binding_{profile}_{self.target}.rs"
        self.manifest = f"rusty_v8_{profile}_{self.target}.sha256"
        self.assets = {self.archive: b"compressed archive", self.binding: b"matching binding"}
        if manifest is None:
            # Preserve raw CRLF bytes when authenticating Windows release manifests.
            manifest = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\r\n"
                               for name, data in self.assets.items()).encode()
        self.assets[self.manifest] = manifest
        self.pins.write_text(f"{hashlib.sha256(manifest).hexdigest()}  {self.manifest}\n", encoding="utf-8")
        return self.cache / f"rusty-v8-152.2.0-{self.target}"

    def download(self, url, *, timeout):
        self.assertEqual(timeout, 120)
        self.assertTrue(url.startswith("https://github.com/openai/codex/releases/download/rusty-v8-v152.2.0/"))
        name = url.rsplit("/", 1)[1].split("?", 1)[0]
        return io.BytesIO(self.assets[name])

    def resolve(self, environ=None):
        return v8_inputs.cargo_env(self.source, self.target, self.cache, environ or {})

    def test_verified_pairs_are_cached_for_native_targets(self):
        for target in ("x86_64-pc-windows-msvc", "x86_64-unknown-linux-gnu", "aarch64-apple-darwin"):
            with self.subTest(target=target):
                directory = self.fixture(target)
                with patch.object(v8_inputs, "urlopen", side_effect=self.download) as download:
                    env = self.resolve()
                self.assertEqual(download.call_count, 3)
                self.assertEqual(env, {"RUSTY_V8_ARCHIVE": str(directory / self.archive),
                                       "RUSTY_V8_SRC_BINDING_PATH": str(directory / self.binding)})
                with patch.object(v8_inputs, "urlopen", side_effect=AssertionError("Cached inputs must work offline")):
                    self.assertEqual(self.resolve(), env)

    def test_corrupt_cached_binding_and_manifest_are_refetched(self):
        directory = self.fixture()
        with patch.object(v8_inputs, "urlopen", side_effect=self.download):
            self.resolve()
        for name in (self.binding, self.manifest):
            with self.subTest(name=name):
                (directory / name).write_bytes(b"corrupt")
                with patch.object(v8_inputs, "urlopen", side_effect=self.download) as download:
                    self.resolve()
                self.assertEqual(download.call_count, 1)
                self.assertEqual((directory / name).read_bytes(), self.assets[name])

    def test_untrusted_download_does_not_replace_cache_or_fetch_artifacts(self):
        directory = self.fixture()
        directory.mkdir(parents=True)
        (directory / self.manifest).write_bytes(b"old invalid manifest")
        with patch.object(v8_inputs, "urlopen", return_value=io.BytesIO(b"untrusted manifest")) as download:
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                self.resolve()
        self.assertEqual(download.call_count, 1)
        self.assertEqual((directory / self.manifest).read_bytes(), b"old invalid manifest")
        self.assertFalse(list(directory.glob("*.partial")))
        self.assertFalse((directory / self.archive).exists())

    def test_manifest_must_describe_exactly_one_matching_pair(self):
        malformed = [b"", b"not a checksum\n", ("0" * 64 + "  wrong.lib.gz\n").encode(),
                     (("0" * 64 + "  duplicate.rs\n") * 2).encode()]
        for manifest in malformed:
            with self.subTest(manifest=manifest):
                self.fixture(manifest=manifest)
                with patch.object(v8_inputs, "urlopen", side_effect=self.download) as download:
                    with self.assertRaises(RuntimeError):
                        self.resolve()
                self.assertEqual(download.call_count, 1)

    def test_incomplete_or_skipped_v8_inputs_stop_before_network(self):
        self.fixture()
        invalid = [{"RUSTY_V8_ARCHIVE": "archive"}, {"RUSTY_V8_SRC_BINDING_PATH": "binding"},
                   {"RUSTY_V8_SKIP_DOWNLOAD": "1"}]
        with patch.object(v8_inputs, "urlopen") as download:
            for environ in invalid:
                with self.subTest(environ=environ), self.assertRaises(RuntimeError):
                    self.resolve(environ)
            for environ in ({"V8_FROM_SOURCE": "1"},
                            {"RUSTY_V8_ARCHIVE": "archive", "RUSTY_V8_SRC_BINDING_PATH": "binding"}):
                self.assertEqual(self.resolve(environ), {})
        download.assert_not_called()

    def test_missing_pin_or_ambiguous_version_stops_before_network(self):
        self.fixture()
        self.pins.write_bytes(b"")
        with patch.object(v8_inputs, "urlopen") as download:
            with self.assertRaisesRegex(RuntimeError, "No pinned"):
                self.resolve()
            with (self.source / "codex-rs/Cargo.lock").open("a", encoding="utf-8") as stream:
                stream.write('[[package]]\nname = "v8"\nversion = "153.0.0"\n')
            with self.assertRaisesRegex(RuntimeError, "exactly one"):
                self.resolve()
        download.assert_not_called()

    def test_build_environment_uses_verified_pair_and_restores_process_state(self):
        self.fixture()
        package = SimpleNamespace()
        targets = SimpleNamespace(TARGET_SPECS={self.target: object()})
        before_path = sys.path[:]
        initial = {"CODEX_REPO_ROOT": "previous source", "GIT_CONFIG_COUNT": "1",
                   "GIT_CONFIG_KEY_0": "existing.key", "GIT_CONFIG_VALUE_0": "existing value"}
        with patch.dict(os.environ, initial, clear=True), \
                patch.dict(sys.modules, {"codex_package": package, "codex_package.targets": targets}), \
                patch.object(manage, "SOURCE", self.source), patch.object(manage, "BUILD", self.root), \
                patch.object(manage, "run", return_value=f"host: {self.target}"), \
                patch.object(v8_inputs, "urlopen", side_effect=self.download):
            rust, env, target = manage.build_environment({"rust_toolchain": "1.99.1"})
            self.assertEqual(dict(os.environ), initial)
            self.assertEqual(sys.path, before_path)
            self.assertEqual(rust, self.source / "codex-rs")
            self.assertEqual(target, self.target)
            self.assertEqual(env["RUSTUP_TOOLCHAIN"], "1.99.1")
            self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
            self.assertEqual(env["GIT_CONFIG_KEY_1"], "safe.directory")
            self.assertEqual(Path(env["RUSTY_V8_ARCHIVE"]).read_bytes(), self.assets[self.archive])
            self.assertEqual(Path(env["RUSTY_V8_SRC_BINDING_PATH"]).read_bytes(), self.assets[self.binding])
            targets.TARGET_SPECS = {}
            with self.assertRaisesRegex(RuntimeError, "Unsupported package target"):
                manage.build_environment({"rust_toolchain": "1.99.1"})
            self.assertEqual(dict(os.environ), initial)
            self.assertEqual(sys.path, before_path)


class RegressionGate(unittest.TestCase):
    def test_compile_failure_stops_before_diagnostic_or_packaging(self):
        failure = subprocess.CalledProcessError(101, ["cargo", "test", "--no-run"])
        with patch.object(manage, "run", side_effect=failure) as run, \
                patch.object(manage, "collect_snapshot_diagnostics") as diagnostics:
            with self.assertRaises(subprocess.CalledProcessError):
                manage.run_tui_regressions([], Path("source"), {})
        self.assertEqual(run.call_count, 1)
        diagnostics.assert_not_called()

    def test_diagnostics_cannot_turn_failed_regressions_into_a_package(self):
        for diagnostic_failure in [False, True]:
            with self.subTest(diagnostic_failure=diagnostic_failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "rust"
                snapshot = source / "tui/src/snapshots/fixture.snap"
                snapshot.parent.mkdir(parents=True)
                snapshot.write_bytes(b"expected snapshot")
                calls = []
                normal_failure = "thread_transcript::"
                inherited = {"INSTA_FORCE_PASS": "1", "INSTA_UPDATE": "always"}

                def run(*args, **kwargs):
                    env = kwargs["env"]
                    calls.append((args, env.copy()))
                    if env["INSTA_FORCE_PASS"] == "1":
                        self.assertIn(normal_failure, args)
                        self.assertEqual(env["INSTA_UPDATE"], "new")
                        self.assertIn("--show-output", args)
                        snapshot.with_suffix(".snap.new").write_bytes(b"actual snapshot")
                        if diagnostic_failure:
                            raise subprocess.CalledProcessError(101, args)
                    else:
                        self.assertEqual(env["INSTA_UPDATE"], "no")
                        if normal_failure in args:
                            raise subprocess.CalledProcessError(101, args)

                with patch.object(manage, "BUILD", root / "build"), patch.object(manage, "run", side_effect=run):
                    with self.assertRaisesRegex(RuntimeError, "packaging was not started"):
                        manage.run_tui_regressions([], source, inherited)
                self.assertEqual(snapshot.read_bytes(), b"expected snapshot")
                self.assertEqual((root / "build/logs/snapshots/tui/src/snapshots/fixture.snap.new").read_bytes(),
                                 b"actual snapshot")
                self.assertEqual(inherited, {"INSTA_FORCE_PASS": "1", "INSTA_UPDATE": "always"})
                self.assertEqual(sum(env["INSTA_FORCE_PASS"] == "1" for _, env in calls), 1)
                self.assertFalse(any("--ignored" in args for args, _ in calls))


class Packages(unittest.TestCase):
    def test_required_helpers_without_standalone_executor(self):
        for platform in ("windows", "linux", "macos"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                windows = platform == "windows"
                spec = SimpleNamespace(is_windows=windows, is_linux=platform == "linux", target=platform,
                                       exe_suffix=".exe" if windows else "", rg_name="rg.exe" if windows else "rg")
                names = {"codex", "codex-code-mode-host"}
                names |= ({"codex-command-runner", "codex-windows-sandbox-setup"} if windows else
                          {"bwrap"} if platform == "linux" else set())
                self.assertEqual(set(native_package.binary_paths(spec)), names)
                # Windows filesystems cannot preserve POSIX executable bits.
                if os.name == "nt" and not windows:
                    continue
                for name in names:
                    (root / f"{name}{spec.exe_suffix}").write_bytes(name.encode())
                rg = root / "ripgrep"
                rg.write_bytes(b"rg")
                package = root / "package"
                native_package.assemble(package, "0.1.17", spec, root, rg)
                self.assertNotIn("execServer", json.loads((package / "codex-package.json").read_bytes()))
                self.assertFalse(list(package.rglob("*exec-server*")))
                for name, relative in native_package.binary_paths(spec).items():
                    self.assertEqual((package / relative).read_bytes(), name.encode())
                (package / "bin" / f"codex-code-mode-host{spec.exe_suffix}").unlink()
                with self.assertRaisesRegex(ValueError, "Missing"):
                    native_package.validate(package, "0.1.17", spec)

    def test_missing_helper_fails_before_creating_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            spec = SimpleNamespace(is_windows=True, is_linux=False, target="windows", exe_suffix=".exe", rg_name="rg.exe")
            (root / "codex.exe").write_bytes(b"cli")
            with self.assertRaisesRegex(ValueError, "prebuilt"):
                native_package.assemble(root / "package", "0.1.17", spec, root, root / "rg.exe")
            self.assertFalse((root / "package").exists())


class Provenance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / "archives"
        self.directory.mkdir()
        (self.directory / "native.tgz").write_bytes(b"verified archive")
        (self.directory / "command.tgz").write_bytes(b"verified launcher")
        (self.directory / "SHA256SUMS.txt").write_text("checksums", encoding="utf-8")
        for name in ("release.json", "upstream.lock.json"):
            (self.root / name).write_text('{"version":"0.1.17"}', encoding="utf-8")
        self.env = patch.dict(os.environ, GITHUB_REPOSITORY="owner/repo", GITHUB_RUN_ID="123")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.git = patch.object(provenance, "git_value", side_effect=lambda root, value: "tree" if value.endswith("{tree}") else "head")
        self.git.start()
        self.addCleanup(self.git.stop)
        self.record = provenance.record(self.directory, self.root)

    def verify(self):
        provenance.verify(self.directory, "head", "123", self.root)

    def test_accepts_same_tree_after_squash_merge(self):
        # Verification compares the merged tree, while the binary source remains the PR head.
        self.verify()

    def test_rejects_changed_archive(self):
        (self.directory / "native.tgz").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_extra_archive(self):
        (self.directory / "extra.tgz").write_bytes(b"extra")
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_missing_archive(self):
        (self.directory / "native.tgz").unlink()
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_changed_release_inputs(self):
        (self.root / "upstream.lock.json").write_text('{"version":"different"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_wrong_identity(self):
        for key, replacement in (("repository", "fork/repo"), ("run_id", "456"),
                                 ("source_sha", "old"), ("source_tree", "changed"), ("schema", 2)):
            with self.subTest(key=key):
                value = {**self.record, key: replacement}
                (self.directory / provenance.MANIFEST).write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.verify()

    def test_rejects_missing_or_duplicate_provenance(self):
        manifest = self.directory / provenance.MANIFEST
        manifest.unlink()
        with self.assertRaises(ValueError):
            self.verify()
        provenance.record(self.directory, self.root)
        other = self.directory / "other"
        other.mkdir()
        (other / provenance.MANIFEST).write_bytes(manifest.read_bytes())
        with self.assertRaises(ValueError):
            self.verify()


class CandidateSelection(unittest.TestCase):
    def setUp(self):
        self.pull = {"number": 5, "merged_at": "date", "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
                     "head": {"sha": "head", "repo": {"full_name": "owner/repo"}}}
        self.run = {"id": 123, "status": "completed", "conclusion": "success", "head_sha": "head",
                    "path": ".github/workflows/verify-pr.yml", "event": "pull_request",
                    "head_repository": {"full_name": "owner/repo"},
                    "pull_requests": [{"number": 5, "head": {"sha": "head"}}]}
        self.tree = "tree"
        self.artifact = {"name": "npm-release-candidate", "expired": False}

    def api(self, endpoint):
        if "/pulls?" in endpoint:
            return [self.pull]
        if "/git/commits/" in endpoint:
            return {"tree": {"sha": self.tree}}
        if "/workflows/" in endpoint:
            return {"workflow_runs": [self.run]}
        if "/artifacts?" in endpoint:
            return {"artifacts": [self.artifact]}
        if "/status?" in endpoint:
            return {"statuses": []}
        raise AssertionError(endpoint)

    def select(self):
        with patch.dict(os.environ, DEFAULT_BRANCH="main"), patch.object(workflow, "api", side_effect=self.api), \
                patch.object(workflow.subprocess, "check_output", return_value="tree\n"):
            return workflow.verified_pr_candidate("owner/repo", "merged")

    def test_uses_successful_merged_pr(self):
        self.assertEqual(self.select(), ("123", "head"))

    def test_merged_run_with_cleared_pull_list_can_be_promoted(self):
        self.run["pull_requests"] = []
        self.assertEqual(self.select(), ("123", "head"))

    def test_different_tree_builds_fresh(self):
        self.tree = "different"
        self.assertEqual(self.select(), ("", ""))

    def test_expired_or_wrong_artifact_builds_fresh(self):
        self.artifact["expired"] = True
        self.assertEqual(self.select(), ("", ""))
        self.artifact = {"name": "unrelated", "expired": False}
        self.assertEqual(self.select(), ("", ""))

    def test_rejects_unmerged_fork_and_wrong_base(self):
        original = copy.deepcopy(self.pull)
        for part, key, value in ((None, "merged_at", None), ("head", "repo", {"full_name": "fork/repo"}),
                                 ("head", "repo", None), ("base", "ref", "other"),
                                 ("base", "repo", {"full_name": "fork/repo"})):
            with self.subTest(part=part, key=key, value=value):
                self.pull = copy.deepcopy(original)
                (self.pull[part] if part else self.pull)[key] = value
                self.assertEqual(self.select(), ("", ""))

    def test_rejects_untrusted_run(self):
        original = copy.deepcopy(self.run)
        for key, value in (("status", "in_progress"), ("conclusion", "failure"), ("head_sha", "old"),
                           ("path", ".github/workflows/other.yml"), ("event", "workflow_dispatch"),
                           ("head_repository", {"full_name": "fork/repo"})):
            with self.subTest(key=key):
                self.run = {**copy.deepcopy(original), key: value}
                self.assertEqual(self.select(), ("", ""))


class ReleaseSelection(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = {"version": "0.1.17", "repository": "owner/repo"}
        self.lock = {"version": "0.172.0", "patch_version": 68}
        for name, value in (("release.json", self.release), ("upstream.lock.json", self.lock)):
            (self.root / name).write_text(json.dumps(value), encoding="utf-8")
        environment = patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": "merged",
            "GITHUB_RUN_ID": "456", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "REQUESTED_VERSION": "0.1.17", "DEFAULT_BRANCH": "main", "RESUME_RUN": "", "REPACKAGE_RUN": "",
            "GITHUB_OUTPUT": "", "GITHUB_STEP_SUMMARY": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def test_promotes_verified_candidate(self):
        with patch.object(workflow, "verified_pr_candidate", return_value=("123", "head")):
            result = workflow.select(self.root)
        self.assertTrue(result["reuse_candidate"])
        self.assertEqual(result["artifact_run"], "123")
        self.assertEqual(result["binary_source_sha"], "head")
        self.assertEqual(result["source_sha"], "merged")
        self.assertFalse(result["resume"])

    def test_no_candidate_builds_in_release_run(self):
        with patch.object(workflow, "verified_pr_candidate", return_value=("", "")):
            result = workflow.select(self.root)
        self.assertFalse(result["reuse_candidate"])
        self.assertEqual(result["artifact_run"], "456")

    def test_unchanged_version_skips_candidate_lookup(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", BEFORE="previous"), \
                patch.object(workflow.subprocess, "check_output", return_value=json.dumps(self.release)), \
                patch.object(workflow, "verified_pr_candidate") as candidate:
            result = workflow.select(self.root)
        self.assertFalse(result["publish"])
        candidate.assert_not_called()

    def test_resume_retains_receipt_without_candidate_lookup(self):
        responses = [{"path": ".github/workflows/publish-npm.yml", "status": "completed",
                      "head_branch": "main", "head_repository": {"full_name": "owner/repo"},
                      "head_sha": "release-head"}]
        responses += [{"content": base64.b64encode(json.dumps(value).encode()).decode()}
                      for value in (self.release, self.lock)]
        responses += [{"artifacts": [{"name": name, "expired": False}]}
                      for name in ("npm-release-candidate", "npm-publication-state")]
        with patch.dict(os.environ, RESUME_RUN="789"), patch.object(workflow, "api", side_effect=responses), \
                patch.object(workflow, "verified_pr_candidate") as candidate:
            result = workflow.select(self.root)
        candidate.assert_not_called()
        self.assertTrue(result["resume"])
        self.assertFalse(result["reuse_candidate"])
        self.assertEqual(result["artifact_run"], "789")
        self.assertEqual(result["receipt_run"], "789")
        self.assertEqual(result["source_sha"], "release-head")


if __name__ == "__main__":
    with patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY=""):
        unittest.main()
