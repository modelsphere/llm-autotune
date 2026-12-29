#!/usr/bin/env bash
# Prepare a GPU cluster for LLM AutoTune: run it once, with an admin kubeconfig
# for that cluster, and add the cluster on the platform's Resources page with
# the kubeconfig it writes.
#
#   deploy/gpu-cluster.sh                 create the namespace and a scoped account, write the kubeconfig
#   deploy/gpu-cluster.sh remove          revoke the account (the namespace and its runs stay)
#
# The platform gets one namespace for its engine and policy pods, and a
# ServiceAccount that may manage only those (Deployments, Services, Jobs,
# TuningRuns), read their pods, logs and events, and read nodes, which is how
# it registers the cluster's GPU nodes and their cards. It never writes a node.
# The kubeconfig it writes carries only that account's token.
#
# Options:
#   --context NAME     the kubectl context of the GPU cluster (default: the current one)
#   --namespace NS     the namespace engine pods run in (default: llm-autotune-runs).
#                      Every name derives from it, so two platforms can share a
#                      cluster by using two namespaces.
#   --out FILE         where to write the kubeconfig (default: <namespace>.kubeconfig)
#   --api-server URL   the API server address the platform should use, when it
#                      reaches the cluster differently from this machine (e.g.
#                      https://10.0.0.5:6443). The certificate is still checked
#                      against the original name. A name this machine resolves
#                      only through /etc/hosts is replaced by its address on
#                      its own, since the platform's pods cannot resolve it, and
#                      so is the loopback port of a kind or k3d cluster.
#   --count-free-cards also list HAMi GPUDevices and pods in every namespace, so the
#                      platform can show how many cards other workloads leave
#                      free on each node. A pod listing includes other teams'
#                      pod specs, so it is off unless asked for; without it the
#                      free count reads "unknown".
#   --host-agents      also let the account run hosted agents here: one StatefulSet
#                      per workspace, with its Secret (the workspace token and
#                      the LLM key) and its volume, in the same namespace. Off
#                      unless asked for; re-run with it to add it to an
#                      existing install.
#   --full-permissions enable both --count-free-cards and --host-agents
#   --no-count-free-cards / --no-host-agents
#                      opt back out of either grant. Options apply in order.
#   --yes              do not ask before acting on the cluster
set -euo pipefail

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
command -v kubectl >/dev/null 2>&1 || die "kubectl is required"

action=up context="" ns=llm-autotune-runs out="" yes=0 api_server="" free_cards=0 agents=0
while [ $# -gt 0 ]; do
  case "$1" in
    remove) action=remove ;;
    --context) [ $# -ge 2 ] || die "--context needs a value"; context=$2; shift ;;
    --namespace|-n) [ $# -ge 2 ] || die "--namespace needs a value"; ns=$2; shift ;;
    --out|-o) [ $# -ge 2 ] || die "--out needs a value"; out=$2; shift ;;
    --api-server) [ $# -ge 2 ] || die "--api-server needs a value"; api_server=${2%/}; shift ;;
    --full-permissions) free_cards=1; agents=1 ;;
    --count-free-cards) free_cards=1 ;;
    --no-count-free-cards) free_cards=0 ;;
    --host-agents) agents=1 ;;
    --no-host-agents) agents=0 ;;
    --yes|-y) yes=1 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *) die "unknown argument: $1 (see --help)" ;;
  esac
  shift
done
case "$ns" in
  *[!a-z0-9-]*|-*|*-|"") die "--namespace must be a DNS label: lowercase letters, digits and '-'" ;;
esac

ctx=${context:-$(kubectl config current-context 2>/dev/null)} ||
  die "no current kubectl context: point kubectl at the GPU cluster, or pass --context"
k() { kubectl --context "$ctx" "$@"; }
server=$(k config view --minify -o jsonpath='{.clusters[0].cluster.server}')
[ -n "$server" ] || die "context $ctx has no cluster server"

SA=llm-autotune
NODES_ROLE="llm-autotune-nodes-read-$ns"  # cluster-scoped: the namespace keeps it unique
TOKEN_SECRET=llm-autotune-token
out=${out:-$ns.kubeconfig}

if [ "$yes" != 1 ]; then
  [ -t 0 ] || die "pass --yes to act on $server without asking"
  printf '%s the platform account in namespace %s on %s (context %s)? [y/N] ' \
    "$([ "$action" = remove ] && echo Remove || echo Create)" "$ns" "$server" "$ctx"
  read -r reply
  case "$reply" in y|Y|yes) ;; *) die "aborted" ;; esac
