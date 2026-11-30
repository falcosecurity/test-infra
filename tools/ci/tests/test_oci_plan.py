# SPDX-License-Identifier: Apache-2.0
"""Offline tests for tools/ci/oci_plan.py against a local fake GitHub API."""

import base64
import contextlib
import copy
import hashlib
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.parse
import zipfile

CI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, CI)
import oci_plan  # noqa: E402

REPO = "falcosecurity/test-infra"
R = f"/repos/{REPO}"
MASTER = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
OLD = "e" * 40
NEW_MASTER = "f" * 40
# A real test-infra run ID has eleven digits.
RUN = 35240681035
ATTEMPT = 1
OWNERS = "approvers:\n  - maintainer1\n  - maintainer2\n  - author1\nemeritus_approvers:\n  - old\n"
ENCRYPTED = b"age-encryption.org/v1 fake ciphertext"
DIGEST = hashlib.sha256(ENCRYPTED).hexdigest()
APPROVAL = f"oci-plan-approved: run={RUN} attempt={ATTEMPT} digest=sha256:{DIGEST}"
PROW = """branch-protection:
  orgs:
    falcosecurity:
      required_status_checks:
        contexts:
          - dco
plank:
  default_decoration_configs:
    image: example/clonerefs:v1
tide:
  context_options:
    from-branch-protection: true
"""
MASTER_FILES = {
    "OWNERS": OWNERS,
    "README.md": "readme",
    "config/clusters/oci/cluster.tf": "resource {}",
    "config/clusters/oci/README.md": "docs",
    "config/clusters/oci/bootstrap/iam.tf": "iam",
    "config/clusters/aws/main.tf": "aws",
    "config/jobs/build-drivers/jobs.yaml": "jobs",
    "config/prow/oci/config.yaml": PROW,
    "tools/ci/oci-session.sh": "session",
    ".github/workflows/ci.yml": "ci",
}


def zipped(name, data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, data)
    return out.getvalue()


def blob_sha(text):
    return hashlib.sha1(text.encode()).hexdigest()


