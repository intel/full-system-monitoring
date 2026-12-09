# SGLang inference on Intel XPU: serving and monitoring

The Phase 1 stack (Docker, single host) monitors a standalone SGLang engine the way it monitors a standalone
vLLM engine: same scrape model, same serving-mode tag, and an **SGLang Inference** dashboard that is vLLM
Inference for SGLang. **Single node only:** one engine per card, in Docker on the GPU host. SGLang on
Kubernetes and SGLang behind Dynamo are not covered. This page covers what works on XPU, what was added, the
metrics, the dashboard and the tests.

| | |
|---|---|
| Image | `intel/sglang-dev@sha256:ea9ae4cc…` from Docker Hub, used as is: sglang **0.5.24.dev637** (upstream `sgl-project/sglang` at `77c3bcbe2`), `sglang-kernel-xpu` 0.5.0, torch 2.14.0+xpu. Pinned by digest: the tag is a moving dev build |
| Tested on | `asrock-4-b70-rnb`, 4× Arc Pro B70, Docker, 2026-11-04. Model Qwen/Qwen3-0.6B, ~15% of one card |

## What works on XPU

| | Works | How it was checked |
|---|---|---|
| **Standalone** `sglang.launch_server` | yes | real completions; on the GPU (card power 57 → 117 W, compute engines ~100% busy under load); `sglang:*` on `/metrics` of the API port |

Run it on the GPU host, on card 0 and the repo's SGLang port 8002 (the Phase 1 Prometheus already scrapes it):

```bash
docker run -d --name sglang --net=host --ipc=host --device /dev/dri \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  -e SYCL_UR_USE_LEVEL_ZERO_V2=0 -e ZE_AFFINITY_MASK=0 \
  intel/sglang-dev@sha256:ea9ae4cc854515ebba831b0614393149354d8eb946003ef144897efd054b40e1 \
  python3 -m sglang.launch_server --model-path Qwen/Qwen3-0.6B --host 127.0.0.1 --port 8002 \
    --device xpu --attention-backend intel_xpu --disable-overlap-schedule --page-size 64 \
    --mem-fraction-static 0.15 --enable-metrics
```

`--host 127.0.0.1`: the engine authenticates no one, so it listens on loopback, as the rest of the stack
does; reach it from another machine through the SSH tunnel (README → *Remote access*).

| Flag / env | Why |
|---|---|
| `--device xpu` | the model on the Intel GPU, not CUDA |
| `--attention-backend intel_xpu` | Intel's attention kernels |
| `--disable-overlap-schedule` | overlapped scheduling stalls on XPU |
| `--page-size 64` | the KV page size that holds up best on Battlemage |
| `--enable-metrics` | `sglang:*` on `/metrics`; without it the target is up and empty |
| `--mem-fraction-static` | share of the card SGLang takes for weights and KV cache; lower it on a shared card |
| `SYCL_UR_USE_LEVEL_ZERO_V2=0` | the v2 Level Zero adapter mis-discovers Battlemage cards |
| `ZE_AFFINITY_MASK` | which card the engine sees |

### Not supported on XPU, and why

| What | Why |
|---|---|
| AWQ quantisation | returns HTTP 200 with garbage text: it fails silently. Use BF16 or `fp8` |

## What was added

