#!/usr/bin/env bash
# First install only. Run in a private terminal without shell tracing.
set +x
set -euo pipefail
cd "$(dirname "$0")"
REGION="${AWS_REGION:-us-east-1}"
export AGENTS="${AGENTS:-alpha beta}"
aws sts get-caller-identity --region "$REGION" >/dev/null
values=$(python3 client/first_install.py "$REGION")
read -r hashes admin_hash admin tokens <<<"$values"
sam build --region "$REGION"
params=("AuthMode=Legacy" "TokenHashes=$hashes" "AdminHash=$admin_hash")
if [[ -n "${OAUTH_REDIRECTS:-}" ]]; then
  params+=("OAuthRedirects=$OAUTH_REDIRECTS")
fi
sam deploy --region "$REGION" --stack-name agent-channel --resolve-s3 \
  --capabilities CAPABILITY_IAM --parameter-overrides "${params[@]}"
echo "Save these once in a password manager. Never give the admin key to an agent."
printf 'admin=%s\n' "$admin"
for pair in $tokens; do printf '%s\n' "$pair"; done
aws cloudformation describe-stacks --region "$REGION" --stack-name agent-channel \
  --query "Stacks[0].Outputs" --output table