def build_tree(routes, files):
    """Register fake Git trees and blobs for {path: text or (mode, type, sha)}."""
    def node(entries_by_path):
        entries, dirs = [], {}
        for path, value in entries_by_path.items():
            name, _, rest = path.partition("/")
            if rest:
                dirs.setdefault(name, {})[rest] = value
                continue
            if isinstance(value, str):
                sha = blob_sha(value)
                routes[f"{R}/git/blobs/{sha}"] = {"encoding": "base64",
                                                   "content": base64.b64encode(value.encode()).decode()}
                value = ("100644", "blob", sha)
            entries.append({"path": name, "mode": value[0], "type": value[1], "sha": value[2]})
        for name, sub in dirs.items():
            entries.append({"path": name, "mode": "040000", "type": "tree", "sha": node(sub)})
        entries.sort(key=lambda e: e["path"])
        sha = hashlib.sha1(json.dumps(entries).encode()).hexdigest()
        routes[f"{R}/git/trees/{sha}"] = {"sha": sha, "tree": entries, "truncated": False}
        return sha
    return node(files)


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    routes = {}
    requests = []

    def log_message(self, *args):
        pass

    def _reply(self, status, body=b"", headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.requests.append(("GET", self.path, self.headers.get("Authorization")))
        if self.path.startswith("/blob/"):
            if self.headers.get("Authorization"):
                return self._reply(403, b"token leaked to blob storage")
            return self._reply(200, self.routes[self.path])
        parsed = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        query.pop("per_page", None)
        key = parsed.path + ("?" + urllib.parse.urlencode(sorted(query.items())) if query else "")
        route = self.routes.get(key, self.routes.get(parsed.path))
        if route is None:
            return self._reply(404, b'{"message": "Not Found"}')
        if callable(route):
            route = route(self)
        status, body, headers = route if isinstance(route, tuple) else (200, route, {})
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return self._reply(status, body, headers)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.requests.append((self.command, self.path, json.loads(self.rfile.read(length) or b"{}")))
        self._reply(201, b"{}")

    do_PATCH = do_POST


def approve(login="maintainer1", body=APPROVAL, commit=HEAD, state="APPROVED", review_id=1,
            submitted="2026-11-30T12:00:00Z"):
    return {"id": review_id, "user": {"login": login, "type": "User"}, "state": state,
            "commit_id": commit, "body": body, "submitted_at": submitted}


def environment():
    return {
        "can_admins_bypass": False,
        "protection_rules": [
            {"type": "branch_policy"},
            {"type": "required_reviewers", "prevent_self_review": True,
             "reviewers": [{"type": "Team", "reviewer": {"id": 4123713, "slug": "test-infra-maintainers"}}]},
        ],
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
    }


def base_routes(server):
    api = f"http://127.0.0.1:{server.server_port}"
    routes = {}
    master_tree = build_tree(routes, MASTER_FILES)
    merge_files = dict(MASTER_FILES, **{"config/clusters/oci/cluster.tf": "resource { changed }"})
    merge_tree = build_tree(routes, merge_files)
    receipt = {
        "schema": "oci-plan-receipt/v1", "repository": REPO, "pull_request": 7,
        "head_sha": HEAD, "base_sha": MASTER, "merge_sha": MERGE, "merge_tree": merge_tree,
        "workflow_sha": MASTER, "run_id": RUN, "run_attempt": ATTEMPT,
        "artifact": f"oci-plan-{RUN}-{ATTEMPT}", "digest": f"sha256:{DIGEST}",
    }
    owners = {"type": "file", "encoding": "base64", "content": base64.b64encode(OWNERS.encode()).decode()}
    branches = {"total_count": 1, "branch_policies": [{"id": 1, "name": "master", "type": "branch"}]}
    routes.update({
        f"{R}/git/ref/heads/master": {"object": {"sha": MASTER}},
        f"{R}/pulls/7": {
            "number": 7, "state": "open", "mergeable": True, "user": {"login": "author1"},
            "merge_commit_sha": MERGE,
            "base": {"ref": "master", "sha": MASTER, "repo": {"full_name": REPO}},
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
        },
        f"{R}/git/commits/{MERGE}": {"parents": [{"sha": MASTER}, {"sha": HEAD}], "tree": {"sha": merge_tree}},
        f"{R}/git/commits/{MASTER}": {"parents": [{"sha": OLD}], "tree": {"sha": master_tree}},
        f"{R}/contents/OWNERS?ref={MASTER}": owners,
        f"{R}/pulls/7/reviews": [approve()],
        f"{R}/environments/oci-terraform-plan": environment(),
        f"{R}/environments/oci-terraform-apply": environment(),
        f"{R}/environments/oci-terraform-plan/deployment-branch-policies": branches,
        f"{R}/environments/oci-terraform-apply/deployment-branch-policies": copy.deepcopy(branches),
        f"{R}/actions/runs/{RUN}": {
            "id": RUN, "path": oci_plan.WORKFLOW_PATH, "event": "workflow_dispatch",
            "head_branch": "master", "head_sha": MASTER, "status": "completed",
            "conclusion": "success", "run_attempt": ATTEMPT, "repository": {"full_name": REPO},
            "display_title": f"OCI plan PR #7 at {HEAD}"},
        f"{R}/compare/{MASTER}...{MASTER}": {"status": "identical"},
        f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}": {
            "artifacts": [{"id": 11, "name": f"oci-plan-receipt-{ATTEMPT}", "expired": False}]},
        f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-{RUN}-{ATTEMPT}": {
            "artifacts": [{"id": 12, "name": f"oci-plan-{RUN}-{ATTEMPT}", "expired": False}]},
        f"{R}/actions/artifacts/11/zip": (302, b"", {"Location": f"{api}/blob/11"}),
        f"{R}/actions/artifacts/12/zip": (302, b"", {"Location": f"{api}/blob/12"}),
        "/blob/11": zipped("receipt.json", json.dumps(receipt)),
        "/blob/12": zipped("plan.age", ENCRYPTED),
        f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch": {
            "workflow_runs": [{"id": RUN, "display_title": f"OCI plan PR #7 at {HEAD}"},
                              {"id": RUN - 900, "display_title": "OCI plan PR #7 at " + OLD}]},
        f"{R}/issues/7/comments": [],
        f"{R}/commits/{MASTER}": {"author": {"login": "author1"}, "committer": {"login": "web-flow"}},
        f"{R}/commits/{MASTER}/pulls": [{"user": {"login": "author1"}}],
        f"{R}/actions/runs/{RUN}/approvals": [
            {"state": "approved", "user": {"login": "maintainer2"},
             "environments": [{"name": "oci-terraform-apply"}]}],
        f"{R}/commits/{HEAD}/check-runs?check_name=oci-plan-admission&filter=latest": {
            "total_count": 1, "check_runs": [
                {"id": 501, "name": "oci-plan-admission", "status": "completed", "conclusion": "success",
                 "completed_at": "2026-11-30T12:05:00Z", "app": {"slug": "github-actions"}}]},
        f"{R}/check-runs/501/annotations": [{"title": "oci-plan-admission", "message": "scope=platform"}],
        f"{R}/pulls?base=master&state=open": [],
    })
    return routes


class FakeServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.no_sleep = unittest.mock.patch.object(oci_plan.time, "sleep", lambda _: None)
        cls.no_sleep.start()

    @classmethod
    def tearDownClass(cls):
        cls.no_sleep.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeGitHub.routes = base_routes(self.server)
        FakeGitHub.requests = []
        self.tmp = tempfile.TemporaryDirectory()
        self.output = os.path.join(self.tmp.name, "output")
        self.env = {"GH_TOKEN": "fake-token",
                    "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}",
                    "GITHUB_OUTPUT": self.output,
                    "GITHUB_STEP_SUMMARY": os.path.join(self.tmp.name, "summary")}

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv):
        stderr = io.StringIO()
        with unittest.mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(stderr):
            code = oci_plan.main(list(argv))
        self.last_output = stdout.getvalue() + stderr.getvalue()
        return code

    def set_merge(self, changes):
        """Make the PR merge tree master plus {path: text, or None to delete}."""
        files = dict(MASTER_FILES)
        for path, value in changes.items():
            if value is None:
                files.pop(path, None)
            else:
                files[path] = value
        tree = build_tree(FakeGitHub.routes, files)
        FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["tree"]["sha"] = tree
        return tree

    def set_reviews(self, *reviews):
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = list(reviews)

    def reruns(self):
        return [r[1] for r in FakeGitHub.requests if r[0] == "POST" and r[1].endswith("/rerun")]


class ClassificationTest(FakeServerTest):
    def classes(self, changes):
        tree = self.set_merge(changes)
        gh = oci_plan.GitHub("fake-token", self.env["GITHUB_API_URL"])
        checks = oci_plan.Checks(gh, REPO)
        master_tree = FakeGitHub.routes[f"{R}/git/commits/{MASTER}"]["tree"]["sha"]
        return oci_plan.classify_merge(checks, master_tree, tree)

    def test_classify_paths(self):
        cases = {
            "config/clusters/oci/cluster.tf": "platform",
            "config/clusters/oci/.terraform.lock.hcl": "platform",
            "config/clusters/oci/.terraform-version": "platform",
            "config/clusters/oci/bootstrap/iam.tf": "bootstrap",
            "config/clusters/oci/README.md": None,
            ".github/workflows/terraform-oci.yml": "privileged",
            ".github/workflows/terraform-oci-validate.yml": "privileged",
            ".github/workflows/oci-plan-admission-reconcile.yml": "privileged",
            ".github/workflows/ci.yml": "privileged",
            ".github/workflows/ci-oci.yml": "privileged",
            ".github/workflows/workflow-policy.yml": "privileged",
            ".github/workflows/argocd.yml": None,
            "tools/ci/oci-session.sh": "privileged",
            "tools/ci/oci_plan.py": "privileged",
            "tools/ci/validate-terraform-oci.sh": "privileged",
            "tools/ci/workflow-policy/check.py": "privileged",
            "tools/ci/tests/test_oci_plan.py": None,
            "config/prow/oci/config.yaml": "prow-config",
            "config/prow/oci/plugins.yaml": "privileged",
            "config/jobs/oci/branchprotector/branchprotector.yaml": "privileged",
            "OWNERS": "privileged",
            "config/prow/OWNERS": "privileged",
            "config/clusters/oci/bootstrap/OWNERS": "bootstrap",
            "config/jobs/build-drivers/OWNERS": None,
            "config/clusters/aws/main.tf": None,
        }
        for path, expected in cases.items():
            self.assertEqual(oci_plan.classify(path), expected, path)

    def test_tree_diff_classes(self):
        self.assertEqual(self.classes({"README.md": "new"}), set())
        self.assertEqual(self.classes({"config/clusters/oci/cluster.tf": "x"}), {"platform"})
        self.assertEqual(self.classes({"config/clusters/oci/new.tf.json": "{}"}), {"platform"})
        self.assertEqual(self.classes({"config/clusters/oci/bootstrap/iam.tf": "x"}), {"bootstrap"})
        self.assertEqual(self.classes({"tools/ci/oci-session.sh": "x"}), {"privileged"})
        self.assertEqual(self.classes({"config/clusters/oci/README.md": "more docs"}), set())

    def test_rename_out_of_platform(self):
        self.assertEqual(self.classes({"config/clusters/oci/cluster.tf": None,
                                       "config/attic/cluster.tf": "resource {}"}), {"platform"})

    def test_symlink_and_type_changes(self):
        link = ("120000", "blob", blob_sha("../aws/main.tf"))
        self.assertEqual(self.classes({"config/clusters/oci/link.tf": link}), {"platform"})
        self.assertEqual(self.classes({"tools/ci/oci-session.sh": None,
                                       "tools/ci/oci-session.sh/inner": "x"}), {"privileged"})

    def test_irrelevant_directories_are_not_descended(self):
        before = len(FakeGitHub.requests)
        self.assertEqual(self.classes({"config/jobs/build-drivers/jobs.yaml": "changed"}), set())
        fetched = [r[1] for r in FakeGitHub.requests[before:] if "/git/trees/" in r[1]]
        self.assertEqual(len(fetched), 6, "root, config and config/jobs on both sides only")

    def test_truncated_tree_fails_closed(self):
        tree = self.set_merge({"config/clusters/oci/cluster.tf": "x"})
        FakeGitHub.routes[f"{R}/git/trees/{tree}"]["truncated"] = True
        self.assertEqual(self.run_cli("admission", "--repo", REPO, "--pr", "7", "--head", HEAD), 2)

    def test_prow_config_sections(self):
        path = "config/prow/oci/config.yaml"
        self.assertEqual(self.classes({path: PROW.replace("clonerefs:v1", "clonerefs:v2")}), set())
        self.assertEqual(self.classes({path: PROW.replace("- dco", "- dco\n          - other")}), {"privileged"})
        self.assertEqual(self.classes({path: PROW.replace("from-branch-protection: true",
                                                          "from-branch-protection: false")}), {"privileged"})
        self.assertEqual(self.classes({path: PROW + "x: &a 1\n"}), {"privileged"})
        self.assertEqual(self.classes({path: PROW + '"tide":\n  x: 1\n'}), {"privileged"})
        self.assertEqual(self.classes({path: PROW + "tide:\n  x: 1\n"}), {"privileged"})
        self.assertEqual(self.classes({path: None}), {"privileged"})

    def test_actual_prow_config_supports_section_comparison(self):
        with open(os.path.join(CI, "..", "..", "config", "prow", "oci", "config.yaml")) as handle:
            text = handle.read()
        sections = oci_plan.top_level_sections(text)
        self.assertIsNotNone(sections, "routine Prow bumps would otherwise need an independent review")
        self.assertTrue({"branch-protection", "tide"} <= set(sections))

    def test_owners_parser_refuses_unsupported_files(self):
        self.assertEqual(oci_plan.parse_owners(OWNERS), {"maintainer1", "maintainer2", "author1"})
        for text in ("filters:\n  '.*':\n    approvers: [x]\n", "options:\n  no_parent_owners: true\n",
                     "approvers: [a, b]\n", "reviewers:\n  - a\n"):
            with self.assertRaises(oci_plan.Incomplete):
                oci_plan.parse_owners(text)


