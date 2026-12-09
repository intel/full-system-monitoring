#!/usr/bin/env python3
"""Generate the four Dynamo dashboards under grafana/dashboards/.

Replaces the single 84-panel `gen-dynamo-dashboard.py`. Same metrics, same PromQL,
split by the question you are asking:

  dynamo-overview.json    uid dynamo-orchestration  is it healthy right now?  (gauges)
  dynamo-latency.json     uid dynamo-latency        where did the time go?    (graphs)
  dynamo-nixl.json        uid dynamo-nixl           what did the KV hop cost? (graphs)
  dynamo-internals.json   uid dynamo-internals      debug surface             (graphs)

The overview keeps uid `dynamo-orchestration` so every existing bookmark, link
and cross-dashboard link lands on the new entry point instead of 404ing.

Form follows the data's job, not habit:
  * a value with a known limit  -> gauge (a meter against that limit)
  * a value with no limit       -> stat tile (a gauge with an invented max lies)
  * a handful of named magnitudes to compare -> bar gauge
  * shape over time is the point -> timeseries, and only then
So the overview is gauges and stat tiles with one small live strip at the bottom;
every other dashboard is graphs, because trends are what they are for.

Each view opens on a few headline rows; every other panel is kept, in collapsed
"Details" rows (Sheet.details()). Nothing is removed, and nothing is queried until opened.

Metric names/labels are taken from the ai-dynamo v1.4.1 source and checked live against
ai-dynamo 1.7.1, the version docker/Dockerfile.xpu-dynamo installs:
  docs/fern/pages/reference/observability/metrics-catalog.mdx
  docs/fern/pages/reference/observability/metric-labels.mdx
Only [Shared] labels are used (dynamo_namespace, dynamo_component, dynamo_endpoint,
model, worker_type, dp_rank, stage, phase, error_type) plus `worker_id`, so the same
dashboards work whether Dynamo runs as host processes or as k8s pods. No
kube-state-metrics / cAdvisor / DCGM joins.

Aggregations key on `worker_id`, never on `instance` — see ONE WORKER, TWO SCRAPE
TARGETS below for why that distinction is not cosmetic.
"""
import json
import os

DS = {"type": "prometheus", "uid": "${DS}"}
RI = "$__rate_interval"

# dynamo_component="backend" is the DECODE worker in disagg mode AND the combined
# worker in aggregated mode (historical name; see metric-labels.mdx "Component names").
DECODE = 'dynamo_component="backend",dynamo_endpoint="generate"'
PREFILL = 'dynamo_component="prefill",dynamo_endpoint="generate"'

M = '{model=~"$model"}'
FE_TTFT = "dynamo_frontend_time_to_first_token_seconds"
FE_ITL = "dynamo_frontend_inter_token_latency_seconds"
FE_E2E = "dynamo_frontend_request_duration_seconds"

# Engine (`vllm:*`) and NIXL (`vllm:nixl_*`) series reach Prometheus two ways, and the
# role label differs between them:
#   * scraped from a Dynamo worker's DYN_SYSTEM_PORT -> Dynamo injects
#     dynamo_component="prefill" | "backend"
#   * scraped from a plain engine port (the B70 host labels its targets)
#     -> dyn_role="prefill" | "decode"
# Grouping by a label that does not exist is legal in PromQL — it yields an empty
# value — so grouping by BOTH means one query covers either deployment.
#
# The third key is worker_id, NOT instance. `instance` looks like the obvious choice and
# is wrong: see the ONE WORKER, TWO SCRAPE TARGETS note below. worker_id is Dynamo's own
# worker identity, is injected on the metric rather than the target, and so survives both
# host and k8s deployments — verified present on dynamo_component_* AND vllm:* on the
# live B70 host, 2026-09-04.
ROLE_BY = "dynamo_component, dyn_role, worker_id"

# A plain `vllm serve` on the same Prometheus exports the same vllm:* families, so a
# role-split engine panel would also draw it — as a line with no role and no worker.
# prometheus/serving_mode.yml classifies every engine; Dynamo views drop the standalone
# ones. Missing rule file -> `unless` against nothing -> every series kept, as before.
STANDALONE = 'vllm:engine_serving_mode{serving_mode="standalone"}'


def dyn_only(inner):
    """`inner` without the series scraped from standalone vLLM engines."""
    return f"({inner} unless on(instance, job) {STANDALONE})"


ROLE_LEG = "{{dynamo_component}} {{dyn_role}} · {{worker_id}}"

# ── ONE WORKER, TWO SCRAPE TARGETS ────────────────────────────────────────────
# Verified on the live B70 host 2026-09-04: every Dynamo worker is scraped TWICE.
#   job "dynamo-worker"  localhost:8091   (static target in prometheus-node.yml)
#   job "vllm"           127.0.0.1:8091   (file_sd, discover-vllm-targets.py)
# Same process, same endpoint, two spellings of the same host. Prometheus therefore
# stores two copies of every series on those ports, differing only in `instance` and
# `job`. Measured: 4 scrape instances for 2 real workers, and
# sum(dynamo_component_request_bytes_total) = 1138840 against a true 569420 — exactly
# double.
#
# What this does and does not break:
#   SAFE     histogram_quantile() — scale-invariant, so doubling every bucket count
#            leaves the quantile unchanged. Every latency percentile is already right.
#   SAFE     sum/count averages (havg) — numerator and denominator double together.
#   SAFE     max() and any dynamo_frontend_* aggregate — the frontend is scraped once.
#   BROKEN   every absolute sum(): tokens/s, bytes/s, requests/s, queue depths, counts.
#   BROKEN   count(count by (instance) (...)) — reports twice the worker count.
#
# Fixed here rather than in the host's prometheus-node.yml on purpose: that config is
# shared with the Phase 1 vLLM dashboard, this repo's own docs say never to overwrite
# it, and collapsing duplicates in the query is a no-op wherever each worker is scraped
# once. These helpers are correct everywhere, not a host-specific patch.


def per_worker(inner, by=None, agg="sum"):
    """Aggregate over logical workers rather than scrape targets.

    `max by (worker_id, ...)` picks one copy per worker — identical copies, so which
    one is irrelevant — and the outer aggregation then sees each worker exactly once.
    """
    keys = ", ".join(dict.fromkeys(["worker_id"] + ([k.strip() for k in by.split(",")] if by else [])))
    outer = f" by ({by})" if by else ""
    return f"{agg}{outer}(max by ({keys}) ({inner}))"


def per_process(inner, by=None, agg="sum"):
    """Same, for the metrics that carry no worker_id.

    The work-handler and tokio gauges are unlabelled process-wide IntGauges, so there is
    no worker_id to group on. dyn_proc is the process identity instead:
      Docker      the scraped PORT, extracted from `instance` — the two duplicate
                  targets differ only in how the host is spelled, never in port.
      Kubernetes  the `pod` target label. Every worker pod serves on the same port, on
                  every node, so the port would fold all of them into one line; the pod
                  name is unique and survives the pod being rescheduled to another node.
                  The outer label_replace only matches when `pod` is set, so on Docker
                  it is a no-op.
    `[0-9]+` rather than `\\d+` deliberately: a character class needs no backslash, so
    nothing depends on PromQL string escaping.
    """
    keys = ", ".join(dict.fromkeys(["dyn_proc"] + ([k.strip() for k in by.split(",")] if by else [])))
    outer = f" by ({by})" if by else ""
    return (f"{agg}{outer}(max by ({keys}) (label_replace(label_replace({inner}, "
            '"dyn_proc", "$1", "instance", ".*:([0-9]+)"), '
            '"dyn_proc", "$1", "pod", "(.+)")))')


# ── NAMING A WORKER: gpu-N beats a 16-char hex id ─────────────────────────────
# A Dynamo worker_id ("3ee9a06927b0c81a") is the correct identity to aggregate on and a
# useless thing to read. Where the deployment labels its worker scrape targets with the
# card they run on — the B70 host sets dyn_card to the PCI address — a worker can be
# named by its GPU instead, using the same 0-based gpu-N the card dropdowns show.
#
# dynamo_component_uptime_seconds is the metric that carries BOTH worker_id and dyn_card,
# so it is the bridge; gpu:utilization turns the PCI address into hw_name. `* 0 + 1`
# keeps the left-hand side's value while borrowing the right-hand side's labels.
#
# The join is on (node, card), not the card alone. On a multi-node cluster every node
# has its own 0000:18:00.0, so a PCI address names a slot, not a GPU. Kubernetes targets
# carry `node` from pod discovery; Docker targets carry none, and node="" on both sides
# still matches, so a single host is unaffected.
_CARD_OF_WORKER = (
    'max by (worker_id, hw_name, dyn_role, node) ('
    'label_replace(max by (worker_id, dyn_card, dyn_role, node) '
    '(dynamo_component_uptime_seconds{dyn_card!=""}), '
    '"pci_bdf", "$1", "dyn_card", "(.+)")'
    ' * on(node, pci_bdf) group_left(hw_name) '
    '(max by (node, pci_bdf, hw_name) (gpu:utilization) * 0 + 1))'
)
_MAPPED_WORKERS = 'max by (worker_id) (dynamo_component_uptime_seconds{dyn_card!=""})'


def named_workers(inner, by="dynamo_component, worker_id", suffix=""):
    """One series per worker, labelled as well as the deployment allows.

    Returns TWO targets that are mutually exclusive by construction:
      rich  — workers that resolve to a card  ->  "prefill · gpu-0"
      plain — workers that do not             ->  "prefill · 3ee9a06927b0c81a"
    `unless on(worker_id)` is what keeps them disjoint, so no worker is ever drawn
    twice and a deployment with no dyn_card label still gets a complete panel.

    The outer `max by` also collapses duplicate scrapes of one worker — see ONE
    WORKER, TWO SCRAPE TARGETS.
    """
    base = f"max by ({by}) ({inner})"
    return [
        ("{{dyn_role}} · {{hw_name}} {{node}}" + suffix,
         f"{base}\n  * on(worker_id) group_left(hw_name, dyn_role, node) "
         f"({_CARD_OF_WORKER} * 0 + 1)"),
        ("{{dynamo_component}} · {{worker_id}}" + suffix,
         f"{base}\n  unless on(worker_id) ({_MAPPED_WORKERS})"),
    ]


# pci_bdf renamed to dyn_card so it joins directly against a worker target's card label.
_CARD_BY_BDF = ('label_replace(max by (node, pci_bdf, hw_name) (gpu:utilization), '
                '"dyn_card", "$1", "pci_bdf", "(.+)")')


def by_target(inner):
    """Adds `dyn_target`: the pod name on Kubernetes, the scrape address elsewhere.

    For the few metrics that carry neither worker_id nor dyn_card, the scrape target is
    the only identity left. On Kubernetes `instance` is a pod IP that changes on every
    reschedule and says nothing about which worker it is; the pod name does. On Docker
    there is no `pod`, so this is `instance`, exactly as before.
    """
    return (f'label_replace(label_replace({inner}, "dyn_target", "$1", "instance", "(.*)"), '
            '"dyn_target", "$1", "pod", "(.+)")')


def named_by_card(metric, by="dynamo_component, dp_rank", suffix=" · dp{{dp_rank}}"):
    """One series per worker for metrics that carry dyn_card but NO worker_id.

    dynamo_component_gpu_cache_usage_percent and dynamo_component_total_blocks identify
    themselves by component and dp_rank only — there is no worker_id to key on, so
    named_workers() cannot label them and they fall through to a bare component name.

    Selecting {dyn_card!=""} does two jobs at once: it keeps the card-labelled scrape so
    the GPU name is available to join, and it drops the duplicate scrape that carries no
    such label. One filter, both problems.

    The fallback keys on the scrape target (by_target: pod on Kubernetes, instance
    elsewhere) because that is genuinely all that is left when no card label exists; `unless on()` suppresses it whenever the rich form has
    any series at all, so the two never both draw.
    """
    rich = (f'max by ({by}, dyn_card, dyn_role, node) ({metric}{{dyn_card!=""}})'
            f'\n  * on(node, dyn_card) group_left(hw_name) ({_CARD_BY_BDF} * 0 + 1)')
    plain = (f'max by ({by}, dyn_target) ({by_target(metric)})'
             f'\n  unless on() (max({metric}{{dyn_card!=""}}))')
    return [("{{dyn_role}} · {{hw_name}} {{node}}" + suffix, rich),
            ("{{dynamo_component}} · {{dyn_target}}" + suffix, plain)]


def worker_count(component=None):
    """How many workers of a role are live, counted once each.

    NOT from dynamo_component_uptime_seconds, which is the obvious choice and is wrong:
    on the live B70 host that metric carries NO dynamo_component label at all (only
    worker_id / dyn_role / dyn_card), so filtering it by component matches nothing and
    every worker tile reads empty. dynamo_component_inflight_requests does carry the
    label, and as a gauge it exists for as long as the endpoint is registered — so it is
    a liveness signal, not a traffic signal, and reads correctly on an idle stack.
    """
    sel = f'dynamo_endpoint="generate"' + (
        f',dynamo_component="{component}"' if component else "")
    return f"count(count by (worker_id) (dynamo_component_inflight_requests{{{sel}}}))"

# Status colours are Grafana's semantic names, not hex. Grafana resolves them per
# theme, so the same threshold reads correctly on the light and the dark surface —
# a hardcoded hex would be a light-mode colour flipped into dark, which is exactly
# the thing to avoid. Every thresholded panel also states its target in the title,
# so state never rests on colour alone.
GOOD, WARN, BAD = "green", "orange", "red"


def steps(*pairs):
    """Threshold steps. steps(("green",None),("orange",400),("red",500))."""
    return {"mode": "absolute",
            "steps": [{"color": c, "value": v} for c, v in pairs]}


# ─────────────────────────────── PromQL helpers ───────────────────────────────

def quantiles(metric, extra="", scale=1000.0, model=True):
    """avg / p50 / p90 / p99 for a histogram, in ms when scale=1000."""
    sel = "{" + ",".join(filter(None, ['model=~"$model"' if model else "", extra])) + "}"
    mul = f" * {scale}" if scale != 1 else ""
    out = [("avg",
            f"sum(rate({metric}_sum{sel}[{RI}])) "
            f"/ (sum(rate({metric}_count{sel}[{RI}])) > 0){mul}")]
    for q in ("0.50", "0.90", "0.99"):
        out.append((f"p{q[2:]}",
                    f"histogram_quantile({q}, sum by (le) "
                    f"(rate({metric}_bucket{sel}[{RI}]))){mul}"))
    return out


def hq(metric, q, by=None, scale=1000, sel=""):
    """histogram_quantile over a `vllm:*`-style histogram, optionally split by role."""
    grp = f"{by}, le" if by else "le"
    mul = f"{scale:g} * " if scale != 1 else ""
    inner = f"rate({metric}_bucket{sel}[{RI}])"
    if by == ROLE_BY: inner = dyn_only(inner)
    return f"{mul}histogram_quantile({q}, sum by ({grp}) ({inner}))"


def havg(metric, by=None, scale=1000, sel=""):
    """Rate-weighted average of a histogram: sum/count."""
    grp = f" by ({by})" if by else ""
    mul = f"{scale:g} * " if scale != 1 else ""
    num, den = f"rate({metric}_sum{sel}[{RI}])", f"rate({metric}_count{sel}[{RI}])"
    if by == ROLE_BY: num, den = dyn_only(num), dyn_only(den)
    return f"{mul}sum{grp}({num}) / (sum{grp}({den}) > 0)"


def counter_any(metric, by=None, sel="", window=None):
    """rate() of a counter whose exact exported name we cannot pin down.

    The NIXL connector counters are reported by the engine, not by Dynamo, and the
    suffix has moved between vLLM releases (`_total`, bare, or a histogram `_sum`).
    An `or` chain picks whichever exists: the left operand yields no series when the
    name is absent, so evaluation falls through instead of erroring.
    """
    return " or ".join(per_worker(f"rate({metric}{sfx}{sel}[{window or RI}])", by=by)
                       for sfx in ("_total", "", "_sum"))


def counter_any_increase(metric, sel=""):
    """Absolute count over the dashboard window, for the same unpinnable counters.

    A "must stay at zero" tile wants a count, not a rate: one failure in half an
    hour is a rate of 0.0006/s, which rounds to a reassuring 0.
    """
    return " or ".join(per_worker(f"increase({metric}{sfx}{sel}[$__range])")
                       for sfx in ("_total", "", "_sum"))


def slo_p95(metric, unit_scale=1000):
    """p95 over the dashboard's whole time range — a window summary, not a rate."""
    return (f"{unit_scale} * histogram_quantile(0.95, sum by (le) "
            f"(rate({metric}_bucket{M}[$__range])))")


