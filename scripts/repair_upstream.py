"""Bounded API repairs, isolated source transfer, and verified update promotion."""
import argparse
import base64
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import time

from prepare_upstream import ROOT, UPSTREAM, digest, encoded_json, finalize, git, release_lockfile, safe_path, version
from release_workflow import artifact, output, summary

MAX_ATTEMPTS = 2
MAX_BYTES = 32 * 1024 * 1024
MARKER = re.compile(r"<!-- codux-ai-repair\n(.*?)\n-->", re.S)
WORKFLOWS = {".github/workflows/repair-upstream.yml", ".github/workflows/track-upstream.yml"}
SHA = re.compile(r"[0-9a-f]{40}")


def api(endpoint, data=None, method=None):
    command = ["gh", "api", endpoint]
    if data is not None:
        command += ["--method", method or "POST", "--input", "-"]
    result = subprocess.run(command, input=encoded_json(data) if data is not None else None,
                            capture_output=True, check=True)
    return json.loads(result.stdout) if result.stdout.strip() else None


def repository():
    value = os.environ["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
        raise ValueError("Invalid repository")
    return value


def run_url(run=None):
    return f"https://github.com/{repository()}/actions/runs/{run or os.environ['GITHUB_RUN_ID']}"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded_json(value))


def official_target(tag):
    if not tag.startswith("rust-v"):
        raise ValueError("Expected an official stable Codex tag")
    version(tag.removeprefix("rust-v"))
    release = api(f"repos/openai/codex/releases/tags/{tag}")
    if release["draft"] or release["prerelease"] or release["tag_name"] != tag:
        raise ValueError("Only official stable releases can be repaired automatically")
    commit = api(f"repos/openai/codex/commits/{tag}")["sha"]
    if not SHA.fullmatch(commit):
        raise ValueError("Invalid upstream commit")
    return commit


def unchanged_base(base):
    info = api(f"repos/{repository()}")
    branch = info["default_branch"]
    current = api(f"repos/{repository()}/commits/{branch}")
    if not SHA.fullmatch(base) or current["sha"] != base:
        raise ValueError("Default branch changed; inspect or restart from its current source")
    return branch, current


def read_state(pr):
    matches = MARKER.findall(pr.get("body") or "")
    if len(matches) != 1:
        raise ValueError("Repair PR does not contain exactly one attempt record")
    state = json.loads(matches[0])
    if state.get("schema") != 1 or type(state.get("attempts")) is not int or not 0 <= state["attempts"] <= MAX_ATTEMPTS:
        raise ValueError("Invalid repair attempt record")
    if (pr["state"] != "open" or pr["base"]["repo"]["full_name"] != repository()
            or (pr["head"].get("repo") or {}).get("full_name") != repository()
            or pr["head"]["ref"] != state["branch"]):
        raise ValueError("Repair requires an open same-repository update PR")
    return state


def body(state):
    return (f"Ports the Codux UI patch to **Codex {state['tag'].removeprefix('rust-v')}**.\n\n"
            f"State: **{state['status']}**. API attempts reserved: **{state['attempts']}/{MAX_ATTEMPTS}**.\n\n"
            "Windows regressions, release build, renderer/installation checks and browser checks must pass "
            "before this update can be promoted. A successful repair alone does not publish npm packages.\n\n"
            f"[Latest repair run]({state.get('run_url', run_url())})\n\n"
            "<!-- codux-ai-repair\n" + json.dumps(state, sort_keys=True) + "\n-->")


def save_state(number, state):
    api(f"repos/{repository()}/pulls/{number}", {"body": body(state)}, "PATCH")


def commit_files(base_tree, parent, files, message):
    tree = api(f"repos/{repository()}/git/trees", {
        "base_tree": base_tree,
        "tree": [{"path": name, "mode": "100644", "type": "blob", "content": data.decode("utf-8")}
                 for name, data in files.items()],
    })
    return api(f"repos/{repository()}/git/commits", {
        "message": message, "tree": tree["sha"], "parents": [parent],
    })["sha"]


