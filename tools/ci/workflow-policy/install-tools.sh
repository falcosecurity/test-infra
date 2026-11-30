#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

destination=${1:?expected a new tools directory}
source_dir=$(dirname -- "${BASH_SOURCE[0]}")
case "$(uname -m)" in
  x86_64)
    arch=amd64
    checksum=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
    ;;
  aarch64)
    arch=arm64
    checksum=325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6
    ;;
  *)
    echo 'Unsupported workflow-policy runner architecture' >&2
    exit 1
    ;;
esac

mkdir "$destination"
python3 -m venv "$destination"
"$destination/bin/python" -m pip --isolated install --disable-pip-version-check \
  --require-hashes --only-binary=:all: --no-deps --index-url https://pypi.org/simple \
  -r "$source_dir/requirements.txt"
archive=actionlint_1.7.12_linux_${arch}.tar.gz
curl -fsSL --proto '=https' --retry 2 \
  "https://github.com/rhysd/actionlint/releases/download/v1.7.12/$archive" \
  -o "$destination/$archive"
printf '%s  %s\n' "$checksum" "$destination/$archive" | sha256sum -c
tar -xzf "$destination/$archive" -C "$destination/bin" actionlint