# ───────────────────────────────── the Sheet ──────────────────────────────────
# Every panel's y comes from a cursor, so panels are declared in reading order and
# there is no hand-maintained gridPos arithmetic. The old single-dashboard script
# needed three "shift everything below y by N" loops precisely because it built its
# rows out of order; four dashboards built top to bottom need none of that.

class Sheet:
    def __init__(self, uid, title, description, tags, refresh="10s",
                 window="now-30m", variables=("DS", "model")):
        self.uid, self.title, self.description = uid, title, description
        self.tags, self.refresh, self.window = tags, refresh, window
        self.variables = variables
        self.panels = []
        self._y = 0
        self._id = 0
        self._row_max = 0
        self._target = self.panels    # where _place() puts panels: the page, or a collapsed row

    # ── layout ──
    def nid(self):
        self._id += 1
        return self._id

    def row(self, title, collapsed=False):
        """Section header. Open rows are the headline; collapsed rows hold the detail.

        A collapsed row keeps its panels inside it (Grafana's format) and costs one line
        on the page: nothing is lost, it is one click away, and Grafana runs none of its
        queries until it is opened. Collapsed rows must come after every open row.
        """
        self._y += self._row_max
        self._row_max = 0
        row = {"id": self.nid(), "type": "row", "title": title, "collapsed": collapsed,
               "gridPos": {"h": 1, "w": 24, "x": 0, "y": self._y}, "panels": []}
        self.panels.append(row)
        self._target = row["panels"] if collapsed else self.panels
        self._y += 1

    def details(self, title):
        """A collapsed row: everything below it, up to the next row, starts hidden."""
        self.row(title, collapsed=True)

    def line(self):
        """Start a new band of panels below the tallest one placed so far."""
        self._y += self._row_max
        self._row_max = 0

    def _place(self, panel, x, w, h):
        panel["gridPos"] = {"h": h, "w": w, "x": x, "y": self._y}
        self._row_max = max(self._row_max, h)
        self._target.append(panel)

    # ── panel types ──
    def ts(self, title, x, w, h, targets, unit=None, desc=None, minv=0, maxv=None,
           stack=False, legend_table=True, overrides=None):
        custom = {"fillOpacity": 20, "showPoints": "never", "lineWidth": 1}
        if stack:
            custom["stacking"] = {"mode": "normal", "group": "A"}
        defaults = {"color": {"mode": "palette-classic"}, "custom": custom}
        if unit:
            defaults["unit"] = unit
        if minv is not None:
            defaults["min"] = minv
        if maxv is not None:
            defaults["max"] = maxv
        p = {
            "id": self.nid(), "type": "timeseries", "title": title, "datasource": DS,
            "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": l}
                        for i, (l, e) in enumerate(targets)],
            "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
            "options": {
                "legend": {"displayMode": "table" if legend_table else "list",
                           "placement": "bottom",
                           "calcs": ["lastNotNull", "max"] if legend_table else [],
                           "showLegend": True},
                "tooltip": {"mode": "multi", "sort": "desc"},
            },
        }
        if desc:
            p["description"] = desc
        self._place(p, x, w, h)

    def gauge(self, title, x, w, h, expr, minv, maxv, unit=None, thresholds=None,
              desc=None, decimals=None, legend=None, text_size=None):
        """A meter: one value against a known limit.

        Only ever used where that limit is real — an SLO, a 0-1 ratio, a thermal
        ceiling. A gauge over an unbounded quantity invents its own max and then
        reports a fraction of a number nobody chose; that is a stat tile's job.
        """
        defaults = {"min": minv, "max": maxv, "mappings": [],
                    "color": {"mode": "thresholds"},
                    "thresholds": thresholds or steps(("text", None))}
        if unit:
            defaults["unit"] = unit
        if decimals is not None:
            defaults["decimals"] = decimals
        p = {
            "id": self.nid(), "type": "gauge", "title": title, "datasource": DS,
            "targets": [{"refId": "A", "expr": expr, "instant": True,
                         "legendFormat": legend or ""}],
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {
                "reduceOptions": {"calcs": ["lastNotNull"], "fields": "",
                                  "values": False},
                # Threshold markers draw the limit on the track, so the reader sees
                # how much headroom is left and not merely which colour it is now.
                "showThresholdLabels": False, "showThresholdMarkers": True,
                "minVizWidth": 75, "minVizHeight": 75, "sizing": "auto",
            },
        }
        if text_size:
            p["options"]["text"] = {"valueSize": text_size}
        if desc:
            p["description"] = desc
        self._place(p, x, w, h)

    def stat(self, title, x, w, h, expr, unit=None, desc=None, mappings=None,
             decimals=None, color="value", text_size=None, thresholds=None,
             legend=None, graph=False, targets=None):
        defaults = {"color": {"mode": "thresholds" if thresholds else "fixed",
                              "fixedColor": "text"},
                    "mappings": mappings or [],
                    "thresholds": thresholds or steps(("text", None))}
        if unit:
            defaults["unit"] = unit
        if decimals is not None:
            defaults["decimals"] = decimals
        p = {
            "id": self.nid(), "type": "stat", "title": title, "datasource": DS,
            "targets": [{"refId": "A", "expr": expr, "instant": not graph,
                         "legendFormat": legend or ""}],
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "",
                                          "values": False},
                        "colorMode": color,
                        "graphMode": "area" if graph else "none",
                        "textMode": "auto", "justifyMode": "auto"},
        }
        if targets:   # several named values in one tile, e.g. [("avg", …), ("p95", …)]
            p["targets"] = [{"refId": chr(65 + i), "expr": e, "instant": not graph,
                             "legendFormat": l} for i, (l, e) in enumerate(targets)]
            p["options"]["textMode"] = "value_and_name"
        if text_size:
            p["options"]["text"] = {"valueSize": text_size}
        if desc:
            p["description"] = desc
        self._place(p, x, w, h)

    def bargauge(self, title, x, w, h, targets, unit=None, minv=0, maxv=None,
                 thresholds=None, desc=None, decimals=None, text_size=None):
        """A handful of named magnitudes, side by side.

        The form for "which of these is biggest right now" — the question four
        stacked timeseries answer badly and four separate gauges answer verbosely.
        """
        defaults = {"min": minv, "mappings": [],
                    "color": {"mode": "thresholds"},
                    "thresholds": thresholds or steps(("text", None))}
        if maxv is not None:
            defaults["max"] = maxv
        if unit:
            defaults["unit"] = unit
        if decimals is not None:
            defaults["decimals"] = decimals
        p = {
            "id": self.nid(), "type": "bargauge", "title": title, "datasource": DS,
            "targets": [{"refId": chr(65 + i), "expr": e, "instant": True,
                         "legendFormat": l}
                        for i, (l, e) in enumerate(targets)],
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {
                "reduceOptions": {"calcs": ["lastNotNull"], "fields": "",
                                  "values": False},
                "displayMode": "gradient", "orientation": "horizontal",
                # The unfilled track is what makes it a meter rather than a bar:
                # it draws the remaining headroom instead of leaving blank surface.
                "showUnfilled": True, "valueMode": "color",
                "namePlacement": "left", "sizing": "auto",
            },
        }
        if text_size:
            # Bar gauges carry a name AND a value on one line; left to auto-size they
            # shout. A fixed, modest size keeps the row legible.
            p["options"]["text"] = {"valueSize": text_size, "titleSize": text_size}
        if desc:
            p["description"] = desc
        self._place(p, x, w, h)

    def raw(self, panel, x, w, h):
        """A hand-written panel (tables, mostly) placed by the same cursor."""
        panel.setdefault("id", self.nid())
        panel.setdefault("datasource", DS)
        self._place(panel, x, w, h)


# ───────────────────────────── variables & links ──────────────────────────────

# The cards a role's workers hold (their dyn_card, joined to xpumd's pci_bdf on the same
# node), or, when no worker of that role reports one, every card. `and`/`unless` bind
# tighter than `or`. See the prefill_card / decode_card variables.
CARD_OPTIONS = (
    'query_result('
    'gpu:utilization{node=~"$%(node)s"} and on(node, pci_bdf) label_replace('
    'max by (node, dyn_card) (vllm:num_requests_running{dyn_role="%(role)s", dyn_card!=""}), '
    '"pci_bdf", "$1", "dyn_card", "(.+)") '
    'or (gpu:utilization{node=~"$%(node)s"} unless on() '
    'vllm:num_requests_running{dyn_role="%(role)s", dyn_card!=""}))')

VARS = {
    "DS": {"name": "DS", "label": "Metrics", "type": "datasource",
           "query": "prometheus", "regex": "", "options": [], "refresh": 1,
           "current": {"text": "Prometheus", "value": "prometheus"}},
    "model": {"name": "model", "label": "Model", "type": "query", "datasource": DS,
              "query": {"query": "label_values(dynamo_frontend_requests_total, model)",
                        "refId": "StandardVariableQuery"},
              "definition": "label_values(dynamo_frontend_requests_total, model)",
              "includeAll": True, "allValue": ".*", "multi": True,
              "refresh": 2, "sort": 1, "regex": "", "options": [],
              "current": {"text": ["All"], "value": ["$__all"], "selected": True}},
    # Populated from the histogram's real bucket edges, so SLO attainment is an
    # exact bucket count rather than an interpolated quantile. sort: 3 = numeric.
    #
    # Default 0.47, NOT 0.5. Dynamo's TTFT histogram uses a 1-2.2-4.7 decade series and
    # has no 0.5 edge at all, so a default of "0.5" selects nothing and the attainment
    # dial reads "No data" for ever. Real edges, read off the live B70 host 2026-09-04:
    #   0 .0022 .0047 .01 .022 .047 .1 .22 .47 1 2.2 4.7 10 22 48 100 220 480 +Inf
    "slo_ttft_bucket": {
        "name": "slo_ttft_bucket", "label": "TTFT SLO (s)", "type": "query",
        "datasource": DS,
        "query": {"query": f"label_values({FE_TTFT}_bucket, le)",
                  "refId": "StandardVariableQuery"},
        "definition": f"label_values({FE_TTFT}_bucket, le)",
        "includeAll": False, "multi": False, "refresh": 2, "sort": 3,
        "regex": "", "options": [],
        "current": {"text": "0.47", "value": "0.47", "selected": True}},
    # ── The two P/D cards: SHOW gpu-N, SELECT on pci_bdf ─────────────────────
    #
    # The dropdown reads "gpu-0" / "gpu-1" and the variable's *value* is still the PCI
    # address, because those are two different jobs and only one of them can be done by
    # a friendly name.
    #
    # Selecting has to be pci_bdf. xpumd names the SAME card differently on every metric
    # family — verified live on the B70 host 2026-09-04:
    #     gpu:*  (Phase 1 rules)          gpu-0          gpu-1
    #     hw_gpu_info                     gpu-1          gpu-2      <- off by one!
    #     hw_memory_utilization_ratio     mem-1          mem-1
    #     hw_frequency_*                  freq-1/freq-2  freq-1/freq-2
    #     hw_energy_joules_total          power-1/power-2 power-1/power-2
    #     hw_gpu_utilization_ratio        engine-2-compute-all, engine-5-compute-single…
    # So "gpu-1" means 0000:18:00.0 in hw_gpu_info but 0000:54:00.0 in the recording
    # rules. Keying panels on a name that means two different cards depending on which
    # metric you read is how you end up debugging the wrong GPU. pci_bdf never moves.
    #
    # Displaying should be gpu-N. The Phase 1 recording rules deliberately renumber
    # xpumd's 1-based hw_name down to 0-based (prometheus/gpu_labels.yml), so gpu:*
    # series carry gpu-0…gpu-7 — and that 0-based index is also ZE_AFFINITY_MASK order
    # (on the B70 host: mask 0 -> 0000:18:00.0, mask 1 -> 0000:54:00.0). It is
    # therefore the number you actually pass to a worker, not a cosmetic relabel, and it
    # is already the convention in the Phase 1 dashboards.
    #
    # HOW: query_result() returns each series as a formatted string, and the named
    # capture groups (?<text>…) / (?<value>…) split it into label and value. Ordering is
    # safe because Prometheus emits labels alphabetically and hw_name sorts before
    # pci_bdf. Read `gpu:utilization` rather than `hw_gpu_info` for this precisely
    # because it is the 0-based family.
    #
    # Panels then use $prefill_card for the address and ${prefill_card:text} for the
    # name. Defaults are the B70 host's two cards; pick yours from the dropdown.
    #
    # ── and on WHICH NODE ────────────────────────────────────────────────────
    # A PCI address is a slot, not a GPU: on a multi-node cluster every node has a
    # 0000:18:00.0. So each role picks a node first, and the card list is filtered to
    # that node. Prefill and decode get a node each because in production they are
    # usually on different machines. `node` comes from Kubernetes discovery; a single
    # Docker host has no node label at all, the list is empty, and "All" (.*) also
    # matches the empty label — so the dropdown is inert there and nothing changes.
    **{
        name: {
            "name": name, "label": label, "type": "query", "datasource": DS,
            "query": {"query": "label_values(gpu:utilization, node)",
                      "refId": "StandardVariableQuery"},
            "definition": "label_values(gpu:utilization, node)",
            "includeAll": True, "allValue": ".*", "multi": False, "refresh": 2,
            "sort": 1, "regex": "", "options": [],
            "current": {"text": "All", "value": "$__all", "selected": True},
        }
        for name, label in (("prefill_node", "Prefill node"),
                            ("decode_node", "Decode node"))
    },
    # ── which cards the workers HOLD ─────────────────────────────────────────
    # Each card dropdown lists only the cards its role's workers report in dyn_card: set by
    # the card labeler from the pod's DRA allocation on Kubernetes (k8s/monitoring/
    # card-labeler.yaml), or by a static label on a hand-written target. With one worker
    # per role that is one card, so the dropdown picks itself. When no worker of the role
    # reports a card, `unless on()` lets every card through, as before. The defaults stay
    # the B70 host's two cards: kept where they are in the list, and replaced by the
    # first card listed where they are not.
    **{
        name: {
            "name": name, "label": label, "type": "query", "datasource": DS,
            "query": {"query": CARD_OPTIONS % {"node": node, "role": role},
                      "refId": "StandardVariableQuery"},
            "definition": CARD_OPTIONS % {"node": node, "role": role},
            "regex": '/hw_name="(?<text>[^"]+)".*?pci_bdf="(?<value>[^"]+)"/',
            "includeAll": False, "multi": False, "refresh": 2, "sort": 1,
            "options": [],
            "current": {"text": text, "value": value, "selected": True},
        }
        for name, label, node, role, text, value in (
            ("prefill_card", "Prefill card", "prefill_node", "prefill", "gpu-0", "0000:18:00.0"),
            ("decode_card", "Decode card", "decode_node", "decode", "gpu-1", "0000:54:00.0"),
        )
    },
}

# One dropdown for the four Dynamo views, driven by the shared `dynamo` tag, so
# adding a fifth needs no edit here. Then the Phase 1 dashboards, which stay
# exactly as they were.
#
# targetBlank on the Phase 1 links: they open a NEW TAB rather than replacing the
# dashboard — the point is to put orchestration and hardware side by side, which
# navigating away defeats. The Dynamo dropdown does NOT set it: switching between
# views of the same stack is navigation, not comparison. keepTime everywhere, so
# the window follows you and the symptom lines up with its cause.
def links(current_uid):
    return [
        {"title": "Dynamo views", "type": "dashboards", "tags": ["dynamo"],
         "asDropdown": True, "icon": "external link", "includeVars": True,
         "keepTime": True, "targetBlank": False,
         "tooltip": "Overview · Latency · Disaggregation · Internals"},
        {"title": "Quickview", "url": "/d/xpumd-quickview", "type": "link",
         "icon": "external link", "targetBlank": True, "keepTime": True,
         "tooltip": "GPU + vLLM + CPU on one screen"},
        {"title": "GPU hardware", "url": "/d/xpumd-single-node", "type": "link",
         "icon": "external link", "targetBlank": True, "keepTime": True,
         "tooltip": "All eight cards — utilisation, VRAM, power, frequency, "
                    "temperature. Phase 1, unchanged"},
        {"title": "Host CPU / RAM", "url": "/d/system-resources", "type": "link",
         "icon": "external link", "targetBlank": True, "keepTime": True,
         "tooltip": "CPU cores, RAM, disk I/O, network — Phase 1, unchanged"},
        {"title": "vLLM engine", "url": "/d/vllm-inference", "type": "link",
         "icon": "external link", "targetBlank": True, "keepTime": True,
         "tooltip": "Unsplit engine vllm:* metrics — Phase 1, unchanged"},
    ]