| File | What |
|---|---|
| `prometheus/prometheus.yml` | `sglang` job (localhost:8002, and 30000–30008); 8002 taken out of the `vllm` job |
| `prometheus/serving_mode.yml` | `sglang:engine_serving_mode`: every SGLang engine is `standalone` |
| `prometheus/tests/serving_mode_test.yml` | the SGLang case |
| `scripts/gen-sglang-dashboard.py` → `grafana/dashboards/sglang-inference.json` | the **SGLang Inference** dashboard (vLLM Inference as reference, SGLang's own metrics) |
| the four Phase 1 dashboards | an *SGLang Inference* link in the header |
| `tests/sglang/verify.py` | the end-to-end check (see *Testing*) |

## Scraping

The `sglang` job scrapes **8002**, this repo's SGLang port, and SGLang's own default range **30000–30008**,
every 5 s. 8002 is taken out of the `vllm` job (which keeps 8000–8001 and 8003–8008), so the engine is
scraped once and labelled `job="sglang"`. Start an engine on any of them with `--enable-metrics` and it appears within
seconds; ports with no engine are simply *down*.

## Metrics: what SGLang exports, and how it maps

| Question | vLLM | SGLang |
|---|---|---|
| running / waiting | `vllm:num_requests_running` / `_waiting` | `sglang:num_running_reqs` / `num_queue_reqs` |
| KV cache in use | `vllm:kv_cache_usage_perc` | `sglang:token_usage` (0–1) |
| tokens | `vllm:prompt_tokens_total`, `generation_tokens_total` | same names |
| tokens per request | `vllm:request_prompt_tokens`, `request_generation_tokens` | `sglang:prompt_tokens_histogram`, `generation_tokens_histogram` |
| TTFT, ITL, E2E, TPOT | `vllm:time_to_first_token_seconds`, … | same names |
| queue time | `vllm:request_queue_time_seconds` | `sglang:queue_time_seconds` |
| prefix cache | `vllm:prefix_cache_hits_total` / `_queries_total` | `sglang:cache_hit_rate` (RadixAttention) |

SGLang exports about 80 `sglang:*` families; the table lists the ones with a vLLM counterpart. Two label
facts every query has to respect:

- **Scheduler gauges have one series per `tp_rank` / `pp_rank` / `moe_ep_rank`** (and `pid` on some):
  collapse them per engine, or TP=2 draws two lines and doubles a sum.
- **Request counters and TTFT / E2E split by `is_streaming`**: sum it away.

## Serving mode

`prometheus/serving_mode.yml` records `sglang:engine_serving_mode{instance, job, serving_mode}`, the
counterpart of `vllm:engine_serving_mode`. On a single node every SGLang engine is **`standalone`**: one
engine does prefill and decode (SGLang labels its series `engine_type="unified"`).

## The SGLang Inference dashboard

`/d/sglang-inference`. **vLLM Inference is the reference:** the same look and the same core panels in the
same places, so the two engines read alike and can be compared side by side. But the dashboard is its own:
`scripts/gen-sglang-dashboard.py` defines every panel for SGLang's metrics, so a change to vLLM Inference
never changes it. Below the shared core it adds what SGLang has and vLLM Inference does not show. Edit the
script, never the JSON.

| Panel | Shows | Read it as |
|---|---|---|
| **Models → Port** | every SGLang engine seen in the time range: model, endpoint, serving mode, *Last seen* | the inventory; *Last seen* "now" means live |
| **Requests Running** | requests being processed | at `--max-running-requests` the engine is full |
| **Requests Waiting (Queue)** | requests waiting to start | should be 0; growing means more traffic than capacity |
| **KV Cache Usage %** | share of the KV cache in use | near 100%: no room for more context |
| **Tokens/sec (Generation)** | output tokens per second | throughput |
| **Tokens per Request (avg)** | input and output tokens per request | the shape of the traffic |
| **Prefix cache hit rate** | share of prompt tokens served from SGLang's prefix cache | the main reason to run SGLang: high when requests share a prefix (system prompt, chat history) |
| **Queue time p95** | wait in the scheduler before the first forward pass | climbs before TTFT does when the engine saturates |
| **TTFT p50 / p95 / p99** | time to the first output token | "how long before it starts typing" |
| **E2E Latency p50 / p95 / p99** | request in to last token out | grows with answer length |
| **ITL p50 / p95 / p99** | time between output tokens | typing speed once the answer starts |
| *SGLang engine:* **Token work** | tokens per second computed in prefill, taken from the prefix cache, and decoded | how much prompt work the cache saves |
| **KV cache tokens: used vs capacity** | token slots in use against the pool size | the pool is set by `--mem-fraction-static` |
| **Retracted requests** | requests pulled back out of the batch because the KV cache ran out | should be 0; non-zero: the cache is too small for the load |
| **Time per Output Token (TPOT)** | per request, average time per output token, p50 / p95 | a request's typing speed, where ITL is each gap |
| **Requests completed /s** | requests finished per second | request throughput |

A standalone engine reads `localhost:8002 · standalone` in every legend. One difference from vLLM
Inference you cannot see: samples the serving-mode rule has not tagged yet (an engine's first seconds, or
history from before the rule was loaded) are tagged standalone too, so they stay on the same line instead of
drawing a second, untagged one.

## Testing

| Test | Runs | Needs |
|---|---|---|
| `promtool test rules prometheus/tests/serving_mode_test.yml` | the serving-mode tags, from synthetic series | promtool only |
| `tests/sglang/verify.py --api http://localhost:8002 [--prom …]` | against a live engine: API returns real text; traffic; target up; tagged `standalone`; every SGLang Inference query parses and the core panels have data | a running engine and its Prometheus |

Result on the 4× B70 host, 2026-11-04 / 05: **pass**. Tagged `standalone`; SGLang Inference 25/25 queries
with data; the long-running engine (now on :8002) re-checked against the stack's own Prometheus.

## Limits

- **TP > 1 is aggregated but not run live:** gauges are collapsed over `tp_rank`.
- **Single node only:** no Kubernetes manifest and no Dynamo (aggregated or P/D) support.
- **Image tag:** `intel/sglang-dev` is a moving dev build; use the digest above, which is the one tested.
