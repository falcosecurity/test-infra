#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Seal OCI Terraform plans for private review and open them for apply.
# Run from the trusted master checkout only. Plaintext plans stay in private,
# per-job directories; only the age-encrypted bundle leaves the job.
set +x
set -euo pipefail
umask 077

AGE_VERSION=v1.3.2
# GitHub release asset digest of age-v1.3.2-linux-amd64.tar.gz (sigsum proof published alongside).
AGE_SHA256=cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10
PLAN_VALIDITY_SECONDS=86400

fail() {
  echo "$1" >&2
  exit 1
}

sha256() {
  sha256sum -- "$1" | awk '{print $1}'
}

validate_session() {
  [[ "${OCI_SESSION_DIR:-}" == "$RUNNER_TEMP"/oci-session.* && -d "$OCI_SESSION_DIR" && ! -L "$OCI_SESSION_DIR" &&
     "${OCI_SESSION_DIR#"$RUNNER_TEMP"/}" =~ ^oci-session\.[[:alnum:]]{8}$ ]] || fail 'Invalid OCI session directory.'
}

validate_plan_dir() {
  [[ "${OCI_PLAN_DIR:-}" == "$RUNNER_TEMP"/oci-plan.* && -d "$OCI_PLAN_DIR" && ! -L "$OCI_PLAN_DIR" &&
     "${OCI_PLAN_DIR#"$RUNNER_TEMP"/}" =~ ^oci-plan\.[[:alnum:]]{8}$ ]] || fail 'Invalid OCI plan directory.'
}

age_bin() {
  [[ -x "${OCI_AGE:-}" ]] || fail 'The pinned age binary is not installed.'
  [[ "$("$OCI_AGE" --version)" == "$AGE_VERSION" ]] || fail 'Unexpected age version.'
}

# install [--with-keygen]: the keygen companion is only for the helper tests.
install_age() {
  [[ $(uname -s) == Linux && $(uname -m) == x86_64 ]] || fail 'The plan tools target the Linux amd64 runner.'
  local dir members=(age/age)
  [[ "${1:-}" == --with-keygen ]] && members+=(age/age-keygen)
  dir=$(mktemp -d "$RUNNER_TEMP/oci-plan-tools.XXXXXXXX")
  curl -q --fail --silent --show-error --location --proto '=https' --retry 3 \
    "https://github.com/FiloSottile/age/releases/download/$AGE_VERSION/age-$AGE_VERSION-linux-amd64.tar.gz" \
    --output "$dir/age.tar.gz"
  echo "$AGE_SHA256  $dir/age.tar.gz" | sha256sum --check --status || fail 'age checksum mismatch.'
  tar -xzf "$dir/age.tar.gz" -C "$dir" --no-same-owner --strip-components=1 "${members[@]}"
  rm -f -- "$dir/age.tar.gz"
  chmod 0755 "$dir" "$dir/age"
  OCI_AGE="$dir/age" age_bin
  echo "OCI_AGE=$dir/age" >> "${GITHUB_ENV:?}"
  if [[ -e "$dir/age-keygen" ]]; then
    echo "OCI_AGE_KEYGEN=$dir/age-keygen" >> "$GITHUB_ENV"
  fi
}

write_recipients() {
  local recipient count=0
  : > "$1"
  for recipient in ${OCI_PLAN_RECIPIENTS:-}; do
    [[ "$recipient" =~ ^age1[02-9ac-hj-np-z]{58}$ ]] || fail 'OCI_PLAN_RECIPIENTS must list age X25519 recipients only.'
    printf '%s\n' "$recipient" >> "$1"
    count=$((count + 1))
  done
  (( count > 0 )) || fail 'OCI_PLAN_RECIPIENTS is not configured.'
}

