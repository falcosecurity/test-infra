# SPDX-License-Identifier: Apache-2.0
"""Offline tests for the OCI shell helpers with a fake GitHub API.

The bundle tests need the pinned age tools (OCI_AGE and OCI_AGE_KEYGEN, as
installed by `oci-plan-bundle.sh install --with-keygen`) and jq. Locally they
are skipped when absent; with OCI_HELPER_TESTS_REQUIRED set (CI) a missing
tool is a failure.
"""

import http.server
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest

import test_oci_plan as fake

CI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SESSION = os.path.join(CI, "oci-session.sh")
PREFLIGHT = os.path.join(CI, "preflight-terraform-oci.sh")
BUNDLE = os.path.join(CI, "oci-plan-bundle.sh")
WORKFLOW_REF = "falcosecurity/test-infra/.github/workflows/terraform-oci.yml@refs/heads/master"
AGE = os.environ.get("OCI_AGE") or shutil.which("age")
KEYGEN = os.environ.get("OCI_AGE_KEYGEN") or shutil.which("age-keygen")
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


@requires(HAVE_JQ and AGE and KEYGEN, "jq, age and age-keygen are required")
class BundleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.runner = os.path.join(self.tmp, "runner")
        os.mkdir(self.runner)
        self.session = tempfile.mkdtemp(prefix="oci-session.", dir=self.runner)
        os.rename(self.session, os.path.join(self.runner, "oci-session.abcd1234"))
        self.session = os.path.join(self.runner, "oci-session.abcd1234")
        with open(os.path.join(self.session, "plan"), "wb") as handle:
            handle.write(b"binary saved plan")
        with open(os.path.join(self.session, "text.log"), "w") as handle:
            handle.write("PRIVATE-SENTINEL plan text\n")
        self.lock = os.path.join(self.tmp, "lock.hcl")
        with open(self.lock, "w") as handle:
            handle.write("provider lock\n")
        keygen = KEYGEN
        self.keys = {}
        for name in ("apply", "reviewer", "other"):
            key = subprocess.run([keygen], capture_output=True, text=True, check=True).stdout
            secret = next(l for l in key.splitlines() if l.startswith("AGE-SECRET-KEY-"))
            public = next(l.split(": ")[1] for l in key.splitlines() if l.startswith("# public key: "))
            self.keys[name] = (secret, public)
        self.env = {
            "PATH": os.environ["PATH"], "RUNNER_TEMP": self.runner, "OCI_AGE": AGE,
            "OCI_SESSION_DIR": self.session, "GITHUB_REPOSITORY": "falcosecurity/test-infra",
            "GITHUB_RUN_ID": "35240681035", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_OUTPUT": os.path.join(self.tmp, "output"),
            "GITHUB_STEP_SUMMARY": os.path.join(self.tmp, "summary"),
            "GITHUB_ENV": os.path.join(self.tmp, "env"),
            "OCI_PLAN_RECIPIENTS": f"{self.keys['apply'][1]}\n{self.keys['reviewer'][1]}",
            "LOCK_FILE": self.lock, "SOURCE_SHA": fake.MASTER, "TF_VERSION": "1.15.6",
            "STATE_LINEAGE": "0f0e0d0c-0b0a-0908-0706-050403020100", "STATE_SERIAL": "42",
            "PLAN_CHANGES": "true",
        }

    def bundle(self, *args, **overrides):
        env = dict(self.env, **overrides)
        return run(BUNDLE, list(args), {k: v for k, v in env.items() if v is not None})

    def outputs(self):
        with open(self.env["GITHUB_OUTPUT"]) as handle:
            return dict(line.strip().split("=", 1) for line in handle if "=" in line)

    def seal(self):
        code, out = self.bundle("seal", "production")
        self.assertEqual(code, 0, out)
        outputs = self.outputs()
        os.remove(self.env["GITHUB_OUTPUT"])
        return outputs["path"], outputs["digest"]

    def open(self, path, digest, **overrides):
        open(self.env["GITHUB_ENV"], "w").close()
        env = dict({"OCI_PLAN_IDENTITY": self.keys["apply"][0], "EXPECTED_DIGEST": digest}, **overrides)
        return self.bundle("open", path, **env)

    def test_round_trip_and_privacy(self):
        path, digest = self.seal()
        with open(path, "rb") as handle:
            self.assertNotIn(b"PRIVATE-SENTINEL", handle.read())
        with open(self.env["GITHUB_STEP_SUMMARY"]) as handle:
            summary = handle.read()
        self.assertNotIn("PRIVATE-SENTINEL", summary)
        self.assertIn(digest, summary)
        self.assertFalse(os.path.exists(os.path.join(self.session, "bundle.tar")))
        code, out = self.open(path, digest)
        self.assertEqual(code, 0, out)
        self.assertNotIn("PRIVATE-SENTINEL", out)
        self.assertEqual(self.outputs(), {"lineage": self.env["STATE_LINEAGE"], "serial": "42"})
        with open(self.env["GITHUB_ENV"]) as handle:
            plan_dir = handle.read().strip().split("=", 1)[1]
        self.assertEqual(sorted(os.listdir(plan_dir)), ["metadata.json", "plan"])
        code, out = self.bundle("check-expiry", OCI_PLAN_DIR=plan_dir)
        self.assertEqual(code, 0, out)
        with open(os.path.join(plan_dir, "metadata.json")) as handle:
            metadata = json.load(handle)
        self.assertEqual((metadata["run_id"], metadata["run_attempt"]), ("35240681035", "1"))
        code, out = self.bundle("cleanup", OCI_PLAN_DIR=plan_dir)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(plan_dir))

    def test_reviewer_can_read_the_plan_text(self):
        path, _ = self.seal()
        key = os.path.join(self.tmp, "reviewer.key")
        with open(key, "w") as handle:
            handle.write(self.keys["reviewer"][0] + "\n")
        out = os.path.join(self.tmp, "bundle.tar")
        subprocess.run([AGE, "--decrypt", "--identity", key, "--output", out, path], check=True)
        with tarfile.open(out) as archive:
            self.assertEqual(sorted(archive.getnames()), ["metadata.json", "plan", "plan.txt"])
            self.assertIn(b"PRIVATE-SENTINEL", archive.extractfile("plan.txt").read())

    def test_open_refusals(self):
        path, digest = self.seal()
        cases = {
            "digest": dict(EXPECTED_DIGEST="sha256:" + "0" * 64),
            "identity": dict(OCI_PLAN_IDENTITY=self.keys["other"][0]),
            "source": dict(SOURCE_SHA=fake.OLD),
            "terraform": dict(TF_VERSION="1.15.7"),
            "run": dict(GITHUB_RUN_ID="35240681036"),
            "attempt": dict(GITHUB_RUN_ATTEMPT="2"),
            "repository": dict(GITHUB_REPOSITORY="someone/test-infra"),
            "no identity": dict(OCI_PLAN_IDENTITY=""),
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                code, out = self.open(path, digest, **overrides)
                self.assertEqual(code, 1, out)
        with open(self.lock, "a") as handle:
            handle.write("changed\n")
        code, _ = self.open(path, digest)
        self.assertEqual(code, 1, "lock changed")

    def test_expired_plan(self):
        path, digest = self.seal()
        code, out = self.open(path, digest)
        self.assertEqual(code, 0, out)
        # Re-seal with a validity already in the past.
        script = os.path.join(self.tmp, "bundle.sh")
        with open(BUNDLE) as source, open(script, "w") as target:
            target.write(source.read().replace("PLAN_VALIDITY_SECONDS=86400", "PLAN_VALIDITY_SECONDS=-1"))
        env = dict(self.env)
        code, out = run(script, ["seal", "production"], env)
        self.assertEqual(code, 0, out)
        outputs = self.outputs()
        time.sleep(1)
        code, out = self.open(outputs["path"], outputs["digest"])
        self.assertEqual(code, 1)
        self.assertIn("expired", out)

    def test_expiry_is_checked_again_before_apply(self):
        path, digest = self.seal()
        code, out = self.open(path, digest)
        self.assertEqual(code, 0, out)
        with open(self.env["GITHUB_ENV"]) as handle:
            plan_dir = handle.read().strip().split("=", 1)[1]
        metadata_path = os.path.join(plan_dir, "metadata.json")
        with open(metadata_path) as handle:
            metadata = json.load(handle)
        metadata["expires_at"] = int(time.time()) - 1
        with open(metadata_path, "w") as handle:
            json.dump(metadata, handle)
        code, out = self.bundle("check-expiry", OCI_PLAN_DIR=plan_dir)
        self.assertEqual(code, 1)
        self.assertIn("expired", out)

    def test_review_bundle_is_not_appliable(self):
        code, out = self.bundle("seal", "review", PR_NUMBER="7", HEAD_SHA=fake.HEAD,
                                BASE_SHA=fake.MASTER, MERGE_SHA=fake.MERGE)
        self.assertEqual(code, 0, out)
        outputs = self.outputs()
        code, out = self.open(outputs["path"], outputs["digest"])
        self.assertEqual(code, 1)

    def test_seal_refusals(self):
        for name, overrides in {
                "no recipients": dict(OCI_PLAN_RECIPIENTS=""),
                "bad recipient": dict(OCI_PLAN_RECIPIENTS="ssh-ed25519 AAAA"),
                "no lineage": dict(STATE_LINEAGE=""),
                "bad session": dict(OCI_SESSION_DIR=self.tmp)}.items():
            with self.subTest(name):
                code, _ = self.bundle("seal", "production", **overrides)
                self.assertEqual(code, 1)

    def test_state_checks(self):
        state = os.path.join(self.tmp, "state.json")
        with open(state, "w") as handle:
            json.dump({"lineage": self.env["STATE_LINEAGE"], "serial": 42, "resources": ["secret"]}, handle)
        code, out = self.bundle("state-meta", state)
        self.assertEqual((code, out.split()), (0, [f"lineage={self.env['STATE_LINEAGE']}", "serial=42"]))
        self.assertEqual(self.bundle("check-state", state, self.env["STATE_LINEAGE"], "42")[0], 0)
        self.assertEqual(self.bundle("check-state", state, self.env["STATE_LINEAGE"], "43")[0], 1)
        self.assertEqual(self.bundle("check-state", state, "00000000-0000-0000-0000-000000000000", "42")[0], 1)


if __name__ == "__main__":
    unittest.main()
