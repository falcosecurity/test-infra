#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the complete chart PR tree diff against its trusted base mapping."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.request import Request, urlopen

from check import GitTree, PolicyError, parse_yaml

CHARTS_REPO = "falcosecurity/charts"
POIANA_ID = 51138685
SHA = re.compile(r"[0-9a-f]{40}")
MANAGED_PATH = re.compile(r"(charts/[a-z0-9][a-z0-9-]*/)[*][*]")


def managed_prefixes(base):
    mapping = parse_yaml(base.read(".github/managed-charts.yaml"), ".github/managed-charts.yaml")
    prefixes = {}
    for name, paths in sorted(mapping.items()):
        if not isinstance(paths, list) or not paths:
            raise PolicyError(f"managed chart {name!r} must declare paths")
        for path in paths:
            match = MANAGED_PATH.fullmatch(path) if isinstance(path, str) else None
            if not match:
                raise PolicyError(f"unsupported managed chart path {path!r}")
            prefixes[match.group(1)] = name
    if not prefixes:
        raise PolicyError("empty managed-chart mapping")
    return prefixes


def changed_charts(base, candidate):
    prefixes = managed_prefixes(base)
    # Treat renames as a deletion and an addition to check both paths.
    files = candidate.git("diff", "--no-ext-diff", "--no-renames", "--name-only",
                          "-z", base.revision, candidate.revision, "--").split(b"\0")
    return sorted({name for prefix, name in prefixes.items()
                   if any(path.startswith(prefix.encode()) for path in files)})


def check_pr(checkout, revision, event, token):
    pr = event["pull_request"]
    number, base_sha, head_sha = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    if type(number) is not int or number <= 0 or not all(
        SHA.fullmatch(sha) for sha in (revision, base_sha, head_sha)
    ):
        raise PolicyError("invalid PR event revision")
    if pr["base"]["repo"]["full_name"] != CHARTS_REPO or pr["base"]["ref"] != "master":
        raise PolicyError("managed chart check requires a PR to charts master")
    base = GitTree(checkout, base_sha)
    candidate = GitTree(checkout, revision)
    parents = candidate.git("show", "-s", "--format=%P", candidate.revision).decode().split()
    if parents != [base_sha, head_sha]:
        raise PolicyError("candidate merge parents do not match the PR event")
    affected = changed_charts(base, candidate)

    request = Request(f"https://api.github.com/repos/{CHARTS_REPO}/pulls/{number}",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    with urlopen(request, timeout=20) as response:
        live = json.load(response)
    if (live["head"]["sha"], live["base"]["sha"], live["base"]["ref"]) != (head_sha, base_sha, "master"):
        raise PolicyError("PR revision changed during the managed chart check")
    user = live["user"]
    if affected and (user["id"], user["login"]) != (POIANA_ID, "poiana"):
        raise PolicyError(f"managed charts must be changed in their source repositories: {affected}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        check_pr(args.checkout, args.revision, event, os.environ["GH_TOKEN"])
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print("managed-chart-policy: " + json.dumps(str(error)))
        return 1
    print("managed-chart-policy: passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