# seal review|production: encrypt the plan rendered in the session directory.
seal() {
  local kind=$1 bundle out_dir digest plan_sha=null created expires=null
  [[ "$kind" == review || "$kind" == production ]] || fail 'Usage: oci-plan-bundle.sh seal review|production'
  validate_session
  age_bin
  [[ -s "$OCI_SESSION_DIR/text.log" && -s "$OCI_SESSION_DIR/plan" ]] || fail 'No rendered plan to seal.'
  [[ "${LOCK_FILE:-}" == /* && -f "$LOCK_FILE" ]] || fail 'LOCK_FILE must name the planned lock file.'
  [[ "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]{0,18}$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[1-9][0-9]{0,4}$ ]] \
    || fail 'Invalid run identity.'
  bundle="$OCI_SESSION_DIR/bundle"
  mkdir "$bundle"
  cp -- "$OCI_SESSION_DIR/text.log" "$bundle/plan.txt"
  created=$(date -u +%s)
  if [[ "$kind" == production ]]; then
    cp -- "$OCI_SESSION_DIR/plan" "$bundle/plan"
    plan_sha=$(sha256 "$bundle/plan")
    expires=$((created + PLAN_VALIDITY_SECONDS))
    [[ "${STATE_LINEAGE:-}" =~ ^[0-9a-f-]{36}$ && "${STATE_SERIAL:-}" =~ ^[0-9]+$ ]] \
      || fail 'Missing state lineage or serial.'
  fi
  jq -n --arg kind "$kind" --arg repository "$GITHUB_REPOSITORY" \
    --arg source_sha "$SOURCE_SHA" --arg terraform "$TF_VERSION" \
    --arg lock_sha256 "$(sha256 "$LOCK_FILE")" --arg plan_sha256 "$plan_sha" \
    --arg run_id "$GITHUB_RUN_ID" --arg run_attempt "$GITHUB_RUN_ATTEMPT" \
    --arg created "$created" --arg expires "$expires" \
    --arg pull_request "${PR_NUMBER:-}" --arg head_sha "${HEAD_SHA:-}" \
    --arg base_sha "${BASE_SHA:-}" --arg merge_sha "${MERGE_SHA:-}" \
    --arg lineage "${STATE_LINEAGE:-}" --arg serial "${STATE_SERIAL:-}" \
    --arg changes "${PLAN_CHANGES:-}" '
    {schema: "oci-plan-bundle/v1", kind: $kind, repository: $repository,
     source_sha: $source_sha, terraform: $terraform, lock_sha256: $lock_sha256,
     run_id: $run_id, run_attempt: $run_attempt,
     created_at: ($created | tonumber), changes: ($changes == "true")}
    + (if $kind == "production" then
         {plan_sha256: $plan_sha256, expires_at: ($expires | tonumber),
          state: {lineage: $lineage, serial: ($serial | tonumber)}}
       else
         {pull_request: ($pull_request | tonumber), head_sha: $head_sha,
          base_sha: $base_sha, merge_sha: $merge_sha}
       end)' > "$bundle/metadata.json"
  write_recipients "$OCI_SESSION_DIR/recipients"
  if [[ "$kind" == production ]]; then
    tar -C "$bundle" -cf "$OCI_SESSION_DIR/bundle.tar" metadata.json plan plan.txt
  else
    tar -C "$bundle" -cf "$OCI_SESSION_DIR/bundle.tar" metadata.json plan.txt
  fi
  out_dir=$(mktemp -d "$RUNNER_TEMP/oci-plan-artifact.XXXXXXXX")
  "$OCI_AGE" --encrypt --recipients-file "$OCI_SESSION_DIR/recipients" \
    --output "$out_dir/plan.age" "$OCI_SESSION_DIR/bundle.tar"
  rm -rf -- "$bundle" "$OCI_SESSION_DIR/bundle.tar"
  chmod 0755 "$out_dir"
  chmod 0644 "$out_dir/plan.age"
  digest=$(sha256 "$out_dir/plan.age")
  printf 'path=%s\ndigest=sha256:%s\n' "$out_dir/plan.age" "$digest" >> "${GITHUB_OUTPUT:?}"
  if [[ "$kind" == production ]]; then
    printf 'plan_sha256=%s\n' "$plan_sha" >> "$GITHUB_OUTPUT"
    # Backticks are Markdown code spans in the job summary.
    # shellcheck disable=SC2016
    {
      printf '### OCI production plan for review\n\n'
      printf '| Field | Value |\n|---|---|\n'
      printf '| Plan ID | `%s.%s` |\n' "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT"
      printf '| Encrypted bundle digest | `sha256:%s` |\n' "$digest"
      printf '| Saved plan digest | `sha256:%s` |\n' "$plan_sha"
      printf '| Source revision | `%s` |\n' "$SOURCE_SHA"
      printf '| Terraform | `%s` |\n' "$TF_VERSION"
      printf '| Provider lock digest | `sha256:%s` |\n' "$(sha256 "$LOCK_FILE")"
      printf '| State lineage / serial | `%s` / `%s` |\n' "$STATE_LINEAGE" "$STATE_SERIAL"
      printf '| Expires | `%s` |\n\n' "$(date -u -d "@$expires" +%Y-%m-%dT%H:%M:%SZ)"
      printf 'Download the encrypted artifact from this run, verify its digest, decrypt it with your age identity and inspect `plan.txt`. Approve the `oci-terraform-apply` deployment only for this exact plan.\n'
    } >> "${GITHUB_STEP_SUMMARY:?}"
  fi
  echo "Sealed the $kind plan; encrypted digest sha256:$digest."
}

# open <plan.age>: verify and decrypt a production plan before authentication.
open_plan() {
  local input=${1:?Usage: oci-plan-bundle.sh open <plan.age>} dir now
  age_bin
  [[ "${EXPECTED_DIGEST:-}" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Missing expected plan digest.'
  [[ -f "$input" && ! -L "$input" ]] || fail 'The encrypted plan is missing.'
  [[ "sha256:$(sha256 "$input")" == "$EXPECTED_DIGEST" ]] || fail 'The encrypted plan does not match the reviewed digest.'
  [[ "${OCI_PLAN_IDENTITY:-}" =~ ^AGE-SECRET-KEY-1[02-9AC-HJ-NP-Z]{58}$ ]] || fail 'OCI_PLAN_IDENTITY is not configured.'
  [[ "${LOCK_FILE:-}" == /* && -f "$LOCK_FILE" ]] || fail 'LOCK_FILE must name the lock file to apply with.'
  [[ "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]{0,18}$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[1-9][0-9]{0,4}$ ]] \
    || fail 'Invalid run identity.'
  dir=$(mktemp -d "$RUNNER_TEMP/oci-plan.XXXXXXXX")
  echo "OCI_PLAN_DIR=$dir" >> "${GITHUB_ENV:?}"
  printf '%s\n' "$OCI_PLAN_IDENTITY" > "$dir/identity"
  "$OCI_AGE" --decrypt --identity "$dir/identity" --output "$dir/bundle.tar" "$input" \
    || { rm -f -- "$dir/identity"; fail 'The plan cannot be decrypted with the apply identity.'; }
  rm -f -- "$dir/identity"
  [[ "$(tar -tf "$dir/bundle.tar" | LC_ALL=C sort | paste -sd ' ')" == 'metadata.json plan plan.txt' ]] \
    || fail 'Unexpected plan bundle contents.'
  tar -xf "$dir/bundle.tar" -C "$dir" --no-same-owner --no-same-permissions metadata.json plan
  rm -f -- "$dir/bundle.tar"
  [[ -f "$dir/plan" && ! -L "$dir/plan" && -f "$dir/metadata.json" && ! -L "$dir/metadata.json" ]] \
    || fail 'Unexpected plan bundle file types.'
  now=$(date -u +%s)
  jq -e --arg repository "$GITHUB_REPOSITORY" --arg source_sha "$SOURCE_SHA" \
    --arg terraform "$TF_VERSION" --arg lock "$(sha256 "$LOCK_FILE")" \
    --arg plan "$(sha256 "$dir/plan")" --arg run_id "$GITHUB_RUN_ID" \
    --arg run_attempt "$GITHUB_RUN_ATTEMPT" --argjson now "$now" '
    .schema == "oci-plan-bundle/v1" and .kind == "production" and .changes == true
    and .repository == $repository and .source_sha == $source_sha
    and .run_id == $run_id and .run_attempt == $run_attempt
    and .terraform == $terraform and .lock_sha256 == $lock and .plan_sha256 == $plan
    and (.expires_at | type == "number") and .expires_at > $now
    and (.state.lineage | type == "string") and (.state.serial | type == "number")' \
    "$dir/metadata.json" >/dev/null \
    || fail 'The plan is expired or does not match this revision, toolchain or lock; start a new deployment.'
  printf 'lineage=%s\nserial=%s\n' "$(jq -r .state.lineage "$dir/metadata.json")" \
    "$(jq -r .state.serial "$dir/metadata.json")" >> "${GITHUB_OUTPUT:?}"
  echo 'Reviewed production plan verified.'
}

# check-expiry: the opened plan is still valid, immediately before apply.
check_expiry() {
  validate_plan_dir
  jq -e --argjson now "$(date -u +%s)" '.expires_at > $now' "$OCI_PLAN_DIR/metadata.json" >/dev/null \
    || fail 'The reviewed plan expired; start a new deployment.'
  [[ -f "$OCI_PLAN_DIR/plan" && ! -L "$OCI_PLAN_DIR/plan" ]] || fail 'The reviewed plan is missing.'
}

# check-state <state.json> <lineage> <serial>: the plan's prior state is current.
check_state() {
  local state=${1:?} lineage=${2:?} serial=${3:?}
  jq -e --arg lineage "$lineage" --argjson serial "$serial" \
    '.lineage == $lineage and .serial == $serial' "$state" >/dev/null \
    || fail 'The platform state changed after the plan; start a new deployment.'
  echo 'Platform state unchanged since the reviewed plan.'
}

# state-meta <state.json>: print lineage and serial only.
state_meta() {
  local state=${1:?}
  jq -er '.lineage | select(type == "string" and test("^[0-9a-f-]{36}$"))' "$state" \
    | sed 's/^/lineage=/'
  jq -er '.serial | select(type == "number")' "$state" | sed 's/^/serial=/'
}

[[ -n "${RUNNER_TEMP:-}" && -d "$RUNNER_TEMP" ]] || fail 'RUNNER_TEMP is required.'
case "${1:-}" in
  install) install_age "${2:-}" ;;
  seal) seal "${2:-}" ;;
  open) open_plan "${2:-}" ;;
  check-state) check_state "${2:-}" "${3:-}" "${4:-}" ;;
  check-expiry) check_expiry ;;
  state-meta) state_meta "${2:-}" ;;
  cleanup)
    if [[ -n "${OCI_PLAN_DIR:-}" ]]; then
      validate_plan_dir
      rm -rf -- "$OCI_PLAN_DIR"
    fi
    echo 'Private plan files removed.'
    ;;
  *)
    echo 'Usage: oci-plan-bundle.sh install [--with-keygen] | seal review|production | open <plan.age> | check-expiry | check-state <state> <lineage> <serial> | state-meta <state> | cleanup' >&2
    exit 1
    ;;
esac
