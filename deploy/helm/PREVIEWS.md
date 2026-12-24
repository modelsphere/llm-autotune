# Versioned Helm previews

A push to `poc/campaign` or `develop` in `modelsphere/llm-autotune` runs
[Preview chart](../../.github/workflows/preview-chart.yml). Choose a
[prerelease](https://github.com/modelsphere/llm-autotune/releases) starting
with `chart-`. The release notes include a direct `helm pull` URL.

| Branch | Example chart version | Image tag and packaged appVersion |
| --- | --- | --- |
| `poc/campaign` | `0.4.1-poc.42` | Same as chart version |
| `develop` | `0.5.0-dev.43` | Same as chart version |

The [version script](preview-version.sh) defines each channel. The suffix is the workflow
run number in this repository. Bench and AutoTune advance independently.
Record both versions after testing a pair together.

## Install a specific build

List available versions, then set `VERSION` to an exact value from the list.

```bash
gh release list -R modelsphere/llm-autotune --exclude-drafts --limit 100 \
  --json tagName,isPrerelease \
  --jq '.[] | select(.isPrerelease) | .tagName | select(startswith("chart-")) | ltrimstr("chart-")'
```

Use a fresh directory and the values for the target environment from the
[deployment guide](../../docs/deploying.md). Keep application image tags
empty to use the published preview version. Remove previous tag overrides on upgrade.

```bash
set -e
: "${VERSION:?select a published chart version}" "${VALUES:?path to a values file}" "${NAMESPACE:?}"
archive="llm-autotune-$VERSION.tgz"
gh release download "chart-$VERSION" -R modelsphere/llm-autotune --pattern "$archive*"
sha256sum -c "$archive.sha256"
helm show chart "./$archive"
helm upgrade --install llm-autotune "./$archive" -n "$NAMESPACE" --create-namespace \
  --wait --timeout 15m -f "$VALUES"
helm test llm-autotune -n "$NAMESPACE" --timeout 5m
```

## Maintain the workflow

- Keep the workflow and [packaging script](package-preview.sh) on each target
  branch. A push works on that branch. GitHub's manual dispatch also requires
  the workflow on the default branch. Restrict pushes to trusted maintainers.
- [E2E images](../../.github/workflows/e2e-images.yml) uses the existing
  `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` secrets for amd64 and arm64.
  It reuses existing SHA tags and verifies that both tags share a digest. Once the manifests are available, Helm packages
  and renders that commit and checks both application images. Only the
  publishing job needs `contents: write` for the repository token.
- A rerun checks the existing prerelease, commit, checksum and chart metadata.
  Investigate partial uploads or mismatches. A fresh run has a new number.
  Keep the referenced SHA images available as long as a preview is in use.
- Pull requests changing the workflow or chart run packaging checks without
  publishing. To test locally, run this from a clean repository root with
  Helm 3.17.0 and Bash. The command only writes local files.

```bash
bash deploy/helm/package-preview.sh refs/heads/poc/campaign "$(git rev-parse HEAD)" 1 "$(mktemp -d)"
```

## Stable releases

The [version tag workflow](../../.github/workflows/release.yml) handles
`v*` images. Preview tags leave Docker Hub's `latest` and GitHub's Latest
release unchanged. The [central Helm repository](https://modelsphere.github.io/helm-charts)
serves stable charts. Preview assets are available through GitHub Releases
and are absent from its `helm search repo` results.

To promote a tested change, review it on the stable branch, set the source
chart's `appVersion` to the intended image version and publish the matching
`vX.Y.Z` tag. Verify the images, then update the chart in
[modelsphere/helm-charts](https://github.com/modelsphere/helm-charts) with
a fresh chart version and the intended `appVersion`. Verify the published
index and rendered image tags before upgrading.
