# Phase 2 design: standalone and disaggregated vLLM on Kubernetes, monitored

Phase 1 monitors Intel XPU hosts with Docker (xpumd, node-exporter, Prometheus, Grafana) and a
standalone `vllm serve`. Phase 2 adds **configuration** for running vLLM on an existing Kubernetes
cluster in two serving modes, and for monitoring both with the same dashboards:

- **Standalone**: one plain vLLM engine per pod, one card per pod.
- **Disaggregated (P/D)**: NVIDIA Dynamo on Intel XPU, with a frontend, a prefill worker and a decode
  worker, one card per worker. The KV cache moves from the prefill card to the decode card over NIXL.

Creating the cluster is **not** part of Phase 2. It assumes Kubernetes ≥ 1.34 with the Intel GPU DRA
driver and, for P/D, the Dynamo platform (operator).

| | |
|---|---|
| Deploy it, step by step | [docs/k8s/RUNBOOK.md](k8s/RUNBOOK.md) |
| Pinned to | ai-dynamo **1.7.1**, vLLM XPU **0.34.0**, Intel XPU Manager (xpumd) **v2.0.1**, Kubernetes **1.34**, Intel GPU DRA driver **0.11.0 or later** (tested with v0.12.1) |
| Tested on | one node, 2× Intel Arc Pro B70, Ubuntu 26.04 (kernel 7.0), Kubernetes v1.34.12 |


## What gets deployed

| File | What it is | Mode |
|---|---|---|
| `k8s/dynamo/disagg.yaml` | Namespace `dynamo`, NetworkPolicy, the card labeler's RoleBinding, a `ResourceClaimTemplate` (any free GPU), the `DynamoGraphDeployment`: frontend + prefill worker + decode worker | P/D |
| `k8s/vllm/standalone.yaml` | Namespace `vllm`, NetworkPolicy, RoleBinding, `ResourceClaimTemplate`, a Deployment (`vllm serve`, `Recreate` updates) and its Service | standalone |
| `docker/Dockerfile.xpu-dynamo` | `vllm/vllm-openai-xpu:v0.34.0` + `ai-dynamo==1.7.1`; both manifests run it | both |
| `k8s/monitoring/xpumd.yaml`, `node-exporter.yaml` | DaemonSets on every node; xpumd sees every card through a DRA claim with `adminAccess` | both |
| `k8s/monitoring/card-labeler.yaml` | Labels each GPU pod with the card DRA gave it | both |
| `k8s/monitoring/prometheus-rbac.yaml` | Read-only discovery for a Prometheus outside the cluster | both |
| `k8s/monitoring/prometheus.yaml`, `grafana.yaml` | Prometheus and Grafana inside the cluster | both |
| `k8s/monitoring/podmonitor-*.yaml` | The same scrape jobs for kube-prometheus-stack | both |
| `prometheus/prometheus.yml`, `prometheus-k8s.yml`, `gpu_labels.yml`, `serving_mode.yml` | Scrape jobs and recording rules (`prometheus-k8s.yml` is generated from `prometheus.yml`) | both |
| `grafana/dashboards/*.json` | Four Dynamo views, plus the Phase 1 four made Kubernetes- and mode-aware | both |

Only one mode runs at a time on a two-card node: P/D takes both cards and standalone takes one.

## The label contract

The rule that makes one set of dashboards work on Docker and on Kubernetes: every scrape target ends up
with the **same labels**, so no dashboard query has a Kubernetes branch.

| Label | Meaning | Docker host | Kubernetes |
|---|---|---|---|
| `dyn_role` | `frontend` · `prefill` · `decode` | static label on the target | the operator's pod label `nvidia.com/dynamo-component-type`; an aggregated `worker` becomes `decode`. Override: pod label `monitoring.intel.com/dyn-role` |
| `dyn_stack` | which deployment | static label | `<namespace>/<DynamoGraphDeployment name>`. Override: `monitoring.intel.com/dyn-stack` |
| `dyn_proc` | which process (built in the query, not scraped) | the scraped **port** | the **`pod`** label: every worker pod listens on the same port |
| `node` | which machine | absent | `__meta_kubernetes_pod_node_name` / `__meta_kubernetes_node_name` |
| `dyn_card` | which GPU a worker holds | static label | pod label `monitoring.intel.com/dyn-card`, set by the card labeler, written `0000-18-00.0` (a label value cannot hold `:`); Prometheus puts the colons back |