class AdmissionTest(FakeServerTest):
    def admission(self, pr="7", head=HEAD, repo=REPO):
        return self.run_cli("admission", "--repo", repo, "--pr", pr, "--head", head)

    def test_other_repository_is_not_applicable(self):
        self.assertEqual(self.admission(repo="falcosecurity/falco"), 0)
        self.assertIn("scope=not-applicable", self.last_output)
        self.assertEqual(FakeGitHub.requests, [])

    def test_unrelated_change_passes(self):
        self.set_merge({"README.md": "new"})
        self.set_reviews()
        self.assertEqual(self.admission(), 0, self.last_output)
        self.assertIn("scope=none", self.last_output)

    def test_non_master_base_passes_explicitly(self):
        FakeGitHub.routes[f"{R}/pulls/7"]["base"]["ref"] = "release/x"
        self.assertEqual(self.admission(), 0)

    def test_head_moved(self):
        self.assertEqual(self.admission(head=OLD), 1)

    def test_conflicting_pr_is_held(self):
        FakeGitHub.routes[f"{R}/pulls/7"].update(mergeable=False, merge_commit_sha=None)
        self.assertEqual(self.admission(), 1)

    def test_bootstrap_is_held(self):
        self.set_merge({"config/clusters/oci/bootstrap/iam.tf": "x"})
        self.assertEqual(self.admission(), 1)
        self.assertIn("Bootstrap", self.last_output)

    def test_privileged_change_needs_independent_current_approval(self):
        self.set_merge({"tools/ci/oci-session.sh": "x"})
        plain = approve(body="")
        cases = [
            ((), 1, "no approval"),
            ((dict(plain, user={"login": "author1", "type": "User"}),), 1, "author approval"),
            ((dict(plain, commit_id=OLD),), 1, "prior head"),
            ((dict(plain, user={"login": "outsider", "type": "User"}),), 1, "not an OWNERS approver"),
            ((dict(plain, user={"login": "maintainer1", "type": "Bot"}),), 1, "bot"),
            ((dict(plain, state="DISMISSED"),), 1, "dismissed"),
            ((plain, dict(plain, id=2, state="CHANGES_REQUESTED")), 1, "later changes requested"),
            ((plain, dict(plain, id=2, state="COMMENTED")), 0, "comment keeps the approval"),
        ]
        for reviews, expected, name in cases:
            with self.subTest(name):
                self.set_reviews(*reviews)
                self.assertEqual(self.admission(), expected, self.last_output)

    def test_platform_change_admitted_with_current_approved_plan(self):
        self.assertEqual(self.admission(), 0, self.last_output)
        self.assertIn("scope=platform", self.last_output)
        blob_requests = [r for r in FakeGitHub.requests if r[1].startswith("/blob/")]
        self.assertTrue(blob_requests)
        self.assertTrue(all(auth is None for _, _, auth in blob_requests))

    def test_platform_change_without_plan_line_is_held(self):
        self.set_reviews(approve(body="LGTM"))
        self.assertEqual(self.admission(), 1)

    def test_plan_line_with_crlf(self):
        self.set_reviews(approve(body="Plan reviewed.\r\n" + APPROVAL + "\r\n"))
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_plan_approval_by_author_is_ignored(self):
        self.set_reviews(approve(login="author1"))
        self.assertEqual(self.admission(), 1)

    def test_wrong_digest(self):
        self.set_reviews(approve(body=APPROVAL.replace(DIGEST, "0" * 64)))
        self.assertEqual(self.admission(), 1)

    def test_tampered_plan_artifact(self):
        FakeGitHub.routes["/blob/12"] = zipped("plan.age", b"other bytes")
        self.assertEqual(self.admission(), 1)

    def test_run_must_be_current_successful_dispatch(self):
        run = FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]
        for key, value in (("conclusion", "failure"), ("run_attempt", 2), ("event", "push"),
                           ("path", ".github/workflows/other.yml"), ("head_branch", "topic"),
                           ("display_title", f"OCI plan PR #8 at {HEAD}"), ("status", "in_progress")):
            with self.subTest(key=key):
                FakeGitHub.routes[f"{R}/actions/runs/{RUN}"] = dict(run, **{key: value})
                self.assertEqual(self.admission(), 1)

    def test_unknown_run_is_refused_not_error(self):
        del FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]
        self.assertEqual(self.admission(), 1)

    def test_master_moved_invalidates_plan(self):
        routes = FakeGitHub.routes
        routes[f"{R}/git/ref/heads/master"] = {"object": {"sha": NEW_MASTER}}
        routes[f"{R}/git/commits/{NEW_MASTER}"] = routes[f"{R}/git/commits/{MASTER}"]
        routes[f"{R}/contents/OWNERS?ref={NEW_MASTER}"] = routes[f"{R}/contents/OWNERS?ref={MASTER}"]
        routes[f"{R}/compare/{MASTER}...{NEW_MASTER}"] = {"status": "ahead"}
        routes[f"{R}/git/commits/{MERGE}"]["parents"][0]["sha"] = NEW_MASTER
        self.assertEqual(self.admission(), 1)
        self.assertIn("base_sha", self.last_output)

    def test_stale_merge_commit(self):
        FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["parents"] = [{"sha": OLD}, {"sha": HEAD}]
        self.assertEqual(self.admission(), 1)

    def test_superseded_by_newer_plan_run(self):
        runs = FakeGitHub.routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]
        runs["workflow_runs"].insert(0, {"id": RUN + 5, "display_title": f"OCI plan PR #7 at {HEAD}"})
        self.assertEqual(self.admission(), 1)
        self.assertIn("superseded", self.last_output)

    def test_expired_or_duplicate_artifacts(self):
        key = f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}"
        original = FakeGitHub.routes[key]["artifacts"][0]
        FakeGitHub.routes[key] = {"artifacts": [dict(original, expired=True)]}
        self.assertEqual(self.admission(), 1)
        FakeGitHub.routes[key] = {"artifacts": [original, dict(original, id=13)]}
        self.assertEqual(self.admission(), 1)

    def test_receipt_tuple_mismatch(self):
        receipt = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        for key, value in (("head_sha", OLD), ("merge_tree", OLD), ("pull_request", 8),
                           ("run_id", RUN + 1), ("digest", "sha256:" + "0" * 64)):
            with self.subTest(key=key):
                FakeGitHub.routes["/blob/11"] = zipped("receipt.json", json.dumps(dict(receipt, **{key: value})))
                self.assertEqual(self.admission(), 1)

    def test_evidence_changing_during_evaluation_is_refused(self):
        reviews = [approve()]
        calls = []

        def changing(_):
            calls.append(1)
            return [] if len(calls) > 1 else reviews
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = changing
        self.assertEqual(self.admission(), 1)
        self.assertIn("changed during evaluation", self.last_output)

    def test_new_plan_run_during_evaluation_is_refused(self):
        key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        original = FakeGitHub.routes[key]
        calls = []

        def growing(_):
            calls.append(1)
            if len(calls) == 1:
                return original
            return {"workflow_runs": [{"id": RUN + 9, "display_title": f"OCI plan PR #7 at {HEAD}"}]
                    + original["workflow_runs"]}
        FakeGitHub.routes[key] = growing
        self.assertEqual(self.admission(), 1)

    def test_paginated_reviews(self):
        api = f"http://127.0.0.1:{self.server.server_port}"
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = (200, [approve(body="", review_id=9)],
                                                     {"Link": f'<{api}{R}/pulls/7/reviews?page=2>; rel="next"'})
        FakeGitHub.routes[f"{R}/pulls/7/reviews?page=2"] = [approve(review_id=10)]
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_pagination_cannot_leave_the_api(self):
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = (200, [approve()],
                                                     {"Link": '<https://example.com/x>; rel="next"'})
        self.assertEqual(self.admission(), 2)

    def test_server_error_fails_closed(self):
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = (500, b"{}", {})
        self.assertEqual(self.admission(), 2)

    def test_malformed_data_fails_closed(self):
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = [approve(), "junk"]
        self.assertEqual(self.admission(), 2)

    def test_merge_queue_events_are_refused(self):
        self.assertEqual(self.run_cli("admission", "--repo", REPO, "--pr", "7", "--head", HEAD,
                                      "--event", "merge_group"), 1)