def render(sheet):
    return {
        "uid": sheet.uid,
        "title": sheet.title,
        "description": sheet.description,
        "tags": sheet.tags,
        "timezone": "browser",
        "refresh": sheet.refresh,
        "time": {"from": sheet.window, "to": "now"},
        "id": None,
        "schemaVersion": 39,
        "editable": True,
        "graphTooltip": 1,
        "templating": {"list": [VARS[v] for v in sheet.variables]},
        "links": links(sheet.uid),
        "panels": sheet.panels,
    }


SHEETS = []

# ══════════════════════════════════════════════════════════════════════════════
# 1 · OVERVIEW — gauges and stat tiles. "Is it healthy right now?"
# ══════════════════════════════════════════════════════════════════════════════
ov = Sheet(
    uid="dynamo-orchestration",   # deliberately the OLD uid — see module docstring
    title="Dynamo P/D — Overview",
    tags=["dynamo", "inference", "phase2", "prefill-decode", "overview"],
    variables=("DS", "model", "slo_ttft_bucket",
               "prefill_node", "prefill_card", "decode_node", "decode_card"),
    description=(
        "The health page, and the one to show a customer. Four open rows: the targets "
        "(TTFT and TPOT, average and p95, success rate), throughput per worker, latency "
        "and the KV hop over time, and the two cards' compute and memory.\n\n"
        "Everything else is kept, in collapsed `Details` rows at the bottom: SLO dials "
        "and trends, queues and routing, each card in full, throttling, energy and the "
        "NIXL hop. They are one click away, and Grafana runs none of their queries "
        "until they are opened.\n\n"
        "Every panel that shows a limit states the limit in its title. The limits "
        "are baked into scripts/gen-dynamo-dashboards.py — edit them there, not in "
        "the UI (provisioning reloads from JSON and discards UI edits).\n\n"
        "When something IS wrong, the three graph dashboards say why: pick them "
        "from the `Dynamo views` dropdown, which carries this time range and model "
        "filter across."),
)


# ══ HEADLINE — what a customer is shown ═══════════════════════════════════════
# Four open rows: targets, throughput per worker, latency and the KV hop, the two cards.
# Everything else on this page is kept, in collapsed "Details" rows below.
# Exact match, not =~: a PCI address is full of dots, and in a regex each one would
# match any character — 0000:18:00.0 would also select 0000:18:00:0.
# The node is =~ because its "All" value is .*, which must also match a Docker host's
# absent node label. See the prefill_node / decode_node variables.
PRE_COND = 'node=~"$prefill_node",pci_bdf="$prefill_card"'
DEC_COND = 'node=~"$decode_node",pci_bdf="$decode_card"'
PRE_SEL = "{" + PRE_COND + "}"
DEC_SEL = "{" + DEC_COND + "}"


def both_cards(expr):
    """`expr` for the prefill card OR the decode card. `@C@` marks the selector body.

    Replaces `pci_bdf=~"$prefill_card|$decode_card"`, which cannot carry a node per
    role. `or` drops right-hand series whose labels already exist on the left, so when
    prefill and decode share one card that card is still counted once — the same
    de-duplication the regex gave.
    """
    return f"({expr.replace('@C@', PRE_COND)} or {expr.replace('@C@', DEC_COND)})"



# One tile per Dynamo deployment (dynamo_namespace): two stacks side by side — one
# aggregated, one disaggregated — read as two tiles, not as one fleet-wide "DISAGG".
_P = ('count by (dynamo_namespace) (count by (dynamo_namespace, worker_id) '
      '(dynamo_component_inflight_requests{dynamo_endpoint="generate",dynamo_component="prefill"}))')
_B = ('count by (dynamo_namespace) (count by (dynamo_namespace, worker_id) '
      '(dynamo_component_inflight_requests{dynamo_endpoint="generate",dynamo_component="backend"}))')
MODE = (f"(2 * ({_P} > bool 0) + ({_B} > bool 0))\n"
        f"or (2 * ({_P} > bool 0))\nor ({_B} > bool 0)\n"
        f"or (vector(0) unless on() ({_P} or {_B}))")
MODE_MAPPINGS = [{"type": "value", "options": {
    "0": {"text": "no workers", "color": "text", "index": 0},
    "1": {"text": "AGGREGATED", "color": "blue", "index": 1},
    "2": {"text": "prefill only", "color": WARN, "index": 2},
    "3": {"text": "DISAGGREGATED", "color": GOOD, "index": 3}}}]
REQS = f'sum(increase(dynamo_frontend_requests_total{M}[$__range]))'
SUCCESS = (f"({REQS}\n"
           ' - (sum(increase(dynamo_frontend_requests_total'
           '{model=~"$model",status="error"}[$__range])) or vector(0)))\n'
           f"/ ({REQS} > 0)")

def local_prefix_rate(component):
    """Hits / queries of the engine's own prefix cache, for one Dynamo component."""
    sel = f'{{dynamo_component="{component}"}}'
    return (per_worker(f"rate(vllm:prefix_cache_hits_total{sel}[{RI}])") + " / (" +
            per_worker(f"rate(vllm:prefix_cache_queries_total{sel}[{RI}])") + " > 0)")


ov.row("At a glance — is it meeting its targets?")
ov.stat("Serving mode", 0, 4, 5, MODE, legend="{{dynamo_namespace}}", text_size=16,
        desc="Which serving mode each Dynamo deployment runs: AGGREGATED (one worker does "
             "prefill and decode) or DISAGGREGATED (separate prefill and decode workers).",
        mappings=MODE_MAPPINGS)
for _t, _m, _w, _b, _x in (("TTFT · target p95 ≤ 500 ms", FE_TTFT, 400, 500, 4),
                           ("TPOT · target p95 ≤ 50 ms", FE_ITL, 40, 50, 9)):
    ov.stat(_t, _x, 5, 5, None, unit="ms", text_size=24,
            thresholds=steps((GOOD, None), (WARN, _w), (BAD, _b)),
            targets=[("avg", f"1000 * sum(increase({_m}_sum{M}[$__range])) / "
                             f"(sum(increase({_m}_count{M}[$__range])) > 0)"),
                     ("p95", slo_p95(_m))],
            desc="TTFT = time to first token; TPOT = time per output token. "
                 "Over the dashboard's time range. `avg` is exact (sum ÷ count), so it matches "
                 "the frontend log even for a single request. `p95` is the SLO number, the "
                 "slowest 5%, estimated from histogram buckets: meaningful with many requests, "
                 "a coarse estimate with a few. Colour follows the target.")
ov.gauge("Success rate", 14, 5, 5, SUCCESS, minv=0, maxv=1, unit="percentunit", decimals=2,
         text_size=22, thresholds=steps((BAD, None), (WARN, 0.95), (GOOD, 0.99)),
         desc="Requests that completed without an error, end to end (prefill, KV transfer and "
              "decode), counted at the frontend over the time range. Target ≥ 99%.")
ov.stat("Active requests", 19, 5, 5, f"sum(dynamo_frontend_active_requests{M})", text_size=26,
        desc="Requests in flight right now, at the frontend. Counts requests, not workers.")

ov.row("Dials — the same targets as meters")
ATTAIN = (f'sum(increase({FE_TTFT}_bucket{{model=~"$model",le="$slo_ttft_bucket"}}[$__range]))\n'
          f"/ (sum(increase({FE_TTFT}_count{M}[$__range])) > 0)")
for _x, _w, _t, _e, _max, _unit, _steps in (
        (0, 5, "TTFT avg · target ≤ 500 ms",
         f"1000 * sum(increase({FE_TTFT}_sum{M}[$__range])) / (sum(increase({FE_TTFT}_count{M}[$__range])) > 0)",
         1000, "ms", steps((GOOD, None), (WARN, 400), (BAD, 500))),
        (5, 5, "TPOT avg · target ≤ 50 ms",
         f"1000 * sum(increase({FE_ITL}_sum{M}[$__range])) / (sum(increase({FE_ITL}_count{M}[$__range])) > 0)",
         100, "ms", steps((GOOD, None), (WARN, 40), (BAD, 50))),
        (10, 5, "SLO attainment · TTFT ≤ $slo_ttft_bucket s", ATTAIN,
         1, "percentunit", steps((BAD, None), (WARN, 0.95), (GOOD, 0.99))),
        (15, 5, "KV transfer avg",
         "1000 * sum(increase(vllm:nixl_xfer_time_seconds_sum[$__range])) / "
         "(sum(increase(vllm:nixl_xfer_time_seconds_count[$__range])) > 0)",
         1000, "ms", steps((GOOD, None), (WARN, 200), (BAD, 400))),
        (20, 4, "Prefix-cache hit rate",
         " or ".join("(" + per_worker(f'increase(vllm:prefix_cache_hits_total{{dynamo_component="{c}"}}[$__range])') +
                     " / (" + per_worker(f'increase(vllm:prefix_cache_queries_total{{dynamo_component="{c}"}}[$__range])') +
                     " > 0))" for c in ("prefill", "backend")),
         1, "percentunit", steps((BAD, None), (WARN, 0.3), (GOOD, 0.6)))):
    ov.gauge(_t, _x, _w, 6, _e, minv=0, maxv=_max, unit=_unit, text_size=22, thresholds=_steps,
             desc="The headline numbers as meters, over the dashboard's time range. TTFT, TPOT and the KV "
                  "transfer are averages (exact, even for one request); the needle pins at the end of the "
                  "dial when a value is past it, but the printed number is still exact. SLO attainment = "
                  "share of requests with TTFT inside the target bucket. Prefix-cache hit rate = share of "
                  "prompt tokens the prefill worker found already cached (0% with unique prompts).")

ov.row("Throughput — one graph per worker")
for _x, _role, _comp, _tok, _toklabel, _card in (
        (0, "PREFILL", "prefill", "vllm:prompt_tokens_total", "prompt tokens/s", "${prefill_card:text}"),
        (12, "DECODE", "backend", "vllm:generation_tokens_total", "output tokens/s", "${decode_card:text}")):
    ov.ts(f"{_role} worker · {_card} — {_toklabel} and requests/s", _x, 12, 7, [
        (_toklabel, per_worker(f'rate({_tok}{{dynamo_component="{_comp}"}}[{RI}])')),
        ("requests/s", per_worker(f'rate(dynamo_component_requests_total{{dynamo_component="{_comp}",'
                                  f'dynamo_endpoint="generate"}}[{RI}])')),
    ], unit="short",
       overrides=[{"matcher": {"id": "byName", "options": "requests/s"},
                   "properties": [{"id": "unit", "value": "reqps"},
                                  {"id": "custom.axisPlacement", "value": "right"}]}],
       desc=(f"What the {_role.lower()} worker processed. " +
             ("Prefill reads prompts: prompt tokens/s rises with long or unique prompts."
              if _comp == "prefill" else
              "Decode writes answers: output tokens/s rises with long answers and with how "
              "many requests it runs at once.") +
             " Requests/s on the right axis."))

ov.row("Latency and the KV hop")
ov.ts("TTFT and TPOT — average over time", 0, 12, 7, [
    ("TTFT avg", havg(FE_TTFT, sel=M)),
    ("TPOT avg", havg(FE_ITL, sel=M)),
], unit="ms",
   overrides=[{"matcher": {"id": "byName", "options": "TPOT avg"},
               "properties": [{"id": "custom.axisPlacement", "value": "right"}]}],
   desc="Average time to first token and time per output token, over time. TPOT on the right "
        "axis: it is ~100× smaller. p95 trends are in Details below.")
ov.ts("KV transfer — time and size per transfer", 12, 12, 7, [
    ("time per transfer", havg("vllm:nixl_xfer_time_seconds")),
    ("MB per transfer", f"sum(rate(vllm:nixl_bytes_transferred_sum[{RI}])) / "
                        f"(sum(rate(vllm:nixl_bytes_transferred_count[{RI}])) > 0) / 1e6"),
], unit="ms",
   overrides=[{"matcher": {"id": "byName", "options": "MB per transfer"},
               "properties": [{"id": "unit", "value": "decmbytes"},
                              {"id": "custom.axisPlacement", "value": "right"}]}],
   desc="Each request's KV cache moving from the prefill card to the decode card (NIXL). Size "
        "grows with the prompt; time grows with size. ~75 ms for a 1,000-token prompt; seconds means a slow path.")

ov.row("The two cards — compute and memory")
for _x, _w, _t, _e in (
        (0, 5, "PREFILL ${prefill_card:text} · compute", "gpu:compute_utilization" + PRE_SEL),
        (5, 5, "PREFILL ${prefill_card:text} · VRAM", "gpu:memory_utilization" + PRE_SEL),
        (10, 5, "DECODE ${decode_card:text} · compute", "gpu:compute_utilization" + DEC_SEL),
        (15, 5, "DECODE ${decode_card:text} · VRAM", "gpu:memory_utilization" + DEC_SEL),
        (20, 4, "Decode KV cache", "max(dynamo_component_gpu_cache_usage_percent)")):
    ov.gauge(_t, _x, _w, 5, _e, minv=0, maxv=1, unit="percentunit", decimals=0, text_size=22,
             thresholds=steps((GOOD, None), (WARN, 0.85), (BAD, 0.95)),
             desc="Compute = share of time the card's compute engines had work (busy time, "
                  "not arithmetic saturation; decode reads ~100% under load because it is "
                  "memory-bound). VRAM = memory in use. KV cache = how full decode's KV cache "
                  "is; above ~90% requests queue. Copy engine, temperature and power are in "
                  "Details.")

# ══ DETAILS — every panel the page had before, collapsed ══════════════════════
# ── SLO ──────────────────────────────────────────────────────────────────────
ov.details("Details · SLO dials, attainment and trends (p95 over the time range)")

ov.gauge("TTFT p95 — target ≤ 500 ms", 0, 6, 7, slo_p95(FE_TTFT),
         minv=0, maxv=1000, unit="ms", decimals=0, text_size=28,
         thresholds=steps((GOOD, None), (WARN, 400), (BAD, 500)),
         desc="dynamo_frontend_time_to_first_token_seconds over the dashboard time "
              "range — the client's own TTFT, routing and queueing included, which "
              "is why it is the SLO number rather than the engine's vllm:* TTFT.\n\n"
              "Recorded on STREAMING responses only.\n\n"
              "The dial ends at 1 s so the 400/500 ms markers are readable; a worse "
              "TTFT pins the needle but the printed number is still exact.")
ov.gauge("TPOT p95 — target ≤ 50 ms", 6, 6, 7, slo_p95(FE_ITL),
         minv=0, maxv=100, unit="ms", decimals=0, text_size=28,
         thresholds=steps((GOOD, None), (WARN, 40), (BAD, 50)),
         desc="Inter-token latency p95 from the frontend = time per output token, "
              "the decode-side SLO. Rises when the decode worker is bandwidth- or "
              "KV-capacity-bound; unaffected by prefill queueing.")
ov.gauge("SLO attainment — TTFT ≤ $slo_ttft_bucket s", 12, 6, 7,
         f'sum(increase({FE_TTFT}_bucket{{model=~"$model",le="$slo_ttft_bucket"}}'
         "[$__range]))\n"
         f"/ (sum(increase({FE_TTFT}_count{M}[$__range])) > 0)",
         minv=0, maxv=1, unit="percentunit", decimals=2, text_size=28,
         thresholds=steps((BAD, None), (WARN, 0.95), (GOOD, 0.99)),
         desc="Fraction of requests in the window whose TTFT fell inside the SLO, "
              "read straight off the histogram bucket selected by the "
              "`slo_ttft_bucket` variable.\n\n"
              "The variable is populated from the histogram's real `le` boundaries, so "
              "the number is EXACT rather than interpolated — but you can only pick a "
              "target that is an actual bucket edge, and Dynamo's edges are a "
              "1-2.2-4.7 decade series: … 0.22, 0.47, 1, 2.2 … THERE IS NO 0.5.\n\n"
              "PICK THE LARGEST EDGE AT OR BELOW YOUR SLO — 0.47 for a 500 ms target, "
              "which is the default. That reading is conservative: it counts only "
              "requests comfortably inside the target. Choosing the edge ABOVE your SLO "
              "instead (1 s for a 500 ms target) counts requests that missed it, and "
              "flatters the number.")
# E2E has no fixed target, so it gets a tile rather than a dial. A gauge would have
# to invent a max, and then the needle position would mean nothing.
ov.stat("E2E p95 — no fixed target", 18, 6, 7, slo_p95(FE_E2E),
        unit="ms", decimals=0, text_size=28,
        desc="End-to-end request duration p95. Deliberately NOT a gauge: it scales "
             "with output length, so there is no limit to draw a needle against. "
             "Judge it against OSL on the Latency dashboard, not a constant.")

