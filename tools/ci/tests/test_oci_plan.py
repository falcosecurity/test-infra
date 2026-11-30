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
SUMMARY = oci_plan.summary_bytes({"schema": "oci-plan-summary/v1",
                                  "counts": {"create": 0, "update": 1, "delete": 0, "replace": 0},
                                  "resources": [{"address": "oci_core_vcn.this", "action": "update", "instances": 1}]})
DIGEST = hashlib.sha256(SUMMARY).hexdigest()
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
    raw = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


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
                routes[f"{R}/git/blobs/{sha}"] = {"sha": sha, "encoding": "base64",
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
    created = []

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
        if "created" in query:
            self.created.append(query.pop("created"))
        key = parsed.path + ("?" + urllib.parse.urlencode(sorted(query.items())) if query else "")
        route = self.routes.get(key, self.routes.get(parsed.path))
        if route is None:
            return self._reply(404, b'{"message": "Not Found"}')
        if callable(route):
            route = route(self)
        status, body, headers = route if isinstance(route, tuple) else (200, route, {})
        if isinstance(body, dict):
            for listing in ("workflow_runs", "artifacts"):
                if isinstance(body.get(listing), list) and "total_count" not in body:
                    body = dict(body, total_count=len(body[listing]))
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return self._reply(status, body, headers)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.requests.append((self.command, self.path, json.loads(self.rfile.read(length) or b"{}")))
        self._reply(201, b"{}")

    do_PATCH = do_POST


def approve(login="maintainer1", body="LGTM", commit=HEAD, state="APPROVED", review_id=1,
            submitted="2026-11-30T12:00:00Z"):
    return {"id": review_id, "user": user(login), "state": state,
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


def user(login, kind="User"):
    return {"login": login, "id": abs(hash(login)) % 10**8, "type": kind}


def admission_approval(login="maintainer1", state="approved", environment="oci-plan-admission"):
    return {"state": state, "user": user(login), "environments": [{"id": 1, "name": environment}],
            "comment": ""}


def base_routes(server):
    api = f"http://127.0.0.1:{server.server_port}"
    routes = {}
    master_tree = build_tree(routes, MASTER_FILES)
    merge_files = dict(MASTER_FILES, **{"config/clusters/oci/cluster.tf": "resource { changed }"})
    merge_tree = build_tree(routes, merge_files)
    receipt = {
        "schema": "oci-plan-receipt/v1", "repository": REPO, "pull_request": 7, "kind": "plan",
        "head_sha": HEAD, "base_sha": MASTER, "merge_sha": MERGE, "merge_tree": merge_tree,
        "workflow_sha": MASTER, "run_id": RUN, "run_attempt": ATTEMPT,
        "artifact": f"oci-plan-summary-{RUN}-{ATTEMPT}", "digest": f"sha256:{DIGEST}",
    }
    owners = {"type": "file", "encoding": "base64", "content": base64.b64encode(OWNERS.encode()).decode()}
    branches = {"total_count": 1, "branch_policies": [{"id": 1, "name": "master", "type": "branch"}]}
    routes.update({
        f"{R}/git/ref/heads/master": {"object": {"sha": MASTER}},
        f"{R}/pulls/7": {
            "number": 7, "state": "open", "mergeable": True, "user": user("author1"),
            "created_at": "2026-11-29T08:00:00Z",
            "merge_commit_sha": MERGE,
            "base": {"ref": "master", "sha": MASTER, "repo": {"full_name": REPO}},
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
        },
        f"{R}/git/commits/{MERGE}": {"sha": MERGE, "parents": [{"sha": MASTER}, {"sha": HEAD}],
                                     "tree": {"sha": merge_tree}},
        f"{R}/git/commits/{MASTER}": {"sha": MASTER, "parents": [{"sha": OLD}], "tree": {"sha": master_tree}},
        f"{R}/contents/OWNERS?ref={MASTER}": owners,
        f"{R}/pulls/7/reviews": [approve()],
        f"{R}/actions/runs/{RUN}": {
            "id": RUN, "path": oci_plan.WORKFLOW_PATH, "event": "workflow_dispatch",
            "head_branch": "master", "head_sha": MASTER, "status": "completed",
            "conclusion": "success", "run_attempt": ATTEMPT, "repository": {"full_name": REPO},
            "display_title": f"OCI plan PR #7 at {HEAD}", "run_number": 500,
            "triggering_actor": user("maintainer2")},
        f"{R}/compare/{MASTER}...{MASTER}": {"status": "identical"},
        f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}": {
            "artifacts": [{"id": 11, "name": f"oci-plan-receipt-{ATTEMPT}", "expired": False,
                           "workflow_run": {"id": RUN}}]},
        f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-summary-{RUN}-{ATTEMPT}": {
            "artifacts": [{"id": 12, "name": f"oci-plan-summary-{RUN}-{ATTEMPT}", "expired": False,
                           "workflow_run": {"id": RUN}}]},
        f"{R}/actions/artifacts/11/zip": (302, b"", {"Location": f"{api}/blob/11"}),
        f"{R}/actions/artifacts/12/zip": (302, b"", {"Location": f"{api}/blob/12"}),
        "/blob/11": zipped("receipt.json", json.dumps(receipt)),
        "/blob/12": zipped("summary.json", SUMMARY),
        f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch": {
            "workflow_runs": []},
        f"{R}/actions/runs/{RUN}/approvals": [admission_approval()],
        f"{R}/issues/7/comments": [],
        f"{R}/commits/{MASTER}": {"sha": MASTER, "author": user("author1"), "committer": user("web-flow")},
        f"{R}/commits/{MASTER}/pulls": [{"number": 7, "user": user("author1")}],
    })
    for name in ("oci-terraform-plan", "oci-terraform-apply", "oci-plan-admission"):
        routes[f"{R}/environments/{name}"] = dict(environment(), name=name)
        routes[f"{R}/environments/{name}/deployment-branch-policies"] = copy.deepcopy(branches)
    runs = routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]
    runs["workflow_runs"] = [routes[f"{R}/actions/runs/{RUN}"],
                             {"id": RUN - 900, "run_number": 400, "display_title": "OCI plan PR #7 at " + OLD,
                              "event": "workflow_dispatch", "head_branch": "master"}]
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
        FakeGitHub.created = []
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

    def run_route(self):
        return FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]

    def set_receipt(self, **changes):
        receipt = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        FakeGitHub.routes["/blob/11"] = zipped("receipt.json", json.dumps(dict(receipt, **changes)))

    def make_approve_run(self):
        """Turn RUN into an approve request (no plan artifact)."""
        self.run_route()["display_title"] = f"OCI approve PR #7 at {HEAD}"
        self.set_receipt(kind="approve", artifact=None, digest=None)

    def test_other_repository_is_not_applicable(self):
        self.assertEqual(self.admission(repo="falcosecurity/falco"), 0)
        self.assertEqual(FakeGitHub.requests, [])

    def test_unrelated_change_passes(self):
        self.set_merge({"README.md": "new"})
        self.assertEqual(self.admission(), 0, self.last_output)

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

    def test_platform_change_admitted_by_an_approved_plan_run(self):
        self.assertEqual(self.admission(), 0, self.last_output)
        self.assertIn(f"run {RUN}", self.last_output)
        blob_requests = [r for r in FakeGitHub.requests if r[1].startswith("/blob/")]
        self.assertTrue(blob_requests)
        self.assertTrue(all(auth is None for _, _, auth in blob_requests))

    def test_platform_change_needs_a_plan(self):
        self.make_approve_run()
        self.assertEqual(self.admission(), 1, "an approve request cannot admit a platform change")
        self.assertIn("Waiting for an admitted request", self.last_output)

    def test_privileged_change_admitted_by_an_approve_or_plan_run(self):
        self.set_merge({"tools/ci/oci-session.sh": "x"})
        self.assertEqual(self.admission(), 1, "the plan run's receipt has another merge tree")
        tree = FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["tree"]["sha"]
        self.make_approve_run()
        self.set_receipt(merge_tree=tree)
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_admission_approval_refusals(self):
        approvals = f"{R}/actions/runs/{RUN}/approvals"
        cases = {
            "no approval": [],
            "rejected": [admission_approval(state="rejected")],
            "approved then rejected": [admission_approval(), admission_approval("maintainer3", "rejected")],
            "author": [admission_approval("author1")],
            "dispatcher": [admission_approval("maintainer2")],
            "not an OWNERS approver": [admission_approval("outsider")],
            "other environment": [admission_approval(environment="oci-terraform-plan")],
        }
        for name, value in cases.items():
            with self.subTest(name):
                FakeGitHub.routes[approvals] = value
                self.assertEqual(self.admission(), 1, self.last_output)

    def test_review_changes_do_not_withdraw_immutable_evidence(self):
        # Withdrawal happens natively (changes requested, /hold) at the merge decision.
        self.set_reviews(approve(state="DISMISSED"))
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_run_must_be_a_successful_first_attempt_dispatch(self):
        run = dict(self.run_route())
        for key, value, code in (("conclusion", "failure", 1), ("conclusion", "cancelled", 1), ("run_attempt", 2, 1),
                                 ("run_attempt", "1", 1), ("path", ".github/workflows/other.yml", 1),
                                 ("status", "in_progress", 1), ("repository", {"full_name": "someone/test-infra"}, 1),
                                 ("event", "push", 2), ("head_branch", "topic", 2)):
            with self.subTest(key=key, value=value):
                runs = FakeGitHub.routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]
                runs["workflow_runs"][0] = dict(run, **{key: value})
                self.assertEqual(self.admission(), code)

    def test_other_titles_are_ignored(self):
        runs = FakeGitHub.routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]
        runs["workflow_runs"][0] = dict(runs["workflow_runs"][0], display_title=f"OCI plan PR #8 at {HEAD}")
        self.assertEqual(self.admission(), 1)

    def runs_list(self):
        return FakeGitHub.routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]

    def test_the_newest_plan_request_decides(self):
        newer = RUN + 5
        base = dict(self.run_route(), id=newer, run_number=501)
        cases = {
            "in progress": (dict(base, status="in_progress", conclusion=None), [admission_approval()]),
            "failed": (dict(base, conclusion="failure"), [admission_approval()]),
            "cancelled": (dict(base, conclusion="cancelled"), []),
            "rejected": (base, [admission_approval(state="rejected")]),
        }
        for name, (run, approvals) in cases.items():
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                self.runs_list()["workflow_runs"].insert(0, run)
                FakeGitHub.routes[f"{R}/actions/runs/{newer}/approvals"] = approvals
                self.assertEqual(self.admission(), 1, "an older approved plan does not admit")
                self.assertIn("newest request", self.last_output)

    def test_run_number_orders_requests_not_the_run_id(self):
        # The approved plan has the larger number but a smaller ID than an older rejected plan.
        older = dict(self.run_route(), id=RUN + 50, run_number=450)
        self.runs_list()["workflow_runs"].append(older)
        FakeGitHub.routes[f"{R}/actions/runs/{RUN + 50}/approvals"] = [admission_approval(state="rejected")]
        self.assertEqual(self.admission(), 0, self.last_output)
        self.assertIn(f"run {RUN}", self.last_output)
        self.run_route()["run_number"] = 449
        self.assertEqual(self.admission(), 1, "now the rejected plan is the newest")

    def test_an_eligible_plan_behind_many_ineligible_requests(self):
        approves = [dict(self.run_route(), id=RUN + 100 + i, run_number=600 + i,
                         display_title=f"OCI approve PR #7 at {HEAD}") for i in range(25)]
        self.runs_list()["workflow_runs"][:0] = approves
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_incomplete_or_ambiguous_order_holds(self):
        for name, value in (("missing", None), ("zero", 0), ("text", "501"), ("duplicate", 500)):
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                newer = dict(self.run_route(), id=RUN + 5, run_number=value)
                if value is None:
                    newer.pop("run_number")
                self.runs_list()["workflow_runs"].insert(0, newer)
                self.assertEqual(self.admission(), 2, self.last_output)
                self.assertRegex(self.last_output, "run.number")

    def test_a_newer_approve_request_does_not_supersede_a_platform_plan(self):
        self.runs_list()["workflow_runs"].insert(0, dict(self.run_route(), id=RUN + 5, run_number=505,
                                                         display_title=f"OCI approve PR #7 at {HEAD}"))
        self.assertEqual(self.admission(), 0, self.last_output)
        self.assertIn(f"run {RUN}", self.last_output)

    def test_runs_for_other_heads_do_not_supersede(self):
        self.runs_list()["workflow_runs"].insert(0, dict(self.run_route(), id=RUN + 5, run_number=505,
                                                         display_title=f"OCI plan PR #7 at {OLD}"))
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_a_newer_request_during_evaluation_is_refused(self):
        key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        original = FakeGitHub.routes[key]
        calls = []

        def growing(_):
            calls.append(1)
            if len(calls) == 1:
                return original
            newer = dict(original["workflow_runs"][0], id=RUN + 9, run_number=509, status="queued", conclusion=None)
            return {"workflow_runs": [newer] + original["workflow_runs"]}
        FakeGitHub.routes[key] = growing
        self.assertEqual(self.admission(), 1)
        self.assertIn("newer request", self.last_output)

    def test_bot_author_with_human_approvers(self):
        FakeGitHub.routes[f"{R}/pulls/7"]["user"] = {"login": "dependabot[bot]", "type": "Bot"}
        self.assertEqual(self.admission(), 0, self.last_output)
        for fake in ({"login": "dependabot[bot]", "type": "User"}, {"login": "dependabot", "type": "Bot"},
                     {"login": "Evil[bot]x", "type": "Bot"}):
            with self.subTest(fake=fake):
                FakeGitHub.routes[f"{R}/pulls/7"]["user"] = fake
                self.assertEqual(self.admission(), 2)
        FakeGitHub.routes[f"{R}/pulls/7"]["user"] = {"login": "author1", "type": "User"}
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}/approvals"] = [
            {"state": "approved", "user": {"login": "dependabot[bot]", "type": "Bot"},
             "environments": [{"name": "oci-plan-admission"}]}]
        self.assertEqual(self.admission(), 2, "a bot can never approve")

    def test_incomplete_records_hold(self):
        runs_key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        receipt_key = f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}"
        newer = lambda **kw: dict({"id": RUN + 5, "run_number": 501, "event": "workflow_dispatch",
                                   "head_branch": "master", "display_title": "OCI deploy x"}, **kw)
        cases = {
            "approver without type": lambda r: r.__setitem__(f"{R}/actions/runs/{RUN}/approvals", [
                {"state": "approved", "user": {"login": "maintainer1"}, "environments": [{"name": "oci-plan-admission"}]}]),
            "approval without environments": lambda r: r[f"{R}/actions/runs/{RUN}/approvals"].append(
                {"state": "rejected", "user": user("maintainer3")}),
            "approval with unknown state": lambda r: r.__setitem__(f"{R}/actions/runs/{RUN}/approvals", [
                admission_approval(state="pending")]),
            "newer dispatch without title": lambda r: r[runs_key]["workflow_runs"].insert(0, newer(display_title=None)),
            "newer dispatch with empty title": lambda r: r[runs_key]["workflow_runs"].insert(0, newer(display_title="")),
            "newer dispatch without run number": lambda r: r[runs_key]["workflow_runs"].insert(0, newer(run_number=None)),
            "dispatch without id": lambda r: r[runs_key]["workflow_runs"].insert(0, newer(id=None)),
            "duplicate run id": lambda r: r[runs_key]["workflow_runs"].insert(0, newer(id=RUN)),
            "PR without base ref": lambda r: r[f"{R}/pulls/7"]["base"].pop("ref"),
            "PR without base": lambda r: r[f"{R}/pulls/7"].pop("base"),
            "PR without number": lambda r: r[f"{R}/pulls/7"].pop("number"),
            "another PR": lambda r: r[f"{R}/pulls/7"].__setitem__("number", 8),
            "PR without head sha": lambda r: r[f"{R}/pulls/7"]["head"].pop("sha"),
            "invalid mergeable": lambda r: r[f"{R}/pulls/7"].__setitem__("mergeable", "yes"),
            "artifact without run": lambda r: r[receipt_key]["artifacts"][0].pop("workflow_run"),
            "artifact of another run": lambda r: r[receipt_key]["artifacts"][0].__setitem__("workflow_run", {"id": 1}),
            "artifact without expiry": lambda r: r[receipt_key]["artifacts"][0].pop("expired"),
            "artifact id as text": lambda r: r[receipt_key]["artifacts"][0].__setitem__("id", "11"),
            "unnamed artifact": lambda r: r[receipt_key]["artifacts"].append({"id": 13, "workflow_run": {"id": RUN}}),
            "commit without parents": lambda r: r[f"{R}/git/commits/{MERGE}"].pop("parents"),
            "parent without sha": lambda r: r[f"{R}/git/commits/{MERGE}"]["parents"].append({}),
            "comparison without status": lambda r: r.__setitem__(f"{R}/compare/{MASTER}...{MASTER}", []),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                mutate(FakeGitHub.routes)
                self.assertEqual(self.admission(), 2, self.last_output)

    def test_requests_are_searched_since_the_pr_opened(self):
        self.assertEqual(self.admission(), 0, self.last_output)
        self.assertTrue(FakeGitHub.created)
        self.assertTrue(all(c == ">=2026-11-29T08:00:00Z" for c in FakeGitHub.created))
        FakeGitHub.routes[f"{R}/pulls/7"].pop("created_at")
        self.assertEqual(self.admission(), 2, "no creation time, no bounded search")

    def test_listing_completeness(self):
        key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        api = f"http://127.0.0.1:{self.server.server_port}"
        rows = FakeGitHub.routes[key]["workflow_runs"]
        pages = {
            "complete multi-page": ((rows[:1], len(rows)), (rows[1:], len(rows)), 0),
            "count changes between pages": ((rows[:1], len(rows)), (rows[1:], len(rows) + 1), 2),
            "short": ((rows[:1], len(rows) + 3), (rows[1:], len(rows) + 3), 2),
            "over the search limit": ((rows[:1], 1500), (rows[1:], 1500), 2),
        }
        for name, (first, second, code) in pages.items():
            with self.subTest(name):
                FakeGitHub.routes[key] = (200, {"workflow_runs": first[0], "total_count": first[1]},
                                          {"Link": f'<{api}{key}&page=2>; rel="next"'})
                FakeGitHub.routes[key + "&page=2"] = {"workflow_runs": second[0], "total_count": second[1]}
                self.assertEqual(self.admission(), code, self.last_output)
        receipt_key = f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}"
        FakeGitHub.routes = base_routes(self.server)
        FakeGitHub.routes[receipt_key]["total_count"] = 2
        self.assertEqual(self.admission(), 2, "an artifact listing announcing more rows")

    def test_final_read_binds_the_winning_attempt(self):
        run_key = f"{R}/actions/runs/{RUN}"
        for name, change in {"rerun": {"run_attempt": 2, "status": "in_progress", "conclusion": None},
                             "attempt true": {"run_attempt": True}, "attempt 1.0": {"run_attempt": 1.0},
                             "now failed": {"conclusion": "failure"}, "other revision": {"head_sha": OLD}}.items():
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                listed = dict(FakeGitHub.routes[run_key])
                FakeGitHub.routes[run_key] = dict(listed, **change)  # the individual run read is the final read
                runs = FakeGitHub.routes[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]
                runs["workflow_runs"][0] = listed
                self.assertEqual(self.admission(), 1, self.last_output)
        for name, change in {"attempt true": {"run_attempt": True}, "attempt 1.0": {"run_attempt": 1.0}}.items():
            with self.subTest(f"listed {name}"):
                FakeGitHub.routes = base_routes(self.server)
                FakeGitHub.routes[run_key].update(change)
                self.assertEqual(self.admission(), 1)
        FakeGitHub.routes = base_routes(self.server)
        self.assertEqual(self.admission(), 0, "an unchanged first-attempt success admits")

    def test_incomplete_final_pr_read_holds(self):
        pr = FakeGitHub.routes[f"{R}/pulls/7"]
        for name, final in {"no head": {k: v for k, v in pr.items() if k != "head"},
                            "not mergeable": dict(pr, mergeable=None),
                            "another base": dict(pr, base=dict(pr["base"], sha=OLD))}.items():
            with self.subTest(name):
                calls = []

                def changing(_, final=final):
                    calls.append(1)
                    return pr if len(calls) == 1 else final
                FakeGitHub.routes[f"{R}/pulls/7"] = changing
                self.assertIn(self.admission(), (1, 2), self.last_output)
                self.assertNotEqual(self.admission(), 0)

    def test_object_identifiers_are_bound(self):
        tree = FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["tree"]["sha"]
        cases = {
            "merge commit without sha": lambda r: r[f"{R}/git/commits/{MERGE}"].pop("sha"),
            "another merge commit": lambda r: r[f"{R}/git/commits/{MERGE}"].__setitem__("sha", OLD),
            "master commit without sha": lambda r: r[f"{R}/git/commits/{MASTER}"].pop("sha"),
            "tree without sha": lambda r: r[f"{R}/git/trees/{tree}"].pop("sha"),
            "another tree": lambda r: r[f"{R}/git/trees/{tree}"].__setitem__("sha", OLD),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                mutate(FakeGitHub.routes)
                self.assertEqual(self.admission(), 2, self.last_output)

    def test_incomplete_newer_dispatch_on_the_final_read(self):
        key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        original = FakeGitHub.routes[key]
        calls = []

        def appearing(_):
            calls.append(1)
            if len(calls) == 1:
                return original
            row = {"id": RUN + 9, "run_number": 509, "event": "workflow_dispatch", "head_branch": "master"}
            return {"workflow_runs": [row] + original["workflow_runs"]}
        FakeGitHub.routes[key] = appearing
        self.assertEqual(self.admission(), 2, self.last_output)
        self.assertGreaterEqual(len(calls), 2, "the first read admitted; the final read held")

    def test_unrelated_newer_dispatches_do_not_hold(self):
        key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        for i, title in enumerate((f"OCI deploy {MASTER}", f"OCI plan PR #8 at {HEAD}", f"OCI plan PR #7 at {OLD}",
                                   f"OCI approve PR #7 at {HEAD}")):
            FakeGitHub.routes[key]["workflow_runs"].insert(0, {"id": RUN + 10 + i, "run_number": 510 + i,
                                                               "event": "workflow_dispatch", "head_branch": "master",
                                                               "display_title": title})
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_tree_and_blob_anomalies_hold(self):
        prow = "config/prow/oci/config.yaml"
        tree = self.set_merge({prow: PROW.replace("clonerefs:v1", "clonerefs:v2")})
        self.assertEqual(self.admission(), 0, "a routine Prow image bump is unrelated")
        root = FakeGitHub.routes[f"{R}/git/trees/{tree}"]["tree"]
        cases = {
            "duplicate entry": lambda: root.append(dict(root[0])),
            "unknown mode": lambda: root[0].__setitem__("mode", "100600"),
            "mode and type disagree": lambda: next(e for e in root if e["type"] == "blob").__setitem__("mode", "040000"),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                saved = copy.deepcopy(root)
                mutate()
                self.assertEqual(self.admission(), 2, self.last_output)
                root[:] = saved
        new_sha = blob_sha(PROW.replace("clonerefs:v1", "clonerefs:v2"))
        blob = FakeGitHub.routes[f"{R}/git/blobs/{new_sha}"]
        for name, change in {"no content": {"content": None}, "wrong encoding": {"encoding": "utf-8"},
                             "another blob": {"sha": "0" * 40},
                             "content not matching the id": {"content": base64.b64encode(b"tide: {}\n").decode()}}.items():
            with self.subTest(name):
                FakeGitHub.routes[f"{R}/git/blobs/{new_sha}"] = dict(blob, **change)
                self.assertEqual(self.admission(), 2, self.last_output)
        FakeGitHub.routes[f"{R}/git/blobs/{new_sha}"] = blob

    def test_missing_identities_hold(self):
        cases = {
            "PR author": lambda r: r[f"{R}/pulls/7"].pop("user"),
            "PR author login": lambda r: r[f"{R}/pulls/7"].__setitem__("user", {"login": None}),
            "dispatcher": lambda r: [run.pop("triggering_actor", None) for run in
                                     [r[f"{R}/actions/runs/{RUN}"]] + r[f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"]["workflow_runs"]],
            "approver": lambda r: r.__setitem__(f"{R}/actions/runs/{RUN}/approvals",
                                                [{"state": "approved", "user": None,
                                                  "environments": [{"name": "oci-plan-admission"}]}]),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                mutate(FakeGitHub.routes)
                self.assertEqual(self.admission(), 2, self.last_output)
                self.assertIn("identity", self.last_output)

    def test_receipt_and_artifact_must_match_the_current_tuple(self):
        for key, value in (("head_sha", OLD), ("merge_tree", OLD), ("pull_request", 8), ("kind", "approve"),
                           ("run_id", RUN + 1), ("digest", "sha256:" + "0" * 64), ("base_sha", OLD)):
            with self.subTest(key=key):
                FakeGitHub.routes = base_routes(self.server)
                self.set_receipt(**{key: value})
                self.assertEqual(self.admission(), 1)
        FakeGitHub.routes = base_routes(self.server)
        other = oci_plan.summary_bytes(dict(json.loads(SUMMARY), counts={"create": 0, "update": 0,
                                                                       "delete": 0, "replace": 0},
                                            resources=[]))
        FakeGitHub.routes["/blob/12"] = zipped("summary.json", other)
        self.assertEqual(self.admission(), 1, "another plan summary")
        FakeGitHub.routes["/blob/12"] = zipped("summary.json", SUMMARY.replace(b"\n", b" \n"))
        self.assertEqual(self.admission(), 2, "a non-canonical summary")

    def test_master_moved_invalidates_the_plan(self):
        routes = FakeGitHub.routes
        routes[f"{R}/git/ref/heads/master"] = {"object": {"sha": NEW_MASTER}}
        routes[f"{R}/git/commits/{NEW_MASTER}"] = dict(routes[f"{R}/git/commits/{MASTER}"], sha=NEW_MASTER)
        routes[f"{R}/contents/OWNERS?ref={NEW_MASTER}"] = routes[f"{R}/contents/OWNERS?ref={MASTER}"]
        routes[f"{R}/compare/{MASTER}...{NEW_MASTER}"] = {"status": "ahead"}
        routes[f"{R}/git/commits/{MERGE}"]["parents"][0]["sha"] = NEW_MASTER
        self.assertEqual(self.admission(), 1, "the PR has not caught up with master")
        routes[f"{R}/pulls/7"]["base"]["sha"] = NEW_MASTER
        self.assertEqual(self.admission(), 1)
        self.assertIn("base_sha", self.last_output)

    def test_stale_merge_commit(self):
        FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["parents"] = [{"sha": OLD}, {"sha": HEAD}]
        self.assertEqual(self.admission(), 1)

    def test_expired_or_duplicate_artifacts(self):
        key = f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}"
        original = FakeGitHub.routes[key]["artifacts"][0]
        FakeGitHub.routes[key] = {"artifacts": [dict(original, expired=True)]}
        self.assertEqual(self.admission(), 1)
        FakeGitHub.routes[key] = {"artifacts": [original, dict(original, id=13)]}
        self.assertEqual(self.admission(), 1)

    def test_evidence_read_failures_hold(self):
        for key in (f"{R}/actions/runs/{RUN}/approvals", f"{R}/actions/runs/{RUN}/artifacts",
                    f"{R}/actions/workflows/terraform-oci.yml/runs"):
            with self.subTest(key=key):
                FakeGitHub.routes = base_routes(self.server)
                for route in [k for k in FakeGitHub.routes if k.split("?")[0] == key]:
                    FakeGitHub.routes[route] = (500, b"{}", {})
                self.assertEqual(self.admission(), 2)

    def test_pr_changing_during_evaluation_is_refused(self):
        pr = FakeGitHub.routes[f"{R}/pulls/7"]
        calls = []

        def changing(_):
            calls.append(1)
            return pr if len(calls) == 1 else dict(pr, head={"sha": OLD, "repo": {"full_name": REPO}})
        FakeGitHub.routes[f"{R}/pulls/7"] = changing
        self.assertEqual(self.admission(), 1)
        self.assertIn("changed during evaluation", self.last_output)

    def test_unknown_run_is_refused_not_error(self):
        del FakeGitHub.routes[f"{R}/actions/runs/{RUN}/artifacts?name=oci-plan-receipt-{ATTEMPT}"]
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}/artifacts"] = (404, b"{}", {})
        self.assertEqual(self.admission(), 1)

    def test_pagination_cannot_leave_the_api(self):
        key = f"{R}/actions/workflows/terraform-oci.yml/runs?branch=master&event=workflow_dispatch"
        FakeGitHub.routes[key] = (200, FakeGitHub.routes[key], {"Link": '<https://example.com/x>; rel="next"'})
        self.assertEqual(self.admission(), 2)

    def test_malformed_data_fails_closed(self):
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}/approvals"] = [admission_approval(), "junk"]
        self.assertEqual(self.admission(), 2)

    def test_merge_queue_events_are_refused(self):
        self.assertEqual(self.run_cli("admission", "--repo", REPO, "--pr", "7", "--head", HEAD,
                                      "--event", "merge_group"), 1)


class DispatchTest(FakeServerTest):
    def dispatch(self, *extra, actor="maintainer2", head=HEAD, trusted=MASTER, operation="plan"):
        return self.run_cli("dispatch-check", "--repo", REPO, "--operation", operation, "--pr", "7",
                            "--head", head, "--trusted-sha", trusted, "--actor", actor, *extra)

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

    def test_author_identity_before_credentialed_planning(self):
        tree = self.merge_tree()
        recheck = ("--base", MASTER, "--merge", MERGE, "--tree", tree)
        for user in (None, {"login": None}, {"login": ""}, {"login": "x" * 60}):
            with self.subTest(user=user):
                FakeGitHub.routes[f"{R}/pulls/7"]["user"] = user
                self.assertEqual(self.dispatch(), 2, "dispatch")
                self.assertEqual(self.dispatch(*recheck), 2, "recheck before authentication")
        FakeGitHub.routes[f"{R}/pulls/7"]["user"] = {"login": "dependabot[bot]", "type": "Bot"}
        self.assertEqual(self.dispatch(), 0, self.last_output)
        self.assertEqual(self.dispatch(*recheck), 0, self.last_output)

    def test_latest_decision_must_approve_the_current_head(self):
        self.set_reviews(approve(review_id=1), approve(review_id=2, commit=OLD))
        self.assertEqual(self.dispatch(), 1, "an earlier current-head approval followed by a decision on another revision")
        self.set_reviews(approve(review_id=1, commit=OLD), approve(review_id=2))
        self.assertEqual(self.dispatch(), 0, self.last_output)

    def test_environment_identity_is_bound(self):
        for name, value in (("missing", None), ("other", "oci-terraform-apply")):
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                env = FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"]
                env.pop("name") if value is None else env.__setitem__("name", value)
                self.assertEqual(self.dispatch(), 2)
                self.assertEqual(self.run_cli("env-check", "--repo", REPO), 2)

    def test_malformed_reviews_hold(self):
        for name, review in {
                "no type": dict(approve(), user={"login": "maintainer1"}),
                "bot type on a user login": dict(approve(), user=user("maintainer1", "Bot")),
                "unknown state": approve(state="LGTM"),
                "no commit": dict(approve(), commit_id=None),
                "no id": dict(approve(), id=None)}.items():
            with self.subTest(name):
                self.set_reviews(approve(review_id=9), review)
                self.assertEqual(self.dispatch(), 2, self.last_output)

    def test_approve_needs_only_the_admission_environment(self):
        FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"]["can_admins_bypass"] = True
        self.assertEqual(self.dispatch(operation="plan"), 1)
        self.assertEqual(self.dispatch(operation="approve"), 0, self.last_output)
        FakeGitHub.routes[f"{R}/environments/oci-plan-admission"]["can_admins_bypass"] = True
        self.assertEqual(self.dispatch(operation="approve"), 1)
        self.assertEqual(self.dispatch(operation="deploy"), 1, "not a request operation")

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
        self.assertEqual(self.run_cli("dispatch-check", "--repo", "falcosecurity/falco", "--operation", "plan",
                                      "--pr", "7", "--head", HEAD, "--trusted-sha", MASTER, "--actor", "x"), 1)
        for name, reviews in {
                "self-approval only": [approve(login="author1")],
                "prior head": [approve(commit=OLD)],
                "dismissed": [approve(state="DISMISSED")],
                "changes requested later": [approve(), approve(state="CHANGES_REQUESTED", review_id=2)],
                "bot reviewer": [dict(approve(), user=user("copilot[bot]", "Bot"))]}.items():
            with self.subTest(name):
                self.set_reviews(*reviews)
                self.assertEqual(self.dispatch(), 1)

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
            "missing type": {"total_count": 1, "branch_policies": [{"name": "master"}]},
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
        FakeGitHub.routes[f"{R}/environments/oci-plan-admission"]["can_admins_bypass"] = True
        self.assertEqual(self.run_cli("env-check", "--repo", REPO), 1, "the admission environment too")

    def test_deploy_check(self):
        FakeGitHub.routes[f"{R}/environments/oci-plan-admission"]["can_admins_bypass"] = True
        self.assertEqual(self.run_cli("deploy-check", "--repo", REPO, "--trusted-sha", MASTER), 0,
                         "deployments do not use the admission environment")
        self.assertEqual(self.run_cli("deploy-check", "--repo", REPO, "--trusted-sha", OLD), 1)
        self.assertIn("superseded", self.last_output)


class ReceiptTest(FakeServerTest):
    def call(self, command, kind="plan", merge=MERGE, attempt="1", out=None):
        tree = FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["tree"]["sha"]
        args = [command, "--repo", REPO, "--kind", kind, "--pr", "7", "--head", HEAD, "--base", MASTER,
                "--merge", merge, "--tree", tree, "--run-id", str(RUN), "--attempt", attempt,
                "--workflow-sha", MASTER, "--actor", "maintainer2"]
        return self.run_cli(*args, *(["--out", out, "--summary-out", self.summary_out] if out else []))

    def receipt(self, **kwargs):
        out = os.path.join(self.tmp.name, "receipt.json")
        self.summary_out = os.path.join(self.tmp.name, "summary.json")
        return self.call("receipt", out=out, **kwargs), out

    def test_plan_receipt_with_an_eleven_digit_run_id(self):
        code, out = self.receipt()
        self.assertEqual(code, 0, self.last_output)
        with open(out) as handle:
            receipt = json.load(handle)
        self.assertEqual((receipt["run_id"], receipt["digest"]), (RUN, f"sha256:{DIGEST}"))
        expected = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        self.assertEqual(receipt, expected, "the admission gate accepts what the receipt job issues")

    def test_approve_receipt_has_no_plan(self):
        code, out = self.receipt(kind="approve")
        self.assertEqual(code, 0, self.last_output)
        with open(out) as handle:
            receipt = json.load(handle)
        self.assertEqual((receipt["kind"], receipt["artifact"], receipt["digest"]), ("approve", None, None))

    def test_receipt_refusals(self):
        self.assertEqual(self.receipt(merge=OLD)[0], 1, "moved tuple")
        self.assertEqual(self.receipt(attempt="2")[0], 1, "second attempt")
        self.assertEqual(self.receipt(kind="deploy")[0], 1, "unknown kind")
        self.set_reviews(approve(state="DISMISSED"))
        code, out = self.receipt()
        self.assertEqual(code, 1, "the independent review is rechecked")
        self.assertFalse(os.path.exists(out))

    def test_admit_check(self):
        self.assertEqual(self.call("admit-check"), 0, self.last_output)
        self.assertEqual(self.call("admit-check", merge=OLD), 1, "PR moved while waiting for approval")
        receipt = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        FakeGitHub.routes["/blob/11"] = zipped("receipt.json", json.dumps(dict(receipt, digest="sha256:" + "0" * 64)))
        self.assertEqual(self.call("admit-check"), 1, "receipt does not match the plan artifact")

    def test_comment_updates_only_its_own_comment(self):
        code, receipt = self.receipt()
        self.assertEqual(code, 0)
        forged = {"id": 5, "user": {"login": "someone", "id": 1}, "body": oci_plan.COMMENT_MARKER}
        FakeGitHub.routes[f"{R}/issues/7/comments"] = [forged]
        comment = ("comment", "--repo", REPO, "--pr", "7", "--receipt", receipt, "--summary", self.summary_out)
        self.assertEqual(self.run_cli(*comment), 0, self.last_output)
        self.assertEqual(FakeGitHub.requests[-1][:2], ("POST", f"{R}/issues/7/comments"))
        body = FakeGitHub.requests[-1][2]["body"]
        self.assertIn("oci-plan-admission", body)
        self.assertIn(DIGEST, body)
        self.assertIn("`oci_core_vcn.this` | update | 1", body)
        own = {"id": 6, "user": {"login": "github-actions[bot]", "id": 41898282},
               "body": oci_plan.COMMENT_MARKER + "\nold"}
        FakeGitHub.routes[f"{R}/issues/7/comments"] = [forged, own]
        self.assertEqual(self.run_cli(*comment), 0)
        self.assertEqual(FakeGitHub.requests[-1][:2], ("PATCH", f"{R}/issues/comments/6"))


class SummaryTest(unittest.TestCase):
    SENTINEL = "PRIVATE-SENTINEL"

    def change(self, address, actions, mode="managed", kind="oci_core_vcn", name="this", **extra):
        return dict({"address": address, "mode": mode, "type": kind, "name": name,
                     "change": {"actions": actions, "before": {"secret": self.SENTINEL},
                                "after": {"secret": self.SENTINEL}}}, **extra)

    def summarize(self, plan, expect=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp))
        src, out = os.path.join(tmp, "plan.json"), os.path.join(tmp, "summary.json")
        with open(src, "w") as handle:
            json.dump(plan, handle)
        env = {"GITHUB_OUTPUT": os.path.join(tmp, "output"), "GITHUB_STEP_SUMMARY": os.path.join(tmp, "summary")}
        argv = ["summarize", "--plan-json", src, "--out", out] + (["--expect", expect] if expect else [])
        with unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = oci_plan.main(argv)
        text = stdout.getvalue() + stderr.getvalue()
        published = text
        for path in (out, env["GITHUB_OUTPUT"], env["GITHUB_STEP_SUMMARY"]):
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    published += handle.read()
        self.assertNotIn(self.SENTINEL, published, "no attribute value or instance key is published")
        summary = None
        if code == 0:
            with open(out, encoding="utf-8") as handle:
                summary = json.load(handle)
        return code, summary, published

    def test_summary_counts_and_redacts(self):
        plan = {"resource_changes": [
            self.change("oci_core_vcn.this", ["update"]),
            self.change('oci_containerengine_node_pool.fixed["PRIVATE-SENTINEL-pool"]', ["delete", "create"],
                        kind="oci_containerengine_node_pool", name="fixed", index="PRIVATE-SENTINEL-pool"),
            self.change('oci_containerengine_node_pool.fixed["b"]', ["create", "delete"],
                        kind="oci_containerengine_node_pool", name="fixed", index="b"),
            self.change("oci_artifacts_container_repository.this[0]", ["create"],
                        kind="oci_artifacts_container_repository", index=0),
            self.change('module.m["PRIVATE-SENTINEL \\"x]"].oci_core_subnet.a', ["delete"], kind="oci_core_subnet",
                        name="a", module_address='module.m["PRIVATE-SENTINEL \\"x]"]'),
            self.change("oci_core_vcn.old", ["delete"], name="old", deposed="00000001"),
            self.change("data.oci_identity_availability_domains.this", ["read"], mode="data",
                        kind="oci_identity_availability_domains"),
            self.change("oci_core_vcn.same", ["no-op"], name="same"),
        ], "output_changes": {"kubeconfig": {"after": self.SENTINEL}}}
        code, summary, _ = self.summarize(plan)
        self.assertEqual(code, 0)
        self.assertEqual(summary["counts"], {"create": 1, "update": 1, "delete": 2, "replace": 2})
        self.assertEqual([(r["address"], r["action"], r["instances"]) for r in summary["resources"]], [
            ("module.m[…].oci_core_subnet.a", "delete", 1),
            ("oci_artifacts_container_repository.this[…]", "create", 1),
            ("oci_containerengine_node_pool.fixed[…]", "replace", 2),
            ("oci_core_vcn.old (deposed)", "delete", 1),
            ("oci_core_vcn.this", "update", 1)])

    def test_expected_digest(self):
        plan = {"resource_changes": [self.change("oci_core_vcn.this", ["update"])]}
        code, summary, _ = self.summarize(plan)
        digest = "sha256:" + hashlib.sha256(oci_plan.summary_bytes(summary)).hexdigest()
        self.assertEqual(self.summarize(plan, expect=digest)[0], 0)
        changed = {"resource_changes": [self.change("oci_core_vcn.this", ["delete", "create"])]}
        code, _, text = self.summarize(changed, expect=digest)
        self.assertEqual(code, 1)
        self.assertIn("differs from the approved summary", text)
        self.assertEqual(self.summarize({"resource_changes": []}, expect=digest)[0], 1, "no resource changes any more")

    def test_summary_labels_output_only_plan_without_publishing_outputs(self):
        plan = {
            "resource_changes": [],
            "output_changes": {
                f"{self.SENTINEL}-name": {
                    "actions": ["update"], "before": f"{self.SENTINEL}-old", "after": f"{self.SENTINEL}-new",
                },
            },
        }
        code, summary, published = self.summarize(plan)
        self.assertEqual(code, 0)
        self.assertEqual(summary["resources"], [])
        description = "No resource creates, updates, deletes or replacements."
        self.assertEqual(published.count(description), 2, "the public log and job summary both label the counts")
        self.assertTrue(oci_plan.summary_markdown(summary).startswith(description + "\n"))
        self.assertNotIn("no changes", published.lower())

    def test_unrecognized_plans_hold(self):
        cases = {
            "unknown action": [self.change("oci_core_vcn.this", [self.SENTINEL])],
            "state-only removal": [self.change("oci_core_vcn.this", ["forget"])],
            "actions missing": [{"address": "x", "mode": "managed", "type": "oci_core_vcn", "name": "this",
                                 "change": {}}],
            "bad type": [self.change("x", ["create"], kind="oci core")],
            "newline in name": [self.change("x", ["create"], name="this\n")],
            "bad mode": [self.change("x", ["create"], mode="ephemeral")],
            "bad module": [self.change("x", ["create"], module_address="module.a.b")],
            "not a list": "nope",
        }
        for name, changes in cases.items():
            with self.subTest(name):
                self.assertEqual(self.summarize({"resource_changes": changes})[0], 2)
        self.assertEqual(self.summarize(["not", "a", "plan"])[0], 2)

    def test_summary_reader_refuses_private_or_inconsistent_fields(self):
        valid = json.loads(SUMMARY)
        row = valid["resources"][0]
        cases = {
            "extra top-level field": dict(valid, values=self.SENTINEL),
            "extra resource field": dict(valid, resources=[dict(row, before=self.SENTINEL)]),
            "raw instance key": dict(valid, resources=[dict(row, address=f'oci_core_vcn.this["{self.SENTINEL}"]')]),
            "unexpected action": dict(valid, resources=[dict(row, action=self.SENTINEL)]),
            "non-integer instances": dict(valid, resources=[dict(row, instances=True)]),
            "counter mismatch": dict(valid, resources=[dict(row, instances=2)]),
            "duplicate entry": dict(valid, resources=[row, row]),
        }
        self.assertEqual(oci_plan.read_summary(SUMMARY), valid)
        for name, summary in cases.items():
            with self.subTest(name):
                with self.assertRaises(oci_plan.Incomplete) as error:
                    oci_plan.read_summary(oci_plan.summary_bytes(summary))
                self.assertNotIn(self.SENTINEL, str(error.exception))


class ApplyApprovalTest(FakeServerTest):
    def apply_approval(self, actor="poiana", attempt="1"):
        return self.run_cli("apply-approval", "--repo", REPO, "--run-id", str(RUN), "--attempt", attempt,
                            "--sha", MASTER, "--actor", actor)

    def setUp(self):
        super().setUp()
        self.setUp_run()

    def setUp_run(self):
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}"].update(event="push", display_title=f"OCI deploy {MASTER}")
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}/approvals"] = [
            admission_approval("maintainer2", environment="oci-terraform-apply")]

    def test_apply_approval_with_an_eleven_digit_run_id(self):
        self.assertEqual(self.apply_approval(), 0, self.last_output)

    def test_apply_approval_refusals(self):
        approvals = f"{R}/actions/runs/{RUN}/approvals"
        approved = FakeGitHub.routes[approvals][0]
        for login in ("author1", "outsider", "poiana"):
            with self.subTest(login):
                FakeGitHub.routes[approvals] = [dict(approved, user=user(login))]
                self.assertEqual(self.apply_approval(actor="poiana" if login != "poiana" else "maintainer1"), 1)
        FakeGitHub.routes[approvals] = [approved, dict(approved, state="rejected")]
        self.assertEqual(self.apply_approval(), 1, "a rejection")
        FakeGitHub.routes[approvals] = [dict(approved, environments=[{"name": "oci-terraform-plan"}])]
        self.assertEqual(self.apply_approval(), 1, "plan approval only")
        FakeGitHub.routes[approvals] = [approved]
        self.assertEqual(self.apply_approval(actor="maintainer2"), 1, "approver triggered the run")

    def test_bot_authored_deployment(self):
        FakeGitHub.routes[f"{R}/commits/{MASTER}"] = {"sha": MASTER, "author": user("dependabot[bot]", "Bot"),
                                                       "committer": user("web-flow")}
        FakeGitHub.routes[f"{R}/commits/{MASTER}/pulls"] = [{"number": 7, "user": user("dependabot[bot]", "Bot")}]
        self.assertEqual(self.apply_approval(), 0, self.last_output)
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}/approvals"] = [
            {"state": "approved", "user": {"login": "dependabot[bot]", "type": "Bot"},
             "environments": [{"name": "oci-terraform-apply"}]}]
        self.assertEqual(self.apply_approval(), 2, "a bot can never approve an apply")

    def test_incomplete_apply_records_hold(self):
        approvals = f"{R}/actions/runs/{RUN}/approvals"
        cases = {
            "approver without type": lambda r: r.__setitem__(approvals, [
                {"state": "approved", "user": {"login": "maintainer2"}, "environments": [{"name": "oci-terraform-apply"}]}]),
            "approval without environments": lambda r: r[approvals].append({"state": "approved", "user": user("maintainer3")}),
            "commit author without type": lambda r: r[f"{R}/commits/{MASTER}"].__setitem__("author", {"login": "author1"}),
            "another commit": lambda r: r[f"{R}/commits/{MASTER}"].__setitem__("sha", OLD),
            "PR without user type": lambda r: r.__setitem__(f"{R}/commits/{MASTER}/pulls", [{"user": {"login": "author1"}}]),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                FakeGitHub.routes = base_routes(self.server)
                self.setUp_run()
                mutate(FakeGitHub.routes)
                self.assertEqual(self.apply_approval(), 2, self.last_output)
        FakeGitHub.routes = base_routes(self.server)
        self.setUp_run()
        FakeGitHub.routes[f"{R}/commits/{MASTER}"]["author"] = None
        self.assertEqual(self.apply_approval(), 0, "an author without a GitHub account is not an identity")

    def test_commit_identities_omitted_or_null(self):
        for key in ("author", "committer"):
            with self.subTest(omitted=key):
                FakeGitHub.routes = base_routes(self.server)
                self.setUp_run()
                FakeGitHub.routes[f"{R}/commits/{MASTER}"].pop(key)
                self.assertEqual(self.apply_approval(), 2)
            with self.subTest(null=key):
                FakeGitHub.routes = base_routes(self.server)
                self.setUp_run()
                FakeGitHub.routes[f"{R}/commits/{MASTER}"][key] = None
                self.assertEqual(self.apply_approval(), 0, self.last_output)

    def test_apply_attempt_must_be_an_integer(self):
        for value in (True, 1.0, "1"):
            with self.subTest(value=value):
                FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]["run_attempt"] = value
                self.assertEqual(self.apply_approval(), 1)

    def test_missing_pr_author_identity_holds_the_apply(self):
        FakeGitHub.routes[f"{R}/commits/{MASTER}/pulls"] = [{"user": None}]
        self.assertEqual(self.apply_approval(), 2)
        FakeGitHub.routes[f"{R}/commits/{MASTER}/pulls"] = [{"user": {"login": "author1"}}]
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}/approvals"] = [
            {"state": "approved", "user": {}, "environments": [{"name": "oci-terraform-apply"}]}]
        self.assertEqual(self.apply_approval(), 2)

    def test_only_the_first_attempt_may_apply(self):
        self.assertEqual(self.apply_approval(attempt="2"), 1)
        FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]["run_attempt"] = 2
        self.assertEqual(self.apply_approval(), 1, "an earlier attempt's approval is refused")


if __name__ == "__main__":
    unittest.main()
