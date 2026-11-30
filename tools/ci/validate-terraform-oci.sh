#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Credential-free validation of the OCI platform Terraform for pull requests.
# Providers are installed only as selected by the trusted base lock file.
# Toolchain, lock, provider and module changes, JSON configuration and
# non-regular configuration files are held for maintainer review.
set -euo pipefail
base=${1:?Usage: validate-terraform-oci.sh <trusted-base-revision>}
repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"
stack=config/clusters/oci
base_sha=$(git rev-parse --verify --end-of-options "$base^{commit}")
head_sha=$(git rev-parse --verify 'HEAD^{commit}')

work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/oci-validate.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
export CHECKPOINT_DISABLE=1 TF_IN_AUTOMATION=1 TF_INPUT=0
export TF_CLI_CONFIG_FILE="$work/terraformrc"
: > "$TF_CLI_CONFIG_FILE"
unset TF_PLUGIN_CACHE_DIR TF_DATA_DIR

status=0
hold() {
  echo "::error file=$1::$2"
  status=1
}

# stage <revision> <dir>: copy the root module's *.tf as regular Git blobs only.
stage() {
  local revision=$1 dir=$2 meta mode type object path
  mkdir "$dir"
  while IFS=$'\t' read -r -d '' meta path; do
    read -r mode type object <<< "$meta"
    case "$path" in
      *.tf.json)
        hold "$path" 'JSON Terraform configuration is not validated here; a test-infra maintainer must review it.'
        ;;
      *.tf)
        if [[ "$type" != blob || "$mode" != 100644 ]]; then
          hold "$path" 'Terraform configuration must be a regular file.'
        else
          git cat-file blob "$object" > "$dir/${path##*/}"
        fi
        ;;
    esac
  done < <(git ls-tree -z "$revision" -- "$stack/")
  git cat-file blob "$revision:$stack/.terraform.lock.hcl" > "$dir/.terraform.lock.hcl"
}

terraform fmt -check -recursive "$stack" || {
  echo "::error::Run 'terraform fmt -recursive $stack'."
  status=1
}

# Dependency updates stay held until a separately reviewed update path exists.
for file in .terraform-version .terraform.lock.hcl; do
  if ! git diff --quiet "$base_sha" "$head_sha" -- "$stack/$file"; then
    hold "$stack/$file" "$file changed. Toolchain and provider updates are held for a separately reviewed update; validation uses the trusted base selection."
  fi
done

# Mirror the providers selected by the base configuration and lock only;
# the candidate init verifies each package against the base lock checksums.
stage "$base_sha" "$work/base"
terraform -chdir="$work/base" providers mirror "$work/mirror" >/dev/null

# Validate the candidate offline: no registry, no module downloads, no backend.
# The scratch lock copy may only gain this runner's local checksum.
stage "$head_sha" "$work/candidate"
cp -- "$work/base/.terraform.lock.hcl" "$work/candidate/.terraform.lock.hcl"
if ! terraform -chdir="$work/candidate" init -backend=false -get=false -input=false \
    -plugin-dir="$work/mirror" -no-color; then
  echo '::error::The candidate needs a provider, provider version or module outside the trusted base lock. A test-infra maintainer must review the new dependency.'
  exit 1
fi
terraform -chdir="$work/candidate" validate -no-color
exit "$status"
