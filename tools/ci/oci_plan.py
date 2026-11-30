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
  summarize       value-free summary of a Terraform plan JSON (redacted addresses, actions)
  receipt         recheck a completed request and issue its public receipt
  admit-check     in the approved admission job: the receipt is still current
  comment         publish the receipt on the pull request
  admission       the always-reported oci-plan-admission merge gate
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
ADMISSION_ENVIRONMENT = "oci-plan-admission"
ENVIRONMENTS = ("oci-terraform-plan", "oci-terraform-apply", ADMISSION_ENVIRONMENT)
REQUEST_KINDS = ("plan", "approve")
REQUEST_ENVIRONMENTS = {
    "plan": ("oci-terraform-plan", ADMISSION_ENVIRONMENT),
    "approve": (ADMISSION_ENVIRONMENT,),
    "deploy": ("oci-terraform-plan", "oci-terraform-apply"),
}
# The only reviewer allowed to release either environment: test-infra-maintainers.
ENVIRONMENT_REVIEWERS = [("Team", 4123713)]
ENVIRONMENT_RULES = {"branch_policy", "required_reviewers", "wait_timer"}
RECEIPT_ARTIFACT = "oci-plan-receipt"
RECEIPT_SCHEMA = "oci-plan-receipt/v1"
PLAN_MEMBER = "summary.json"
SUMMARY_SCHEMA = "oci-plan-summary/v1"
SUMMARY_ACTIONS = {("create",): "create", ("update",): "update", ("delete",): "delete",
                   ("delete", "create"): "replace", ("create", "delete"): "replace"}
SUMMARY_ACTION_NAMES = ("create", "update", "delete", "replace")
SUMMARY_SKIPPED = {("no-op",), ("read",)}
# An instance key ([0], ["name"]) may come from a data source; it is never published.
INSTANCE_KEY_RE = re.compile(r'\[(?:"(?:[^"\\]|\\.)*"|[0-9]+)\]')
TF_NAME = r"[A-Za-z_][A-Za-z0-9_-]*"
REDACTED_INSTANCE = r"(?:\[…\])?"
MODULE_SEGMENT = rf"module\.{TF_NAME}{REDACTED_INSTANCE}"
TF_NAME_RE = re.compile(TF_NAME)
MODULE_PATH_RE = re.compile(rf"{MODULE_SEGMENT}(?:\.{MODULE_SEGMENT})*")
SUMMARY_ADDRESS_RE = re.compile(
    rf"(?:{MODULE_SEGMENT}\.)*(?:data\.)?{TF_NAME}\.{TF_NAME}{REDACTED_INSTANCE}(?: \(deposed\))?"
)
COMMENT_MARKER = "<!-- oci-plan-receipt -->"
ACTIONS_BOT = ("github-actions[bot]", 41898282)
MAX_DOWNLOAD = 256 * 1024 * 1024
MAX_TREES = 400

TIME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
SEARCH_CAP = 1000  # GitHub returns at most 1,000 results for a filtered workflow-run search

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}$")
# GitHub run IDs are 64-bit integers; test-infra runs already use 11 digits.
RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,18}$")
ATTEMPT_RE = re.compile(r"^[1-9][0-9]{0,4}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
# GitHub App identities (for example dependabot[bot]) may author PRs, never approve.
BOT_LOGIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,33})\[bot\]$")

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


def run_title(kind, pr, head):
    return f"OCI {kind} PR #{pr} at {head}"


def receipt_artifact(attempt):
    return f"{RECEIPT_ARTIFACT}-{attempt}"


def plan_artifact(run_id, attempt):
    return f"oci-plan-summary-{run_id}-{attempt}"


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

    def paginate_counted(self, path, params, key, cap=SEARCH_CAP):
        """A complete listing: every page announces the same total_count, the rows match it,
        and it is within the service cap (a larger result set cannot be read completely)."""
        params = dict(params or {}, per_page=100)
        url, items, totals = self._url(path, params), [], set()
        while url:
            status, headers, body = self._open(url)
            if status != 200:
                raise Incomplete(f"Unexpected status {status} for {path}")
            try:
                data = json.loads(body)
            except ValueError:
                raise Incomplete(f"Invalid JSON for {path}") from None
            if not isinstance(data, dict) or not isinstance(data.get(key), list):
                raise Incomplete(f"Unexpected page shape for {path}")
            total = data.get("total_count")
            if type(total) is not int or total < 0:
                raise Incomplete(f"No total_count for {path}")
            totals.add(total)
            items.extend(data[key])
            if len(items) > cap:
                break
            url = None
            for part in (headers.get("Link") or "").split(","):
                match = re.fullmatch(r'\s*<([^>]+)>;\s*rel="next"\s*', part)
                if match:
                    url = match.group(1)
                    if not url.startswith(self.api_url + "/"):
                        raise Incomplete("Pagination left the GitHub API")
        if len(totals) != 1 or totals.pop() != len(items):
            raise Incomplete(f"The {path} listing is incomplete or changed while reading")
        if len(items) > cap:
            raise Incomplete(f"The {path} listing exceeds the {cap}-result search limit")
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


