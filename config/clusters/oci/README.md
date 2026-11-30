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
called by CI, checks formatting and validates offline with the providers
selected by the base lock file. A change to `.terraform-version`,
`.terraform.lock.hcl`, a provider or a module needs maintainer review.

The privileged [`terraform-oci.yml`](../../../.github/workflows/terraform-oci.yml)
runs master code only:

1. **PR plan.** Review the whole diff, including providers, modules, locks and
   helpers. An OWNERS approver other than the author approves the PR head, and
   an approver dispatches `operation=plan` with the PR number and the exact
   head SHA. Only open same-repository PRs to master are planned; promote a
   reviewed fork change to an upstream branch and open a new PR. The plan job
   waits for the `oci-terraform-plan` approval, encrypts its output and the
   receipt job comments the run, attempt and encrypted plan digest.
2. **Plan approval.** An OWNERS approver other than the author downloads the
   encrypted artifact, checks its digest, decrypts and inspects the plan, then
   approves the PR head with the `oci-plan-approved: run=... attempt=...
   digest=sha256:...` line from the receipt and re-runs the
   `oci-plan-admission` check. A new head, a master change, a newer plan run
   or a rerun requires a new plan and approval. Bootstrap changes stay held.
3. **Deployment.** A master push, or `operation=deploy` on master, plans that
   exact revision with the plan identity after the `oci-terraform-plan`
   approval. If it has changes, the apply job waits for an independent
   `oci-terraform-apply` approval of that encrypted plan: its digest, source
   revision, lock, Terraform version and state lineage/serial are in the job
   summary. It applies only that saved plan, within 24 hours, and refuses a
   changed master, state, toolchain or lock.

Check and read an encrypted plan locally:

```sh
sha256sum plan.age   # compare with the receipt or the job summary
age --decrypt --identity ~/.config/falco-oci-plan.key --output plan.tar plan.age
tar -xOf plan.tar plan.txt | less
```

Administrative prerequisites, checked by the workflow before every
authentication:

- `oci-terraform-plan` and `oci-terraform-apply` require reviewers, prevent
  self-review, disallow administrator bypass and deploy only from `master`.
- The `OCI_PLAN_RECIPIENTS` variable of `oci-terraform-plan` lists the age
  recipients of the plan reviewers and of the apply key.
- The `OCI_PLAN_IDENTITY` secret of `oci-terraform-apply` holds the apply key.
