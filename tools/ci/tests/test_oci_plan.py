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

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import oci_plan  # noqa: E402

REPO = "falcosecurity/test-infra"
R = f"/repos/{REPO}"
MASTER = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
TREE = "d" * 40
OLD = "e" * 40
RUN = 1000
ATTEMPT = 1
OWNERS = "approvers:\n  - maintainer1\n  - maintainer2\n  - author1\nemeritus_approvers:\n  - old\n"
ENCRYPTED = b"age-encryption.org/v1 fake ciphertext"
DIGEST = hashlib.sha256(ENCRYPTED).hexdigest()
APPROVAL = f"oci-plan-approved: run={RUN} attempt={ATTEMPT} digest=sha256:{DIGEST}"


def zipped(name, data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, data)
    return out.getvalue()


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
        self.requests.append((self.command, self.path, json.loads(self.rfile.read(length))))
        self._reply(201, b"{}")

    do_PATCH = do_POST


def base_routes(server):
    api = f"http://127.0.0.1:{server.server_port}"
    environment = {
        "can_admins_bypass": False,
        "protection_rules": [
            {"type": "branch_policy"},
            {"type": "required_reviewers", "prevent_self_review": True,
             "reviewers": [{"type": "Team", "reviewer": {"slug": "test-infra-maintainers"}}]},
        ],
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
    }
    receipt = {
        "schema": "oci-plan-receipt/v1", "repository": REPO, "pull_request": 7,
        "head_sha": HEAD, "base_sha": MASTER, "merge_sha": MERGE, "merge_tree": TREE,
        "workflow_sha": MASTER, "run_id": RUN, "run_attempt": ATTEMPT,
        "artifact": f"oci-plan-{RUN}-{ATTEMPT}", "digest": f"sha256:{DIGEST}",
    }
    return {
        f"{R}/git/ref/heads/master": {"object": {"sha": MASTER}},
        f"{R}/pulls/7": {
            "number": 7, "state": "open", "mergeable": True, "changed_files": 1,
            "user": {"login": "author1"}, "merge_commit_sha": MERGE,
            "base": {"ref": "master", "sha": MASTER, "repo": {"full_name": REPO}},
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
        },
        f"{R}/pulls/7/files": [{"filename": "config/clusters/oci/cluster.tf"}],
        f"{R}/git/commits/{MERGE}": {"parents": [{"sha": MASTER}, {"sha": HEAD}], "tree": {"sha": TREE}},
        f"{R}/contents/OWNERS?ref={MASTER}": {
            "type": "file", "encoding": "base64",
            "content": base64.b64encode(OWNERS.encode()).decode()},
        f"{R}/pulls/7/reviews": [
            {"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
             "commit_id": HEAD, "body": APPROVAL},
        ],
        f"{R}/environments/oci-terraform-plan": environment,
        f"{R}/environments/oci-terraform-apply": copy.deepcopy(environment),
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
                              {"id": 900, "display_title": "OCI plan PR #7 at " + OLD}]},
        f"{R}/issues/7/comments": [],
        f"{R}/commits/{MASTER}": {"author": {"login": "author1"}, "committer": {"login": "web-flow"}},
        f"{R}/commits/{MASTER}/pulls": [{"user": {"login": "author1"}}],
        f"{R}/actions/runs/{RUN}/approvals": [
            {"state": "approved", "user": {"login": "maintainer2"},
             "environments": [{"name": "oci-terraform-apply"}]}],
    }


