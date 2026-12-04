#!/usr/bin/env bash
# Roll the agent back: point ECR :latest at an earlier image, redeploy App Runner, smoke test.
#
#   scripts/rollback.sh                # back to :previous (the image live before the last build)
#   scripts/rollback.sh 3f2c1ab...     # back to a specific build tag (git sha, or manual-<timestamp>)
#   scripts/rollback.sh sha256:ab12... # back to an exact image digest (the deploy workflow uses this)
#
# List candidate tags:
#   aws ecr describe-images --repository-name pln-social-agent \
#     --query 'reverse(sort_by(imageDetails,&imagePushedAt))[:15].[imagePushedAt,imageTags]' --output table
#
# Env: AWS_REGION (us-east-1), REPO_NAME (pln-social-agent), SERVICE_ARN, SERVICE_URL, SKIP_SMOKE=1.
set -euo pipefail

TAG="${1:-previous}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
REPO_NAME="${REPO_NAME:-pln-social-agent}"
SERVICE_URL="${SERVICE_URL:-https://mrcgdq8d2e.us-east-1.awsapprunner.com}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf -- "$TMP"' EXIT

if [ "$TAG" = "latest" ]; then
  echo "rollback target must not be 'latest'" >&2
  exit 2
fi
case "$TAG" in
  sha256:*) TARGET_ID="imageDigest=$TAG" ;;
  *) TARGET_ID="imageTag=$TAG" ;;
esac
if ! [[ "$TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$ ]]; then
  echo "invalid tag or digest: $TAG" >&2
  exit 2
fi

digest() {
  aws ecr describe-images --repository-name "$REPO_NAME" --image-ids "$1" \
    --query 'imageDetails[0].imageDigest' --output text
}

target=$(digest "$TARGET_ID")    # fails loudly if the tag / digest does not exist
current=$(digest imageTag=latest 2>/dev/null || echo none)
echo "rollback: :latest $current -> :$TAG $target"

if [ "$current" = "$target" ]; then
  echo ":latest already points at :$TAG; redeploying anyway"
else
  # Write the manifest byte-for-byte (text output would add a newline and change the digest).
  aws ecr batch-get-image --repository-name "$REPO_NAME" --image-ids "$TARGET_ID" \
    --query 'images[0].[imageManifest,imageManifestMediaType]' --output json > "$TMP/image.json"
  media_type=$(python3 - "$TMP" <<'PY'
import json, sys
manifest, media_type = json.load(open(f"{sys.argv[1]}/image.json"))
open(f"{sys.argv[1]}/manifest.json", "w").write(manifest)
print(media_type)
PY
)
  aws ecr put-image --repository-name "$REPO_NAME" --image-tag latest \
    --image-manifest "file://$TMP/manifest.json" --image-manifest-media-type "$media_type" > /dev/null
  echo ":latest now -> $target"
fi

"$HERE/apprunner_deploy.sh"

if [ "${SKIP_SMOKE:-}" = "1" ]; then
  echo "smoke skipped (SKIP_SMOKE=1)"
else
  python3 "$HERE/smoke.py" "$SERVICE_URL"
fi
echo "rollback to :$TAG ($target) complete"
