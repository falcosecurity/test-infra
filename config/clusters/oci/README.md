# Falco Test Infra on OCI

This Terraform stack manages the OCI/OKE infrastructure:

- OKE node pools for the Prow platform, automation jobs, and DriverKit;
- OCIR repositories for `test-infra/*` images;
- OCI Object Storage for Prow logs.

Administrative prerequisites are managed separately in [`bootstrap/`](bootstrap/).

See the [input example](terraform.tfvars.example) and
[backend example](backend.hcl.example) for the configuration format.

## Changes and deployment

Pull requests, including forks, get credential-free checks only:
[`terraform-oci-validate.yml`](../../../.github/workflows/terraform-oci-validate.yml),
called by CI, checks formatting and validates the root module's `*.tf` files
offline with the providers selected by the base lock file. It holds for review
any `.terraform-version` or `.terraform.lock.hcl` change, new provider or
module, JSON configuration or non-regular configuration file. Toolchain and
provider updates stay held until a separately reviewed update path exists.

The privileged [`terraform-oci.yml`](../../../.github/workflows/terraform-oci.yml)
runs its workflow and helpers from master. A PR plan evaluates the reviewed
Terraform of the PR merge commit with the plan identity; a deployment plans and
applies master itself. Each run has one attempt: dispatch a new operation
instead of re-running.

1. **PR plan.** Review the whole diff, including providers, modules, locks and
   helpers. An OWNERS approver other than the author approves the PR head, and
   an approver dispatches `operation=plan` with the PR number and the exact
   head SHA. Only open same-repository PRs to master are planned; promote a
   reviewed fork change to an upstream branch and open a new PR. The plan job
   waits for the `oci-terraform-plan` approval. Plan output never leaves the
   job: only a value-free summary is published, listing changed resources
   by their logical Terraform addresses, with instance keys redacted. The
   summary lists create, update, delete, and replace actions and instance
   counts. The receipt job comments that summary and its digest.
2. **Admission.** An OWNERS approver other than the author and the dispatcher
   reviews the change and the summary, then approves the run's
   `oci-plan-admission` deployment and re-runs the PR's `oci-plan-admission`
   check. The check compares the PR merge tree with master: a platform change
   needs the newest plan request of the current head to be such an approved
   run of the current head, base and merge tree; a privileged workflow,
   helper, gate or ownership change needs the newest `operation=approve` or
   plan request to be approved; a bootstrap change stays held. A new head or
   master change needs a new request. The check decides when it runs: a newer
   request, an expired summary (seven days) or a missing identity refuses the
   next evaluation, but does not re-run the check on its own. To stop a merge,
   or before replacing an admitted plan, a maintainer submits a blocking
   **Request changes** review and confirms the PR reports the block; they
   approve again only after a fresh admission. A Prow `/hold` only keeps the
   PR out of the Tide queue.
3. **Deployment.** A master push, or `operation=deploy` on master, plans that
   exact revision with the plan identity after the `oci-terraform-plan`
   approval and shows the value-free summary in the job summary. If it has
   changes, the apply job waits for an independent `oci-terraform-apply`
   approval of that summary, then re-plans with the apply identity, refuses
   unless the fresh summary is identical, rechecks master and applies its own
   plan. Resource attribute changes can produce the same summary. The
   approval covers the listed addresses, actions, and counts. Terraform plan
   and apply output stays on the runner for the job and is cleaned up there.

Administrative prerequisites, checked by the workflow before every
authentication and before apply: `oci-terraform-plan`, `oci-plan-admission`
and `oci-terraform-apply` have `test-infra-maintainers` as their only required
reviewer, prevent self-review, disallow administrator bypass and deploy only
from the `master` branch rule.
