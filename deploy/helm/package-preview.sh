#!/usr/bin/env bash
# Run from the component repository root. Only step outputs go to stdout.
set -euo pipefail
ref=${1:?expected a full branch ref}
sha=${2:?expected a commit SHA}
run=${3:?expected the workflow run number}
dest=${4:?expected an output directory}
name=llm-autotune
chart=deploy/helm/$name

[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "Expected a full commit SHA" >&2; exit 1; }
version=$(bash deploy/helm/preview-version.sh "$ref" "$run")
archive="$name-$version.tgz"
mkdir -p "$dest"
helm lint "$chart" >&2
helm package "$chart" --version "$version" --app-version "$version" --destination "$dest" >&2
cd "$dest"
helm lint "$archive" >&2
# Check the actual package, including init containers and Helm hooks. Do not
# print or upload the rendered manifest because it contains generated Secrets.
images=$(helm template preview "$archive" | awk '$1 == "image:" { gsub(/"/, "", $2); print $2 }' | sort -u)
for part in backend frontend; do
  repository="docker.io/4pdosc/$name-$part"
  actual=$(awk -F: -v repo="$repository" '$1 == repo' <<< "$images")
  if [[ "$actual" != "$repository:$version" ]]; then
    echo "Preview must use the chart version for $repository" >&2
    exit 1
  fi
done
sha256sum "$archive" > "$archive.sha256"
printf 'version=%s\narchive=%s\n' "$version" "$archive"