# Strict readers for GitHub records -----------------------------------------
# Every field the decisions read is validated here; a missing, mistyped or
# ambiguous field raises Incomplete, so the PR is held (exit 2).

GIT_MODES = {"blob": {"100644", "100755", "120000"}, "tree": {"040000"}, "commit": {"160000"}}
REVIEW_STATES = {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"}


def need_dict(value, what):
    if not isinstance(value, dict):
        raise Incomplete(f"Unreadable {what}")
    return value


def need_field(record, key, pattern=None, kind=str, what="record"):
    value = need_dict(record, what).get(key)
    if kind is int:
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise Incomplete(f"Missing or invalid {key} in {what}")
    elif not isinstance(value, kind) or (kind is str and (not value or (pattern and not pattern.match(value)))):
        raise Incomplete(f"Missing or invalid {key} in {what}")
    return value


def is_one(value):
    """A JSON integer 1 (not true, not 1.0)."""
    return type(value) is int and value == 1


def need_login(user, what, allow_bot=False):
    """A present GitHub identity with an explicit account type; logins lower-cased.

    Only an author may be a GitHub App bot (type Bot, login ending in [bot]);
    dispatchers and approvers must be user accounts (type User)."""
    user = need_dict(user, f"{what} identity")
    login, kind = user.get("login"), user.get("type")
    if isinstance(login, str) and LOGIN_RE.match(login) and kind == "User":
        return login.lower()
    if allow_bot and isinstance(login, str) and BOT_LOGIN_RE.match(login) and kind == "Bot":
        return login
    raise Incomplete(f"Missing or invalid {what} identity")


def pr_record(pr, number):
    """The PR fields the gate reads, validated; base.ref decides applicability."""
    pr = need_dict(pr, "pull request")
    if need_field(pr, "number", kind=int, what="pull request") != int(number):
        raise Incomplete("The API returned another pull request")
    for key in ("state",):
        need_field(pr, key, what="pull request")
    base, head = need_dict(pr.get("base"), "PR base"), need_dict(pr.get("head"), "PR head")
    need_field(base, "ref", what="PR base")
    need_field(base, "sha", SHA_RE, what="PR base")
    need_field(need_dict(base.get("repo"), "PR base repository"), "full_name", what="PR base repository")
    need_field(head, "sha", SHA_RE, what="PR head")
    if head.get("repo") is not None:  # a deleted fork has no head repository
        need_field(need_dict(head["repo"], "PR head repository"), "full_name", what="PR head repository")
    if pr.get("mergeable") not in (True, False, None):
        raise Incomplete("Invalid mergeable state")
    merge = pr.get("merge_commit_sha")
    if merge is not None and not (isinstance(merge, str) and SHA_RE.match(merge)):
        raise Incomplete("Invalid test merge commit")
    need_login(pr.get("user"), "PR author", allow_bot=True)
    need_field(pr, "created_at", TIME_RE, what="pull request")
    return pr


def review_record(review):
    review = need_dict(review, "review")
    need_field(review, "id", kind=int, what="review")
    if review.get("state") not in REVIEW_STATES:
        raise Incomplete("Unknown review state")
    need_field(review, "commit_id", SHA_RE, what="review")
    return review, need_login(review.get("user"), "reviewer", allow_bot=True)


def approval_records(approvals, environment):
    """Run review history: every entry is validated; returns (state, login) for one environment."""
    if not isinstance(approvals, list):
        raise Incomplete("Cannot read the deployment approvals")
    result = []
    for entry in approvals:
        entry = need_dict(entry, "deployment approval")
        environments = entry.get("environments")
        if not isinstance(environments, list) or not environments:
            raise Incomplete("A deployment approval names no environment")
        names = [need_field(e, "name", what="approval environment") for e in environments]
        if entry.get("state") not in ("approved", "rejected"):
            raise Incomplete("Unknown deployment approval state")
        login = need_login(entry.get("user"), "deployment reviewer")
        if environment in names:
            result.append((entry["state"], login))
    return result


def run_record(run, what="workflow run"):
    run = need_dict(run, what)
    need_field(run, "id", kind=int, what=what)
    need_field(run, "run_number", kind=int, what=what)
    need_field(run, "display_title", what=what)
    return run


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
            pr = pr_record(self.gh.get(f"{self.base}/pulls/{number}"), number)
            if pr.get("mergeable") is not None or not wait_mergeable:
                break
            time.sleep(3)
        return pr

    def commit(self, sha):
        commit = need_dict(self.gh.get(f"{self.base}/git/commits/{sha}"), "commit")
        if commit.get("sha") != sha:
            raise Incomplete(f"The API did not return commit {sha}")
        parents = commit.get("parents")
        if not isinstance(parents, list):
            raise Incomplete(f"Cannot read the parents of {sha}")
        parents = [need_field(p, "sha", SHA_RE, what="commit parent") for p in parents]
        tree = need_field(need_dict(commit.get("tree"), "commit tree"), "sha", SHA_RE, what="commit tree")
        return parents, tree

    def tree(self, sha):
        self.trees += 1
        if self.trees > MAX_TREES:
            raise Incomplete("The diff touches too many directories; split the PR")
        data = need_dict(self.gh.get(f"{self.base}/git/trees/{sha}"), "tree")
        if data.get("sha") != sha:
            raise Incomplete(f"The API did not return tree {sha}")
        if data.get("truncated") is not False or not isinstance(data.get("tree"), list):
            raise Incomplete(f"Tree {sha} is truncated or unreadable")
        entries = {}
        for item in data["tree"]:
            item = need_dict(item, f"entry of tree {sha}")
            name, kind, mode, obj = item.get("path"), item.get("type"), item.get("mode"), item.get("sha")
            if not (isinstance(name, str) and name and "/" not in name and name not in (".", "..")
                    and kind in GIT_MODES and mode in GIT_MODES[kind]
                    and isinstance(obj, str) and SHA_RE.match(obj)):
                raise Incomplete(f"Unexpected entry in tree {sha}")
            if name in entries:
                raise Incomplete(f"Duplicate entry {name!r} in tree {sha}")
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
        """A regular file's text; None for an absent or non-regular side (treated as changed)."""
        if entry is None or entry[0] != "blob" or entry[1] != "100644":
            return None
        data = need_dict(self.gh.get(f"{self.base}/git/blobs/{entry[2]}"), "blob")
        if data.get("sha") != entry[2] or data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
            raise Incomplete(f"Cannot read blob {entry[2]}")
        try:
            raw = base64.b64decode(data["content"], validate=False)
        except ValueError:
            raise Incomplete(f"Cannot decode blob {entry[2]}") from None
        if hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() != entry[2]:
            raise Incomplete(f"Blob {entry[2]} does not match its content")
        try:
            return raw.decode()
        except UnicodeDecodeError:
            return None

    def approvers(self, ref):
        content = need_dict(self.gh.get(f"{self.base}/contents/OWNERS", {"ref": ref}), "OWNERS")
        if content.get("type") != "file" or content.get("encoding") != "base64" \
                or not isinstance(content.get("content"), str):
            raise Incomplete("Cannot read OWNERS")
        try:
            text = base64.b64decode(content.get("content", ""), validate=False).decode()
        except (ValueError, UnicodeDecodeError):
            raise Incomplete("Cannot decode OWNERS") from None
        return parse_owners(text)

    def reviews(self, number):
        """Reviews in submission order, each validated: [(review, login)]."""
        return [review_record(r) for r in self.gh.paginate(f"{self.base}/pulls/{number}/reviews")]

    def environment(self, name):
        env = need_dict(self.gh.get(f"{self.base}/environments/{name}"), f"environment {name}")
        if env.get("name") != name:
            raise Incomplete(f"The API did not return environment {name}")
        rules = env.get("protection_rules")
        if not isinstance(rules, list):
            raise Incomplete(f"Cannot read the {name} protection rules")
        problems = []
        unknown = sorted({str(need_dict(r, "protection rule").get("type")) for r in rules} - ENVIRONMENT_RULES)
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
            policies = need_dict(self.gh.get(f"{self.base}/environments/{name}/deployment-branch-policies",
                                             {"per_page": 100}), f"{name} branch policies")
            items = policies.get("branch_policies")
            if not isinstance(items, list) or policies.get("total_count") != len(items):
                raise Incomplete(f"Cannot read the {name} deployment branch policies")
            if [(p.get("name"), p.get("type")) for p in items] != [(BRANCH, "branch")]:
                problems.append("deployments must be limited to the master branch alone")
        if problems:
            raise Refused(f"Environment {name}: " + "; ".join(problems))

    # Decisions ------------------------------------------------------------
    @staticmethod
    def latest_decisions(reviews):
        latest = {}
        for review, login in reviews:
            if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login] = review
        return latest

    def independent_approvals(self, pr, reviews, approvers, head):
        """Human OWNERS approvers other than the author whose latest decision approves this head."""
        author = need_login(pr.get("user"), "PR author", allow_bot=True)
        return [review for login, review in self.latest_decisions(reviews).items()
                if review["state"] == "APPROVED" and review["commit_id"] == head
                and review["user"]["type"] == "User" and login in approvers and login != author]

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

    def verify_request(self, number, head, trusted, actor, operation, base=None, merge=None, tree=None):
        """The full request check: tuple, dispatcher, independent review, environments."""
        master = self.master()
        if master != trusted:
            raise Refused("Master changed after the request was dispatched; dispatch a new one")
        pr, base, merge, tree = self.check_pull(number, head, master, base, merge, tree)
        approvers = self.approvers(master)
        if actor not in approvers:
            raise Refused("Only an OWNERS approver may dispatch a plan or approval request")
        if not self.independent_approvals(pr, self.reviews(number), approvers, head):
            raise Refused("A current-head approval by an OWNERS approver other than the PR author is required")
        for name in REQUEST_ENVIRONMENTS[operation]:
            self.environment(name)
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
    artifacts = gh.paginate_counted(f"/repos/{repo}/actions/runs/{run_id}/artifacts",
                                    {"name": name}, "artifacts")
    artifacts = [need_dict(a, "artifact") for a in artifacts]
    if any(not isinstance(a.get("name"), str) for a in artifacts):
        raise Incomplete(f"An artifact of run {run_id} has no name")
    artifacts = [a for a in artifacts if a["name"] == name]
    if len(artifacts) != 1:
        raise Refused(f"Expected exactly one {name} artifact in run {run_id}")
    artifact = artifacts[0]
    artifact_id = need_field(artifact, "id", kind=int, what="artifact")
    if need_field(need_dict(artifact.get("workflow_run"), "artifact run"), "id", kind=int,
                  what="artifact run") != int(run_id):
        raise Incomplete(f"Artifact {name} does not belong to run {run_id}")
    if artifact.get("expired") is True:
        raise Refused(f"Artifact {name} of run {run_id} has expired; dispatch a new request")
    if artifact.get("expired") is not False:
        raise Incomplete(f"Artifact {name} has no expiry state")
    blob = gh.download(f"/repos/{repo}/actions/artifacts/{artifact_id}/zip")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            names = archive.namelist()
            if names != [member]:
                raise Refused(f"Artifact {name} must contain only {member}")
            return archive.read(member)
    except zipfile.BadZipFile:
        raise Incomplete(f"Artifact {name} is not a valid archive") from None


