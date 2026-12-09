# Release notes

## v2.0.0: vLLM on Kubernetes, Dynamo prefill/decode and SGLang (Phase 2)

Phase 2 extends the single-node Docker stack to **vLLM on Kubernetes**, in two serving modes, and monitors both with the same dashboards. Phase 1 is unchanged by default: `docker compose up -d` still gives the same four-container stack.

### Serving modes on Kubernetes

| Mode | What runs | Manifest |
|---|---|---|
| **Standalone** | One plain `vllm serve` engine per pod, one GPU per pod | `k8s/vllm/standalone.yaml` |
| **Disaggregated prefill/decode (P/D)** | NVIDIA Dynamo on Intel XPU: a frontend, a prefill worker and a decode worker, one GPU per worker. The KV cache moves from the prefill card to the decode card over NIXL | `k8s/dynamo/disagg.yaml` |

Both take whichever GPUs are free, through the Intel GPU DRA driver (Dynamic Resource Allocation); no card is pinned in the manifests. Both run the `xpu-dynamo:phase2` image, built from `docker/Dockerfile.xpu-dynamo`: the public `vllm/vllm-openai-xpu:v0.34.0` image plus `ai-dynamo` 1.7.1.

### Monitoring on Kubernetes

- **xpumd and node-exporter DaemonSets** on every node. xpumd sees every card through a DRA claim with admin access.
- **A card labeler** that labels each GPU pod with the PCI address of the card it was given, so dashboards show which card each engine is using.
- **Two ways to run Prometheus and Grafana:**
  - keep the Docker stack and point its Prometheus at the cluster (`k8s/monitoring/enable-k8s-monitoring.sh`, and `--off` to return to Phase 1), or
  - run both inside the cluster (`k8s/monitoring/deploy-in-cluster.sh`).
- **PodMonitors** for clusters that run the Prometheus Operator.
- **Read-only discovery:** Prometheus may only list and watch pods and nodes. Its token is readable only by Prometheus.

### Serving-mode tag

A recording rule tags every engine **standalone**, **aggregated** or **disaggregated**. Dashboards and alerts can then tell the modes apart on Docker and on Kubernetes alike.

### Dashboards

New Dynamo P/D views:

- **Dynamo P/D — Overview**: serving mode, TTFT and TPOT against targets, throughput per role, the KV hop, and both cards side by side.
- **Dynamo P/D — Latency & queueing**: where the time goes: queueing, prefill, decode, per-request latency.
- **Dynamo P/D — Disaggregation & the KV hop**: NIXL transfer time and size, KV cache use per worker, router KV hit rate.
- **Dynamo P/D — Internals & per-worker detail**: router, scheduling, errors and restarts per worker.

The existing **Quickview**, **vLLM Inference**, **Intel XPU Manager v2** and **System Resources** dashboards now name engines by pod and node on Kubernetes, show the serving mode, and read GPU and KV units correctly.

### SGLang (single node)

- A scrape job for SGLang engines started with `--enable-metrics`. Port 8002 is reserved for SGLang; 30000–30008 is SGLang's own default range.
- An **SGLang Inference** dashboard, the vLLM Inference view built for SGLang's metrics.
- `tests/sglang/verify.py`, an end-to-end check of a running engine.
- `docs/SGLANG.md`, covering how to serve and monitor SGLang on Intel XPU.

SGLang is supported on a single node only.

### Supply chain

- Every image is public: Docker Hub or GitHub Container Registry.
- The Kubernetes manifests and the Dockerfile pin every image by digest.
- The CI workflow produces a Trivy SPDX SBOM for every image the repository deploys: Compose, the Kubernetes manifests, and the Dockerfile's base. It also merges them into one valid SPDX document.

### Compatibility

| Component | Version |
|---|---|
| Intel XPU Manager | 2.0 (`xpumd` v2.0.0 on Docker, v2.0.1 on Kubernetes) |
| Kubernetes | 1.34 or later, with the Intel GPU DRA driver 0.11.0 or later |
| Dynamo (P/D only) | Dynamo platform operator on the cluster; `ai-dynamo` 1.7.1 in the image |
| vLLM | 0.34.0 for XPU in the Kubernetes image |
| GPUs | Intel Arc Pro B70 |

The full image list, with tags and digests, is in the README under **Tested with**.

### Getting started

```bash
git clone https://github.com/intel/full-system-monitoring.git
cd full-system-monitoring
docker compose up -d                      # Phase 1, as before
```

