#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Trusted GitHub checks for OCI Terraform plan admission and deployment.

Run this file only from a trusted test-infra revision: master in the OCI
workflows, or the pinned central revision in the shared policy workflow. It
reads pull request data exclusively through the GitHub API, treats every
field as data and never loads files from a pull request checkout.

Subcommands:
  env-check       validate the protected deployment environments
  deploy-check    a deployment still targets current master; environments
  dispatch-check  validate a manual plan request (PR, review, environment)
  receipt         recheck a completed PR plan and issue its public receipt
  comment         publish the receipt on the pull request
  admission       the always-reported oci-plan-admission merge gate
  refresh         re-run stale oci-plan-admission results of given PRs
  reconcile       refresh every open master PR with a relevant admission
  apply-approval  check that the production apply approver is independent

Exit status: 0 pass, 1 refused or held (reason printed), 2 error or
incomplete data (fail closed).
"""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

REPOSITORY = "falcosecurity/test-infra"
BRANCH = "master"
WORKFLOW_PATH = ".github/workflows/terraform-oci.yml"
ADMISSION = "oci-plan-admission"
ENVIRONMENTS = ("oci-terraform-plan", "oci-terraform-apply")
# The only reviewer allowed to release either environment: test-infra-maintainers.
ENVIRONMENT_REVIEWERS = [("Team", 4123713)]
ENVIRONMENT_RULES = {"branch_policy", "required_reviewers", "wait_timer"}
RECEIPT_ARTIFACT = "oci-plan-receipt"
RECEIPT_SCHEMA = "oci-plan-receipt/v1"
PLAN_MEMBER = "plan.age"
COMMENT_MARKER = "<!-- oci-plan-receipt -->"
ACTIONS_BOT = ("github-actions[bot]", 41898282)
MAX_DOWNLOAD = 256 * 1024 * 1024
MAX_TREES = 400

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}$")
# GitHub run IDs are 64-bit integers; test-infra runs already use 11 digits.
RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,18}$")
ATTEMPT_RE = re.compile(r"^[1-9][0-9]{0,4}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
APPROVAL_RE = re.compile(
    r"^oci-plan-approved: run=([1-9][0-9]{0,18}) attempt=([1-9][0-9]{0,4}) "
    r"digest=sha256:([0-9a-f]{64})[ \t\r]*$",
    re.MULTILINE,
)
SCOPE_RE = re.compile(r"^scope=(none|privileged|platform|bootstrap|not-applicable)$")

# Classification of the immutable diff between master and the PR merge tree.
# Markdown under the OCI stack is documentation; everything else there is
# configuration, lock or toolchain.
BOOTSTRAP_PREFIX = "config/clusters/oci/bootstrap/"
PLATFORM_PREFIX = "config/clusters/oci/"
PROW_CONFIG = "config/prow/oci/config.yaml"
PROW_GATE_SECTIONS = ("branch-protection", "tide")
PRIVILEGED_FILES = {
    WORKFLOW_PATH,
    ".github/workflows/ci.yml",
    ".github/workflows/ci-oci.yml",
    ".github/workflows/oci-plan-admission-reconcile.yml",
    ".github/workflows/terraform-oci-validate.yml",
    ".github/workflows/workflow-policy.yml",
    "config/prow/oci/plugins.yaml",
    "tools/ci/preflight-terraform-oci.sh",
    "tools/ci/validate-terraform-oci.sh",
}
PRIVILEGED_PREFIXES = ("tools/ci/oci", "tools/ci/workflow-policy/", "config/jobs/oci/branchprotector/")
OWNERS_NAMES = {"OWNERS", "OWNERS_ALIASES"}
OWNERS_SCOPES = ("", ".github", "tools", "tools/ci", "config", "config/clusters", "config/prow")
# Only these directories can hold a relevant path; others are not descended.
RELEVANT_DIRS = (".github", "tools/ci", "config/clusters/oci", "config/prow/oci",
                 "config/jobs/oci/branchprotector")


class Refused(Exception):
    """The request is well formed but not admitted."""


class Incomplete(Exception):
    """Data could not be read completely; never admit on this."""


class NotFound(Incomplete):
    """The API returned 404 for a referenced object."""


def run_title(pr, head):
    return f"OCI plan PR #{pr} at {head}"


def receipt_artifact(attempt):
    return f"{RECEIPT_ARTIFACT}-{attempt}"


def plan_artifact(run_id, attempt):
    return f"oci-plan-{run_id}-{attempt}"


def classify(path):
    if path.endswith(".md") and path.startswith(PLATFORM_PREFIX):
        return None
    if path.startswith(BOOTSTRAP_PREFIX):
        return "bootstrap"
    if path.startswith(PLATFORM_PREFIX):
        return "platform"
    if path == PROW_CONFIG:
        return "prow-config"
    if path in PRIVILEGED_FILES or path.startswith(PRIVILEGED_PREFIXES):
        return "privileged"
    directory, _, name = path.rpartition("/")
    if name in OWNERS_NAMES and (directory in OWNERS_SCOPES or directory.startswith(
            tuple(d + "/" for d in RELEVANT_DIRS))):
        return "privileged"
    return None


def relevant_dir(path):
    return any(r == path or r.startswith(path + "/") or path.startswith(r + "/")
               for r in RELEVANT_DIRS)


def top_level_sections(text):
    """Split a block-style YAML document into its top-level key texts, or None."""
    if re.search(r"<<\s*:|(^|[\s\[{,])[&*][A-Za-z0-9_.-]", text, re.MULTILINE):
        return None  # anchors, aliases and merge keys can move content between sections
    sections, current = {}, None
    for line in text.splitlines(keepends=True):
        if line[:1] in ("", " ", "\n", "\r", "#"):
            if current is None and line.strip() and not line.lstrip().startswith("#"):
                return None
            if current is not None:
                sections[current].append(line)
            continue
        match = re.match(r"([A-Za-z0-9_-]+):(\s|$)", line)
        if not match or match.group(1) in sections:
            return None
        current = match.group(1)
        sections[current] = [line]
    return {key: "".join(value) for key, value in sections.items()}


def prow_gate_changed(old, new):
    if old is None or new is None:
        return True
    a, b = top_level_sections(old), top_level_sections(new)
    if a is None or b is None:
        return True
    return any(a.get(key) != b.get(key) for key in PROW_GATE_SECTIONS)


def parse_owners(text):
    """Return root approvers from a plain Prow OWNERS file; refuse anything else."""
    approvers, section = [], None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line:
            continue
        top = re.fullmatch(r"([a-z_]+):", line)
        if top:
            section = top.group(1)
            if section not in ("approvers", "reviewers", "emeritus_approvers", "labels"):
                raise Incomplete(f"Unsupported OWNERS key: {section}")
            continue
        item = re.fullmatch(r"\s+-\s+([A-Za-z0-9-]+)", line)
        if not item or section is None:
            raise Incomplete("OWNERS is not a plain list file")
        if section == "approvers":
            approvers.append(item.group(1).lower())
    if not approvers:
        raise Incomplete("OWNERS lists no approvers")
    return set(approvers)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token, api_url):
        if not token:
            raise Incomplete("GH_TOKEN is required")
        api_url = api_url.rstrip("/")
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
        ):
            raise Incomplete("The GitHub API URL must use HTTPS")
        self.api_url = api_url
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect)

    def _open(self, url, authenticated=True, accept="application/vnd.github+json"):
        headers = {"Accept": accept, "User-Agent": "falcosecurity-test-infra-oci-plan",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self.token}"
        last = None
        for attempt in range(3):
            try:
                with self.opener.open(urllib.request.Request(url, headers=headers), timeout=30) as resp:
                    body = resp.read(MAX_DOWNLOAD + 1)
                    if len(body) > MAX_DOWNLOAD:
                        raise Incomplete("Response too large")
                    return resp.status, resp.headers, body
            except urllib.error.HTTPError as err:
                if err.code in (301, 302, 303, 307, 308):
                    return err.code, err.headers, b""
                if err.code >= 500 and attempt < 2:
                    last = err
                    time.sleep(2 * (attempt + 1))
                    continue
                if err.code == 404:
                    raise NotFound(f"Not found: {urllib.parse.urlsplit(url).path}") from None
                raise Incomplete(f"GitHub API {err.code} for {urllib.parse.urlsplit(url).path}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                last = err
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
        raise Incomplete(f"GitHub API unreachable: {last}")

    def _url(self, path, params=None):
        if not path.startswith("/"):
            raise ValueError(path)
        url = self.api_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    def get(self, path, params=None):
        status, _, body = self._open(self._url(path, params))
        if status != 200:
            raise Incomplete(f"Unexpected status {status} for {path}")
        try:
            return json.loads(body)
        except ValueError:
            raise Incomplete(f"Invalid JSON for {path}") from None

    def paginate(self, path, params=None, key=None, limit=100, stop=None):
        """Return all items; with stop(item), end after the first page containing a match."""
        params = dict(params or {}, per_page=100)
        url, items, pages = self._url(path, params), [], 0
        while url:
            pages += 1
            if pages > limit:
                raise Incomplete(f"Too many pages for {path}")
            status, headers, body = self._open(url)
            if status != 200:
                raise Incomplete(f"Unexpected status {status} for {path}")
            try:
                data = json.loads(body)
            except ValueError:
                raise Incomplete(f"Invalid JSON for {path}") from None
            page = data.get(key) if key else data
            if not isinstance(page, list):
                raise Incomplete(f"Unexpected page shape for {path}")
            items.extend(page)
            if stop and any(stop(item) for item in page):
                break
            url = None
            for part in (headers.get("Link") or "").split(","):
                match = re.fullmatch(r'\s*<([^>]+)>;\s*rel="next"\s*', part)
                if match:
                    url = match.group(1)
                    if not url.startswith(self.api_url + "/"):
                        raise Incomplete("Pagination left the GitHub API")
        return items

    def send(self, method, path, payload):
        data = json.dumps(payload).encode()
        request = urllib.request.Request(
            self._url(path), data=data, method=method,
            headers={"Accept": "application/vnd.github+json",
                     "Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json",
                     "User-Agent": "falcosecurity-test-infra-oci-plan",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with self.opener.open(request, timeout=30) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as err:
            raise Incomplete(f"GitHub API {err.code} for {method} {path}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            raise Incomplete(f"GitHub API unreachable: {err}") from None

    def download(self, path):
        """Follow one redirect to blob storage without sending the token there."""
        status, headers, body = self._open(self._url(path))
        if status == 200:
            return body
        location = headers.get("Location", "")
        allowed = location.startswith("https://") or location.startswith(self.api_url + "/")
        if status not in (302, 307) or not allowed:
            raise Incomplete(f"Unexpected download response {status} for {path}")
        status, _, body = self._open(location, authenticated=False, accept="*/*")
        if status != 200:
            raise Incomplete(f"Unexpected download status {status}")
        return body


class Checks:
    def __init__(self, gh, repo):
        if repo != REPOSITORY:
            raise Refused(f"OCI plans are limited to {REPOSITORY}")
        self.gh = gh
        self.repo = repo
        self.base = f"/repos/{repo}"
        self.trees = 0

    # GitHub objects -------------------------------------------------------
    def master(self):
        sha = self.gh.get(f"{self.base}/git/ref/heads/{BRANCH}").get("object", {}).get("sha")
        if not isinstance(sha, str) or not SHA_RE.match(sha):
            raise Incomplete("Cannot resolve master")
        return sha

    def pull(self, number, wait_mergeable=True):
        pr = None
        for _ in range(4 if wait_mergeable else 1):
            pr = self.gh.get(f"{self.base}/pulls/{number}")
            if pr.get("mergeable") is not None or not wait_mergeable:
                break
            time.sleep(3)
        return pr

    def commit(self, sha):
        commit = self.gh.get(f"{self.base}/git/commits/{sha}")
        parents = [p.get("sha") for p in commit.get("parents", [])]
        tree = commit.get("tree", {}).get("sha")
        if not isinstance(tree, str) or not SHA_RE.match(tree):
            raise Incomplete(f"Cannot read the tree of {sha}")
        return parents, tree

    def tree(self, sha):
        self.trees += 1
        if self.trees > MAX_TREES:
            raise Incomplete("The diff touches too many directories; split the PR")
        data = self.gh.get(f"{self.base}/git/trees/{sha}")
        if data.get("truncated") is not False or not isinstance(data.get("tree"), list):
            raise Incomplete(f"Tree {sha} is truncated or unreadable")
        entries = {}
        for item in data["tree"]:
            name, kind, mode, obj = item.get("path"), item.get("type"), item.get("mode"), item.get("sha")
            if not (isinstance(name, str) and name and "/" not in name and kind in ("blob", "tree", "commit")
                    and isinstance(obj, str) and SHA_RE.match(obj)):
                raise Incomplete(f"Unexpected entry in tree {sha}")
            entries[name] = (kind, mode, obj)
        return entries

    def diff(self, old_tree, new_tree, prefix=""):
        """Changed entries between two trees, descending only into relevant directories."""
        old = self.tree(old_tree) if old_tree else {}
        new = self.tree(new_tree) if new_tree else {}
        changes = {}
        for name in sorted(set(old) | set(new)):
            a, b = old.get(name), new.get(name)
            if a == b:
                continue
            path = prefix + name
            a_dir = a is not None and a[0] == "tree"
            b_dir = b is not None and b[0] == "tree"
            if (a is not None and not a_dir) or (b is not None and not b_dir):
                changes[path] = (None if a_dir else a, None if b_dir else b)
            if (a_dir or b_dir) and relevant_dir(path):
                changes.update(self.diff(a[2] if a_dir else None, b[2] if b_dir else None, path + "/"))
        return changes

    def blob_text(self, entry):
        if entry is None or entry[0] != "blob" or entry[1] != "100644":
            return None
        data = self.gh.get(f"{self.base}/git/blobs/{entry[2]}")
        try:
            return base64.b64decode(data.get("content", ""), validate=False).decode()
        except (ValueError, UnicodeDecodeError):
            return None

    def approvers(self, ref):
        content = self.gh.get(f"{self.base}/contents/OWNERS", {"ref": ref})
        if content.get("type") != "file" or content.get("encoding") != "base64":
            raise Incomplete("Cannot read OWNERS")
        try:
            text = base64.b64decode(content.get("content", ""), validate=False).decode()
        except (ValueError, UnicodeDecodeError):
            raise Incomplete("Cannot decode OWNERS") from None
        return parse_owners(text)

    def reviews(self, number):
        return self.gh.paginate(f"{self.base}/pulls/{number}/reviews")

    def environment(self, name):
        env = self.gh.get(f"{self.base}/environments/{name}")
        rules = env.get("protection_rules")
        if not isinstance(rules, list):
            raise Incomplete(f"Cannot read the {name} protection rules")
        problems = []
        unknown = sorted({str(r.get("type")) for r in rules} - ENVIRONMENT_RULES)
        if unknown:
            problems.append("unexpected protection rules " + ", ".join(unknown))
        reviewer_rules = [r for r in rules if r.get("type") == "required_reviewers"]
        if len(reviewer_rules) != 1:
            problems.append("exactly one required-reviewers rule is needed")
        else:
            rule = reviewer_rules[0]
            reviewers = [(r.get("type"), (r.get("reviewer") or {}).get("id")) for r in rule.get("reviewers") or []]
            if reviewers != ENVIRONMENT_REVIEWERS:
                problems.append("the only required reviewer must be test-infra-maintainers")
            if rule.get("prevent_self_review") is not True:
                problems.append("self-review is not prevented")
        if env.get("can_admins_bypass") is not False:
            problems.append("administrator bypass is allowed")
        if env.get("deployment_branch_policy") != {"protected_branches": False, "custom_branch_policies": True}:
            problems.append("deployments are not limited to selected branches")
        else:
            policies = self.gh.get(f"{self.base}/environments/{name}/deployment-branch-policies",
                                   {"per_page": 100})
            items = policies.get("branch_policies")
            if not isinstance(items, list) or policies.get("total_count") != len(items):
                raise Incomplete(f"Cannot read the {name} deployment branch policies")
            if [(p.get("name"), p.get("type", "branch")) for p in items] != [(BRANCH, "branch")]:
                problems.append("deployments must be limited to the master branch alone")
        if problems:
            raise Refused(f"Environment {name}: " + "; ".join(problems))

    # Decisions ------------------------------------------------------------
    @staticmethod
    def latest_decisions(reviews):
        latest = {}
        for review in reviews:
            login = (review.get("user") or {}).get("login", "").lower()
            if login and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login] = review
        return latest

    def independent_approvals(self, pr, reviews, approvers, head):
        """Current-head APPROVED reviews by eligible approvers other than the author."""
        author = (pr.get("user") or {}).get("login", "").lower()
        latest = self.latest_decisions(reviews)
        result = []
        for review in reviews:
            user = review.get("user") or {}
            login = user.get("login", "").lower()
            if (review.get("state") == "APPROVED" and review.get("commit_id") == head
                    and user.get("type") == "User" and login in approvers
                    and login != author
                    and (latest.get(login) or {}).get("state") == "APPROVED"):
                result.append(review)
        return result

    def check_pull(self, number, head, master, base=None, merge=None, tree=None):
        """Validate the reviewed tuple; return (pr, base, merge, tree)."""
        pr = self.pull(number)
        repo = self.repo
        if not (pr.get("state") == "open" and pr.get("base", {}).get("ref") == BRANCH
                and pr.get("base", {}).get("repo", {}).get("full_name") == repo):
            raise Refused("The PR must be open and target master")
        if (pr.get("head", {}).get("repo") or {}).get("full_name") != repo:
            raise Refused("Credentialed plans need a same-repository branch; promote the reviewed fork patch first")
        if pr.get("head", {}).get("sha") != head:
            raise Refused("The PR head is not the reviewed SHA")
        if pr.get("mergeable") is not True:
            raise Refused("The PR is not mergeable")
        pr_merge = pr.get("merge_commit_sha")
        if not (isinstance(pr_merge, str) and SHA_RE.match(pr_merge)):
            raise Incomplete("The PR has no test merge commit")
        if pr.get("base", {}).get("sha") != master:
            raise Refused("The PR base is not current master; update the PR or retry")
        parents, merge_tree = self.commit(pr_merge)
        if parents != [master, head]:
            raise Refused("The PR merge commit does not match master and the reviewed head")
        if base is not None and (base, merge, tree) != (master, pr_merge, merge_tree):
            raise Refused("The PR or master changed after the plan was requested; dispatch a new plan")
        return pr, master, pr_merge, merge_tree

    def verify_request(self, number, head, trusted, actor, base=None, merge=None, tree=None):
        """The full plan-request check: tuple, dispatcher, independent review, environment."""
        master = self.master()
        if master != trusted:
            raise Refused("Master changed after the plan was dispatched; dispatch a new plan")
        pr, base, merge, tree = self.check_pull(number, head, master, base, merge, tree)
        approvers = self.approvers(master)
        if actor not in approvers:
            raise Refused("Only an OWNERS approver may dispatch a credentialed plan")
        if not self.independent_approvals(pr, self.reviews(number), approvers, head):
            raise Refused("A current-head approval by an OWNERS approver other than the PR author is required")
        self.environment("oci-terraform-plan")
        return base, merge, tree


def write_outputs(values):
    path = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(f"{k}={v}\n" for k, v in values.items())
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(lines)
    else:
        sys.stdout.write(lines)


def summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def need(value, pattern, name):
    if not isinstance(value, str) or not pattern.match(value):
        raise Refused(f"Invalid {name}")
    return value


def read_artifact(gh, repo, run_id, name, member):
    artifacts = gh.paginate(f"/repos/{repo}/actions/runs/{run_id}/artifacts",
                            {"name": name}, key="artifacts")
    artifacts = [a for a in artifacts if a.get("name") == name]
    if len(artifacts) != 1:
        raise Refused(f"Expected exactly one {name} artifact in run {run_id}")
    artifact = artifacts[0]
    if artifact.get("expired") is not False:
        raise Refused(f"Artifact {name} has expired; dispatch a new plan")
    blob = gh.download(f"/repos/{repo}/actions/artifacts/{int(artifact['id'])}/zip")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            names = archive.namelist()
            if names != [member]:
                raise Refused(f"Artifact {name} must contain only {member}")
            return archive.read(member)
    except zipfile.BadZipFile:
        raise Incomplete(f"Artifact {name} is not a valid archive") from None


# The admission decision ---------------------------------------------------

class Decision:
    def __init__(self, admitted, scope, reason, evidence_time=None):
        self.admitted, self.scope, self.reason, self.evidence_time = admitted, scope, reason, evidence_time


def plan_runs(gh, repo, pr_number, newer_than):
    """Dispatch plan runs for this PR newer than the given run ID (newest first)."""
    prefix = f"OCI plan PR #{pr_number} at "
    runs = gh.paginate(f"/repos/{repo}/actions/workflows/terraform-oci.yml/runs",
                       {"event": "workflow_dispatch", "branch": BRANCH}, key="workflow_runs",
                       limit=20, stop=lambda r: int(r.get("id", 0)) <= newer_than)
    return [r for r in runs if int(r.get("id", 0)) > newer_than
            and str(r.get("display_title", "")).startswith(prefix)]


def check_plan_run(gh, checks, pr, head, master, merge_tree, run_id, attempt, digest):
    """Validate one oci-plan-approved line against the run, receipt and artifact."""
    repo = checks.repo
    run = gh.get(f"/repos/{repo}/actions/runs/{run_id}")
    if not (run.get("path") == WORKFLOW_PATH and run.get("event") == "workflow_dispatch"
            and run.get("head_branch") == BRANCH and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and (run.get("repository") or {}).get("full_name") == repo
            and str(run.get("id")) == run_id and str(run.get("run_attempt")) == attempt
            and run.get("display_title") == run_title(pr["number"], head)):
        raise Refused(f"Run {run_id} attempt {attempt} is not a successful current plan of this PR head")
    workflow_sha = need(run.get("head_sha"), SHA_RE, "run revision")
    compare = gh.get(f"/repos/{repo}/compare/{workflow_sha}...{master}")
    if compare.get("status") not in ("ahead", "identical"):
        raise Refused(f"Run {run_id} did not use a master revision")
    try:
        receipt = json.loads(read_artifact(gh, repo, run_id, receipt_artifact(attempt), "receipt.json"))
    except ValueError:
        raise Refused("The receipt is unreadable") from None
    expected = {
        "schema": RECEIPT_SCHEMA, "repository": repo, "pull_request": pr["number"],
        "head_sha": head, "base_sha": master, "merge_sha": pr["merge_commit_sha"],
        "merge_tree": merge_tree, "workflow_sha": workflow_sha, "run_id": int(run_id),
        "run_attempt": int(attempt), "artifact": plan_artifact(run_id, attempt),
        "digest": f"sha256:{digest}",
    }
    if receipt != expected:
        differing = sorted(k for k in set(expected) | set(receipt) if receipt.get(k) != expected.get(k))
        raise Refused(f"Receipt of run {run_id} does not match the current tuple ({', '.join(differing)}); dispatch a new plan")
    encrypted = read_artifact(gh, repo, run_id, plan_artifact(run_id, attempt), PLAN_MEMBER)
    if hashlib.sha256(encrypted).hexdigest() != digest:
        raise Refused(f"The plan artifact of run {run_id} does not match the approved digest")
    newer = plan_runs(gh, repo, pr["number"], int(run_id))
    if newer:
        raise Refused(f"Run {run_id} is superseded by run {newer[0].get('id')}")


def classify_merge(checks, master_tree, merge_tree):
    classes = set()
    for path, (old, new) in checks.diff(master_tree, merge_tree).items():
        kind = classify(path)
        if kind == "prow-config":
            kind = "privileged" if prow_gate_changed(checks.blob_text(old), checks.blob_text(new)) else None
        if kind:
            classes.add(kind)
    return classes


def evaluate(gh, checks, pr_number, head):
    """Decide admission for a PR head from current, immutable evidence."""
    pr = checks.pull(pr_number)
    if pr.get("base", {}).get("ref") != BRANCH:
        return Decision(True, "not-applicable", "the PR does not target master")
    if pr.get("head", {}).get("sha") != head:
        raise Refused("The PR head changed after this check started; it is re-evaluated on the new head")
    master = checks.master()
    merge = pr.get("merge_commit_sha")
    if pr.get("mergeable") is not True or not (isinstance(merge, str) and SHA_RE.match(merge)):
        raise Refused("The PR has no current test merge commit; resolve conflicts or retry")
    parents, merge_tree = checks.commit(merge)
    if parents != [master, head]:
        raise Refused("The PR test merge commit is not on current master; retry")
    _, master_tree = checks.commit(master)
    classes = classify_merge(checks, master_tree, merge_tree)
    if not classes:
        return Decision(True, "none", "no OCI platform, bootstrap or privileged path changed")
    if "bootstrap" in classes:
        return Decision(False, "bootstrap", "Bootstrap/IAM changes are held until a separately authorized bootstrap plan path exists")
    scope = "platform" if "platform" in classes else "privileged"
    approvers = checks.approvers(master)
    approvals = checks.independent_approvals(pr, checks.reviews(pr_number), approvers, head)
    if not approvals:
        return Decision(False, scope, "Waiting for a current-head approval by an OWNERS approver other than the author")
    if scope == "privileged":
        decision = Decision(True, scope, "privileged change independently approved at the current head",
                            max(r.get("submitted_at") or "" for r in approvals))
        used, plan = [r["id"] for r in approvals], None
    else:
        reasons, decision = [], None
        for review in reversed(approvals):
            for match in APPROVAL_RE.finditer(review.get("body") or ""):
                run_id, attempt, digest = match.groups()
                try:
                    check_plan_run(gh, checks, pr, head, master, merge_tree, run_id, attempt, digest)
                except NotFound as err:
                    reasons.append(f"Run {run_id} attempt {attempt}: {err}")
                    continue
                except Refused as err:
                    reasons.append(str(err))
                    continue
                reviewer = review["user"]["login"]
                decision = Decision(True, scope, f"plan run {run_id} attempt {attempt}, digest sha256:{digest}, "
                                    f"approved by {reviewer}", review.get("submitted_at") or "")
                used, plan = [review["id"]], (run_id, attempt)
                break
            if decision:
                break
        if not decision:
            detail = f" ({'; '.join(reasons)})" if reasons else ""
            return Decision(False, scope, "Waiting for an independent approval of a current OCI plan: dispatch "
                            "operation=plan for this head, then approve with its oci-plan-approved line" + detail)
    # Read the moving parts again immediately before reporting success.
    again = checks.pull(pr_number, wait_mergeable=False)
    if (checks.master() != master or again.get("state") != "open"
            or again.get("head", {}).get("sha") != head or again.get("merge_commit_sha") != merge
            or again.get("base", {}).get("ref") != BRANCH):
        raise Refused("The PR or master changed during evaluation; it is re-evaluated")
    current = {r["id"] for r in checks.independent_approvals(again, checks.reviews(pr_number), approvers, head)}
    if not set(used) <= current:
        raise Refused("The approving review changed during evaluation")
    if plan:
        run = gh.get(f"/repos/{checks.repo}/actions/runs/{plan[0]}")
        if str(run.get("run_attempt")) != plan[1] or run.get("conclusion") != "success" \
                or plan_runs(gh, checks.repo, pr_number, int(plan[0])):
            raise Refused("The approved plan run changed during evaluation")
    return decision


# Subcommands ------------------------------------------------------------

def cmd_env_check(args, gh):
    checks = Checks(gh, args.repo)
    for name in args.environment or ENVIRONMENTS:
        if name not in ENVIRONMENTS:
            raise Refused(f"Unknown environment {name}")
        checks.environment(name)
    print("Protected OCI environments verified.")


def cmd_deploy_check(args, gh):
    checks = Checks(gh, args.repo)
    trusted = need(args.trusted_sha, SHA_RE, "trusted master SHA")
    master = checks.master()
    if master != trusted:
        raise Refused(f"Master is now {master}; this deployment of {trusted} is superseded. "
                      "Dispatch operation=deploy if no newer OCI run is pending")
    for name in ENVIRONMENTS:
        checks.environment(name)
    print(f"Deployment of current master {trusted} verified.")


def cmd_dispatch_check(args, gh):
    checks = Checks(gh, args.repo)
    pr_number = need(args.pr, PR_RE, "PR number")
    head = need(args.head, SHA_RE, "reviewed head SHA")
    trusted = need(args.trusted_sha, SHA_RE, "trusted master SHA")
    actor = need(args.actor, LOGIN_RE, "dispatching actor").lower()
    recheck = args.base is not None
    if recheck:
        for value, name in ((args.base, "base"), (args.merge, "merge"), (args.tree, "tree")):
            need(value, SHA_RE, name)
    base, merge, tree = checks.verify_request(pr_number, head, trusted, actor, args.base, args.merge, args.tree)
    if not recheck:
        write_outputs({"pr": pr_number, "head_sha": head, "base_sha": base,
                       "merge_sha": merge, "merge_tree": tree})
        summary(f"### OCI Terraform plan request\n\nPR #{pr_number}, head `{head}`, "
                f"base `{base}`, merge `{merge}` (tree `{tree}`).")
    print(f"PR #{pr_number} verified at head {head}, base {base}, merge {merge}.")


def cmd_receipt(args, gh):
    checks = Checks(gh, args.repo)
    pr_number = need(args.pr, PR_RE, "PR number")
    head = need(args.head, SHA_RE, "head SHA")
    run_id = need(args.run_id, RUN_ID_RE, "run ID")
    attempt = need(args.attempt, ATTEMPT_RE, "run attempt")
    workflow_sha = need(args.workflow_sha, SHA_RE, "workflow SHA")
    actor = need(args.actor, LOGIN_RE, "dispatching actor").lower()
    for value, name in ((args.base, "base"), (args.merge, "merge"), (args.tree, "tree")):
        need(value, SHA_RE, name)
    checks.verify_request(pr_number, head, workflow_sha, actor, args.base, args.merge, args.tree)
    name = plan_artifact(run_id, attempt)
    encrypted = read_artifact(gh, args.repo, run_id, name, PLAN_MEMBER)
    digest = hashlib.sha256(encrypted).hexdigest()
    receipt = {
        "schema": RECEIPT_SCHEMA, "repository": args.repo, "pull_request": int(pr_number),
        "head_sha": head, "base_sha": args.base, "merge_sha": args.merge,
        "merge_tree": args.tree, "workflow_sha": workflow_sha, "run_id": int(run_id),
        "run_attempt": int(attempt), "artifact": name, "digest": f"sha256:{digest}",
    }
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(receipt, handle, sort_keys=True)
        handle.write("\n")
    line = f"oci-plan-approved: run={run_id} attempt={attempt} digest=sha256:{digest}"
    write_outputs({"digest": f"sha256:{digest}", "approval": line})
    summary(f"### OCI Terraform plan receipt\n\nPR #{pr_number}, head `{head}`, base "
            f"`{args.base}`, merge `{args.merge}`.\n\nEncrypted plan `{name}`, "
            f"digest `sha256:{digest}`.\n\nAfter inspecting this exact plan, approve the "
            f"PR head with this line in the review body:\n\n```\n{line}\n```")
    print(f"Receipt issued for run {run_id} attempt {attempt}, digest sha256:{digest}.")


def cmd_comment(args, gh):
    Checks(gh, args.repo)
    pr_number = need(args.pr, PR_RE, "PR number")
    with open(args.receipt, encoding="utf-8") as handle:
        receipt = json.load(handle)
    run_id = need(str(receipt.get("run_id")), RUN_ID_RE, "run ID")
    attempt = need(str(receipt.get("run_attempt")), ATTEMPT_RE, "run attempt")
    run_url = f"{args.server_url}/{args.repo}/actions/runs/{run_id}"
    line = f"oci-plan-approved: run={run_id} attempt={attempt} digest={receipt['digest']}"
    body = (f"{COMMENT_MARKER}\n### OCI Terraform plan receipt\n\n"
            f"Head `{receipt['head_sha']}`, base `{receipt['base_sha']}`, merge "
            f"`{receipt['merge_sha']}`.\n[Workflow run]({run_url}), attempt "
            f"{attempt}, encrypted plan digest `{receipt['digest']}`.\n\n"
            "The plan is available only to its configured recipients. After inspecting "
            "it, an OWNERS approver other than the author approves this head with:\n\n"
            f"```\n{line}\n```\n\nThe `{ADMISSION}` check is then re-evaluated automatically.")
    comments = gh.paginate(f"/repos/{args.repo}/issues/{pr_number}/comments")
    own = [c for c in comments
           if (c.get("user") or {}).get("login") == ACTIONS_BOT[0]
           and (c.get("user") or {}).get("id") == ACTIONS_BOT[1]
           and (c.get("body") or "").startswith(COMMENT_MARKER)]
    if own:
        gh.send("PATCH", f"/repos/{args.repo}/issues/comments/{int(own[-1]['id'])}", {"body": body})
    else:
        gh.send("POST", f"/repos/{args.repo}/issues/{pr_number}/comments", {"body": body})
    print("Receipt published on the pull request.")


def cmd_admission(args, gh):
    if args.repo != REPOSITORY:
        print(f"::notice title={ADMISSION}::scope=not-applicable")
        print(f"{ADMISSION}: not applicable to {args.repo}.")
        summary(f"{ADMISSION}: not applicable to this repository.")
        return
    if args.event != "pull_request":
        raise Refused(f"{ADMISSION} cannot evaluate {args.event} events")
    checks = Checks(gh, args.repo)
    decision = evaluate(gh, checks, need(args.pr, PR_RE, "PR number"), need(args.head, SHA_RE, "head SHA"))
    print(f"::notice title={ADMISSION}::scope={decision.scope}")
    if not decision.admitted:
        raise Refused(decision.reason)
    print(f"{ADMISSION}: admitted ({decision.reason}).")
    summary(f"{ADMISSION}: success, {decision.reason}.")


def admission_runs(gh, repo, head):
    data = gh.get(f"/repos/{repo}/commits/{head}/check-runs",
                  {"check_name": ADMISSION, "filter": "latest", "per_page": 100})
    runs = data.get("check_runs")
    if not isinstance(runs, list) or data.get("total_count") != len(runs):
        raise Incomplete(f"Cannot list the {ADMISSION} results")
    return [r for r in runs if r.get("name") == ADMISSION
            and (r.get("app") or {}).get("slug") == "github-actions"]


def recorded_scope(gh, repo, run):
    for note in gh.paginate(f"/repos/{repo}/check-runs/{int(run['id'])}/annotations", limit=2):
        match = SCOPE_RE.match(str(note.get("message", "")))
        if note.get("title") == ADMISSION and match:
            return match.group(1)
    return None


def refresh_pr(gh, checks, pr, prefilter=False):
    """Re-run every completed admission result that disagrees with the current evidence."""
    repo, number = checks.repo, str(pr["number"])
    head = pr.get("head", {}).get("sha")
    if pr.get("state") != "open" or not (isinstance(head, str) and SHA_RE.match(head)):
        return []
    runs = [r for r in admission_runs(gh, repo, head)
            if r.get("status") == "completed" and r.get("conclusion") in ("success", "failure")]
    if prefilter:
        runs = [r for r in runs if recorded_scope(gh, repo, r) not in ("none", "not-applicable", "bootstrap")]
    if not runs:
        return []
    try:
        decision = evaluate(gh, checks, number, head)
    except Refused as err:
        decision = Decision(False, None, str(err))
    rerun = []
    for run in runs:
        green = run["conclusion"] == "success"
        stale_green = green and not decision.admitted
        new_evidence = (not green and decision.admitted and decision.evidence_time
                        and str(run.get("completed_at") or "") < decision.evidence_time)
        if stale_green or new_evidence:
            gh.send("POST", f"/repos/{repo}/actions/jobs/{int(run['id'])}/rerun", {})
            rerun.append(int(run["id"]))
    if rerun:
        print(f"PR #{number}: re-ran {ADMISSION} {rerun} ({decision.reason}).")
    return rerun


def cmd_refresh(args, gh):
    checks = Checks(gh, args.repo)
    for number in args.pr:
        need(number, PR_RE, "PR number")
    for number in args.pr:
        refresh_pr(gh, checks, checks.pull(number, wait_mergeable=False))


def cmd_reconcile(args, gh):
    checks = Checks(gh, args.repo)
    failures = 0
    for pr in gh.paginate(f"/repos/{args.repo}/pulls", {"state": "open", "base": BRANCH}, limit=10):
        try:
            refresh_pr(gh, checks, pr, prefilter=True)
        except Incomplete as err:
            failures += 1
            print(f"PR #{pr.get('number')}: {err}", file=sys.stderr)
    if failures:
        raise Incomplete(f"{failures} PRs could not be reconciled")
    print("Admission results reconciled.")


def cmd_apply_approval(args, gh):
    checks = Checks(gh, args.repo)
    run_id = need(args.run_id, RUN_ID_RE, "run ID")
    attempt = need(args.attempt, ATTEMPT_RE, "run attempt")
    sha = need(args.sha, SHA_RE, "deployed SHA")
    run = gh.get(f"/repos/{args.repo}/actions/runs/{run_id}")
    if attempt != "1" or str(run.get("run_attempt")) != "1" or run.get("head_sha") != sha \
            or run.get("path") != WORKFLOW_PATH:
        raise Refused("A production apply runs only in the first attempt of its own deployment run")
    approvers = checks.approvers(sha)
    excluded = {need(a, LOGIN_RE, "actor").lower() for a in args.actor}
    commit = gh.get(f"/repos/{args.repo}/commits/{sha}")
    for key in ("author", "committer"):
        login = (commit.get(key) or {}).get("login")
        if login and login != "web-flow":
            excluded.add(login.lower())
    for pull in gh.paginate(f"/repos/{args.repo}/commits/{sha}/pulls"):
        login = (pull.get("user") or {}).get("login")
        if login:
            excluded.add(login.lower())
    approvals = gh.get(f"/repos/{args.repo}/actions/runs/{run_id}/approvals")
    if not isinstance(approvals, list):
        raise Incomplete("Cannot read the deployment approvals")
    relevant = [a for a in approvals
                if any(e.get("name") == "oci-terraform-apply" for e in a.get("environments", []))]
    approved = [a for a in relevant if a.get("state") == "approved"]
    if not approved or len(approved) != len(relevant):
        raise Refused("The production apply needs an approval and no rejection")
    for approval in approved:
        login = (approval.get("user") or {}).get("login", "").lower()
        if login not in approvers or login in excluded:
            raise Refused(f"Apply approver {login or '?'} is not an independent OWNERS approver")
    print("Production apply approved by an independent OWNERS approver.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", required=True)

    p = sub.add_parser("env-check", parents=[common])
    p.add_argument("--environment", action="append")
    p.set_defaults(func=cmd_env_check)

    p = sub.add_parser("deploy-check", parents=[common])
    p.add_argument("--trusted-sha", required=True)
    p.set_defaults(func=cmd_deploy_check)

    p = sub.add_parser("dispatch-check", parents=[common])
    for name in ("--pr", "--head", "--trusted-sha", "--actor"):
        p.add_argument(name, required=True)
    for name in ("--base", "--merge", "--tree"):
        p.add_argument(name)
    p.set_defaults(func=cmd_dispatch_check)

    p = sub.add_parser("receipt", parents=[common])
    for name in ("--pr", "--head", "--base", "--merge", "--tree", "--run-id",
                 "--attempt", "--workflow-sha", "--actor", "--out"):
        p.add_argument(name, required=True)
    p.set_defaults(func=cmd_receipt)

    p = sub.add_parser("comment", parents=[common])
    p.add_argument("--pr", required=True)
    p.add_argument("--receipt", required=True)
    p.add_argument("--server-url", default="https://github.com")
    p.set_defaults(func=cmd_comment)

    p = sub.add_parser("admission", parents=[common])
    p.add_argument("--pr", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--event", default="pull_request")
    p.set_defaults(func=cmd_admission)

    p = sub.add_parser("refresh", parents=[common])
    p.add_argument("--pr", action="append", required=True)
    p.set_defaults(func=cmd_refresh)

    p = sub.add_parser("reconcile", parents=[common])
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("apply-approval", parents=[common])
    p.add_argument("--run-id", required=True)
    p.add_argument("--attempt", required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--actor", action="append", default=[])
    p.set_defaults(func=cmd_apply_approval)

    args = parser.parse_args(argv)
    if args.command == "dispatch-check" and any(
            getattr(args, k) is not None for k in ("base", "merge", "tree")) and not all(
            getattr(args, k) is not None for k in ("base", "merge", "tree")):
        parser.error("--base, --merge and --tree go together")
    try:
        if args.command == "admission" and args.repo != REPOSITORY:
            gh = None
        else:
            gh = GitHub(os.environ.get("GH_TOKEN", ""),
                        os.environ.get("GITHUB_API_URL") or "https://api.github.com")
        args.func(args, gh)
    except Refused as err:
        print(f"Refused: {err}", file=sys.stderr)
        summary(f"**Refused:** {err}")
        return 1
    except Incomplete as err:
        print(f"Error: {err}", file=sys.stderr)
        summary(f"**Error (fail closed):** {err}")
        return 2
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as err:
        print(f"Error: unexpected data ({type(err).__name__}); failing closed.", file=sys.stderr)
        summary("**Error (fail closed):** unexpected data.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
