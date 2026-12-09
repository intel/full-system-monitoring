#!/usr/bin/env python3
"""Generate grafana/dashboards/sglang-inference.json — the SGLang Inference dashboard.

    python3 scripts/gen-sglang-dashboard.py

Edit this script, never the JSON: provisioning reloads the file from disk and discards UI edits.

vLLM Inference is the REFERENCE, not the source: the same look (panel style, units, legends, the Models →
Port table) and the same core questions in the same places, so the two engines read alike and compare side
by side. Every panel is defined here, for SGLang's own metrics, so a change to vLLM Inference never changes
or breaks this dashboard. Below the shared core, an "SGLang engine" row shows what SGLang has and vLLM
Inference does not: where the token work goes (computed vs prefix cache vs decode), KV-cache tokens against
capacity, retracted requests, time per output token, completed requests.

Covers every SGLang engine the Phase 1 Prometheus scrapes on this host (job sglang). The serving mode comes
from prometheus/serving_mode.yml (sglang:engine_serving_mode); a standalone engine reads
`localhost:8002 · standalone`. The role column is the scrape target's dyn_role, as on vLLM Inference:
empty for a standalone engine.

Metric names pinned to sglang 0.5.24 (intel/sglang-dev, XPU), captured live on the 4x B70 host. Two label
facts every query respects:
  * scheduler gauges have one series per tp_rank / pp_rank / moe_ep_rank (and pid): collapsed per engine,
    or TP=2 draws two lines;
  * request counters and TTFT / E2E histograms split by is_streaming: summed away.
"""
import importlib.util
import json
import os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(REPO, "grafana", "dashboards", "sglang-inference.json")

DS = {"type": "prometheus", "uid": "prometheus"}
MODE = "sglang:engine_serving_mode"
RANKS = "tp_rank, pp_rank, moe_ep_rank, pid"
# Per-engine identity for sum-by queries: what the legends, the role and the mode join need.
ENGINE = "instance, job, model_name, engine_type, dyn_role, pod, node"

LEG = "{{instance}} · {{serving_mode}} {{dyn_role}}"
LEG_M = "{{model_name}} · {{serving_mode}} {{dyn_role}}"


# ── query helpers ─────────────────────────────────────────────────────────────

def gauge(metric):
    """One series per engine: collapse the rank labels a scheduler gauge carries."""
    return f"max without ({RANKS}) ({metric})"


def counter_rate(metric, by=ENGINE):
    return f"sum by ({by}) (rate({metric}[1m]))"


def tagged(inner):
    """`inner` with serving_mode joined on, as vLLM Inference does — plus one fix.

    A sample the rule has not tagged yet (an engine's first seconds, or history from before the rule was
    loaded) is tagged standalone here, as the rule would: every SGLang engine on a single node is. So it
    stays on the same line instead of drawing a second, untagged one.
    """
    untagged = f"(({inner}) unless on(instance, job) {MODE})"
    plain = f'label_replace({untagged}, "serving_mode", "standalone", "instance", ".*")'
    return f"(({inner}) * on(instance, job) group_left(serving_mode) {MODE}) or {plain}"


def quantile(q, metric):
    return (f"histogram_quantile({q}, sum by (le, model_name, serving_mode, dyn_role) "
            f"({tagged(f'rate({metric}_bucket[1m])')}))")


def per_request(hist):
    return f"rate({hist}_sum[1m]) / rate({hist}_count[1m])"


def models_table():
    seen = ("1000 * max by (instance, job, pod, node, model_name, dyn_role) "
            "(max_over_time(timestamp(sglang:num_running_reqs)[$__range:15s]))")
    mode = (f"(0 * topk by (instance, job) (1, max by (instance, job, serving_mode) "
            f"(max_over_time(timestamp({MODE})[$__range:15s]))) + 1)")
    return (f"({seen} * on(instance, job) group_left(serving_mode) {mode}) "
            f"or ({seen} unless on(instance, job) {mode})")


# Windowed prefix-cache hit rate, SGLang's own recipe (HELP of prefill_effective_tokens_total):
# rate(sum of *_hit modes) / rate(sum of all modes). Exact over the window, unlike the cache_hit_rate gauge.
_HIT_TOKENS = 'sglang:prefill_effective_tokens_total{mode=~".*_hit"}'   # no backslash in the f-string: Python < 3.12
CACHE_HIT = (f"{counter_rate(_HIT_TOKENS)} / "
             f"({counter_rate('sglang:prefill_effective_tokens_total')} > 0)")


# ── panels (vLLM Inference's style) ───────────────────────────────────────────

_ids = iter(range(1, 1000))


