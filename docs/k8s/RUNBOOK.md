# Runbook: standalone and disaggregated vLLM on Kubernetes, with monitoring

Step by step, with the expected result after each step. About 30–40 minutes the first time.
Run everything on a machine with `kubectl` access to the cluster, from the repo root.

| Mode | What runs | Cards | Manifest |
|---|---|---|---|
| **Disaggregated (P/D)** | Dynamo: frontend + prefill workers + decode workers, KV cache moved between them over NIXL | one per worker: 2 as shipped (1 prefill + 1 decode), any number by `replicas` | `k8s/dynamo/disagg.yaml` |
| **Standalone** | plain `vllm serve`, one engine does everything | one per pod: 1 as shipped, any number by `replicas` | `k8s/vllm/standalone.yaml` |

Both take **any free card** on any node: nothing names a card, a node or an address, and the cluster can
have any number of nodes and cards. Each card is held by one worker at a time, so the workers you run must
fit the free cards: e.g. on 2 cards run one mode at a time (step 4 switches), on 8 run 2 prefill + 6 decode,
or P/D on 4 and standalone on 4.

**Discovered automatically:** every node and every card on it (xpumd on each node); which card each worker
got (the card labeler, from its DRA claim); every Dynamo pod and its role, every standalone pod (Prometheus
pod discovery); and so every dashboard. **Chosen by you:** how many workers run (`replicas`), and so how
many cards are used.

## What goes on which machine

| Machine | What it needs |
|---|---|
| **Each Ubuntu machine with Arc Pro GPUs** (a cluster node) | Kubernetes with the Intel GPU DRA driver; the `xpu-dynamo:phase2` image in containerd (unless you use a registry); the model in a local folder. Docker as well, only for monitoring option B (step 1) |
| **The machine you run the steps on** (any node, or a laptop with `kubectl` access) | a copy of this repo |

On a single-machine cluster, that is one machine.

**Copy the repo** (0.5 MB: copy all of it; the steps use `k8s/`, `prometheus/`, `grafana/`, `scripts/`,
`docker/`, `xpumd/` and the compose files):

```bash
# with internet access
git clone https://github.com/intel/full-system-monitoring.git
cd full-system-monitoring
# without: from a machine that has the checkout
git archive HEAD | ssh <user>@<gpu-machine> 'mkdir -p full-system-monitoring && tar x -C full-system-monitoring'
```

**On each GPU machine, once:**

```bash
# 1. The image (vLLM 0.34.0 for XPU + Dynamo 1.7.1). Build it on one machine...
docker build -f docker/Dockerfile.xpu-dynamo -t xpu-dynamo:phase2 .
docker save xpu-dynamo:phase2 -o xpu-dynamo-phase2.tar
#    ...then on every GPU machine (copy the .tar there first)
sudo ctr -n k8s.io images import xpu-dynamo-phase2.tar

# 2. The model, into the folder the manifests mount (the hf-cache hostPath; pick your own path)
sudo mkdir -p /var/lib/hf-cache
sudo docker run --rm -v /var/lib/hf-cache:/root/.cache/huggingface --entrypoint python3 xpu-dynamo:phase2 \
  -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen3-0.6B')"
```

Then set that folder as the `hf-cache` hostPath in both manifests (next section). xpumd, node-exporter,
Prometheus and Grafana are public images and are pulled by themselves.

## 0 · Before you start

```bash
kubectl version                                           # server 1.34 or later
kubectl get deviceclass gpu.intel.com                     # the Intel GPU DRA driver
kubectl get resourceslices -o yaml | grep -c pciAddress   # one per GPU in the cluster
kubectl -n dynamo-system get pods                         # the Dynamo operator (P/D only)
```

Edit these values in **both** manifests for your cluster (see the comments next to each):