class RefreshTest(FakeServerTest):
    def check_runs(self, *runs):
        FakeGitHub.routes[f"{R}/commits/{HEAD}/check-runs?check_name=oci-plan-admission&filter=latest"] = {
            "total_count": len(runs), "check_runs": list(runs)}

    def run_obj(self, conclusion, completed="2026-11-30T12:05:00Z", run_id=501, slug="github-actions"):
        return {"id": run_id, "name": "oci-plan-admission", "status": "completed", "conclusion": conclusion,
                "completed_at": completed, "app": {"slug": slug}}

    def refresh(self):
        return self.run_cli("refresh", "--repo", REPO, "--pr", "7")

    def test_withdrawn_approval_reruns_a_green_result(self):
        self.set_reviews(approve(), approve(state="CHANGES_REQUESTED", review_id=2))
        self.assertEqual(self.refresh(), 0, self.last_output)
        self.assertEqual(self.reruns(), [f"{R}/actions/jobs/501/rerun"])

    def test_dismissed_approval_reruns_a_green_result(self):
        self.set_reviews(approve(state="DISMISSED"))
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.reruns(), [f"{R}/actions/jobs/501/rerun"])

    def test_superseding_plan_reruns_a_green_result(self):
        runs = FakeGitHub.routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]
        runs["workflow_runs"].insert(0, {"id": RUN + 1, "display_title": f"OCI plan PR #7 at {HEAD}"})
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.reruns(), [f"{R}/actions/jobs/501/rerun"])

    def test_rerun_of_the_producer_reruns_a_green_result(self):
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]["run_attempt"] = 2
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(len(self.reruns()), 1)

    def test_current_green_result_is_left_alone(self):
        self.assertEqual(self.refresh(), 0, self.last_output)
        self.assertEqual(self.reruns(), [])

    def test_failed_result_reruns_only_after_new_approval(self):
        self.check_runs(self.run_obj("failure", completed="2026-11-30T11:00:00Z"))
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(len(self.reruns()), 1, "approval at 12:00 is newer than the failure")
        FakeGitHub.requests = []
        self.check_runs(self.run_obj("failure", completed="2026-11-30T13:00:00Z"))
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.reruns(), [], "no loop when the evidence predates the result")

    def test_other_apps_and_running_results_are_ignored(self):
        self.set_reviews()
        self.check_runs(self.run_obj("success", slug="some-app"),
                        dict(self.run_obj("success", run_id=502), status="in_progress"))
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.reruns(), [])

    def test_incomplete_check_list_fails_closed(self):
        key = f"{R}/commits/{HEAD}/check-runs?check_name=oci-plan-admission&filter=latest"
        FakeGitHub.routes[key]["total_count"] = 2
        self.assertEqual(self.refresh(), 2)

    def test_reconcile_skips_unrelated_results(self):
        FakeGitHub.routes[f"{R}/pulls?base=master&state=open"] = [FakeGitHub.routes[f"{R}/pulls/7"]]
        FakeGitHub.routes[f"{R}/check-runs/501/annotations"] = [
            {"title": "oci-plan-admission", "message": "scope=none"}]
        self.set_reviews()
        self.assertEqual(self.run_cli("reconcile", "--repo", REPO), 0, self.last_output)
        self.assertEqual(self.reruns(), [])
        self.assertFalse([r for r in FakeGitHub.requests if "/git/trees/" in r[1]], "no evaluation")

    def test_reconcile_reruns_stale_relevant_results(self):
        FakeGitHub.routes[f"{R}/pulls?base=master&state=open"] = [FakeGitHub.routes[f"{R}/pulls/7"]]
        self.set_reviews(approve(state="DISMISSED"))
        self.assertEqual(self.run_cli("reconcile", "--repo", REPO), 0, self.last_output)
        self.assertEqual(self.reruns(), [f"{R}/actions/jobs/501/rerun"])


