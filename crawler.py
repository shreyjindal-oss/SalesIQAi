"""
Daily crawl pipeline — all data sources, ported 1:1 from the reference
implementation. Fetches official/open feeds, applies verbatim keyword/CPV
filters (no inference), and writes one JSON document per board to Datastore.

Sources (all free, no key except optional GNews for the news-watch):
  - GOV.UK Residential Property Tribunal decisions (Building Safety Act) + content API
  - Upper Tribunal (Lands Chamber) via National Archives Find Case Law atom feed
  - Environment Agency flood-monitoring API
  - Find a Tender Service OCDS API (housing tenders, infra wins, London/UK projects,
    prospect matches against the account roster)
  - Google Sheet CSV (account roster)
  - GNews.io search (HQ/office-move news-watch)
"""
import csv
import hashlib
import io
import re
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

import store
from analyzer import (
    clean, extract_evidence, status_from_evidence, extract_deadlines,
    match_priority, pretty_sub, STATUS,
)
from config import CONFIG

UA = {"User-Agent": "SalesIntelligenceIQ/1.0 (thesqua.re accommodation-demand monitoring)"}
SOURCE_FTT = "First-tier Tribunal (GOV.UK)"
SOURCE_UT = "Upper Tribunal (Lands Chamber)"

SEARCH_URL = ("https://www.gov.uk/api/search.json"
              "?filter_format=residential_property_tribunal_decision"
              "&filter_tribunal_decision_category=building-safety-act"
              "&count=200&fields=title,link,public_timestamp")
LISTING_URL = ("https://www.gov.uk/residential-property-tribunal-decisions"
               "?tribunal_decision_category%5B%5D=building-safety-act")


def _now_ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(url, headers=None, timeout=30):
    return requests.get(url, headers=headers or UA, timeout=timeout, allow_redirects=True)


# ============================================================================
# TRIBUNAL — First-tier (GOV.UK) + Upper Tribunal (National Archives)
# ============================================================================
CASE_REF_RE = re.compile(r"\b(?:LON|MAN|CAM|BIR|HAV|CHI|MID|NOR)\/\S+?\/\d{4}\/\d{4}\b")
_TAG_RE = re.compile(r"<[^>]+>")


def build_case(item, content, prev_case, run_ts):
    slug = item["link"].rsplit("/", 1)[-1]
    details = (content or {}).get("details") or {}
    meta = details.get("metadata") or {}
    attachments = [a.get("url") for a in (details.get("attachments") or []) if a.get("url")]
    hidden = meta.get("hidden_indexable_content") or ""
    body = _TAG_RE.sub(" ", str(details.get("body") or ""))
    title = clean((content or {}).get("title") or item.get("title") or "")
    sub_category = pretty_sub(meta.get("tribunal_decision_sub_category"))
    evidence = extract_evidence(" ".join([title, body, hidden]))
    status = status_from_evidence(evidence, True)
    c = {
        "slug": slug,
        "url": "https://www.gov.uk" + item["link"],
        "title": title,
        "case_refs": CASE_REF_RE.findall(title),
        "sub_category": sub_category,
        "decision_date": meta.get("tribunal_decision_decision_date") or "",
        "public_timestamp": item.get("public_timestamp") or "",
        "attachments": attachments,
        "source": SOURCE_FTT,
        "priority": match_priority(title, sub_category),
        "decant": {"status": status, "evidence": evidence,
                   "dates_in_evidence": extract_deadlines(evidence)},
        "first_seen": (prev_case or {}).get("first_seen") or run_ts,
        "last_changed": run_ts,
        "is_new": not prev_case,
        "changed_fields": [],
    }
    if prev_case:
        for f in ("decision_date", "public_timestamp", "sub_category"):
            if (prev_case.get(f) or "") != c[f]:
                c["changed_fields"].append(f)
        if (prev_case.get("decant") or {}).get("status") != status:
            c["changed_fields"].append("decant_status")
        pa, na = set(prev_case.get("attachments") or []), set(attachments)
        if na and pa and (len(na) != len(pa) or any(u not in pa for u in na)):
            c["changed_fields"].append("new_document")
        if not c["changed_fields"]:
            c["last_changed"] = prev_case.get("last_changed") or run_ts
    return c


UT_ATOM = ("https://caselaw.nationalarchives.gov.uk/atom.xml"
           "?court=ukut/lc&query=building+safety&order=-date&per_page=50")
UT_MAX_DETAIL = 12
POSTCODE_RE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b")
COURT_POSTCODES = {"EC4A1NL", "WC2A2LL", "EC4A1DZ", "M602LP", "M13FY"}