def claim(root=ROOT):
    """Reserve paid work before starting it; the PR survives runner and API failures."""
    if os.environ.get("REPAIR_ENABLED") != "true":
        summary("AI repair is disabled. Set CODUX_AI_REPAIR_ENABLED to true to opt in.")
        output({"run": False})
        return None
    model = os.environ.get("REPAIR_MODEL", "")
    if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,160}", model):
        raise ValueError("Set a valid CODUX_AI_REPAIR_MODEL before reserving API work")
    base, tag = os.environ["BASE_SHA"], os.environ["TARGET_TAG"]
    default, current = unchanged_base(base)
    if git(root, "rev-parse", "HEAD") != base:
        raise ValueError("Controller checkout differs from the approved base")
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    target = official_target(tag)
    if version(tag.removeprefix("rust-v")) <= version(lock["version"]):
        raise ValueError("Target must be newer than the pinned source")
    branch = f"automation/codex-{tag.removeprefix('rust-v')}-{base[:12]}"
    pulls = []
    for page in range(1, 11):
        batch = api(f"repos/{repository()}/pulls?state=all&per_page=100&page={page}")
        pulls.extend(batch)
        if len(batch) < 100:
            break
    else:
        raise ValueError("Too many PRs to verify the attempt history safely")
    matching = [p for p in pulls if p["head"]["ref"] == branch and
                (p["head"].get("repo") or {}).get("full_name") == repository()]
    if matching:
        pr = api(f"repos/{repository()}/pulls/{matching[0]['number']}")
        state = read_state(pr)
        if (state["base"] != base or state["target"] != target or state["tag"] != tag
                or state["patch_sha256"] != lock["patch_sha256"]):
            raise ValueError("Existing repair is bound to different source inputs")
        if state["head"] != pr["head"]["sha"]:
            raise ValueError("PR was edited outside the repair workflow; preserve the manual changes")
    else:
        if any(p["state"] == "open" and p["head"]["ref"].startswith(("automation/codex-", "port/codex-"))
               and (p["head"].get("repo") or {}).get("full_name") == repository() for p in pulls):
            raise ValueError("Another upstream PR is open; finish it before starting paid work")
        release = json.loads((root / "release.json").read_bytes())
        major, minor, patch = version(release["version"])
        release["version"] = f"{major}.{minor}.{patch + 1}"
        head = commit_files(current["commit"]["tree"]["sha"], base,
                            {"release.json": encoded_json(release)}, f"Reserve Codex {tag} repair (not verified)")
        api(f"repos/{repository()}/git/refs", {"ref": "refs/heads/" + branch, "sha": head})
        state = {"schema": 1, "base": base, "target": target, "tag": tag, "branch": branch,
                 "head": head, "attempts": 0, "history": [], "patch_sha256": lock["patch_sha256"], "status": "reserved"}
        pr = api(f"repos/{repository()}/pulls", {
            "title": f"Codux {release['version']} / Codex {tag.removeprefix('rust-v')}: API repair",
            "head": branch, "base": default, "draft": True, "body": body(state),
        })
    if state["attempts"] >= MAX_ATTEMPTS or state["status"] == "verified":
        summary(f"Repair PR #{pr['number']}: {state['status']}; no additional API attempt reserved.")
        output({"run": False, "pr_number": pr["number"]})
        return None
    state["attempts"] += 1
    state["status"] = "repairing"
    state["reservation"] = {"run_id": os.environ["GITHUB_RUN_ID"],
                            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
                            "slot": os.environ["REPAIR_SLOT"], "attempt": state["attempts"], "model": model}
    state["run_url"] = run_url()
    state["history"].append(copy.deepcopy(state["reservation"]))
    save_state(pr["number"], state)
    value = {**state, "pr_number": pr["number"]}
    write_json(root / ".build/repair/claim.json", value)
    output({"run": True, "pr_number": pr["number"], "attempt": state["attempts"], "model": model,
            "retry_allowed": state["attempts"] < MAX_ATTEMPTS})
    summary(f"Reserved API attempt {state['attempts']}/{MAX_ATTEMPTS} for Codex {tag}: [PR #{pr['number']}]({pr['html_url']}).")
    return value


