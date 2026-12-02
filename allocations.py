"""
Lead workflow — assign a lead to a salesperson, move it through pipeline stages,
log time-stamped comments (a chatter feed), and email the assignee when the lead's
underlying data changes on a later crawl.

- Active salespersons (name -> email) come from the admin enquiry app API and are
  cached in Datastore ("salespersons").
- One tracking record per interacted lead lives in Datastore ("allocations"), keyed
  by "<board>::<lead_id>": assignee, pipeline stage, a comments list, and a content
  signature of the lead at assignment / last-notify time.
- After every crawl, notify_updates() re-signatures each assigned lead and emails
  the assignee if it changed.
"""
import hashlib
import json
import re
from datetime import datetime, timezone

import requests

import store

SALESPERSONS_API = ("https://admin-enquiry-app-219724630519.us-central1.run.app"
                    "/admin/api_get_active_salespersons")

# Pipeline stages, in order. "New" = surfaced but not worked (unassigned/untouched).
STAGES = ["New", "Assigned", "Qualified", "Contacted", "Proposal",
          "Negotiation", "Won", "Lost", "On hold", "Disqualified"]

# board -> (dataset name, list key inside the doc, id field on each lead)
_BOARDS = {
    "decant": ("cases", "cases", "slug"),
    "floods": ("floods", "leads", "id"),
    "fires": ("fires", "items", "id"),
    "tenders": ("tenders", "leads", "id"),
    "infra": ("corp_infra", "leads", "id"),
    "prospects": ("prospects", "leads", "id"),
    "hq": ("hq", "projects", "id"),
    "uk": ("ukmoves", "projects", "id"),
    "sponsors": ("sponsors", "items", "id"),
    "regen": ("regen", "items", "id"),
    "nsip": ("nsip", "items", "id"),
    "weather": ("weather", "items", "id"),
    "events": ("events", "items", "id"),
    "acctnews": ("acctnews", "items", "id"),
    "chmoves": ("chmoves", "items", "id"),
    # "Your accounts": one lead per account (id = account key), listing its activity;
    # no single dataset row behind it, so no "lead changed" emails (auto-assign tells the owner)
    "accounts": (None, None, None),
}
_VOLATILE = {"is_new", "last_changed", "first_seen", "changed_fields", "generated_at"}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id():
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")


def _migrate(rec):
    """Old records stored free-text 'comments'; promote them to follow-up items."""
    if rec.get("followups") is None:
        rec["followups"] = [
            {"id": _new_id(), "ts": c.get("ts", ""), "by": c.get("by", ""),
             "text": c.get("text", ""), "due": "", "done": False, "done_ts": ""}
            for c in (rec.get("comments") or [])
        ]
        rec.pop("comments", None)
    return rec


# ---- salespersons ----------------------------------------------------------
def fetch_salespersons():
    r = requests.get(SALESPERSONS_API, timeout=30, headers={"Accept": "application/json"})
    r.raise_for_status()
    data = (r.json() or {}).get("data") or {}
    people = sorted(({"name": k, "email": v} for k, v in data.items() if v),
                    key=lambda p: p["name"].lower())
    store.put_json("salespersons", {"people": people, "updated": _now()})
    return people


def get_salespersons(refresh=False):
    doc = store.get_json("salespersons")
    if refresh or not doc or not doc.get("people"):
        try:
            return fetch_salespersons()
        except Exception:
            return (doc or {}).get("people", [])
    return doc["people"]


# ---- allocations -----------------------------------------------------------
def get_allocations():
    return store.get_json("allocations", {}) or {}


def _find_lead(board, lead_id):
    spec = _BOARDS.get(board)
    if not spec:
        return None
    dataset, list_key, id_field = spec
    if not dataset:
        return None
    doc = store.get_json(dataset) or {}
    # London / UK boards also carry assignable news items next to the projects
    lists = [list_key] + (["news"] if board in ("hq", "uk") else [])
    for lk in lists:
        for lead in doc.get(lk, []):
            if str(lead.get(id_field)) == str(lead_id):
                return lead
    return None


