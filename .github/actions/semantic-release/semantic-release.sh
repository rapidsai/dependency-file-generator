#!/bin/bash
set -euo pipefail

FLAGS=()
if [[ "${DRY_RUN}" == "true" ]]; then
  FLAGS+=("--dry-run")
fi
git config --global --add safe.directory "${GITHUB_WORKSPACE}"
git rev-parse --git-dir
npm install
npx semantic-release "${FLAGS[@]}"