fi

if [ "$action" = remove ]; then
  say "Revoking the platform's access to $server"
  k delete clusterrolebinding "$NODES_ROLE" --ignore-not-found
  k delete clusterrole "$NODES_ROLE" --ignore-not-found
  k -n "$ns" delete secret "$TOKEN_SECRET" --ignore-not-found
  k -n "$ns" delete rolebinding,role,serviceaccount "$SA" --ignore-not-found
  echo "Done. Namespace $ns and anything still running in it are left; delete it with:"
  echo "  kubectl --context $ctx delete namespace $ns"
  exit 0
fi

for check in "create clusterrolebindings" "create namespaces"; do
  # shellcheck disable=SC2086
  [ "$(k auth can-i $check 2>/dev/null)" = yes ] ||
    die "context $ctx cannot $check; run this with an admin kubeconfig for the GPU cluster"
done

say "Creating namespace $ns and the platform's account on $server"
agent_rules=""
if [ "$agents" = 1 ]; then
  # A hosted agent: its StatefulSet, the Secret with its token and LLM key,
  # and the volume its StatefulSet claims.
  agent_rules='  - apiGroups: ["apps"]
    resources: ["statefulsets"]
    verbs: ["create", "get", "list", "update", "patch", "delete"]
  - apiGroups: [""]
    resources: ["secrets", "persistentvolumeclaims"]
    verbs: ["create", "get", "list", "update", "patch", "delete"]'
fi
k apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Namespace
metadata:
  name: $ns
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: $SA
  namespace: $ns
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: $SA
  namespace: $ns
rules:
  # An engine is a Deployment and a NodePort Service the platform manages.
  - apiGroups: ["apps"]
    resources: ["deployments"]
    verbs: ["create", "get", "list", "watch", "update", "patch", "delete"]
  - apiGroups: [""]
    resources: ["services"]
    verbs: ["create", "get", "list", "watch", "update", "patch", "delete"]
  # Its pods, their logs and Warning events: where a run landed and why one
  # never started.
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "create", "delete"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  # A command in a running engine (a policy diagnosing it; the run is tainted).
  - apiGroups: [""]
    resources: ["pods/exec"]
    # create for kubectl (SPDY); get for a websocket exec, which is a GET.
    verbs: ["create", "get"]
  # Files a policy's launch mounts into its engine, next to its LLMService.
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["create", "get", "update", "delete"]
  - apiGroups: [""]
    resources: ["events"]
    verbs: ["get", "list"]
  # The namespace's GPU quota: a pool's capacity where nodes cannot be read.
  - apiGroups: [""]
    resources: ["resourcequotas"]
    verbs: ["get", "list"]
  # A search policy runs to completion as a Job.
  - apiGroups: ["batch"]
    resources: ["jobs"]
    verbs: ["create", "get", "list", "delete"]
  # An engine is an LLMService (llm-operator), whose chart's Service and
  # endpoints the platform reads for readiness.
  - apiGroups: ["serving.modelsphere.dev"]
    resources: ["llmservices"]
    verbs: ["create", "get", "list", "watch", "update", "patch", "delete"]
  - apiGroups: [""]
    resources: ["endpoints"]
    verbs: ["get", "list"]
  # Deprecated: with the autotune operator, an engine is a TuningRun instead.
  - apiGroups: ["tuning.modelsphere.dev"]
    resources: ["tuningruns"]
    verbs: ["create", "get", "list", "watch", "delete"]
$agent_rules
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: $SA
  namespace: $ns
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: $SA
subjects:
  - kind: ServiceAccount
    name: $SA
    namespace: $ns
---
# Nodes are cluster-scoped. Read-only: GPU count and card type for each node,
# and the address a NodePort is reached on.
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: $NODES_ROLE
rules:
  - apiGroups: [""]
    resources: ["nodes"]
    verbs: ["get", "list"]
$(if [ "$free_cards" = 1 ]; then printf '%s\n' \
  '  - apiGroups: [""]' '    resources: ["pods"]' '    verbs: ["list"]' \
  '  - apiGroups: ["resource.hami.io"]' '    resources: ["gpudevices"]' '    verbs: ["list"]'; fi)
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: $NODES_ROLE
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: $NODES_ROLE
subjects:
  - kind: ServiceAccount
    name: $SA
    namespace: $ns
