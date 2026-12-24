# SPDX-License-Identifier: Apache-2.0
# Shared OCI release pins for manifest and Prow configuration validation.
prow_version=v20261223-e1781e344
prow_commit=e1781e34452a5eb3e798e18064908a5e00849fde
checkconfig_image="us-docker.pkg.dev/k8s-infra-prow/images/checkconfig:v20261223-e1781e344@sha256:cca2c0f09fa6b27df6d7c42437be87902efcb3c9f2e63ad0ec5e05fb8e404711"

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