def target(expr, legend="", ref="A", **kw):
    t = {"refId": ref, "expr": expr, "legendFormat": legend, "datasource": DS}
    t.update(kw)
    return t


def ts(title, targets, x, y, w=6, h=7, unit=None, fill=20, desc=None, maxv=None, minv=None):
    defaults = {"color": {"mode": "palette-classic"}, "custom": {"fillOpacity": fill}}
    if unit:
        defaults["unit"] = unit
    if maxv is not None:
        defaults["max"] = maxv
    if minv is not None:
        defaults["min"] = minv
    p = {"id": next(_ids), "title": title, "type": "timeseries", "datasource": DS,
         "gridPos": {"h": h, "w": w, "x": x, "y": y}, "fieldConfig": {"defaults": defaults},
         "targets": [target(e, leg, chr(65 + i)) for i, (leg, e) in enumerate(targets)]}
    if desc:
        p["description"] = desc
    return p


def row(title, y):
    return {"id": next(_ids), "type": "row", "title": title, "collapsed": False,
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []}


def table(y):
    return {
        "id": next(_ids), "title": "Models → Port", "type": "table", "datasource": DS,
        "description": "Every SGLang engine that ran in the selected time range, not only the ones running "
                       "now. Last seen reads \"now\" for a running engine. Serving mode is the engine's latest "
                       "tag in the range.",
        "gridPos": {"h": 5, "w": 24, "x": 0, "y": y},
        "transformations": [{"id": "organize", "options": {
            "excludeByName": {"Time": True, "__name__": True, "job": True},
            "renameByName": {"model_name": "Model", "instance": "Endpoint (host:port)",
                             "serving_mode": "Serving mode", "dyn_role": "Role", "pod": "Pod",
                             "node": "Node", "Value": "Last seen"},
            "indexByName": {"model_name": 0, "instance": 1, "serving_mode": 2, "dyn_role": 3,
                            "pod": 4, "node": 5, "Value": 6}}}],
        "fieldConfig": {"defaults": {"custom": {"align": "left", "filterable": True}}, "overrides": [
            {"matcher": {"id": "byName", "options": "Last seen"},
             "properties": [{"id": "unit", "value": "dateTimeFromNow"}]}]},
        "options": {"showHeader": True, "cellHeight": "sm",
                    "sortBy": [{"displayName": "Last seen", "desc": True}]},
        "targets": [target(models_table(), format="table", instant=True)],
    }


