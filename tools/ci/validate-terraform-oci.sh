#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Credential-free validation of the OCI platform Terraform for pull requests.
# Providers are installed only as selected by the trusted base lock file;
# toolchain, provider and module changes are reported for maintainer review.
set -euo pipefail
base=${1:?Usage: validate-terraform-oci.sh <trusted-base-revision>}
repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"
stack=config/clusters/oci
base_sha=$(git rev-parse --verify --end-of-options "$base^{commit}")

work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/oci-validate.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
export CHECKPOINT_DISABLE=1 TF_IN_AUTOMATION=1 TF_INPUT=0
export TF_CLI_CONFIG_FILE="$work/terraformrc"
: > "$TF_CLI_CONFIG_FILE"
unset TF_PLUGIN_CACHE_DIR TF_DATA_DIR

status=0
terraform fmt -check -recursive "$stack" || {
  echo "::error::Run 'terraform fmt -recursive $stack'."
  status=1
}

for file in .terraform-version .terraform.lock.hcl; do
  if ! git diff --quiet "$base_sha" HEAD -- "$stack/$file"; then
    echo "::error file=$stack/$file::$file changed. A test-infra maintainer must review the toolchain or provider change; validation uses the trusted base selection."
    status=1
  fi
done

# Mirror the providers selected by the base configuration and lock only;
# the candidate init verifies each package against the base lock checksums.
mkdir "$work/base" "$work/candidate"
while IFS= read -r -d '' path; do
  git show "$base_sha:$path" > "$work/base/${path##*/}"
done < <(git ls-tree -z --name-only "$base_sha" -- "$stack/" | grep -z '\.tf$')
git show "$base_sha:$stack/.terraform.lock.hcl" > "$work/base/.terraform.lock.hcl"
terraform -chdir="$work/base" providers mirror "$work/mirror" >/dev/null

# Validate the candidate offline: no registry, no module downloads, no backend.
# Packages are verified against the base lock's registry checksums; the
# scratch lock copy may only gain this runner's local checksum.
cp -- "$stack"/*.tf "$work/candidate/"
cp -- "$work/base/.terraform.lock.hcl" "$work/candidate/"
if ! terraform -chdir="$work/candidate" init -backend=false -get=false -input=false \
    -plugin-dir="$work/mirror" -no-color; then
  echo '::error::The candidate needs a provider, provider version or module outside the trusted base lock. A test-infra maintainer must review the new dependency.'
  exit 1
fi
terraform -chdir="$work/candidate" validate -no-color
exit "$status"
