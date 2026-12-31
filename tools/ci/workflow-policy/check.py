#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check GitHub Actions definitions from an immutable Git tree."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile

import yaml


POLICY_DIR = Path(__file__).resolve().parent
WORKFLOWS = ".github/workflows/"
GUARD = WORKFLOWS + "workflow-policy.yml"
CHECKER = "tools/ci/workflow-policy/"
SIDEKICK = "falcosecurity/falcosidekick"
SIDEKICK_RELEASE = WORKFLOWS + "release.yml"
SLSA_TAG = "slsa-framework/slsa-github-generator/.github/workflows/generator_generic_slsa3.yml@v2.1.0"
METADATA_PATHS = {
    "falcosecurity/charts": {WORKFLOWS + "managed-charts.yml"},
    "falcosecurity/falco": {WORKFLOWS + "engine-version-weakcheck.yaml"},
    SIDEKICK: {WORKFLOWS + "pr-title-2x.yml"},
    "falcosecurity/libs": {
        WORKFLOWS + "driver-api-version.yml",
        WORKFLOWS + "driver-schema-version.yml",
    },
}
WORKFLOW_NAME = re.compile(r"[-.\w]+\.ya?ml", re.ASCII)
ACTION = re.compile(r"[-.\w]+/[-.\w]+(?:/[-.\w]+)*@[0-9a-f]{40}", re.ASCII)
IMAGE = re.compile(r"docker://[^@\s]+@sha256:[0-9a-f]{64}")
LOCAL_PATH = re.compile(r"[-.\w]+(?:/[-.\w]+)*", re.ASCII)
TRUSTED_METADATA_ACTIONS = {
    "actions/checkout",
    "actions/github-script",
    "dorny/paths-filter",
}
PERMISSION_LEVEL = {"none": 0, "read": 1, "write": 2}
CACHE_ACCESS = {
    "none": frozenset(),
    "read": frozenset({"restore"}),
    "write": frozenset({"restore", "save"}),
    "write-only": frozenset({"save"}),
}
# A pull_request save is scoped to its merge ref. The other defaults
# listed here can write the trusted cache scope.
TRUSTED_CACHE_EVENTS = {
    "push", "workflow_dispatch", "repository_dispatch", "delete",
    "registry_package", "page_build", "schedule",
}
EXTERNAL_PR_EVENTS = {
    "pull_request", "pull_request_review", "pull_request_review_comment",
    "issue_comment", "workflow_run", "discussion", "discussion_comment",
}
REGULAR_FILES = {"100644", "100755"}
MAX_YAML_BYTES = 1024 * 1024


class PolicyError(ValueError):
    pass


class WorkflowLoader(yaml.BaseLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise PolicyError("YAML mapping keys must be unique strings")
            result[key] = self.construct_object(value_node, deep=deep)
        return result

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise PolicyError("YAML aliases are unsupported in policy inputs")
        return super().compose_node(parent, index)


def mapping(value, location):
    if not isinstance(value, dict):
        raise PolicyError(f"{location} must be a mapping")
    return value


class GitTree:
    def __init__(self, root, revision):
        self.root = root
        self.revision = self.git("rev-parse", "--verify", f"{revision}^{{commit}}").decode().strip()
        self.files = {}
        raw = self.git("ls-tree", "-r", "-z", self.revision)
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            identity, path = entry.split(b"\t", 1)
            mode, kind, oid = identity.decode().split()
            self.files[path.decode(errors="surrogateescape")] = (mode, kind, oid)

    def git(self, *args):
        # Ignore any replace refs or configuration supplied by the candidate.
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(self.root), *args],
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
            stderr=subprocess.PIPE,
        )

    def read(self, path):
        for parent in PurePosixPath(path).parents:
            if str(parent) in self.files:
                raise PolicyError(f"non-directory ancestor of {path}")
        mode, kind, oid = self.files.get(path, ("", "", ""))
        if mode not in REGULAR_FILES or kind != "blob":
            raise PolicyError(f"expected a regular Git blob at {path}")
        if int(self.git("cat-file", "-s", oid)) > MAX_YAML_BYTES:
            raise PolicyError(f"policy input exceeds {MAX_YAML_BYTES} bytes: {path}")
        return self.git("cat-file", "blob", oid)

    def workflow_paths(self):
        paths = []
        for path, (mode, kind, _) in self.files.items():
            if path in {".github", WORKFLOWS.rstrip("/")}:
                raise PolicyError(f"expected a Git directory at {path}")
            if not path.startswith(WORKFLOWS):
                continue
            if mode not in REGULAR_FILES or kind != "blob":
                raise PolicyError(f"non-regular workflow input: {path}")
            name = path.removeprefix(WORKFLOWS)
            if PurePosixPath(name).suffix.lower() not in {".yaml", ".yml"}:
                continue
            if not WORKFLOW_NAME.fullmatch(name):
                raise PolicyError(f"unexpected workflow path: {path}")
            paths.append(path)
        return sorted(paths)


