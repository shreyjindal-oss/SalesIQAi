#!/usr/bin/env python3
"""
Post-deploy checks for Sales IQ on Cloud Run. Standard library only.

    python3 deploy/smoke_test.py --url https://sales-intelligence-iq-123.europe-west2.run.app --token "$CRAWL_TOKEN"

By default it only reads: nothing is crawled and no email is sent.

    --email you@thesqua.re     send one SendGrid test email (checks the key and sender)
    --run-job signals          run one crawl job now and check its result (real run: it can
                               assign leads and send emails if there is something new)
    --scheduler PROJECT        check the Cloud Scheduler jobs exist, are enabled, call the
                               right job with an OIDC token, and that their last run worked
                               (needs gcloud; add --region if not europe-west2)
    --expect-data              fail (not just warn) when a dataset is empty or stale
    --max-age-hours 26         how old the crawl data may be before it counts as stale

Exits 0 when nothing failed. Warnings don't fail the run (e.g. no data before the
first crawl).
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

# dataset -> the list each document must carry once it has been crawled
DATASETS = {
    "cases": "cases", "floods": "leads", "tenders": "leads", "corp_infra": "leads", "prospects": "leads",
    "hq": "projects", "ukmoves": "projects", "fires": "items", "sponsors": "items", "regen": "items",
    "nsip": "items", "weather": "items", "events": "items", "acctnews": "items",
}
# written by each crawl job (for freshness)
JOB_DATASETS = {"tenders": ["tenders", "prospects"], "signals": ["regen", "weather", "nsip"], "main": ["cases", "floods", "fires"]}


class Report:
    def __init__(self, quiet=False):
        self.rows, self.quiet = [], quiet

    def add(self, status, name, detail=""):
        detail = " ".join(str(detail).split())   # one line, even for HTML error pages
        self.rows.append((status, name, detail))
        if not self.quiet:
            print("  %-4s %s%s" % (status, name, (" — " + detail) if detail else ""), flush=True)

    def ok(self, name, detail=""):
        self.add("PASS", name, detail)

    def warn(self, name, detail=""):
        self.add("WARN", name, detail)

    def fail(self, name, detail=""):
        self.add("FAIL", name, detail)

    @property
    def failed(self):
        return [r for r in self.rows if r[0] == "FAIL"]


def http(method, url, headers=None, timeout=60):
    """(status, body text, headers) — never raises for HTTP errors."""
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), dict(e.headers or {})
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, str(e), {}


def age_hours(ts):
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600


def check_service(rep, url, token, expect_data=False, max_age=26.0):
    url = url.rstrip("/")
    st, body, _ = http("GET", url + "/healthz", timeout=30)
    (rep.ok if st == 200 and body.strip() == "ok" else rep.fail)("service is up (/healthz)", "HTTP %s" % st)

    st, body, _ = http("GET", url + "/")
    if st == 200 and "Sales IQ" in body:
        size = len(body.encode())
        (rep.ok if size < 300_000 else rep.fail)("dashboard page loads", "%d KB (data loads separately from /api)" % (size // 1024))
    else:
        rep.fail("dashboard page loads", "HTTP %s" % st)

    soft = rep.fail if expect_data else rep.warn
    for name, list_key in DATASETS.items():
        st, body, _ = http("GET", "%s/api/%s.json" % (url, name))
        if st != 200:
            rep.fail("/api/%s.json" % name, "HTTP %s" % st)
            continue
        try:
            doc = json.loads(body)
        except ValueError:
            rep.fail("/api/%s.json" % name, "not JSON")
            continue
        if not doc:
            soft("/api/%s.json" % name, "empty (not crawled yet)")
            continue
        if not isinstance(doc.get(list_key), list):
            rep.fail("/api/%s.json" % name, "missing '%s' list" % list_key)
            continue
        age = age_hours(doc.get("generated_at"))
        detail = "%d items" % len(doc[list_key]) + ("" if age is None else ", crawled %.1f h ago" % age)
        err = doc.get("error") or doc.get("news_error")
        if age is not None and age > max_age:
            soft("/api/%s.json" % name, detail + " — stale: has the scheduler run?")
        elif err:
            rep.warn("/api/%s.json" % name, detail + " — source reported: %s" % str(err)[:120])
        else:
            rep.ok("/api/%s.json" % name, detail)

    st, body, _ = http("GET", url + "/api/salespersons.json")
    try:
        people = json.loads(body).get("people") or []
    except (ValueError, AttributeError):
        people = []
    if st == 200 and people:
        rep.ok("salesperson list (enquiry app reachable)", "%d people" % len(people))
    else:
        rep.warn("salesperson list (enquiry app reachable)", "HTTP %s, %d people: auto-assign and the owner picker need it" % (st, len(people)))

    st, body, _ = http("GET", url + "/api/pipeline.json")
    (rep.ok if st == 200 and '"stages"' in body else rep.fail)("pipeline API", "HTTP %s" % st)

    # task endpoints must refuse callers without a valid token
    st, _, _ = http("POST", url + "/tasks/crawl?job=main", timeout=30)
    (rep.ok if st == 403 else rep.fail)("crawl refuses calls without a token", "HTTP %s" % st)
    st, _, _ = http("POST", url + "/tasks/crawl?job=main", {"X-Crawl-Token": "wrong-token"}, timeout=30)
    (rep.ok if st == 403 else rep.fail)("crawl refuses a wrong token", "HTTP %s" % st)
    st, _, _ = http("POST", url + "/tasks/crawl?job=main", {"X-CloudScheduler": "true"}, timeout=30)
    (rep.ok if st == 403 else rep.fail)("crawl refuses a faked Cloud Scheduler header", "HTTP %s" % st)
    st, _, _ = http("POST", url + "/tasks/crawl?job=main", {"Authorization": "Bearer not-a-real-token"}, timeout=30)
    (rep.ok if st == 403 else rep.fail)("crawl refuses an invalid OIDC token", "HTTP %s" % st)
    if token:
        # a bad job name is rejected after the token check, so this proves the token without crawling
        st, body, _ = http("POST", url + "/tasks/crawl?job=nope", {"X-Crawl-Token": token}, timeout=30)
        (rep.ok if st == 400 else rep.fail)("crawl accepts the CRAWL_TOKEN", "HTTP %s %s" % (st, body[:80]))
        st, body, _ = http("POST", url + "/tasks/auto-assign?dry=1", {"X-Crawl-Token": token}, timeout=120)
        try:
            aa = json.loads(body)
        except ValueError:
            aa = {}
        if st == 200 and ("assigned" in aa or aa.get("off")):
            rep.ok("auto-assign dry run", "would assign %s lead(s)%s" % (aa.get("assigned", 0), " (switched off)" if aa.get("off") else ""))
        else:
            rep.fail("auto-assign dry run", "HTTP %s %s" % (st, body[:120]))
    else:
        rep.warn("token checks skipped", "pass --token")


def check_email(rep, url, token, to):
    st, body, _ = http("POST", "%s/tasks/test-email?to=%s" % (url.rstrip("/"), urllib.parse.quote(to)), {"X-Crawl-Token": token})
    try:
        res = json.loads(body).get("result", "")
    except (ValueError, AttributeError):
        res = body[:120]
    (rep.ok if st == 200 and res == "sent" else rep.fail)("SendGrid test email to %s" % to, res or "HTTP %s" % st)


def check_job(rep, url, token, job):
    t0 = time.time()
    st, body, _ = http("POST", "%s/tasks/crawl?job=%s" % (url.rstrip("/"), job), {"X-Crawl-Token": token}, timeout=1800)
    secs = time.time() - t0
    try:
        res = json.loads(body)
    except ValueError:
        res = {}
    if st != 200 or res.get("job") != job or res.get("error"):
        rep.fail("crawl job '%s'" % job, "HTTP %s after %.0fs: %s" % (st, secs, (res.get("error") or body)[:200]))
        return
    keys = [k for k in res if k.endswith(("_count", "_new"))][:8]
    rep.ok("crawl job '%s'" % job, "%.0fs; " % secs + ", ".join("%s=%s" % (k, res[k]) for k in keys))
    for k, v in res.items():
        if k.endswith("_error") and v:
            rep.warn("crawl job '%s': %s" % (job, k), str(v)[:160])
    if (res.get("autoassign") or {}).get("error"):
        rep.warn("crawl job '%s': auto-assign" % job, res["autoassign"]["error"])


def check_scheduler(rep, project, region, url, gcloud="gcloud"):
    spec = json.load(open(os.path.join(HERE, "schedule.json")))
    try:
        out = subprocess.run([gcloud, "scheduler", "jobs", "list", "--project", project, "--location", region, "--format=json"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        rep.fail("Cloud Scheduler jobs", "gcloud not available: %s" % e)
        return
    if out.returncode != 0:
        rep.fail("Cloud Scheduler jobs", out.stderr.strip()[:200])
        return
    jobs = {j["name"].rsplit("/", 1)[-1]: j for j in json.loads(out.stdout or "[]")}
    for want in spec["jobs"]:
        j = jobs.get(want["name"])
        label = "scheduler job %s" % want["name"]
        if not j:
            rep.fail(label, "missing")
            continue
        target = j.get("httpTarget") or {}
        problems = []
        if j.get("state") != "ENABLED":
            problems.append("state %s" % j.get("state"))
        if j.get("schedule") != want["schedule"] or j.get("timeZone") != spec["time_zone"]:
            problems.append("schedule %s %s" % (j.get("schedule"), j.get("timeZone")))
        if "job=%s" % want["job"] not in target.get("uri", "") or (url and not target.get("uri", "").startswith(url.rstrip("/"))):
            problems.append("calls %s" % target.get("uri"))
        if not (target.get("oidcToken") or {}).get("serviceAccountEmail"):
            problems.append("no OIDC token")
        if problems:
            rep.fail(label, "; ".join(problems))
            continue
        last, code = j.get("lastAttemptTime"), (j.get("status") or {}).get("code", 0)
        if not last:
            rep.ok(label, "%s %s, not run yet (next %s)" % (want["schedule"], spec["time_zone"], j.get("scheduleTime", "?")))
        elif code:
            rep.fail(label, "last run %s failed: %s" % (last, (j.get("status") or {}).get("message", code)))
        else:
            rep.ok(label, "last run %s succeeded, next %s" % (last, j.get("scheduleTime", "?")))


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--token", default=os.environ.get("CRAWL_TOKEN", ""))
    ap.add_argument("--email")
    ap.add_argument("--run-job", choices=["tenders", "signals", "main"])
    ap.add_argument("--scheduler", metavar="PROJECT")
    ap.add_argument("--region", default="europe-west2")
    ap.add_argument("--expect-data", action="store_true")
    ap.add_argument("--max-age-hours", type=float, default=26.0)
    ap.add_argument("--quiet", action="store_true", help="print only the summary")
    a = ap.parse_args(argv)
    rep = Report(a.quiet)
    if not a.quiet:
        print("Sales IQ smoke test: %s" % a.url)
    check_service(rep, a.url, a.token, a.expect_data, a.max_age_hours)
    if a.email:
        check_email(rep, a.url, a.token, a.email)
    if a.run_job:
        check_job(rep, a.url, a.token, a.run_job)
    if a.scheduler:
        check_scheduler(rep, a.scheduler, a.region, a.url)
    n_warn = sum(1 for r in rep.rows if r[0] == "WARN")
    if not a.quiet:
        print("\n%d passed, %d warnings, %d failed" % (sum(1 for r in rep.rows if r[0] == "PASS"), n_warn, len(rep.failed)))
    return rep


if __name__ == "__main__":
    sys.exit(1 if run().failed else 0)