class DispatchTest(FakeServerTest):
    def dispatch(self, *extra, actor="maintainer2", head=HEAD, trusted=MASTER):
        return self.run_cli("dispatch-check", "--repo", REPO, "--pr", "7", "--head", head,
                            "--trusted-sha", trusted, "--actor", actor, *extra)

    def merge_tree(self):
        return FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["tree"]["sha"]

    def test_dispatch_check_outputs_tuple(self):
        self.assertEqual(self.dispatch(), 0, self.last_output)
        with open(self.output) as handle:
            outputs = dict(line.strip().split("=", 1) for line in handle)
        self.assertEqual(outputs, {"pr": "7", "head_sha": HEAD, "base_sha": MASTER,
                                   "merge_sha": MERGE, "merge_tree": self.merge_tree()})

    def test_dispatch_recheck(self):
        self.assertEqual(self.dispatch("--base", MASTER, "--merge", MERGE, "--tree", self.merge_tree()), 0)
        self.assertFalse(os.path.exists(self.output))
        self.assertEqual(self.dispatch("--base", MASTER, "--merge", MERGE, "--tree", OLD), 1)

    def test_dispatch_refusals(self):
        pr = FakeGitHub.routes[f"{R}/pulls/7"]
        cases = {
            "fork": dict(pr, head={"sha": HEAD, "repo": {"full_name": "someone/test-infra"}}),
            "retargeted": dict(pr, base=dict(pr["base"], ref="release")),
            "closed": dict(pr, state="closed"),
            "unmergeable": dict(pr, mergeable=False),
            "stale base": dict(pr, base=dict(pr["base"], sha=OLD)),
        }
        for name, value in cases.items():
            with self.subTest(name):
                FakeGitHub.routes[f"{R}/pulls/7"] = value
                self.assertEqual(self.dispatch(), 1)
        FakeGitHub.routes[f"{R}/pulls/7"] = pr
        self.assertEqual(self.dispatch(actor="outsider"), 1, "dispatcher not an approver")
        self.assertEqual(self.dispatch(head=OLD), 1, "head changed")
        self.assertEqual(self.dispatch(trusted=OLD), 1, "master moved")
        self.assertEqual(self.dispatch(head="b" * 39), 1, "invalid input")
        self.assertEqual(self.run_cli("dispatch-check", "--repo", "falcosecurity/falco", "--pr", "7",
                                      "--head", HEAD, "--trusted-sha", MASTER, "--actor", "x"), 1)
        self.set_reviews(approve(login="author1", body=""))
        self.assertEqual(self.dispatch(), 1, "self-approval only")

    def test_environment_protection_is_required(self):
        env = FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"]
        rules = env["protection_rules"]
        team = rules[1]["reviewers"][0]
        branches_key = f"{R}/environments/oci-terraform-plan/deployment-branch-policies"
        branches = FakeGitHub.routes[branches_key]
        env_variants = {
            "bypass": dict(env, can_admins_bypass=True),
            "self review": dict(env, protection_rules=[rules[0], dict(rules[1], prevent_self_review=False)]),
            "no reviewers": dict(env, protection_rules=[rules[0]]),
            "other team": dict(env, protection_rules=[rules[0], dict(rules[1], reviewers=[
                {"type": "Team", "reviewer": {"id": 1}}])]),
            "extra reviewer": dict(env, protection_rules=[rules[0], dict(rules[1], reviewers=[
                team, {"type": "User", "reviewer": {"id": 99}}])]),
            "custom rule": dict(env, protection_rules=rules + [{"type": "custom", "app": {"slug": "x"}}]),
            "all branches": dict(env, deployment_branch_policy=None),
            "protected branches": dict(env, deployment_branch_policy={"protected_branches": True,
                                                                     "custom_branch_policies": False}),
        }
        branch_variants = {
            "extra branch": {"total_count": 2, "branch_policies": branches["branch_policies"] + [
                {"name": "release/*", "type": "branch"}]},
            "tag": {"total_count": 1, "branch_policies": [{"name": "master", "type": "tag"}]},
            "other branch": {"total_count": 1, "branch_policies": [{"name": "main", "type": "branch"}]},
        }
        for name, value in env_variants.items():
            with self.subTest(name):
                FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"] = value
                self.assertEqual(self.dispatch(), 1)
                self.assertEqual(self.run_cli("env-check", "--repo", REPO), 1)
        FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"] = env
        for name, value in branch_variants.items():
            with self.subTest(name):
                FakeGitHub.routes[branches_key] = value
                self.assertEqual(self.run_cli("env-check", "--repo", REPO), 1)
        FakeGitHub.routes[branches_key] = dict(branches, total_count=5)
        self.assertEqual(self.run_cli("env-check", "--repo", REPO), 2, "incomplete read")
        FakeGitHub.routes[branches_key] = branches
        self.assertEqual(self.run_cli("env-check", "--repo", REPO), 0, self.last_output)

    def test_deploy_check(self):
        self.assertEqual(self.run_cli("deploy-check", "--repo", REPO, "--trusted-sha", MASTER), 0)
        self.assertEqual(self.run_cli("deploy-check", "--repo", REPO, "--trusted-sha", OLD), 1)
        self.assertIn("superseded", self.last_output)