def build():
    P = [row("SGLang Inference Metrics", 0), table(1)]

    # The shared core: the same four questions, in the same places, as vLLM Inference.
    y = 6
    P += [
        ts("Requests Running", [(LEG, tagged(gauge("sglang:num_running_reqs")))], 0, y,
           desc="Requests the engine is processing now (sglang:num_running_reqs). At --max-running-requests "
                "the engine is full."),
        ts("Requests Waiting (Queue)", [(LEG, tagged(gauge("sglang:num_queue_reqs")))], 6, y,
           desc="Requests waiting to start (sglang:num_queue_reqs). Should be 0; growing means more traffic "
                "than the engine can take."),
        ts("KV Cache Usage %", [(LEG, tagged(gauge("sglang:token_usage")))], 12, y, unit="percentunit",
           maxv=1, desc="Share of the KV cache pool in use (sglang:token_usage). Near 100%: no room for more "
                        "context, requests wait or are retracted."),
        ts("Tokens/sec (Generation)", [(LEG, tagged(counter_rate("sglang:generation_tokens_total")))], 18, y,
           unit="tok/s", desc="Output tokens per second (sglang:generation_tokens_total)."),
    ]
    y += 7
    P += [
        ts("Tokens per Request (avg)", [
            (LEG_M + " (output)", tagged(per_request("sglang:generation_tokens_histogram"))),
            (LEG_M + " (input)", tagged(per_request("sglang:prompt_tokens_histogram"))),
        ], 0, y, w=8, desc="Average prompt (input) and answer (output) tokens per request: the shape of the "
                           "traffic."),
        ts("Prefix cache hit rate", [(LEG, tagged(CACHE_HIT))], 8, y, w=8, unit="percentunit", maxv=1, minv=0,
           desc="Share of prompt tokens served from SGLang's RadixAttention prefix cache instead of being "
                "computed, over the window (SGLang's recipe: *_hit / all modes of "
                "sglang:prefill_effective_tokens_total). High when requests share a prefix — system prompt, "
                "chat history; 0% for unrelated prompts."),
        ts("Queue time p95", [(LEG_M, quantile("0.95", "sglang:queue_time_seconds"))], 16, y, w=8, unit="s",
           fill=10, desc="Time a request waits in the scheduler before its first forward pass "
                         "(sglang:queue_time_seconds). Climbs before TTFT does when the engine saturates."),
    ]
    y += 7

    # Latency rows: as vLLM Inference.
    for name, short, metric in (("Time to First Token (TTFT)", "TTFT", "sglang:time_to_first_token_seconds"),
                                ("End-to-End Request Latency", "E2E Latency", "sglang:e2e_request_latency_seconds"),
                                ("Inter-Token Latency (ITL)", "ITL", "sglang:inter_token_latency_seconds")):
        P.append(row(name, y))
        y += 1
        for i, (q, pname) in enumerate((("0.5", "p50"), ("0.95", "p95"), ("0.99", "p99"))):
            P.append(ts(f"{short} {pname}", [(LEG_M, quantile(q, metric))], 8 * i, y, w=8, unit="s", fill=10))
        y += 7

    # What SGLang has and vLLM Inference does not show.
    P.append(row("SGLang engine", y))
    y += 1
    P += [
        ts("Token work: computed vs cached vs decode",
           [("{{mode}} · " + LEG, tagged(counter_rate("sglang:realtime_tokens_total", by=ENGINE + ", mode")))],
           0, y, w=8, unit="tok/s",
           desc="Where the GPU's token work goes (sglang:realtime_tokens_total): prefill_compute = prompt tokens "
                "computed, prefill_cache = prompt tokens taken from the prefix cache (free), decode = output "
                "tokens generated."),
        ts("KV cache tokens: used vs capacity", [
            ("used · " + LEG, tagged(gauge("sglang:kv_used_tokens"))),
            ("capacity · " + LEG, tagged(gauge("sglang:max_total_num_tokens"))),
        ], 8, y, w=8, unit="short", fill=10,
           desc="Token slots in use in the KV cache pool against the pool size (sglang:kv_used_tokens, "
                "sglang:max_total_num_tokens). The pool is set by --mem-fraction-static."),
        ts("Retracted requests", [(LEG, tagged(gauge("sglang:num_retracted_reqs")))], 16, y, w=8, minv=0,
           desc="Requests SGLang pulled back out of the batch because the KV cache ran out "
                "(sglang:num_retracted_reqs); they are recomputed later. Should be 0: non-zero means the KV cache "
                "is too small for the load."),
    ]
    y += 7
    P += [
        ts("Time per Output Token (TPOT)", [
            ("p50 · " + LEG_M, quantile("0.5", "sglang:request_time_per_output_token_seconds")),
            ("p95 · " + LEG_M, quantile("0.95", "sglang:request_time_per_output_token_seconds")),
        ], 0, y, w=12, unit="s", fill=10,
           desc="Per request, (finish − first token) ÷ (output tokens − 1) (sglang:request_time_per_output_token_"
                "seconds): a request's average typing speed, where ITL is each gap."),
        ts("Requests completed /s", [(LEG, tagged(counter_rate("sglang:num_requests_total")))], 12, y, w=12,
           unit="reqps", desc="Requests finished per second (sglang:num_requests_total)."),
    ]
    return P


def dashboard():
    return {
        "uid": "sglang-inference",
        "title": "SGLang Inference — Single Node",
        "tags": ["sglang", "inference"],
        "timezone": "browser", "refresh": "5s", "time": {"from": "now-15m", "to": "now"},
        "id": None, "schemaVersion": 39, "templating": {"list": []},
        "links": [
            {"title": "vLLM Inference", "url": "/d/vllm-inference", "type": "link", "icon": "external link",
             "targetBlank": True, "tooltip": "vLLM engines"},
            {"title": "Quickview", "url": "/d/xpumd-quickview", "type": "link", "icon": "external link",
             "targetBlank": True, "tooltip": "GPU + engines quickview"},
            {"title": "GPU Dashboard", "url": "/d/xpumd-single-node", "type": "link", "icon": "external link",
             "targetBlank": True, "tooltip": "GPU metrics"},
            {"title": "System Resources", "url": "/d/system-resources", "type": "link", "icon": "external link",
             "targetBlank": True, "tooltip": "CPU/RAM/Disk"},
        ],
        "panels": build(),
    }


def main():
    with open(OUT, "w") as f:
        json.dump(dashboard(), f, indent=2, ensure_ascii=False)
        f.write("\n")
    spec = importlib.util.spec_from_file_location("_newtab", os.path.join(REPO, "scripts", "add-newtab-links.py"))
    newtab = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(newtab)
    newtab.process(OUT)
    print(f"wrote {os.path.relpath(OUT, REPO)}")


if __name__ == "__main__":
    main()