| Field | Ships as | Set to |
|---|---|---|
| `image`, `imagePullPolicy` | `xpu-dynamo:phase2`, `Never` | your registry image + `IfNotPresent`, or import the image on every GPU node |
| `hf-cache` hostPath, `HF_HUB_OFFLINE` | the test host's model folder, `1` | the folder from "On each GPU machine" (e.g. `/var/lib/hf-cache`), or remove `HF_HUB_OFFLINE` to download at start, and then also remove `readOnly: true` from the `hf-cache` mount, which is read-only so a pod cannot write to the host |
| `--gpu-memory-utilization` | `0.15` (cards shared with other users) | about `0.85` on cards of your own |
| Workload namespaces | `dynamo`, `vllm` | if you rename them: `NAMESPACES` in `k8s/monitoring/card-labeler.yaml`, and the namespace of each manifest's `card-labeler` RoleBinding |

**Docker tenants are invisible to DRA:** on a shared node, check each card is free first (`xpu-smi stats -d <n>`).

**Security, before other people share the cluster:**

- **A CNI that enforces NetworkPolicy** (Calico, Cilium). Both manifests ship a policy that admits only their own
  namespace and `monitoring`, because vLLM's and Dynamo's endpoints authenticate no one. Flannel ignores it.
- **Firewall 9471 and 9100 on every node** to the Prometheus address. xpumd and node-exporter listen on the
  node's own address with host networking, where no NetworkPolicy reaches, and authenticate no one:
  `sudo ufw allow from <prometheus-ip> to any port 9100,9471 proto tcp`, then deny the rest.
- **The card labeler** can patch pods only in namespaces that grant it a RoleBinding (both manifests do), and an
  admission policy refuses any change it makes except the `dyn-card` label.
- **Option B's token** (`prometheus/k8s/token`) reads every pod spec in the cluster. The script writes it owned
  by Prometheus's user, mode 0400; do not copy it elsewhere.

## 1 · Monitoring on Kubernetes

Pick one.

**A · Everything in the cluster** (no Docker needed):

```bash
k8s/monitoring/deploy-in-cluster.sh
kubectl -n monitoring port-forward svc/grafana 3001:3000 &       # Grafana:    http://localhost:3001
kubectl -n monitoring port-forward svc/prometheus 9091:9090 &    # Prometheus: http://localhost:9091
PROM=http://localhost:9091
```

**B · The Docker stack (Phase 1) on a cluster node, reading the cluster:**

```bash
docker compose up -d                                  # skip if the stack already runs
k8s/monitoring/enable-k8s-monitoring.sh               # an installed stack elsewhere: prefix
                                                      #   STACK_DIR=<dir> STACK_COMPOSE=<compose file>
PROM=http://localhost:9090                            # Grafana: http://localhost:3000
```

Both refuse to do anything without a reachable cluster. **Expect** after a minute:

```bash
kubectl -n monitoring get pods          # xpumd and node-exporter on every node, card-labeler: all Running
q() { curl -s --noproxy '*' "$PROM/api/v1/query" --data-urlencode "query=$1" \
      | python3 -c 'import json,sys; [print(r["metric"], r["value"][1]) for r in json.load(sys.stdin)["data"]["result"]]'; }
q 'count by (job) (up == 1)'            # xpumd-k8s and node-k8s: one per node
q 'count(gpu:utilization)'              # = the number of GPUs in the cluster
```

`count(gpu:utilization)` 0 means xpumd cannot read the cards (see Troubleshooting); twice the number means
a Docker xpumd is still being scraped (B stops it; check `docker ps`).

## 2 · Disaggregated mode

```bash
kubectl apply -f k8s/dynamo/disagg.yaml
kubectl -n dynamo get pods -w                         # frontend, prefill, decode: 1/1 Running (~3 min), then Ctrl+C
kubectl -n dynamo get pods -L nvidia.com/dynamo-component-type,monitoring.intel.com/dyn-card
```

**Expect:** the prefill and decode pods each show a different card, e.g. `0000-18-00.0` and `0000-54-00.0`,
set by the card labeler within ~10 s.

```bash
q 'count by (dyn_role, dyn_card) (vllm:num_requests_running)'    # prefill and decode, each with its card
q 'count by (job) (up == 1)'                                      # + dynamo-k8s: 3 (frontend, prefill, decode)
```

Traffic, then the dashboards. Ten requests, one every 5 s (short prompts, long answers: decode works):