def make_receipt(repo, pr_number, kind, head, base, merge, tree, workflow_sha, run_id, attempt, digest):
    return {
        "schema": RECEIPT_SCHEMA, "repository": repo, "pull_request": int(pr_number), "kind": kind,
        "head_sha": head, "base_sha": base, "merge_sha": merge, "merge_tree": tree,
        "workflow_sha": workflow_sha, "run_id": int(run_id), "run_attempt": int(attempt),
        "artifact": plan_artifact(run_id, attempt) if kind == "plan" else None,
        "digest": f"sha256:{digest}" if digest else None,
    }


# The admission decision ---------------------------------------------------

class Decision:
    def __init__(self, admitted, scope, reason):
        self.admitted, self.scope, self.reason = admitted, scope, reason


def request_runs(gh, repo, titles, since):
    """Dispatch runs of the OCI workflow since the PR was opened whose title is one of `titles`.

    The listing must be complete (total_count, within GitHub's search limit) and
    every row classifiable (ID, run number, title) and within the query; a row
    that cannot be classified could be a newer request, so it holds. Requests
    for this PR cannot predate it."""
    runs = [run_record(r, "dispatch run") for r in gh.paginate_counted(
        f"/repos/{repo}/actions/workflows/terraform-oci.yml/runs",
        {"event": "workflow_dispatch", "branch": BRANCH, "created": f">={since}"}, "workflow_runs")]
    if any(r.get("event") != "workflow_dispatch" or r.get("head_branch") != BRANCH for r in runs):
        raise Incomplete("The run listing returned a run outside the dispatch query")
    for key in ("id", "run_number"):
        if len({r[key] for r in runs}) != len(runs):
            raise Incomplete(f"Dispatch runs share a {key}; the request order is ambiguous")
    return [r for r in runs if r["display_title"] in titles]


