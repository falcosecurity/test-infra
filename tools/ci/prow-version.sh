# SPDX-License-Identifier: Apache-2.0
# Shared OCI release pins for manifest and Prow configuration validation.
prow_version=v20261214-b8e11f064
prow_commit=b8e11f0643240639bdc942403f5d62697f68188d
checkconfig_image="us-docker.pkg.dev/k8s-infra-prow/images/checkconfig:v20261214-b8e11f064@sha256:4e9616a5c95042c0d1ec242094a6e6902ec6d9c8b755226f365b7cae99ebdb7f"

assert_prow_version() {
  local images image
  images=$(git grep -hoE "us-docker\.pkg\.dev/k8s-infra-prow/images/[a-z0-9-]+:[^[:space:]\"']+" \
    -- 'config/prow/oci/*.yaml' 'config/jobs/oci/*.yaml') || return 1
  for image in $images "$checkconfig_image"; do
    [[ "$image" =~ ^us-docker\.pkg\.dev/k8s-infra-prow/images/[a-z0-9-]+:$prow_version@sha256:[a-f0-9]{64}$ ]] || {
      echo 'OCI Prow images and validation pins must use one digest-pinned release.' >&2
      return 1
    }
  done
}