# ── the one live strip ───────────────────────────────────────────────────────
ov.line()

ov.ts("Throughput — requests/s and output tokens/s", 0, 8, 7, [
    ("requests/s",
     f'sum(rate(dynamo_frontend_requests_total{{model=~"$model"}}[{RI}]))'),
    ("output tokens/s",
     f'sum(rate(dynamo_frontend_output_tokens_total{{model=~"$model"}}[{RI}]))'),
], desc="Is load arriving, and is the deployment keeping up? The gauges above are "
        "all point-in-time, so this is the panel that tells you whether a green "
        "dial means healthy or means idle.\n\n"
        "Both series share one axis; requests/s is normally orders of magnitude "
        "smaller than tokens/s, so read the legend values rather than the shape of "
        "the lower line.")
ov.ts("Client latency p95 — TTFT and TPOT over time", 8, 8, 7, [
    ("TTFT p95", hq(FE_TTFT, "0.95", sel=M)),
    ("TPOT p95", hq(FE_ITL, "0.95", sel=M)),
], unit="ms",
   desc="The same two numbers as the SLO dials at the top, as a trend — because a "
        "dial cannot tell you whether 480 ms is a plateau or the middle of a climb. "
        "Both are milliseconds, so they share one axis honestly.\n\n"
        "The full decomposition — which stage the milliseconds went to — is the "
        "Latency dashboard.")
ov.ts("Queue depth over time — the funnel, moving", 16, 8, 7, [
    ("route", 'sum(dynamo_frontend_stage_requests{stage="route"})'),
    ("dispatch", 'sum(dynamo_frontend_stage_requests{stage="dispatch"})'),
    ("worker admission", per_process("dynamo_work_handler_queue_depth")),
], unit="short", stack=True,
   desc="The bar gauge above says which queue is deepest now; this says whether it "
        "is draining or filling. Stacked, so the total is fleet-wide backlog.")

# ── deployment ───────────────────────────────────────────────────────────────
ov.details("Details · deployment, queues and routing")

ov.stat("Serving mode", 0, 5, 5, MODE, legend="{{dynamo_namespace}}", text_size=16,
        desc="One tile per Dynamo deployment (dynamo_namespace), so an aggregated and a "
             "disaggregated stack on the same Prometheus each read correctly. A plain "
             "`vllm serve` is neither — it is `standalone`, and shows on the vLLM "
             "Inference dashboard and Quickview, which tag every engine with its mode "
             "(prometheus/serving_mode.yml).\n\n"
             "Derived from which components registered, not from a flag. "
             "0 = no workers scraped, 1 = aggregated (a single `backend` worker "
             "does prefill+decode), 2 = prefill workers only, 3 = disaggregated "
             "(`prefill` + `backend` both present).",
        mappings=MODE_MAPPINGS)
ov.stat("Prefill workers", 5, 3, 5, worker_count("prefill"), text_size=22,
        desc='Workers with dynamo_component="prefill". Zero in aggregated mode — '
             "expected, not a fault.\n\n"
             "Counted by worker_id off dynamo_component_inflight_requests, NOT off "
             "dynamo_component_uptime_seconds: on the B70 host that metric carries no "
             "dynamo_component label, so the obvious query matches nothing and this "
             "tile reads empty while two workers are running.")
ov.stat("Decode / agg workers", 8, 3, 5, worker_count("backend"),
        text_size=22,
        desc='Workers with dynamo_component="backend". In aggregated mode this is '
             "the combined prefill+decode worker.\n\n"
             "Counted by worker_id, so a worker scraped by two Prometheus jobs — which "
             "is the case on the B70 host — still counts once.")
ov.stat("Active requests", 11, 3, 5,
        f"sum(dynamo_frontend_active_requests{M})", text_size=22,
        desc="dynamo_frontend_active_requests — in-flight at the frontend, from "
             "HTTP handler entry until the response stream completes.")
ov.gauge("Success rate — target ≥ 99%", 14, 5, 5, SUCCESS,
         minv=0, maxv=1, unit="percentunit", decimals=2, text_size=22,
         thresholds=steps((BAD, None), (WARN, 0.95), (GOOD, 0.99)),
         desc="Requests in the window that did not end with status=\"error\". "
              "A ratio against a real limit, so it gets a dial.\n\n"
              "GUARDED AGAINST AN IDLE STACK: dividing by `(requests > 0)` makes this "
              "panel read \"No data\" when no request arrived in the window. Without "
              "it the ratio is 0/1 = 0, and the dial would sit at red 0% over a "
              "perfectly healthy idle deployment — a red light nobody can act on.")
ov.stat("Rejected 529 — must be 0", 19, 5, 5,
        'sum(increase(dynamo_frontend_model_rejection_total'
        '{model=~"$model"}[$__range])) or vector(0)',
        text_size=22, decimals=0, color="background", thresholds=steps((GOOD, None), (BAD, 1)),
        desc="The frontend shedding load (HTTP 529) because every worker was busy "
             "— the clearest saturation signal there is. Counted over the window, "
             "not as a rate: one rejection in half an hour is a rate that rounds to "
             "a reassuring zero.\n\n"
             "Non-zero here and non-zero worker enqueue rejections (Internals) are "
             "the same event seen from both ends.")

ov.line()
ov.bargauge("Where work is waiting right now — the queueing funnel, in order",
            0, 12, 7, [
                ("route · no worker free yet",
                 'sum(dynamo_frontend_stage_requests{stage="route"})'),
                ("dispatch · assigned, awaiting backend",
                 'sum(dynamo_frontend_stage_requests{stage="dispatch"})'),
                ("router queue · pending",
                 "sum(dynamo_frontend_router_queue_pending_requests)"),
                ("worker admission queue",
                 per_process("dynamo_work_handler_queue_depth")),
            ], unit="short", decimals=0, text_size=14,
            thresholds=steps((GOOD, None), (WARN, 5), (BAD, 20)),
            desc="Four different queues, in the order a request meets them. Which "
                 "bar is tallest is the whole diagnosis:\n\n"
                 "`route` — the frontend has accepted the request but no worker is "
                 "free. Add workers.\n"
                 "`dispatch` — already assigned, waiting on the backend. This "
                 "CONTAINS backend prefill time, so it is not pure queue delay; the "
                 "workers you have are slow, not oversubscribed.\n"
                 "`router queue` — the KV router is still choosing.\n"
                 "`worker admission` — inside the worker, waiting on its own "
                 "concurrency limit. Approaching capacity is what produces 529s.\n\n"
                 "The 5 / 20 thresholds are a starting point for this host, not a "
                 "universal truth — depth is only meaningful against your worker "
                 "count.")
ov.bargauge("In-flight per worker — is the router balancing?", 12, 12, 7,
            named_workers('dynamo_component_inflight_requests'
                          '{dynamo_endpoint="generate"}'),
            unit="short", decimals=0, text_size=14,
   desc="Counted at each worker rather than at the router, so this is what actually "
        "landed. Uneven bars across workers of the same role = the routing policy "
        "is not balancing. Perfectly even = round-robin.\n\n"
        "LABELLED BY CARD, not by worker id. Dynamo identifies a worker with a 16-char "
        "hex id, which is the right thing to aggregate on and unreadable on a chart, so "
        "each worker is named by the GPU it runs on — resolved through the dyn_card "
        "label to the same gpu-N the card dropdowns use. A deployment that does not "
        "label its worker targets with a card falls back to the hex id; either way each "
        "worker draws exactly one bar.\n\n"
        "No thresholds: the healthy value depends entirely on max_num_seqs. Compare "
        "the bars to each other, not to a colour.")

# ── cards: ONE ROW PER ROLE ──────────────────────────────────────────────────
# Two rows, four w=6 panels each — not one row of eight w=3 panels.
#
# At w=3 a title like "PREFILL gpu-0 · compute" is far wider than its panel, so Grafana
# truncated it, which hid the card identity the title existed to show. The fix is to put
# the role and the card in the ROW HEADER, where there is width for them, and title each
# gauge with the measure alone. A row per role also means the four readings for one card
# sit together instead of interleaved with the other card's.

for _role, _sel, _bound, _hint in (
    ("PREFILL", PRE_SEL, "compute-bound",
     "Expect compute to spike on every request, and VRAM to sawtooth — climbing as KV "
     "is written, released once NIXL hands the blocks over. VRAM pinned high instead "
     "means transfers are not draining."),
    ("DECODE", DEC_SEL, "bandwidth-bound",
     "Expect VRAM held high and steady for the whole generation, with compute "
     "comparatively idle. That is the mirror image of the prefill card, and the "
     "asymmetry between the two rows is the visual proof that disaggregation is real."),
):
    # ${x:text} renders the variable's LABEL (gpu-0); the query uses its VALUE (the PCI
    # address). Both come from the same dropdown.
    _n = "${%s_card:text}" % _role.lower()
    _d = (f"The {_role.lower()} card — {_n}, whichever card the "
          f"`{_role.lower()}_card` dropdown points at.\n\n{_hint}\n\n"
          "SHOWN by name, SELECTED by PCI address, because those cannot be the same "
          "label: xpumd calls this same card gpu-0 on the gpu:* rules, gpu-1 on "
          "hw_gpu_info, mem-1 on the memory ratio, freq-1/freq-2 on the clocks and "
          "engine-2-compute-all on the engine counters. gpu-N is the Phase 1 rules' "
          "0-based number, which is also the ZE_AFFINITY_MASK index you pass a worker.\n\n"
          "Trends for both cards on shared axes are on the Disaggregation dashboard.")

    ov.details(f"Details · {_role} card · {_n} — {_bound}: compute, copy, VRAM, temperature, power")
    # The card name is repeated in this one panel title on purpose. Row titles and panel
    # titles are interpolated by the same mechanism, but a row header is a single line
    # that is easy to skim past, and the card identity is the thing that was missing
    # before. One echo at the top-left of the row, where w=6 has room for it.
    ov.gauge(f"Compute engine · {_n}", 0, 5, 6, f"gpu:compute_utilization{_sel}",
             minv=0, maxv=1, unit="percentunit", decimals=0, text_size=28,
             thresholds=steps((GOOD, None), (WARN, 0.85), (BAD, 0.95)),
             desc=_d + "\n\nShare of time this card's COMPUTE engines had work "
                       "(gpu:compute_utilization, xpumd's compute-all engine group). It is "
                       "busy time, not arithmetic throughput: a memory-bound decode keeps it "
                       "near 100% while the arithmetic units mostly wait on memory, so a red "
                       "decode card means no headroom left, not a fault. Not gpu:utilization: "
                       "that is xpumd's all-engines counter, which reads far lower on B70.")
    ov.gauge("Copy engine", 5, 5, 6, f"gpu:copy_utilization{_sel}",
             minv=0, maxv=1, unit="percentunit", decimals=0, text_size=28,
             thresholds=steps((GOOD, None), (WARN, 0.85), (BAD, 0.95)),
             desc=_d + "\n\nShare of time this card's COPY (DMA) engines had work "
                       "(gpu:copy_utilization). Measured on B70, it rises with decode token "
                       "generation, not with the KV transfer volume, so it is NOT a KV-transfer "
                       "meter: read KV transfer time and bytes on the Disaggregation dashboard. "
                       "Memory and PCIe bandwidth are not available: the B70 driver reports "
                       "neither.")
    ov.gauge("VRAM used", 10, 5, 6, f"gpu:memory_utilization{_sel}",
             minv=0, maxv=1, unit="percentunit", decimals=0, text_size=28,
             thresholds=steps((GOOD, None), (WARN, 0.85), (BAD, 0.95)),
             desc=_d + "\n\nAbove ~90% requests start queueing on KV capacity, and "
                       "preemptions follow.")
    ov.gauge("GPU temperature", 15, 5, 6, f"gpu:temperature_gpu{_sel}",
             minv=0, maxv=110, unit="celsius", decimals=0, text_size=28,
             thresholds=steps((GOOD, None), (WARN, 80), (BAD, 90)),
             desc=_d + "\n\n80 / 90 °C are conservative Arc thresholds. The "
                       "authoritative signal that heat is costing throughput is the "
                       "throttle flag in the next row, not this number.")
    # Power gets a tile, not a dial: xpumd v2.0.1 exports no per-card power LIMIT,
    # so there is no ceiling to draw a needle against and any max would be invented.
    ov.stat("Power draw", 20, 4, 6, f"gpu:power_watts{_sel}",
            unit="watt", decimals=0, text_size=28,
            desc=_d + "\n\nA tile rather than a dial on purpose: xpumd v2.0.1 exports "
                      "no per-card power limit, so there is no real maximum to meter "
                      "against.")

# ── both cards together ──────────────────────────────────────────────────────
ov.details("Details · both cards and the KV hop: throttling, VRAM held, energy, NIXL")
ov.stat("Throttled cards — must be 0", 0, 8, 4,
        'sum(max by (node, pci_bdf) ' + both_cards(
            'hw_frequency_throttle_status{hw_frequency_domain="gpu",@C@}') + ')'
        ' or vector(0)',
        text_size=22, decimals=0, color="background", thresholds=steps((GOOD, None), (BAD, 1)),
        desc="hw_frequency_throttle_status IS exported by xpumd v2.0.1 — verified "
             "live on the B70 host 2026-09-03, reading 0 on both cards. Earlier "
             "notes said it was removed in v2.0.0; "
             "that is wrong for this exporter, so the flag is read directly instead "
             "of inferred.\n\n"
             "`gpu` frequency domain only — xpumd also reports media and memory "
             "domains, which would otherwise triple the count.\n\n"
             "This matters for P/D specifically: the two cards run different duty "
             "cycles, so one can throttle while the other idles — and a throttled "
             "prefill card looks exactly like an undersized one everywhere else.")
ov.stat("VRAM held — both cards", 8, 8, 4,
        'sum(' + both_cards('gpu:memory_used_bytes{@C@}') + ')',
        unit="bytes", text_size=22,
        desc="Absolute bytes, next to the percentage dials above — this is the one "
             "to quote when sizing, since 96% of a B70 and 96% of a B50 are "
             "different numbers. Most of the growth is KV.")
ov.stat("Energy per output token", 16, 8, 4,
        'sum(max by (node, pci_bdf) ' + both_cards(
            'rate(hw_energy_joules_total{@C@}[' + RI + '])') + ")\n"
        f"/ (sum(rate(dynamo_frontend_output_tokens_total{M}[{RI}])) > 0)",
        unit="joule", text_size=22, decimals=2,
        desc="Cumulative card energy per token actually delivered to a client — the "
             "efficiency number a P/D deployment has to justify itself on, since "
             "disaggregation spends a second card and a PCIe hop to hit the same "
             "SLO.\n\n"
             "`max by (node, pci_bdf)` picks the card-level energy counter without "
             "depending on xpumd's sensor-location label, so it does not silently "
             "double-count package and card sensors.\n\n"
             "NO DATA WHILE IDLE: with no tokens there is nothing to divide by, and "
             "standing power per zero tokens is not a number.")

# ── NIXL ─────────────────────────────────────────────────────────────────────
ov.line()

ov.gauge("KV transfer p95", 0, 4, 6,
         hq("vllm:nixl_xfer_time_seconds", "0.95"),
         minv=0, maxv=500, unit="ms", decimals=0, text_size=20,
         thresholds=steps((GOOD, None), (WARN, 200), (BAD, 400)),
         desc="How long the KV cache took to move from the prefill card to the "
              "decode card. The path is whatever UCX picks on this host (UCX_TLS on "
              "the workers): a GPU copy over PCIe, or TCP through the host. The panel "
              "measures the result, not the path. The 200 ms amber marker comes from "
              "a reference run on this hardware (~176 ms per transfer, 571 transfers, zero "
              "failures); a transfer's size grows with the prompt, so long prompts "
              "take longer on any path.\n\n"
              "The vllm:nixl_* series register ONLY when a KV connector is "
              "configured (--kv-transfer-config NixlConnector). EMPTY MEANS "
              "AGGREGATED SERVING, not a broken panel.")