def parse_yaml(content, path):
    return mapping(yaml.load(content.decode("utf-8"), Loader=WorkflowLoader), path)


def events_of(workflow):
    event = workflow.get("on")
    if isinstance(event, str):
        event = [event]
    elif isinstance(event, dict):
        event = list(event)
    if not isinstance(event, list) or not event or not all(isinstance(name, str) and name for name in event):
        raise PolicyError("missing or invalid workflow events")
    return sorted(set(event))


def permissions_of(node, location):
    levels = mapping(node.get("permissions"), f"{location} permissions")
    if any(not isinstance(level, str) or level not in PERMISSION_LEVEL for level in levels.values()):
        raise PolicyError(f"invalid permission value on {location}")
    return {scope: level for scope, level in sorted(levels.items()) if level != "none"}


def check_new_syntax(node, location, errors):
    # actionlint 1.7.12 predates these GitHub workflow keys.
    mode = node.get("cache-mode")
    if "cache-mode" in node and (not isinstance(mode, str) or mode not in CACHE_ACCESS):
        raise PolicyError(f"{location}: invalid cache-mode")
    concurrency = node.get("concurrency")
    if isinstance(concurrency, dict) and "queue" in concurrency:
        if concurrency["queue"] not in ("single", "max"):
            errors.append(f"{location}: invalid concurrency queue")
        if concurrency["queue"] == "max" and concurrency.get("cancel-in-progress") not in (None, "false"):
            errors.append(f"{location}: queue: max requires cancel-in-progress to be false")


def cache_grants(events, mode):
    return {
        event: mode or (
            "write" if event in TRUSTED_CACHE_EVENTS or event == "pull_request" else "read"
        )
        for event in events
    }


def verify_cache_calls(definitions, inventory):
    errors = []

    def visit(path, events, cap, ancestry):
        if path in ancestry:
            errors.append(f"{path}: recursive local reusable workflow")
            return
        workflow_mode, jobs = definitions[path]
        for job, (job_mode, use) in jobs.items():
            mode = job_mode or workflow_mode
            location = f"{path} job {job}"
            if mode and cap and CACHE_ACCESS[mode] - CACHE_ACCESS[cap]:
                errors.append(f"{location}: cache-mode {mode} exceeds caller's explicit {cap} limit")
            if not use:
                continue
            limit = mode or cap
            if use.startswith("./"):
                target = use[2:]
                if target in definitions:
                    visit(target, events, limit, (*ancestry, path))
            elif not limit and events - TRUSTED_CACHE_EVENTS:
                errors.append(f"{location}: external reusable workflow needs an explicit cache limit")

    for path, workflow in inventory.items():
        visit(path, set(workflow["events"]), None, ())
    return sorted(set(errors))


