#!/usr/bin/env bash
# Switch this host's monitoring from Phase 1 (Docker, localhost ports) to the Kubernetes path, or back.
#
#   k8s/monitoring/enable-k8s-monitoring.sh          # on: needs a reachable cluster, else changes nothing
#   k8s/monitoring/enable-k8s-monitoring.sh --off    # back to Phase 1
#
# On:  read-only RBAC + token, xpumd and node-exporter DaemonSets, the card labeler, Prometheus restarted with
#      prometheus-k8s.yml (dynamo-k8s, vllm-k8s, xpumd-k8s, node-k8s), Docker xpumd and
#      node-exporter stopped (not removed). Grafana and the dashboards are untouched.
# Off: Docker xpumd and node-exporter started again, Prometheus back on prometheus.yml, the
#      DaemonSets and the card labeler deleted. The RBAC stays; delete it with
#      kubectl delete -f k8s/monitoring/prometheus-rbac.yaml
#
# Run from anywhere. It manages the compose stack in this repo, or an installed one elsewhere:
#   STACK_DIR=/opt/intel-xpu-monitoring STACK_COMPOSE=docker-compose.node.yml k8s/monitoring/enable-k8s-monitoring.sh
# (the stack must name its services xpumd, node-exporter and prometheus, as docker-compose.yml does).
# Needs kubectl (cluster-admin once, for the RBAC) and docker compose. See docs/PHASE2-DESIGN.md.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
STACK_DIR=${STACK_DIR:-$REPO}
STACK_COMPOSE=${STACK_COMPOSE:-docker-compose.yml}
cd "$STACK_DIR"
COMPOSE=(docker compose -f "$STACK_COMPOSE")
K8S=$REPO/k8s/monitoring

case "${1:-}" in
  ""|--off) ;;
  *) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 2 ;;   # usage
esac

if ! kubectl cluster-info >/dev/null 2>&1; then
  echo "No Kubernetes cluster reachable (kubectl cluster-info failed). Staying on Phase 1; nothing changed."
  exit 1
fi

if [ "${1:-}" = --off ]; then
  "${COMPOSE[@]}" up -d xpumd node-exporter
  "${COMPOSE[@]}" up -d --no-deps --force-recreate prometheus
  # By name, not `kubectl delete -f`: those files also declare the monitoring Namespace, and deleting it
  # would take the Prometheus RBAC and token (kept, see the header) and any in-cluster stack with it.
  kubectl -n monitoring delete --ignore-not-found --wait=false >/dev/null \
    daemonset/xpumd daemonset/node-exporter configmap/xpumd-config resourceclaimtemplate/xpumd-all-gpus \
    deployment/card-labeler configmap/card-labeler serviceaccount/card-labeler
  kubectl delete --ignore-not-found --wait=false >/dev/null \
    clusterrolebinding/card-labeler-slices clusterrole/card-labeler-slices clusterrole/card-labeler \
    validatingadmissionpolicybinding/card-labeler-only-dyn-card validatingadmissionpolicy/card-labeler-only-dyn-card
  echo "Back on Phase 1: Docker xpumd + node-exporter, Prometheus on prometheus/prometheus.yml."
  exit 0
fi

API=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
echo "cluster: $API"

# 1. Read-only identity for Prometheus: list/watch pods and nodes, nothing else.
kubectl apply -f "$K8S/prometheus-rbac.yaml" >/dev/null
for _ in $(seq 1 30); do
  TOKEN=$(kubectl -n monitoring get secret prometheus-sd-token -o jsonpath='{.data.token}' 2>/dev/null || true)
  [ -n "$TOKEN" ] && break; sleep 1
done
[ -n "$TOKEN" ] || { echo "the prometheus-sd-token secret has no token yet; rerun in a minute"; exit 1; }
# The token reads every pod and node object, pod specs and environment included: only Prometheus may
# read it. Prometheus runs as nobody (65534) in its container, so the token is owned by 65534, mode
# 0400, and no shell user on this host can read it. chown needs root: the Prometheus image does it,
# as root in a one-shot container, so this script needs no sudo. The CA is public and stays 0644.
IMG=$("${COMPOSE[@]}" config --images 2>/dev/null | grep -m1 prometheus || echo prom/prometheus)
mkdir -p prometheus/k8s && chmod 755 prometheus/k8s
rm -f prometheus/k8s/token          # a previous run's copy is 65534-owned; the directory is ours
echo "$TOKEN" | base64 -d | docker run --rm -i --user 0 --network none --entrypoint sh \
  -v "$PWD/prometheus/k8s:/k8s" "$IMG" -c 'umask 077 && cat > /k8s/token && chown 65534:65534 /k8s/token && chmod 0400 /k8s/token'
kubectl -n monitoring get secret prometheus-sd-token -o jsonpath='{.data.ca\.crt}' | base64 -d > prometheus/k8s/ca.crt
chmod 644 prometheus/k8s/ca.crt

# 2. The Kubernetes config, pointed at this cluster, checked before anything restarts.
sed "s#https://<control-plane>:6443#$API#" "$REPO/prometheus/prometheus-k8s.yml" > prometheus/k8s/prometheus-k8s.yml
docker run --rm --entrypoint promtool -v "$PWD/prometheus:/etc/prometheus:ro" "$IMG" \
  check config --syntax-only /etc/prometheus/k8s/prometheus-k8s.yml >/dev/null
echo "prometheus-k8s.yml: valid"

# 3. xpumd and node-exporter on every node. They listen on the node's address, the Docker ones on
#    127.0.0.1, so both can run while the DaemonSets come up. The card labeler tells monitoring
#    which card each GPU pod was given.
kubectl apply -f "$K8S/xpumd.yaml" -f "$K8S/node-exporter.yaml" -f "$K8S/card-labeler.yaml" >/dev/null
# Earlier versions bound the labeler cluster-wide (patch any pod, anywhere). Applying the new file does
# not remove that binding, so remove it here, or an upgraded cluster keeps the old, wider rights.
kubectl delete clusterrolebinding card-labeler --ignore-not-found >/dev/null
for ds in xpumd node-exporter; do kubectl -n monitoring rollout status ds/$ds --timeout=180s; done

# 4. Switch: stop the Docker exporters (each card and node must be scraped once), restart Prometheus.
"${COMPOSE[@]}" stop xpumd node-exporter
# --no-deps: docker-compose.yml has prometheus depends_on xpumd, which would start it again.
# The override's ./ paths resolve against the stack directory (the first -f file's).
"${COMPOSE[@]}" -f "$REPO/docker-compose.k8s.yml" up -d --no-deps --force-recreate prometheus
echo
echo "On the Kubernetes path. In a few seconds, Status → Targets should list:"
echo "  xpumd-k8s and node-k8s: one per node · dynamo-k8s: one per Dynamo pod · vllm-k8s: one per opted-in vLLM pod"
echo "Back to Phase 1: STACK_DIR=$STACK_DIR STACK_COMPOSE=$STACK_COMPOSE $0 --off"