```bash
FE=http://$(kubectl -n dynamo get svc vllm-disagg-frontend -o jsonpath='{.spec.clusterIP}'):8000
for i in $(seq 10); do
  curl -s --noproxy '*' -o /dev/null $FE/v1/chat/completions -H 'Content-Type: application/json' \
    -d '{"model":"Qwen/Qwen3-0.6B","max_tokens":400,"stream":true,"messages":[{"role":"user","content":"Ticket '$RANDOM'. Write a 300-word story about lighthouses. /no_think"}]}' &
  sleep 5
done; wait
```

`stream: true` matters: TTFT and inter-token latency are only recorded for streaming requests. The ticket
number keeps every prompt unique, so the prefix cache doesn't hide the cost. Vary the loop for the other shapes:
long prompts work prefill and the KV hop; a shared prefix lifts the router KV hit rate; many requests at
once (more than `--max-num-seqs`) fill the queue panels.

On **Dynamo P/D — Overview** (time range *Last 15 minutes*):

| Panel | Expect |
|---|---|
| Serving mode | DISAGGREGATED |
| Prefill card / Decode card dropdowns | the cards the pods show above, picked by themselves |
| TTFT, TPOT | numbers, green against the targets for these short runs |
| Throughput | prompt tokens/s on PREFILL during `prefill`, output tokens/s on DECODE during `decode` |
| Latency and the KV hop | KV transfer time and MB per transfer during `prefill` |
| The two cards (row) | for the card picked in each dropdown: compute rises on the prefill card, then on the decode card |

### More cards

Set the worker counts in `k8s/dynamo/disagg.yaml` and apply again; each new worker takes a free card,
gets labelled, and appears on the dashboards by itself:

```bash
#   VllmPrefillWorker:  replicas: 2
#   VllmDecodeWorker:   replicas: 6        (decode usually needs more: it holds every answer being written)
kubectl apply -f k8s/dynamo/disagg.yaml
kubectl get resourceclaims -A          # one allocated claim per worker; Pending pods = not enough free cards
```

With several workers per role, the Prefill / Decode card dropdowns list all their cards: pick one to see it.

## 3 · Standalone mode

Standalone needs a free card. If P/D holds them all, free them first; if cards are free, skip the delete.

```bash
kubectl -n dynamo delete dgd vllm-disagg               # P/D off; its cards are released
kubectl apply -f k8s/vllm/standalone.yaml
kubectl -n vllm rollout status deploy/vllm-standalone --timeout=600s
kubectl -n vllm get pods -o wide -L monitoring.intel.com/dyn-card       # one pod, with its card
```

```bash
q 'count by (job) (up == 1)'                                      # vllm-k8s: 1
q 'vllm:engine_serving_mode{job="vllm-k8s"}'                      # serving_mode="standalone"
SA=http://$(kubectl -n vllm get svc vllm-standalone -o jsonpath='{.spec.clusterIP}'):8000
curl -s --noproxy '*' $SA/v1/models
for i in $(seq 10); do
  curl -s --noproxy '*' -o /dev/null $SA/v1/chat/completions -H 'Content-Type: application/json' \
    -d '{"model":"Qwen/Qwen3-0.6B","max_tokens":400,"stream":true,"messages":[{"role":"user","content":"Ticket '$RANDOM'. Write a 300-word story about lighthouses. /no_think"}]}' &
  sleep 5
done; wait
```

| Dashboard | Expect |
|---|---|
| vLLM Inference | an engine named `vllm-standalone-…`, tagged **standalone**: requests, tokens/s, TTFT, ITL |
| Quickview | the same engine; compute rises on its card |
| XPU Manager | that card busy, the other idle |

More cards: `kubectl -n vllm scale deploy/vllm-standalone --replicas=<n>` gives one pod per free card, each
its own `vllm-k8s` target, labelled with its card. Scale back with `--replicas=1`.

## 4 · Switching between the modes

| To | Run |
|---|---|
| standalone → P/D | `kubectl -n vllm delete deploy/vllm-standalone` then `kubectl apply -f k8s/dynamo/disagg.yaml` |
| P/D → standalone | `kubectl -n dynamo delete dgd vllm-disagg` then `kubectl apply -f k8s/vllm/standalone.yaml` |