def decisive_run(gh, repo, pr, head, scope):
    """The newest eligible request for this PR head, by workflow run number.

    Eligible: plan requests for platform changes, plan or approve requests for
    privileged ones. run_number increases with each run of the workflow; the
    run ID is only an identifier. A missing or repeated run number holds."""
    kinds = ("plan",) if scope == "platform" else REQUEST_KINDS
    runs = request_runs(gh, repo, {run_title(kind, pr["number"], head) for kind in kinds}, pr["created_at"])
    return max(runs, key=lambda r: r["run_number"]) if runs else None


def check_request_run(run, repo, run_id, workflow_sha=None):
    """A successful, completed first-attempt master dispatch of the OCI workflow."""
    if not (run.get("id") == int(run_id) and run.get("path") == WORKFLOW_PATH
            and run.get("event") == "workflow_dispatch" and run.get("head_branch") == BRANCH
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and is_one(run.get("run_attempt"))
            and (run.get("repository") or {}).get("full_name") == repo):
        raise Refused(f"Run {run_id} is not a successful first-attempt master request")
    sha = need_field(run, "head_sha", SHA_RE, what="request run")
    if workflow_sha is not None and sha != workflow_sha:
        raise Refused(f"Run {run_id} changed revision during evaluation")
    return sha


def admitted_by(gh, checks, pr, head, master, merge_tree, approvers, run, need_plan):
    """Return the admitting approver if this request run is current, approved evidence."""
    repo = checks.repo
    run_id = str(run["id"])
    kind = "plan" if run["display_title"] == run_title("plan", pr["number"], head) else "approve"
    if need_plan and kind != "plan":
        raise Refused(f"Run {run_id} approves without a plan; platform changes need an approved plan")
    workflow_sha = check_request_run(run, repo, run_id)
    compare = need_dict(gh.get(f"/repos/{repo}/compare/{workflow_sha}...{master}"), "comparison")
    if compare.get("status") not in ("ahead", "identical"):
        raise Refused(f"Run {run_id} did not use a master revision")
    try:
        receipt = json.loads(read_artifact(gh, repo, run_id, receipt_artifact(1), "receipt.json"))
    except ValueError:
        raise Incomplete(f"The receipt of run {run_id} is unreadable") from None
    digest = None
    if kind == "plan":
        data = read_artifact(gh, repo, run_id, plan_artifact(run_id, 1), PLAN_MEMBER)
        read_summary(data)
        digest = hashlib.sha256(data).hexdigest()
    expected = make_receipt(repo, pr["number"], kind, head, master, pr["merge_commit_sha"], merge_tree,
                            workflow_sha, run_id, 1, digest)
    if receipt != expected:
        differing = sorted(k for k in set(expected) | set(receipt) if receipt.get(k) != expected.get(k))
        raise Refused(f"Run {run_id} does not match the current tuple ({', '.join(differing)})")
    relevant = approval_records(gh.get(f"/repos/{repo}/actions/runs/{run_id}/approvals"), ADMISSION_ENVIRONMENT)
    excluded = {need_login(pr.get("user"), "PR author", allow_bot=True),
                need_login(run.get("triggering_actor"), "run dispatcher")}
    if not relevant or any(state != "approved" for state, _ in relevant):
        raise Refused(f"Run {run_id} has no {ADMISSION_ENVIRONMENT} approval, or a rejection")
    logins = {login for _, login in relevant}
    if not logins <= approvers or logins & excluded:
        raise Refused(f"Run {run_id} was not approved by an independent OWNERS approver")
    return run_id, kind, digest, sorted(logins), workflow_sha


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
    """Decide admission for a PR head when this check evaluates.

    The newest request run for the head that could admit the change decides:
    it must be a successful first-attempt run whose receipt matches the
    current head, base and merge tree, with an oci-plan-admission deployment
    approval by an independent OWNERS approver. Run approvals cannot be
    withdrawn; head and base changes re-trigger this check. Missing or
    unreadable evidence holds the PR at evaluation time; an earlier result is
    not re-evaluated when artifacts expire or a newer request appears. To stop
    a merge, a maintainer submits a blocking Request changes review.
    """
    pr = checks.pull(pr_number)
    if pr.get("base", {}).get("ref") != BRANCH:
        return Decision(True, "not-applicable", "the PR does not target master")
    if pr.get("head", {}).get("sha") != head:
        raise Refused("The PR head changed after this check started; it is re-evaluated on the new head")
    master = checks.master()
    merge = pr.get("merge_commit_sha")
    if pr.get("mergeable") is not True or not (isinstance(merge, str) and SHA_RE.match(merge)):
        raise Refused("The PR has no current test merge commit; resolve conflicts or retry")
    if pr["base"]["sha"] != master:
        raise Refused("The PR base is not current master; update the PR or retry")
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
    newest = decisive_run(gh, checks.repo, pr, head, scope)
    waiting = (f"an OWNERS approver dispatches operation={'plan' if scope == 'platform' else 'approve'} for this "
               f"head, and another approves its {ADMISSION_ENVIRONMENT} deployment")
    if newest is None:
        return Decision(False, scope, f"Waiting for an admitted request: {waiting}")
    try:
        found = admitted_by(gh, checks, pr, head, master, merge_tree, approvers, newest, scope == "platform")
    except (Refused, NotFound) as err:
        return Decision(False, scope, f"The newest request for this head does not admit it ({err}); {waiting}")
    run_id, kind, digest, logins, workflow_sha = found
    # Read the moving parts again immediately before reporting success.
    again = checks.pull(pr_number, wait_mergeable=False)
    if (checks.master() != master or again["state"] != "open" or again["mergeable"] is not True
            or again["head"]["sha"] != head or again.get("merge_commit_sha") != merge
            or again["base"]["ref"] != BRANCH or again["base"]["sha"] != master):
        raise Refused("The PR or master changed during evaluation; it is re-evaluated")
    latest = decisive_run(gh, checks.repo, again, head, scope)
    if latest is None or str(latest["id"]) != run_id:
        raise Refused("A newer request for this head appeared during evaluation")
    check_request_run(latest, checks.repo, run_id, workflow_sha)
    check_request_run(need_dict(gh.get(f"/repos/{checks.repo}/actions/runs/{run_id}"), "request run"),
                      checks.repo, run_id, workflow_sha)
    what = f"plan digest sha256:{digest}" if digest else "approval request"
    return Decision(True, scope, f"run {run_id} ({what}) approved by {', '.join(logins)}")