class ReceiptTest(FakeServerTest):
    def receipt(self, merge=MERGE, attempt="1"):
        out = os.path.join(self.tmp.name, "receipt.json")
        tree = FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["tree"]["sha"]
        code = self.run_cli("receipt", "--repo", REPO, "--pr", "7", "--head", HEAD, "--base", MASTER,
                            "--merge", merge, "--tree", tree, "--run-id", str(RUN), "--attempt", attempt,
                            "--workflow-sha", MASTER, "--actor", "maintainer2", "--out", out)
        return code, out

    def test_receipt_with_an_eleven_digit_run_id(self):
        code, out = self.receipt()
        self.assertEqual(code, 0, self.last_output)
        with open(out) as handle:
            receipt = json.load(handle)
        self.assertEqual((receipt["run_id"], receipt["digest"]), (RUN, f"sha256:{DIGEST}"))
        self.assertEqual(receipt["artifact"], f"oci-plan-{RUN}-1")
        expected = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        self.assertEqual(receipt, expected, "the admission gate accepts what the receipt job issues")
        with open(self.env["GITHUB_STEP_SUMMARY"]) as handle:
            self.assertIn(APPROVAL, handle.read())

    def test_receipt_refuses_moved_tuple(self):
        code, out = self.receipt(merge=OLD)
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(out))

    def test_receipt_rechecks_the_review(self):
        self.set_reviews(approve(state="DISMISSED"))
        code, out = self.receipt()
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(out))

    def test_comment_updates_only_its_own_comment(self):
        receipt = os.path.join(self.tmp.name, "receipt.json")
        with open(receipt, "w") as handle:
            json.dump({"run_id": RUN, "run_attempt": 1, "digest": f"sha256:{DIGEST}",
                       "head_sha": HEAD, "base_sha": MASTER, "merge_sha": MERGE}, handle)
        forged = {"id": 5, "user": {"login": "someone", "id": 1}, "body": oci_plan.COMMENT_MARKER}
        FakeGitHub.routes[f"{R}/issues/7/comments"] = [forged]
        self.assertEqual(self.run_cli("comment", "--repo", REPO, "--pr", "7", "--receipt", receipt), 0)
        self.assertEqual(FakeGitHub.requests[-1][:2], ("POST", f"{R}/issues/7/comments"))
        self.assertIn(APPROVAL, FakeGitHub.requests[-1][2]["body"])
        own = {"id": 6, "user": {"login": "github-actions[bot]", "id": 41898282},
               "body": oci_plan.COMMENT_MARKER + "\nold"}
        FakeGitHub.routes[f"{R}/issues/7/comments"] = [forged, own]
        self.assertEqual(self.run_cli("comment", "--repo", REPO, "--pr", "7", "--receipt", receipt), 0)
        self.assertEqual(FakeGitHub.requests[-1][:2], ("PATCH", f"{R}/issues/comments/6"))