No monitoring step: discovery follows the pods, and the labeler labels each new pod's card. Delete the
Deployment, not the file: `standalone.yaml` also holds the `vllm` Namespace and the labeler's RoleBinding there,
and `kubectl delete -f` would remove both. Use it only to clean up (§6).

## 5 · Pass / fail

| Check | Pass |
|---|---|
| Monitoring pods | xpumd and node-exporter on every node, card-labeler Running |
| Cards seen once | `count(gpu:utilization)` = GPUs in the cluster |
| P/D discovered | `dynamo-k8s` 3 targets up; prefill and decode on different cards, each labelled |
| P/D dashboards | Overview shows DISAGGREGATED, the dropdowns follow the cards, numbers move under load |
| Standalone discovered | `vllm-k8s` target up, `serving_mode="standalone"` |
| Standalone dashboards | vLLM Inference / Quickview show `vllm-standalone-…`; XPU Manager shows its card busy |
| Switching | either direction works with no monitoring change |

## 6 · Clean up

```bash
kubectl delete -f k8s/vllm/standalone.yaml --ignore-not-found
k8s/monitoring/deploy-in-cluster.sh --delete            # if you used A
k8s/monitoring/enable-k8s-monitoring.sh --off           # if you used B: back to the Docker Phase 1 stack
```

## Limits

- **Up to 8 cards per node** get names (`gpu-0`…`gpu-7`, from `prometheus/gpu_labels.yml`); any number of nodes.
- **One card per worker** is labelled. A worker with several GPUs (tensor parallel) gets no `dyn_card` and is
  drawn by its worker id.
- **DRA cannot see Docker tenants**: on a shared node it can hand out a card a Docker vLLM is using.
- **Prometheus in Docker** (monitoring option B) must run on a cluster node to reach pod IPs.
- **Tested** on one node with two Arc Pro B70 cards. More nodes are designed for (every series carries `node`)
  but not yet run.
- **Not yet run on a live cluster:** monitoring option A (`deploy-in-cluster.sh`, its NetworkPolicy included),
  `enable-k8s-monitoring.sh --off`, and the exporters' seccomp profile.

## Troubleshooting

| Symptom | Cause, fix |
|---|---|
| `count(gpu:utilization)` is 0 | xpumd cannot read the cards. `kubectl -n monitoring logs ds/xpumd`. If the GPU driver does not honour DRA `adminAccess`, use the `privileged: true` fallback in `k8s/monitoring/xpumd.yaml` |
| xpumd pod `CrashLoopBackOff`, "address already in use" | another xpumd on the host network holds the port; stop it (B does) |
| A worker or standalone pod stays `Pending` | no free card: `kubectl get resourceclaims -A` shows who holds them. Free one (step 4) |
| Pods have no `dyn-card` label | `kubectl -n monitoring logs deploy/card-labeler`. Pods with several GPUs get none, by design |
| Dashboards show each card twice | the time range spans the switch to the Kubernetes path: the old series (no `node`) end, the new start. Pick a range after it |
| Old claims `gpu-card0` / `gpu-card1` still listed | left from the earlier pinned manifest; once nothing uses them: `kubectl -n dynamo delete resourceclaim gpu-card0 gpu-card1` |
| `kubectl get svc vllm-disagg-frontend` finds nothing | P/D is not deployed (step 2) |
| Every Dynamo panel empty | targets missing or down: `q 'count by (job) (up == 1)'` |
| NIXL panels empty | no traffic yet, or the workers run without `--kv-transfer-config` (not disaggregated) |
| Card rows empty | the Prefill / Decode card dropdowns point at cards this cluster doesn't have |
| p95 dials read high for one request | expected: the p95 of one request is a bucket estimate; read the averages |
| Queue panels flat at 0 | nothing is queuing: send more at once than `--max-num-seqs` (4), e.g. 16 requests in parallel |

How it all works, what each dashboard shows, security and limits: [PHASE2-DESIGN.md](../PHASE2-DESIGN.md).
