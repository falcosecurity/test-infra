# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from check import GitTree, PolicyError, collect, parse_yaml, verify_policy
from check_charts import check_pr


WORKFLOW = """
on: pull_request
permissions: {}
jobs:
  read:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
    steps:
      - run: echo test
""".lstrip()
WORKFLOW_PATH = ".github/workflows/test.yml"


class LocalRepo(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git("init", "-q", "-b", "master")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), "-c", "user.name=Fixture",
             "-c", "user.email=fixture@example.invalid", *args],
            text=True,
        ).strip()

    def put(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        return self.git("rev-parse", "HEAD")

    def observe(self):
        return collect("falcosecurity/libs", GitTree(self.root, self.commit()))


class PolicyTests(LocalRepo):
    def test_omitted_and_new_workflow(self):
        self.put(WORKFLOW_PATH, WORKFLOW)
        _, approved, errors = self.observe()
        self.assertFalse(errors)
        (self.root / WORKFLOW_PATH).rename(self.root / ".github/workflows/renamed.yml")
        _, observed, errors = self.observe()
        self.assertFalse(errors)
        self.assertEqual(2, len(verify_policy(observed, approved)))

    def test_wider_permissions(self):
        self.put(WORKFLOW_PATH, WORKFLOW)
        _, approved, errors = self.observe()
        self.assertFalse(errors)
        self.put(WORKFLOW_PATH, WORKFLOW.replace("contents: read", "contents: write"))
        _, observed, _ = self.observe()
        self.assertTrue(any("exceeds reviewed grant" in x for x in verify_policy(observed, approved)))

    def test_cache_inheritance_and_narrower_job_override(self):
        workflow = WORKFLOW.replace("on: pull_request", "on: issue_comment")
        self.put(WORKFLOW_PATH, workflow)
        _, approved, errors = self.observe()
        self.assertFalse(errors)
        self.assertEqual("read", approved[WORKFLOW_PATH]["cache"]["$workflow"]["issue_comment"])
        self.put(WORKFLOW_PATH, workflow.replace(
            "    runs-on:", "    cache-mode: none\n    runs-on:"
        ))
        _, observed, errors = self.observe()
        self.assertFalse(errors)
        self.assertFalse(verify_policy(observed, approved))

    def test_cache_write_override_on_low_trust(self):
        self.put(WORKFLOW_PATH, WORKFLOW)
        _, approved, errors = self.observe()
        self.assertFalse(errors)
        self.put(WORKFLOW_PATH, WORKFLOW.replace(
            "    runs-on:", "    cache-mode: write\n    runs-on:"
        ))
        _, observed, errors = self.observe()
        self.assertFalse(errors)
        self.assertEqual(
            [f"{WORKFLOW_PATH} job read: pull_request cache write override requires central review"],
            verify_policy(observed, approved),
        )

    def test_cache_write_exceeds_inherited_read(self):
        workflow = WORKFLOW.replace("permissions: {}", "cache-mode: read\npermissions: {}")
        self.put(WORKFLOW_PATH, workflow)
        _, approved, errors = self.observe()
        self.assertFalse(errors)
        self.put(WORKFLOW_PATH, workflow.replace(
            "    runs-on:", "    cache-mode: write-only\n    runs-on:"
        ))
        _, observed, errors = self.observe()
        self.assertFalse(errors)
        self.assertTrue(any("cache access exceeds reviewed grant" in error
                            for error in verify_policy(observed, approved)))

    def test_local_reusable_cannot_exceed_explicit_cache_cap(self):
        self.put(WORKFLOW_PATH, """\
on: pull_request
permissions: {}
cache-mode: read
jobs:
  caller:
    permissions: {}
    uses: ./.github/workflows/reused.yml
""")
        self.put(".github/workflows/reused.yml", WORKFLOW.replace(
            "on: pull_request", "on: workflow_call\ncache-mode: write"
        ))
        _, _, errors = self.observe()
        self.assertTrue(any("exceeds caller's explicit read limit" in error for error in errors))

    def test_external_reusable_from_low_trust_needs_cache_cap(self):
        self.put(WORKFLOW_PATH, """\
on: issue_comment
permissions: {}
jobs:
  caller:
    permissions: {}
    uses: owner/repo/.github/workflows/reused.yml@0123456789abcdef0123456789abcdef01234567
""")
        _, _, errors = self.observe()
        self.assertTrue(any("needs an explicit cache limit" in error for error in errors))

    def test_implicit_permissions_and_mutable_action(self):
        self.put(WORKFLOW_PATH, WORKFLOW.replace("permissions: {}\n", "").replace(
            "run: echo test", "uses: owner/action@v1"
        ))
        _, _, errors = self.observe()
        self.assertTrue(any("permissions must be a mapping" in error for error in errors))
        self.assertTrue(any("immutable SHA" in error for error in errors))

    def test_unregistered_target_event(self):
        self.put(WORKFLOW_PATH, WORKFLOW.replace("pull_request", "pull_request_target"))
        _, _, errors = self.observe()
        self.assertTrue(any("not an approved metadata path" in error for error in errors))

    def test_changes_to_reviewed_target_file(self):
        path = ".github/workflows/driver-api-version.yml"
        definition = WORKFLOW.replace("pull_request", "pull_request_target")
        self.put(path, definition)
        _, approved, errors = self.observe()
        self.assertFalse(errors)
        self.put(path, definition.replace("echo test", "echo updated"))
        _, observed, errors = self.observe()
        self.assertFalse(errors)
        self.assertTrue(any("bytes differ" in error for error in verify_policy(observed, approved)))

    def test_duplicate_key(self):
        with self.assertRaisesRegex(PolicyError, "unique strings"):
            parse_yaml(b"on: push\non: pull_request\n", WORKFLOW_PATH)

    def test_workflow_symlink(self):
        path = self.root / WORKFLOW_PATH
        path.parent.mkdir(parents=True)
        path.symlink_to("../../other.yml")
        with self.assertRaisesRegex(PolicyError, "non-regular workflow input"):
            self.observe()


class ChartTests(LocalRepo):
    def chart_event(self, affected):
        self.put(".github/managed-charts.yaml", 'managed: ["charts/managed/**"]\n')
        self.put("charts/managed/chart.yaml", "base\n")
        base = self.commit()
        self.git("checkout", "-qb", "topic")
        if affected:
            (self.root / "charts/managed/chart.yaml").rename(self.root / "charts/chart.yaml")
        else:
            self.put("charts/other/chart.yaml", "unmanaged\n")
        head = self.commit()
        self.git("checkout", "-q", "master")
        self.git("merge", "-q", "--no-ff", "-m", "Merge fixture", "topic")
        return {"pull_request": {
            "number": 1,
            "base": {"repo": {"full_name": "falcosecurity/charts"}, "ref": "master", "sha": base},
            "head": {"sha": head},
        }}

    def check_with_api(self, event, user, *, stale=False):
        pr = event["pull_request"]
        live = {**pr, "user": user}
        if stale:
            live["base"] = {**pr["base"], "sha": "0" * 40}
        with patch("check_charts.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(live)
            check_pr(self.root, self.git("rev-parse", "HEAD"), event, "fixture")
            self.assertEqual(1, urlopen.call_count)

    def test_rename_out_of_managed_chart(self):
        event = self.chart_event(affected=True)
        with self.assertRaisesRegex(PolicyError, "must be changed in their source"):
            self.check_with_api(event, {"id": 1, "login": "poiana"})
        self.check_with_api(event, {"id": 51138685, "login": "poiana"})

    def test_unmanaged_chart(self):
        self.check_with_api(self.chart_event(affected=False), {"id": 1, "login": "contributor"})

    def test_stale_revision(self):
        with self.assertRaisesRegex(PolicyError, "revision changed"):
            self.check_with_api(self.chart_event(affected=False), {"id": 1, "login": "contributor"}, stale=True)


if __name__ == "__main__":
    unittest.main()