# The prompt is read by the prefill worker in P/D, by the single backend worker when aggregated.
# Not vllm:external_prefix_cache_*: every worker reports that one, prefill always at 0% (it builds
# the KV, never receives it) and decode always at 100% (all its KV arrives through NIXL), so a sum
# over both reads ~50% whatever the traffic.
ov.gauge("Prefix-cache hit rate", 4, 4, 6,
         f"({local_prefix_rate('prefill')}) or ({local_prefix_rate('backend')})",
         minv=0, maxv=1, unit="percentunit", decimals=2, text_size=20,
         thresholds=steps((BAD, None), (WARN, 0.3), (GOOD, 0.6)),
         desc="Share of prompt tokens the worker that READS THE PROMPT found already in "
              "its prefix cache, so it did not compute them again: the prefill worker in "
              "disaggregated serving, the single worker when aggregated.\n\n"
              "High when prompts share a beginning (a system prompt, a repeated document); "
              "near 0% with unique prompts. The frontend log shows the same thing per "
              "request as effective_cached_blocks.\n\n"
              "Not the external (NIXL) hit rate: decode reports 100% there by design, "
              "because all its KV comes from prefill — that is on the Disaggregation "
              "dashboard.\n\n"
              "GUARDED AGAINST AN IDLE STACK: absent rather than 0% when no query was "
              "made, so an idle deployment does not show a red 0% hit rate.")
ov.gauge("Decode KV cache (max)", 8, 4, 6,
         "max(dynamo_component_gpu_cache_usage_percent)",
         minv=0, maxv=1, unit="percentunit", decimals=0, text_size=20,
         thresholds=steps((GOOD, None), (WARN, 0.8), (BAD, 0.9)),
         desc="NAMING TRAP: despite the `_percent` suffix this gauge is 0.0-1.0, "
              "not 0-100 — confirmed in lib/backend-common/src/metrics.rs, which "
              "sets it straight from the engine snapshot with no scaling. NVIDIA's "
              "own disagg dashboard renders it as 0-100 and is wrong.\n\n"
              "`max` across workers on purpose: the fleet average hides the one "
              "worker that is about to start preempting.\n\n"
              "Only decode / aggregated workers export it — prefill workers in "
              "disaggregated mode hand their KV straight over NIXL and keep no "
              "long-term cache. Above ~90% requests queue on KV capacity.")
ov.stat("KV bytes / s", 12, 4, 6,
        counter_any("vllm:nixl_bytes_transferred"), unit="Bps", text_size=20,
        desc="KV volume on the wire. A tile, not a dial: xpumd exports no PCIe "
             "counter for this host (hw_gpu_io_rate_bytes_per_second is absent), so "
             "there is no measured link capacity to meter against.\n\n"
             "Bandwidth, not correctness, is the open item on this link.")
ov.stat("Transfers / s", 16, 4, 6,
        per_worker(f"rate(vllm:nixl_xfer_time_seconds_count[{RI}])"),
        decimals=1, text_size=20,
        desc="Completion rate. Prometheus carries no in-flight-transfer gauge, so "
             "this is the closest thing to an 'in-flight transfers' panel. "
             "Divide the bytes/s tile by this for bytes per transfer.")
ov.stat("Xfer failures — must be 0", 20, 4, 6,
        f"({counter_any_increase('vllm:nixl_num_failed_transfers')}) or vector(0)",
        decimals=0, text_size=20, color="background",
        thresholds=steps((GOOD, None), (BAD, 1)),
        desc="Failed KV transfers over the window. The fault-injection tile from "
             "the test plan: kill the decoder mid-run and this must move within one "
             "5 s scrape.\n\n"
             "Counted over the window rather than as a rate so a single failure "
             "cannot round to zero. Failed notifications and KV-expired-before-"
             "collection are broken out on the Disaggregation dashboard.")

SHEETS.append(ov)

# ══════════════════════════════════════════════════════════════════════════════
# 2 · LATENCY — "where did the time go?" All graphs, by design.
# ══════════════════════════════════════════════════════════════════════════════
lat = Sheet(
    uid="dynamo-latency",
    title="Dynamo P/D — Latency & queueing",
    tags=["dynamo", "inference", "phase2", "prefill-decode", "latency"],
    variables=("DS", "model"),
    description=(
        "The dashboard you open when the Overview's SLO dial went amber. Every "
        "panel here is a time series, deliberately: attribution is a question about "
        "shape and proportion over a window, which is the one thing a gauge cannot "
        "show.\n\n"
        "Two open rows: what the client saw (TTFT, time per token, end to end), and "
        "what happened inside the engines (queue time and latency per role). The "
        "attribution by stage, the three queues and the workload are kept in "
        "collapsed Details rows below, one click away.\n\n"
        "THE THREE QUEUES, since they are constantly confused: `route` (frontend has "
        "the request, no worker chosen yet) → work-handler permit wait (worker "
        "accepted it, its concurrency limit is not free) → engine queue time "
        "(worker's own scheduler, before the stage begins). Three queues, three "
        "different fixes."),
)

lat.row("Client latency — TTFT, time per token, end to end (avg · p50 · p90 · p99)")
lat.ts("TTFT — avg / p50 / p90 / p99", 0, 8, 8, quantiles(FE_TTFT), unit="ms",
       desc="Time to first token. Includes queue wait, prefill compute and — in "
            "disaggregated mode — the NIXL KV transfer from prefill to decode.\n\n"
            "The Overview shows p95 only. Come here when the question is whether "
            "the tail moved or the whole distribution did: p50 flat with p99 "
            "climbing is contention, everything climbing together is saturation.")
lat.ts("Inter-token latency — avg / p50 / p90 / p99", 8, 8, 8, quantiles(FE_ITL),
       unit="ms",
       desc="The decode-side experience, token by token. A rising p99 with a flat "
            "p50 is the signature of preemption — check Preemptions below.")
lat.ts("End-to-end request duration — avg / p50 / p90 / p99", 16, 8, 8,
       quantiles(FE_E2E), unit="ms",
       desc="Judge this against OSL rather than a constant: E2E ≈ TTFT + OSL × TPOT, "
            "so a longer E2E with flat TTFT and TPOT just means longer answers.")

lat.row("Inside the vLLM engines — queue time and latency per role")
lat.ts("Routing cost — client TTFT vs vLLM engine TTFT", 0, 8, 7, [
    ("Dynamo TTFT p95 — client", hq(FE_TTFT, "0.95", sel=M)),
    ("engine TTFT p95 — vLLM", hq("vllm:time_to_first_token_seconds", "0.95")),
    ("router decision avg — kv mode only",
     f"sum(rate(dynamo_router_overhead_total_ms_sum[{RI}])) / "
     f"(sum(rate(dynamo_router_overhead_total_ms_count[{RI}])) > 0)"),
], unit="ms",
   desc="The gap between the top two series is everything Dynamo adds around the "
        "engine: routing, admission queueing and — in disaggregated mode — the KV "
        "transfer. The attribution panel at the top of this dashboard says which "
        "stage that gap went to; this panel only says how big it is.\n\n"
        "The router-decision series exists only under --router-mode kv "
        "(dynamo_router_overhead_* is not registered otherwise), so an empty series "
        "there is correct on a round-robin frontend.")
lat.ts("vLLM engine latency p95 — TTFT · TPOT · ITL · E2E, per role", 8, 8, 7, [
    (f"TTFT · {ROLE_LEG}",
     hq("vllm:time_to_first_token_seconds", "0.95", by=ROLE_BY)),
    (f"TPOT · {ROLE_LEG}",
     hq("vllm:request_time_per_output_token_seconds", "0.95", by=ROLE_BY)),
    (f"ITL · {ROLE_LEG}",
     hq("vllm:inter_token_latency_seconds", "0.95", by=ROLE_BY)),
    (f"E2E · {ROLE_LEG}",
     hq("vllm:e2e_request_latency_seconds", "0.95", by=ROLE_BY)),
], unit="ms",
   desc="The same latencies as the SLO dials, but measured INSIDE each engine and "
        "split by role, so the difference from the client-observed numbers is "
        "Dynamo's own overhead.\n\n"
        "The role comes from dynamo_component (worker system port) or dyn_role "
        "(labelled engine target); whichever your deployment sets is what shows in "
        "the legend. Lines are grouped by worker_id, never instance, so a worker "
        "scraped twice still draws once; where a target carries both labels the "
        "legend shows both (\"backend decode\").")
lat.ts("Queue time inside the vLLM engine, per role", 16, 8, 7, [
    (f"p95 · {ROLE_LEG}", hq("vllm:request_queue_time_seconds", "0.95", by=ROLE_BY)),
    (f"avg · {ROLE_LEG}", havg("vllm:request_queue_time_seconds", by=ROLE_BY)),
], unit="ms",
   desc="Time a request spent waiting in the engine's scheduler before its stage "
        "began — the INNERMOST of the three queues. Distinct from Dynamo's route "
        "stage (no worker chosen yet) and from the work-handler permit wait (worker "
        "accepted it, concurrency limit not yet free).")

# ══ DETAILS — kept, collapsed ══
lat.details("Details · where the time went: TTFT by stage, stage durations, frontend hops")
lat.ts("TTFT p95 — attributed by stage  ★", 0, 8, 8, [
    ("prefill compute — engine", hq("vllm:request_prefill_time_seconds", "0.95")),
    ("KV transfer — NIXL", hq("vllm:nixl_xfer_time_seconds", "0.95")),
    ("queue wait — engine", hq("vllm:request_queue_time_seconds", "0.95")),
    ("worker admission wait", hq("dynamo_work_handler_permit_wait_seconds", "0.95")),
], unit="ms", stack=True,
   desc="The ★ panel: TTFT split into prefill compute, the KV hop over "
        "PCIe, and the two waits before either of them starts. This is how an SLO "
        "miss gets attributed to a stage instead of merely reported.\n\n"
        "HONEST CAVEAT: p95s are not additive, so the stack height is not the TTFT "
        "p95 on the Overview dial — it is an attribution, not an identity. Compare "
        "shapes and relative size; use the dial for the number. Stacking avg instead "
        "would add up, but would hide exactly the tail the SLO is about.\n\n"
        "Four series, stacked — deliberately at the limit where stacked segments "
        "stay tellable apart. The KV-transfer series is only present in "
        "disaggregated mode with a NIXL connector configured.")
lat.ts("Stage duration — prefill vs decode", 8, 8, 8, [
    ("prefill p95", hq("vllm:request_prefill_time_seconds", "0.95")),
    ("prefill avg", havg("vllm:request_prefill_time_seconds")),
    ("decode p95", hq("vllm:request_decode_time_seconds", "0.95")),
    ("decode avg", havg("vllm:request_decode_time_seconds")),
], unit="ms",
   desc="The engine's own two stage timers, summed over every worker. Prefill scales "
        "with ISL, decode with OSL — so the ratio between these two lines is what "
        "decides whether disaggregation pays for itself on this workload.\n\n"
        "Split per role further down; here they are deliberately fleet-wide so the "
        "two stages can be compared on one axis.")
lat.ts("Frontend stage duration — Dynamo's own hops", 16, 8, 8, [
    ("p95 — {{stage}}",
     hq("dynamo_frontend_stage_duration_seconds", "0.95", by="stage")),
    ("avg — {{stage}}",
     havg("dynamo_frontend_stage_duration_seconds", by="stage")),
], unit="ms",
   desc="The two panels to the left measure the ENGINE's stages; this one measures "
        "DYNAMO's — preprocess (tokenize/template), route (worker selection) and "
        "transport_roundtrip. Together they close the gap between the client's TTFT "
        "and the engine's.\n\n"
        "Recorded in a live scrape of the B70 test host, but NOT present in the "
        "v1.4.1 metric catalogue these dashboards were first built against — so on an older "
        "frontend this panel is empty and the `stage_requests` gauges on Internals "
        "are the fallback (depth rather than duration).")

lat.details("Details · the three queues and the transport between them")
lat.ts("Queued · in-flight (fleet)", 0, 8, 7, [
    ("route — waiting for a worker",
     'sum(dynamo_frontend_stage_requests{stage="route"})'),
    ("dispatch — assigned, awaiting the backend",
     'sum(dynamo_frontend_stage_requests{stage="dispatch"})'),
    ("active at the frontend", f"sum(dynamo_frontend_active_requests{M})"),
    ("worker admission queue depth",
     per_process("dynamo_work_handler_queue_depth")),
], unit="short",
   desc="Fleet-wide queue depth at each hop, in order. `route` means no worker is "
        "free — add workers. `dispatch` and the worker admission queue mean the "
        "workers you have are slow or capped — raise their limits.\n\n"
        "Broken out per worker on the Internals dashboard; shown as a bar gauge on "
        "the Overview when you only need to know which one is deepest.")
lat.ts("Permit wait — the real scheduling delay  ★", 8, 8, 7,
       quantiles("dynamo_work_handler_permit_wait_seconds", model=False), unit="ms",
       desc="dynamo_work_handler_permit_wait_seconds — how long a request actually "
            "waited to acquire a work-handler permit. This MEASURES the queue delay "
            "that a 'TTFT minus prefill compute' subtraction only estimates, and "
            "unlike a subtraction it works in aggregated mode and needs no prefill "
            "component.\n\n"
            "A histogram with no dynamo_component or worker_id label, so this is "
            "ONE fleet-wide distribution pooled across every worker's admission "
            "queue, not a line per worker. The per-worker queue depth is on the "
            "Internals dashboard.")
lat.ts("Request plane latency — frontend ⇄ worker over NATS", 16, 8, 7,
       [(f"queue {l}", e) for l, e in
        quantiles("dynamo_request_plane_queue_seconds", model=False)]
       + [("send avg",
           f"1000 * sum(rate(dynamo_request_plane_send_seconds_sum[{RI}])) / "
           f"(sum(rate(dynamo_request_plane_send_seconds_count[{RI}])) > 0)"),
          ("roundtrip TTFT avg",
           f"1000 * sum(rate(dynamo_request_plane_roundtrip_ttft_seconds_sum[{RI}])) / "
           f"(sum(rate("
           f"dynamo_request_plane_roundtrip_ttft_seconds_count[{RI}])) > 0)")],
       unit="ms",
       desc="Cost of moving the request between frontend and worker over NATS, "
            "separate from the time the engine spends on it. roundtrip_ttft is the "
            "transport-level view of TTFT; the gap between it and the frontend's "
            "TTFT is Dynamo's own overhead.\n\n"
            "This is NOT the KV-cache path — NIXL moves KV separately, on the "
            "Disaggregation dashboard.")

lat.details("Details · the workload: sequence lengths, outcomes, rejections, preemptions, cached tokens")
lat.ts("Sequence length — ISL vs OSL", 0, 8, 7, [
    ("ISL avg", "sum(rate(dynamo_frontend_input_sequence_tokens_sum"
                '{model=~"$model"}[' + RI + "])) / (sum(rate("
                'dynamo_frontend_input_sequence_tokens_count{model=~"$model"}['
                + RI + "])) > 0)"),
    ("ISL p99", "histogram_quantile(0.99, sum by (le) (rate("
                'dynamo_frontend_input_sequence_tokens_bucket{model=~"$model"}['
                + RI + "])))"),
    ("OSL avg", "sum(rate(dynamo_frontend_output_sequence_tokens_sum"
                '{model=~"$model"}[' + RI + "])) / (sum(rate("
                'dynamo_frontend_output_sequence_tokens_count{model=~"$model"}['
                + RI + "])) > 0)"),
    ("OSL p99", "histogram_quantile(0.99, sum by (le) (rate("
                'dynamo_frontend_output_sequence_tokens_bucket{model=~"$model"}['
                + RI + "])))"),
], unit="short",
   desc="ISL drives prefill cost, OSL drives decode cost. The ISL:OSL ratio is what "
        "decides whether disaggregation will pay off at all — and the first thing to "
        "check when latency moved but nothing about the deployment changed.")
lat.ts("Request rate by status", 8, 8, 7, [
    ("{{status}} {{error_type}}",
     'sum by (status, error_type) (rate(dynamo_frontend_requests_total'
     '{model=~"$model"}[' + RI + "]))"),
], unit="reqps", stack=True,
   desc="error_type values: cancelled, validation, not_found, not_implemented, "
        "overload, internal.")
lat.ts("Rejections, cancellations, migrations", 16, 8, 7, [
    ("rejected 529", 'sum(rate(dynamo_frontend_model_rejection_total'
                     '{model=~"$model"}[' + RI + "]))"),
    ("cancelled {{request_type}}",
     'sum by (request_type) (rate(dynamo_frontend_model_cancellation_total'
     '{model=~"$model"}[' + RI + "]))"),
    ("migrated {{migration_type}}",
     'sum by (migration_type) (rate(dynamo_frontend_model_migration_total'
     '{model=~"$model"}[' + RI + "]))"),
    ("disconnected clients", "sum(dynamo_frontend_disconnected_clients)"),
], unit="short",
   desc="Rejections are the frontend shedding load (HTTP 529) because every worker "
        "was busy — the clearest saturation signal. Migrations mean a worker went "
        "away mid-request and Dynamo moved it. The Overview counts rejections over "
        "the window; this shows when they happened.")

