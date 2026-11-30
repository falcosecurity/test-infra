# SPDX-License-Identifier: Apache-2.0
"""Offline tests for the OCI shell helpers with a fake GitHub API.

The preflight tests need jq. Locally they are skipped when it is absent; with
OCI_HELPER_TESTS_REQUIRED set (CI) a missing tool is a failure.
"""

import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

import test_oci_plan as fake

CI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SESSION = os.path.join(CI, "oci-session.sh")
PREFLIGHT = os.path.join(CI, "preflight-terraform-oci.sh")
WORKFLOW_REF = "falcosecurity/test-infra/.github/workflows/terraform-oci.yml@refs/heads/master"
HAVE_JQ = shutil.which("jq") is not None
REQUIRED = os.environ.get("OCI_HELPER_TESTS_REQUIRED") == "true"


def requires(available, reason):
    """Skip locally, fail in CI."""
    if available or not REQUIRED:
        return unittest.skipUnless(available, reason)
    return lambda cls: type(cls.__name__, (unittest.TestCase,), {
        "test_required_tools": lambda self: self.fail(f"{reason} (OCI_HELPER_TESTS_REQUIRED)")})


def run(script, args, env, cwd=None):
    result = subprocess.run(["bash", script, *args], env=env, cwd=cwd, capture_output=True,
                            text=True, timeout=120, check=False)
    return result.returncode, result.stdout + result.stderr


class SessionGuardTest(unittest.TestCase):
    def guard(self, **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": tmp, "GITHUB_ACTIONS": "true",
               "GITHUB_REF": "refs/heads/master", "GITHUB_REPOSITORY": "falcosecurity/test-infra",
               "GITHUB_WORKFLOW_REF": WORKFLOW_REF}
        env.update(overrides)
        return run(SESSION, [], {k: v for k, v in env.items() if v is not None})

    def test_permitted_identities(self):
        for event, operation, job, identity in (
                ("workflow_dispatch", "plan", "plan", "plan"),
                ("push", "deploy", "production-plan", "plan"),
                ("workflow_dispatch", "deploy", "production-plan", "plan"),
                ("push", "deploy", "apply", "apply"),
                ("workflow_dispatch", "deploy", "apply", "apply")):
            with self.subTest(event=event, job=job):
                code, out = self.guard(GITHUB_EVENT_NAME=event, OCI_OPERATION=operation,
                                       GITHUB_JOB=job, OCI_IDENTITY=identity)
                self.assertEqual(code, 1)
                self.assertIn("Usage:", out, "the guard admitted the session")

    def test_refused_identities(self):
        for event, operation, job, identity in (
                ("pull_request_target", "plan", "plan", "plan"),
                ("pull_request", "plan", "plan", "plan"),
                ("workflow_dispatch", "plan", "plan", "apply"),
                ("workflow_dispatch", "plan", "apply", "apply"),
                ("workflow_dispatch", "deploy", "plan", "plan"),
                ("push", "deploy", "production-plan", "apply"),
                ("push", "deploy", "apply", "plan"),
                ("push", "", "apply", "apply"),
                ("schedule", "deploy", "apply", "apply")):
            with self.subTest(event=event, job=job, identity=identity):
                code, out = self.guard(GITHUB_EVENT_NAME=event, OCI_OPERATION=operation,
                                       GITHUB_JOB=job, OCI_IDENTITY=identity)
                self.assertEqual(code, 1)
                self.assertIn("not permitted", out)

    def test_workflow_and_ref_binding(self):
        allowed = {"GITHUB_EVENT_NAME": "push", "OCI_OPERATION": "deploy",
                   "GITHUB_JOB": "apply", "OCI_IDENTITY": "apply"}
        for key, value in (("GITHUB_REF", "refs/heads/topic"),
                           ("GITHUB_REPOSITORY", "someone/test-infra"),
                           ("GITHUB_WORKFLOW_REF", WORKFLOW_REF.replace("terraform-oci", "other")),
                           ("GITHUB_ACTIONS", None)):
            with self.subTest(key=key):
                code, out = self.guard(**dict(allowed, **{key: value}))
                self.assertEqual(code, 1)
                self.assertIn("upstream master workflow", out)