class OciPlanTest(unittest.TestCase):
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

    def admission(self, pr="7", head=HEAD, repo=REPO):
        return self.run_cli("admission", "--repo", repo, "--pr", pr, "--head", head)

    def set_files(self, *files):
        FakeGitHub.routes[f"{R}/pulls/7/files"] = list(files)
        FakeGitHub.routes[f"{R}/pulls/7"]["changed_files"] = len(files)

    def set_reviews(self, *reviews):
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = list(reviews)

    # Classification -----------------------------------------------------
    def test_classify(self):
        cases = {
            "config/clusters/oci/cluster.tf": "platform",
            "config/clusters/oci/.terraform.lock.hcl": "platform",
            "config/clusters/oci/.terraform-version": "platform",
            "config/clusters/oci/bootstrap/iam.tf": "bootstrap",
            "config/clusters/oci/README.md": None,
            "config/clusters/oci/bootstrap/README.md": None,
            ".github/workflows/terraform-oci.yml": "privileged",
            ".github/workflows/workflow-policy.yml": "privileged",
            "tools/ci/oci-session.sh": "privileged",
            "tools/ci/oci_plan.py": "privileged",
            "tools/ci/preflight-terraform-oci.sh": "privileged",
            "tools/ci/workflow-policy/check.py": "privileged",
            "OWNERS": "privileged",
            "tools/ci/OWNERS": "privileged",
            "config/clusters/oci/bootstrap/OWNERS": "bootstrap",
            "config/jobs/build-drivers/OWNERS": None,
            "config/clusters/aws/main.tf": None,
            "README.md": None,
        }
        for path, expected in cases.items():
            self.assertEqual(oci_plan.classify(path), expected, path)

    def test_owners_parser_refuses_unsupported_files(self):
        self.assertEqual(oci_plan.parse_owners(OWNERS), {"maintainer1", "maintainer2", "author1"})
        for text in ("filters:\n  '.*':\n    approvers: [x]\n", "options:\n  no_parent_owners: true\n",
                     "approvers: [a, b]\n", "reviewers:\n  - a\n"):
            with self.assertRaises(oci_plan.Incomplete):
                oci_plan.parse_owners(text)

    # Admission ------------------------------------------------------------
    def test_other_repository_is_not_applicable(self):
        self.assertEqual(self.admission(repo="falcosecurity/falco"), 0)
        self.assertEqual(FakeGitHub.requests, [])

    def test_unrelated_change_passes(self):
        self.set_files({"filename": "config/jobs/foo/foo.yaml"}, {"filename": "README.md"})
        self.set_reviews()
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_non_master_base_passes_explicitly(self):
        FakeGitHub.routes[f"{R}/pulls/7"]["base"]["ref"] = "release/x"
        self.assertEqual(self.admission(), 0)

    def test_head_moved(self):
        self.assertEqual(self.admission(head=OLD), 1)

    def test_bootstrap_is_held(self):
        self.set_files({"filename": "config/clusters/oci/bootstrap/iam.tf"})
        self.assertEqual(self.admission(), 1)
        self.assertIn("Bootstrap", self.last_output)

    def test_rename_out_of_platform_still_needs_plan(self):
        self.set_files({"filename": "config/attic/cluster.tf",
                        "previous_filename": "config/clusters/oci/cluster.tf"})
        self.set_reviews({"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": "LGTM"})
        self.assertEqual(self.admission(), 1)

    def test_privileged_change_needs_independent_current_approval(self):
        self.set_files({"filename": "tools/ci/oci-session.sh"})
        approve = {"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
                   "commit_id": HEAD, "body": ""}
        self.set_reviews()
        self.assertEqual(self.admission(), 1)
        self.set_reviews(dict(approve, user={"login": "author1", "type": "User"}))
        self.assertEqual(self.admission(), 1, "author approval")
        self.set_reviews(dict(approve, commit_id=OLD))
        self.assertEqual(self.admission(), 1, "prior head")
        self.set_reviews(dict(approve, user={"login": "outsider", "type": "User"}))
        self.assertEqual(self.admission(), 1, "not an OWNERS approver")
        self.set_reviews(dict(approve, state="DISMISSED"))
        self.assertEqual(self.admission(), 1, "dismissed")
        self.set_reviews(approve, dict(approve, state="CHANGES_REQUESTED"))
        self.assertEqual(self.admission(), 1, "later changes requested")
        self.set_reviews(approve, dict(approve, state="COMMENTED"))
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_platform_change_admitted_with_current_approved_plan(self):
        self.assertEqual(self.admission(), 0, self.last_output)
        blob_requests = [r for r in FakeGitHub.requests if r[1].startswith("/blob/")]
        self.assertTrue(blob_requests)
        self.assertTrue(all(auth is None for _, _, auth in blob_requests))

    def test_platform_change_without_plan_line_is_held(self):
        self.set_reviews({"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": "LGTM"})
        self.assertEqual(self.admission(), 1)

    def test_plan_line_with_crlf(self):
        self.set_reviews({"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": "Plan reviewed.\r\n" + APPROVAL + "\r\n"})
        self.assertEqual(self.admission(), 0, self.last_output)

    def test_plan_approval_by_author_is_ignored(self):
        self.set_reviews({"user": {"login": "author1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": APPROVAL})
        self.assertEqual(self.admission(), 1)

    def test_wrong_digest(self):
        self.set_reviews({"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": APPROVAL.replace(DIGEST, "0" * 64)})
        self.assertEqual(self.admission(), 1)

    def test_tampered_plan_artifact(self):
        api = f"http://127.0.0.1:{self.server.server_port}"
        FakeGitHub.routes["/blob/12"] = zipped("plan.age", b"other bytes")
        FakeGitHub.routes[f"{R}/actions/artifacts/12/zip"] = (302, b"", {"Location": f"{api}/blob/12"})
        self.assertEqual(self.admission(), 1)

    def test_run_must_be_current_successful_dispatch(self):
        run = FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]
        for key, value in (("conclusion", "failure"), ("run_attempt", 2), ("event", "push"),
                           ("path", ".github/workflows/other.yml"), ("head_branch", "topic"),
                           ("display_title", f"OCI plan PR #8 at {HEAD}")):
            with self.subTest(key=key):
                FakeGitHub.routes[f"{R}/actions/runs/{RUN}"] = dict(run, **{key: value})
                self.assertEqual(self.admission(), 1)

    def test_unknown_run_is_refused_not_error(self):
        del FakeGitHub.routes[f"{R}/actions/runs/{RUN}"]
        self.assertEqual(self.admission(), 1)

    def test_master_moved_invalidates_plan(self):
        new_master = "f" * 40
        FakeGitHub.routes[f"{R}/git/ref/heads/master"] = {"object": {"sha": new_master}}
        FakeGitHub.routes[f"{R}/contents/OWNERS?ref={new_master}"] = FakeGitHub.routes[f"{R}/contents/OWNERS?ref={MASTER}"]
        FakeGitHub.routes[f"{R}/compare/{MASTER}...{new_master}"] = {"status": "ahead"}
        FakeGitHub.routes[f"{R}/git/commits/{MERGE}"]["parents"][0]["sha"] = new_master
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
        api = f"http://127.0.0.1:{self.server.server_port}"
        receipt = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        for key, value in (("head_sha", OLD), ("merge_tree", OLD), ("pull_request", 8), ("digest", "sha256:" + "0" * 64)):
            with self.subTest(key=key):
                FakeGitHub.routes["/blob/11"] = zipped("receipt.json", json.dumps(dict(receipt, **{key: value})))
                FakeGitHub.routes[f"{R}/actions/artifacts/11/zip"] = (302, b"", {"Location": f"{api}/blob/11"})
                self.assertEqual(self.admission(), 1)

    def test_incomplete_file_list_fails_closed(self):
        FakeGitHub.routes[f"{R}/pulls/7"]["changed_files"] = 2
        self.assertEqual(self.admission(), 2)
        FakeGitHub.routes[f"{R}/pulls/7"]["changed_files"] = 3000
        self.assertEqual(self.admission(), 2)

    def test_paginated_file_list(self):
        api = f"http://127.0.0.1:{self.server.server_port}"
        FakeGitHub.routes[f"{R}/pulls/7/files"] = (200, [{"filename": "README.md"}],
                                                   {"Link": f'<{api}{R}/pulls/7/files?page=2>; rel="next"'})
        FakeGitHub.routes[f"{R}/pulls/7/files?page=2"] = [{"filename": "config/clusters/oci/cluster.tf"}]
        FakeGitHub.routes[f"{R}/pulls/7"]["changed_files"] = 2
        self.set_reviews({"user": {"login": "maintainer1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": "LGTM"})
        self.assertEqual(self.admission(), 1, "the second page carries the platform change")

    def test_pagination_cannot_leave_the_api(self):
        FakeGitHub.routes[f"{R}/pulls/7/files"] = (200, [{"filename": "README.md"}],
                                                   {"Link": '<https://example.com/x>; rel="next"'})
        self.assertEqual(self.admission(), 2)

    def test_server_error_fails_closed(self):
        FakeGitHub.routes[f"{R}/pulls/7/reviews"] = (500, b"{}", {})
        self.assertEqual(self.admission(), 2)

    def test_malformed_data_fails_closed(self):
        FakeGitHub.routes[f"{R}/pulls/7/files"] = [{"filename": "config/clusters/oci/x.tf"}, "junk"]
        FakeGitHub.routes[f"{R}/pulls/7"]["changed_files"] = 2
        self.assertEqual(self.admission(), 2)

    def test_merge_queue_events_fail_closed(self):
        self.assertEqual(self.run_cli("admission", "--repo", REPO, "--pr", "7", "--head", HEAD,
                                      "--event", "merge_group"), 1)

    # Dispatch ---------------------------------------------------------------
    def dispatch(self, *extra, actor="maintainer2", head=HEAD, trusted=MASTER):
        return self.run_cli("dispatch-check", "--repo", REPO, "--pr", "7", "--head", head,
                            "--trusted-sha", trusted, "--actor", actor, *extra)

    def test_dispatch_check_outputs_tuple(self):
        self.assertEqual(self.dispatch(), 0, self.last_output)
        with open(self.output) as handle:
            outputs = dict(line.strip().split("=", 1) for line in handle)
        self.assertEqual(outputs, {"pr": "7", "head_sha": HEAD, "base_sha": MASTER,
                                   "merge_sha": MERGE, "merge_tree": TREE})

    def test_dispatch_recheck(self):
        self.assertEqual(self.dispatch("--base", MASTER, "--merge", MERGE, "--tree", TREE), 0)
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
        self.set_reviews({"user": {"login": "author1", "type": "User"}, "state": "APPROVED",
                          "commit_id": HEAD, "body": ""})
        self.assertEqual(self.dispatch(), 1, "self-approval only")

    def test_environment_protection_is_required(self):
        env = FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"]
        rules = env["protection_rules"]
        variants = {
            "bypass": dict(env, can_admins_bypass=True),
            "self review": dict(env, protection_rules=[rules[0], dict(rules[1], prevent_self_review=False)]),
            "no reviewers": dict(env, protection_rules=[rules[0]]),
            "all branches": dict(env, deployment_branch_policy=None),
        }
        for name, value in variants.items():
            with self.subTest(name):
                FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"] = value
                self.assertEqual(self.dispatch(), 1)
                self.assertEqual(self.run_cli("env-check", "--repo", REPO), 1)
        FakeGitHub.routes[f"{R}/environments/oci-terraform-plan"] = env
        self.assertEqual(self.run_cli("env-check", "--repo", REPO), 0)

    # Receipt and comment --------------------------------------------------
    def test_receipt(self):
        out = os.path.join(self.tmp.name, "receipt.json")
        code = self.run_cli("receipt", "--repo", REPO, "--pr", "7", "--head", HEAD, "--base", MASTER,
                            "--merge", MERGE, "--tree", TREE, "--run-id", str(RUN), "--attempt", "1",
                            "--workflow-sha", MASTER, "--out", out)
        self.assertEqual(code, 0, self.last_output)
        with open(out) as handle:
            receipt = json.load(handle)
        self.assertEqual(receipt["digest"], f"sha256:{DIGEST}")
        self.assertEqual(receipt["artifact"], f"oci-plan-{RUN}-1")
        expected = json.loads(zipfile.ZipFile(io.BytesIO(FakeGitHub.routes["/blob/11"])).read("receipt.json"))
        self.assertEqual(receipt, expected, "the admission gate accepts what the receipt job issues")
        with open(self.env["GITHUB_STEP_SUMMARY"]) as handle:
            self.assertIn(APPROVAL, handle.read())

    def test_receipt_refuses_moved_tuple(self):
        out = os.path.join(self.tmp.name, "receipt.json")
        code = self.run_cli("receipt", "--repo", REPO, "--pr", "7", "--head", HEAD, "--base", MASTER,
                            "--merge", OLD, "--tree", TREE, "--run-id", str(RUN), "--attempt", "1",
                            "--workflow-sha", MASTER, "--out", out)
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
        own = {"id": 6, "user": {"login": "github-actions[bot]", "id": 41898282}, "body": oci_plan.COMMENT_MARKER + "\nold"}
        FakeGitHub.routes[f"{R}/issues/7/comments"] = [forged, own]
        self.assertEqual(self.run_cli("comment", "--repo", REPO, "--pr", "7", "--receipt", receipt), 0)
        self.assertEqual(FakeGitHub.requests[-1][:2], ("PATCH", f"{R}/issues/comments/6"))

    # Apply approval ---------------------------------------------------------
    def apply_approval(self, actor="poiana"):
        return self.run_cli("apply-approval", "--repo", REPO, "--run-id", str(RUN), "--sha", MASTER,
                            "--actor", actor)

    def test_apply_approval(self):
        self.assertEqual(self.apply_approval(), 0, self.last_output)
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


if __name__ == "__main__":
    unittest.main()