lat.line()
lat.ts("Preemptions & request outcomes", 0, 12, 7, [
    (f"preemptions/s · {ROLE_LEG}",
     f"max by ({ROLE_BY}) " + dyn_only(f"rate(vllm:num_preemptions_total[{RI}])")),
    ("{{finished_reason}}/s",
     per_worker(f"rate(vllm:request_success_total[{RI}])", by="finished_reason")),
], unit="short",
   desc="Preemptions are decode-side KV pressure — the engine evicting a running "
        "sequence to admit another. They should stay near zero; a slope means the "
        "decode card is over-committed, and it shows up as a rising ITL p99.\n\n"
        "finished_reason splits completions into stop / length / abort / error, which "
        "is how you tell 'the SLO looks fine because half the answers were "
        "truncated' apart from a genuinely healthy run.")
lat.ts("Cached tokens per request (prefix cache reuse)", 12, 12, 7,
       quantiles("dynamo_frontend_cached_tokens", scale=1), unit="short",
       desc="Tokens served from the prefix cache per request. Compare against ISL "
            "avg to the left — a high ratio means most of the prompt never needed "
            "prefill, which is the cheapest possible latency win.\n\n"
            "The engine's cross-instance view of the same question (did decode reuse "
            "the prefiller's KV?) is on the Disaggregation dashboard.")

SHEETS.append(lat)

# ══════════════════════════════════════════════════════════════════════════════
# 3 · DISAGGREGATION — the KV hop, and whether the two cards really differ.
# ══════════════════════════════════════════════════════════════════════════════
nx = Sheet(
    uid="dynamo-nixl",
    title="Dynamo P/D — Disaggregation & the KV hop",
    tags=["dynamo", "inference", "phase2", "prefill-decode", "nixl"],
    variables=("DS", "model", "prefill_node", "prefill_card", "decode_node", "decode_card"),
    description=(
        "Does disaggregation pay for itself on this hardware? Disaggregation spends "
        "a second card and a PCIe hop to hit the same SLO, so this dashboard is the "
        "cost and the payoff, side by side: what the KV transfer cost, how much "
        "prefill compute it avoided, and whether the two cards are genuinely doing "
        "different work.\n\n"
        "The KV path is whatever UCX picks on the host (UCX_TLS on the workers): a GPU "
        "copy over PCIe, or TCP through the host. These panels measure the transfer, "
        "not the path. On 2x Arc Pro B70 there is no NVLink.\n\n"
        "Two open rows: what the hop cost and whether it paid off. KV cache and "
        "routing, and the per-card hardware comparison, are kept in collapsed Details "
        "rows below, one click away.\n\n"
        "The vllm:nixl_* series register ONLY when a KV connector is configured "
        "(--kv-transfer-config NixlConnector). An empty NIXL row means aggregated "
        "serving, not a broken dashboard.\n\n"
        "The card panels put prefill and decode on SHARED axes, one measure per "
        "panel — compute, then VRAM, then power. That is the layout the comparison "
        "needs: two cards on one scale, rather than one card with two scales."),
)

nx.row("NIXL KV transfer — what the hop cost")
nx.ts("KV transfer latency — the disagg tax on TTFT", 0, 6, 8, [
    ("xfer p50", hq("vllm:nixl_xfer_time_seconds", "0.50")),
    ("xfer p95", hq("vllm:nixl_xfer_time_seconds", "0.95")),
    ("xfer p99", hq("vllm:nixl_xfer_time_seconds", "0.99")),
    ("post (submit/queue) p95", hq("vllm:nixl_post_time_seconds", "0.95")),
    ("router estimate",
     "1000 * avg(dynamo_component_router_kv_transfer_estimated_latency_seconds)"),
], unit="ms",
   desc="How long the KV cache took to move from the prefill card to the decode "
        "card, and how much of that was submit/queue time rather than wire time "
        "(`post`). A reference run on this hardware measured ~176 ms per transfer over 571 "
        "transfers with zero failures.\n\n"
        "`router estimate` is the router's own predicted transfer cost — what it "
        "believed when it chose the pair, against what the connector then measured. "
        "It is read as a gauge; if your Dynamo exports it as a histogram the series "
        "is empty, and the measured quantiles are the ones to trust either way.")
nx.ts("KV bytes transferred / s", 6, 6, 8, [
    ("bytes/s", counter_any("vllm:nixl_bytes_transferred")),
], unit="Bps",
   desc="KV volume on the link. Divide by the transfer rate panel to the right for "
        "bytes per transfer.\n\n"
        "There is no xpumd PCIe counter to compare against on this host — "
        "hw_gpu_io_rate_bytes_per_second is not exported by v2.0.1 — and this number "
        "is the better one anyway: it counts the KV handoff specifically rather than "
        "all PCIe traffic.\n\n"
        "Bandwidth, not correctness, is the open item on this link.")
nx.ts("Transfer rate & fragmentation", 12, 6, 8, [
    ("transfers/s", per_worker(f"rate(vllm:nixl_xfer_time_seconds_count[{RI}])")),
    ("descriptors/s", counter_any("vllm:nixl_num_descriptors")),
], unit="short",
   desc="Prometheus carries no in-flight-transfer gauge, so an 'in-flight "
        "transfers' view is shown here as the completion rate plus how fragmented "
        "each transfer was.\n\n"
        "Descriptors per transfer climbing while bytes/s stays flat means the KV "
        "blocks are scattered — more, smaller DMAs for the same payload.")
nx.ts("Transfer failures & worker liveness — must stay flat at zero", 18, 6, 8, [
    ("failed transfers/s", counter_any("vllm:nixl_num_failed_transfers")),
    ("failed notifications/s", counter_any("vllm:nixl_num_failed_notifications")),
    ("KV expired before collection/s", counter_any("vllm:nixl_num_kv_expired_reqs")),
    ("workers registered — {{worker_type}}",
     "sum by (worker_type) (dynamo_component_router_worker_registered)"),
    ("workers live (v1.4.1-safe)", worker_count()),
], unit="short",
   desc="The fault-injection panel from the test plan: kill the decoder mid-run and "
        "errors must appear and liveness must drop within one 5 s scrape.\n\n"
        "`workers registered` is the router's per-role liveness gauge — newer Dynamo "
        "than v1.4.1 exports it; `workers live` is the v1.4.1-safe equivalent, "
        "counted per worker_id from dynamo_component_inflight_requests, so at "
        "least one of the two is always populated.\n\n"
        "KV expiry means the decoder did not collect the KV in time — the prefill "
        "work was thrown away.")

nx.row("Did the hop pay off?")
# Per role, never summed: prefill's external hit rate is always 0% (it builds the KV) and
# decode's always ~100% (all its KV arrives through NIXL), so a sum over both reads ~50%.
DEC_EXT = '{dynamo_component="backend"}'
nx.ts("KV reuse — decode's KV from prefill, prefill's own prefix cache", 0, 8, 7, [
    ("decode: KV received from prefill",
     per_worker(f"rate(vllm:external_prefix_cache_hits_total{DEC_EXT}[{RI}])") + " / (" +
     per_worker(f"rate(vllm:external_prefix_cache_queries_total{DEC_EXT}[{RI}])") + " > 0)"),
    ("prefill: prompt found in its prefix cache", local_prefix_rate("prefill")),
    ("decode KV hits/s",
     per_worker(f"rate(vllm:external_prefix_cache_hits_total{DEC_EXT}[{RI}])")),
    ("decode KV queries/s",
     per_worker(f"rate(vllm:external_prefix_cache_queries_total{DEC_EXT}[{RI}])")),
], unit="percentunit",
   overrides=[{"matcher": {"id": "byRegexp", "options": ".*/s$"},
               "properties": [{"id": "unit", "value": "short"},
                              {"id": "custom.axisPlacement", "value": "right"}]}],
   desc="Two different caches, one line each.\n\n"
        "`decode: KV received from prefill` is vLLM's EXTERNAL prefix-cache hit rate on the "
        "decode worker: the share of its KV that arrived through NIXL instead of being "
        "computed. ~100% means disaggregation works: decode computes no prompt itself. A "
        "drop means decode recomputed prompts.\n\n"
        "`prefill: prompt found in its prefix cache` is the prefill worker's own prefix "
        "cache, the same number as the Overview's Prefix-cache hit rate dial: high when "
        "prompts share a beginning, ~0% with unique prompts.\n\n"
        "Never add the two workers' external rates together: prefill's is always 0%, so "
        "the sum reads ~50% whatever happens.\n\n"
        "The query rate is on the same panel on purpose, so a hit rate computed from three "
        "requests cannot masquerade as a trend.")
nx.ts("Prefill work saved by transferred KV", 8, 8, 7, [
    ("KV-computed tokens/s (reused)",
     counter_any("vllm:request_prefill_kv_computed_tokens")),
    ("prompt tokens/s (prefill work done)",
     per_worker(f"rate(vllm:prompt_tokens_total[{RI}])")),
], unit="short",
   desc="vllm:request_prefill_kv_computed_tokens is prefill work AVOIDED because the "
        "KV already existed — the payoff side of the transfer whose cost the latency "
        "panel shows. Read it as a fraction of prompt tokens/s on the same axis: the "
        "closer the two lines, the less prefill compute the deployment is actually "
        "paying for.")
nx.ts("Router KV hit rate — predicted vs measured", 16, 8, 7, [
    ("predicted (router, kv mode)",
     havg("dynamo_component_router_kv_hit_rate", scale=1)),
    ("measured — {{dynamo_component}} {{dyn_target}}",
     by_target("dynamo_component_kv_cache_hit_rate")),
], unit="percentunit", maxv=1,
   desc="Was the routing decision a good one? `predicted` is the overlap the KV "
        "router expected when it chose the worker; `measured` is the prefix-cache "
        "hit rate the worker actually achieved. A persistent gap means the router's "
        "index has drifted from reality — check the KV cache events panel below.\n\n"
        "`measured` is TRI-STATE: absent means the engine reported no measurement at "
        "all (no requests yet, or no prefix cache), which is NOT the same as 0. Never "
        "alert on == 0 here; use absent().")

nx.details("Details · KV cache and KV routing: utilisation, blocks, routing overhead, cache events")
nx.ts("KV cache utilisation per worker", 0, 6, 7,
      named_by_card("dynamo_component_gpu_cache_usage_percent"),
      unit="percentunit", maxv=1,
   desc="NAMING TRAP: despite the `_percent` suffix this gauge is 0.0-1.0, not "
        "0-100 — confirmed in lib/backend-common/src/metrics.rs, which sets it "
        "straight from the engine snapshot with no scaling. NVIDIA's own disagg "
        "dashboard renders it as 0-100 and is wrong; this panel uses percentunit.\n\n"
        "Only decode / aggregated workers export it — prefill workers in "
        "disaggregated mode hand their KV straight over NIXL and keep no long-term "
        "cache. Above ~90% means requests are queueing on KV capacity.\n\n"
        "The Overview dials the MAX across workers; this shows every one, because "
        "one hot worker among ten is a routing problem, not a capacity problem.")
nx.ts("Total KV cache blocks per worker", 6, 6, 7,
      named_by_card("dynamo_component_total_blocks"), unit="short",
   desc="Capacity the engine allocated on the card. Cross-check against "
        "dynamo_frontend_model_total_kv_blocks in the Internals model-config panel.")
nx.ts("Routing overhead per request", 12, 6, 7, [
    (f"{k} avg",
     f"sum(rate(dynamo_router_overhead_{k}_ms_sum[{RI}])) / "
     f"(sum(rate(dynamo_router_overhead_{k}_ms_count[{RI}])) > 0)")
    for k in ("total", "block_hashing", "seq_hashing",
              "indexer_find_matches", "scheduling")
] + [("total p90",
      f"histogram_quantile(0.90, sum by (le) "
      f"(rate(dynamo_router_overhead_total_ms_bucket[{RI}])))")],
   unit="ms",
   desc="Cost of the routing decision itself, already in milliseconds. Only created "
        "when the frontend runs --router-mode kv; absent otherwise, so an empty "
        "panel here is expected on a plain round-robin frontend.")
nx.ts("KV cache events applied to the router index", 18, 6, 7, [
    ("{{event_type}} / {{status}}",
     f"sum by (event_type, status) "
     f"(rate(dynamo_component_kv_cache_events_applied[{RI}]))"),
], unit="short", stack=True,
   desc="Workers publish KV store/remove/clear events; the router applies them to "
        "its radix tree. Anything other than status=\"ok\" "
        "(parent_block_not_found, invalid_block, capacity_exhausted…) means the "
        "router's index is drifting from reality and its hit-rate predictions will "
        "be wrong — which is what the predicted-vs-measured panel above would show.\n\n"
        "Appears only when --router-kv-overlap-score-credit > 0. The scripts in "
        "this repo do not set it, so expect this panel empty unless you start with "
        "FRONTEND_ARGS=\"--router-kv-overlap-score-credit 1\".")

# Two series the original design asked for are NOT on this exporter. Verified against
# a live xpumd v2.0.1 on the 2x B70 host, 2026-09-03 — every family it exports:
#   hw_gpu_utilization_ratio  hw_memory_{size,usage}_bytes  hw_memory_utilization_ratio
#   hw_power_watts  hw_frequency_{hertz,limit_hertz,request_hertz,samples,throttle_status}
#   hw_energy_joules_total  hw_gpu_info  hw_status
# Missing, so deliberately NOT queried here:
#   hw_memory_bandwidth_utilization_ratio  -> gpu:memory_bandwidth is always EMPTY, so
#       "memory bandwidth %" cannot be shown. The decode card's bandwidth-bound
#       character has to be read from VRAM residency and power instead.
#   hw_gpu_io_rate_bytes_per_second        -> no PCIe counter. The wire view of the KV
#       handoff is vllm:nixl_bytes_transferred above.
#
# One measure per panel, both cards on the same axis. The old single dashboard drew
# one panel PER CARD with utilisation on the left axis and watts on the right; a
# second y-scale makes two unrelated quantities look like they cross and diverge, and
# it made the two cards impossible to compare because each had its own panel. Three
# single-axis panels answer the actual question — how do these two cards differ on
# this one measure — and answer it by putting the lines next to each other.
nx.details("Details · per-card hardware — PREFILL ${prefill_card:text} vs DECODE "
       "${decode_card:text} — is the asymmetry real? (xpumd, Phase 1 rules)")
# Every card panel names its two series explicitly rather than legending off a label.
# Two reasons. The legend has to say which card is the PREFILLER — that is the whole
# question on this dashboard, and no metric label carries the role. And the only label
# that could stand in, hw_name, is not the same string for the same card across metric
# families (gpu-0 on the gpu:* rules, mem-1 on the memory ratio, freq-1/freq-2 on the
# clocks), so a `{{hw_name}}` legend would silently change wording panel to panel.
#
# ${x:text} renders the variable's LABEL (gpu-0); the selector still uses its VALUE (the
# PCI address) AND the role's node — see PRE_SEL / DEC_SEL on the Overview.
CARD_LEG = [("PREFILL · ${prefill_card:text}", PRE_SEL),
            ("DECODE · ${decode_card:text}", DEC_SEL)]

nx.ts("Compute and copy engines — prefill vs decode", 0, 8, 7,
      [(f"compute · {l}", f"gpu:compute_utilization{s}") for l, s in CARD_LEG]
      + [(f"copy · {l}", f"gpu:copy_utilization{s}") for l, s in CARD_LEG],
      unit="percentunit", maxv=1,
      desc="Share of time each card's COMPUTE and COPY engine groups had work "
           "(gpu:compute_utilization, gpu:copy_utilization: xpumd's compute-all and "
           "copy-all groups). Busy time, not arithmetic throughput.\n\n"
           "What a healthy P/D run looks like on Arc Pro B70, measured: the DECODE card's "
           "compute engines stay near 100% busy for the whole run (decode is memory-bound, "
           "so the engines are occupied while they wait on memory). The PREFILL card's "
           "compute follows prompt work: low when prompts are prefix-cached, near 100% for "
           "long uncached prompts.\n\n"
           "The decode card's copy engines (~55-60% busy) follow decode token generation, "
           "NOT the KV transfer: they were lowest (21%) when NIXL moved the most (~32 MB/s). "
           "Read the KV hop from the transfer-time and bytes panels in the row above.\n\n"
           "Not gpu:utilization: that is xpumd's all-engines counter, which read 17% on a "
           "decode card whose compute engines were ~100% busy.\n\n"
           "Selected by PCI address through the card variables, never by hw_name, "
           "because xpumd reports the same card as gpu-1, mem-1, temp-1 and "
           "engine-2-compute-all. pci_bdf is the only reliable join key.")