def inspect_uses(node, path, corpus, tree, errors, *, reusable=False, metadata=False, release_tag=False):
    use = node.get("uses")
    if not isinstance(use, str):
        errors.append(f"{path}: uses must be a static reference")
        return
    if use.startswith("./"):
        relative = use[2:]
        if metadata:
            errors.append(f"{path}: target-event workflows may not load local actions or reusable workflows")
        if not LOCAL_PATH.fullmatch(relative) or any(part in {".", ".."} for part in relative.split("/")):
            errors.append(f"{path}: invalid local reference {use}")
            return
        if reusable:
            if not relative.startswith(WORKFLOWS) or not WORKFLOW_NAME.fullmatch(relative.removeprefix(WORKFLOWS)):
                errors.append(f"{path}: invalid local reusable workflow path {use}")
            else:
                tree.read(relative)
            return
        for file in (f"{relative}/action.yml", f"{relative}/action.yaml"):
            if file in tree.files:
                break
        else:
            errors.append(f"{path}: no local action definition for {use}")
            return
        if file in corpus:
            return
        corpus[file] = tree.read(file)
        action = parse_yaml(corpus[file], file)
        for step in mapping(action.get("runs"), f"{file} runs").get("steps", []):
            if "uses" in mapping(step, f"{file} step"):
                inspect_uses(step, file, corpus, tree, errors)
        return
    if release_tag and use == SLSA_TAG:
        return
    if not ACTION.fullmatch(use) and not IMAGE.fullmatch(use):
        errors.append(f"{path}: use an immutable SHA or container digest for {use}")
    if metadata and use.split("@", 1)[0] not in TRUSTED_METADATA_ACTIONS:
        errors.append(f"{path}: action is outside the target-event metadata allowlist")
    if use.split("@", 1)[0] == "actions/checkout":
        config = mapping(node.get("with", {}), f"{path} checkout inputs")
        if str(config.get("persist-credentials", "")).lower() != "false":
            errors.append(f"{path}: checkout requires persist-credentials: false")
        if metadata and (
            config.get("ref") not in {"${{ github.sha }}", "${{ github.event.pull_request.base.sha }}"}
            or {"repository", "token", "ssh-key", "allow-unsafe-pr-checkout"} & config.keys()
        ):
            errors.append(f"{path}: target-event checkout must select the default-branch event SHA")