# Plan summaries -------------------------------------------------------------

def summarize_plan(plan):
    """Count changed resources by redacted address and action; no attribute values or outputs."""
    plan = need_dict(plan, "plan")
    changes = plan.get("resource_changes", [])
    if not isinstance(changes, list):
        raise Incomplete("The plan has no readable resource changes")
    rows = {}
    for change in changes:
        change = need_dict(change, "resource change")
        actions = need_dict(change.get("change"), "resource change").get("actions")
        if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
            raise Incomplete("A resource change has no readable actions")
        if tuple(actions) in SUMMARY_SKIPPED:
            continue
        action = SUMMARY_ACTIONS.get(tuple(actions))
        mode, kind, name = change.get("mode"), change.get("type"), change.get("name")
        if action is None or mode not in ("managed", "data") or not all(
                isinstance(v, str) and TF_NAME_RE.fullmatch(v) for v in (kind, name)):
            raise Incomplete("Unrecognized resource change")
        module = change.get("module_address")
        prefix = ""
        if module is not None:
            prefix = INSTANCE_KEY_RE.sub("[…]", module) if isinstance(module, str) else ""
            if not MODULE_PATH_RE.fullmatch(prefix):
                raise Incomplete("Unrecognized module address")
            prefix += "."
        address = prefix + ("data." if mode == "data" else "") + f"{kind}.{name}"
        if "index" in change:
            address += "[…]"
        if "deposed" in change:
            address += " (deposed)"
        rows[(address, action)] = rows.get((address, action), 0) + 1
    counts = dict.fromkeys(SUMMARY_ACTION_NAMES, 0)
    resources = []
    for (address, action), instances in sorted(rows.items()):
        counts[action] += instances
        resources.append({"address": address, "action": action, "instances": instances})
    return {"schema": SUMMARY_SCHEMA, "counts": counts, "resources": resources}


