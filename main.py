"""
Sales Intelligence IQ — Cloud Run web service.

Routes:
  GET  /                     dashboard (static HTML; loads data from the JSON API)
  GET  /api/<name>.json      raw dataset JSON (cases, floods, tenders, ...)
  POST /tasks/crawl          run the daily crawl (Cloud Scheduler target; secured)
  POST /tasks/auto-assign    assign account leads to their owners (?backfill=1, ?dry=1; secured)
  POST /tasks/test-email     send one SendGrid test email (?to=; secured)
  GET  /healthz              liveness probe

Auth for /tasks/*: Cloud Scheduler sends a Google-signed OIDC token for the scheduler
service account (verified here: SCHEDULER_SA_EMAIL + OIDC_AUDIENCE). For manual runs
send the shared secret as header `X-Crawl-Token` (or `?token=`).
"""
import hmac
import json
import os

from flask import Flask, Response, abort, jsonify, request

import store
import crawler
import allocations
from config import CONFIG

app = Flask(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
_TEMPLATE_PATH = os.path.join(_HERE, "templates", "dashboard.html")

with open(_TEMPLATE_PATH, encoding="utf-8") as _f:
    _TEMPLATE = _f.read()


def _authed():
    tok = request.headers.get("X-Crawl-Token") or request.args.get("token") or ""
    return bool(CONFIG["CRAWL_TOKEN"]) and hmac.compare_digest(tok, CONFIG["CRAWL_TOKEN"])


def _verify_google_oidc(token, audience):
    """Return the claims of a Google-signed ID token, or raise. (Separate so tests can stub it.)"""
    from google.auth.transport import requests as ga_requests
    from google.oauth2 import id_token
    return id_token.verify_oauth2_token(token, ga_requests.Request(), audience=audience)


def _scheduler_authed():
    """Cloud Scheduler sends `Authorization: Bearer <OIDC token>` signed by Google for the
    scheduler service account. A bare X-CloudScheduler header proves nothing (anyone can
    send it), so the token itself is verified."""
    sa, aud = CONFIG["SCHEDULER_SA_EMAIL"], CONFIG["OIDC_AUDIENCE"]
    auth = request.headers.get("Authorization", "")
    if not (sa and aud and auth.startswith("Bearer ")):
        return False
    try:
        claims = _verify_google_oidc(auth[7:].strip(), aud)
    except Exception:  # noqa: BLE001  (expired, wrong audience, bad signature…)
        return False
    return claims.get("email") == sa and bool(claims.get("email_verified"))


def _task_authed():
    return _authed() or _scheduler_authed()


@app.get("/healthz")
def healthz():
    return "ok", 200


@app.get("/")
def dashboard():
    # The dashboard is a static page that loads its data from /api/*.json after it
    # renders (inlining every dataset made the page multi-megabyte and froze browsers).
    return Response(_TEMPLATE, mimetype="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/api/<name>.json")
def api(name):
    allowed = {"cases", "floods", "tenders", "corp_infra", "prospects", "hq", "ukmoves",
               "fires", "roster", "changelog", "sponsors", "regen", "nsip", "weather", "events",
               "acctnews", "chmoves"}
    if name not in allowed:
        abort(404)
    with store.context():
        doc = store.get_json(name)
    return Response(json.dumps(doc if doc is not None else {}, ensure_ascii=False),
                    mimetype="application/json")


@app.get("/api/salespersons.json")
def api_salespersons():
    refresh = request.args.get("refresh") == "1"
    with store.context():
        people = allocations.get_salespersons(refresh=refresh)
    return jsonify({"people": people})


@app.get("/api/allocations.json")
def api_allocations():
    with store.context():
        return jsonify(allocations.public_map())


@app.get("/api/pipeline.json")
def api_pipeline():
    with store.context():
        return jsonify({"tracking": allocations.public_tracking(), "stages": allocations.STAGES})


@app.post("/api/allocate")
def api_allocate():
    b = request.get_json(silent=True) or request.form
    board, lead_id = b.get("board"), b.get("lead_id")
    name, email = b.get("name"), b.get("email")
    title, by = b.get("title", ""), b.get("by", "")
    if not (board and lead_id and email):
        return jsonify({"error": "board, lead_id and email are required"}), 400
    try:
        with store.context():
            rec = allocations.allocate(board, lead_id, title, name, email, by)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "record": rec})


