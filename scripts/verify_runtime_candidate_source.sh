#!/usr/bin/env bash
#
# Check who built a candidate image and from what, before anything trusts it.
#
# The commit must be on main, a release tag must still select it, and the image must
# carry the signature of this repository's release workflow for exactly that commit.
# Run it from a full checkout; the values come from scripts/runtime_candidate_inputs.py.

set -euo pipefail

: "${SOURCE_REVISION:?}" "${SOURCE_REF:?}" "${REFERENCE:?}" "${BUILD_IDENTITY:?}" "${BUILD_TRIGGER:?}"

git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main
if [[ "$SOURCE_REF" != refs/heads/main ]]; then
  # A tag that moved replaces the local one here, and then fails the comparison below.
  git fetch --no-tags origin "+$SOURCE_REF:$SOURCE_REF"
fi
python3 scripts/check_main_ancestry.py \
  --source-revision "$SOURCE_REVISION" --source-ref "$SOURCE_REF"
cosign verify \
  --certificate-identity "$BUILD_IDENTITY" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-repository the-alephain-guild/custos \
  --certificate-github-workflow-ref "$SOURCE_REF" \
  --certificate-github-workflow-trigger "$BUILD_TRIGGER" \
  --certificate-github-workflow-sha "$SOURCE_REVISION" \
  "$REFERENCE" > /dev/null
echo "source and build signature hold for $REFERENCE"
