#!/bin/bash
set -euo pipefail

FLAGS=()
if [[ "${DRY_RUN}" == "true" ]]; then
  FLAGS+=("--dry-run")
fi
git rev-parse --git-dir
npm install
npx semantic-release "${FLAGS[@]}"