**Why `node` matters.** A PCI address names a slot, not a GPU: every node in a cluster of identical
machines has its own `0000:18:00.0`. So every card join and selector is keyed on `(node, pci_bdf)`. The
`gpu:*` rules in `gpu_labels.yml` group by `node, pci_bdf`, worker→card joins use `on(node, pci_bdf)`,
and prefill and decode each get a **node** dropdown before their **card** dropdown. On a Docker host no
target has `node`; both sides of every join then have `node=""` and still match.

**What needs no labels.** The Dynamo operator labels every pod it creates, so any
`DynamoGraphDeployment`, in any namespace and on any node, is discovered with no edits to its manifest.
The `monitoring.intel.com/*` labels only override the derived values.

## How the scraping works

```
                       ┌──────── Kubernetes API ────────┐
                       │  pods (role: pod)  nodes (role: node)
                       └───────┬────────────────┬───────┘
                               │                │
  dynamo-k8s ── one target per Dynamo pod       │   xpumd-k8s / node-k8s ── one target per node
     port "http"   (frontend)                   │      <InternalIP>:9471  (xpumd)
     port "system" (worker DYN_SYSTEM_PORT)     │      <InternalIP>:9100  (node-exporter)
  vllm-k8s ── one target per opted-in vLLM pod  │      + node
     port "http"                                │
     + dyn_role, dyn_stack, dyn_card, pod, node │
```

- **Pod discovery, never a Service.** A Service load-balances across replicas, so each scrape would hit a
  random pod and every per-worker series would be garbage.
- **Ports by name:** `http` on the frontend and on vLLM pods, `system` on Dynamo workers. The workers'
  `nixl` telemetry port is dropped. Only `Running` pods are kept.
- **Standalone opts in by label:** `vllm-k8s` keeps pods labelled `monitoring.intel.com/scrape: vllm`
  and drops any pod with `nvidia.com/dynamo-component-type`: `dynamo-k8s` already scrapes those, and a
  pod in both jobs doubles every `sum()`.

### Three ways to run Prometheus and Grafana

| | A · everything in the cluster | B · the Docker stack reading the cluster | Production · kube-prometheus-stack |
|---|---|---|---|
| Set up with | `k8s/monitoring/deploy-in-cluster.sh` | `k8s/monitoring/enable-k8s-monitoring.sh` (`--off` reverts) | `podmonitor-dynamo.yaml`, `podmonitor-vllm.yaml`, `podmonitor-xpumd.yaml`, the rule files as PrometheusRules |
| Prometheus, Grafana | `prometheus.yaml`, `grafana.yaml`, ConfigMaps built from the repo | the Phase 1 containers; Prometheus restarted with `prometheus-k8s.yml` | yours |
| Discovery identity | the pod's own service account | `prometheus-rbac.yaml`: read-only token in `prometheus/k8s/` | the operator's |
| Network | native | Prometheus must run on a cluster node, to reach pod IPs | native |
| Status | not yet run live | **runs on the test host** | not yet run live |

In all three, xpumd and node-exporter run as DaemonSets (A and B start them; kube-prometheus-stack
brings its own node-exporter). Run either the Docker exporters or the DaemonSets on a host, never both:
each would report every card, and every card would be counted twice. Switching from Docker to
Kubernetes leaves a seam in graphs: each card gains a `node` label, so a range across the switch shows
each card twice.

`prometheus-k8s.yml` is generated from the commented Kubernetes jobs in `prometheus.yml`
(`python3 scripts/gen-prometheus-k8s.py`), so the two cannot drift.

## Cards: discovered, not pinned