@app.post("/api/unallocate")
def api_unallocate():
    b = request.get_json(silent=True) or request.form
    board, lead_id = b.get("board"), b.get("lead_id")
    if not (board and lead_id):
        return jsonify({"error": "board and lead_id are required"}), 400
    with store.context():
        allocations.unallocate(board, lead_id)
    return jsonify({"ok": True})


@app.post("/api/stage")
def api_stage():
    b = request.get_json(silent=True) or request.form
    board, lead_id, stage = b.get("board"), b.get("lead_id"), b.get("stage")
    title, by = b.get("title", ""), b.get("by", "")
    if not (board and lead_id and stage):
        return jsonify({"error": "board, lead_id and stage are required"}), 400
    try:
        with store.context():
            rec = allocations.set_stage(board, lead_id, title, stage, by)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "record": rec})


@app.post("/api/followup")
def api_followup():
    b = request.get_json(silent=True) or request.form
    board, lead_id, text = b.get("board"), b.get("lead_id"), b.get("text")
    title, by, due = b.get("title", ""), b.get("by", ""), b.get("due", "")
    if not (board and lead_id and (text or "").strip()):
        return jsonify({"error": "board, lead_id and text are required"}), 400
    try:
        with store.context():
            item = allocations.add_followup(board, lead_id, title, text, by, due)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "item": item})


@app.post("/api/followup/toggle")
def api_followup_toggle():
    b = request.get_json(silent=True) or request.form
    board, lead_id, item_id = b.get("board"), b.get("lead_id"), b.get("item_id")
    done, by = bool(b.get("done")), b.get("by", "")
    if not (board and lead_id and item_id):
        return jsonify({"error": "board, lead_id and item_id are required"}), 400
    try:
        with store.context():
            item = allocations.toggle_followup(board, lead_id, item_id, done, by)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "item": item})


@app.post("/api/fire/add")
def api_fire_add():
    b = request.get_json(silent=True) or request.form
    title, location = b.get("title", ""), b.get("location", "")
    if not ((title or "").strip() or (location or "").strip()):
        return jsonify({"error": "a building/location or title is required"}), 400
    with store.context():
        item = crawler.add_manual_fire(title, location, b.get("households", ""),
                                       b.get("note", ""), b.get("source_url", ""), b.get("by", ""),
                                       b.get("cause", "other"))
    return jsonify({"ok": True, "item": item})


@app.post("/api/fire/remove")
def api_fire_remove():
    b = request.get_json(silent=True) or request.form
    fid = b.get("id")
    if not fid:
        return jsonify({"error": "id is required"}), 400
    with store.context():
        ok = crawler.remove_manual_fire(fid)
    return (jsonify({"ok": True}) if ok
            else (jsonify({"error": "no such reported incident"}), 404))


@app.route("/tasks/auto-assign", methods=["POST", "GET"])
def run_auto_assign():
    """?backfill=1 also assigns existing account leads; ?dry=1 previews without saving or emailing."""
    if not _task_authed():
        abort(403)
    with store.context():
        result = allocations.auto_assign(crawler._now_ts(), backfill=request.args.get("backfill") == "1",
                                         dry=request.args.get("dry") == "1")
    return jsonify(result)


@app.route("/tasks/test-email", methods=["POST", "GET"])
def run_test_email():
    """Send one test email through SendGrid (?to=someone@thesqua.re, default EMAIL_TO)."""
    if not _task_authed():
        abort(403)
    import emailer
    to = (request.args.get("to") or CONFIG["EMAIL_TO"].split(",")[0]).strip()
    if not to:
        return jsonify({"error": "pass ?to= or set EMAIL_TO"}), 400
    return jsonify({"to": to, "from": CONFIG["EMAIL_FROM"], "result": emailer.send_test(to)})


@app.route("/tasks/crawl", methods=["POST", "GET"])
def run_crawl():
    # Cloud Scheduler (verified OIDC token) or the shared token for manual runs.
    if not _task_authed():
        abort(403)
    full = request.args.get("full") == "1"
    job = request.args.get("job") or "all"
    if job not in crawler.JOBS:
        return jsonify({"error": "job must be one of " + ", ".join(crawler.JOBS)}), 400
    with store.context():
        try:
            result = crawler.crawl(full=full, job=job)
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": str(e)}), 500
    return jsonify(result)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