def summary_bytes(summary):
    return (json.dumps(summary, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def describe_resource_counts(counts):
    changes = ", ".join(f"{count} to {action}" for action, count in counts.items() if count)
    return f"{changes}." if changes else "No resource creates, updates, deletes or replacements."


def summary_markdown(summary):
    lines = [describe_resource_counts(summary["counts"]), "",
             "| Resource (instance keys redacted) | Action | Instances |", "|---|---|---|"]
    lines += [f"| `{r['address']}` | {r['action']} | {r['instances']} |" for r in summary["resources"]]
    return "\n".join(lines)


def read_summary(data):
    """Accept only canonical summaries with the public address and action schema."""
    try:
        summary = json.loads(data)
    except ValueError:
        raise Incomplete("The plan summary is unreadable") from None
    summary = need_dict(summary, "plan summary")
    if summary.keys() != {"schema", "counts", "resources"} or summary["schema"] != SUMMARY_SCHEMA:
        raise Incomplete("The plan summary is not canonical")
    counts = need_dict(summary["counts"], "plan summary counts")
    if counts.keys() != set(SUMMARY_ACTION_NAMES) or any(type(value) is not int for value in counts.values()):
        raise Incomplete("The plan summary has invalid action counts")
    if not isinstance(summary["resources"], list):
        raise Incomplete("The plan summary has no resource list")
    totals = dict.fromkeys(SUMMARY_ACTION_NAMES, 0)
    previous = ("", "")
    for row in summary["resources"]:
        row = need_dict(row, "plan summary resource")
        if row.keys() != {"address", "action", "instances"}:
            raise Incomplete("The plan summary resource has extra or missing fields")
        address, action, instances = row["address"], row["action"], row["instances"]
        if (not isinstance(address, str) or not SUMMARY_ADDRESS_RE.fullmatch(address)
                or not isinstance(action, str) or action not in totals
                or type(instances) is not int or instances < 1 or (address, action) <= previous):
            raise Incomplete("The plan summary has an invalid resource entry")
        totals[action] += instances
        previous = (address, action)
    if totals != counts:
        raise Incomplete("The plan summary action counts do not match its resources")
    if summary_bytes(summary) != data:
        raise Incomplete("The plan summary is not canonical")
    return summary


# Subcommands ------------------------------------------------------------

def cmd_summarize(args, gh):
    with open(args.plan_json, encoding="utf-8") as handle:
        try:
            plan = json.load(handle)
        except ValueError:
            raise Incomplete("The plan JSON is unreadable") from None
    plan_summary = summarize_plan(plan)
    data = summary_bytes(plan_summary)
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    with open(args.out, "wb") as handle:
        handle.write(data)
    write_outputs({"summary_digest": digest})
    summary(f"### OCI plan summary\n\nDigest `{digest}`.\n\n{summary_markdown(plan_summary)}")
    if args.expect is not None and args.expect != digest:
        raise Refused(f"The fresh plan ({digest}) differs from the approved summary ({args.expect}); "
                      "start a new deployment")
    match = " Matches the approved summary." if args.expect else ""
    print(f"Plan summary {digest}. {describe_resource_counts(plan_summary['counts'])}{match}")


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
    for name in REQUEST_ENVIRONMENTS["deploy"]:
        checks.environment(name)
    print(f"Deployment of current master {trusted} verified.")


def cmd_dispatch_check(args, gh):
    checks = Checks(gh, args.repo)
    if args.operation not in REQUEST_KINDS:
        raise Refused("Unknown request operation")
    pr_number = need(args.pr, PR_RE, "PR number")
    head = need(args.head, SHA_RE, "reviewed head SHA")
    trusted = need(args.trusted_sha, SHA_RE, "trusted master SHA")
    actor = need(args.actor, LOGIN_RE, "dispatching actor").lower()
    recheck = args.base is not None
    if recheck:
        for value, name in ((args.base, "base"), (args.merge, "merge"), (args.tree, "tree")):
            need(value, SHA_RE, name)
    base, merge, tree = checks.verify_request(pr_number, head, trusted, actor, args.operation,
                                              args.base, args.merge, args.tree)
    if not recheck:
        write_outputs({"pr": pr_number, "head_sha": head, "base_sha": base,
                       "merge_sha": merge, "merge_tree": tree})
        summary(f"### OCI {args.operation} request\n\nPR #{pr_number}, head `{head}`, "
                f"base `{base}`, merge `{merge}` (tree `{tree}`).")
    print(f"PR #{pr_number} verified at head {head}, base {base}, merge {merge}.")


def receipt_args(args):
    if args.kind not in REQUEST_KINDS:
        raise Refused("Unknown receipt kind")
    values = (need(args.pr, PR_RE, "PR number"), need(args.head, SHA_RE, "head SHA"),
              need(args.base, SHA_RE, "base"), need(args.merge, SHA_RE, "merge"), need(args.tree, SHA_RE, "tree"),
              need(args.run_id, RUN_ID_RE, "run ID"), need(args.attempt, ATTEMPT_RE, "run attempt"),
              need(args.workflow_sha, SHA_RE, "workflow SHA"), need(args.actor, LOGIN_RE, "dispatching actor").lower())
    if values[6] != "1":
        raise Refused("Requests have a single attempt; dispatch a new one")
    return values


def cmd_receipt(args, gh):
    checks = Checks(gh, args.repo)
    pr_number, head, base, merge, tree, run_id, attempt, workflow_sha, actor = receipt_args(args)
    checks.verify_request(pr_number, head, workflow_sha, actor, args.kind, base, merge, tree)
    digest = None
    if args.kind == "plan":
        data = read_artifact(gh, args.repo, run_id, plan_artifact(run_id, attempt), PLAN_MEMBER)
        read_summary(data)
        digest = hashlib.sha256(data).hexdigest()
        with open(args.summary_out, "wb") as handle:
            handle.write(data)
    receipt = make_receipt(args.repo, pr_number, args.kind, head, base, merge, tree, workflow_sha,
                           run_id, attempt, digest)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(receipt, handle, sort_keys=True)
        handle.write("\n")
    write_outputs({"digest": receipt["digest"] or ""})
    plan = f"Plan summary `{receipt['artifact']}`, digest `{receipt['digest']}`.\n\n" if digest else ""
    summary(f"### OCI {args.kind} receipt\n\nPR #{pr_number}, head `{head}`, base `{base}`, merge "
            f"`{merge}`.\n\n{plan}An OWNERS approver other than the author and the dispatcher "
            f"{'reviews this plan summary, then ' if digest else ''}approves the `{ADMISSION_ENVIRONMENT}` "
            f"deployment of this run.")
    print(f"Receipt issued for run {run_id}" + (f", digest {receipt['digest']}." if digest else "."))


def cmd_admit_check(args, gh):
    """Run in the approved admission job: the receipt still matches the current tuple."""
    checks = Checks(gh, args.repo)
    pr_number, head, base, merge, tree, run_id, attempt, workflow_sha, actor = receipt_args(args)
    checks.verify_request(pr_number, head, workflow_sha, actor, args.kind, base, merge, tree)
    try:
        receipt = json.loads(read_artifact(gh, args.repo, run_id, receipt_artifact(attempt), "receipt.json"))
    except ValueError:
        raise Refused("The receipt is unreadable") from None
    digest = receipt.get("digest")
    if args.kind == "plan":
        data = read_artifact(gh, args.repo, run_id, plan_artifact(run_id, attempt), PLAN_MEMBER)
        read_summary(data)
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
    expected = make_receipt(args.repo, pr_number, args.kind, head, base, merge, tree, workflow_sha, run_id,
                            attempt, digest[len("sha256:"):] if digest else None)
    if receipt != expected:
        raise Refused("The approved request no longer matches the PR; dispatch a new one")
    print(f"Admission approved for run {run_id}; re-run the {ADMISSION} check of PR #{pr_number}.")
    summary(f"Admission approved for PR #{pr_number} at `{head}`. Re-run the `{ADMISSION}` check.")


def cmd_comment(args, gh):
    Checks(gh, args.repo)
    pr_number = need(args.pr, PR_RE, "PR number")
    with open(args.receipt, encoding="utf-8") as handle:
        receipt = json.load(handle)
    run_id = need(str(receipt.get("run_id")), RUN_ID_RE, "run ID")
    kind = receipt.get("kind")
    run_url = f"{args.server_url}/{args.repo}/actions/runs/{run_id}"
    plan = ""
    if receipt.get("digest"):
        with open(args.summary, "rb") as handle:
            data = handle.read()
        if "sha256:" + hashlib.sha256(data).hexdigest() != receipt["digest"]:
            raise Incomplete("The plan summary does not match the receipt")
        plan = (f" Plan summary digest `{receipt['digest']}`; values are never published.\n\n"
                + summary_markdown(read_summary(data)))
    body = (f"{COMMENT_MARKER}\n### OCI {kind} receipt\n\n"
            f"Head `{receipt['head_sha']}`, base `{receipt['base_sha']}`, merge `{receipt['merge_sha']}`. "
            f"[Workflow run]({run_url}).{plan}\n\n"
            f"An OWNERS approver other than the author and the dispatcher "
            f"{'reviews the change and this summary, then ' if receipt.get('digest') else ''}approves the "
            f"`{ADMISSION_ENVIRONMENT}` deployment of that run and re-runs the `{ADMISSION}` check. "
            "The newest request for a head decides. To stop a merge, submit a blocking Request changes review.")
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
        print(f"{ADMISSION}: not applicable to {args.repo}.")
        summary(f"{ADMISSION}: not applicable to this repository.")
        return
    if args.event != "pull_request":
        raise Refused(f"{ADMISSION} cannot evaluate {args.event} events")
    checks = Checks(gh, args.repo)
    decision = evaluate(gh, checks, need(args.pr, PR_RE, "PR number"), need(args.head, SHA_RE, "head SHA"))
    if not decision.admitted:
        raise Refused(decision.reason)
    print(f"{ADMISSION}: admitted ({decision.reason}).")
    summary(f"{ADMISSION}: success, {decision.reason}.")


def cmd_apply_approval(args, gh):
    checks = Checks(gh, args.repo)
    run_id = need(args.run_id, RUN_ID_RE, "run ID")
    attempt = need(args.attempt, ATTEMPT_RE, "run attempt")
    sha = need(args.sha, SHA_RE, "deployed SHA")
    run = need_dict(gh.get(f"/repos/{args.repo}/actions/runs/{run_id}"), "deployment run")
    if not (attempt == "1" and is_one(run.get("run_attempt")) and run.get("id") == int(run_id)
            and run.get("head_sha") == sha and run.get("path") == WORKFLOW_PATH
            and run.get("head_branch") == BRANCH and run.get("event") in ("push", "workflow_dispatch")
            and (run.get("repository") or {}).get("full_name") == args.repo):
        raise Refused("A production apply runs only in the first attempt of its own master deployment run")
    approvers = checks.approvers(sha)
    excluded = {need(a, LOGIN_RE, "actor").lower() for a in args.actor}
    commit = need_dict(gh.get(f"/repos/{args.repo}/commits/{sha}"), "commit")
    if commit.get("sha") != sha:
        raise Incomplete(f"The API returned another commit than {sha}")
    for key in ("author", "committer"):
        if key not in commit:
            raise Incomplete(f"The commit record has no {key}")
        if commit[key] is not None:  # null when the email has no GitHub account
            excluded.add(need_login(commit[key], f"commit {key}", allow_bot=True))
    for pull in gh.paginate(f"/repos/{args.repo}/commits/{sha}/pulls"):
        excluded.add(need_login(need_dict(pull, "pull request").get("user"), "PR author", allow_bot=True))
    relevant = approval_records(gh.get(f"/repos/{args.repo}/actions/runs/{run_id}/approvals"),
                                "oci-terraform-apply")
    if not relevant or any(state != "approved" for state, _ in relevant):
        raise Refused("The production apply needs an approval and no rejection")
    for _, login in relevant:
        if login not in approvers or login in excluded:
            raise Refused(f"Apply approver {login} is not an independent OWNERS approver")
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
    for name in ("--pr", "--head", "--trusted-sha", "--actor", "--operation"):
        p.add_argument(name, required=True)
    for name in ("--base", "--merge", "--tree"):
        p.add_argument(name)
    p.set_defaults(func=cmd_dispatch_check)

    for command, func in (("receipt", cmd_receipt), ("admit-check", cmd_admit_check)):
        p = sub.add_parser(command, parents=[common])
        for name in ("--kind", "--pr", "--head", "--base", "--merge", "--tree", "--run-id",
                     "--attempt", "--workflow-sha", "--actor") + (("--out",) if command == "receipt" else ()):
            p.add_argument(name, required=True)
        if command == "receipt":
            p.add_argument("--summary-out", default=os.devnull)
        p.set_defaults(func=func)

    p = sub.add_parser("summarize")
    p.add_argument("--plan-json", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--expect")
    p.set_defaults(func=cmd_summarize, repo=None)

    p = sub.add_parser("comment", parents=[common])
    p.add_argument("--pr", required=True)
    p.add_argument("--receipt", required=True)
    p.add_argument("--summary", default=os.devnull)
    p.add_argument("--server-url", default="https://github.com")
    p.set_defaults(func=cmd_comment)

    p = sub.add_parser("admission", parents=[common])
    p.add_argument("--pr", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--event", default="pull_request")
    p.set_defaults(func=cmd_admission)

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
        if args.command == "summarize" or (args.command == "admission" and args.repo != REPOSITORY):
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