Then, on a host with a Kubernetes cluster, follow [docs/k8s/RUNBOOK.md](docs/k8s/RUNBOOK.md). It covers the image, monitoring, P/D, standalone and switching between the modes. The design, label contract, security and limits are in [docs/PHASE2-DESIGN.md](docs/PHASE2-DESIGN.md).

### Upgrading from v1.0.1

1. **Stop the old stack first.** Run `docker compose down` in the v1.0.1 checkout; the volumes are kept. The container names are fixed (`xpumd`, `node-exporter`, `intel-xpu-prometheus`, `intel-xpu-grafana`), so the new stack cannot start while the old one runs.
2. **Port 8002 is now SGLang's.** The `vllm` scrape job covers ports 8000–8001 and 8003–8008; 8002 belongs to the new `sglang` job. If you serve vLLM on 8002, move it to another port in that range, or it will no longer be monitored.
3. **The Compose project name is now fixed** to `full-system-monitoring`; in v1.0.1 it came from the clone directory. Volume names change with it, so Prometheus history and Grafana state start empty. To keep the old volumes, start with the old project name: `docker compose -p xe-full-stack-monitoring up -d`. Prometheus keeps 1 day of history by default, so there is usually little to carry over.
4. **`xpumd` now has resource limits** of 256 MB of memory and 0.5 CPU, the same ceiling as its Kubernetes DaemonSet.

### Notes

- `xpu-dynamo:phase2` is not published. Build it from `docker/Dockerfile.xpu-dynamo` and import it into each node's containerd, as the runbook shows.
- On a two-card node only one mode runs at a time: P/D takes both cards, standalone takes one.
- Each worker is labelled with one card. A pod that holds several GPUs (tensor parallel) is shown by worker ID instead.
- As shipped, each Kubernetes engine uses 15 % of a card and at most 4 requests at a time (`--gpu-memory-utilization`, `--max-num-seqs`). Raise both for higher throughput.
- For 5 minutes after Prometheus restarts during a mode switch, series from the previous configuration are still in its lookback window, so each GPU is counted twice until they age out.
- XPU Manager exports no memory-bandwidth metric for Arc Pro B70, so those panels stay empty.

---

## v1.0.1 (2026-09-25)

First public release of **Xe Full Stack Monitoring** — a ready-to-run observability stack for Intel Xe GPU hosts.

One `docker compose up -d` brings up Intel XPU Manager, Prometheus and Grafana, with four pre-built dashboards and no login to configure.

### What's in it

| Component | Role |
|---|---|
| **Intel XPU Manager (`xpumd`)** | Per-card GPU utilization, VRAM, power, clocks, temperature |
| **Node Exporter** | Host CPU, RAM, disk, network |
| **Prometheus** | Scrapes every 5 s, with recording rules that derive friendly per-card labels |
| **Grafana** | Four provisioned dashboards, anonymous read-only access |

### Dashboards

- **Intel XPU Manager v2** — per-card utilization, VRAM, power, frequency, temperature, and per-engine-group breakdown
- **vLLM Inference** — requests running/waiting, KV-cache usage, tokens/sec, TTFT / end-to-end / inter-token latency at p50, p95, p99
- **System Resources** — host CPU, RAM, disk I/O, network
- **Quickview** — GPU, inference and host on one screen for triage

### Zero-config inference discovery

Prometheus pre-declares scrape targets on `localhost:8000`–`8008`, so an OpenAI-compatible server started on any of those ports is picked up within about 5 seconds. Ports with nothing behind them are simply marked down.

### Secure by default

Every listener binds to `127.0.0.1`, Grafana's anonymous role is `Viewer`, all four containers run with `cap_drop: ALL` and `no-new-privileges`, and node-exporter is read-only. Each default is overridable by environment variable — see the comments in `docker-compose.yml` before widening any of them.

### Requirements

- Linux host with one or more Intel GPUs, `/dev/dri/renderD*` present, `xe` or `i915` driver
- Docker Engine with Compose v2

### Getting started

```bash
git clone https://github.com/intel/full-system-monitoring.git
cd full-system-monitoring
docker compose up -d
```

Then open Grafana at `http://localhost:3000`. Full details in the [README](README.md), and [AGENT.md](AGENT.md) if you are driving this with an AI coding agent.

### Notes

- Prometheus retention is 1 day / 512 MB by default. Capture anything you need as evidence while it is on screen.
- `gpu:utilization` averages all GPU engine groups. During LLM inference only a couple are active, so the headline number reads low relative to compute saturation — judge load from power, clocks and tokens/sec as well.
- Third-party components (Intel XPU tooling, Prometheus, Grafana, vLLM) are referenced, not redistributed. See [NOTICE](NOTICE).