nx.ts("VRAM % — prefill vs decode", 8, 8, 7,
      [(l, f"gpu:memory_utilization{s}") for l, s in CARD_LEG],
      unit="percentunit", maxv=1,
      desc="The mirror image of the compute panel: the DECODE card should hold VRAM "
           "high and steady for the whole generation, while the prefill card "
           "sawtooths — climbing as it writes KV, releasing once NIXL hands the "
           "blocks over.\n\n"
           "A prefill card pinned high means transfers are not draining.")
nx.ts("Power (W) — prefill vs decode", 16, 8, 7,
      [(l, f"gpu:power_watts{s}") for l, s in CARD_LEG], unit="watt",
      desc="Its own panel rather than a second axis on the utilisation panels: watts "
           "and ratios do not share a scale, and a right-hand axis makes them look "
           "as though they cross.\n\n"
           "This is also the closest available read on the decode card's "
           "bandwidth-bound character — xpumd v2.0.1 exports no "
           "hw_memory_bandwidth_utilization_ratio, so there is no bandwidth series "
           "to plot on this hardware.")

nx.line()
nx.ts("VRAM held per card — KV residency", 0, 8, 7,
      [(l, f"gpu:memory_used_bytes{s}") for l, s in CARD_LEG], unit="bytes",
   desc="Absolute VRAM in bytes for the two P/D cards, beside the percentage view "
        "above — this is the one to quote when sizing, since 96% of a B70 and 96% of "
        "a B50 are different numbers.\n\n"
        "In disaggregated serving most of the growth is KV.")
nx.ts("Energy per output token", 8, 8, 7, [
    ("joules / output token",
     'sum(max by (node, pci_bdf) ' + both_cards(
         'rate(hw_energy_joules_total{@C@}[' + RI + '])') + ")\n"
     f"/ (sum(rate(dynamo_frontend_output_tokens_total{M}[{RI}])) > 0)"),
], unit="joule",
   desc="Cumulative card energy per token actually delivered to a client — the "
        "efficiency number a P/D deployment has to justify itself on.\n\n"
        "`max by (node, pci_bdf)` picks the card-level energy counter without depending on "
        "xpumd's sensor-location label, so it does not silently double-count package "
        "and card sensors.\n\n"
        "NO DATA WHILE IDLE: with no tokens there is nothing to divide by, so the "
        "line stops instead of drawing standing power as if it were J/token.")
nx.ts("Thermals — GPU and VRAM temperature", 16, 8, 7,
      [(f"GPU · {l}", f"gpu:temperature_gpu{s}") for l, s in CARD_LEG]
      + [(f"VRAM · {l}", f"gpu:temperature_memory{s}") for l, s in CARD_LEG],
      unit="celsius",
   desc="Its own panel in °C rather than a right-hand axis on the throttling panel "
        "below — one axis per panel, so nothing has to be mentally rescaled.\n\n"
        "Temperature is the cause; the throttle flag below is the effect that costs "
        "you throughput. Watch them together.")

nx.line()
nx.ts("Throttling — the flag, and the clock it cost", 0, 24, 6,
      [(f"throttled (1 = yes) · {l}",
        'max by (node, pci_bdf) (hw_frequency_throttle_status'
        f'{{hw_frequency_domain="gpu",{c}}})')
       for l, c in (("PREFILL · ${prefill_card:text}", PRE_COND),
                    ("DECODE · ${decode_card:text}", DEC_COND))]
      + [(f"clock / limit · {l}",
          f"gpu:frequency_hz{s}\n/ on(node, pci_bdf) group_left() "
          "max by (node, pci_bdf) (hw_frequency_limit_hertz"
          + s.replace("{", '{hw_frequency_domain="gpu",')
          + " or on(node, pci_bdf) hw_frequency_limit_hertz" + s + ")")
         for l, s in CARD_LEG],
      unit="percentunit", maxv=1,
   desc="hw_frequency_throttle_status IS exported by xpumd v2.0.1 — verified live on "
        "the B70 host 2026-09-03, reading 0 on both cards. Earlier notes "
        "said it was removed in v2.0.0; that is wrong for this "
        "exporter, so the throttle flag is read directly instead of inferred.\n\n"
        "The `gpu` frequency domain only — xpumd also reports media and memory "
        "domains, which would otherwise triple every series. Joined on (node, pci_bdf) "
        "because the throttle gauge labels the card `freq-2`, not `gpu-0`.\n\n"
        "`clock / limit` is the corroborating signal, and it shares this panel "
        "legitimately: a 0/1 flag and a 0-1 ratio are the same scale. A ratio falling "
        "while temperature climbs is throttling even if the flag misses it.\n\n"
        "This matters for P/D specifically: the two cards run different duty cycles, "
        "so one can throttle while the other idles — and a throttled prefill card "
        "looks exactly like an undersized one on every other panel.")

SHEETS.append(nx)

# ══════════════════════════════════════════════════════════════════════════════
# 4 · INTERNALS — the debug surface. Everything per-worker, per-endpoint.
# ══════════════════════════════════════════════════════════════════════════════
# Refresh is 30 s, not 10 s: this dashboard runs ~30 queries and you open it
# deliberately, not to watch. That is the honest cost of keeping every row open
# instead of hiding panels behind collapsed rows.
intl = Sheet(
    uid="dynamo-internals",
    title="Dynamo P/D — Internals & per-worker detail",
    tags=["dynamo", "inference", "phase2", "prefill-decode", "internals"],
    variables=("DS", "model"),
    refresh="30s",
    description=(
        "The debug surface: everything split per worker, per endpoint, per error "
        "type. You come here with a hypothesis from one of the other three "
        "dashboards, not to browse.\n\n"
        "Two open rows: the engines per role (running vs waiting, tokens/s, KV cache) "
        "and scheduling (what is queued, which worker got it, concurrent sequences vs "
        "max_num_seqs). Topology, worker admission and runtime, and each component's "
        "own timings are kept in collapsed Details rows below; Grafana runs none of "
        "their queries until they are opened. Refreshes every 30 s.\n\n"
        "Rules of thumb that only this dashboard can settle: uneven series across "
        "workers of the same role means the routing policy is not balancing; a "
        "sawtooth in component uptime is a worker restart, and is the first thing to "
        "check when metrics reset."),
)

intl.row("vLLM engines, per role — running vs waiting, tokens/s, KV cache")
intl.ts("Running vs waiting, per role", 0, 8, 7, [
    (f"running · {ROLE_LEG}", f"sum by ({ROLE_BY}) " + dyn_only("vllm:num_requests_running")),
    (f"waiting · {ROLE_LEG}", f"sum by ({ROLE_BY}) " + dyn_only("vllm:num_requests_waiting")),
], unit="short",
   desc="Live load and queue depth inside the engine's own scheduler, per stage. "
        "Waiting on the prefill worker with an idle decode worker is the classic "
        "prefill-bound signature — and the reason to scale the two roles "
        "independently.")
intl.ts("Tokens/s — prompt (prefill) vs generation (decode)", 8, 8, 7, [
    (f"prompt tokens/s · {ROLE_LEG}",
     f"sum by ({ROLE_BY}) " + dyn_only(f"rate(vllm:prompt_tokens_total[{RI}])")),
    (f"generation tokens/s · {ROLE_LEG}",
     f"sum by ({ROLE_BY}) " + dyn_only(f"rate(vllm:generation_tokens_total[{RI}])")),
], unit="short",
   desc="Prefill work in versus decode throughput out. In a healthy disaggregated "
        "deployment prompt tokens land almost entirely on the prefill worker and "
        "generation tokens almost entirely on the decode worker; overlap means "
        "requests are being served locally instead of remotely prefilled.")
intl.ts("KV cache usage per role", 16, 8, 7, [
    (ROLE_LEG, f"max by ({ROLE_BY}) " + dyn_only("vllm:kv_cache_usage_perc")),
], unit="percentunit", maxv=1,
   desc="KV occupancy as the engine reports it (0.0-1.0 despite the `perc` name). "
        "Decode workers hold KV for the whole generation, prefill workers hand "
        "theirs over and release it — so a prefill worker pinned high means "
        "transfers are not draining. Above ~90% on decode, requests start queueing "
        "on KV capacity and preemptions follow.")

intl.line()
intl.ts("Worker request duration per worker — p50 / p90 / p99", 0, 24, 7, [
    (f"p{q[2:]} — {{{{dynamo_component}}}} · {{{{dyn_proc}}}}",
     f"1000 * histogram_quantile({q}, " + per_process(
     f'rate(dynamo_component_request_duration_seconds_bucket'
     f'{{dynamo_endpoint="generate"}}[{RI}])', by="dyn_proc, dynamo_component, le") + ")")
    for q in ("0.50", "0.90", "0.99")
], unit="ms",
   desc="Every worker's own latency distribution, side by side. Full width because "
        "with more than two workers the legend is the panel: one worker's p99 "
        "standing apart from its peers is the whole finding.")

intl.row("Scheduling — what is queued, and which worker got it")
intl.raw({
    "type": "table", "title": "Scheduled work per worker (live)",
    "description": "The router's own accounting of what it has assigned to each "
                   "worker, one row per worker. Both columns come from the frontend "
                   "(dynamo_frontend_worker_active_*), so they are guaranteed to "
                   "share the same worker_id namespace and always join.\n\n"
                   "NOTE: Prometheus has no per-request identity — there is no "
                   "metric carrying request IDs, prompts or arrival times. This is "
                   "as close to 'the scheduled jobs' as the metric surface gets: "
                   "how much work each worker currently holds. For individual "
                   "requests you need tracing (DYN_TRACING_ENABLED) or the frontend "
                   "request log.\n\n"
                   "In AGGREGATED mode every worker reports worker_type=\"decode\" "
                   "and both columns are populated by the one combined worker.",
    "targets": [
        {"refId": "A", "instant": True, "format": "table", "legendFormat": "",
         "expr": "sum by (worker_id, worker_type, dp_rank) "
                 "(dynamo_frontend_worker_active_prefill_tokens)"},
        {"refId": "B", "instant": True, "format": "table", "legendFormat": "",
         "expr": "sum by (worker_id) (dynamo_frontend_worker_active_decode_blocks)"},
    ],
    "transformations": [
        {"id": "joinByField", "options": {"byField": "worker_id", "mode": "outer"}},
        {"id": "organize", "options": {
            "excludeByName": {"Time": True, "Time 1": True, "Time 2": True},
            "renameByName": {
                "worker_id": "Worker ID", "worker_type": "Role", "dp_rank": "DP rank",
                "Value #A": "Active prefill tokens",
                "Value #B": "Active decode blocks"},
            "indexByName": {"worker_id": 0, "worker_type": 1, "dp_rank": 2,
                            "Value #A": 3, "Value #B": 4}}},
        {"id": "sortBy", "options": {"fields": {},
                                     "sort": [{"field": "Worker ID"}]}},
    ],
    "fieldConfig": {"defaults": {"custom": {"align": "left", "filterable": True}},
                    "overrides": [{
                        "matcher": {"id": "byRegexp", "options": "Active.*"},
                        "properties": [{"id": "unit", "value": "short"},
                                       {"id": "decimals", "value": 0},
                                       {"id": "custom.cellOptions",
                                        "value": {"type": "gauge",
                                                  "mode": "gradient"}}]}]},
    "options": {"showHeader": True, "cellHeight": "sm"},
}, 0, 10, 8)
intl.ts("Waiting to be scheduled vs dispatched", 10, 14, 8, [
    ("preprocess — tokenizing, not yet routed",
     'sum(dynamo_frontend_stage_requests{stage="preprocess"})'),
    ("route — waiting for a worker to be chosen",
     'sum(dynamo_frontend_stage_requests{stage="route"})'),
    ("dispatch — scheduled, awaiting the backend",
     'sum(dynamo_frontend_stage_requests{stage="dispatch"})'),
    ("router queue — pending requests",
     "sum(dynamo_frontend_router_queue_pending_requests)"),
], unit="short", stack=True,
   desc="The scheduling funnel, in order. `route` is the scheduling queue proper: "
        "requests the frontend has accepted but not yet assigned to a worker, "
        "because every worker is at capacity (or the KV router is still choosing). "
        "`dispatch` is already-assigned work waiting on the backend, so it contains "
        "backend prefill time and is NOT queue delay.\n\n"
        "Reading it: height in `route` means add workers; height in `dispatch` with "
        "an empty `route` means the workers you have are slow, not oversubscribed.")

intl.line()
intl.ts("Requests scheduled per worker", 0, 8, 7,
        named_workers('dynamo_component_inflight_requests'
                      '{dynamo_endpoint="generate"}'), unit="short",
   desc="Counted at the worker rather than at the router, so this is what actually "
        "landed. Compare with the table: a worker holding decode blocks but showing "
        "no inflight requests has finished its work and is still caching KV.\n\n"
        "Uneven series across workers of the same role = the routing policy is not "
        "balancing. Perfectly even = round-robin.")
intl.ts("Concurrent sequences vs max_num_seqs", 8, 8, 7, [
    ("scheduled sequences",
     per_worker('dynamo_component_inflight_requests{dynamo_endpoint="generate"}')),
    ("max_num_seqs (engine budget)",
     'dynamo_frontend_model_max_num_seqs{model=~"$model"}'),
], unit="short",
   desc="Raw counts, deliberately not a ratio: max_num_seqs is the budget the engine "
        "registered for ONE worker, while the scheduled count is summed across all "
        "of them. With a single worker the two are directly comparable and the top "
        "line is the ceiling. Touching it means the engine is batching at capacity "
        "and further load turns into `route` queue depth, then HTTP 529s.")
intl.ts("Active prefill tokens vs max_num_batched_tokens", 16, 8, 7, [
    ("active prefill tokens", "sum(dynamo_frontend_worker_active_prefill_tokens)"),
    ("max_num_batched_tokens (engine budget)",
     'dynamo_frontend_model_max_num_batched_tokens{model=~"$model"}'),
], unit="short",
   desc="The token-budget view of the same scheduler. vLLM's scheduler admits work "
        "until either max_num_seqs or max_num_batched_tokens is hit, so whichever of "
        "these two panels reaches its ceiling first tells you which knob is binding. "
        "Long prompts bind on tokens; many short prompts bind on seqs.\n\n"
        "The cost of the scheduling decision itself is on the Disaggregation "
        "dashboard (dynamo_router_overhead_scheduling_ms), and only exists with "
        "--router-mode kv.")

# All of these are UNLABELLED process-wide gauges/histograms (IntGauge, not
# IntGaugeVec), verified in lib/runtime/src/metrics/work_handler_pool.rs at v1.4.1.
# There is no dynamo_component label to split on, so every panel is per process:
# per_process() keys on the scraped port, which a worker scraped twice shares.
# ══ DETAILS — kept, collapsed ══
intl.details("Details · topology and throughput: components, pipeline, uptime, model configuration")
# One row per process. uptime has no dynamo_component, so borrow it from the worker's
# generate endpoint by worker_id (0 * keeps the uptime value); `or on(worker_id)`
# keeps processes with no generate endpoint, i.e. the frontend.
# node and pod place each process on the cluster; both are absent on Docker, where the
# two duplicate scrapes of one worker therefore still collapse into a single row.
# The Card column shows the card's NAME (gpu-0), never its PCI address: the pinned
# dyn_card is joined to the gpu:* rules on (node, card) to borrow hw_name — the same
# name the dropdowns, row titles and legends use. `or` keeps the processes that have
# no card (the frontend, or a worker whose card is not pinned) as rows with Card blank.
_UPTIME_RAW = ("max by (worker_id, dynamo_namespace, dyn_role, dyn_card, node, pod) "
               "(dynamo_component_uptime_seconds)")
_UPTIME_CARD = (f"{_UPTIME_RAW}\n  * on(node, dyn_card) group_left(hw_name) "
                f"({_CARD_BY_BDF} * 0 + 1)")
# `unless` drops the card-less copy of a process that DID resolve: the joined series
# carries an extra hw_name label, so `or` alone would keep both.
_UPTIME = (f"(({_UPTIME_CARD})\n or ({_UPTIME_RAW}\n unless on(worker_id, pod) "
           f"({_UPTIME_CARD})))")
TOPOLOGY = (f"({_UPTIME}\n + on(worker_id) group_left(dynamo_component) (0 * max by "
            "(worker_id, dynamo_component) (dynamo_component_inflight_requests"
            '{dynamo_endpoint="generate"})))\n'
            f"or on(worker_id) {_UPTIME}")