def _signature(lead):
    if not lead:
        return ""
    slim = {k: v for k, v in lead.items() if k not in _VOLATILE}
    # collapse the decant sub-object to just its status (the meaningful change)
    if isinstance(slim.get("decant"), dict):
        slim["decant"] = slim["decant"].get("status")
    return hashlib.sha256(json.dumps(slim, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _get_or_create(allocs, board, lead_id, title):
    if board not in _BOARDS:
        raise ValueError("unknown board: %s" % board)
    key = board + "::" + str(lead_id)
    rec = allocs.get(key)
    if not rec:
        rec = {"board": board, "lead_id": str(lead_id), "title": title or "",
               "name": "", "email": "", "stage": "New", "stage_by": "", "stage_at": "",
               "allocated_at": "", "followups": [], "signature": "", "last_notified": "",
               "updated": _now()}
        allocs[key] = rec
    _migrate(rec)
    if title and not rec.get("title"):
        rec["title"] = title
    return rec


def allocate(board, lead_id, title, name, email, by=""):
    allocs = get_allocations()
    rec = _get_or_create(allocs, board, lead_id, title)
    rec.update(name=name or "", email=email or "", allocated_at=_now(), updated=_now(), auto=False)
    rec["signature"] = _signature(_find_lead(board, lead_id))
    rec["last_notified"] = ""
    if rec.get("stage") in (None, "", "New"):
        rec["stage"] = "Assigned"
        rec["stage_by"] = by or name or ""
        rec["stage_at"] = _now()
    store.put_json("allocations", allocs)
    if email:  # notify the assignee immediately (best-effort)
        try:
            import emailer
            emailer.send_assignment(email, name, board, rec.get("title") or title, by)
        except Exception:
            pass
    return rec


# ---- auto-assign account leads to the account owner ---------------------------
# A new lead about one of your Salesforce accounts (a contract win, account news, a
# visa-sponsor licence, a tender from a council that's an account, an estate whose
# landlord is an account) goes to that account's owner, and each owner gets one email
# per crawl. Leads someone already assigned are left alone, and each lead is
# auto-assigned at most once, so unassigning one sticks.
def _amount(v):
    return "£{:,.0f}".format(v) if isinstance(v, (int, float)) and v else ""


OWNER_BOARDS = [
    # board, dataset, list key, owner fn, partial-match fn, title fn, detail fn
    ("prospects", "prospects", "leads", lambda l: l.get("owner"), lambda l: l.get("match_type") == "partial",
     lambda l: "%s won %s" % (l.get("account"), l.get("contract_title") or "a public contract"),
     lambda l: ", ".join(x for x in ("buyer " + l["buyer"] if l.get("buyer") else "", _amount(l.get("value_amount"))) if x)),
    ("tenders", "tenders", "leads", lambda l: l.get("buyer_owner"), lambda l: l.get("buyer_match_type") == "partial",
     lambda l: l.get("title") or "",
     lambda l: ", ".join(x for x in (l.get("buyer"), l.get("stage"), "closes " + str(l["deadline"])[:10] if l.get("deadline") else "") if x)),
    ("acctnews", "acctnews", "items", lambda l: l.get("owner"), lambda l: False,
     lambda l: l.get("title") or "", lambda l: ", ".join(x for x in (l.get("account"), l.get("publisher")) if x)),
    ("sponsors", "sponsors", "items", lambda l: l.get("owner"), lambda l: l.get("match_type") == "partial",
     lambda l: "%s is now a licensed visa sponsor" % l.get("org"),
     lambda l: ", ".join(x for x in (l.get("town"), ", ".join(l.get("routes") or [])) if x)),
    ("regen", "regen", "items", lambda l: l.get("buyer_owner"), lambda l: l.get("buyer_match_type") == "partial",
     lambda l: "%s estate regeneration" % l.get("estate"),
     lambda l: ", ".join(x for x in (l.get("landlord"), "residents voted yes " + l["ballot_closed"] if l.get("ballot_closed") else "") if x)),
    ("chmoves", "chmoves", "items", lambda l: l.get("owner"), lambda l: False,
     lambda l: "%s moved its registered office" % l.get("account"), lambda l: l.get("new_address") or ""),
]
AUTO_SEEN_MAX = 8000
AUTO_KEEP_DAYS = 60


def _norm_person(s):
    return " ".join(re.sub(r"[^a-z\s'-]", " ", str(s or "").lower()).split())


def person_for(owner, people):
    """Salesforce owner name -> salesperson: exact name, else a unique first + last name match."""
    n = _norm_person(owner)
    if not n:
        return None
    exact = [p for p in people if _norm_person(p.get("name")) == n]
    if len(exact) == 1:
        return exact[0]
    parts = n.split()
    if len(parts) < 2:
        return None
    fl = [p for p in people if len(_norm_person(p.get("name")).split()) > 1
          and _norm_person(p.get("name")).split()[0] == parts[0] and _norm_person(p.get("name")).split()[-1] == parts[-1]]
    return fl[0] if len(fl) == 1 else None


def _worked(rec):
    rec = rec or {}
    return not (rec.get("auto") and rec.get("stage") in (None, "", "New", "Assigned") and not rec.get("followups"))


ACCOUNT_ACTION_BOARDS = {"prospects", "acctnews", "chmoves", "sponsors"}


def account_key(account):
    import crawler
    return crawler.title_key(account)


def fold_account_records(allocs, docs):
    """Earlier versions assigned each account action on its own; fold those records into the
    account lead so nobody loses an assignment, stage or follow-up."""
    account_of = {}
    for board, dataset, list_key, *_ in OWNER_BOARDS:
        if board in ACCOUNT_ACTION_BOARDS:
            for l in (docs.get(board) or {}).get(list_key) or []:
                if l.get("account"):
                    account_of["%s::%s" % (board, l.get("id"))] = l["account"]
    folded = 0
    for k in list(allocs):
        if k.split("::")[0] not in ACCOUNT_ACTION_BOARDS or k not in account_of:
            continue
        r, acct = allocs[k], account_of[k]
        ak = "accounts::" + account_key(acct)
        a = allocs.get(ak)
        if not a:
            allocs[ak] = {**r, "board": "accounts", "lead_id": account_key(acct), "title": acct,
                          "followups": list(r.get("followups") or []), "signature": ""}
        else:
            if not a.get("email") and r.get("email"):
                a.update(name=r.get("name"), email=r.get("email"), allocated_at=r.get("allocated_at"), auto=r.get("auto"))
            if (STAGES.index(r["stage"]) if r.get("stage") in STAGES else 0) > (STAGES.index(a["stage"]) if a.get("stage") in STAGES else 0) \
                    and r.get("stage") not in ("Lost", "On hold", "Disqualified"):
                a.update(stage=r.get("stage"), stage_by=r.get("stage_by"), stage_at=r.get("stage_at"))
            a["followups"] = list(a.get("followups") or []) + list(r.get("followups") or [])
        del allocs[k]
        folded += 1
    return folded


def auto_assign(run_ts, backfill=False, dry=False):
    from config import CONFIG
    if str(CONFIG.get("AUTO_ASSIGN", "on")).lower() == "off":
        return {"off": True, "assigned": 0}
    people = get_salespersons()
    if not people:
        return {"error": "salesperson list unavailable, nothing assigned", "assigned": 0}
    allocs = get_allocations()
    seen_list = list((store.get_json("autoassign_seen") or {}).get("keys") or [])
    seen = set(seen_list)
    docs = {board: store.get_json(dataset) or {} for board, dataset, *_ in OWNER_BOARDS}
    folded = fold_account_records(allocs, docs)   # on the loaded copy; saved only when not a dry run
    by_person, unmatched, assigned_now = {}, {}, {}
    assigned = already = updates = 0

    def tell(p, item):
        by_person.setdefault(p["email"], {"person": p, "leads": []})["leads"].append(item)

    def mark(key):
        if not dry:
            seen.add(key)
            seen_list.append(key)

    for board, dataset, list_key, owner_f, partial_f, title_f, detail_f in OWNER_BOARDS:
        doc = docs[board]
        new_ids = set(doc.get("new") or [])
        for lead in doc.get(list_key) or []:
            owner, lid = owner_f(lead), lead.get("id")
            if not owner or lid is None or (not backfill and lid not in new_ids):
                continue
            key = "%s::%s" % (board, lid)                  # the action (handled once)
            if key in seen:
                continue
            acct = lead.get("account") if board in ACCOUNT_ACTION_BOARDS else ""
            t_board, t_id, t_title = ("accounts", account_key(acct), acct) if acct else (board, lid, title_f(lead))
            tk = "%s::%s" % (t_board, t_id)                # the lead it belongs to
            item = {"board": board, "id": lid, "title": title_f(lead), "detail": detail_f(lead),
                    "partial": bool(partial_f(lead)), "account": acct or "", "lead": tk}
            if tk in assigned_now:                          # same account, same run
                tell(assigned_now[tk], item)
                mark(key)
                continue
            cur = allocs.get(tk) or {}
            if cur.get("email"):
                # already owned: an account's owner hears about new activity; nothing is reassigned
                if acct and not backfill:
                    tell({"name": cur.get("name"), "email": cur["email"]}, {**item, "update": True})
                    updates += 1
                else:
                    already += 1
                mark(key)
                continue
            p = person_for(owner, people)
            if not p or not p.get("email"):
                unmatched[owner] = unmatched.get(owner, 0) + 1
                continue
            if not dry:
                rec = _get_or_create(allocs, t_board, t_id, t_title)
                rec.update(name=p["name"], email=p["email"], allocated_at=run_ts, updated=run_ts, auto=True,
                           signature=_signature(None if acct else lead), last_notified="")
                if rec.get("stage") in (None, "", "New"):
                    rec.update(stage="Assigned", stage_by="Auto-assign (account owner)", stage_at=run_ts)
            mark(key)
            assigned_now[tk] = p
            assigned += 1
            tell(p, item)
    # untouched auto-assignments expire, so the workflow store stays bounded
    expired = 0
    now = datetime.fromisoformat(run_ts.replace("Z", "+00:00"))
    for k in list(allocs):
        r = allocs[k]
        if r.get("auto") and not _worked(r):
            try:
                t = datetime.fromisoformat(str(r.get("allocated_at") or r.get("updated")).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if (now - t).days > AUTO_KEEP_DAYS:
                del allocs[k]
                expired += 1
    summary = {"run": run_ts, "backfill": backfill, "dry": dry, "assigned": assigned, "updates": updates,
               "already_owned": already, "expired": expired, "folded": folded, "unmatched": [{"owner": o, "count": c} for o, c in unmatched.items()],
               "people": [{"name": g["person"]["name"], "email": g["person"]["email"], "count": len(g["leads"])}
                          for g in by_person.values()]}
    if dry:
        summary["preview"] = [{"name": g["person"]["name"],
                               "leads": [(l["account"] + " — " if l["account"] else "") + l["title"] for l in g["leads"][:50]]}
                              for g in by_person.values()]
        return summary
    if assigned or expired or folded:
        store.put_json("allocations", allocs)
    store.put_json("autoassign_seen", {"keys": seen_list[-AUTO_SEEN_MAX:]})
    import emailer
    max_emails = int(CONFIG.get("AUTO_ASSIGN_EMAIL_MAX") or 20)
    for i, g in enumerate(by_person.values()):
        row = next(r for r in summary["people"] if r["email"] == g["person"]["email"])
        row["email_status"] = ("not sent: email limit for one run reached" if i >= max_emails
                               else emailer.send_auto_assignment(g["person"], g["leads"], backfill))
    # the day's runs, for the morning digest (the main job sends it after the signals job)
    log = store.get_json("autoassign") or {}
    runs = (log.get("runs") or []) if log.get("day") == run_ts[:10] else []
    store.put_json("autoassign", {"day": run_ts[:10], "runs": (runs + [summary])[-10:]})
    return summary


def unallocate(board, lead_id):
    allocs = get_allocations()
    key = board + "::" + str(lead_id)
    rec = allocs.get(key)
    if not rec:
        return
    rec.update(name="", email="", updated=_now())
    if rec.get("stage") == "Assigned":
        rec["stage"] = "New"
    # Drop the record entirely if nothing meaningful is left to keep.
    if rec.get("stage") == "New" and not rec.get("followups"):
        allocs.pop(key, None)
    store.put_json("allocations", allocs)


def set_stage(board, lead_id, title, stage, by=""):
    if stage not in STAGES:
        raise ValueError("unknown stage: %s" % stage)
    allocs = get_allocations()
    rec = _get_or_create(allocs, board, lead_id, title)
    rec.update(stage=stage, stage_by=by or "", stage_at=_now(), updated=_now())
    if rec.get("email") and not rec.get("signature"):
        rec["signature"] = _signature(_find_lead(board, lead_id))
    store.put_json("allocations", allocs)
    return rec


def add_followup(board, lead_id, title, text, by="", due=""):
    text = (text or "").strip()
    if not text:
        raise ValueError("empty follow-up")
    allocs = get_allocations()
    rec = _get_or_create(allocs, board, lead_id, title)
    item = {"id": _new_id(), "ts": _now(), "by": by or "", "text": text[:2000],
            "due": (due or "")[:10], "done": False, "done_ts": ""}
    rec.setdefault("followups", []).append(item)
    rec["updated"] = _now()
    store.put_json("allocations", allocs)
    return item


def toggle_followup(board, lead_id, item_id, done, by=""):
    allocs = get_allocations()
    key = board + "::" + str(lead_id)
    rec = allocs.get(key)
    if not rec:
        raise ValueError("no such lead")
    _migrate(rec)
    found = None
    for it in rec.get("followups", []):
        if str(it.get("id")) == str(item_id):
            it["done"] = bool(done)
            it["done_ts"] = _now() if done else ""
            if done and by:
                it["done_by"] = by
            found = it
            break
    if not found:
        raise ValueError("no such follow-up")
    rec["updated"] = _now()
    store.put_json("allocations", allocs)
    return found


def public_map():
    """Compact map: key -> {name, email} (assignee only)."""
    return {k: {"name": a.get("name"), "email": a.get("email")}
            for k, a in get_allocations().items() if a.get("email")}


def public_tracking():
    """Full per-lead workflow records for the dashboard (no internal signature)."""
    out = {}
    for k, a in get_allocations().items():
        _migrate(a)
        out[k] = {"board": a.get("board"), "lead_id": a.get("lead_id"),
                  "title": a.get("title", ""), "name": a.get("name", ""),
                  "email": a.get("email", ""), "stage": a.get("stage", "New"),
                  "stage_by": a.get("stage_by", ""), "stage_at": a.get("stage_at", ""),
                  "allocated_at": a.get("allocated_at", ""), "updated": a.get("updated", ""),
                  "followups": a.get("followups", [])}
    return out


# ---- update notifications (called at the end of each crawl) ----------------
def notify_updates():
    import emailer  # local import to avoid a cycle
    allocs = get_allocations()
    if not allocs:
        return {"checked": 0, "notified": 0}
    notified, changed = 0, False
    for a in allocs.values():
        if not a.get("email"):
            continue  # unassigned (stage/comments only) — nobody to notify
        lead = _find_lead(a["board"], a["lead_id"])
        if not lead:
            continue  # lead absent this run — keep allocation, no alert
        sig = _signature(lead)
        if sig != a.get("signature"):
            result = emailer.send_lead_update(a["email"], a["name"], a["board"], lead)
            a["signature"] = sig
            a["last_notified"] = _now()
            changed = True
            if result == "sent":
                notified += 1
    if changed:
        store.put_json("allocations", allocs)
    return {"checked": len(allocs), "notified": notified}
