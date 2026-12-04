#!/usr/bin/env bash
# Render project-specific hosting files outside the checkout.
set -euo pipefail
project=${1:?Usage: bash ops/deploy-hosting.sh PROJECT_ID}
if [[ ! $project =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]]; then
  echo "Invalid Firebase project ID" >&2
  exit 2
fi
cd "$(dirname "$0")/.."
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cp -R frontend "$stage/"
sed "s/PROJECT_ID.firebaseapp.com/$project.firebaseapp.com/g" ops/firebase.json > "$stage/firebase.json"
sed -e "/property=\"og:image\"/i\\
<meta property=\"og:url\" content=\"https://$project.web.app/\">
" -e "s|content=\"/og-image.png\"|content=\"https://$project.web.app/og-image.png\"|" \
  frontend/index.html > "$stage/frontend/index.html"
(cd "$stage" && firebase deploy --only hosting --project "$project")
