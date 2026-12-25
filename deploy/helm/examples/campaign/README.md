# Campaign deployment with Helm

[中文开发部署手册](../../../../docs/helm-install.zh-CN.md) covers a pinned
one-card installation, Pod capacity checks, credential rotation and teardown.
The paired Bench example enables a dedicated drain Job on uninstall. It needs
namespaced RBAC and network access to the Kubernetes API.

Use sibling `llm-bench` and `llm-autotune` checkouts of `poc/campaign`.
Run commands from their common parent. Use a dedicated Kubernetes context,
a default RWO StorageClass, working cluster DNS and image access. Keep the
release names and namespace below or update the URLs and Secret references in
both values files. The examples disable shared run logs and GPU cluster
registration. The acceptance checks need no GPU.

## Install published previews

Use the [preview guide](../../PREVIEWS.md) to list builds in each repository.
Set `BENCH_VERSION` and `AUTOTUNE_VERSION` to the two chart versions you
want to test, omitting the `chart-` tag prefix. Record the pair. Refer to
[Optional Console keys](#optional-console-keys) before installation if needed.
Use the values files from the selected AutoTune revision. Remove any previous
application image tag overrides so each package selects its own version.

```bash
set -e
: "${BENCH_VERSION:?}" "${AUTOTUNE_VERSION:?}"
examples=llm-autotune/deploy/helm/examples/campaign
packages=$(mktemp -d)
for component in llm-bench llm-autotune; do
  version=$BENCH_VERSION
  if [ "$component" = llm-autotune ]; then version=$AUTOTUNE_VERSION; fi
  archive="$component-$version.tgz"
  gh release download "chart-$version" -R "modelsphere/$component" \
    --pattern "$archive*" --dir "$packages"
  (cd "$packages" && sha256sum -c "$archive.sha256")
done
helm upgrade --install llm-bench "$packages/llm-bench-$BENCH_VERSION.tgz" \
  -n tuning --create-namespace --wait --timeout 15m -f "$examples/llm-bench.values.yaml"
helm test llm-bench -n tuning --timeout 5m
helm upgrade --install llm-autotune "$packages/llm-autotune-$AUTOTUNE_VERSION.tgz" \
  -n tuning --wait --timeout 15m -f "$examples/llm-autotune.values.yaml"
helm test llm-autotune -n tuning --timeout 5m
```

## Build and install from source

Build the images from these checkouts or use the matching CI images. Supply
`REGISTRY` (including any project prefix), `BENCH_BACKEND_TAG`,
`BENCH_FRONTEND_TAG` and `AUTOTUNE_TAG` in the shell. Use immutable tags.
Both source Charts still advertise 0.3.0. Their default tags do not identify
this branch. Set `imagePullSecrets` on LLMBench and `image.pullSecrets` on
AutoTune for a private registry.

```bash
set -e
: "${REGISTRY:?}" "${BENCH_BACKEND_TAG:?}" "${BENCH_FRONTEND_TAG:?}" "${AUTOTUNE_TAG:?}"
examples=llm-autotune/deploy/helm/examples/campaign
helm upgrade --install llm-bench llm-bench/deploy/helm/llm-bench \
  -n tuning --create-namespace --wait --timeout 15m \
  -f "$examples/llm-bench.values.yaml" \
  --set-string image.backend.repository="$REGISTRY/llm-bench-backend" \
  --set-string image.backend.tag="$BENCH_BACKEND_TAG" \
  --set-string image.frontend.repository="$REGISTRY/llm-bench-frontend" \
  --set-string image.frontend.tag="$BENCH_FRONTEND_TAG"
helm test llm-bench -n tuning --timeout 5m
kubectl -n tuning logs job/llm-bench-test
helm upgrade --install llm-autotune llm-autotune/deploy/helm/llm-autotune \
  -n tuning --wait --timeout 15m -f "$examples/llm-autotune.values.yaml" \
  --set-string image.registry="$REGISTRY" --set-string image.tag="$AUTOTUNE_TAG"
helm test llm-autotune -n tuning --timeout 5m
kubectl -n tuning logs job/llm-autotune-test
```

LLMBench generates the integration key in `llm-bench/SERVICE_API_KEY` and
registers its hash. AutoTune reads it directly. To bring an existing key,
set `secrets.serviceApiKeySecret` on LLMBench and `llmbench.apiKeySecret`
on AutoTune to the same `{name: bench-integration, key: bench-key}`. The
Secret must already exist in `tuning`. Use a random `llmb_` key with at least
32 random characters after the prefix. After changing its value in place,
upgrade Bench, restart AutoTune API and worker, test, then revoke the prior
key. The integration credential belongs to AutoTune's service account. Keep
Console credentials separate.

For AutoTune's bundled PostgreSQL, `postgresql.existingSecret` can name
a Secret with `POSTGRES_PASSWORD`. The server and clients use this value.
Changing a Secret does not change the password in an initialized database.

## Optional Console keys

For a fresh installation, create the two Secrets before running the install
commands above. Include the corresponding block below in each values file.
With `createUser: true` the seed Job creates a missing ordinary user and
discards the random password. If the name already exists it must belong
to an ordinary user. Existing passwords and roles are preserved. Omit
`createUser` or set it to false to require an existing account.

```yaml
# On AutoTune
consoleApiKey:
  createUser: true
  username: pocproxy
  existingSecret: autotune-console-proxy
  key: AUTOTUNE_TOKEN
```

```yaml
# On LLMBench
consoleApiKey:
  createUser: true
  username: pocreader
  existingSecret: autotune-llmbench-read
  key: LLMBENCH_READ_API_KEY
```

Create the Secrets in the releases' namespace using the secret manager. Assign
a different random key to each account. AutoTune accepts the format produced
by `app.core.apikeys.mint()`, with `atk_`, eight lowercase hex digits, an
underscore and a URL-safe secret from 32 random bytes. Bench uses `llmb_`
plus a URL-safe secret from 32 random bytes. Store the raw strings without a
Bearer prefix or trailing newline. Do not put the keys into values files.
If the Console proxy lives in another namespace, use the secret manager to
make the same credential available there.

The post-install/post-upgrade Job registers the credential hash. A missing
required account, malformed key or conflicting owner fails initialization. `helm test`
checks the actual username from both APIs. Grant the proxy only the access
its account needs. This reference does not set up the proxies or change
their authorization behavior.

A new key is additive by default. Upgrade the server first, check the new credential,
update the consumer and explicitly revoke the old key. Remove all obsolete
Secret references before the next upgrade. Disabling this option stops
seeding and leaves the registered key in place. To retire a specific seeded
key during the next upgrade, set consoleApiKey.revokePreviousSecret to the
previous Secret name with the same data field. The analogous Bench service
option is secrets.serviceApiKeySecret.revokePreviousSecret. Use each only
after switching consumers. Remove these overrides before the following upgrade.

## Verify the deployment

The Bench test checks frontend health, the packaged replay sample and the
IFEval questions. With the service key enabled it also checks the service
identity, starter suite and dataset references for `bench-quick-v1`.
The AutoTune test checks frontend health and reads the locked
`autotune-screen-v1` and its throughput module as the configured identity.
On failure inspect the schema and migrate Jobs and the AutoTune worker.
Run each forward in a separate terminal.

```bash
kubectl -n tuning port-forward svc/llm-autotune-frontend 8080:80
kubectl -n tuning port-forward svc/llm-bench-frontend 8081:80
```

Open AutoTune on <http://127.0.0.1:8080> and Bench on <http://127.0.0.1:8081>.
Each starts with its own `admin`. Read the initial passwords privately from
`llm-autotune-secrets/AUTOTUNE_ADMIN_PASSWORD` and `llm-bench/ADMIN_PASSWORD`.
AutoTune seeds `sglang-smoke-v1` for the first administrator. Its
`tp=1` and `mem_fraction_static=[0.8, 0.85]` preview as two candidates.
Select `Throughput per GPU` for a first Grid campaign. Existing search spaces
with the same name keep their current owners and settings.

Use `bench-smoke-v1` to check one endpoint with synthetic GuideLLM traffic.
For a broader check, run `bench-quick-v1` once in LLMBench against an
OpenAI-compatible endpoint. Leave the concurrency override blank. Look for
12 replay requests, GuideLLM levels 1 and 4 and six scored IFEval answers.
The frozen dataset `quick-replay-v1` appears under **Replay Datasets**.
The backend image includes the LLMBench OpenCompass module and the 541-row
IFEval set. The quick test needs no extra data volume or external judge.
See `llm-bench/docs/deploying.md` in the sibling checkout for offline build
inputs, extra suites and optional import testing.

For a full Campaign, [register a GPU cluster](../../../../docs/guide/machines.md)
and [run the first campaign](../../../../docs/guide/first-campaign.md).
Supply a model path, engine image, GPU capacity and reachable service address.
Check that the benchmark submissions, metrics, rankings and GPU cleanup agree.

On a shared cluster, give AutoTune a unique release name to avoid collisions
on its cluster-scoped node-reader RBAC. Use a dedicated GPU namespace,
`gpuCluster.endpoint: dns`, a single-card ResourceQuota, and a node selector
where the weights exist. Leave `gpuCluster.countFreeCards` disabled unless
the installation is allowed to list pods across namespaces.

The AutoTune health gate requests up to 16384 completion tokens for each
sanity question. Allow room for these tokens **and the prompt**. For a short
context engine, set `AUTOTUNE_HEALTH_SANITY_MAX_TOKENS` through AutoTune
`extraEnv` to fit that context before installation. Keep the questions enabled.
A successful standalone Bench check can still be followed by HTTP 400 at this
gate if the engine rejects the requested token budget.

`bench-quick-v1` caps IFEval answers at 256 tokens. Inspect
`cutoff_rate_ifeval` alongside `failed_request_rate_ifeval` and the score.
A reasoning model can run out of tokens before answering all six questions,
even when all HTTP requests succeeded. For a short Qwen3 smoke on SGLang
v0.5.19, use `--default-chat-template-kwargs={"enable_thinking":false}`
as one engine argument. Keep the same serving settings for every candidate.

For an upgrade, back up both databases and their associated Secrets, preserve
the values and run the same sequence. A Helm rollback alone cannot reverse
database migrations. Keep credentials out of rendered files and logs.