class ApplyApprovalTest(FakeServerTest):
    def apply_approval(self, actor="poiana", attempt="1"):
        return self.run_cli("apply-approval", "--repo", REPO, "--run-id", str(RUN), "--attempt", attempt,
                            "--sha", MASTER, "--actor", actor)

    def setUp(self):
        super().setUp()
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}"].update(event="push", display_title=f"OCI deploy {MASTER}")

    def test_apply_approval_with_an_eleven_digit_run_id(self):
        self.assertEqual(self.apply_approval(), 0, self.last_output)

    def test_apply_approval_refusals(self):
        approvals = f"{R}/actions/runs/{RUN}/approvals"
        approved = FakeGitHub.routes[approvals][0]
        for login in ("author1", "outsider", "poiana"):
            with self.subTest(login):
                FakeGitHub.routes[approvals] = [dict(approved, user={"login": login})]
                self.assertEqual(self.apply_approval(actor="poiana" if login != "poiana" else "maintainer1"), 1)
        FakeGitHub.routes[approvals] = [approved, dict(approved, state="rejected")]
        self.assertEqual(self.apply_approval(), 1, "a rejection")
        FakeGitHub.routes[approvals] = [dict(approved, environments=[{"name": "oci-terraform-plan"}])]
        self.assertEqual(self.apply_approval(), 1, "plan approval only")
        FakeGitHub.routes[approvals] = [approved]
        self.assertEqual(self.apply_approval(actor="maintainer2"), 1, "approver triggered the run")

    def test_only_the_first_attempt_may_apply(self):
        self.assertEqual(self.apply_approval(attempt="2"), 1)
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]["run_attempt"] = 2
        self.assertEqual(self.apply_approval(), 1, "an earlier attempt's approval is refused")


if __name__ == "__main__":
    unittest.main()
