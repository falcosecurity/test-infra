#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set +x
set -euo pipefail

fail() {
  echo "$1" >&2
  exit 1
}

helper="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/oci_plan.py"
[[ "${GITHUB_REPOSITORY:-}" == falcosecurity/test-infra && "${GITHUB_REF:-}" == refs/heads/master &&
   "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]] || fail 'OCI Terraform runs only from upstream master.'
# One attempt per run: approvals and plans belong to that attempt only.
[[ "${GITHUB_RUN_ATTEMPT:-}" == 1 ]] \
  || fail 'Re-runs are not supported; dispatch a new operation=plan or operation=deploy.'

check_deployment() {
  [[ -z "${PR_NUMBER:-}" && -z "${REVIEWED_SHA:-}" ]] \
    || fail 'A deployment uses trusted master only; leave the PR inputs empty.'
  python3 -I -B "$helper" deploy-check --repo "$GITHUB_REPOSITORY" --trusted-sha "$GITHUB_SHA"
}

check_request() {
  local op=$1
  shift
  python3 -I -B "$helper" dispatch-check --repo "$GITHUB_REPOSITORY" --operation "$op" \
    --pr "${PR_NUMBER:-}" --head "${REVIEWED_SHA:-}" \
    --trusted-sha "$GITHUB_SHA" --actor "${GITHUB_TRIGGERING_ACTOR:-}" "$@"
}

operation() {
  case "${GITHUB_EVENT_NAME:-}:${OPERATION:-}" in
    push:|workflow_dispatch:deploy) echo deploy ;;
    workflow_dispatch:plan) echo plan ;;
    workflow_dispatch:approve) echo approve ;;
    *) fail 'OCI Terraform accepts a master push, operation=deploy, or a reviewed operation=plan or approve only.' ;;
  esac
}

# Recheck immediately before authentication and before issuing a result. It
# reads only the API and its own trusted directory, never the working tree.
if [[ "${1:-}" == recheck ]]; then
  op=$(operation)
  case "$op" in
    deploy) check_deployment ;;
    plan|approve) check_request "$op" --base "${BASE_SHA:-}" --merge "${MERGE_SHA:-}" --tree "${MERGE_TREE:-}" ;;
  esac
  exit 0
fi

# The preflight runs in the checkout of the triggering master revision.
trusted_ref=$(git rev-parse HEAD)
[[ "$trusted_ref" == "$GITHUB_SHA" ]] || fail 'The trusted checkout is not the triggering revision.'
version=$(tr -d '\n\r' < config/clusters/oci/.terraform-version)
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail 'Invalid trusted Terraform version.'

for required in OCI_OIDC_DOMAIN_URL OCI_OIDC_CLIENT_ID OCI_TENANCY_OCID STATE_BACKEND; do
  [[ -n "${!required:-}" ]] || fail "Missing OCI Terraform prerequisite: $required"
done
[[ "$OCI_TENANCY_OCID" =~ ^ocid1\.tenancy\.[a-z0-9.]+$ ]] || fail 'Invalid OCI tenancy OCID.'

jq -e 'type == "object" and (keys == ["bucket","key","namespace","region"])
  and all(.[]; type == "string" and length > 0)
  and .region == "eu-frankfurt-1"' <<< "$STATE_BACKEND" >/dev/null 2>&1 \
  || fail 'Invalid OCI Terraform backend configuration.'

op=$(operation)
case "$op" in
  deploy) check_deployment ;;
  plan|approve) check_request "$op" ;;
esac
printf 'operation=%s\nterraform=%s\ntrusted_ref=%s\n' "$op" "$version" "$trusted_ref" >> "${GITHUB_OUTPUT:?}"