intl.raw({
    "type": "table", "title": "Registered Dynamo components (live)",
    "description": "Every Dynamo process currently exposing dynamo_component_* on its "
                   "system port (DYN_SYSTEM_PORT): one row per process, however many "
                   "times it is scraped.\n\n"
                   "dynamo_component_uptime_seconds carries no dynamo_component label, "
                   "so Component is joined in by worker_id from the worker's `generate` "
                   "endpoint. A blank Component is a process with no generate endpoint "
                   "(the frontend). Role is the target's role label. Card is the GPU's name "
                   "(gpu-N, as in the card dropdowns), blank where the process is not "
                   "pinned to a card.\n\n"
                   "Node and Pod come from Kubernetes discovery and say where each "
                   "process runs on a multi-node cluster; they are blank on a Docker "
                   "host.",
    "targets": [{"refId": "A", "expr": TOPOLOGY, "instant": True,
                 "format": "table", "legendFormat": ""}],
    "transformations": [
        {"id": "organize", "options": {
            "excludeByName": {"Time": True, "__name__": True, "job": True,
                              "dyn_card": True},
            "renameByName": {
                "dynamo_component": "Component", "dyn_role": "Role",
                "hw_name": "Card", "dynamo_namespace": "Dynamo namespace",
                "node": "Node", "pod": "Pod",
                "worker_id": "Worker ID", "Value": "Uptime (s)"},
            "indexByName": {"dynamo_component": 0, "dyn_role": 1, "node": 2,
                            "hw_name": 3, "pod": 4, "dynamo_namespace": 5,
                            "worker_id": 6, "Value": 7}}},
        {"id": "sortBy", "options": {"fields": {}, "sort": [
            {"field": "Component"}, {"field": "Role"}]}},
    ],
    "fieldConfig": {"defaults": {"custom": {"align": "left", "filterable": True}},
                    "overrides": [{
                        "matcher": {"id": "byName", "options": "Uptime (s)"},
                        "properties": [{"id": "unit", "value": "s"},
                                       {"id": "decimals", "value": 0}]}]},
    "options": {"showHeader": True, "cellHeight": "sm"},
}, 0, 10, 8)
intl.ts("Request pipeline stages by phase  ★", 10, 14, 8, [
    ("{{stage}} / {{phase}}",
     "sum by (stage, phase) (dynamo_frontend_stage_requests)"),
], unit="short", stack=True,
   desc="The orchestration panel. dynamo_frontend_stage_requests splits every "
        "in-flight frontend request into exactly one stage — preprocess "
        "(tokenize/template), route (worker selection, incl. KV-router queue), "
        "dispatch (transport + waiting for the backend's first response, so it "
        "contains backend prefill time).\n\n"
        "The `phase` label tells you the mode straight from the data: `aggregated` "
        "for a single combined worker, `prefill`/`decode` once disaggregation is on. "
        "preprocess reports an empty phase.\n\n"
        "Sustained height in `route` = no worker free; in `dispatch` = the worker is "
        "slow to first token.")

intl.line()
intl.ts("Throughput — requests/s and output tokens/s", 0, 8, 6, [
    ("requests/s",
     f'sum(rate(dynamo_frontend_requests_total{{model=~"$model"}}[{RI}]))'),
    ("output tokens/s",
     f'sum(rate(dynamo_frontend_output_tokens_total{{model=~"$model"}}[{RI}]))'),
], desc="Both series share an axis; requests/s is normally orders of magnitude "
        "smaller than tokens/s, so use the legend values rather than the shape.")
intl.ts("Component uptime", 8, 8, 6, [
    ("{{dyn_role}} · worker={{worker_id}}",
     "max by (worker_id, dyn_role, dynamo_namespace) (dynamo_component_uptime_seconds)"),
], unit="s",
   desc="A sawtooth here is a worker restart — the first thing to check when metrics "
        "reset or the topology table changes.\n\n"
        "Legended by worker_id and dyn_role, not dynamo_component/dynamo_endpoint: this "
        "metric carries NEITHER of those on the B70 host, so the obvious legend renders "
        "as a bare dash. It is the one dynamo_component_* metric that is not split by "
        "endpoint — one series per process, frontend included.")
intl.ts("Model configuration as registered by workers", 16, 8, 6, [
    ("total KV blocks", 'dynamo_frontend_model_total_kv_blocks{model=~"$model"}'),
    ("max num seqs", 'dynamo_frontend_model_max_num_seqs{model=~"$model"}'),
    ("max batched tokens",
     'dynamo_frontend_model_max_num_batched_tokens{model=~"$model"}'),
    ("context length", 'dynamo_frontend_model_context_length{model=~"$model"}'),
    ("KV block size", 'dynamo_frontend_model_kv_cache_block_size{model=~"$model"}'),
], unit="short",
   desc="Populated from worker backend registration — this is what the engine "
        "actually came up with on this host, not what you asked for. Flat lines are "
        "correct; a step means a worker re-registered.")

intl.details("Details · worker admission and runtime: admission queue, task pool, rejections, errors")
intl.ts("Admission queue — depth vs capacity", 0, 8, 7, [
    ("queue depth — {{dyn_proc}}", per_process("dynamo_work_handler_queue_depth", by="dyn_proc")),
    ("queue capacity — {{dyn_proc}}", per_process("dynamo_work_handler_queue_capacity", by="dyn_proc")),
], unit="short",
   desc="dynamo_work_handler_queue_depth is the bounded work queue inside the "
        "worker: requests that have arrived and are waiting for the dispatcher to "
        "pick them up. Capacity is a static gauge, so it draws the ceiling.\n\n"
        "This is a DIFFERENT queue from the frontend's `route` stage. Depth here "
        "means the request already reached the worker and is waiting on the worker's "
        "own concurrency limit — the frontend thinks it has been dispatched. Depth "
        "approaching capacity is what produces enqueue rejections.")
intl.ts("Task pool — active vs capacity", 8, 8, 7, [
    ("active tasks — {{dyn_proc}}", per_process("dynamo_work_handler_pool_active_tasks", by="dyn_proc")),
    ("pool capacity — {{dyn_proc}}", per_process("dynamo_work_handler_pool_capacity", by="dyn_proc")),
], unit="short",
   desc="Concurrently executing handler tasks against the configured pool size. "
        "Active pinned at capacity while the admission queue grows is the signature "
        "of a worker that is compute-bound rather than starved.")
intl.ts("Enqueue rejections", 16, 8, 7, [
    ("rejected/s — {{dyn_proc}}",
     per_process(f"rate(dynamo_work_handler_enqueue_rejected_total[{RI}])",
                 by="dyn_proc")),
], unit="short",
   desc="The worker refusing work because its bounded queue was full. Must stay at "
        "zero. Non-zero here and HTTP 529s at the frontend are the same event seen "
        "from both ends — the Overview counts the frontend side.")

intl.line()
intl.ts("Runtime saturation — Dynamo's own async runtime", 0, 12, 7, [
    ("busy ratio — {{dyn_proc}}", per_process("dynamo_tokio_worker_busy_ratio", by="dyn_proc")),
    ("global queue depth — {{dyn_proc}}", per_process("dynamo_tokio_global_queue_depth", by="dyn_proc")),
    ("blocking queue depth — {{dyn_proc}}", per_process("dynamo_tokio_blocking_queue_depth", by="dyn_proc")),
    ("event loop stalls/s — {{dyn_proc}}",
     per_process(f"rate(dynamo_frontend_event_loop_stall_total[{RI}])", by="dyn_proc")),
], unit="short",
   desc="A high busy ratio with a growing global queue means Dynamo's RUNTIME is the "
        "bottleneck — not the engine, not the card. No other panel can say that.\n\n"
        "Per-process, legended by port: the frontend and each worker "
        "(DYN_SYSTEM_PORT) appear separately, once each even when scraped twice; there is no dynamo_component label on "
        "these, they are process-wide gauges.\n\n"
        "Event-loop stalls should be flat zero; any slope means a blocking call "
        "landed on an async thread.\n\n"
        "SCALE WARNING: a live scrape on the B70 test host read busy_ratio on a "
        "0-1000 scale (>950 = saturated), while the v1.4.1 source documents 0-1. The "
        "panel plots the raw value and does not scale it — read the legend: values "
        "near 1 mean the 0-1 form, values in the hundreds mean per-mille.")
intl.ts("Worker errors & cancellations", 12, 12, 7, [
    ("error {{error_type}} — {{dyn_proc}}",
     per_process(f"rate(dynamo_component_errors_total[{RI}])", by="dyn_proc, error_type")),
    ("cancelled — {{dyn_proc}}",
     per_process(f"rate(dynamo_component_cancellation_total[{RI}])", by="dyn_proc")),
], unit="short",
   desc="error_type localises the failure: deserialization/invalid_message "
        "(ingress), response_stream (before generate), generate (the engine itself — "
        "the one that means inference failed), publish_response / publish_final "
        "(streaming back). Note publish_response also fires on client cancellation.")

intl.details("Details · prefill ⇄ decode components: timings, throughput, in-flight, endpoints, data plane")
intl.ts("Prefill worker processing time", 0, 8, 7, [
    ("avg — {{dyn_proc}}",
     "1000 * " + per_process(f"rate(dynamo_component_request_duration_seconds_sum"
     f"{{{PREFILL}}}[{RI}])", by="dyn_proc") + " / (" + per_process(
     f"rate(dynamo_component_request_duration_seconds_count{{{PREFILL}}}[{RI}])",
     by="dyn_proc") + " > 0)"),
    ("p99 — {{dyn_proc}}",
     "1000 * histogram_quantile(0.99, " + per_process(
     f"rate(dynamo_component_request_duration_seconds_bucket{{{PREFILL}}}[{RI}])",
     by="dyn_proc, le") + ")"),
], unit="ms",
   desc="Prefill compute AND the NIXL KV-cache transfer to the decode worker. Empty "
        "in aggregated mode — no `prefill` component exists. avg > 5 s or p99 > 10 s "
        "means the prefill worker is saturated.")
intl.ts("Decode worker request duration", 8, 8, 7, [
    ("avg — {{dyn_proc}}",
     "1000 * " + per_process(f"rate(dynamo_component_request_duration_seconds_sum"
     f"{{{DECODE}}}[{RI}])", by="dyn_proc") + " / (" + per_process(
     f"rate(dynamo_component_request_duration_seconds_count{{{DECODE}}}[{RI}])",
     by="dyn_proc") + " > 0)"),
    ("p99 — {{dyn_proc}}",
     "1000 * histogram_quantile(0.99, " + per_process(
     f"rate(dynamo_component_request_duration_seconds_bucket{{{DECODE}}}[{RI}])",
     by="dyn_proc, le") + ")"),
], unit="ms",
   desc="The FULL decode session for all output tokens, not time to first token. In "
        "aggregated mode this is the whole request (prefill + decode), so it tracks "
        "the frontend E2E latency.")
intl.ts("Component latency — prefill vs decode vs frontend", 16, 8, 7, [
    ("prefill avg",
     f"1000 * sum(rate(dynamo_component_request_duration_seconds_sum"
     f"{{{PREFILL}}}[{RI}])) / (sum(rate("
     f"dynamo_component_request_duration_seconds_count{{{PREFILL}}}[{RI}])) > 0)"),
    ("decode avg",
     f"1000 * sum(rate(dynamo_component_request_duration_seconds_sum"
     f"{{{DECODE}}}[{RI}])) / (sum(rate("
     f"dynamo_component_request_duration_seconds_count{{{DECODE}}}[{RI}])) > 0)"),
    ("frontend E2E avg",
     f'1000 * sum(rate(dynamo_frontend_request_duration_seconds_sum{{model=~"$model"}}'
     f'[{RI}])) / (sum(rate(dynamo_frontend_request_duration_seconds_count'
     f'{{model=~"$model"}}[{RI}])) > 0)'),
], unit="ms",
   desc="Only dynamo_endpoint=\"generate\" is counted, so maintenance RPCs like "
        "clear_kv_blocks are excluded. Frontend E2E is drawn alongside so you can "
        "see how much of the request the components account for.")

intl.line()
intl.ts("Throughput — prefill vs decode", 0, 8, 7, [
    ("prefill — {{worker_id}}",
     per_worker(f"rate(dynamo_component_requests_total{{{PREFILL}}}[{RI}])",
                by="worker_id")),
    ("decode — {{worker_id}}",
     per_worker(f"rate(dynamo_component_requests_total{{{DECODE}}}[{RI}])",
                by="worker_id")),
], unit="reqps",
   desc="In a healthy disaggregated deployment these two rates track each other — "
        "one prefill call per decode call. A divergence means requests are being "
        "handled locally instead of remotely prefilled.")
intl.ts("Requests in flight per component", 8, 8, 7,
        named_workers("dynamo_component_inflight_requests",
                      by="dynamo_component, dynamo_endpoint, worker_id",
                      suffix=" · {{dynamo_endpoint}}"), unit="short",
   desc="dynamo_component_inflight_requests, split by role. Shows how the "
        "orchestrator is actually spreading concurrency across workers. The Overview "
        "shows the same numbers as a bar gauge when you only need the balance.")
intl.ts("Requests by endpoint (incl. maintenance RPCs)", 16, 8, 7, [
    ("{{dynamo_component}}/{{dynamo_endpoint}}",
     per_worker(f"rate(dynamo_component_requests_total[{RI}])",
                by="dynamo_component, dynamo_endpoint")),
], unit="reqps",
   desc="Unfiltered by endpoint, so clear_kv_blocks and worker_kv_indexer_query_dp0 "
        "show up here. Useful for spotting KV-indexer chatter or unexpected cache "
        "flushes.")

intl.line()
intl.ts("Per-worker active prefill tokens", 0, 8, 7, [
    ("{{worker_type}} · worker={{worker_id}} · dp={{dp_rank}}",
     "dynamo_frontend_worker_active_prefill_tokens"),
], unit="short",
   desc="The router's own view of each worker's load, published by the frontend. "
        "worker_type is prefill/decode in disaggregated mode; in AGGREGATED mode "
        "every worker reports worker_type=\"decode\", so this panel still works — it "
        "just shows the combined worker's prefill backlog.")
intl.ts("Per-worker active decode blocks", 8, 8, 7, [
    ("{{worker_type}} · worker={{worker_id}} · dp={{dp_rank}}",
     "dynamo_frontend_worker_active_decode_blocks"),
], unit="short",
   desc="KV decode blocks currently held per worker, as the router sees them. "
        "Together with the prefill-tokens panel this is the input to KV-aware "
        "routing decisions.")
intl.ts("Component data plane (bytes/s)", 16, 8, 7, [
    ("in — {{dynamo_component}} {{worker_id}}",
     per_worker(f'rate(dynamo_component_request_bytes_total'
                f'{{dynamo_endpoint="generate"}}[{RI}])',
                by="dynamo_component, worker_id")),
    ("out — {{dynamo_component}} {{worker_id}}",
     per_worker(f'rate(dynamo_component_response_bytes_total'
                f'{{dynamo_endpoint="generate"}}[{RI}])',
                by="dynamo_component, worker_id")),
], unit="Bps",
   desc="Request/response payload bytes over the Dynamo request plane. This is NOT "
        "the KV-cache transfer — NIXL moves KV on its own path and exports its own "
        "metrics, on the Disaggregation dashboard.")

SHEETS.append(intl)

# ══════════════════════════════════════════════════════════════════════════════
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTDIR = os.path.join(REPO, "grafana", "dashboards")
# The per-panel "Open in new tab" links live in one place, add-newtab-links.py, which also
# serves the hand-written Phase 1 dashboards; loaded by path because of the dash in its name.
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("_newtab", os.path.join(REPO, "scripts", "add-newtab-links.py"))
_newtab = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_newtab)
FILENAME = {
    "dynamo-orchestration": "dynamo-overview.json",
    "dynamo-latency": "dynamo-latency.json",
    "dynamo-nixl": "dynamo-nixl.json",
    "dynamo-internals": "dynamo-internals.json",
}

for sheet in SHEETS:
    out = os.path.join(OUTDIR, FILENAME[sheet.uid])
    with open(out, "w") as f:
        json.dump(render(sheet), f, indent=2, ensure_ascii=False)
        f.write("\n")
    _newtab.process(out)    # every panel gets its "Open in new tab" link; see add-newtab-links.py
    kinds = {}
    for p in _newtab.walk(sheet.panels):
        kinds[p["type"]] = kinds.get(p["type"], 0) + 1
    kinds["row"] = sum(1 for p in sheet.panels if p["type"] == "row")
    shape = " ".join(f"{n}×{t}" for t, n in sorted(kinds.items()))
    print(f"{os.path.basename(out):24s} uid={sheet.uid:22s} "
          f"{sum(kinds.values()):3d} panels  {shape}")