---
# A non-expiring token for the account; revoke it with: $0 remove
apiVersion: v1
kind: Secret
metadata:
  name: $TOKEN_SECRET
  namespace: $ns
  annotations:
    kubernetes.io/service-account.name: $SA
type: kubernetes.io/service-account-token
EOF

token=""
for _ in $(seq 1 20); do
  token=$(k -n "$ns" get secret "$TOKEN_SECRET" -o jsonpath='{.data.token}' 2>/dev/null | base64 -d 2>/dev/null || true)
  [ -n "$token" ] && break
  sleep 1
done
[ -n "$token" ] || die "the token controller never filled secret $TOKEN_SECRET in $ns"

ca=$(k config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
if [ -z "$ca" ]; then
  ca_file=$(k config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority}')
  if [ -z "$ca_file" ] || [ ! -f "$ca_file" ]; then
    die "context $ctx names no certificate authority to embed"
  fi
  ca=$(base64 < "$ca_file" | tr -d '\n')
fi

# The address written for the platform. Its pods resolve names through their
# own cluster's DNS, so a name known only to this machine's /etc/hosts would not
# resolve there: use the address, and keep checking the certificate against the
# name (tls-server-name).
host=$(printf '%s' "$server" | sed -E 's#^[a-z]+://(\[[^]]*\]|[^:/]+).*#\1#')
write_server=$server tls_name=""
# A cluster on this machine (kind, k3d) is served on a loopback port, which no
# pod reaches; its API server container has an address on the Docker network
# that other local clusters share, and its certificate names that address.
loopback_container() {
  case "$ctx" in
    kind-*) echo "${ctx#kind-}-control-plane" ;;
    k3d-*) echo "k3d-${ctx#k3d-}-server-0" ;;
  esac
}
if [ -n "$api_server" ]; then
  write_server=$api_server
elif printf '%s' "$host" | grep -qE '^(127\.|0\.0\.0\.0$|localhost$|\[::1\]$)'; then
  node=$(loopback_container)
  addr=""
  if [ -n "$node" ] && command -v docker >/dev/null 2>&1; then
    addr=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$node" 2>/dev/null | awk '{print $1}')
  fi
  [ -n "$addr" ] ||
    die "$server is this machine's loopback, which the platform cannot reach; pass --api-server with an address it can"
  write_server="https://$addr:6443"
  printf '\nNote: %s is a loopback address; the kubeconfig uses %s, the address of %s on the\nDocker network (--api-server to choose another).\n' "$server" "$write_server" "$node"
elif ! printf '%s' "$host" | grep -qE '^[0-9.]+$|^\[' && [ -r /etc/hosts ]; then
  hosts_ip=$(awk -v h="$host" '$1 !~ /^#/ { for (i = 2; i <= NF; i++) if ($i == h) { print $1; exit } }' /etc/hosts)
  if [ -n "$hosts_ip" ]; then
    write_server=$(printf '%s' "$server" | sed "s#$host#$hosts_ip#")
    printf '\nNote: %s comes from this machine'"'"'s /etc/hosts, which the platform cannot\nsee; the kubeconfig uses %s (--api-server to choose another address).\n' "$host" "$hosts_ip"
  fi
fi
if [ "$write_server" != "$server" ] && ! printf '%s' "$host" | grep -qE '^[0-9.]+$|^\['; then
  tls_name=$host
fi

umask 077
cat > "$out" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: gpu-cluster
  cluster:
    server: $write_server
    certificate-authority-data: $ca${tls_name:+
    tls-server-name: $tls_name}
users:
- name: $SA
  user:
    token: $token
contexts:
- name: $SA@$ns
  context:
    cluster: gpu-cluster
    user: $SA
    namespace: $ns
current-context: $SA@$ns
EOF

# The account works, and can do no more than it should. Checked through the
# address this machine uses, which may not be the one written for the platform.
as_account() { KUBECONFIG=$out kubectl --server "$server" "$@"; }
as_account get nodes >/dev/null 2>&1 || die "the written kubeconfig cannot read nodes; check $out"
[ "$(as_account auth can-i get pods -n kube-system 2>/dev/null)" = no ] ||
  die "the written kubeconfig reaches beyond $ns; check the cluster's RBAC"
gpus=$(as_account get nodes -o jsonpath='{range .items[*]}{.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' |
  awk '$1 > 0 {n++} END {print n + 0}')

cat <<EOF

Wrote $out: namespace $ns on $write_server, $gpus GPU node(s) visible.
In LLM AutoTune, open Resources > Add GPU cluster and upload it.
EOF
