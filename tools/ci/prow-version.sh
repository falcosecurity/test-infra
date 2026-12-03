# SPDX-License-Identifier: Apache-2.0
# Shared OCI release pins for manifest and Prow configuration validation.
prow_version=v20261203-fa643d884
prow_commit=fa643d884f728be7ff9b4bd1ac37d98599ad8035
checkconfig_image="us-docker.pkg.dev/k8s-infra-prow/images/checkconfig:v20261203-fa643d884@sha256:cc0e566818fc191ffa8fb08e6c45b61c6c5587ef4f6e79d5e59e492a5e15d354"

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
