"""
Daily digest email via SendGrid.

Leads with a cross-board 'new accommodation signals' summary (EXPLICIT /
MOBILISATION / HINT, each with a rough scale estimate and link), followed by the
tribunal / floods / tenders detail. Scale figures are explicit estimates.
"""
import re
import html

import requests

from config import CONFIG
from analyzer import STATUS

SEND_URL = "https://api.sendgrid.com/v3/mail/send"


def _esc(t):
    return html.escape(str(t), quote=False)


def _size_val(v):
    if v is None:
        return "scale not stated"
    if v < 1_000_000:
        return "handful of staff on site"
    if v < 10_000_000:
        return "~5–25 people on site"
    if v < 50_000_000:
        return "~25–100 people on site"
    if v < 250_000_000:
        return "~100–400 people on site"
    return "400+ people on site"


def _size_flood(sev):
    return {1: "potential mass displacement", 2: "tens of households at risk"}.get(sev, "early watch")


def _lv_tag(level):
    color = {"EXPLICIT": "#d64560", "MOBILISATION": "#e08a1e"}.get(level, "#2b8ad6")
    return ('<span style="background:%s;color:#fff;border-radius:10px;padding:1px 7px;'
            'font-size:11px">%s</span>' % (color, level))


def _digest_items(data, alerts, floods, tenders, corp, fires=None, signals=None):
    items = []

    def by_id(arr):
        return {l["id"]: l for l in (arr or [])}

    for c in (alerts["newCases"] + alerts["newSignals"]):
        items.append({"board": "Decant housing", "title": c["title"], "level": "EXPLICIT",
                      "size": "scale not stated", "url": c["url"]})
    fb = by_id((floods or {}).get("leads"))
    for fid in (floods or {}).get("new", []):
        l = fb.get(fid)
        if l:
            items.append({"board": "Floods", "title": l["area"],
                          "level": "HINT" if l["severity_level"] == 3 else "MOBILISATION",
                          "size": _size_flood(l["severity_level"]),
                          "url": "https://check-for-flooding.service.gov.uk/"})
    tb = by_id(tenders["tenders"].get("leads"))
    for tid in tenders["tenders"].get("new", []):
        l = tb.get(tid)
        if l:
            items.append({"board": "Govt tenders", "title": l["title"], "level": "EXPLICIT",
                          "size": _size_val(l.get("value_amount")), "url": l["url"]})
    ib = by_id(tenders["infra"].get("leads"))
    for iid in tenders["infra"].get("new", []):
        l = ib.get(iid)
        if l:
            items.append({"board": "UK infra wins", "title": l["title"], "level": "MOBILISATION",
                          "size": _size_val(l.get("value_amount")), "url": l["url"]})
    pb = by_id(tenders["prospects"].get("leads"))
    for pid in tenders["prospects"].get("new", []):
        l = pb.get(pid)
        if l:
            items.append({"board": "Prospect triggers", "title": l["account"] + " — " + l["contract_title"],
                          "level": "MOBILISATION", "size": _size_val(l.get("value_amount")), "url": l["url"]})
    for bn, src in (("London", (corp or {}).get("hq")), ("UK ex-London", (corp or {}).get("uk"))):
        for x in [p for p in (src or {}).get("projects", []) if p.get("is_new")]:
            items.append({"board": bn + " projects", "title": x["title"], "level": "MOBILISATION",
                          "size": _size_val(x.get("value_amount")), "url": x["url"]})
        for x in [n for n in (src or {}).get("news", []) if n.get("is_new")]:
            items.append({"board": bn + " news", "title": x["title"], "level": "HINT",
                          "size": "news lead", "url": x["link"]})
    fmap = by_id((fires or {}).get("items"))
    _czl = {"fire": "Fire", "structural": "Structural", "gas": "Gas", "flood": "Flood", "other": "Incident"}
    for fid in (fires or {}).get("new", []):
        it = fmap.get(fid)
        if not it:
            continue
        cz = _czl.get(it.get("cause") or ("other" if it.get("kind") == "manual" else "fire"), "Incident")
        if it.get("kind") == "manual":
            items.append({"board": cz + " (reported)", "title": it.get("title", "incident"),
                          "level": "MOBILISATION",
                          "size": ("~" + it["households"] + " households displaced") if it.get("households") else "scale to confirm",
                          "url": it.get("source_url") or CONFIG["DASHBOARD_URL"] or "#"})
        else:
            items.append({"board": cz + " (news)", "title": it.get("title", "incident"), "level": "HINT",
                          "size": "scale unknown until qualified", "url": it.get("link", "#")})
    sg = signals or {}

    def new_of(d):
        ids = set((d or {}).get("new", []))
        return [i for i in (d or {}).get("items", []) if i.get("id") in ids]
    dash = CONFIG["DASHBOARD_URL"] or "#"

    def lead(board, lid):
        return (dash + "/#lead=" + board + "%3A%3A" + str(lid)) if CONFIG["DASHBOARD_URL"] else "#"
    for i in new_of(sg.get("sponsors")):
        mob = i.get("account") or any(re.search(r"mobility|expansion", r, re.I) for r in i.get("routes", []))
        items.append({"board": "New visa sponsor", "title": i["org"] + (" (%s)" % i["town"] if i.get("town") else ""),
                      "level": "MOBILISATION" if mob else "HINT", "size": ", ".join(i.get("routes", [])), "url": lead("sponsors", i["id"])})
    for i in new_of(sg.get("regen")):
        items.append({"board": "Estate regeneration", "title": i["estate"] + " — " + i["landlord"], "level": "EXPLICIT",
                      "size": "multi-year decant programme", "url": i.get("source_url", "#")})
    for i in new_of(sg.get("nsip")):
        built = re.search(r"decided|post-decision|granted|consent", i.get("stage") or "", re.I)
        items.append({"board": "National infrastructure", "title": i["name"] + " — " + (i.get("stage") or "stage not stated"),
                      "level": "MOBILISATION" if built else "HINT", "size": i.get("type") or "major project", "url": i.get("url", "#")})
    for i in new_of(sg.get("weather")):
        if i.get("colour") == "yellow":
            continue
        items.append({"board": "Severe weather", "title": i["title"], "level": "MOBILISATION" if i.get("colour") == "red" else "HINT",
                      "size": "watch for displacement", "url": i.get("link", "#")})
    for i in new_of(sg.get("events")):
        items.append({"board": "Production" if i.get("kind") == "film" else "Event", "title": i["title"], "level": "HINT",
                      "size": "crew / delegate demand to qualify", "url": i.get("link", "#")})
    for i in new_of(sg.get("acctnews")):
        items.append({"board": "Account news — " + str(i.get("account")), "title": i["title"],
                      "level": "MOBILISATION" if i.get("move") else "HINT", "size": "owner " + (i.get("owner") or "—"), "url": i.get("link", "#")})
    for i in new_of(sg.get("chmoves")):
        items.append({"board": "Office move — " + str(i.get("account")), "title": "Registered office now " + i.get("new_address", ""),
                      "level": "HINT", "size": "owner " + (i.get("owner") or "—"), "url": i.get("url", "#")})
    rank = {"EXPLICIT": 0, "MOBILISATION": 1, "HINT": 2}
    items.sort(key=lambda i: rank[i["level"]])
    return items


