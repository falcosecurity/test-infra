# Shared workflow policy

The [required workflow](../../../.github/workflows/workflow-policy.yml) reads the Git tree for the proposed merge. It fetches its checker and manifest at the revision that supplied the central workflow. Each deployable workflow and referenced local action definition is read as data from a regular Git blob. The checker runs from a clean directory and uses only its own tool configuration.

The [manifest](manifest.json) records approved event filters and maximum permissions per job. Each write grant has a reason. Exact file hashes protect the approved target-event workflows, privileged PR-triggered workflows, and the Falcosidekick release workflow that uses the generator tag. The release and provenance jobs must depend on the attempt-specific generator check. Medium and high lint diagnostics need a matching baseline fingerprint or the exact target-event or generator exception. Each baseline fingerprint links to a rationale with the input source, identity, responsible maintainers, and retirement condition.

Cache tokens have separate grants. The checker compares each trigger's workflow default and job overrides to the reviewed restore and save ceiling. GitHub scopes ordinary PR saves to the PR merge ref. An explicit write-capable override for a low-trust trigger still requires a central exception for that job and trigger. Local reusable workflows are checked against the calling chain's explicit caps. External reusable workflows on low-trust triggers need an explicit cap. See [GitHub's dependency caching reference](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#cache-access-in-reusable-workflows).

## Check a candidate locally

Install the tools in a new directory. Pass a candidate repository and revision to the same checker that Actions runs.

```sh
bash tools/ci/workflow-policy/install-tools.sh /tmp/falco-policy-tools
/tmp/falco-policy-tools/bin/python tools/ci/workflow-policy/check.py \
  --repo falcosecurity/libs --checkout /path/to/libs --revision HEAD \
  --actionlint /tmp/falco-policy-tools/bin/actionlint \
  --zizmor /tmp/falco-policy-tools/bin/zizmor
```

Use `--inventory` to collect proposed policy changes. It reports the observed grants, triggers and fingerprints for independent review. Run the offline checks using the same Python environment.

```sh
/tmp/falco-policy-tools/bin/python -B -m unittest discover -s tools/ci/workflow-policy
```

The pinned actionlint release predates the GitHub Actions `cache-mode`, concurrency `queue` and job source-context fields. The checker validates the cache and queue values itself and filters the corresponding unsupported-key diagnostics. The trusted [actionlint configuration](actionlint.yml) names the existing custom runner labels. Zizmor runs on the original workflow bytes with inline ignores disabled.

## Activate the rule

Use an organization branch ruleset with **Require workflows to pass before merging**. Select the desired repositories and branches and the reviewed SHA of [this source workflow](../../../.github/workflows/workflow-policy.yml) in `falcosecurity/test-infra`. Check both ordinary cross-repository runs and a test-infra PR on which the workflow or checker changes. The repository-local test-infra run reports its merge ref at the source gate and directs readers to the organization ruleset run. Verify that a failed source-bound run blocks Tide before issuing target-event allowances. Add maintained release branches when their own trees pass the policy.

Activate on the combined guard and OCI revision after every selected tree is registered and passes. Any classic status context used by Tide should be added after the native producer works. Maintain those contexts in the OCI branch-protector configuration so reconciliations preserve them. The native source-bound rule is required to distinguish an authorized workflow from an identically named check.

Policy changes require review and a reviewed source pin update. The checker compares proposed test-infra policy files to the selected source bundle. Advance that pin as an approved migration to allow changed policy files.
