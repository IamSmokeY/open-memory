#!/usr/bin/env bash
# Build the web app and render project-specific hosting files outside the checkout.
set -euo pipefail
project=${1:?Usage: bash ops/deploy-hosting.sh PROJECT_ID}
if [[ ! $project =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]]; then
  echo "Invalid Firebase project ID" >&2
  exit 2
fi
cd "$(dirname "$0")/.."
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
# The deploy workflow builds the web app before it signs in and says so; run by hand, it is built here.
[[ ${WEB_BUILT:-} == 1 && -d web/out ]] || (cd web && { [[ -d node_modules ]] || npm ci; } && npm run build)
cp -R web/out "$stage/site"
cp frontend/apple-touch-icon.png frontend/icon-*.png frontend/manifest.webmanifest frontend/og-image.png "$stage/site/"
# The pages' own inline start-up scripts are the only inline scripts the policy lets run.
hashes=$(node web/scripts/csp.mjs web/out)
[[ -n $hashes ]] || { echo "No inline script hashes found in web/out" >&2; exit 1; }
sed -e "s/PROJECT_ID.firebaseapp.com/$project.firebaseapp.com/g" -e "s|SCRIPT_HASHES|$hashes|" \
  ops/firebase.json > "$stage/firebase.json"
sed -e "/property=\"og:image\"/i\\
<meta property=\"og:url\" content=\"https://$project.web.app/\">
" -e "s|content=\"/og-image.png\"|content=\"https://$project.web.app/og-image.png\"|" \
  web/out/legacy/index.html > "$stage/site/legacy/index.html"
# The app's own pages get the same preview picture and address for links shared to them.
og="<meta property=\"og:title\" content=\"Open Memory\"><meta property=\"og:image\" content=\"https://$project.web.app/og-image.png\"><meta property=\"og:url\" content=\"https://$project.web.app/\">"
sed -i -e "s|</head>|$og</head>|" "$stage/site/index.html"
if [[ ${2:-} == --stage-only ]]; then # for checking the result without deploying
  trap - EXIT
  echo "$stage"
  exit 0
fi
(cd "$stage" && firebase deploy --only hosting --project "$project")