def build_html(data, alerts, floods, tenders, corp, fires=None, signals=None, auto=None):
    items = _digest_items(data, alerts, floods, tenders, corp, fires, signals)
    n_exp = sum(1 for i in items if i["level"] == "EXPLICIT")
    n_mob = sum(1 for i in items if i["level"] == "MOBILISATION")
    n_hint = sum(1 for i in items if i["level"] == "HINT")
    dash = ('<p><a href="%s" style="color:#2757c4">Open the dashboard →</a></p>' % CONFIG["DASHBOARD_URL"]
            if CONFIG["DASHBOARD_URL"] else "")
    head = ('<div style="font-family:Segoe UI,Arial,sans-serif;max-width:720px;margin:auto;color:#1c2333">'
            '<h2 style="margin-bottom:2px">🏠 New accommodation signals</h2>'
            '<p style="color:#667;margin-top:2px">%s</p>%s'
            % (("<b>%d</b> new since the last crawl · %d explicit · %d mobilisation · %d hint(s) "
                "<span style=\"color:#99a\">· scale figures are rough estimates — verify.</span>"
                % (len(items), n_exp, n_mob, n_hint)) if items
               else "No new accommodation signals since the last crawl.", dash))
    body = "".join(
        '<div style="border-left:3px solid #6cc7ff;padding:7px 12px;margin:6px 0;background:#f5f8fc">'
        '%s <b>%s</b><br><span style="color:#555;font-size:13px">%s · est. scale: %s</span> · '
        '<a href="%s" style="color:#2757c4;font-size:13px">view</a></div>'
        % (_lv_tag(i["level"]), _esc(i["title"][:110]), _esc(i["board"]), _esc(i["size"]), i["url"])
        for i in items[:25])
    if ((signals or {}).get("regen") or {}).get("list_changed"):
        body += ('<p style="background:#fff6e5;border:1px solid #f0d49c;padding:8px 12px;border-radius:6px;font-size:13px">'
                 'The GLA has published a newer estate regeneration list. Refresh the seed list so new schemes appear.</p>')
    body += auto_assign_digest(auto)
    tail = ('<h3 style="margin:22px 0 6px">Portfolio</h3>'
            '<p style="font-size:14px;color:#333">%d tribunal cases tracked · %d floods · %d displacement signals · '
            '%d accommodation tenders · %d infra wins · %d prospect matches</p></div>'
            % (data["case_count"], floods.get("count", 0), (fires or {}).get("count", 0),
               tenders["tenders"].get("count", 0),
               tenders["infra"].get("count", 0), tenders["prospects"].get("count", 0)))
    return head + body + tail


