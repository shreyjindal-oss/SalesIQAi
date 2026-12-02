#!/usr/bin/env python3
"""
One-off switch-over: copy the Cloudflare Worker's data into the Google Cloud version's
Datastore, so everyone keeps their assigned leads, stages and follow-ups, and the first
Google crawl isn't a silent baseline.

    GOOGLE_CLOUD_PROJECT=your-project [DATASTORE_DATABASE=sales-iq] \\
      python3 deploy/import_from_cloudflare.py --from https://uavl-bsa-tracker.mohit6683.workers.dev

Add --dry-run to see what would be copied without writing anything. Needs Application
Default Credentials (gcloud auth application-default login) with Datastore access.
Run it once, after deploy/setup_gcp.sh and before the first scheduled crawl, then stop
the Worker's cron (wrangler.toml: crons = []) so digests aren't sent twice.
"""
import argparse
import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DATASETS = ["cases", "floods", "tenders", "corp_infra", "prospects", "hq", "ukmoves", "fires", "changelog",
            "sponsors", "regen", "nsip", "weather", "events", "acctnews", "chmoves"]


def http_json(base, path):
    req = urllib.request.Request(base.rstrip("/") + path, headers={"Accept": "application/json",
                                                                    "User-Agent": "SalesIQ-import/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def build(base, fetch=http_json):
    """Return {datastore document name: document} ready to write."""
    import allocations   # for the lead lookup spec and the change signature
    docs = {}
    for name in DATASETS:
        doc = fetch(base, "/api/%s.json" % name)
        if not doc:
            continue
        if isinstance(doc, dict):
            # nothing counts as "new" on arrival: the next crawl compares against this
            doc = {**doc, **({"new": []} if "new" in doc else {}),
                   **({"new_in_this_run": []} if "new_in_this_run" in doc else {})}
        docs[name] = doc
    tracking = (fetch(base, "/api/pipeline.json") or {}).get("tracking") or {}

    def find(board, lead_id):
        spec = allocations._BOARDS.get(board)
        if not spec or spec[0] not in docs:
            return None
        dataset, list_key, id_field = spec
        lists = [list_key] + (["news"] if board in ("hq", "uk") else [])
        for lk in lists:
            for lead in docs[dataset].get(lk) or []:
                if str(lead.get(id_field)) == str(lead_id):
                    return lead
        return None

    allocs = {}
    for key, r in tracking.items():
        if r.get("board") not in allocations._BOARDS:
            continue
        rec = {"board": r["board"], "lead_id": str(r.get("lead_id", "")), "title": r.get("title", ""),
               "name": r.get("name", ""), "email": r.get("email", ""), "stage": r.get("stage") or "New",
               "stage_by": r.get("stage_by", ""), "stage_at": r.get("stage_at", ""),
               "allocated_at": r.get("allocated_at", ""), "followups": r.get("followups") or [],
               "updated": r.get("updated", ""), "auto": bool(r.get("auto")), "last_notified": ""}
        # the lead as it is now, so the first Google crawl doesn't email "this lead changed" to everyone
        rec["signature"] = allocations._signature(find(rec["board"], rec["lead_id"]))
        allocs[key] = rec
    docs["allocations"] = allocs
    docs["autoassign_seen"] = {"keys": list(allocs)}   # don't auto-assign again what was handled on Cloudflare
    people = (fetch(base, "/api/salespersons.json") or {}).get("people") or []
    if people:
        docs["salespersons"] = {"people": people}
    return docs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="base", required=True, help="the Worker's URL")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    docs = build(a.base)
    for name, doc in docs.items():
        size = len(json.dumps(doc))
        n = len(doc) if isinstance(doc, list) else next((len(v) for v in doc.values() if isinstance(v, list)), len(doc))
        print("  %-16s %6d KB  %d records" % (name, size // 1024, n))
    assigned = sum(1 for r in docs["allocations"].values() if r.get("email"))
    print("%d pipeline records (%d assigned)." % (len(docs["allocations"]), assigned))
    if a.dry_run:
        print("Dry run: nothing written.")
        return docs
    import store
    with store.context():
        for name, doc in docs.items():
            store.put_json(name, doc)
    print("Written to Datastore (project %s%s)." % (os.environ.get("GOOGLE_CLOUD_PROJECT", "from ADC"),
                                                   ", database " + os.environ["DATASTORE_DATABASE"] if os.environ.get("DATASTORE_DATABASE") else ""))
    return docs


if __name__ == "__main__":
    main()
