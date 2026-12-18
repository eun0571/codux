"""Select release inputs and expose publication state without masking real failures."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess

from prepare_upstream import ROOT, version
from workflow_labels import identity

# Recovery may change packaging, never the verified binaries or runtime assets.
REPACKAGE_FILES = {
    ".github/workflows/publish-npm.yml", ".gitignore", "docs/RELEASE.md",
    "scripts/package_npm.py", "scripts/repackage_npm.py", "scripts/publish_npm.py",
    "scripts/npm_smoke.py", "scripts/release_workflow.py", "scripts/workflow_labels.py",
    "scripts/public_source.py",
}


def api(endpoint, data=None):
    args = ["gh", "api", endpoint]
    if data is not None:
        args += ["--method", "POST", "--input", "-"]
    result = subprocess.run(args, input=json.dumps(data) if data is not None else None,
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout) if result.stdout.strip() else None


def output(values):
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={str(value).lower() if isinstance(value, bool) else value}\n")


def summary(text):
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as stream:
            stream.write(text + "\n")


def artifact(repository, run_id, name):
    records = api(f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
    return next((item for item in records if item["name"] == name and not item["expired"]), None)


def verified_pr_candidate(repository, source_sha, root=ROOT):
    """Reuse only a successful same-repository PR with the identical merged tree."""
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=root, text=True).strip()
    pulls = api(f"repos/{repository}/commits/{source_sha}/pulls?per_page=100")
    for pull in pulls:
        if (not pull.get("merged_at") or pull["base"]["ref"] != os.environ["DEFAULT_BRANCH"]
                or pull["base"]["repo"]["full_name"] != repository
                or not pull["head"].get("repo") or pull["head"]["repo"]["full_name"] != repository):
            continue
        head = pull["head"]["sha"]
        commit = api(f"repos/{repository}/git/commits/{head}")
        if commit["tree"]["sha"] != tree:
            continue
        runs = api(f"repos/{repository}/actions/workflows/verify-pr.yml/runs?head_sha={head}"
                   "&event=pull_request&status=success&per_page=30")["workflow_runs"]
        for run in runs:
            if (run["status"] != "completed" or run["conclusion"] != "success"
                    or run["path"] != ".github/workflows/verify-pr.yml" or run["event"] != "pull_request"
                    or run["head_sha"] != head or run["head_repository"]["full_name"] != repository):
                continue
            # GitHub clears a run's pull_requests list after merge. The merged PR
            # above already binds its head to this exact successful run and tree.
            if artifact(repository, run["id"], "npm-release-candidate"):
                return str(run["id"]), head
        # Token-created update PRs are verified by their update workflow. Its
        # run head is the trusted controller base, while the native checkout is
        # the candidate. Require the exact-head status and archive provenance.
        statuses = api(f"repos/{repository}/commits/{head}/status?per_page=100")["statuses"]
        status = next((s for s in statuses if s["context"] == "Codux / Windows native"), None)
        prefix = f"https://github.com/{repository}/actions/runs/"
        target = (status or {}).get("target_url", "") or ""
        run_id = target.removeprefix(prefix)
        if not status or status["state"] != "success" or not target.startswith(prefix) or not run_id.isdecimal():
            continue
        run = api(f"repos/{repository}/actions/runs/{run_id}")
        from repair_upstream import trusted_run
        if (trusted_run(run, repository) and run["head_branch"] == os.environ["DEFAULT_BRANCH"]
                and artifact(repository, run_id, "npm-release-candidate")):
            return run_id, head
    return "", ""


def select(root=ROOT):
    release = json.loads((root / "release.json").read_bytes())
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    repository = os.environ["GITHUB_REPOSITORY"]
    if release.get("repository") != repository:
        raise ValueError("Release repository differs from the workflow repository")
    current = version(release["version"])
    resume = os.environ.get("RESUME_RUN", "").strip()
    repackage = os.environ.get("REPACKAGE_RUN", "").strip()
    if resume and repackage:
        raise ValueError("Choose either resume_run or repackage_run")
    if repackage and os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch":
        raise ValueError("Repackaging requires an explicit workflow dispatch")
    source_sha = os.environ["GITHUB_SHA"]
    binary_source_sha = source_sha
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        if os.environ.get("REQUESTED_VERSION") != release["version"]:
            raise ValueError("Requested version differs from the checked-out source")
        changed = True
    else:
        before = os.environ.get("BEFORE", "")
        if not before or set(before) == {"0"}:
            raise ValueError("First publication must be started manually")
        old = json.loads(subprocess.check_output(["git", "show", before + ":release.json"], cwd=root))
        previous = version(old["version"])
        if current < previous:
            raise ValueError("Release version must not decrease")
        changed = current > previous
    receipt_run = ""
    candidate_run = ""
    previous_run = resume or repackage
    if previous_run:
        if not previous_run.isdecimal() or int(previous_run) <= 0:
            raise ValueError("Archive run must be a positive workflow run ID")
        run = api(f"repos/{repository}/actions/runs/{previous_run}")
        if (run["path"] != ".github/workflows/publish-npm.yml" or run["status"] != "completed"
                or run["head_branch"] != os.environ["DEFAULT_BRANCH"]
                or run["head_repository"]["full_name"] != repository):
            raise ValueError("Reuse requires a completed release run from this repository's default branch")
        binary_source_sha = run["head_sha"]
        if repackage:
            if run["conclusion"] != "failure":
                raise ValueError("Repackage requires a failed release run")
            changed_files = subprocess.check_output(
                ["git", "diff", "--name-only", binary_source_sha, source_sha], cwd=root, text=True).splitlines()
            if set(changed_files) - REPACKAGE_FILES:
                raise ValueError("Runtime or build inputs changed; cannot reuse these binaries")
        else:
            source_sha = binary_source_sha
        # A workflow-only change is safe; changed build inputs require a new release.
        for name in ("release.json", "upstream.lock.json"):
            record = api(f"repos/{repository}/contents/{name}?ref={binary_source_sha}")
            if json.loads(base64.b64decode(record["content"])) != json.loads((root / name).read_bytes()):
                raise ValueError("Resume release inputs differ from the current source")
        if not artifact(repository, previous_run, "npm-release-candidate"):
            raise ValueError("Verified release artifacts are missing or expired; do not rebuild a partly published version")
        if not artifact(repository, previous_run, "npm-publication-state"):
            raise ValueError("Upload receipt missing; inspect the legacy run before retrying publication")
        receipt_run = resume  # Repackaging validates the old receipt but creates a new one.
    elif int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")) > 1:
        if artifact(repository, os.environ["GITHUB_RUN_ID"], "npm-publication-state"):
            receipt_run = os.environ["GITHUB_RUN_ID"]
    if changed and not previous_run:
        candidate_run, candidate_sha = verified_pr_candidate(repository, source_sha, root)
        if candidate_run:
            binary_source_sha = candidate_sha
    result = {"publish": changed, **identity(root, release, lock),
              "artifact_run": resume or candidate_run or os.environ["GITHUB_RUN_ID"], "receipt_run": receipt_run,
              "source_sha": source_sha, "resume": bool(resume), "repackage": bool(repackage),
              "repackage_run": repackage, "binary_source_sha": binary_source_sha,
              "reuse_candidate": bool(candidate_run)}
    output(result)
    action = ('Repackage verified binaries; reject accepted or published uploads.' if repackage else
              'Resume verified archives; no rebuild.' if resume else
              'Reuse successful PR archives with the identical source tree; no rebuild.' if candidate_run else
              'Build and verify before publishing.' if changed else 'Version unchanged; no build or publication.')
    summary(f"## {'npm repackage' if repackage else 'npm recheck' if resume else 'npm release'} | {result['label']}\n\n"
            f"{action}\n\nSource commit: `{source_sha}`. Archive run: `{result['artifact_run']}`.\n\n"
            f"Binary source: `{binary_source_sha}`.\n\n"
            "The release is complete only when the publication summary says **Published**.")
    return result


def report(root=ROOT):
    release = json.loads((root / "release.json").read_bytes())
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    receipt = root / ".build/npm-state/publication.json"
    result = json.loads(receipt.read_bytes()) if receipt.exists() else {}
    # Job failure (including a failed state upload) always wins over an earlier receipt.
    job = os.environ.get("PUBLISH_RESULT", "failure")
    state = result.get("status") if job == "success" else "failed"
    if result and (result.get("repository") != release["repository"] or result.get("version") != release["version"]):
        state = "failed"
        result["detail"] = "Publication receipt does not match the current release."
    if state not in ("pending", "published"):
        state = "failed"
    label = {"pending": "Waiting for npm - NOT published", "published": "Published",
             "failed": "Failed - inspect the failed job"}[state]
    description = {"pending": "Waiting for npm; accepted uploads retained for recheck",
                   "published": "Published; all npm archives and tags verified",
                   "failed": "Build or publication failed; inspect the release summary"}[state]
    repository = os.environ["GITHUB_REPOSITORY"]
    run_url = f"https://github.com/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    context = f"Codux / npm {release['version']}"
    for sha in dict.fromkeys((os.environ["SOURCE_SHA"], os.environ["GITHUB_SHA"])):
        api(f"repos/{repository}/statuses/{sha}", {
            "state": {"pending": "pending", "published": "success", "failed": "failure"}[state],
            "context": context, "description": description, "target_url": run_url,
        })
    detail = result.get("detail", "See the failed build or publication step.")
    summary(f"## Codux {release['version']}: {label}\n\n"
            f"| Item | Result |\n| --- | --- |\n| Codex source | {lock['version']} |\n"
            f"| UI patch | {lock['patch_version']} |\n| Source commit | `{os.environ['SOURCE_SHA']}` |\n"
            f"| npm publication | **{label}** |\n| Build | {'Verified artifacts' if job == 'success' else 'See job results'} |\n\n"
            f"{detail}\n\n"
            + ("The workflow handled the delay successfully; that does **not** mean the release is published. "
               "The npm commit status remains pending. The six-hour maintenance check will resume these exact archives. "
               f"To recheck sooner, run **1. Release to npm** with version `{release['version']}` and "
               f"resume_run `{os.environ['GITHUB_RUN_ID']}`.\n" if state == "pending" else ""))
    return state


def retry(root=ROOT):
    """Reuse the existing maintenance schedule; never retry real publication failures."""
    release = json.loads((root / "release.json").read_bytes())
    heading = f"## npm status | {identity(root)['label']}\n\n"
    repository = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["DEFAULT_BRANCH"]
    records = api(f"repos/{repository}/actions/workflows/publish-npm.yml/runs?branch={branch}&per_page=30")["workflow_runs"]
    if any(run["status"] != "completed" for run in records):
        summary(heading + "A release is already running or queued. No additional run was started.")
        return False
    if records and records[0].get("conclusion") in ("failure", "cancelled", "timed_out", "action_required"):
        # Selection/receipt restoration can fail before a new npm status exists.
        # Never fall back to an older pending status and loop over that failure.
        summary(heading + "The latest release run needs attention. Automatic retry is paused.\n\n"
                f"[Inspect the run](https://github.com/{repository}/actions/runs/{records[0]['id']})")
        return False
    context = f"Codux / npm {release['version']}"
    seen = set()
    for run in records:
        if run["head_sha"] in seen:
            continue
        seen.add(run["head_sha"])
        statuses = api(f"repos/{repository}/commits/{run['head_sha']}/status?per_page=100")["statuses"]
        status = next((s for s in statuses if s["context"] == context), None)
        if status is None:
            continue
        if status["state"] != "pending" or not status["description"].startswith("Waiting for npm;"):
            summary(heading + f"{status['description']}\n\n[Release details]({status['target_url']})")
            return False
        receipt_run = status["target_url"].removeprefix(f"https://github.com/{repository}/actions/runs/")
        if not receipt_run.isdecimal() or not artifact(repository, receipt_run, "npm-publication-state"):
            raise ValueError("Pending publication receipt is missing; manual inspection required")
        api(f"repos/{repository}/actions/workflows/publish-npm.yml/dispatches", {
            "ref": branch, "inputs": {"version": release["version"], "resume_run": receipt_run},
        })
        summary(heading + f"Rechecking Codux {release['version']} using the accepted upload receipt "
                f"from run {receipt_run}. No rebuild or duplicate upload was requested.")
        return True
    summary(heading + "No pending npm receipt for the current version. No release was started.")
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "report", "retry"))
    action = parser.parse_args().action
    result = globals()[action]()
    if action == "report" and result == "failed":
        raise SystemExit(1)