_BOARD_LABELS = {
    "decant": "Decant housing", "floods": "Floods", "tenders": "Govt housing tenders",
    "infra": "UK infrastructure win", "prospects": "Prospect trigger",
    "hq": "London move", "uk": "UK ex-London move", "fires": "Emergency displacement",
    "sponsors": "New visa sponsor", "regen": "Estate regeneration", "nsip": "National infrastructure project",
    "weather": "Severe weather", "events": "Production / event", "acctnews": "Account news", "chmoves": "Office move",
    "accounts": "Your account",
}


def _lead_title(board, lead):
    if board == "decant":
        return lead.get("title") or lead.get("case") or lead.get("slug") or "case"
    if board == "floods":
        return lead.get("area") or "flood area"
    if board == "prospects":
        return (lead.get("account") or "") + " — " + (lead.get("contract_title") or lead.get("title") or "")
    return lead.get("title") or lead.get("account") or "lead"


def _lead_url(board, lead):
    return (lead.get("url") or lead.get("link")
            or (CONFIG["DASHBOARD_URL"] or "") or "https://check-for-flooding.service.gov.uk/")


def build_update_html(name, board, lead):
    label = _BOARD_LABELS.get(board, board)
    title = _lead_title(board, lead)
    url = _lead_url(board, lead)
    changed = lead.get("changed_fields") or []
    changed_html = ("<p style=\"color:#555;font-size:13px\">Changed: %s</p>"
                    % _esc(", ".join(changed)) if changed else "")
    dash = ('<p><a href="%s" style="color:#2757c4">Open the dashboard →</a></p>' % CONFIG["DASHBOARD_URL"]
            if CONFIG["DASHBOARD_URL"] else "")
    return ('<div style="font-family:Segoe UI,Arial,sans-serif;max-width:720px;margin:auto;color:#1c2333">'
            '<h2 style="margin-bottom:2px">🔔 Update on a lead assigned to you</h2>'
            '<p style="color:#667;margin-top:2px">Hi %s, a lead you own has new data.</p>'
            '<div style="border-left:3px solid #e08a1e;padding:8px 12px;margin:8px 0;background:#fff7ec">'
            '<span style="color:#888;font-size:12px">%s</span><br><b>%s</b><br>%s'
            '<a href="%s" style="color:#2757c4;font-size:13px">view lead →</a></div>%s</div>'
            % (_esc(name or "there"), _esc(label), _esc(title[:140]), changed_html, url, dash))


def send_lead_update(email, name, board, lead):
    """Email the assignee that their allocated lead changed. Returns a status string."""
    if not CONFIG["SENDGRID_API_KEY"] or not email:
        return "skipped: no SendGrid key / recipient"
    subject = "Sales IQ: update on your lead — %s" % _lead_title(board, lead)[:80]
    payload = {
        "personalizations": [{"to": [{"email": email.strip()}]}],
        "from": {"email": CONFIG["EMAIL_FROM"]},
        "subject": subject,
        "content": [{"type": "text/html", "value": build_update_html(name, board, lead)}],
    }
    try:
        res = requests.post(SEND_URL, json=payload, timeout=30,
                            headers={"Authorization": "Bearer " + CONFIG["SENDGRID_API_KEY"],
                                     "Content-Type": "application/json"})
        return "sent" if res.status_code in (200, 201, 202) else "failed HTTP %s: %s" % (res.status_code, res.text[:200])
    except Exception as e:
        return "failed: " + str(e)


