from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AUTOTUNE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://autotune:autotune@127.0.0.1:28432/autotune"
    sync_database_url: str = "postgresql+psycopg2://autotune:autotune@127.0.0.1:28432/autotune"

    # The first admin, created by the bootstrap when the users table is empty.
    # No default password on purpose: with none set, no user is seeded and the
    # bootstrap says so, rather than shipping a known login.
    admin_username: str = "admin"
    admin_password: str = ""
    # Whether anyone who can open the UI may create an account on the sign-in
    # page. Off: an admin adds users on the Account page.
    allow_signup: bool = True

    # Campaigns, policies, search spaces and objectives: deprecated, replaced
    # by workspaces and jobs (/api/v1). On (this release's default), they work
    # as before and their routes say they are deprecated. Off: their routes
    # are not served, the worker never plans, schedules or advances a
    # campaign or a policy session, and the UI leaves their pages out. What
    # they recorded (runs, results, old Hub entries) stays readable either way.
    legacy_campaigns: bool = True

    # Installed plugins to enable, comma-separated entry-point names
    # (app/plugins.py, docs/plugins.md). Installed but unlisted ones stay off.
    plugins: str = ""

    jwt_secret: str = "dev-secret"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 43200  # 30 days: a browser login lasts a month

    llmbench_base_url: str = "http://llmbench:8000"
    # The API key of LLMBench's service account ("llmb_…", seeded by LLMBench's
    # deployment from the same value) — authenticates directly, no login call.
    # Email/password remain as a fallback when no key is configured.
    llmbench_api_key: str = ""
    llmbench_email: str = ""
    llmbench_password: str = ""
    # The benchmark a campaign screens with when it names none: AutoTune's own,
    # a sweep-only benchmark it creates and locks on LLMBench from
    # app/evaluation/benchmark_templates/ (at bootstrap, or via the UI).
    llmbench_benchmark_slug: str = "autotune-screen-v1"
    llmbench_ensure_benchmarks: bool = True
    # Where a PERSON opens LLMBench in a browser, for links in reports and the
    # UI. Distinct from llmbench_base_url, which is how this platform's pods
    # reach it (inside a cluster, a service address no browser can open).
    # Empty = derive from llmbench_base_url by dropping a trailing /api.
    llmbench_web_url: str = ""
    # The name LLMBench's traffic replay module reports its metrics under
    # (`<module>.score_card_norm`, `<module>.dataset_id`…). "replay" in
    # LLMBench; set it only for a build of LLMBench that names it otherwise.
    llmbench_replay_module: str = "replay"
    # A build of LLMBench whose modules go by other names maps each onto the
    # family whose metrics it reports (app/measures/adapters.py), as JSON:
    # {"my_sweep": "perf_guidellm_sweep"}. Families: perf_guidellm_sweep,
    # perf_guidellm, replay, agentic, opencompass, functional_acceptance,
    # tool_call_success, hallucination, case_truncation.
    llmbench_module_families: dict[str, str] = {}
    # The VictoriaLogs store of the gateway's request logs that replay datasets
    # are collected from (Automatic Tuning ▸ Datasets), as LLMBench's pods reach
    # it, e.g. http://victorialogs.logging:9428. Pre-fills the dataset form;
    # empty = the form asks for it.
    llmbench_victorialogs_url: str = ""

    # The model catalog's published index (catalog.swiss/v2). The catalog
    # export reads it to tell a model the catalog already has from a new one,
    # and to raise a published variant's version. Empty = treat every model as
    # new.
    catalog_index_url: str = "https://modelsphere.github.io/model-catalog/index-v2.json"

    # The window a drafted campaign runs in when its author names none
    # (POST /campaigns/draft). Empty = no clock: the draft starts when started.
    default_daily_start: str = ""
    default_daily_end: str = ""
    default_schedule_timezone: str = ""
    # Run LLMBench's own endpoint probe before submitting (near-free, and it
    # tests reachability from the benchmark platform's network position).
    llmbench_preflight: bool = True
    # Ride out a flaky intranet: every LLMBench call retries transient faults
    # (connect/read timeouts, resets, DNS failures, and 502/504 from a gateway
    # in front of it) before giving up. Generous by design — a blip should never
    # fail an otherwise-good run. Backoff is exponential: 2s, 4s, 8s, 16s, capped
    # at 20s, so five attempts wait ~30s in total before conceding.
    llmbench_max_attempts: int = 5
    llmbench_retry_backoff_seconds: float = 2.0
    llmbench_retry_backoff_cap_seconds: float = 20.0

    # Browser origins allowed to call this API, comma-separated. "*" (the
    # default) is right when the SPA is served from this same origin, which is
    # what the chart and the dev stack both do. Name origins explicitly when the
    # UI is hosted somewhere else.
    cors_origins: str = "*"

    # If set and the directory exists, the API also serves the built frontend
    # (dev-box convenience — one port for UI + API, no nginx needed).
    static_dir: str = ""

    # Where a person's BROWSER reaches this platform — the UI's own address
    # (its nginx, port 28080 on the deploy stack), NOT `public_api_url`, which
    # is the API container as GPU machines see it and serves no page of the
    # app. Used to build links we hand to other systems: a run's page, carried
    # through to the benchmark platform's submission list so a row there can
    # point back at what produced it. Empty means no link is sent.
    public_ui_url: str = ""

    # Below this, a difference from the baseline is not distinguishable from
    # run-to-run variance. Measured on node-24 with the long benchmark: four runs
    # of the same config spanned 0.24%, so 1% is ~4x the observed noise.
    # Raise it for shorter/noisier benchmarks.
    report_noise_threshold_pct: float = 1.0
    # The agent API (/api/agent/v1) and the Reports pages. Off by default: not
    # yet proven on tuning campaigns.
    agent_api_enabled: bool = False

    worker_tick_seconds: int = 10
    run_log_dir: str = "./runs"
    # Engine and policy logs. While a container runs, the worker saves the end
    # of its log again every log_snapshot_seconds (0 = only when it ends), so a
    # pod that vanishes (evicted, its node lost, the worker restarted) still
    # leaves its last lines. Each save replaces the one before: the last
    # log_lines lines, at most log_file_max_bytes on disk.
    log_snapshot_seconds: int = 120
    log_lines: int = 2000
    log_file_max_bytes: int = 1_000_000
    # Window a run reserves when its length can be neither measured (no run of
    # this campaign has finished yet) nor estimated from the benchmark's own
    # parameters (a replay with no time cap, an unknown module). Generous: a
    # run cut at the window's end is lost whole, a reserve too long only idles
    # the window's tail — and the first cut run teaches the real length.
    default_max_run_minutes: int = 240

    # -- policy sessions (docs/api/policy-contract.md) ------------------------
    #
    # The URL a policy container on a GPU host uses to reach THIS platform —
    # the one thing the platform cannot infer about itself. Injected into every
    # policy container as AUTOTUNE_API_URL; the campaign preflight curls
    # <public_api_url>/api/health from the machine to prove the path exists
    # before a night depends on it. Empty = policy campaigns refuse to start
    # on any machine `internal_api_url` does not cover.
    public_api_url: str = ""
    # The API's address inside its own cluster (its Service name), which the
    # chart always sets. Handed to a policy on AutoTune's OWN cluster instead of
    # `public_api_url`; a policy anywhere else (an external cluster, an ssh
    # machine) cannot resolve it and gets `public_api_url`.
    internal_api_url: str = ""
    # Search policies registered on install when none has the name: a JSON list
    # of {name, image, version?, description?, repoUrl?, gpusInContainer?,
    # needsModel?}. The chart's `defaultPolicies` writes it.
    default_policies: str = ""
    policy_heartbeat_interval_seconds: int = 30
    policy_heartbeat_timeout_seconds: int = 180
    # A wedged policy (silent but container alive) is failed at 2x the timeout;
    # a dead container is failed as soon as the driver reports it gone.
    policy_finalize_grace_seconds: int = 300
    # Productivity watchdog default when a campaign does not set its own
    # search_idle_timeout_s: how long a SEARCHING session may sit with nothing
    # running and no delegated request before earning an idle strike.
    policy_search_idle_seconds: int = 300
    # A session's token lasts until its window's end plus this grace (and
    # follows the window when it moves), then dies; once the session ends, the
    # grace counts from then. The max applies only to a session with no
    # window to bound it.
    policy_token_grace_hours: int = 1
    policy_token_max_hours: int = 48
    policy_state_max_bytes: int = 16 * 1024 * 1024
    # Two clocks for a run that is coming up, because pulling a cold multi-GB
    # engine image is not the same failure as a wedged model load:
    #
    #   the campaign's ready_timeout_minutes — once the engine container is
    #     actually RUNNING, how long it may take to answer /v1/models before it
    #     is called wedged. Per campaign, because it is the model that decides:
    #     most load in 5–15 min, the biggest take well over an hour.
    #
    #   image_pull_timeout_minutes — while the pod is still scheduling or pulling
    #     its image (no container running yet), the more generous budget. A first
    #     pull of a ~20GB CUDA image onto a cold node genuinely takes many
    #     minutes, and a pod making that progress is not wedged. Kept separate so
    #     a slow pull does not eat the model-load budget and trip a false
    #     ready_timeout (which is exactly what bit a k8s node that had never
    #     cached the image).
    #
    # Substrates that cannot distinguish the two phases (ssh_docker) fall back to
    # the campaign's single ready timeout, unchanged.
    image_pull_timeout_minutes: int = 45
    # How long a launched policy container may take to send its first
    # heartbeat. A small image with no model in it: minutes, not the hours an
    # engine may need.
    policy_start_timeout_minutes: int = 30
    # The engine vocabulary (control/engines/vocabulary_store.py): how long the
    # job that reads an image's flags and env vars may take (it imports the
    # engine, torch included), and where the engine's docs are fetched from to
    # describe env vars the image's code does not ({version} is the engine's)
    # when the platform does not ship that version's docs (engines/docs/).
    # The fetch is optional: empty, unreachable or a missing page falls back
    # to the nearest shipped version.
    engine_vocab_timeout_seconds: int = 900
    engine_docs_url_sglang: str = (
        "https://raw.githubusercontent.com/sgl-project/sglang/v{version}"
        "/docs/docs/references/environment_variables.mdx"
    )
    engine_docs_timeout_seconds: float = 10.0
    # Tearing a run's container down is graceful-then-forceful, verified by the
    # janitor rather than fire-and-forget: a SIGTERM first (let the engine
    # release GPU memory and NCCL cleanly), then this many seconds later a
    # forced removal if it is still up, and the machine's cards stay reserved
    # until the container is confirmed gone. If it will not die within
    # `teardown_giveup_seconds`, the machine is quarantined for a human rather
    # than handed to the next run on top of a container that never left.
    teardown_grace_seconds: int = 60
    teardown_giveup_seconds: int = 600
    # Once /v1/models answers, the health gate posts ONE chat completion and
    # waits this long for it. The number is dominated by the cold FIRST request,
    # not steady state: a big reasoning model (Kimi-K3, 2.8T) answers the probe
    # only after one-time init on its first forward (flashinfer JIT, kernel
    # autotune, the DSpark draft's first use, decode-graph capture) plus up to
    # 512 reasoning tokens — which blew past the old hardcoded 60s and failed
    # every candidate at `health_check`. Generous on purpose: a genuinely wedged
    # model is already caught earlier by ready_timeout at the /v1/models stage,
    # and the whole run is still bounded by max_run_minutes. The budget covers
    # the probe's retries through transient faults and the warm-up burst that
    # follows it (app/evaluation/health.py). The check runs in the background,
    # so this long a gate holds up only its own run, not the worker's tick.
    health_probe_timeout_seconds: float = 600.0
    # After the probe, grade-school math questions asked at once (GSM8K test
    # items bundled with the health gate). A launch that gets fewer than
    # health_sanity_pass_rate of them right fails as `garbage_output` before
    # any benchmark: a config that breaks the model's numerics still makes
    # tokens fast, and a benchmark that counts tokens would rank it first.
    # 0 questions turns it off. Max tokens leave a reasoning model room to
    # think; the questions have their own time budget, and one that is not
    # answered in it is not counted (a slow engine is not a garbage one).
    health_sanity_questions: int = 10
    health_sanity_pass_rate: float = 0.5
    health_sanity_max_tokens: int = 16384
    health_sanity_timeout_seconds: float = 900.0

    ssh_connect_timeout: int = 15
    # Kill switch only. GPU flags are normally decided per machine (a machine
    # with gpu_count=0 never gets them); set "none" to force them off fleetwide.
    docker_gpu_mode: str = "nvidia"

    # -- k8s launch driver (the GPU cluster substrate) -----------------------
    #
    # Set once the fleet's k8s migration lands. The driver renders a LaunchSpec
    # into a workload and polls it; it never touches nodes. Default mode is a
    # plain Deployment + NodePort Service; "custom" mode renders a TuningRun for
    # the autotune-operator (see ../../autotune_operator, validated on the
    # cluster). Cluster-specific values (namespace, node host, GPU resource) stay
    # configuration below.
    #
    # How the driver reaches the cluster:
    #   "client"      — the official Kubernetes Python client. The backend is
    #                   normally a REMOTE client of the GPU cluster (it may run
    #                   nowhere near it — a container on a bastion, or on a
    #                   separate platform cluster), so the norm is a SCOPED
    #                   kubeconfig pointing at the GPU cluster (k8s_kubeconfig).
    #                   In-cluster credentials apply ONLY when the backend itself
    #                   runs as a pod inside the GPU cluster (k8s_in_cluster).
    #   "kubectl"     — shells out to the kubectl binary (inherits the ambient
    #                   kubeconfig/service-account, mirrors the ssh driver's use
    #                   of the ssh binary). Handy where a client dep is unwanted.
    #   "unavailable" — the default: every call raises a clear "k8s not configured"
    #                   error rather than a cryptic one.
    k8s_api_mode: str = "unavailable"
    k8s_kubectl_bin: str = "kubectl"
    k8s_namespace: str = "llm-autotune"
    # kubeconfig context to target; empty = the current context.
    k8s_context: str = ""
    # Path to a SCOPED kubeconfig for "client" mode — a ServiceAccount token with
    # only the tuningruns + pods permissions, whose server is the GPU cluster's
    # API. This is the normal path, because the backend usually runs OUTSIDE the
    # GPU cluster. Empty = use the ambient kubeconfig (KUBECONFIG / ~/.kube/config).
    # Never the admin kubeconfig.
    k8s_kubeconfig: str = ""
    # On an empty install with k8s_in_cluster set, register the cluster this
    # process runs in, so a fresh deployment has somewhere to put its first run
    # instead of an empty Resources page: a cluster row carrying the k8s_*
    # settings below (they describe THIS cluster, and no cluster added later),
    # and, with auto_register_machine, one machine pool over all of its nodes.
    # Only ever when NO cluster and NO machine exist; it never touches a fleet
    # someone has described.
    auto_register_cluster: bool = True
    # Off = the cluster row only: its GPU types or nodes are registered from
    # Resources ▸ Clusters ▸ Nodes, which a cluster with several GPU types needs.
    auto_register_machine: bool = True
    # The registered cluster's name on Resources ▸ Clusters.
    local_cluster_name: str = "local"

    # Set true ONLY when the backend runs as a pod INSIDE the GPU cluster, to
    # authenticate with that pod's own ServiceAccount (load_incluster_config)
    # instead of a kubeconfig. Off by default — the backend is normally remote, so
    # in-cluster config would point at the WRONG cluster (whichever one holds the
    # pod), which is exactly the footgun to avoid.
    k8s_in_cluster: bool = False
    # Which object the driver renders for one run. The cluster design is still
    # TBD, so this is a switch, not a commitment:
    #   "llmservice" — an LLMService per run (llm-operator installs the engine
    #                  chart with the run's recipe), the object a production
    #                  deploy uses. The default; the stack install brings it.
    #   "deployment" — (deprecated) a plain Deployment + NodePort Service, for a
    #                  cluster without llm-operator.
    #   "custom"     — (deprecated) a TuningRun the autotune-operator reconciles.
    k8s_workload_kind: str = "llmservice"
    # "llmservice" mode: the engine chart an LLMService installs, and where it
    # is pulled from. The default is the chart repository the stack install
    # publishes to; a site with its own (an oci:// mirror) sets it.
    # `k8s_chart_credentials_secret` names a Secret in the namespace with
    # basic-auth `username`/`password` for that repository.
    k8s_chart_repo: str = "https://modelsphere.github.io/helm-charts"
    k8s_chart_credentials_secret: str = ""
    # How the benchmark reaches a run: "dns" (the default: it runs in this
    # cluster and dials the run's Service by name) or "nodeport" (opt-in: from
    # outside the cluster, through a node at k8s_node_host).
    k8s_endpoint: str = "dns"
    # The site's engine-image mirror ("" = as written): an image is pulled as
    # <mirror>/<last path component>, swiss's rule for the same images.
    k8s_image_mirror: str = ""
    # Chart values every engine on this cluster gets (JSON), under the run's
    # own: resources a quota demands, securityContext, shm.
    k8s_site_values: str = ""
    # The scheduler engine pods name ("" = the cluster's default) and the
    # resource their cards are requested as ("" = k8s_gpu_resource, the one
    # nodes are counted by). LLMService runs only.
    k8s_scheduler_name: str = ""
    k8s_gpu_request_resource: str = ""
    # Labels and annotations every engine pod carries ("key=value" per line or
    # comma-separated), for a scheduler that places pods by keys on the pod.
    # LLMService runs only; annotations need an engine chart that takes
    # podAnnotations.
    k8s_pod_labels: str = ""
    k8s_pod_annotations: str = ""
    # The custom resource the operator reconciles (only used when
    # k8s_workload_kind="custom"). Defaults address the autotune-operator's
    # TuningRun CRD; override only if its group/kind changes. apiVersion is
    # "{group}/{version}"; `plural` is the API-path name.
    k8s_cr_group: str = "tuning.modelsphere.dev"
    k8s_cr_version: str = "v1alpha1"
    k8s_cr_kind: str = "TuningRun"
    k8s_cr_plural: str = "tuningruns"
    # The label the operator puts on the pods it creates for a TuningRun. In
    # custom mode the driver does not create the pods (the operator does), so
    # logs/environment/exit-info select on this label; the value is the run's
    # object name (autotune-run-<id>).
    k8s_cr_pod_label: str = "tuning.modelsphere.dev/run"
    # Optional TTL written into the TuningRun (custom mode): a safety net so the
    # operator tears a run down after this many seconds if the platform crashes
    # and never deletes it. 0 = no TTL (the platform owns teardown).
    k8s_run_ttl_seconds: int = 0
    # How the served endpoint is reached in "deployment" mode: a NodePort Service.
    # `k8s_node_host` is the host the endpoint URL is built from (a node IP/DNS
    # LLMBench can reach); empty = derive from a node's InternalIP.
    # `k8s_service_nodeport` pins the NodePort (0 = let k8s allocate one).
    k8s_node_host: str = ""
    k8s_service_nodeport: int = 0
    # The scheduler's resource name for a GPU, requested per pod. Placement
    # (which node, which devices) is the cluster's job, so the spec asks for a
    # count and never names an index.
    k8s_gpu_resource: str = "nvidia.com/gpu"
    # Node label supplying the exact accelerator model for pools and comparisons.
    k8s_gpu_product_label: str = "nvidia.com/gpu.product"
    # The RuntimeClass a GPU pod asks for. NVIDIA's device plugin requires the
    # nvidia runtime to be selected; ours is named `nvidia`, but a cluster that
    # names it differently (or has none) would reject the pod outright, so this
    # is a setting rather than the hardcoded string it used to be.
    k8s_runtime_class: str = "nvidia"
    # Engine container requests/limits. Historically the engine asked for ONLY
    # `limits: nvidia.com/gpu`; a namespace with a LimitRange or quota that
    # demands cpu/memory requests rejects such a pod outright, and some
    # clusters' deployment standards mandate them. Empty = omitted, so the
    # default keeps today's manifests byte-identical.
    k8s_engine_cpu_request: str = ""
    k8s_engine_memory_request: str = ""
    k8s_engine_cpu_limit: str = ""
    k8s_engine_memory_limit: str = ""
    # Constrain which nodes a run's pod may land on, as comma-separated
    # `label=value` pairs (e.g. "kubernetes.io/hostname=gpu-a100-1" or
    # "nvidia.com/gpu.product=NVIDIA-A100-SXM4-80GB"). Empty = the scheduler is
    # free. This matters when weights are a per-node hostPath that only some
    # nodes carry: without it the scheduler can place the pod on a node missing
    # the model, and the mount fails. Applies in both workload modes.
    k8s_node_selector: str = ""
    # GPU nodes are commonly tainted so that pods with no use for cards keep
    # off them — ours carry `nvidia.com/gpu=...:NoSchedule`, and every GPU
    # workload on the cluster (production serving included) tolerates it. A pod
    # that REQUESTS cards is the workload such a taint protects the node for,
    # so a GPU pod tolerates that key by default; without it the pod sits
    # Pending with "untolerated taint" and no amount of free GPUs helps.
    # Set false only for a cluster that uses the same key to mean something
    # narrower.
    k8s_tolerate_gpu_taint: bool = True
    # Further taints these pods may tolerate, comma-separated, each
    # `key=value:Effect`, `key:Effect` or `key` (exists, any effect) — e.g.
    # "dedicated=ml:NoSchedule". NOTE: only the deployment workload mode can
    # carry tolerations; the TuningRun CRD has no field for them, so in custom
    # mode they are dropped by the API server and the pod will not schedule.
    k8s_tolerations: str = ""
    # Names of imagePullSecrets (comma-separated) attached to every pod we
    # create — the engine, the policy Job, and the TuningRun the operator
    # renders. Empty on a cluster whose nodes already carry the registry
    # credential (ours do, which is why this went unnoticed for so long); a
    # guest cluster that does not will fail every launch with ImagePullBackOff.
    k8s_image_pull_secrets: str = ""
    # Where model weights come from. Empty = a per-node hostPath at the model
    # path the campaign names, which is how many clusters serve weights, and
    # is why a run must be pinned to nodes that carry the model. Set
    # `k8s_model_pvc` to a ReadOnlyMany/ReadWriteMany claim instead and the
    # weights stop being a property of the node: any node the scheduler picks
    # can mount them. `k8s_model_pvc_root` is the host path the claim's ROOT
    # corresponds to (e.g. /mnt/disk0/models), used to turn the campaign's
    # absolute model path into a subPath inside the volume — so one claim serves
    # every model and campaigns keep naming paths the way they always have.
    k8s_model_pvc: str = ""
    k8s_model_pvc_root: str = ""
    # Shared memory for the engine container. The ssh driver runs `docker run
    # --ipc=host` so NCCL/multi-GPU has the host's /dev/shm; the *safe* k8s
    # substitute is a sized in-memory emptyDir mounted at /dev/shm — bounded, and
    # WITHOUT sharing the node's IPC namespace the way hostIPC:true would. Applied
    # to GPU pods (custom mode sets the TuningRun's sharedMemoryMB; deployment mode
    # adds the volume). 0 disables it. MiB.
    k8s_shm_size_mb: int = 2048
    # Seconds a launch/get/delete kubectl call may take before it is treated as
    # a substrate failure (classified, not an escaped crash).
    k8s_call_timeout: int = 60

    # -- policy containers on the cluster ------------------------------------
    # A policy is a CONTROLLER, not a service: it dials the platform API, asks
    # for engine launches and reads results back. On k8s it is therefore a
    # `batch/v1` Job (run to completion, no restart — what `docker run -d`
    # without --restart already means), never a Deployment or a TuningRun.
    #
    # Modest requests, not BestEffort: a pod with no requests is first to be
    # evicted under node pressure, and losing the controller mid-night ends the
    # session. These are the whole ask for a delegated-only policy — it requests
    # no GPUs at all, so it can land on a CPU node.
    k8s_policy_cpu_request: str = "100m"
    k8s_policy_memory_request: str = "256Mi"
    # How long a finished policy Job (and its pod) survives before k8s reaps it.
    # Generous on purpose: the platform reads a dead policy's logs AFTER it
    # exits, and a reaped pod takes the only copy of them with it. This is a
    # leak guard, not a cleanup schedule — teardown deletes the Job itself.
    k8s_policy_ttl_after_finished: int = 86400
    # Hard kill for a policy pod, 0 = none (the default). The platform's own
    # clocks — lease drain, window cutoff, idle strikes — end a session
    # gracefully and give it time to finalize; this one just kills the pod
    # mid-sentence, so if it is set at all it must be far beyond any real
    # session and never the thing that fires first.
    k8s_policy_deadline_seconds: int = 0
    # Optional PriorityClass for policy pods. A controller costing 100m CPU
    # being preempted by production is a bad trade; empty = cluster default.
    k8s_policy_priority_class: str = ""
    # Where a delegated-only policy pod may run, as "k=v,k2=v2"; empty = any
    # node (the default: it asks for no cards). For a cluster where only some
    # nodes reach what the policy calls, such as an agent policy's LLM
    # endpoint. A self-serving policy follows its machine's selector instead.
    k8s_policy_node_selector: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