def check_claim(value, *, allow_new_head=False):
    reservation = value["reservation"]
    if (reservation["run_id"] != os.environ["GITHUB_RUN_ID"] or
            reservation["run_attempt"] != os.environ.get("GITHUB_RUN_ATTEMPT", "1") or
            reservation["slot"] != os.environ["REPAIR_SLOT"]):
        raise ValueError("Stale API reservation; rerun the whole workflow to reserve remaining budget")
    pr = api(f"repos/{repository()}/pulls/{value['pr_number']}")
    state = read_state(pr)
    if state["reservation"] != reservation or state["target"] != value["target"] or state["base"] != value["base"]:
        raise ValueError("API reservation has been superseded")
    expected = state["head"] if allow_new_head else value["head"]
    if pr["head"]["sha"] != expected:
        raise ValueError("Candidate head changed; refusing to overwrite it")
    unchanged_base(value["base"])
    return pr, state


def checkout(path, remote, sha):
    if not SHA.fullmatch(sha):
        raise ValueError("Expected an immutable commit")
    path.mkdir(parents=True, exist_ok=False)
    git(path, "init", "--quiet")
    git(path, "fetch", "--depth=1", remote, sha)
    git(path, "checkout", "--detach", sha)
    return path


def blob(source, commit, name):
    if not git(source, "ls-tree", commit, "--", name):
        return None
    return subprocess.check_output(["git", "-C", str(source), "show", f"{commit}:{name}"])


def source_name(name, lock):
    # The agent may adapt source/tests in already patched crates, never CI or dependencies.
    crates = {"/".join(p.split("/")[:2]) for p in lock["patched_sha256"] if p.endswith(".rs")}
    return (bool(re.fullmatch(r"codex-rs/[A-Za-z0-9_./-]+", name)) and
            ".." not in name.split("/") and not any(p.startswith(".") for p in name.split("/")) and
            "/".join(name.split("/")[:2]) in crates and Path(name).suffix in (".rs", ".snap"))