def collect(repo, tree):
    corpus = {}
    inventory = {}
    errors = []
    cache_definitions = {}
    targets = METADATA_PATHS.get(repo, set())
    for path in tree.workflow_paths():
        raw = corpus[path] = tree.read(path)
        try:
            workflow = parse_yaml(raw, path)
            events = events_of(workflow)
        except (PolicyError, UnicodeError, yaml.YAMLError) as error:
            errors.append(f"{path}: {error}")
            continue
        check_new_syntax(workflow, path, errors)
        metadata = "pull_request_target" in events
        sidekick_release = repo == SIDEKICK and path == SIDEKICK_RELEASE
        trigger_hash = hashlib.sha256(json.dumps(workflow["on"], sort_keys=True).encode()).hexdigest()
        entry = inventory[path] = {
            "events": events, "trigger_sha256": trigger_hash, "permissions": {}, "jobs": {},
            "cache": {}, "cache_opt_ins": {},
        }
        if sidekick_release:
            # Keep the verified release-attempt preflight and both dependencies intact.
            entry["release_sha256"] = hashlib.sha256(raw).hexdigest()
        if metadata:
            if path not in targets or events != ["pull_request_target"]:
                errors.append(f"{path}: pull_request_target is not an approved metadata path/event")
            entry["metadata_sha256"] = hashlib.sha256(raw).hexdigest()
            if b"github.event.pull_request.base.sha" in raw and (
                not isinstance(workflow["on"], dict)
                or workflow["on"].get("pull_request_target", {}).get("branches") != ["master"]
            ):
                errors.append(f"{path}: target-event base SHA requires a master-only branch filter")
        try:
            entry["permissions"] = permissions_of(workflow, path)
            if "write" in entry["permissions"].values():
                errors.append(f"{path}: workflow-level permissions must not grant writes")
            if metadata and entry["permissions"]:
                errors.append(f"{path}: target-event workflow must default to no permissions")
        except PolicyError as error:
            errors.append(str(error))
        jobs = mapping(workflow.get("jobs"), f"{path} jobs")
        workflow_mode = workflow.get("cache-mode")
        cache_jobs = {}
        cache_definitions[path] = (workflow_mode, cache_jobs)
        entry["cache"]["$workflow"] = cache_grants(events, workflow_mode)
        if sidekick_release and jobs.get("provenance", {}).get("uses") == SLSA_TAG:
            for name in ("release", "provenance"):
                job = jobs.get(name, {})
                if (
                    "verify-provenance" not in job.get("needs", [])
                    or "needs.verify-provenance.outputs.attempt == github.run_attempt" not in job.get("if", "")
                ):
                    errors.append(f"{path}: {name} must depend on the current release-attempt verification")
        for job, definition in sorted(jobs.items()):
            location = f"{path} job {job}"
            definition = mapping(definition, location)
            check_new_syntax(definition, location, errors)
            job_mode = definition.get("cache-mode")
            mode = job_mode or workflow_mode
            use = definition.get("uses")
            cache_jobs[job] = (job_mode, use if isinstance(use, str) else None)
            if job_mode and job_mode != workflow_mode:
                entry["cache"][job] = cache_grants(events, job_mode)
            if mode and "save" in CACHE_ACCESS[mode]:
                low_trust = sorted(set(events) - TRUSTED_CACHE_EVENTS)
                if low_trust:
                    entry["cache_opt_ins"][job] = low_trust
            try:
                grants = entry["jobs"][job] = permissions_of(definition, location)
                if metadata and (
                    set(grants) - {"contents", "pull-requests"}
                    or grants.get("contents") == "write"
                    or set(definition) & {"environment", "container", "services", "secrets"}
                ):
                    errors.append(f"{location}: permissions or job configuration exceed metadata policy")
            except PolicyError as error:
                errors.append(str(error))
            if "uses" in definition:
                inspect_uses(definition, location, corpus, tree, errors, reusable=True,
                             metadata=metadata, release_tag=sidekick_release and job == "provenance")
            for step in definition.get("steps", []):
                step = mapping(step, f"{location} step")
                if "uses" in step:
                    inspect_uses(step, location, corpus, tree, errors, metadata=metadata)
                if metadata:
                    script = step.get("with", {}).get("script", "")
                    if "${{" in step.get("run", "") or "${{" in script:
                        errors.append(f"{location}: expressions in executable source")
        if set(events) & EXTERNAL_PR_EVENTS and (
            any("write" in grants.values() for grants in entry["jobs"].values())
            or any(job.get("secrets") == "inherit" for job in jobs.values())
            or re.search(rb"\bsecrets\s*[.\[]", raw, flags=re.IGNORECASE)
        ):
            entry["privileged_sha256"] = hashlib.sha256(raw).hexdigest()
        if metadata and re.search(rb"\bsecrets\s*[.\[]", raw, flags=re.IGNORECASE):
            errors.append(f"{path}: target-event metadata workflows may not read secrets")
    errors.extend(verify_cache_calls(cache_definitions, inventory))
    return corpus, inventory, errors


