#!/bin/sh
# Run from frontend/vendor/ to rebuild the local bundles.
set -eu
vendor=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$vendor/package.json" "$vendor/package-lock.json" "$work/"
cd "$work"
npm ci --ignore-scripts --no-audit --no-fund
cat > graph.js <<'JS'
export * as THREE from "three";
export { default as ForceGraph3D } from "3d-force-graph";
export { default as SpriteText } from "three-spritetext";
JS
cat > firebase.js <<'JS'
export { initializeApp } from "firebase/app";
export { initializeAuth, inMemoryPersistence, browserPopupRedirectResolver, GoogleAuthProvider, signInWithPopup, signOut } from "firebase/auth";
JS
node_modules/.bin/esbuild graph.js firebase.js --bundle --format=esm --minify --target=es2022 --legal-comments=eof --metafile=metadata.json --outdir="$vendor"
node "$vendor/notices.mjs" metadata.json > "$vendor/THIRD_PARTY_NOTICES.txt"