@requires(HAVE_JQ, "jq is required")
class PreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), fake.FakeGitHub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        fake.FakeGitHub.routes = fake.base_routes(self.server)
        fake.FakeGitHub.requests = []
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "config/clusters/oci"))
        with open(os.path.join(self.repo, "config/clusters/oci/.terraform-version"), "w") as handle:
            handle.write("1.15.6\n")
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "fixture"], check=True)
        self.sha = subprocess.run(git[:3] + ["rev-parse", "HEAD"], capture_output=True, text=True,
                                  check=True).stdout.strip()
        routes = fake.FakeGitHub.routes
        routes[f"{fake.R}/git/ref/heads/master"] = {"object": {"sha": self.sha}}
        routes[f"{fake.R}/contents/OWNERS?ref={self.sha}"] = routes[f"{fake.R}/contents/OWNERS?ref={fake.MASTER}"]
        routes[f"{fake.R}/pulls/7"]["base"]["sha"] = self.sha
        routes[f"{fake.R}/git/commits/{fake.MERGE}"]["parents"][0]["sha"] = self.sha
        self.output = os.path.join(self.tmp, "output")
        self.env = {
            "PATH": os.environ["PATH"], "GH_TOKEN": "fake-token",
            "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}",
            "GITHUB_REPOSITORY": "falcosecurity/test-infra", "GITHUB_REF": "refs/heads/master",
            "GITHUB_SHA": self.sha, "GITHUB_OUTPUT": self.output, "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_TRIGGERING_ACTOR": "maintainer2",
            "OCI_OIDC_DOMAIN_URL": "https://idcs-x.identity.oraclecloud.com",
            "OCI_OIDC_CLIENT_ID": "client", "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..aaaa",
            "STATE_BACKEND": json.dumps({"bucket": "b", "key": "k", "namespace": "n",
                                         "region": "eu-frankfurt-1"}),
        }

    def merge_tree(self):
        return fake.FakeGitHub.routes[f"{fake.R}/git/commits/{fake.MERGE}"]["tree"]["sha"]

    def preflight(self, *args, **overrides):
        env = dict(self.env, **overrides)
        return run(PREFLIGHT, list(args), {k: v for k, v in env.items() if v is not None}, cwd=self.repo)

    def outputs(self):
        with open(self.output) as handle:
            return dict(line.strip().split("=", 1) for line in handle)

    def test_push_deploys_current_master(self):
        code, out = self.preflight(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.outputs(), {"operation": "deploy", "terraform": "1.15.6",
                                          "trusted_ref": self.sha})

    def test_superseded_push(self):
        fake.FakeGitHub.routes[f"{fake.R}/git/ref/heads/master"] = {"object": {"sha": fake.OLD}}
        code, out = self.preflight(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("superseded", out)

    def test_deploy_dispatch_rejects_pr_inputs(self):
        code, out = self.preflight(GITHUB_EVENT_NAME="workflow_dispatch", OPERATION="deploy",
                                   PR_NUMBER="7")
        self.assertEqual(code, 1)
        self.assertIn("leave the PR inputs empty", out)

    def test_unrecognized_operations(self):
        for event, operation in (("workflow_dispatch", "verify"), ("workflow_dispatch", ""),
                                 ("pull_request_target", ""), ("push", "plan")):
            with self.subTest(event=event, operation=operation):
                code, out = self.preflight(GITHUB_EVENT_NAME=event, OPERATION=operation)
                self.assertEqual(code, 1)
                self.assertIn("accepts a master push", out)

    def test_plan_dispatch(self):
        code, out = self.preflight(GITHUB_EVENT_NAME="workflow_dispatch", OPERATION="plan",
                                   PR_NUMBER="7", REVIEWED_SHA=fake.HEAD)
        self.assertEqual(code, 0, out)
        outputs = self.outputs()
        self.assertEqual((outputs["operation"], outputs["merge_sha"], outputs["merge_tree"]),
                         ("plan", fake.MERGE, self.merge_tree()))

    def test_approve_dispatch(self):
        code, out = self.preflight(GITHUB_EVENT_NAME="workflow_dispatch", OPERATION="approve",
                                   PR_NUMBER="7", REVIEWED_SHA=fake.HEAD)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.outputs()["operation"], "approve")

    def test_plan_recheck_ignores_the_working_tree(self):
        env = dict(GITHUB_EVENT_NAME="workflow_dispatch", OPERATION="plan", PR_NUMBER="7",
                   REVIEWED_SHA=fake.HEAD, BASE_SHA=self.sha, MERGE_SHA=fake.MERGE,
                   MERGE_TREE=self.merge_tree())
        os.remove(os.path.join(self.repo, "config/clusters/oci/.terraform-version"))
        code, out = self.preflight("recheck", **env)
        self.assertEqual(code, 0, out)
        code, out = self.preflight("recheck", **dict(env, MERGE_TREE=fake.OLD))
        self.assertEqual(code, 1)

    def test_wrong_ref_or_checkout(self):
        code, _ = self.preflight(GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/topic")
        self.assertEqual(code, 1)
        code, out = self.preflight(GITHUB_EVENT_NAME="push", GITHUB_SHA=fake.OLD)
        self.assertEqual(code, 1)
        self.assertIn("not the triggering revision", out)

    def test_reruns_are_refused(self):
        for args in ((), ("recheck",)):
            with self.subTest(args=args):
                code, out = self.preflight(*args, GITHUB_EVENT_NAME="push", GITHUB_RUN_ATTEMPT="2")
                self.assertEqual(code, 1)
                self.assertIn("Re-runs are not supported", out)

    def test_missing_prerequisite(self):
        code, out = self.preflight(GITHUB_EVENT_NAME="push", STATE_BACKEND=None)
        self.assertEqual(code, 1)
        self.assertIn("STATE_BACKEND", out)


if __name__ == "__main__":
    unittest.main()