def verify_policy(observed, approved):
    errors = [f"{path}: reviewed workflow is missing" for path in sorted(set(approved) - set(observed))]
    for path, workflow in observed.items():
        if path not in approved:
            errors.append(f"{path}: workflow is missing from the central manifest")
            continue
        allowed = approved[path]
        if (workflow["events"], workflow["trigger_sha256"]) != (allowed["events"], allowed["trigger_sha256"]):
            errors.append(f"{path}: workflow events differ from the central manifest")
        if workflow.get("metadata_sha256") != allowed.get("metadata_sha256"):
            errors.append(f"{path}: target-event workflow bytes differ from the reviewed file")
        if workflow.get("release_sha256") != allowed.get("release_sha256"):
            errors.append(f"{path}: release preflight or dependency differs from the reviewed workflow")
        if workflow.get("privileged_sha256") != allowed.get("privileged_sha256"):
            errors.append(f"{path}: privileged workflow bytes differ from the reviewed file")
        for job in ["$workflow", *workflow["jobs"]]:
            events = workflow["cache"].get(job, workflow["cache"]["$workflow"])
            ceiling = allowed["cache"].get(job, allowed["cache"]["$workflow"])
            for event, grants in events.items():
                if CACHE_ACCESS[grants] - CACHE_ACCESS[ceiling.get(event, "none")]:
                    errors.append(f"{path} job {job}: {event} cache access exceeds reviewed grant")
        for job, events in workflow["cache_opt_ins"].items():
            for event in events:
                if not allowed.get("cache_write_exceptions", {}).get(job, {}).get(event):
                    errors.append(f"{path} job {job}: {event} cache write override requires central review")
        for job, grants in {**workflow["jobs"], "$workflow": workflow["permissions"]}.items():
            max_grants = allowed["permissions"] if job == "$workflow" else allowed["jobs"].get(job)
            if max_grants is None:
                errors.append(f"{path} job {job}: missing from the central manifest")
                continue
            for scope, level in grants.items():
                if PERMISSION_LEVEL[level] > PERMISSION_LEVEL[max_grants.get(scope, "none")]:
                    errors.append(f"{path} job {job}: {scope}: {level} exceeds reviewed grant")
                if level == "write" and not allowed.get("writes", {}).get(job, {}).get(scope):
                    errors.append(f"{path} job {job}: {scope}: write needs a justification")
    return errors


def run_linters(corpus, actionlint, zizmor):
    findings = []
    errors = []
    with tempfile.TemporaryDirectory(prefix="workflow-policy-") as directory:
        root = Path(directory)
        for path, content in corpus.items():
            destination = root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        paths = sorted(corpus)
        workflows = [path for path in paths if path.startswith(WORKFLOWS)]
        if not workflows:
            raise PolicyError("expected at least one workflow")
        result = subprocess.run(
            [actionlint, "-no-color", "-shellcheck=", "-pyflakes=",
             "-config-file", str(POLICY_DIR / "actionlint.yml"),
             "-ignore", r'^unexpected key "cache-mode" for "(workflow|job)" section\.',
             "-ignore", r'^unexpected key "queue" for "concurrency" section\.',
             "-ignore", r'^property "workflow_(ref|sha|repository|file_path)" is not defined in object type \{(check_run_id|container|services|status):',
             *workflows],
            cwd=root, capture_output=True, text=True, timeout=90,
        )
        if result.returncode or result.stdout or result.stderr:
            errors.append(f"actionlint diagnostics: {result.stdout}{result.stderr}")
        result = subprocess.run(
            [zizmor, "--offline", "--no-config", "--no-ignores", "--strict-collection",
             "--persona", "auditor", "--format", "json", *paths],
            cwd=root, capture_output=True, text=True, timeout=90,
        )
        if result.returncode not in {0, 11, 12, 13, 14}:
            raise PolicyError(f"zizmor failed ({result.returncode}): {result.stderr}")
        for finding in json.loads(result.stdout):
            symbolic = [
                {
                    "path": location["symbolic"]["key"]["Local"]["verbatim_path"],
                    "route": location["symbolic"]["route"]["route"],
                    "feature": location["concrete"]["feature"],
                }
                for location in finding["locations"]
                if location["symbolic"]["kind"] == "Primary"
            ]
            if not symbolic or any(item["path"] not in corpus for item in symbolic):
                raise PolicyError("zizmor returned an unrecognized location")
            data = {
                "rule": finding["ident"],
                "severity": finding["determinations"]["severity"],
                "locations": symbolic,
            }
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            findings.append({**data, "fingerprint": digest})
    return findings, errors


