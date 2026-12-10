#!/usr/bin/env bash
# The whole monitoring stack inside Kubernetes: xpumd, node-exporter, the card labeler, Prometheus, Grafana.
# Needs nothing from Docker, so the Phase 1 stack can be stopped, or never installed.
#
#   k8s/monitoring/deploy-in-cluster.sh            # deploy or update (re-run after changing dashboards or rules)
#   k8s/monitoring/deploy-in-cluster.sh --delete   # remove Prometheus and Grafana (exporters stay, see below)
#
# Then:
#   kubectl -n monitoring port-forward svc/grafana 3001:3000        # http://localhost:3001
#   kubectl -n monitoring port-forward svc/prometheus 9091:9090     # http://localhost:9091
#
# It touches no Docker container. The exporters listen on each node's address and the Docker ones on
# 127.0.0.1, so it can run next to a Phase 1 or a host-Prometheus (enable-k8s-monitoring.sh) setup.
# --delete leaves xpumd, node-exporter and the labeler, which enable-k8s-monitoring.sh also uses; remove
# them with: kubectl delete -f k8s/monitoring/xpumd.yaml -f k8s/monitoring/node-exporter.yaml -f k8s/monitoring/card-labeler.yaml
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
K8S=$REPO/k8s/monitoring
NS=monitoring

case "${1:-}" in
  "") ;;
  --delete)
    # Named objects only: the manifests also declare the namespace, which holds the exporters.
    kubectl -n $NS delete deploy/grafana deploy/prometheus svc/grafana svc/prometheus pvc/prometheus-data \
      sa/prometheus configmap/prometheus-config configmap/grafana-provisioning configmap/grafana-dashboards \
      networkpolicy/prometheus-grafana-from-namespace --ignore-not-found
    kubectl delete clusterrolebinding/prometheus-in-cluster clusterrole/prometheus-in-cluster --ignore-not-found
    echo "Prometheus and Grafana removed from the cluster (their data volume with them)."
    exit 0 ;;
  *) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 2 ;;
esac

kubectl cluster-info >/dev/null 2>&1 || { echo "No Kubernetes cluster reachable (kubectl cluster-info failed). Nothing changed."; exit 1; }

kubectl apply -f "$K8S/xpumd.yaml" -f "$K8S/node-exporter.yaml" -f "$K8S/card-labeler.yaml" >/dev/null
# Earlier versions bound the labeler cluster-wide; applying the new file does not remove that binding.
kubectl delete clusterrolebinding card-labeler --ignore-not-found >/dev/null
kubectl apply -f "$K8S/prometheus.yaml" -f "$K8S/grafana.yaml" >/dev/null   # namespace, RBAC, volume, services

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
# Prometheus: the Kubernetes jobs, pointed at the in-cluster API with the pod's own service account.
SA=/var/run/secrets/kubernetes.io/serviceaccount
sed -e "s#https://<control-plane>:6443#https://kubernetes.default.svc#" \
    -e "s#/etc/prometheus/k8s/ca.crt#$SA/ca.crt#" \
    -e "s#/etc/prometheus/k8s/token#$SA/token#" \
    "$REPO/prometheus/prometheus-k8s.yml" > "$TMP/prometheus.yml"
# Grafana: the Docker datasource, pointed at the in-cluster Prometheus. Same uid, so the dashboards match it.
sed "s#url: http://localhost:9090#url: http://prometheus.$NS.svc:9090#" \
    "$REPO/grafana/provisioning/datasources/prometheus.yml" > "$TMP/datasources.yml"
grep -q "prometheus.$NS.svc" "$TMP/datasources.yml" || { echo "datasource URL not rewritten; check grafana/provisioning/datasources/prometheus.yml"; exit 1; }

# Server-side apply: client-side apply keeps a copy of the object in an annotation, and 220 KB of
# dashboards is over the annotation size limit.
cm() { kubectl -n $NS create configmap "$@" --dry-run=client -o yaml | kubectl apply --server-side --force-conflicts -f - >/dev/null; }
cm prometheus-config --from-file="$TMP/prometheus.yml" \
   --from-file="$REPO/prometheus/gpu_labels.yml" --from-file="$REPO/prometheus/serving_mode.yml"
cm grafana-provisioning --from-file="$TMP/datasources.yml" \
   --from-file=dashboards.yml="$REPO/grafana/provisioning/dashboards/dashboards.yml"
dash=()                                   # an array, so a repo path with spaces stays one argument
for f in "$REPO"/grafana/dashboards/*.json; do dash+=(--from-file="$f"); done
cm grafana-dashboards "${dash[@]}"

# Restart each pod only when its inputs changed.
hash() { cat "$@" | sha256sum | cut -c1-16; }
kubectl -n $NS patch deploy prometheus --type merge >/dev/null -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"monitoring.intel.com/config-hash\":\"$(hash "$TMP/prometheus.yml" "$REPO"/prometheus/{gpu_labels,serving_mode}.yml)\"}}}}}"
kubectl -n $NS patch deploy grafana --type merge >/dev/null -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"monitoring.intel.com/config-hash\":\"$(hash "$TMP/datasources.yml" "$REPO"/grafana/dashboards/*.json)\"}}}}}"

for d in ds/xpumd ds/node-exporter deploy/card-labeler deploy/prometheus deploy/grafana; do
  kubectl -n $NS rollout status $d --timeout=300s
done
echo
echo "Monitoring runs in the cluster. Open the dashboards:"
echo "  kubectl -n $NS port-forward svc/grafana 3001:3000     then http://localhost:3001"
echo "Prometheus › Status › Targets should list xpumd-k8s and node-k8s per node, dynamo-k8s and vllm-k8s per pod."