def _unxml(s):
    return (str(s).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&#39;", "'"))


def _building_postcode(text):
    seen = set()
    for m in POSTCODE_RE.finditer(text):
        pc = re.sub(r"\s+", "", m.group(0)).upper()
        if pc in COURT_POSTCODES or pc in seen:
            continue
        seen.add(pc)
        return m.group(0).strip()
    return ""


def _citation_from_url(url):
    m = re.search(r"ukut/lc/(\d{4})/(\d+)", url)
    return "[%s] UKUT %s (LC)" % (m.group(1), m.group(2)) if m else ""


def _pc_key(pc):
    return re.sub(r"\s+", "", pc).upper()


def parse_ut_feed(xml):
    entries = []
    for block in xml.split("<entry>")[1:]:
        title = (re.search(r"<title>([\s\S]*?)</title>", block) or [None, ""])
        title = title.group(1) if hasattr(title, "group") else ""
        href_m = re.search(r'<link[^>]*href="([^"]+)"', block)
        href = href_m.group(1) if href_m else ""
        pub_m = re.search(r"<published>([^<]+)</published>", block)
        pub = pub_m.group(1) if pub_m else ""
        hash_m = re.search(r"<tna:contenthash>([^<]+)</tna:contenthash>", block)
        chash = hash_m.group(1) if hash_m else ""
        if not href:
            continue
        m = re.search(r"ukut/lc/(\d{4})/(\d+)", href)
        slug = ("ukut-lc-%s-%s" % (m.group(1), m.group(2))) if m else "-".join(href.split("/")[-3:])
        entries.append({"title": _unxml(clean(title)), "url": href, "published": pub,
                        "contenthash": chash, "slug": slug})
    return entries


def build_ut_case(entry, judgment_text, prev_case, run_ts, pc_index):
    text = clean(_TAG_RE.sub(" ", str(judgment_text)))
    if not re.search(r"building\s+safety\s+act", text, re.I):
        return None
    evidence = extract_evidence(" ".join([entry["title"], text]))
    status = status_from_evidence(evidence, True)
    pc = _building_postcode(text)
    priority = match_priority(entry["title"], "")
    if priority["value"] == "Unrated" and pc and pc_index.get(_pc_key(pc)):
        priority = {"value": pc_index[_pc_key(pc)]["value"],
                    "source": "linked to First-tier Tribunal case by building postcode %s" % pc}
    c = {
        "slug": entry["slug"], "url": entry["url"], "title": entry["title"],
        "case_refs": [x for x in [_citation_from_url(entry["url"])] if x],
        "sub_category": "Upper Tribunal (Lands Chamber) appeal",
        "decision_date": (entry.get("published") or "")[:10],
        "public_timestamp": entry.get("published") or "",
        "attachments": [entry["url"]], "address_hint": pc, "source": SOURCE_UT,
        "contenthash": entry.get("contenthash"), "priority": priority,
        "decant": {"status": status, "evidence": evidence,
                   "dates_in_evidence": extract_deadlines(evidence)},
        "first_seen": (prev_case or {}).get("first_seen") or run_ts,
        "last_changed": run_ts, "is_new": not prev_case, "changed_fields": [],
    }
    if prev_case:
        if (prev_case.get("contenthash") or "") != c["contenthash"]:
            c["changed_fields"].append("judgment_updated")
        if (prev_case.get("decant") or {}).get("status") != status:
            c["changed_fields"].append("decant_status")
        if not c["changed_fields"]:
            c["last_changed"] = prev_case.get("last_changed") or run_ts
    return c


def crawl_upper_tribunal(prev_map, run_ts):
    out = {"cases": [], "skipped": 0, "fetched": 0}
    try:
        res = _get(UT_ATOM)
        if not res.ok:
            raise RuntimeError("UT feed HTTP %s" % res.status_code)
        xml = res.text
    except Exception as e:
        for p in prev_map.values():
            if p.get("source") == SOURCE_UT:
                out["cases"].append({**p, "is_new": False, "changed_fields": []})
        out["error"] = str(e)
        return out

    seen = store.get_json("ut_seen", {}) or {}
    pc_index = {}
    for p in prev_map.values():
        if (p.get("source") or SOURCE_FTT) != SOURCE_FTT:
            continue
        m = re.search(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b", p.get("title") or "")
        if m:
            pc_index[_pc_key(m.group(0))] = p.get("priority")

    entries = parse_ut_feed(xml)
    todo = []
    for e in entries:
        prev = prev_map.get(e["slug"])
        if prev and (prev.get("contenthash") or "") == e["contenthash"]:
            out["cases"].append({**prev, "is_new": False, "changed_fields": []})
        elif seen.get(e["slug"]) == e["contenthash"]:
            continue
        else:
            todo.append(e)

    for e in todo[:UT_MAX_DETAIL]:
        try:
            res = _get(e["url"])
            if not res.ok:
                raise RuntimeError("HTTP %s" % res.status_code)
            out["fetched"] += 1
            c = build_ut_case(e, res.text, prev_map.get(e["slug"]), run_ts, pc_index)
            seen[e["slug"]] = e["contenthash"]
            if c:
                out["cases"].append(c)
        except Exception:
            prev = prev_map.get(e["slug"])
            if prev:
                out["cases"].append({**prev, "is_new": False, "changed_fields": []})
            out["skipped"] += 1
    out["skipped"] += max(0, len(todo) - UT_MAX_DETAIL)
    store.put_json("ut_seen", seen)
    return out


def compute_alerts(cases, prev_map):
    new_cases = [c for c in cases if c.get("is_new")]
    new_signals = []
    for c in cases:
        p = prev_map.get(c["slug"])
        st = c["decant"]["status"]
        if p and (p.get("decant") or {}).get("status") != st and st in (STATUS["DECANT"], STATUS["ACCOM"]):
            new_signals.append(c)
    updated = [c for c in cases if not c.get("is_new") and c.get("changed_fields")]
    return {"newCases": new_cases, "newSignals": new_signals, "updated": updated}


# ============================================================================
# FLOODS — Environment Agency flood-monitoring API
# ============================================================================
FLOOD_API = "https://environment.data.gov.uk/flood-monitoring/id/floods"
FLOOD_SEV = {1: "Severe Flood Warning", 2: "Flood Warning", 3: "Flood Alert", 4: "No longer in force"}
FLOOD_CONTACTS = {
    "Home & contents insurers (fund alternative accommodation)":
        ["Aviva", "Direct Line Group", "Admiral", "LV=", "Ageas", "AXA UK", "Zurich UK",
         "Allianz UK", "RSA", "NFU Mutual", "Saga"],
    "Loss adjusters / claims managers (place displaced policyholders)":
        ["Sedgwick", "Crawford & Company", "Davies Group", "McLarens", "QuestGates",
         "Woodgate & Clark", "Claims Consortium Group"],
    "Flood restoration / disaster recovery (first on site)":
        ["Rainbow Restoration", "ServiceMaster Restore", "Polygon UK", "ISS Damage Control"],
    "Public sector & market bodies":
        ["Local Resilience Forum (per region)", "Council emergency planning / housing team",
         "Flood Re (reinsurer)", "ABI (market data)"],
}


def build_flood_lead(item, prev, run_ts):
    fa = item.get("floodArea") or {}
    try:
        sev = int(item.get("severityLevel") or 0)
    except (TypeError, ValueError):
        sev = 0
    fid = item.get("floodAreaID") or fa.get("notation") or str(item.get("@id") or "").rsplit("/", 1)[-1]
    c = {
        "id": fid,
        "area": clean(item.get("description") or fa.get("riverOrSea") or fid),
        "county": fa.get("county") or "", "river": fa.get("riverOrSea") or "",
        "region": item.get("eaAreaName") or "", "tidal": bool(item.get("isTidal")),
        "severity": item.get("severity") or FLOOD_SEV.get(sev, ""), "severity_level": sev,
        "message": clean(item.get("message") or ""),
        "raised": item.get("timeRaised") or "",
        "updated": item.get("timeMessageChanged") or item.get("timeSeverityChanged") or item.get("timeRaised") or "",
        "source": "Environment Agency flood-monitoring",
        "url": "https://check-for-flooding.service.gov.uk/",
        "first_seen": (prev or {}).get("first_seen") or run_ts,
        "last_changed": run_ts, "is_new": not prev, "changed_fields": [],
    }
    if prev:
        if (prev.get("severity_level") or 0) != sev:
            c["changed_fields"].append("severity")
        if (prev.get("message") or "") != c["message"]:
            c["changed_fields"].append("message")
        if not c["changed_fields"]:
            c["last_changed"] = prev.get("last_changed") or run_ts
    return c


def crawl_floods(run_ts):
    prev_data = store.get_json("floods")
    prev_map = {l["id"]: l for l in (prev_data or {}).get("leads", [])}
    try:
        res = _get(FLOOD_API + "?min-severity=3")
        if not res.ok:
            raise RuntimeError("EA flood API HTTP %s" % res.status_code)
        data = res.json()
    except Exception as e:
        if prev_data:
            prev_data["error"] = str(e)
            return prev_data
        return {"generated_at": run_ts, "leads": [], "new": [], "escalated": [], "count": 0, "error": str(e)}

    leads, new_ids, escalated = [], [], []
    for it in data.get("items", []):
        prev = prev_map.get(it.get("floodAreaID") or (it.get("floodArea") or {}).get("notation"))
        lead = build_flood_lead(it, prev, run_ts)
        leads.append(lead)
        if lead["is_new"]:
            new_ids.append(lead["id"])
        elif prev and lead["severity_level"] < prev["severity_level"]:
            escalated.append(lead["id"])
    leads.sort(key=lambda l: (l["severity_level"], _neg_str(l.get("updated") or "")))
    out = {
        "generated_at": run_ts, "source": "https://check-for-flooding.service.gov.uk/",
        "api": FLOOD_API, "count": len(leads),
        "severe": sum(1 for l in leads if l["severity_level"] == 1),
        "warnings": sum(1 for l in leads if l["severity_level"] == 2),
        "alerts": sum(1 for l in leads if l["severity_level"] == 3),
        "new": new_ids, "escalated": escalated, "contacts": FLOOD_CONTACTS, "leads": leads,
    }
    store.put_json("floods", out)
    return out


class _neg_str:
    """Sort helper: descending string order within an ascending sort key."""
    __slots__ = ("s",)

    def __init__(self, s):
        self.s = s

    def __lt__(self, other):
        return self.s > other.s

    def __eq__(self, other):
        return self.s == other.s


# ============================================================================
# FIND A TENDER — housing tenders, infra wins, London/UK projects, prospects
# ============================================================================
FTS_API = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?limit=100"
# Each crawl reads EVERY notice updated since the previous crawl (a date window),
# not just the newest 600, so busy days are no longer cut off. A window that
# needs more pages than one crawl allows is resumed on the next crawl.
TENDER_MAX_PAGES = 60
TENDER_PAGE_GAP = 10   # seconds; FTS rate-limits bursts (~12 requests / 2 min)
TENDER_TERMS = [
    "temporary accommodation", "emergency accommodation", "bridging accommodation",
    "interim accommodation", "alternative accommodation", "short-term accommodation",
    "supported accommodation", "move-on accommodation", "serviced apartment",
    "serviced accommodation", "service family accommodation", "service families accommodation",
    "dispersal accommodation", "asylum accommodation", "asylum seeker accommodation",
    "homelessness", "homeless households", "decant", "nightly paid", "bed and breakfast",
    # staff / relocation / workforce housing that NHS trusts, universities, MoD and contractors buy
    "staff accommodation", "key worker accommodation", "keyworker accommodation", "hotel accommodation",
    "relocation services", "relocation support", "student accommodation", "contractor accommodation",
    "workforce accommodation", "worker accommodation", "temporary housing", "short stay accommodation",
    "corporate accommodation", "aparthotel", "estate regeneration",
]
TENDER_RE = re.compile("(" + "|".join(r"\s+".join(re.escape(w) for w in t.split()) for t in TENDER_TERMS) + ")", re.I)
# CPV codes that on their own mean "accommodation is being bought". Generic codes
# (70000000 real estate, 98000000 community services, 45211000 housing construction)
# were removed: alone they let hundreds of non-accommodation notices onto the board.
# A notice with one of those codes still qualifies if its text names accommodation.
TENDER_CPV = ["55000000", "55100000", "55110000", "55250000", "55270000", "98340000", "98341000"]
_STRONG_CPV = tuple(c[:6] for c in TENDER_CPV)
_STATUS_STAGE = {
    "planning": "Preliminary / market engagement", "planned": "Preliminary / market engagement",
    "active": "Open tender", "tender": "Open tender",
    "complete": "Awarded", "award": "Awarded", "contract": "Awarded",
    "cancelled": "Cancelled", "unsuccessful": "Cancelled", "withdrawn": "Cancelled",
}
_KNOWN_STAGES = {"Preliminary / market engagement", "Open tender", "Closed", "Awarded", "Cancelled"}
# Boards keep a rolling window instead of growing forever: leads not seen in the
# latest scan are carried forward only while recent, still open, or being worked.
KEEP_DAYS = 60
NEWS_KEEP_DAYS = 21


def normalize_tender_stage(lead, now_iso):
    """Map raw OCDS statuses to the dashboard's stages; close open tenders past deadline."""
    st = lead.get("stage") or ""
    if st not in _KNOWN_STAGES:
        st = _STATUS_STAGE.get(str(st or lead.get("status") or "").lower(), "Other")
    today = str(now_iso or "")[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", str(now_iso or "")) else ""
    if st == "Open tender" and today and lead.get("deadline") and str(lead["deadline"])[:10] < today:
        st = "Closed"
    return st


def is_tender_relevant(lead):
    m = lead.get("matched") or {}
    return bool(m.get("keywords")) or any(str(c).startswith(_STRONG_CPV) for c in (m.get("cpv") or []))


def within_days(date_str, days, now_iso):
    try:
        t = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
        now = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now - t) <= timedelta(days=days)


def _worked(rec):
    """A lead counts as being worked once a person has touched it. Leads that were
    auto-assigned and not moved on yet don't stop old leads ageing out."""
    rec = rec or {}
    return not (rec.get("auto") and rec.get("stage") in (None, "", "New", "Assigned") and not rec.get("followups"))


def _tracked_keys():
    """Leads someone is working (assigned / staged / follow-ups) are never pruned."""
    try:
        allocs = store.get_json("allocations", {}) or {}
        return {k for k, r in allocs.items() if _worked(r)}
    except Exception:  # noqa: BLE001
        return set()
INFRA_MIN_VALUE = 10_000_000
INFRA_CPV = ["45", "71", "342", "345", "44", "76"]
LONDON_MIN_VALUE = 1_000_000
LONDON_RE = re.compile(r"\blondon\b", re.I)


_TENDER_SLEEP = True   # tests switch this off


def _parties(rel, role):
    return [p for p in (rel.get("parties") or []) if role in (p.get("roles") or [])]


def _buyer(rel):
    b = _parties(rel, "buyer")
    return b[0] if b else {}


def _notice_url(rel):
    docs = []
    for c in (rel.get("contracts") or []):
        docs += (c.get("documents") or [])
    for d in docs:
        if "/Notice/" in (d.get("url") or ""):
            return d["url"]
    return "https://www.find-tender.service.gov.uk/Notice/" + (rel.get("id") or "")


def build_tender_lead(rel, prev, run_ts):
    t = rel.get("tender") or {}
    buyer = _buyer(rel)
    sup = _parties(rel, "supplier")
    cpv = []

    def collect(items):
        for it in (items or []):
            classes = (it.get("additionalClassifications") or [])
            if it.get("classification"):
                classes = classes + [it["classification"]]
            for c in classes:
                if c and c.get("scheme") == "CPV" and not any(x["id"] == c.get("id") for x in cpv):
                    cpv.append({"id": c.get("id"), "description": c.get("description")})
    collect(t.get("items"))
    for a in (rel.get("awards") or []):
        collect(a.get("items"))

    text = " ".join([x for x in [t.get("title"), t.get("description")] + [c.get("description") for c in cpv] if x])
    kw = sorted({re.sub(r"\s+", " ", m).lower() for m in TENDER_RE.findall(text)})
    cpv_hit = [c for c in cpv if any((c.get("id") or "").startswith(code[:6]) for code in TENDER_CPV)]
    if not kw and not cpv_hit:
        return None

    tag = rel.get("tag") or []
    if "award" in tag or "contract" in tag:
        stage = "Awarded"
    elif "tender" in tag:
        stage = "Open tender"
    elif "planning" in tag:
        stage = "Preliminary / market engagement"
    else:
        stage = _STATUS_STAGE.get(str(t.get("status") or "").lower(), "Other")
    val = t.get("value") or ((rel.get("contracts") or [{}])[0].get("value")) or {}
    amount = val.get("amount") if val.get("amount") is not None else val.get("amountGross")
    items0 = (t.get("items") or [{}])[0]
    da = (items0.get("deliveryAddresses") or [{}])[0] if items0 else {}
    c = {
        "id": rel.get("id") or rel.get("ocid"), "ocid": rel.get("ocid") or "",
        "title": clean(t.get("title") or "(untitled notice)"),
        "description": clean(t.get("description") or "")[:500],
        "buyer": buyer.get("name") or (rel.get("buyer") or {}).get("name") or "",
        "buyer_email": (buyer.get("contactPoint") or {}).get("email") or "",
        "locality": (buyer.get("address") or {}).get("locality") or "",
        "region": da.get("region") or (buyer.get("address") or {}).get("region") or "",
        "stage": normalize_tender_stage({"stage": stage, "status": t.get("status"),
                                         "deadline": (t.get("tenderPeriod") or {}).get("endDate") or ""}, run_ts),
        "status": t.get("status") or "",
        "supplier": sup[0].get("name") if sup else "",
        "value_amount": amount, "value_currency": val.get("currency") or "GBP",
        "deadline": ((t.get("tenderPeriod") or {}).get("endDate") or ""),
        "published": rel.get("date") or "",
        "matched": {"keywords": kw, "cpv": [(c.get("id") or "") + " " + (c.get("description") or "") for c in cpv_hit]},
        "url": _notice_url(rel), "source": "Find a Tender (FTS)",
        "first_seen": (prev or {}).get("first_seen") or run_ts,
        "last_changed": run_ts, "is_new": not prev, "changed_fields": [],
    }
    if prev:
        for f in ("stage", "status", "value_amount", "deadline", "supplier"):
            if (prev.get(f) if prev.get(f) is not None else "") != (c[f] if c[f] is not None else ""):
                c["changed_fields"].append(f)
        if not c["changed_fields"]:
            c["last_changed"] = prev.get("last_changed") or run_ts
    return c


def build_infra_win(rel, prev, run_ts):
    tag = rel.get("tag") or []
    if "award" not in tag and "contract" not in tag:
        return None
    t = rel.get("tender") or {}
    buyer = _buyer(rel)
    suppliers = list(dict.fromkeys(p.get("name") for p in _parties(rel, "supplier") if p.get("name")))
    if not suppliers:
        return None
    cpv = []

    def collect(items):
        for it in (items or []):
            for c in (it.get("additionalClassifications") or []):
                if c and c.get("scheme") == "CPV" and not any(x["id"] == c.get("id") for x in cpv):
                    cpv.append({"id": c.get("id"), "description": c.get("description")})
    collect(t.get("items"))
    for a in (rel.get("awards") or []):
        collect(a.get("items"))
    cat = t.get("mainProcurementCategory") or ((rel.get("awards") or [{}])[0].get("mainProcurementCategory")) or ""
    is_infra = cat == "works" or any(any((c.get("id") or "").startswith(p) for p in INFRA_CPV) for c in cpv)
    if not is_infra:
        return None
    val = ((rel.get("contracts") or [{}])[0].get("value")) or t.get("value") or {}
    amount = val.get("amount") if val.get("amount") is not None else val.get("amountGross")
    if amount is None or amount < INFRA_MIN_VALUE:
        return None
    return {
        "id": rel.get("id") or rel.get("ocid"), "ocid": rel.get("ocid") or "", "title": clean(t.get("title") or "(untitled award)"),
        "buyer": buyer.get("name") or "", "suppliers": suppliers,
        "region": (buyer.get("address") or {}).get("region") or "",
        "locality": (buyer.get("address") or {}).get("locality") or "",
        "value_amount": amount, "value_currency": val.get("currency") or "GBP", "category": cat,
        "cpv": [(c.get("id") or "") + " " + (c.get("description") or "") for c in cpv][:4],
        "date": rel.get("date") or "", "url": _notice_url(rel),
        "source": "Find a Tender (FTS) — award",
        "first_seen": (prev or {}).get("first_seen") or run_ts, "is_new": not prev,
    }


def _is_london_award(rel):
    def hit(o):
        if not o:
            return False
        region = str(o.get("region") or "")
        return (region.upper().startswith("UKI") or LONDON_RE.search(region)
                or LONDON_RE.search(o.get("locality") or "") or LONDON_RE.search(o.get("postalCode") or ""))
    if hit((_buyer(rel).get("address") or {})):
        return True
    for aw in (rel.get("awards") or []):
        for it in (aw.get("items") or []):
            for d in (it.get("deliveryAddresses") or []):
                if hit(d):
                    return True
    return False


def _build_area_project(rel, prev, run_ts, want_london):
    tag = rel.get("tag") or []
    if "award" not in tag and "contract" not in tag:
        return None
    is_lon = _is_london_award(rel)
    if (not is_lon) if want_london else is_lon:
        return None
    t = rel.get("tender") or {}
    buyer = _buyer(rel)
    suppliers = list(dict.fromkeys(p.get("name") for p in _parties(rel, "supplier") if p.get("name")))
    if not suppliers:
        return None
    val = ((rel.get("contracts") or [{}])[0].get("value")) or t.get("value") or {}
    amount = val.get("amount") if val.get("amount") is not None else val.get("amountGross")
    if amount is None or amount < LONDON_MIN_VALUE:
        return None
    return {
        "id": rel.get("id") or rel.get("ocid"), "ocid": rel.get("ocid") or "", "title": clean(t.get("title") or "(untitled award)"),
        "buyer": buyer.get("name") or "", "suppliers": suppliers,
        "locality": (buyer.get("address") or {}).get("locality") or "",
        "region": (buyer.get("address") or {}).get("region") or "",
        "value_amount": amount, "value_currency": val.get("currency") or "GBP",
        "category": t.get("mainProcurementCategory") or ((rel.get("awards") or [{}])[0].get("mainProcurementCategory")) or "",
        "date": rel.get("date") or "", "url": _notice_url(rel),
        "source": "Find a Tender (FTS) — " + ("London award" if want_london else "UK (ex-London) award"),
        "first_seen": (prev or {}).get("first_seen") or run_ts, "is_new": not prev,
    }


# ---- prospect matching (roster × award winners) ----
_LEGAL_RE = re.compile(
    r"\b(ltd|limited|plc|llp|lp|inc|incorporated|corp|corporation|co|company|group|holdings|"
    r"holding|international|intl|global|uk|the|and|services|service|solutions|consulting|"
    r"consultants|partnership|partners)\b", re.I)


def normalize_company(name):
    s = unicodedata.normalize("NFKD", str(name or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = _LEGAL_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def match_key(name):
    """Normalized name with possessives dropped and initials joined
    ("Bowmer & Kirkland's" -> "bowmer kirkland", "L&Q Housing Trust" -> "lq housing trust")."""
    toks = normalize_company(re.sub(r"['\u2019]s\b", "", str(name or ""), flags=re.I)).split()
    out, initials = [], False
    for t in toks:
        if len(t) == 1 and initials:
            out[-1] += t
        else:
            out.append(t)
        initials = len(t) == 1
    return " ".join(out)


# Words meaning the supplier is a different entity that merely shares the name
# (a charity, foundation, school, "First Port FOR Social Entrepreneurs"...).
_OTHER_ENTITY_RE = re.compile(r"\b(for|foundation|charity|charitable|trust|community|association|associations|"
                              r"society|school|academy|college|university|church|club|fc)\b")


def build_roster_index(roster):
    exact, by_token = {}, []
    for r in roster or []:
        # "Diversity Travel / DGI Travel" is two names for one account
        for alias in re.split(r"\s+/\s+", str(r.get("account") or "")):
            key = match_key(alias)
            if not key:
                continue
            exact.setdefault(key, r)
            tokens = key.split(" ")
            if len(tokens) >= 2 and sum(1 for t in tokens if len(t) >= 4) >= 2:
                by_token.append({"key": key, "tokens": tokens, "rec": r})
    by_token.sort(key=lambda c: -len(c["tokens"]))   # most specific account first
    return {"exact": exact, "by_token": by_token}


def match_roster(idx, supplier_name):
    """exact   — same name once legal suffixes are stripped
    partial — the supplier name STARTS WITH the full account name and the remainder
              doesn't signal a different entity. Scattered-word matches
              ("London Autism Clinic" -> "The London Clinic") are rejected."""
    parts = re.split(r"\b(?:t/a|trading as)\b", str(supplier_name or ""), flags=re.I)
    if len(parts) > 1:   # "GP Homecare Ltd t/a Radis Community Care" — try the trading name too
        for part in reversed(parts):
            m = match_roster(idx, part)
            if m:
                return m
        return None
    key = match_key(supplier_name)
    if not key:
        return None
    if key in idx["exact"]:
        return {"rec": idx["exact"][key], "match_type": "exact"}
    sup = key.split(" ")
    for cand in idx["by_token"]:
        n = len(cand["tokens"])
        if n >= len(sup) or sup[:n] != cand["tokens"]:
            continue
        if _OTHER_ENTITY_RE.search(" ".join(sup[n:])):
            continue
        return {"rec": cand["rec"], "match_type": "partial"}
    return None


def buyer_match(idx, buyer_name):
    """Match the BUYER (council / housing association) against the Salesforce roster,
    so a lead can be routed to that account's owner. Returns None if no match."""
    if not idx:
        return None
    m = match_roster(idx, buyer_name)
    if not m:
        return None
    return {"buyer_account": m["rec"].get("account"), "buyer_owner": m["rec"].get("owner"),
            "buyer_domain": m["rec"].get("domain") or "", "buyer_match_type": m["match_type"]}


def build_prospect_lead(rel, supplier_name, match, prev, run_ts):
    t = rel.get("tender") or {}
    buyer = _buyer(rel)
    val = ((rel.get("contracts") or [{}])[0].get("value")) or t.get("value") or {}
    amount = val.get("amount") if val.get("amount") is not None else val.get("amountGross")
    cat = t.get("mainProcurementCategory") or ((rel.get("awards") or [{}])[0].get("mainProcurementCategory")) or ""
    return {
        "id": (rel.get("id") or rel.get("ocid") or "") + "::" + normalize_company(supplier_name), "ocid": rel.get("ocid") or "",
        "account": match["rec"].get("account"), "owner": match["rec"].get("owner"),
        "domain": match["rec"].get("domain") or "",
        "matched_supplier": supplier_name, "match_type": match["match_type"],
        "contract_title": clean(t.get("title") or "(untitled award)"),
        "buyer": buyer.get("name") or (rel.get("buyer") or {}).get("name") or "",
        "locality": (buyer.get("address") or {}).get("locality") or "",
        "value_amount": amount, "value_currency": val.get("currency") or "GBP",
        "category": cat, "date": rel.get("date") or "", "url": _notice_url(rel),
        "source": "Find a Tender (FTS) — award × account roster",
        "first_seen": (prev or {}).get("first_seen") or run_ts, "is_new": not prev,
    }


# ---- one lead per procurement -------------------------------------------------
# Find a Tender publishes every notice of a procurement (market engagement, tender,
# corrections, award) as its own release under one OCID, and buyers sometimes
# republish under a new OCID with the same title. Leads that share an OCID, or the
# same title and buyer, are merged: the latest notice's details, under the id someone
# is already working (so assignments stay attached), first seen = the earliest, "new"
# only if none of them was seen before, with links to every notice.
_TSTAGE_RANK = {"Cancelled": 0, "Preliminary / market engagement": 1, "Open tender": 2, "Closed": 3, "Awarded": 4}


def title_key(s):
    s = unicodedata.normalize("NFKD", str(s or "")).lower()
    s = re.sub(r"[‘’'`]", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _ts(s):
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return 0


def dedupe_leads(leads, board, keys, date_of=lambda l: l.get("date"), tracked=frozenset()):
    """Return (merged leads, number merged away)."""
    parent = list(range(len(leads)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    first = {}
    for i, l in enumerate(leads):
        for k in keys(l):
            if not k:
                continue
            if k in first:
                parent[find(i)] = find(first[k])
            else:
                first[k] = i
    groups = {}
    for i, l in enumerate(leads):
        groups.setdefault(find(i), []).append(l)
    out, merged = [], 0
    for g in groups.values():
        if len(g) == 1:
            out.append(g[0])
            continue
        merged += len(g) - 1
        by_latest = sorted(g, key=lambda l: (_ts(date_of(l)), _TSTAGE_RANK.get(l.get("stage"), 0)), reverse=True)
        best = by_latest[0]
        worked = next((l for l in g if "%s::%s" % (board, l.get("id")) in tracked), None)
        notices = []
        for l in by_latest:
            for n in l.get("notices") or [{"id": l.get("id"), "url": l.get("url"), "date": date_of(l), "stage": l.get("stage")}]:
                if n.get("id") and not any(x["id"] == n["id"] for x in notices):
                    notices.append(n)
        firsts = sorted(x for x in (l.get("first_seen") for l in g) if x)
        out.append({**best, "id": (worked or best)["id"], "first_seen": firsts[0] if firsts else best.get("first_seen"),
                    "is_new": all(l.get("is_new") for l in g), "notices": notices[:12]})
    return out, merged


def _project_keys(l):
    t = title_key(l.get("title"))
    return [l.get("ocid") and "o:" + l["ocid"], t and "t:%s|%s" % (t, title_key(l.get("buyer")))]


# ---- account wins worth a call -----------------------------------------------
# Keep award wins that put a team on the ground: works contracts, on-site services and
# large delivery contracts. Supply (goods) contracts, legal / insurance / software /
# advisory work and small awards rarely need accommodation.
_OPP_DESK_RE = re.compile(r"\b(legal|solicitors?|law|counsel|insurance|insurer|brokers?|brokerage|licen[cs]es?|licensing|"
                          r"software|saas|subscriptions?|renewals?|online|pharmaceuticals?|medicines?|drugs?|audit|"
                          r"actuarial|translation|recruitment|advisory|advice)\b", re.I)
_OPP_ONSITE_RE = re.compile(r"\b(construct\w*|works|build\w*|refurb\w*|maintenance|repairs?|install\w*|engineering|"
                            r"project management|programme management|sites?|facilities|cleaning|security|catering|"
                            r"mobilis\w*|deployment|roll-?out|implementation|delivery partner|field|inspections?|"
                            r"decarboni[sz]\w*|retrofit|demolition|civils?|highways?|rail\w*|tunnel|bridges?|utilit\w*|"
                            r"energy|substation|transmission|housing|homes|estates?)\b", re.I)


def account_win_opportunity(l):
    title = l.get("contract_title") or ""
    v = l.get("value_amount")
    v = float(v) if v is not None else None
    cat = str(l.get("category") or "services").lower()
    money = ""
    if v:
        money = "£%sm" % (("%.0f" if v >= 1e7 else "%.1f") % (v / 1e6)) if v >= 1e6 else "£%dk" % round(v / 1e3)
    if cat == "works":
        return "Works contract%s: site teams" % (" (%s)" % money if money else "")
    if cat == "goods" or _OPP_DESK_RE.search(title):
        return None
    m = _OPP_ONSITE_RE.search(title)
    if m and (v is None or v >= 250000):
        return "On-site delivery (%s)%s" % (m.group(0).lower(), ", " + money if money else "")
    if v is not None and v >= 5e6:
        return "%s delivery contract: likely a team" % money
    return None


def crawl_tenders(run_ts):
    prev_data = store.get_json("tenders")
    prev_map = {l["id"]: l for l in (prev_data or {}).get("leads", [])}
    prev_infra = store.get_json("corp_infra")
    prev_infra_map = {l["id"]: l for l in (prev_infra or {}).get("leads", [])}
    roster_doc = store.get_json("roster")
    roster_idx = build_roster_index((roster_doc or {}).get("accounts") or []) if roster_doc else None
    prev_prosp = store.get_json("prospects")
    prev_prosp_map = {l["id"]: l for l in (prev_prosp or {}).get("leads", [])}

    found, infra_found, london_found, uk_found, prosp_found = {}, {}, {}, {}, {}
    state = store.get_json("fts_state") or {}

    def _fts_ts(iso):
        return str(iso).replace("Z", "")[:19]
    window_to = state["window_to"] if state.get("resume_url") else _fts_ts(run_ts)
    if state.get("resume_url"):
        window_from = state["window_from"]
    else:
        try:
            start = datetime.fromisoformat(run_ts.replace("Z", "+00:00")) - timedelta(days=3)
        except ValueError:
            start = datetime.now(timezone.utc) - timedelta(days=3)
        window_from = state.get("last_updated_to") or start.strftime("%Y-%m-%dT%H:%M:%S")
    url = state.get("resume_url") or (FTS_API + "&updatedFrom=" + window_from + "&updatedTo=" + window_to)
    pages, error = 0, None
    try:
        while url and pages < TENDER_MAX_PAGES:
            if pages and _TENDER_SLEEP:
                import time
                time.sleep(TENDER_PAGE_GAP)
            res = _get(url)
            if not res.ok:
                raise RuntimeError("FTS API HTTP %s" % res.status_code)
            pkg = res.json()
            for rel in pkg.get("releases") or []:
                lead = build_tender_lead(rel, prev_map.get(rel.get("id") or rel.get("ocid")), run_ts)
                if lead:
                    found[lead["id"]] = lead
                win = build_infra_win(rel, prev_infra_map.get(rel.get("id") or rel.get("ocid")), run_ts)
                if win:
                    infra_found[win["id"]] = win
                lp = _build_area_project(rel, None, run_ts, True)
                if lp:
                    london_found[lp["id"]] = lp
                up = _build_area_project(rel, None, run_ts, False)
                if up:
                    uk_found[up["id"]] = up
                if roster_idx:
                    # route by BUYER: if the council / HA is a Salesforce account, tag the owner
                    bm = buyer_match(roster_idx, _buyer(rel).get("name") or "")
                    if bm:
                        for _L in (lead, win, lp, up):
                            if _L:
                                _L.update(bm)
                    tag = rel.get("tag") or []
                    if "award" in tag or "contract" in tag:
                        suppliers = list(dict.fromkeys(p.get("name") for p in _parties(rel, "supplier") if p.get("name")))
                        for s in suppliers:
                            m = match_roster(roster_idx, s)
                            if not m:
                                continue
                            key = (rel.get("id") or rel.get("ocid") or "") + "::" + normalize_company(s)
                            lead = build_prospect_lead(rel, s, m, prev_prosp_map.get(key), run_ts)
                            prosp_found[lead["id"]] = lead
            url = (pkg.get("links") or {}).get("next")
            pages += 1
    except Exception as e:
        error = str(e)
    complete = not url and not error
    store.put_json("fts_state", {"last_updated_to": window_to, "last_run": run_ts, "pages": pages} if complete else
                   {"last_updated_to": state.get("last_updated_to") or window_from, "window_from": window_from,
                    "window_to": window_to, "resume_url": url or state.get("resume_url"), "last_run": run_ts,
                    "pages": pages, "error": error})

    # Carry forward leads not in today's scan only while they still matter (recent,
    # still open, or being worked). Previously every lead ever seen was kept.
    tracked = _tracked_keys()
    pruned = 0
    for pid, prev in prev_map.items():
        if pid in found:
            continue
        lead = {**prev, "is_new": False, "changed_fields": []}
        lead.pop("cpv", None)
        lead["stage"] = normalize_tender_stage(lead, run_ts)
        keep = ("tenders::" + str(pid)) in tracked or (is_tender_relevant(lead) and (
            lead["stage"] == "Open tender" or within_days(lead.get("published") or lead.get("first_seen"), KEEP_DAYS, run_ts)))
        if keep:
            found[pid] = lead
        else:
            pruned += 1
    for pid, prev in prev_infra_map.items():
        if pid in infra_found:
            continue
        if ("infra::" + str(pid)) in tracked or within_days(prev.get("date") or prev.get("first_seen"), KEEP_DAYS, run_ts):
            infra_found[pid] = {**prev, "is_new": False}
        else:
            pruned += 1
    for pid, prev in prev_prosp_map.items():
        if pid in prosp_found:
            continue
        m = match_roster(roster_idx, prev.get("matched_supplier")) if roster_idx else None
        still = (not roster_idx) or (m and m["rec"].get("account") == prev.get("account"))
        worked = ("prospects::" + str(pid)) in tracked or ("accounts::" + title_key(prev.get("account"))) in tracked
        if worked or (still and within_days(prev.get("date") or prev.get("first_seen"), KEEP_DAYS, run_ts)):
            prosp_found[pid] = {**prev, "is_new": False, **({"match_type": m["match_type"]} if m else {})}
        else:
            pruned += 1
    for lead in found.values():
        lead["stage"] = normalize_tender_stage(lead, run_ts)

    leads, merged = dedupe_leads(list(found.values()), "tenders", _project_keys,
                                 lambda l: l.get("published") or l.get("first_seen"), tracked)
    leads = sorted(leads, key=lambda l: _neg_str(l.get("published") or ""))
    out = {
        "generated_at": run_ts, "source": "https://www.find-tender.service.gov.uk/", "api": FTS_API,
        "count": len(leads), "pages_scanned": pages, "pruned": pruned, "merged_duplicates": merged,
        "window": {"from": window_from, "to": window_to, "complete": complete},
        "open": sum(1 for l in leads if l.get("stage") == "Open tender"),
        "awarded": sum(1 for l in leads if l.get("stage") == "Awarded"),
        "new": [l["id"] for l in leads if l.get("is_new")] if prev_data else [],
        "error": error, "leads": leads,
    }
    store.put_json("tenders", out)

    infra_leads = sorted(dedupe_leads(list(infra_found.values()), "infra", _project_keys, tracked=tracked)[0],
                         key=lambda l: _neg_str(l.get("date") or ""))
    infra_out = {"generated_at": run_ts, "source": "https://www.find-tender.service.gov.uk/",
                 "count": len(infra_leads),
                 "new": [l["id"] for l in infra_leads if l.get("is_new")] if prev_infra else [],
                 "leads": infra_leads}
    store.put_json("corp_infra", infra_out)

    deduped, prosp_merged = dedupe_leads(
        list(prosp_found.values()), "prospects",
        lambda l: [l.get("ocid") and "o:%s|%s" % (l["ocid"], l.get("account")),
                   title_key(l.get("contract_title")) and "t:%s|%s|%s" % (title_key(l.get("contract_title")),
                                                                          title_key(l.get("buyer")), l.get("account"))],
        tracked=tracked)
    # only account wins with a real accommodation angle (or ones someone is already working)
    prosp_leads, not_opportunity = [], 0
    for l in deduped:
        why = account_win_opportunity(l)
        if why:
            l["opportunity"] = why
        elif ("prospects::%s" % l["id"]) not in tracked:
            not_opportunity += 1
            continue
        prosp_leads.append(l)
    prosp_leads.sort(key=lambda l: _neg_str(l.get("date") or ""))
    by_owner = {}
    for l in prosp_leads:
        by_owner[l.get("owner")] = by_owner.get(l.get("owner"), 0) + 1
    prosp_out = {"generated_at": run_ts, "source": "https://www.find-tender.service.gov.uk/",
                 "roster_size": len(roster_idx["exact"]) if roster_idx else 0, "count": len(prosp_leads),
                 "merged_duplicates": prosp_merged, "not_opportunity": not_opportunity,
                 "new": [l["id"] for l in prosp_leads if l.get("is_new")] if prev_prosp else [],
                 "by_owner": by_owner, "leads": prosp_leads}
    store.put_json("prospects", prosp_out)

    london = sorted(dedupe_leads(list(london_found.values()), "hq", _project_keys, tracked=tracked)[0],
                    key=lambda l: _neg_str(l.get("date") or ""))
    uk = sorted(dedupe_leads(list(uk_found.values()), "uk", _project_keys, tracked=tracked)[0],
                key=lambda l: _neg_str(l.get("date") or ""))[:100]
    return {"tenders": out, "infra": infra_out, "prospects": prosp_out, "london": london, "uk": uk}


# ============================================================================
# ROSTER — Google Sheet (CSV export)
# ============================================================================
ROSTER_SHEET_URL = ("https://docs.google.com/spreadsheets/d/"
                    "1Huefbi603aG5lNfJjQHiIcBXCEnEXPpotmElNfcUh9A/export?format=csv&gid=0")
ROSTER_LABELS = {"account": "account name", "owner": "account owner", "website": "website"}


def roster_domain(v):
    if not v:
        return ""
    s = str(v)
    m = re.search(r"https?://([^/\"'?\s]+)", s, re.I)
    host = (m.group(1) if m else s).lower()
    host = re.sub(r"^www\.", "", host)
    host = re.sub(r"[^a-z0-9.\-].*$", "", host)
    return host if "." in host else ""


def parse_roster_csv(text):
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c != "" for c in r)]
    if not rows:
        raise RuntimeError("empty CSV")
    hdr = [h.strip().lower() for h in rows[0]]
    try:
        i_acc = hdr.index(ROSTER_LABELS["account"])
    except ValueError:
        raise RuntimeError("CSV missing an 'Account Name' column")
    i_own = hdr.index(ROSTER_LABELS["owner"]) if ROSTER_LABELS["owner"] in hdr else -1
    i_web = hdr.index(ROSTER_LABELS["website"]) if ROSTER_LABELS["website"] in hdr else -1
    out, seen = [], set()
    for cells in rows[1:]:
        account = (cells[i_acc] if i_acc < len(cells) else "").strip()
        if not account:
            continue
        owner = (cells[i_own].strip() if 0 <= i_own < len(cells) else "")
        domain = roster_domain(cells[i_web]) if 0 <= i_web < len(cells) else ""
        key = account.lower() + "|" + owner.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"account": account, "owner": owner, "domain": domain})
    return out


def crawl_roster(run_ts):
    url = CONFIG["ROSTER_SHEET_URL"] or ROSTER_SHEET_URL
    try:
        res = _get(url, headers={"Accept": "text/csv,*/*"})
        if not res.ok:
            raise RuntimeError("sheet CSV HTTP %s" % res.status_code)
        text = res.text
        if re.search(r"<html", text[:200], re.I):
            raise RuntimeError("sheet not public (got HTML, not CSV) — set link sharing to 'anyone with the link can view'")
        accounts = parse_roster_csv(text)
        if not accounts:
            raise RuntimeError("sheet returned 0 accounts")
        store.put_json("roster", {"accounts": accounts, "uploaded_at": run_ts,
                                  "source": "Google Sheet (CSV export)", "sheet_url": url})
        return {"count": len(accounts)}
    except Exception as e:
        return {"error": str(e)}


# ============================================================================
# NEWS — GNews.io search (HQ / office moves)
# ============================================================================
GNEWS_HQ_QUERY = 'London ("new office" OR "office opening" OR headquarters OR relocation OR "opens office" OR expansion)'
GNEWS_UK_QUERY = ('(UK OR Britain OR Manchester OR Birmingham OR Leeds OR Glasgow OR Bristol) '
                  '("new office" OR "office opening" OR headquarters OR relocation OR "opens office" OR expansion)')


def _gnews_url(q, key):
    to = (datetime.now(timezone.utc) - timedelta(hours=13)).strftime("%Y-%m-%dT%H:%M:%SZ")
    frm = (datetime.now(timezone.utc) - timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ("https://gnews.io/api/v4/search?q=" + requests.utils.quote(q) +
            "&lang=en&country=gb&max=10&sortby=publishedAt&from=" + frm + "&to=" + to +
            "&apikey=" + requests.utils.quote(key))


def parse_gnews(payload, exclude_london):
    if isinstance(payload, str):
        try:
            import json as _json
            j = _json.loads(payload)
        except Exception:
            return []
    else:
        j = payload
    arts = (j or {}).get("articles") or []
    out, seen = [], set()
    for a in arts:
        title = str(a.get("title") or "").strip()
        if not title:
            continue
        if exclude_london and LONDON_RE.search(title):
            continue
        key = re.sub(r"\s+", " ", title.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        src = a.get("source") or {}
        out.append({"title": title, "description": str(a.get("description") or "")[:400],
                    "publisher": src.get("name") or "",
                    "publisher_url": src.get("url") or "", "link": a.get("url") or "",
                    "pubDate": str(a.get("publishedAt") or "")[:10], "query": ""})
    return out[:40]


# GNews free plan allows ~1 request/second. Every news query in a crawl goes
# through one throttle (previously the London query fired right after the last
# fire query, got HTTP 429 and the London news board came back empty).
_GNEWS_GAP = 1.6
_gnews_last = [0.0]


def _gnews_throttle():
    import time
    wait = _gnews_last[0] + _GNEWS_GAP - time.time()
    if wait > 0:
        time.sleep(wait)
    _gnews_last[0] = time.time()


def _fetch_news(query, exclude_london, key):
    """Parsed items, [] when no key is configured, or None when the call failed
    (callers then keep earlier items instead of wiping the board)."""
    if not key:
        return []
    import time
    for attempt in range(2):
        _gnews_throttle()
        try:
            res = _get(_gnews_url(query, key), headers={"Accept": "application/json"})
            if res.status_code == 429 and attempt == 0:
                time.sleep(2.5)
                continue
            if not res.ok:
                return None
            return parse_gnews(res.text, exclude_london)
        except Exception:  # noqa: BLE001
            return None
    return None


# Corporate news is kept only when the headline is about offices / moves / hiring.
CORP_NEWS_RE = re.compile(r"(office|headquarters|\bhq\b|relocat|expansion|expand|\bopens?\b|opening|new site|"
                          r"premises|campus|\bjobs\b|hires|hiring|invest|move to|moving to|lease|warehouse|"
                          r"distribution centre|new factory)", re.I)


def merge_news(fresh, prev_items, run_ts, keyf, tracked=frozenset(), board=""):
    """Today's news plus recent items from earlier runs, so a headline stays on the
    board (and stays assignable) for NEWS_KEEP_DAYS instead of vanishing next day."""
    seen, out = set(), []
    for n in fresh or []:
        k = keyf(n)
        if k in seen:
            continue
        seen.add(k)
        out.append(n)
    for n in prev_items or []:
        k = keyf(n)
        if k in seen:
            continue
        is_tracked = board and (board + "::" + str(n.get("id") or "")) in tracked
        if not is_tracked and not within_days(n.get("pubDate"), NEWS_KEEP_DAYS, run_ts):
            continue
        seen.add(k)
        out.append({**n, "is_new": False})
    out.sort(key=lambda n: _neg_str(n.get("pubDate") or ""))
    return out[:60]


def _crawl_moves(dataset, run_ts, query, exclude_london, projects):
    prev = store.get_json(dataset)
    board = "hq" if dataset == "hq" else "uk"

    def keyf(s):
        return re.sub(r"\s+", " ", str(s).lower()).strip()

    def with_id(n):   # stable id -> news items are assignable
        return {**n, "id": n.get("id") or _fire_id(n.get("link"), n.get("title"))}
    tracked = _tracked_keys()
    prev_news = {keyf(n["title"]) for n in (prev or {}).get("news", [])}
    prev_proj = {p["id"] for p in (prev or {}).get("projects", [])}
    fresh = _fetch_news(query, exclude_london, CONFIG["GNEWS_API_KEY"])
    news_error = "news fetch failed — kept earlier items" if fresh is None else None
    fresh = [{**with_id(n), "is_new": keyf(n["title"]) not in prev_news}
             for n in (fresh or []) if CORP_NEWS_RE.search(n.get("title") or "")]
    news = merge_news(fresh, [with_id(n) for n in (prev or {}).get("news", []) if CORP_NEWS_RE.search(n.get("title") or "")],
                      run_ts, lambda n: keyf(n["title"]), tracked, board)
    # Projects: today's awards plus earlier ones still inside the window (or being
    # worked), so an assigned project doesn't drop off the board the next day.
    projects = [{**p, "is_new": p["id"] not in prev_proj} for p in (projects or [])]
    seen_p = {p["id"] for p in projects}
    for p in (prev or {}).get("projects", []):
        if p["id"] in seen_p:
            continue
        if (board + "::" + str(p["id"])) in tracked or within_days(p.get("date") or p.get("first_seen"), KEEP_DAYS, run_ts):
            projects.append({**p, "is_new": False})
            seen_p.add(p["id"])
    projects.sort(key=lambda p: _neg_str(p.get("date") or ""))
    out = {
        "generated_at": run_ts, "news_count": len(news), "projects_count": len(projects),
        "news_new": sum(1 for n in news if n.get("is_new")) if prev else 0,
        "projects_new": sum(1 for p in projects if p.get("is_new")) if prev else 0,
        "news": news, "projects": projects,
    }
    if news_error:
        out["news_error"] = news_error
    store.put_json(dataset, out)
    return out


# ============================================================================
# EMERGENCY DISPLACEMENT — news-watch (GNews) + manually reported incidents
# ============================================================================
# Any sudden event that forces residents out of their homes is an acute
# emergency-accommodation trigger: FIRES (the Grenfell → Building Safety Act
# lineage) and STRUCTURAL/safety evacuations (cracks, transfer-slab faults,
# "risk to life", gas explosions — e.g. the Canning Town / Caxton Works
# evacuation of 250+ households). No real-time official feed exists, so the live
# signal is a verbatim news-watch, each item tagged by cause, plus incidents the
# team logs by hand when a client calls. The dataset key stays "fires".
# GNews caps the q string at 200 characters, so these are kept tight.
GNEWS_FIRE_QUERY = ('fire (flats OR "tower block" OR apartments OR "block of flats") '
                    '(evacuated OR displaced OR "made homeless" OR rehoused OR "temporary accommodation")')
# Structural / building-safety evacuations that are NOT fires (same demand).
GNEWS_STRUCTURAL_QUERY = ('(evacuated OR displaced OR "made homeless" OR "risk to life") '
                          '(structural OR unsafe OR crack OR subsidence OR collapse OR RAAC) '
                          '(flats OR "tower block" OR building OR estate)')
# Mass evictions / block closures (e.g. co-living / PBSA closures, bulk notice-to-quit).
GNEWS_EVICTION_QUERY = ('(evicted OR eviction OR "notice to leave" OR "notice to quit" '
                        'OR "forced out" OR "told to leave" OR "asked to leave") '
                        '("co-living" OR flats OR tenants OR residents OR "student accommodation")')
# (query, cause) pairs the news-watch runs.
# Flood displacement anywhere in the UK — the EA feed covers England only, so
# this is how Scottish and Welsh flooding reaches the board.
GNEWS_FLOOD_QUERY = ('(flooding OR flooded OR "flood water") (evacuated OR "homes flooded" OR "forced out" '
                     'OR rehoused OR "rest centre" OR "temporary accommodation")')
# Residents told to leave because of building-safety work (e.g. The Collective Old Oak,
# Nov 2026: ~290 residents given 30 days after Building Safety Regulator findings).
GNEWS_SAFETY_MOVE_QUERY = ('("Building Safety" OR cladding OR "fire safety" OR unsafe) (residents OR tenants) '
                           '(leave OR vacate OR "move out" OR decant OR "notice to")')
_FIRE_QUERIES = [(GNEWS_FIRE_QUERY, "fire"), (GNEWS_STRUCTURAL_QUERY, "structural"), (GNEWS_SAFETY_MOVE_QUERY, "structural"),
                 (GNEWS_EVICTION_QUERY, "eviction"), (GNEWS_FLOOD_QUERY, "flood")]

UK_PLACE_RE = re.compile(
    r"\b(UK|U\.K\.|Britain|British|England|English|Scotland|Scottish|Wales|Welsh|Northern Ireland|London|Manchester|"
    r"Birmingham|Leeds|Glasgow|Edinburgh|Bristol|Liverpool|Newcastle|Sheffield|Nottingham|Leicester|Cardiff|Swansea|"
    r"Belfast|Oxford|Cambridge|Reading|Milton Keynes|Southampton|Portsmouth|Brighton|Aberdeen|Dundee|Coventry|Swindon|"
    r"Bath|York|Derby|Plymouth|Norwich|Ipswich|Exeter|Sunderland|Middlesbrough|Hull|Bradford|Stoke|Wolverhampton|"
    r"Preston|Warrington|Basingstoke|Slough|Guildford|Crawley|Luton|Watford|Canary Wharf|Ealing|Acton|Croydon|Hackney|"
    r"Southwark|Lambeth|Newham|Tower Hamlets|Camden|Islington|Brent|Barnet|Haringey|Lewisham|Greenwich|Wandsworth|"
    r"Westminster|Hounslow|Hillingdon|Harrow|Enfield|Redbridge|Havering|Bexley|Bromley|Sutton|Merton|Kingston|Richmond|"
    r"Hammersmith|Fulham|Kensington|Chelsea|Waltham Forest|Barking|Dagenham|Canning Town|Stratford|Wembley|Bermondsey|"
    r"Bolton|Oldbury|Salford|Wigan|Oldham|Rochdale|Stockport|Blackpool|Blackburn|Huddersfield|Wakefield|Doncaster|"
    r"Rotherham|Barnsley|Lincoln|Peterborough|Northampton|Bedford|Chelmsford|Colchester|Southend|Maidstone|Canterbury|"
    r"Bournemouth|Gloucester|Cheltenham|Worcester|Hereford|Telford|Walsall|Dudley|Solihull|Carlisle|Lancaster|Durham|"
    r"Gateshead|Inverness|Stirling|Newport|Wrexham|Derry|Brentwood)\b")
# Foreign stories that UK outlets carry (Denmark, California…) aren't UK leads.
FOREIGN_RE = re.compile(
    r"\b(US|USA|U\.S\.|America|American|California|New York|Brooklyn|Flatbush|Texas|Florida|Chicago|Los Angeles|Hawaii|"
    r"Canada|Canadian|Australia|Australian|Sydney|Melbourne|New Zealand|India|Mumbai|Delhi|Pakistan|Bangladesh|Denmark|"
    r"Danish|France|French|Paris|Spain|Spanish|Germany|German|Italy|Italian|Netherlands|Dutch|Belgium|Portugal|Greece|"
    r"Greek|Turkey|Turkish|Dubai|UAE|China|Chinese|Hong Kong|Japan|Singapore|Philippines|Nigeria|Kenya|South Africa|Gaza|"
    r"Israel|Ukraine|Russia|Brazil|Mexico)\b")


def is_foreign_story(title, desc=""):
    return bool(FOREIGN_RE.search(title or "")) and not UK_PLACE_RE.search((title or "") + " " + (desc or ""))


# Scale stated in the article ("290 residents", "546-room block"). People counts win over
# room/flat counts; the verbatim phrase is kept so it can be checked.
_SCALE_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d{2,5})[\s-]+(residents?|tenants?|households?|famil(?:y|ies)|people|"
                       r"students?|flats?|homes?|rooms?|apartments?|units?)\b", re.I)
_PEOPLE_UNIT_RE = re.compile(r"^(resident|tenant|household|famil|people|student)", re.I)
SAFETY_RE = re.compile(r"(building safety|cladding|fire safety|danger.to.life|unsafe|structural|RAAC)", re.I)


def displacement_scale(text):
    people = homes = None
    for m in _SCALE_RE.finditer(text or ""):
        n = int(m.group(1).replace(",", ""))
        if n < 10 or n > 20000 or (1900 <= n <= 2100 and "," not in m.group(1)):
            continue   # skip years
        hit = {"n": n, "unit": m.group(2).lower(), "text": m.group(0)}
        if _PEOPLE_UNIT_RE.match(m.group(2)):
            if not people or n > people["n"]:
                people = hit
        elif not homes or n > homes["n"]:
            homes = hit
    return people or homes


def _fire_id(link, title):
    return "n_" + hashlib.sha1((str(link or "") + "|" + str(title or "")).encode("utf-8")).hexdigest()[:12]


def crawl_fires(run_ts):
    prev_raw = store.get_json("fires")
    prev = prev_raw or {}
    prev_ts = prev.get("generated_at") or ""
    manual = [it for it in prev.get("items", []) if it.get("kind") == "manual"]
    # a manually-logged incident is "new" only for the first crawl after it was added
    for it in manual:
        it["is_new"] = bool(prev_raw) and (it.get("added_at", "") > prev_ts)
    prev_news_ids = {it["id"] for it in prev.get("items", []) if it.get("kind") == "news"}
    news, seen, failed = [], set(), 0
    for query, cause in _FIRE_QUERIES:
        raw = _fetch_news(query, False, CONFIG["GNEWS_API_KEY"])
        if raw is None:
            failed += 1
            continue
        for n in raw:
            nid = _fire_id(n.get("link"), n.get("title"))
            if nid in seen:
                continue  # same article matched both queries — keep the first (fire wins)
            seen.add(nid)
            if is_foreign_story(n["title"], n.get("description") or ""):
                continue
            news.append({"id": nid, "kind": "news", "cause": cause, "title": n["title"],
                         "description": n.get("description", ""),
                         "publisher": n.get("publisher", ""), "publisher_url": n.get("publisher_url", ""),
                         "link": n.get("link", ""), "pubDate": n.get("pubDate", ""),
                         "is_new": nid not in prev_news_ids})
    prev_news = [it for it in prev.get("items", []) if it.get("kind") == "news"]
    tracked = _tracked_keys()
    kept = []
    for n in merge_news(news, prev_news, run_ts, lambda n: n["id"], tracked, "fires"):
        if ("fires::" + n["id"]) not in tracked and is_foreign_story(n["title"], n.get("description") or ""):
            continue
        text = n["title"] + " " + (n.get("description") or "")
        n = {k: v for k, v in n.items() if k not in ("scale", "building_safety")}
        sc = displacement_scale(text)
        if sc:
            n["scale"] = sc
        if SAFETY_RE.search(text):
            n["building_safety"] = True
        kept.append(n)
    news = kept
    items = manual + news
    new_ids = ([n["id"] for n in news if n.get("is_new")] +
               [m["id"] for m in manual if m.get("is_new")]) if prev_raw else []
    out = {"generated_at": run_ts, "count": len(items), "news_count": len(news),
           "manual_count": len(manual), "new": new_ids, "items": items}
    if failed:
        out["news_error"] = "%d news quer%s failed — kept earlier items" % (failed, "ies" if failed > 1 else "y")
    store.put_json("fires", out)
    return out


def add_manual_fire(title, location, households, note, source_url, added_by, cause="other"):
    run_ts = _now_ts()
    doc = store.get_json("fires") or {"generated_at": run_ts, "items": [], "new": []}
    fid = "m_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    cause = cause if cause in ("fire", "structural", "gas", "flood", "eviction", "other") else "other"
    item = {"id": fid, "kind": "manual", "cause": cause,
            "title": (title or location or "Reported incident")[:200],
            "location": (location or "")[:200], "households": (str(households or ""))[:60],
            "note": (note or "")[:2000], "source_url": (source_url or "")[:500],
            "added_by": (added_by or "")[:120], "added_at": run_ts, "is_new": True}
    doc.setdefault("items", []).insert(0, item)
    doc["count"] = len(doc["items"])
    doc["manual_count"] = sum(1 for it in doc["items"] if it.get("kind") == "manual")
    store.put_json("fires", doc)
    return item


def remove_manual_fire(fire_id):
    """Delete a manually-logged incident by id (news items can't be removed — they roll off)."""
    doc = store.get_json("fires")
    if not doc:
        return False
    before = len(doc.get("items", []))
    doc["items"] = [it for it in doc.get("items", [])
                    if not (it.get("id") == fire_id and it.get("kind") == "manual")]
    if len(doc["items"]) == before:
        return False
    doc["count"] = len(doc["items"])
    doc["manual_count"] = sum(1 for it in doc["items"] if it.get("kind") == "manual")
    doc["new"] = [i for i in doc.get("new", []) if i != fire_id]
    store.put_json("fires", doc)
    return True


# ============================================================================
# ORCHESTRATOR
# ============================================================================
# The daily crawl runs as three jobs (Cloud Scheduler calls /tasks/crawl?job=…):
#   tenders  07:00  account roster + Find a Tender (slowest: paced at 10 s a page)
#   signals  07:20  sponsors, regeneration, NSIPs, weather, events, account news,
#                   Companies House, then auto-assign to account owners
#   main     07:40  tribunal cases, floods, displacement, London/UK moves, the digest
#                   email and assignee update emails (reads the other jobs' output)
# job="all" runs everything in one request (local dev, small first runs).
JOBS = ("tenders", "signals", "main", "all")
SIGNAL_DATASETS = ("sponsors", "regen", "nsip", "weather", "events", "acctnews", "chmoves")


def _auto_assign(run_ts):
    try:
        import allocations
        return allocations.auto_assign(run_ts)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def crawl(full=False, job="all"):
    if job not in JOBS:
        raise ValueError("job must be one of %s" % ", ".join(JOBS))
    run_ts = _now_ts()
    result = {"run": run_ts, "job": job}
    tenders = sig = None
    if job in ("tenders", "all"):
        roster = crawl_roster(run_ts)
        tenders = crawl_tenders(run_ts)
        store.put_json("fts_projects", {"generated_at": run_ts, "london": tenders["london"], "uk": tenders["uk"]})
        result.update({
            "roster_count": roster.get("count"), "roster_error": roster.get("error"),
            "tenders_count": tenders["tenders"].get("count", 0), "tenders_new": len(tenders["tenders"].get("new", [])),
            "tenders_error": tenders["tenders"].get("error"), "tenders_pruned": tenders["tenders"].get("pruned", 0),
            "tenders_window": tenders["tenders"].get("window"),
            "infra_count": tenders["infra"].get("count", 0), "infra_new": len(tenders["infra"].get("new", [])),
            "prospects_count": tenders["prospects"].get("count", 0), "prospects_new": len(tenders["prospects"].get("new", [])),
        })
    if job in ("signals", "all"):
        import signals as _signals   # sponsors, regeneration, NSIPs, weather, events, account news, Companies House
        sig = _signals.crawl_signals(run_ts)
        result.update({k + "_count": (v or {}).get("count", 0) for k, v in sig.items()})
        result.update({k + "_new": len((v or {}).get("new", [])) for k, v in sig.items()})
        result["signal_errors"] = {k: v.get("error") or v.get("news_error") for k, v in sig.items()
                                   if v.get("error") or v.get("news_error")}
        # New leads about a Salesforce account go to the account owner (one email each).
        result["autoassign"] = _auto_assign(run_ts)
    if job in ("main", "all"):
        if job == "main":
            result["autoassign"] = _auto_assign(run_ts)   # catch-up; does nothing if the signals job already ran
        result.update(crawl_main(run_ts, full, tenders, sig))
    return result


def crawl_main(run_ts, full=False, tenders=None, sig=None):
    res = _get(SEARCH_URL)
    if not res.ok:
        raise RuntimeError("GOV.UK search API HTTP %s" % res.status_code)
    listing = res.json()

    prev_data = store.get_json("cases")
    prev_map = {c["slug"]: c for c in (prev_data or {}).get("cases", [])}

    cases, todo = [], []
    for item in listing.get("results") or []:
        slug = item["link"].rsplit("/", 1)[-1]
        prev = prev_map.get(slug)
        if full or not prev or (prev.get("public_timestamp") or "") != (item.get("public_timestamp") or ""):
            todo.append(item)
        else:
            cases.append({**prev, "sub_category": pretty_sub(prev.get("sub_category")),
                          "source": prev.get("source") or SOURCE_FTT, "is_new": False, "changed_fields": []})

    cap = min(CONFIG["DETAIL_CAP"], 200)
    skipped = 0
    for item in todo[:cap]:
        slug = item["link"].rsplit("/", 1)[-1]
        try:
            r = _get("https://www.gov.uk/api/content" + item["link"])
            if not r.ok:
                raise RuntimeError("HTTP %s" % r.status_code)
            cases.append(build_case(item, r.json(), prev_map.get(slug), run_ts))
        except Exception:
            prev = prev_map.get(slug)
            if prev:
                cases.append({**prev, "source": prev.get("source") or SOURCE_FTT, "is_new": False, "changed_fields": []})
            skipped += 1
    skipped += max(0, len(todo) - cap)

    ut = crawl_upper_tribunal(prev_map, run_ts)
    cases += ut["cases"]
    skipped += ut["skipped"]

    cases.sort(key=lambda c: _neg_str(c.get("public_timestamp") or ""))
    alerts = compute_alerts(cases, prev_map)
    is_baseline = not prev_data

    data = {
        "generated_at": run_ts, "source": LISTING_URL, "case_count": len(cases),
        "new_in_this_run": [] if is_baseline else [c["slug"] for c in alerts["newCases"]],
        "updated_in_this_run": [c["slug"] for c in alerts["updated"]],
        "cases": cases,
    }
    store.put_json("cases", data)

    log = store.get_json("changelog", []) or []
    log.append({"run": run_ts, "total": len(cases),
                "new_cases": (["baseline import of %d cases" % len(cases)] if is_baseline
                              else [c["slug"] for c in alerts["newCases"]]),
                "updated_cases": [c["slug"] for c in alerts["updated"]], "skipped": skipped})
    store.put_json("changelog", log[-90:])

    if tenders is None:   # written by the tenders job
        fts = store.get_json("fts_projects") or {}
        tenders = {"tenders": store.get_json("tenders") or {"leads": [], "new": []},
                   "infra": store.get_json("corp_infra") or {"leads": [], "new": []},
                   "prospects": store.get_json("prospects") or {"leads": [], "new": []},
                   "london": fts.get("london") or [], "uk": fts.get("uk") or []}
    if sig is None:       # written by the signals job
        sig = {k: store.get_json(k) or {"items": [], "new": []} for k in SIGNAL_DATASETS}
    floods = crawl_floods(run_ts)
    fires = crawl_fires(run_ts)
    hq = _crawl_moves("hq", run_ts, GNEWS_HQ_QUERY, False, tenders["london"])
    ukm = _crawl_moves("ukmoves", run_ts, GNEWS_UK_QUERY, True, tenders["uk"])
    auto_log = store.get_json("autoassign") or {}
    auto_runs = (auto_log.get("runs") or []) if auto_log.get("day") == run_ts[:10] else []

    email_result = "skipped"
    corp_alerts = (len(tenders["infra"].get("new", [])) + len(tenders["prospects"].get("new", []))
                   + hq["projects_new"] + hq["news_new"] + ukm["projects_new"] + ukm["news_new"])
    has_alerts = (len(alerts["newCases"]) or len(alerts["newSignals"]) or len(alerts["updated"])
                  or len(floods.get("new", [])) + len(floods.get("escalated", []))
                  or len(tenders["tenders"].get("new", [])) or corp_alerts
                  or len(fires.get("new", []))
                  or sum(len((v or {}).get("new", [])) for v in sig.values()))
    if CONFIG["SENDGRID_API_KEY"] and not is_baseline and (CONFIG["EMAIL_MODE"] == "always" or has_alerts):
        import emailer
        email_result = emailer.send_digest(data, alerts, floods, tenders,
                                            {"hq": hq, "uk": ukm}, fires, sig, auto_runs)

    # Refresh the active salespersons list and notify assignees of changed leads.
    try:
        import allocations
        allocations.get_salespersons(refresh=True)
        alloc_result = {} if is_baseline else allocations.notify_updates()
    except Exception as e:  # noqa: BLE001
        alloc_result = {"error": str(e)}

    return {
        "total": len(cases), "ut_fetched": ut["fetched"],
        "allocations": alloc_result,
        "ut_error": ut.get("error"),
        "floods_count": floods.get("count", 0), "floods_new": len(floods.get("new", [])),
        "floods_error": floods.get("error"),
        "fires_count": fires.get("count", 0), "fires_new": len(fires.get("new", [])),
        "news_errors": [e for e in (fires.get("news_error"), hq.get("news_error") and "London: " + hq["news_error"],
                                    ukm.get("news_error") and "UK: " + ukm["news_error"]) if e],
        "hq_news": hq["news_count"], "hq_projects": hq["projects_count"],
        "uk_news": ukm["news_count"], "uk_projects": ukm["projects_count"],
        "skipped": skipped, "new_cases": len(alerts["newCases"]),
        "new_signals": len(alerts["newSignals"]), "updated": len(alerts["updated"]),
        "email": email_result, "baseline": is_baseline,
    }