def verify_findings(findings, allowances, rationales, repo, observed):
    errors = []
    consumed = Counter()
    for finding in findings:
        if finding["severity"] in {"Informational", "Low", "Unknown"}:
            print(json.dumps(finding, sort_keys=True))
            continue
        rule = finding["rule"]
        locations = finding["locations"]
        if rule == "dangerous-triggers" and all(
            item["path"] in METADATA_PATHS.get(repo, set())
            and item["path"] in observed and "metadata_sha256" in observed[item["path"]]
            and item["route"] == [{"Key": "on"}, {"Key": "pull_request_target"}]
            for item in locations
        ):
            continue
        if rule == "unpinned-uses" and repo == SIDEKICK and all(
            item["path"] == SIDEKICK_RELEASE and item["feature"].strip() == SLSA_TAG
            and item["route"] == [{"Key": "jobs"}, {"Key": "provenance"}, {"Key": "uses"}]
            for item in locations
        ):
            continue
        digest = finding["fingerprint"]
        consumed[digest] += 1
        entry = allowances.get(digest, {})
        rationale = rationales.get(entry.get("rationale"), {})
        if consumed[digest] > entry.get("count", 0) or not all(
            rationale.get(field) for field in ("input", "identity", "reason", "owner", "retirement")
        ):
            errors.append(f"unreviewed lint finding: {json.dumps(finding, sort_keys=True)}")
    return errors


def action_hashes(corpus):
    return {path: hashlib.sha256(content).hexdigest() for path, content in corpus.items()
            if not path.startswith(WORKFLOWS)}


def verify_guard_source(repo, tree):
    if repo != "falcosecurity/test-infra":
        return
    trusted_root = POLICY_DIR.parents[2]
    trusted = set(
        path.relative_to(trusted_root).as_posix()
        for path in POLICY_DIR.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )
    trusted.add(GUARD)
    proposed = {path for path in tree.files if path == GUARD or path.startswith(CHECKER)}
    if trusted != proposed or any(tree.read(path) != (trusted_root / path).read_bytes() for path in trusted):
        raise PolicyError("central policy bundle differs from the source selected by the organization")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub owner/repository")
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--revision", default="HEAD")
    parser.add_argument("--inventory", action="store_true", help="emit observed workflow policy as JSON")
    parser.add_argument("--actionlint", required=True, type=lambda path: str(Path(path).resolve()))
    parser.add_argument("--zizmor", required=True, type=lambda path: str(Path(path).resolve()))
    args = parser.parse_args()
    try:
        tree = GitTree(args.checkout, args.revision)
        corpus, observed, errors = collect(args.repo, tree)
        if args.inventory:
            findings = []
            try:
                findings, lint_errors = run_linters(corpus, args.actionlint, args.zizmor)
                errors.extend(lint_errors)
            except PolicyError as error:
                errors.append(str(error))
            print(json.dumps({"workflows": observed, "structural_errors": errors,
                              "lint_findings": findings,
                              "local_actions": action_hashes(corpus)}, indent=2, sort_keys=True))
            return int(bool(errors))
        manifest = json.loads((POLICY_DIR / "manifest.json").read_text())
        policy = manifest["repositories"][args.repo]
        verify_guard_source(args.repo, tree)
        errors.extend(verify_policy(observed, policy["workflows"]))
        if action_hashes(corpus) != policy.get("local_actions", {}):
            errors.append("local action definitions differ from the central manifest")
        if not errors:
            findings, lint_errors = run_linters(corpus, args.actionlint, args.zizmor)
            errors.extend(lint_errors)
            errors.extend(verify_findings(
                findings, policy["lint_allowances"], manifest["lint_rationales"], args.repo, observed,
            ))
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError, yaml.YAMLError) as error:
        errors = [str(error)]
    for error in errors:
        print("workflow-policy: " + json.dumps(error))
    if not errors:
        print(f"workflow-policy: {args.repo} {tree.revision} passed")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