def send_assignment(email, name, board, title, by=""):
    """Email a salesperson the moment a lead is assigned to them."""
    if not CONFIG["SENDGRID_API_KEY"] or not email:
        return "skipped: no SendGrid key / recipient"
    label = _BOARD_LABELS.get(board, board)
    dash = ('<p><a href="%s" style="color:#2757c4">Open the dashboard →</a></p>' % CONFIG["DASHBOARD_URL"]
            if CONFIG["DASHBOARD_URL"] else "")
    html = ('<div style="font-family:Segoe UI,Arial,sans-serif;max-width:720px;margin:auto;color:#1c2333">'
            '<h2 style="margin-bottom:2px">📌 A lead was assigned to you</h2>'
            '<p style="color:#667;margin-top:2px">Hi %s, %s assigned you a lead. You\'ll also get an email whenever it gets new data.</p>'
            '<div style="border-left:3px solid #2757c4;padding:8px 12px;margin:8px 0;background:#eef3fc">'
            '<span style="color:#888;font-size:12px">%s</span><br><b>%s</b></div>%s</div>'
            % (_esc(name or "there"), _esc(by or "A teammate"), _esc(label), _esc((title or "lead")[:140]), dash))
    payload = {
        "personalizations": [{"to": [{"email": email.strip()}]}],
        "from": {"email": CONFIG["EMAIL_FROM"]},
        "subject": "Sales IQ: a lead was assigned to you — %s" % (title or "lead")[:70],
        "content": [{"type": "text/html", "value": html}],
    }
    try:
        res = requests.post(SEND_URL, json=payload, timeout=30,
                            headers={"Authorization": "Bearer " + CONFIG["SENDGRID_API_KEY"],
                                     "Content-Type": "application/json"})
        return "sent" if res.status_code in (200, 201, 202) else "failed HTTP %s: %s" % (res.status_code, res.text[:200])
    except Exception as e:
        return "failed: " + str(e)


def auto_assign_html(person, leads, backfill=False):
    base = CONFIG["DASHBOARD_URL"].rstrip("/") if CONFIG["DASHBOARD_URL"] else ""
    first = (str(person.get("name") or "").split() or ["there"])[0]
    rows = "".join(
        '<div style="border-left:3px solid #0B6E69;padding:8px 12px;margin:6px 0;background:#f1f8f7">'
        '<span style="color:#667;font-size:12px">%s</span><br><b>%s</b>%s%s%s</div>'
        % (("Your account %s: " % _esc(l["account"]) if l.get("account") else "") + _esc(_BOARD_LABELS.get(l["board"], l["board"]))
           + (" (new activity)" if l.get("update") else ""), _esc(str(l["title"])[:140]),
           '<br><span style="color:#555;font-size:13px">%s</span>' % _esc(l["detail"]) if l.get("detail") else "",
           '<br><span style="color:#9a5b00;font-size:12px">Matched by name. Check it\'s the same company before you call.</span>' if l.get("partial") else "",
           '<br><a href="%s/#lead=%s" style="color:#0B6E69;font-size:13px">Open in Sales IQ</a>'
           % (base, requests.utils.quote(l.get("lead") or l["board"] + "::" + str(l["id"]), safe="")) if base else "")
        for l in leads[:25])
    more = ""
    if len(leads) > 25:
        more = '<p style="font-size:13px">And %d more.%s</p>' % (
            len(leads) - 25, ' <a href="%s/#pipeline" style="color:#0B6E69">See them all in your pipeline</a>.' % base if base else "")
    n = len(leads)
    intro = ("These %d leads are about accounts you own in Salesforce, so Sales IQ has assigned them to you." % n if backfill
             else "%s about accounts you own in Salesforce, so Sales IQ has assigned %s to you."
             % ("A new lead is" if n == 1 else "%d new leads are" % n, "it" if n == 1 else "them"))
    return ('<div style="font-family:Segoe UI,Arial,sans-serif;max-width:720px;margin:auto;color:#1c2333">'
            '<h2 style="margin-bottom:4px">Hi %s, %s assigned to you</h2>'
            '<p style="color:#555;margin-top:2px">%s Not yours? Open the lead and reassign it.</p>%s%s</div>'
            % (_esc(first), "a lead was" if n == 1 else "%d leads were" % n, intro, rows, more))


def send_test(to):
    """One plain test email, to check the SendGrid key and sender after a deploy."""
    if not CONFIG["SENDGRID_API_KEY"]:
        return "not sent: SENDGRID_API_KEY is not set"
    payload = {
        "personalizations": [{"to": [{"email": to}]}],
        "from": {"email": CONFIG["EMAIL_FROM"]},
        "subject": "Sales IQ: test email",
        "content": [{"type": "text/html", "value":
                     '<div style="font-family:Segoe UI,Arial,sans-serif">This is a test email from Sales IQ. '
                     'If you can read it, SendGrid and the sender address are set up correctly.%s</div>'
                     % ((' <a href="%s">Open the dashboard</a>.' % CONFIG["DASHBOARD_URL"]) if CONFIG["DASHBOARD_URL"] else "")}],
    }
    try:
        res = requests.post(SEND_URL, json=payload, timeout=30,
                            headers={"Authorization": "Bearer " + CONFIG["SENDGRID_API_KEY"],
                                     "Content-Type": "application/json"})
        return "sent" if res.status_code in (200, 201, 202) else "failed HTTP %s: %s" % (res.status_code, res.text[:200])
    except Exception as e:
        return "failed: " + str(e)


