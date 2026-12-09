#!/usr/bin/env python3
"""Check that a single-node SGLang engine is monitored end to end. Python standard library only.

    python3 tests/sglang/verify.py --api http://localhost:8002 [--prom URL]

Talks only to the engine's OpenAI API and to the Phase 1 Prometheus (default http://localhost:9090).
Steps, each one PASS/FAIL line:

  api          /v1/models lists the model; a chat completion returns real text (not empty, not "!!!!")
  traffic      N requests (default 12), streamed and not, so every histogram has samples
  targets      the SGLang engines' scrape targets are up
  mode         sglang:engine_serving_mode tags the engine standalone
  dashboards   every query on SGLang Inference parses; the core panels return data

Exit 0 when every check passes, 1 otherwise. Template variables are filled with "match everything".
"""
import argparse
import json
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request

REPO = pathlib.Path(__file__).resolve().parents[2]
DASH = REPO / "grafana" / "dashboards"
# Localhost and cluster IPs must not go through an HTTP proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name:<11} {detail}")
    return ok


def http(url, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=timeout) as r:
        return r.read().decode()


def prom(base, expr):
    r = json.loads(http(f"{base}/api/v1/query?" + urllib.parse.urlencode({"query": expr})))
    if r.get("status") != "success":
        raise RuntimeError(r.get("error"))
    return r["data"]["result"]


def value(base, expr):
    res = prom(base, expr)
    return float(res[0]["value"][1]) if res else None


def chat(api, model, content, max_tokens, stream=False):
    body = {"model": model, "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens, "stream": stream}
    out = http(f"{api}/v1/chat/completions", body)
    if not stream:
        return json.loads(out)["choices"][0]["message"].get("content") or ""
    text = ""
    for line in out.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            for c in json.loads(line[6:]).get("choices", []):
                text += (c.get("delta") or {}).get("content") or ""
    return text


def dashboard_queries(path):
    def walk(ps):
        for p in ps:
            yield p
            yield from walk(p.get("panels", []))
    d = json.loads(path.read_text())
    for p in walk(d["panels"]):
        for t in p.get("targets", []):
            if t.get("expr"):
                yield p["title"], t["expr"]


def fill(expr):
    """Grafana variables -> values that match everything, so a query can run in Prometheus directly."""
    expr = expr.replace("$__rate_interval", "1m").replace("$__range", "15m").replace("$__interval", "15s")
    # Variables start with a letter or "_": "$1" in label_replace is a regex back-reference, not one.
    expr = re.sub(r"\$\{([A-Za-z_]\w*)(:\w+)?\}", ".*", expr)
    expr = re.sub(r'(=~?)"\$[A-Za-z_]\w*"', r'=~".*"', expr)   # label="$var"  -> label=~".*"
    return re.sub(r"\$[A-Za-z_]\w*", ".*", expr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", default="standalone", choices=["standalone"],
                    help="single node: always standalone (kept so older commands still work)")
    ap.add_argument("--api", required=True, help="OpenAI base URL of the engine, e.g. http://localhost:8002")
    ap.add_argument("--prom", default="http://localhost:9090")
    ap.add_argument("--model", default="Qwen/Qwen3-0.6B")
    ap.add_argument("--requests", type=int, default=12)
    ap.add_argument("--settle", type=float, default=12, help="seconds to wait for scrapes and rules")
    a = ap.parse_args()

    # api
    try:
        models = [m["id"] for m in json.loads(http(f"{a.api}/v1/models"))["data"]]
        text = chat(a.api, a.model, "Name three colours. /no_think", 48)
        real = len(text.strip()) > 5 and not set(text.strip()) <= set("! ")
        check("api", a.model in models and real, f"models={models} reply={text.strip()[:60]!r}")
    except Exception as e:  # noqa: BLE001
        check("api", False, repr(e))
        return finish()

    # traffic: streamed and unary, short and long prompts
    t0 = time.time()
    long_prompt = "Summarise this: " + "the history of container shipping and ports, " * 40
    errors = 0
    for i in range(a.requests):
        try:
            chat(a.api, a.model, long_prompt if i % 2 else f"Write a haiku about the number {i}.", 32,
                 stream=bool(i % 3))
        except Exception:  # noqa: BLE001
            errors += 1
    check("traffic", errors == 0, f"{a.requests} requests, {errors} failed, {time.time() - t0:.1f}s")
    time.sleep(a.settle)

    # targets: every SGLang engine Prometheus knows about
    engines = prom(a.prom, "max by (instance, job, engine_type) (sglang:num_running_reqs)")
    ups = {(r["metric"]["instance"], r["metric"]["job"]): value(
        a.prom, f'up{{instance="{r["metric"]["instance"]}",job="{r["metric"]["job"]}"}}') for r in engines}
    check("targets", bool(ups) and all(v == 1 for v in ups.values()),
          ", ".join(f"{i}/{j}" for i, j in ups) or "no sglang:* series in Prometheus")

    # mode
    modes = prom(a.prom, "sglang:engine_serving_mode")
    tagged = {(m["metric"]["instance"], m["metric"]["job"]): m["metric"]["serving_mode"] for m in modes}
    mine = {k: v for k, v in tagged.items() if v == a.mode}
    check("mode", bool(mine), f"tagged {a.mode}: {sorted(i for i, _ in mine)}; all: {sorted(set(tagged.values()))}")

    # dashboards
    files = [DASH / "sglang-inference.json"]
    core = {"Models → Port", "Requests Running", "KV Cache Usage %", "Tokens/sec (Generation)", "TTFT p95",
            "E2E Latency p95", "ITL p95"}
    for f in files:
        n = data = 0
        broken, missing = [], []
        for title, expr in dashboard_queries(f):
            n += 1
            try:
                if prom(a.prom, fill(expr)):
                    data += 1
                elif f.name == "sglang-inference.json" and title in core:
                    missing.append(title)
            except Exception as e:  # noqa: BLE001
                broken.append(f"{title}: {e}")
        check("dashboards", not broken and not missing,
              f"{f.name}: {n} queries, {data} with data" + (f"; BROKEN {broken[:3]}" if broken else "")
              + (f"; core panels empty: {missing}" if missing else ""))
    return finish()


def finish():
    ok = all(RESULTS)
    print("READY: monitored end to end" if ok else "NOT READY")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