No manifest names a card. Both manifests ask DRA for any free GPU (a `ResourceClaimTemplate` per role).

| What | Where it comes from |
|---|---|
| a worker's role | the operator's pod label `nvidia.com/dynamo-component-type` |
| a pod's card | **the card labeler**: every 10 s it reads each running pod's DRA allocation, maps the device to its `pciAddress` in the node's ResourceSlice, and sets `monitoring.intel.com/dyn-card` |
| which card the dashboards show | the Prefill / Decode card dropdowns list only the cards their role's workers hold, so with one worker per role they pick themselves |

Restart a worker onto another card and its label, scrape target and dropdown follow within ~15 s. The
labeler skips pods with several GPUs and admin-access claims (xpumd's). xpumd's own claim uses
`adminAccess` (the `DRAAdminAccess` feature, beta and on by default since 1.34): it sees every card and
holds none. If the driver ignores it, xpumd reports no cards; the `privileged: true` fallback is in
`xpumd.yaml`.

## Serving modes

The same Prometheus usually scrapes more than one kind of vLLM, so every engine is tagged.
`prometheus/serving_mode.yml` records `vllm:engine_serving_mode{instance, job, serving_mode}`:

| `serving_mode` | What it is | Recognised by |
|---|---|---|
| `standalone` | plain `vllm serve`: one engine does prefill and decode | no Dynamo labels, no prefill/decode role |
| `aggregated` | a Dynamo worker that does both phases itself | a Dynamo worker in a deployment (`dynamo_namespace`) with no prefill worker |
| `disaggregated` | prefill and decode in separate engines, KV cache over NIXL | a Dynamo worker in a deployment with a prefill worker, or a plain engine labelled `dyn_role=prefill\|decode` |

`promtool test rules prometheus/tests/serving_mode_test.yml` covers all three. Every dashboard join keeps
the untagged series as a fallback: a Prometheus without the rule loses the tag, never the data. A P/D
decode worker that starts before its prefill worker is briefly tagged `aggregated`.

Where it shows: **vLLM Inference** has *Serving mode* and *Role* columns, and TTFT, E2E and ITL are
grouped by model, mode and role (before, P/D's prefill and decode engines merged into one line). Its
**Models → Port** table lists every engine seen in the selected range, with *Last seen*, so a mode that
was switched off stays listed. **Quickview** tags every engine line. **Dynamo Overview** has one
*Serving mode* tile per deployment. The Dynamo engine panels leave out `standalone` engines.

## The dashboards

| Dashboard | Answers | Open rows |
|---|---|---|
| **Overview** `dynamo-orchestration` | Is it healthy right now? | At a glance (serving mode, TTFT and TPOT avg + p95, success rate, active requests) · throughput per worker · latency and the KV hop · the two cards |
| **Latency & queueing** `dynamo-latency` | Where did the time go? | client latency (TTFT, inter-token, end to end) · inside the vLLM engines (routing cost, engine latency and queue time per role) |
| **Disaggregation & KV hop** `dynamo-nixl` | Did the hop pay off? | what the hop cost (KV transfer latency, bytes/s, rate, failures) · did it pay off (KV reuse, prefill work saved, router KV hit rate) |
| **Internals & per-worker** `dynamo-internals` | What did Dynamo do? | vLLM engines per role (running vs waiting, tokens/s, KV cache) · scheduling (work per worker, concurrent sequences vs `max_num_seqs`) |
| **vLLM Inference** (Phase 1) | Every vLLM engine, any mode | Models → Port, requests, KV cache, tokens/s, TTFT / E2E / ITL percentiles |
| **Quickview**, **XPU Manager**, **System Resources** (Phase 1) | Cards and host | per card and per node |

Each Dynamo view opens on a few headline rows; everything else is in collapsed **Details** rows (Grafana
runs no queries until a row is opened). The Dynamo views are generated by
`scripts/gen-dynamo-dashboards.py`: **edit the script, never the JSON**, because provisioning reloads from
disk and discards UI edits. `scripts/add-newtab-links.py` gives every panel an "Open in new tab" link
that keeps the time range and variables; the generator calls it.

### Reading the numbers

- **avg vs p95.** `avg` is exact (sum ÷ count) and matches the frontend log even for one request. `p95` is
  estimated from histogram buckets and needs many requests; for one request it reads high.
- **Per-second panels** spread events over the ~15 s rate window and need steady traffic.
- **TTFT** on the Dynamo views is the client's: routing, prefill, the KV hop and the first decode step.
  The vLLM engine's own TTFT (Latency) leaves out the parts before the engine.
- **Compute engine busy** is the share of time a card's compute engines had work, not arithmetic
  saturation: memory-bound decode reads ~100% under load.
- **Copy engine busy is not the KV transfer.** Read the hop from the NIXL panels.
- **No memory or PCIe bandwidth:** the Arc Pro B70 driver reports neither.

### Kubernetes changes per view

- **Overview** holds the shared pieces: process identity `dyn_proc` (`pod` on Kubernetes, port on
  Docker); worker naming by card (`prefill · gpu-0 <node>`, falling back to `worker_id`); node + card
  dropdowns; per-card selectors `{node=~"$prefill_node",pci_bdf="$prefill_card"}`; both-cards panels as an
  `or` of two node+card selectors, so a shared card is counted once.
- **Latency**: engine latency is grouped by Dynamo's own `worker_id`, unique across pods and nodes,
  so it needed no change; the worker admission queue moves to `dyn_proc`.
- **Disaggregation**: every per-card series follows its role's node+card selector, since prefill and
  decode usually sit on different nodes in production; KV panels without `worker_id` are named by card, or
  by pod name rather than a pod IP that changes on every reschedule.
- **Internals**: 18 queries were keyed on the scraped port and drew every worker pod as one
  "port 9090" line; all move to `dyn_proc`. The components table gains Node and Pod columns, and cards
  show as `gpu-N`, never a PCI address.
- **Quickview**: engines named by pod; CPU and RAM per node.

### Query rules worth keeping

| Rule | Why |
|---|---|
| Aggregate on `worker_id`, never `instance` | a worker scraped twice would double every `sum()` |
| Divide by `(denominator > 0)`, never `clamp_min(…, 1)` | exact below 1 req/s, and *No data* (not a red 0%) when idle |
| "must be 0" counters end in `or vector(0)` | they don't exist before their first event |
| Count workers from `dynamo_component_inflight_requests` | `uptime_seconds` has no `dynamo_component` label |
| Select cards by `(node, pci_bdf)`, show them as `gpu-N` | xpumd names a card differently per metric family; the PCI address never moves |
| Host and card limits come from the metrics | e.g. a power gauge's maximum is the card's power cap, never a typed-in number |

## Security

Reviewed against the secure-configuration baseline of the Phase 1 Docker stack.

- **Nothing on the serving path authenticates:** not the OpenAI APIs, the workers' system port, NIXL, the
  KV-event publisher, xpumd, node-exporter or Prometheus. Each workload namespace has a **NetworkPolicy**
  that admits only itself, `monitoring` (and, for Dynamo, `dynamo-system`). It needs a CNI that enforces
  NetworkPolicy (Calico, Cilium, k3s's built-in); Flannel ignores it.
- **Exporters on the node's address** (host network, which no NetworkPolicy covers): firewall 9471 and
  9100 to the Prometheus host.
- **Least privilege:** every pod drops all capabilities and cannot escalate privileges, and the model cache
  is mounted read-only. The GPU arrives through the DRA claim, so nothing is privileged. The frontend and
  the monitoring pods also run under the runtime's default seccomp filter. The vLLM workers cannot: oneCCL
  needs `pidfd_open` / `pidfd_getfd`, which that filter blocks, and the engine then fails at start with
  "opendir failed: could not open device directory". xpumd keeps `SYS_ADMIN` (Level Zero's PMU access), as
  on Docker.
- **The card labeler** patches pods, and a patch can change a running pod's image. It may only do so in
  namespaces that grant it a RoleBinding (both workload manifests do), and a ValidatingAdmissionPolicy
  refuses any change it makes except the `dyn-card` label. Its image is pinned by digest. The setup
  scripts delete the cluster-wide binding earlier versions created.
- **The discovery token** (option B) reads every pod spec in the cluster. It is gitignored and written
  owned by Prometheus's container user, mode 0400. The in-cluster Prometheus uses its own projected token.
- **The in-cluster Prometheus and Grafana** (option A) have no authentication either: a NetworkPolicy in
  `monitoring` admits only that namespace, and you reach them with `kubectl port-forward`.
- **No API token where none is needed:** xpumd, node-exporter, Grafana and standalone vLLM set
  `automountServiceAccountToken: false`. The Dynamo pods keep theirs: the operator manages their
  service account.
- **GPU admin access is per namespace:** the `monitoring` namespace carries
  `resource.kubernetes.io/admin-access: "true"` so xpumd can read every card. Any pod created there can claim
  the same access, so allow only cluster admins to create pods in `monitoring`.
- **Images are pinned by digest**, except `xpu-dynamo:phase2`, which you build yourself
  (`docker/Dockerfile.xpu-dynamo`, its base pinned by digest).

## Limits

- **One card per worker is labelled.** A pod with several GPUs (tensor parallel) gets no `dyn_card` and is
  drawn by `worker_id`; the card dropdowns then list every card.
- **Up to 8 cards per node** get names (`gpu-0`…`gpu-7`); any number of nodes.
- **DRA cannot see Docker tenants:** on a shared node it can hand out a card a Docker vLLM is using.
- **The node dropdowns pick one node per role.** Role-level panels (latency, throughput, queues) already
  aggregate across all nodes.
- **Updating P/D in place on a node with no spare card deadlocks:** the new workers wait for cards the old
  ones still hold. Bring the deployment down first. Standalone uses `Recreate` for the
  same reason.

## Verified

On the single-node test host (2× Arc Pro B70):

- **2026-10-13:** `promtool` accepts the config with every Kubernetes job and all rules; the node-aware
  `gpu:*` rules return exactly what the old rules recorded; the `dynamo-k8s` relabelling over the live
  pods' metadata gives one target per role with the right labels, drops the `nixl` port and non-Dynamo
  pods, and turns an aggregated `worker` into `decode`; every dashboard query parses against the live
  Prometheus.
- **2026-11-02, with the hardened manifests (option B):** P/D and standalone each pass nine
  checks (pods, Services, API, monitoring pods, one Prometheus target per pod, serving-mode tag, cards
  labelled, P/D on two different cards, xpumd seeing each card once, Grafana). Demo requests show on vLLM
  Inference and the Dynamo views, and Models → Port lists both modes across a switch.

- **2026-12-04 to 07, vLLM XPU 0.34.0 + ai-dynamo 1.7.1** (this image): ai-dynamo 1.4.1 does not run on vLLM
  0.34 (its scheduler reads a field vLLM 0.34 removed), 1.7.1 does. P/D served every request, tagged
  `disaggregated`, KV transfer ~6 ms per request; every dashboard query returned the same data as on
  vLLM 0.27.1 + ai-dynamo 1.4.1; a 60-minute soak: 110/110 requests, 0 restarts. Critical CVEs in the
  image's Python libraries: 13 → 0 (Trivy).
- **2026-12-09, end to end from a fresh deployment** (vLLM 0.27.1 + ai-dynamo 1.4.1 image): standalone vLLM
  and standalone SGLang on Docker, P/D and standalone vLLM on Kubernetes, each under 1, 4 and 32
  requests at once; both mode switches; Phase 1 ↔ Kubernetes monitoring and back; option A (in-cluster
  Prometheus and Grafana); a 30-minute P/D soak. 1,102/1,102 requests, 0 restarts, 0 parse errors in
  535 dashboard query checks.

Not yet run: kube-prometheus-stack, and more than one node.