def send_auto_assignment(person, leads, backfill=False):
    """One email per account owner listing the leads just assigned to them."""
    if not CONFIG["SENDGRID_API_KEY"] or not person.get("email"):
        return "not sent: no SendGrid key / recipient"
    n = len(leads)
    subject = ("Sales IQ: %d account lead%s assigned to you" % (n, "" if n == 1 else "s") if backfill
               else "Sales IQ: new lead assigned to you — %s" % str(leads[0]["title"])[:70] if n == 1
               else "Sales IQ: %d new leads assigned to you" % n)
    payload = {
        "personalizations": [{"to": [{"email": person["email"].strip()}]}],
        "from": {"email": CONFIG["EMAIL_FROM"]},
        "subject": subject,
        "content": [{"type": "text/html", "value": auto_assign_html(person, leads, backfill)}],
    }
    try:
        res = requests.post(SEND_URL, json=payload, timeout=30,
                            headers={"Authorization": "Bearer " + CONFIG["SENDGRID_API_KEY"],
                                     "Content-Type": "application/json"})
        return "sent" if res.status_code in (200, 201, 202) else "failed HTTP %s: %s" % (res.status_code, res.text[:160])
    except Exception as e:
        return "failed: " + str(e)


def auto_assign_digest(runs):
    """Digest lines about today's auto-assignments (who got what, what failed)."""
    runs = [runs] if isinstance(runs, dict) else (runs or [])
    per, failed, unmatched = {}, {}, {}
    for r in runs:
        for p in r.get("people") or []:
            per[p["name"]] = per.get(p["name"], 0) + p["count"]
            if p.get("email_status") not in (None, "sent"):
                failed[p["name"]] = p["email_status"]
        for u in r.get("unmatched") or []:
            unmatched[u["owner"]] = unmatched.get(u["owner"], 0) + u["count"]
    total = sum(per.values())
    if not total and not unmatched:
        return ""
    h = '<h3 style="margin:22px 0 6px;font-size:15px">👤 Auto-assigned to account owners</h3>'
    if total:
        h += ('<p style="font-size:14px;color:#333;margin:4px 0">%d new lead%s went to the account owner: %s.</p>'
              % (total, "" if total == 1 else "s", ", ".join("%s (%d)" % (_esc(k), v) for k, v in per.items())))
    if failed:
        h += ('<p style="background:#fdecef;border:1px solid #f3b8c3;padding:8px 12px;border-radius:6px;font-size:13px">'
              'Assignment emails didn\'t go out to %s. SendGrid said: %s.</p>'
              % (", ".join(_esc(k) for k in failed), _esc(next(iter(failed.values())))))
    if unmatched:
        h += ('<p style="font-size:13px;color:#555">Not assigned because the owner isn\'t in the salesperson list: %s.</p>'
              % ", ".join("%s (%d)" % (_esc(o), c) for o, c in unmatched.items()))
    return h


def send_digest(data, alerts, floods, tenders, corp, fires=None, signals=None, auto=None):
    if not CONFIG["SENDGRID_API_KEY"] or not CONFIG["EMAIL_TO"]:
        return "skipped: no SendGrid key / recipient"
    items = _digest_items(data, alerts, floods, tenders, corp, fires, signals)
    subject = ("Sales IQ: %d new accommodation signal(s)" % len(items) if items
               else "Sales IQ daily brief — %d cases tracked" % data["case_count"])
    payload = {
        "personalizations": [{"to": [{"email": e.strip()} for e in CONFIG["EMAIL_TO"].split(",") if e.strip()]}],
        "from": {"email": CONFIG["EMAIL_FROM"]},
        "subject": subject,
        "content": [{"type": "text/html", "value": build_html(data, alerts, floods, tenders, corp, fires, signals, auto)}],
    }
    try:
        res = requests.post(SEND_URL, json=payload, timeout=30,
                            headers={"Authorization": "Bearer " + CONFIG["SENDGRID_API_KEY"],
                                     "Content-Type": "application/json"})
        return "sent" if res.status_code in (200, 201, 202) else "failed HTTP %s: %s" % (res.status_code, res.text[:200])
    except Exception as e:
        return "failed: " + str(e)