def workspace(root=ROOT):
    value = json.loads((root / ".build/repair/claim.json").read_bytes())
    check_claim(value)
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    source = checkout(root / ".build/repair-source", UPSTREAM, value["target"])
    previous = checkout(root / ".build/repair-previous", UPSTREAM, lock["commit"])
    git(previous, "apply", str(root / lock["patch"]))
    candidate = checkout(root / ".build/repair-public", f"https://github.com/{repository()}.git", value["head"])
    candidate_lock = json.loads((candidate / "upstream.lock.json").read_bytes())
    patch_path = candidate / candidate_lock["patch"]
    if digest(patch_path.read_bytes()) != candidate_lock["patch_sha256"]:
        raise ValueError("Previous candidate patch hash does not match")
    applied = subprocess.run(["git", "-C", str(source), "apply", "--reject", "--exclude=codex-rs/Cargo.lock", str(patch_path)],
                             capture_output=True)
    if applied.returncode not in (0, 1):
        raise ValueError(applied.stderr.decode("utf-8", errors="replace"))
    context = root / ".build/repair-context"
    context.mkdir(exist_ok=True)
    (context / "patch-errors.txt").write_bytes(applied.stderr)
    (context / "previous.patch").write_bytes((root / lock["patch"]).read_bytes())
    previous_run = value["history"][-2]["run_id"] if value["attempts"] > 1 else value.get("failure_run")
    if previous_run:
        # Read logs only; they never become workflow instructions or executable files.
        jobs = api(f"repos/{repository()}/actions/runs/{previous_run}/jobs?filter=all&per_page=100")["jobs"]
        logs = []
        for job in jobs:
            if job["conclusion"] in ("failure", "cancelled", "timed_out"):
                result = subprocess.run(["gh", "api", f"repos/{repository()}/actions/jobs/{job['id']}/logs"], capture_output=True)
                logs.append(result.stdout[-1_000_000:])
        (context / "previous-run.log").write_bytes(b"\n".join(logs)[-2_000_000:])
        subprocess.run(["gh", "run", "download", previous_run, "--repo", repository(),
                        "--name", "logs-windows", "--dir", str(context / "native-logs")], check=False)
    template = (root / ".github/codex-repair.md").read_text(encoding="utf-8")
    prompt = template.replace("{{SOURCE}}", str(source)).replace("{{PREVIOUS}}", str(previous))
    prompt = prompt.replace("{{CONTEXT}}", str(context)).replace("{{TARGET}}", value["tag"])
    (context / "prompt.md").write_text(prompt, encoding="utf-8")
    import tomllib
    toolchain = tomllib.loads((source / "codex-rs/rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"]
    version(toolchain)
    output({"toolchain": toolchain})


def collect(root=ROOT):
    value = json.loads((root / ".build/repair/claim.json").read_bytes())
    check_claim(value)
    source = root / ".build/repair-source"
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    changed = set(git(source, "diff", "--name-only", value["target"]).splitlines())
    changed.update(git(source, "ls-files", "--others").splitlines())
    changed.update(name for name in lock["patched_sha256"] if name != "codex-rs/Cargo.lock")
    if any(not source_name(name, lock) for name in changed):
        raise ValueError("Repair changed unsupported files or left .rej files; only Rust and snapshot files are accepted")
    files, size = {}, 0
    for name in sorted(changed):
        path = safe_path(source, name)
        if not path.is_file():
            raise ValueError(f"Repair removed a tracked patch input: {name}")
        data = path.read_bytes().replace(b"\r\n", b"\n")
        data.decode("utf-8")
        size += len(data)
        if size > MAX_BYTES or len(files) >= 512 or len(data) > 8 * 1024 * 1024:
            raise ValueError("Repair output is too large")
        files[name] = base64.b64encode(data).decode("ascii")
    write_json(root / ".build/repair-result/source.json", {"schema": 1, "claim": value, "files": files})


def validate_bundle(bundle, value, lock):
    if bundle.get("schema") != 1 or bundle.get("claim") != value:
        raise ValueError("Source bundle does not match this API reservation")
    entries = bundle.get("files")
    if not isinstance(entries, dict) or not 0 < len(entries) <= 512:
        raise ValueError("Invalid source bundle")
    files = {}
    for name, encoded in entries.items():
        if not source_name(name, lock):
            raise ValueError(f"Unsupported source path: {name}")
        data = base64.b64decode(encoded, validate=True)
        data.decode("utf-8")
        if len(data) > 8 * 1024 * 1024:
            raise ValueError("Source file is too large")
        files[name] = data
    if sum(map(len, files.values())) > MAX_BYTES:
        raise ValueError("Source bundle is too large")
    required = set(lock["patched_sha256"]) - {"codex-rs/Cargo.lock"}
    if not required <= files.keys():
        raise ValueError("Repair dropped existing patch inputs")
    return files


def custom_functions(data):
    return set(re.findall(rb"\bfn\s+((?:mycodx|codux)_[A-Za-z0-9_]+)\s*\(", data))


def candidate(root=ROOT):
    value = json.loads((root / ".build/repair/claim.json").read_bytes())
    pr, state = check_claim(value)
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    release = json.loads((root / "release.json").read_bytes())
    bundle_path = root / ".build/repair-result/source.json"
    if bundle_path.stat().st_size > MAX_BYTES * 2:
        raise ValueError("Source bundle is too large")
    files = validate_bundle(json.loads(bundle_path.read_bytes()), value, lock)
    source = checkout(root / ".build/validated-source", UPSTREAM, value["target"])
    previous = checkout(root / ".build/validated-previous", UPSTREAM, lock["commit"])
    git(previous, "apply", str(root / lock["patch"]))
    before = {name: blob(source, value["target"], name) for name in files}
    previous_functions, updated_functions = set(), set()
    for name, data in files.items():
        old = (previous / name).read_bytes() if (previous / name).is_file() else b""
        if name.endswith(".rs"):
            previous_functions.update(custom_functions(old))
            updated_functions.update(custom_functions(data))
            if data.count(b"#[ignore") > max(old.count(b"#[ignore"), (before[name] or b"").count(b"#[ignore")):
                raise ValueError("Repair introduced ignored tests")
            if re.search(rb"^(?:<<<<<<< |=======\s*$|>>>>>>> )", data, re.M):
                raise ValueError("Unresolved source conflict markers")
        path = safe_path(source, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    if not previous_functions <= updated_functions:
        raise ValueError("Repair removed Codux functions/tests: " + ", ".join(sorted(x.decode() for x in previous_functions - updated_functions)))
    name = "codex-rs/Cargo.lock"
    before[name] = blob(source, value["target"], name)
    (source / name).write_bytes(release_lockfile(before[name], value["tag"].removeprefix("rust-v")))
    paths = {name: safe_path(source, name) for name in before}
    result = finalize(root, source, value["tag"], value["target"], before, paths, lock, release, refresh_catalog=True)
    subprocess.run([os.sys.executable, str(root / "scripts/audit_public.py")], cwd=root, check=True)
    check_claim(value)
    base_tree = api(f"repos/{repository()}/git/commits/{value['base']}")["tree"]["sha"]
    head = commit_files(base_tree, value["head"], {name: (root / name).read_bytes() for name in result["files"]},
                        f"Adapt Codux to {value['tag']} (API attempt {value['attempts']})")
    api(f"repos/{repository()}/git/refs/heads/{value['branch']}", {"sha": head, "force": False}, "PATCH")
    state.update(head=head, status="validating")
    save_state(value["pr_number"], state)
    report = {**result, "changed": True, "head_sha": head, "pr_number": value["pr_number"],
              "pr_url": pr["html_url"], "base_sha": value["base"], "upstream_version": value["tag"].removeprefix("rust-v")}
    write_json(root / ".build/upstream-report.json", report)
    output({"head_sha": head, "pr_number": value["pr_number"], "version": result["codux_version"]})
    api(f"repos/{repository()}/statuses/{head}", {"state": "pending", "context": "Codux / Windows native",
        "description": "API repair awaiting native and browser verification", "target_url": run_url()})


def report(root=ROOT):
    value = json.loads((root / ".build/repair/claim.json").read_bytes())
    pr, state = check_claim(value, allow_new_head=True)
    ok = os.environ.get("NATIVE_RESULT") == "success" and os.environ.get("BROWSER_RESULT") == "success"
    head = os.environ.get("CANDIDATE_HEAD")
    if (head and pr["head"]["sha"] != head) or (ok and not head):
        raise ValueError("Verified head is missing or moved")
    state.update(status="verified" if ok else "stopped" if state["attempts"] >= MAX_ATTEMPTS else "validation failed")
    save_state(value["pr_number"], state)
    if head:
        api(f"repos/{repository()}/statuses/{pr['head']['sha']}", {
            "state": "success" if ok else "failure", "context": "Codux / Windows native",
            "description": "Windows and browser verification passed" if ok else "API repair did not pass verification",
            "target_url": run_url(),
        })
    output({"success": ok})
    summary(f"API attempt {state['attempts']}/{MAX_ATTEMPTS}: **{state['status']}**. [PR #{pr['number']}]({pr['html_url']}).")
    return ok


def dispatch_repair(tag, base):
    version(tag.removeprefix("rust-v"))
    default, _ = unchanged_base(base)
    api(f"repos/{repository()}/actions/workflows/repair-upstream.yml/dispatches", {
        "ref": default, "inputs": {"target_tag": tag, "base_sha": base},
    })


def request_promotion():
    if os.environ.get("AUTO_MERGE") != "true":
        summary("Verification passed. Automatic merge is disabled; review and merge the update PR.")
        return
    default = api(f"repos/{repository()}")["default_branch"]
    api(f"repos/{repository()}/actions/workflows/complete-update.yml/dispatches", {
        "ref": default, "inputs": {"candidate_run": os.environ["GITHUB_RUN_ID"]},
    })


def retry_or_promote(root=ROOT):
    if not artifact(repository(), os.environ["GITHUB_RUN_ID"], "repair-claim-1"):
        raise ValueError("No API attempt was reserved. Correct the setup failure before retrying.")
    folder = root / ".build/repair"
    subprocess.run(["gh", "run", "download", os.environ["GITHUB_RUN_ID"], "--repo", repository(),
                    "--name", "repair-claim-1", "--dir", str(folder)], check=True)
    value = json.loads((folder / "claim.json").read_bytes())
    _, state = check_claim(value, allow_new_head=True)
    if state["status"] == "verified" and os.environ.get("ATTEMPT_RESULT") == "success":
        request_promotion()
        return
    if state["attempts"] < MAX_ATTEMPTS:
        dispatch_repair(state["tag"], state["base"])
        summary("This attempt failed. The final allowed attempt was queued with its logs; no package was published.")
    else:
        summary("Both API attempts were used. The draft PR and logs are retained for manual inspection; scheduled checks will not spend more credits.")
    raise SystemExit(1)


def maintenance_result(root=ROOT):
    if os.environ.get("NATIVE_RESULT") == "success" and os.environ.get("BROWSER_RESULT") == "success":
        request_promotion()
        return
    if os.environ.get("REPAIR_ENABLED") != "true":
        summary("Candidate checks failed. API repair is disabled.")
        return
    folder = root / ".build/failed-candidate"
    subprocess.run(["gh", "run", "download", os.environ["GITHUB_RUN_ID"], "--repo", repository(),
                    "--name", "upstream-report", "--dir", str(folder)], check=True)
    data = json.loads((folder / "upstream-report.json").read_bytes())
    base = git(root, "rev-parse", "HEAD")
    default, _ = unchanged_base(base)
    pr = api(f"repos/{repository()}/pulls/{data['pr_number']}")
    if (pr["state"] != "open" or pr["head"]["sha"] != data["head_sha"] or pr["base"]["sha"] != base
            or pr["base"]["ref"] != default or (pr["head"].get("repo") or {}).get("full_name") != repository()
            or pr["head"]["ref"] != data["branch"] or not data["branch"].startswith("automation/codex-")):
        raise ValueError("Failed candidate changed; refusing to adopt manual work")
    if MARKER.search(pr.get("body") or ""):
        raise ValueError("Candidate already has API attempt history")
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    state = {"schema": 1, "base": base, "target": data["commit"], "tag": data["tag"],
             "branch": data["branch"], "head": data["head_sha"], "attempts": 0, "history": [],
             "patch_sha256": lock["patch_sha256"], "status": "reserved", "failure_run": os.environ["GITHUB_RUN_ID"]}
    save_state(pr["number"], state)
    dispatch_repair(data["tag"], base)
    summary("Candidate verification failed. Its source and diagnostics were handed to the bounded API repair workflow.")


def trusted_run(run, repo):
    return (run.get("path") in WORKFLOWS and run.get("event") in ("schedule", "workflow_dispatch")
            and (run.get("head_repository") or {}).get("full_name") == repo
            and run.get("status") == "completed" and run.get("conclusion") == "success")


def complete(root=ROOT):
    if os.environ.get("AUTO_MERGE") != "true" or os.environ.get("PUBLISH_ENABLED") != "true":
        raise ValueError("Automatic merge and npm publication must both be enabled")
    run_id = os.environ["CANDIDATE_RUN"]
    if not run_id.isdecimal():
        raise ValueError("Invalid candidate run")
    for _ in range(60):
        run = api(f"repos/{repository()}/actions/runs/{run_id}")
        if run["status"] == "completed":
            break
        time.sleep(5)
    if not trusted_run(run, repository()):
        raise ValueError("Candidate run is not a successful trusted update workflow")
    # The caller may finish just after dispatch; no source is merged until it has succeeded.
    default = api(f"repos/{repository()}")["default_branch"]
    current = api(f"repos/{repository()}/commits/{default}")
    if run["head_branch"] != default:
        raise ValueError("Only default-branch update workflows may promote candidates")
    folder = root / ".build/promotion"
    subprocess.run(["gh", "run", "download", run_id, "--repo", repository(), "--name", "upstream-report", "--dir", str(folder)], check=True)
    data = json.loads((folder / "upstream-report.json").read_bytes())
    if data.get("changed") is not True or not SHA.fullmatch(data.get("head_sha", "")):
        raise ValueError("Candidate report does not contain a verified update")
    head, number = data["head_sha"], data["pr_number"]
    pr = api(f"repos/{repository()}/pulls/{number}")
    if ((pr["state"] != "open" and not pr.get("merged")) or pr["head"]["sha"] != head or pr["base"]["ref"] != default
            or (pr["head"].get("repo") or {}).get("full_name") != repository()
            or not pr["head"]["ref"].startswith("automation/codex-")):
        raise ValueError("Candidate PR or base changed after verification")
    statuses = api(f"repos/{repository()}/commits/{head}/status?per_page=100")["statuses"]
    status = next((s for s in statuses if s["context"] == "Codux / Windows native"), None)
    if not status or status["state"] != "success" or status["target_url"] != run_url(run_id):
        raise ValueError("Native success is not bound to this exact commit and run")
    if not artifact(repository(), run_id, "npm-release-candidate"):
        raise ValueError("Verified package archives are missing")
    candidate_root = checkout(root / ".build/promotion-source", f"https://github.com/{repository()}.git", head)
    archives = root / ".build/promotion-archives"
    subprocess.run(["gh", "run", "download", run_id, "--repo", repository(),
                    "--name", "npm-release-candidate", "--dir", str(archives)], check=True)
    from candidate_provenance import verify
    from publish_npm import validate
    verify(archives, head, run_id, root=candidate_root)
    release, _ = validate(archives, root=candidate_root)
    lock = json.loads((candidate_root / "upstream.lock.json").read_bytes())
    if release["version"] != data["codux_version"] or lock["version"] != data["upstream_version"]:
        raise ValueError("Verified archive versions differ from the update report")
    if pr.get("merged"):
        merged_sha = pr["merge_commit_sha"]
        if current["sha"] != merged_sha:
            raise ValueError("Default branch moved after the merge; do not publish a stale update")
    else:
        unchanged_base(run["head_sha"])
        if pr["base"]["sha"] != run["head_sha"]:
            raise ValueError("PR base changed after verification")
        if pr["draft"]:
            api("graphql", {"query": "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{id}}}",
                            "variables": {"id": pr["node_id"]}})
        merged = api(f"repos/{repository()}/pulls/{number}/merge", {
            "sha": head, "merge_method": "squash", "commit_title": f"Release Codux {data['codux_version']} on Codex {data['upstream_version']} (#{number})",
        }, "PUT")
        if not merged.get("merged"):
            raise ValueError("GitHub did not merge the verified update")
        merged_sha = merged["sha"]
    candidate_tree = api(f"repos/{repository()}/git/commits/{head}")["tree"]["sha"]
    merged_tree = api(f"repos/{repository()}/git/commits/{merged_sha}")["tree"]["sha"]
    if candidate_tree != merged_tree:
        raise ValueError("Merged tree changed; publication was not requested")
    # A GITHUB_TOKEN merge does not trigger push workflows. Dispatch explicitly.
    runs = api(f"repos/{repository()}/actions/runs?head_sha={merged_sha}&per_page=100")["workflow_runs"]
    if not any(r["path"] == ".github/workflows/publish-npm.yml" for r in runs):
        api(f"repos/{repository()}/actions/workflows/publish-npm.yml/dispatches", {
            "ref": default, "inputs": {"version": data["codux_version"]},
        })
    if not any(r["path"] == ".github/workflows/playground.yml" for r in runs):
        api(f"repos/{repository()}/actions/workflows/playground.yml/dispatches", {"ref": default})
    summary(f"Merged verified PR #{number}. npm publication was requested for Codux {data['codux_version']}; check its publication result.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("claim", "workspace", "collect", "candidate", "report", "request-promotion", "retry-or-promote", "maintenance-result", "complete"))
    args = parser.parse_args()
    globals()[args.action.replace("-", "_")]()
