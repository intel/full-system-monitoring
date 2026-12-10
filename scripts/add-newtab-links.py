#!/usr/bin/env python3
"""Give every panel on every dashboard a link that opens it in a NEW TAB.

    python3 scripts/add-newtab-links.py            # all dashboards, in place
    python3 scripts/add-newtab-links.py --check    # verify only, exit 1 if work needed

scripts/gen-dynamo-dashboards.py calls process() on every Dynamo dashboard it writes,
so regenerating them keeps the links. Run this script for the hand-written Phase 1
dashboards, and `--check` in CI to catch a dashboard that lost them.

WHAT GRAFANA CAN AND CANNOT DO HERE
-----------------------------------
There is no Grafana setting that makes clicking a panel's BODY open a new tab, and
there should not be: on a timeseries the body is how you zoom and range-select, and
hijacking it would break the primary interaction. What a dashboard JSON can declare
is a panel LINK, which Grafana renders in the panel header and in the panel menu.
This script adds exactly one per panel:

    title       "Open in new tab"
    url         /d/<uid>?viewPanel=<id>&${__url_time_range}&${__all_variables}
    targetBlank true

`viewPanel=<id>` opens that single panel full-screen, which is the useful thing to
do with a second tab. The two interpolations matter:

  ${__url_time_range}  carries from/to, so the new tab shows the SAME window. Without
                       it the tab opens on the dashboard default and the number you
                       were looking at is gone.
  ${__all_variables}   carries every template variable, so $model, $prefill_card and
                       $decode_card survive. Without it a P/D panel reopens against
                       whichever card sorts first, which is precisely the
                       misattribution the energy panel was fixed for.

PANEL IDS
---------
The link needs a stable panel id and not every dashboard had one: originally
vllm-inference had 0 of 15 panels with an id and xpumd-single-node 8 of 16. Missing ids are assigned here, allocated above the
highest id already present on that dashboard so nothing that already had an id is
renumbered — an id change would invalidate any existing bookmark or annotation
pointing at it. Ids are assigned in document order, so the result is deterministic:
re-running produces no diff.

Idempotent: a panel that already carries a link titled "Open in new tab" is left
alone, and dashboard-level links already set to open in a new tab are untouched.
"""
import argparse
import glob
import json
import os
import sys

LINK_TITLE = "Open in new tab"
DASH_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "grafana", "dashboards")


def walk(panels):
    """Yield every non-row panel, including those nested inside collapsed rows."""
    for p in panels:
        if p.get("type") == "row":
            yield from walk(p.get("panels") or [])
        else:
            yield p


def process(path, check=False):
    with open(path) as fh:
        dash = json.load(fh)

    uid = dash.get("uid")
    if not uid:
        return ["%s: no uid, cannot build panel links" % os.path.basename(path)], False

    panels = list(walk(dash.get("panels") or []))
    changes = []

    # Allocate new ids strictly above the existing maximum.
    used = {p["id"] for p in panels if isinstance(p.get("id"), int)}
    nxt = (max(used) + 1) if used else 1
    for p in panels:
        if not isinstance(p.get("id"), int):
            p["id"] = nxt
            changes.append("assigned id %d to %r" % (nxt, (p.get("title") or "")[:40]))
            nxt += 1

    # One "open in new tab" link per panel.
    for p in panels:
        links = p.setdefault("links", [])
        if any((l.get("title") or "") == LINK_TITLE for l in links):
            continue
        links.append({
            "title": LINK_TITLE,
            "url": "/d/%s?viewPanel=%d&${__url_time_range}&${__all_variables}"
                   % (uid, p["id"]),
            "targetBlank": True,
        })
        changes.append("added panel link to %r" % (p.get("title") or "")[:40])

    # Dashboard-level nav links all open in a new tab too.
    for l in dash.get("links") or []:
        if not l.get("targetBlank"):
            l["targetBlank"] = True
            changes.append("targetBlank on nav link %r" % (l.get("title") or ""))

    if changes and not check:
        with open(path, "w") as fh:
            json.dump(dash, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    return changes, bool(changes)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="report what would change and exit 1, writing nothing")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(DASH_DIR, "*.json")))
    if not files:
        sys.exit("no dashboards found under %s" % DASH_DIR)

    dirty = False
    for path in files:
        changes, changed = process(path, check=args.check)
        dirty = dirty or changed
        name = os.path.basename(path)
        if changed:
            print("%s %-28s %d change(s)"
                  % ("WOULD UPDATE" if args.check else "updated     ", name,
                     len(changes)))
            for c in changes[:4]:
                print("                 - %s" % c)
            if len(changes) > 4:
                print("                 - ... and %d more" % (len(changes) - 4))
        else:
            print("ok           %-28s already complete" % name)

    if args.check and dirty:
        sys.exit("\nnew-tab links are missing or stale. Run:\n"
                 "  python3 scripts/add-newtab-links.py")


if __name__ == "__main__":
    main()
