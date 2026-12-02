"""Offline unit checks for the ported builders/parsers (no network, no NDB)."""
import sys
import types
import contextlib

# Stub the NDB-backed store with an in-memory dict so crawler imports cleanly.
_mem = {}
_store = types.ModuleType("store")
_store.get_json = lambda n, d=None: _mem.get(n, d)
_store.put_json = lambda n, o: _mem.__setitem__(n, o)
_store.context = lambda: contextlib.nullcontext()
sys.modules["store"] = _store

import crawler  # noqa: E402

fails = 0


def check(cond, label):
    global fails
    print(("  PASS " if cond else "  FAIL ") + label)
    if not cond:
        fails += 1


print("Floods")
fl = crawler.build_flood_lead({"floodAreaID": "X1", "severityLevel": 2, "severity": "Flood Warning",
                               "description": "River Aire at Leeds", "message": "Flooding is expected",
                               "floodArea": {"county": "West Yorkshire", "riverOrSea": "River Aire"}}, None, "T")
check(fl["severity_level"] == 2 and fl["area"] == "River Aire at Leeds" and fl["is_new"], "flood lead built")

print("Tenders")
acc = {"id": "t1", "tag": ["tender"], "date": "2026-08-01",
       "tender": {"title": "Provision of temporary accommodation for homeless households",
                  "description": "supported accommodation framework", "status": "active"},
       "parties": [{"roles": ["buyer"], "name": "A Council", "address": {"locality": "Leeds"}}]}
non = {"id": "t2", "tag": ["tender"], "tender": {"title": "Payroll software", "description": "HR system"},
       "parties": [{"roles": ["buyer"], "name": "B Council"}]}
lt = crawler.build_tender_lead(acc, None, "T")
check(lt and "temporary accommodation" in lt["matched"]["keywords"], "accommodation tender matched, verbatim keyword")
check(crawler.build_tender_lead(non, None, "T") is None, "non-accommodation tender dropped")

print("Infra wins")
big = {"id": "i1", "tag": ["award", "contract"], "date": "2026-08-01",
       "parties": [{"roles": ["buyer"], "name": "National Highways", "address": {"locality": "Birmingham"}},
                   {"roles": ["supplier"], "name": "Balfour Beatty Ltd"}],
       "tender": {"title": "A66 Upgrade", "mainProcurementCategory": "works"},
       "awards": [{"items": [{"additionalClassifications": [{"scheme": "CPV", "id": "45233100"}]}]}],
       "contracts": [{"value": {"amount": 450000000, "currency": "GBP"}}]}
small = {**big, "id": "i2", "contracts": [{"value": {"amount": 50000, "currency": "GBP"}}],
         "tender": {"title": "x", "mainProcurementCategory": "services"}, "awards": []}
w = crawler.build_infra_win(big, None, "T")
check(w and w["value_amount"] == 450000000 and "Balfour Beatty Ltd" in w["suppliers"], "large works award captured")
check(crawler.build_infra_win(small, None, "T") is None, "small/non-infra award dropped")

print("London / UK projects")
lon = {"id": "L1", "tag": ["award"],
       "parties": [{"roles": ["buyer"], "name": "TfL", "address": {"region": "UKI31", "locality": "London"}},
                   {"roles": ["supplier"], "name": "Costain Ltd"}],
       "tender": {"title": "Depot works", "mainProcurementCategory": "works"},
       "contracts": [{"value": {"amount": 8000000, "currency": "GBP"}}]}
leeds = {**lon, "id": "L2", "parties": [{"roles": ["buyer"], "name": "Leeds CC", "address": {"region": "UKE42", "locality": "Leeds"}},
                                        {"roles": ["supplier"], "name": "Some Builder Ltd"}]}
check(crawler._is_london_award(lon) and not crawler._is_london_award(leeds), "London detection by UKI region")
check(crawler.build_londonproject(lon, None, "T")["value_amount"] == 8000000 if hasattr(crawler, "build_londonproject") else crawler._build_area_project(lon, None, "T", True)["value_amount"] == 8000000, "London project ≥ £1m captured")
check(crawler._build_area_project(lon, None, "T", False) is None, "London award excluded from UK board")
check(crawler._build_area_project(leeds, None, "T", False)["buyer"] == "Leeds CC", "non-London award kept for UK board")

print("Roster matching")
idx = crawler.build_roster_index([{"account": "Balfour Beatty", "owner": "Sharon"},
                                  {"account": "Morgan Sindall", "owner": "Emily"},
                                  {"account": "Tiny Co", "owner": "Sam"}])
check(crawler.match_roster(idx, "Balfour Beatty PLC")["rec"]["owner"] == "Sharon", "exact winner matched")
check(crawler.match_roster(idx, "Morgan Sindall Infrastructure Limited")["match_type"] == "partial", "multi-token partial match")
check(crawler.match_roster(idx, "Completely Different Ltd") is None, "unrelated winner not matched")

print("Roster CSV")
csv_txt = ('Account Name,Account Owner,Website\n'
           'Balfour Beatty,Sharon Baker,"<a href=""x"" title=""https://www.balfourbeatty.com/ (New Window)"">'
           'https://www.balfourbeatty.com/</a>"\nPetrofac,Sabir Potts,http://petrofac.com/\n'
           'Petrofac,Sabir Potts,http://petrofac.com/\n,Nobody,\n')
accts = crawler.parse_roster_csv(csv_txt)
check(len(accts) == 2, "CSV dedup + blank-account drop")
check(accts[0]["domain"] == "balfourbeatty.com", "domain from Salesforce anchor")

print("Buyer × roster matching")
_bidx = crawler.build_roster_index([{"account": "London Borough of Camden", "owner": "Priya Shah"},
                                    {"account": "Newham Council", "owner": "Tom Reed"}])
_bm = crawler.buyer_match(_bidx, "London Borough of Camden")
check(_bm and _bm["buyer_owner"] == "Priya Shah" and _bm["buyer_match_type"] == "exact", "buyer (council) matched to Salesforce owner")
check(crawler.buyer_match(_bidx, "Some Random Ltd") is None, "non-roster buyer not matched")

print("GNews parse")
gj = '{"articles":[{"title":"Acme opens Manchester office","url":"https://bbc.co.uk/m","publishedAt":"2026-08-03T09:00:00Z","source":{"name":"BBC","url":"https://bbc.co.uk"}},{"title":"Foo relocates London HQ","url":"https://sky.com/l","publishedAt":"2026-08-02T09:00:00Z","source":{"name":"Sky"}}]}'
allnews = crawler.parse_gnews(gj, False)
uknews = crawler.parse_gnews(gj, True)
check(len(allnews) == 2 and allnews[0]["publisher"] == "BBC", "gnews parsed + source name")
check(len(uknews) == 1 and "london" not in uknews[0]["title"].lower(), "London-titled news filtered when excludeLondon")
check(crawler.parse_gnews("Unauthorized", False) == [], "non-JSON payload handled safely")

print("Tribunal case build")
c = crawler.build_case({"link": "/x/one-brayford", "public_timestamp": "2026-06-16", "title": "One The Brayford"},
                       {"title": "One The Brayford LN1", "details": {"metadata": {
                           "tribunal_decision_sub_category": "remediation-contribution-order",
                           "tribunal_decision_decision_date": "2026-06-15",
                           "hidden_indexable_content": "a decant of the building took place; temporary accommodation"},
                           "body": "<p>owing to the prohibition notice</p>", "attachments": []}}, None, "T")
check(c["decant"]["status"] == crawler.STATUS["DECANT"], "decant status from verbatim text")
check(c["sub_category"] == "Remediation contribution order", "sub-category mapped")
check(c["priority"]["value"] == "Very High", "Brayford priority from baseline report")

print("Lead allocation")
_mem.clear()
import allocations  # noqa: E402
# stub the salespersons API fetch (no network in tests)
allocations.fetch_salespersons = lambda: (_store.put_json(
    "salespersons", {"people": [{"name": "Asha Rao", "email": "asha@thesqua.re"}]}) or
    [{"name": "Asha Rao", "email": "asha@thesqua.re"}])
_store.put_json("tenders", {"leads": [{"id": "t1", "title": "Temp accommodation", "value_amount": 100}]})
rec = allocations.allocate("tenders", "t1", "Temp accommodation", "Asha Rao", "asha@thesqua.re")
check(rec["email"] == "asha@thesqua.re" and rec["signature"], "allocation stored with a signature")
check(allocations.public_map()["tenders::t1"]["name"] == "Asha Rao", "public_map exposes assignee")

_sent = []
_assigned = []
_em = types.ModuleType("emailer")
_em.send_lead_update = lambda email, name, board, lead: (_sent.append((email, board, lead.get("id"))) or "sent")
_em.send_assignment = lambda email, name, board, title, by="": (_assigned.append((email, title, by)) or "sent")
sys.modules["emailer"] = _em
# assigning a lead emails the assignee immediately
allocations.allocate("tenders", "t1", "Temp accommodation", "Asha Rao", "asha@thesqua.re", "Bea Lin")
check(_assigned and _assigned[-1][0] == "asha@thesqua.re" and _assigned[-1][2] == "Bea Lin",
      "assignment sends an immediate email to the assignee")
check(allocations.notify_updates()["notified"] == 0, "no notify when lead unchanged")
_store.put_json("tenders", {"leads": [{"id": "t1", "title": "Temp accommodation", "value_amount": 250}]})
r = allocations.notify_updates()
check(r["notified"] == 1 and _sent and _sent[-1][0] == "asha@thesqua.re", "assignee notified on lead change")
check(allocations.notify_updates()["notified"] == 0, "signature updated → no repeat notify")

print("Stages + comments")
allocations.set_stage("tenders", "t1", "Temp accommodation", "Qualified", "Asha Rao")
check(allocations.get_allocations()["tenders::t1"]["stage"] == "Qualified", "stage set")
try:
    allocations.set_stage("tenders", "t1", "", "Bogus", "x")
    _bad = True
except ValueError:
    _bad = False
check(not _bad, "invalid stage rejected")
_fu = allocations.add_followup("tenders", "t1", "Temp accommodation", "Call the buyer for the brief", "Asha Rao", "2026-09-10")
_c = allocations.get_allocations()["tenders::t1"]["followups"]
check(len(_c) == 1 and _c[0]["by"] == "Asha Rao" and _c[0]["ts"] and _c[0]["due"] == "2026-09-10" and _c[0]["done"] is False,
      "follow-up logged with author, timestamp, due date, open status")
allocations.toggle_followup("tenders", "t1", _fu["id"], True, "Asha Rao")
check(allocations.get_allocations()["tenders::t1"]["followups"][0]["done"] is True and
      allocations.get_allocations()["tenders::t1"]["followups"][0]["done_ts"], "follow-up marked done with timestamp")
_pt = allocations.public_tracking()["tenders::t1"]
check(_pt["stage"] == "Qualified" and _pt["followups"] and "signature" not in _pt, "public_tracking exposes stage+followups, hides signature")

# a follow-up on an UNASSIGNED lead creates a record but never emails
_sent.clear()
allocations.add_followup("floods", "F9", "Some area", "Check severity next week", "Bea Lin")
check("floods::F9" in allocations.get_allocations() and not allocations.get_allocations()["floods::F9"]["email"],
      "follow-up creates untracked/unassigned record")
check(allocations.notify_updates()["notified"] == 0 and not _sent, "unassigned records are never emailed")

# legacy 'comments' records migrate to follow-ups on read
allocations.store.put_json("allocations", {**allocations.get_allocations(),
    "tenders::legacy": {"board": "tenders", "lead_id": "legacy", "title": "old", "name": "", "email": "",
                        "stage": "New", "comments": [{"ts": "2026-01-01T00:00:00Z", "by": "X", "text": "old note"}]}})
_mig = allocations.public_tracking()["tenders::legacy"]
check(_mig["followups"] and _mig["followups"][0]["text"] == "old note" and _mig["followups"][0]["done"] is False,
      "legacy comments migrate to follow-ups")

allocations.unallocate("tenders", "t1")
check(allocations.get_allocations()["tenders::t1"]["stage"] == "Qualified", "unassign keeps a worked lead (has stage/follow-ups)")
check(not allocations.get_allocations()["tenders::t1"]["email"], "unassign clears the assignee")
check(allocations._signature({"id": "x", "is_new": True}) == allocations._signature({"id": "x", "is_new": False}),
      "signature ignores volatile is_new flag")

print("Fires")
check(len(crawler.GNEWS_FIRE_QUERY) <= 200 and len(crawler.GNEWS_STRUCTURAL_QUERY) <= 200
      and len(crawler.GNEWS_EVICTION_QUERY) <= 200
      and len(crawler.GNEWS_HQ_QUERY) <= 200 and len(crawler.GNEWS_UK_QUERY) <= 200,
      "all GNews queries within the 200-char limit")
_evic = crawler.add_manual_fire("Co-living closure", "North Acton", "40", "30 days notice", "", "Sabir", "eviction")
check(_evic["cause"] == "eviction", "eviction cause accepted on manual incidents")
_mem.pop("fires", None)
fdoc = crawler.crawl_fires("T")   # no GNews key in tests → news empty, no crash
check(fdoc["count"] == 0 and fdoc["items"] == [], "crawl_fires runs with no key (empty)")
fi = crawler.add_manual_fire("Neutron Towers", "London E14", "50+", "Client NAG called Sunday night", "https://ex/x", "Sabir Potts")
check(fi["kind"] == "manual" and fi["id"].startswith("m_") and fi["added_by"] == "Sabir Potts", "manual fire incident logged with author")
_fdoc = _store.get_json("fires")
check(_fdoc["count"] == 1 and _fdoc["items"][0]["title"] == "Neutron Towers", "manual incident stored in fires dataset")
crawler.crawl_fires("T2")   # a later crawl must preserve manual incidents
check(_store.get_json("fires")["manual_count"] == 1, "crawl preserves manually-logged incidents")
allocations.set_stage("fires", fi["id"], "Neutron Towers", "Qualified", "Sabir Potts")
check(allocations.get_allocations()["fires::" + fi["id"]]["stage"] == "Qualified", "fire lead is trackable in the pipeline (stage set)")
check(allocations._find_lead("fires", fi["id"]) is not None, "fire lead resolvable by allocations._find_lead")
# remove a manual incident (fixes mis-logged / test entries)
check(crawler.remove_manual_fire(fi["id"]) is True, "manual incident removed by id")
check(all(it["id"] != fi["id"] for it in _store.get_json("fires")["items"]), "removed incident gone from dataset")
check(crawler.remove_manual_fire("nope") is False, "removing an unknown id is a no-op")

# a manual incident is flagged "new" only for the first crawl after it was logged (for the daily digest)
_store.put_json("fires", {"generated_at": "2026-09-22T06:00:00Z", "items": [
    {"id": "m_x", "kind": "manual", "title": "X Tower", "added_at": "2026-09-22T07:00:00Z", "is_new": True}]})
_d1 = crawler.crawl_fires("2026-09-22T08:00:00Z")
check("m_x" in _d1["new"], "newly-logged incident is flagged new for the next digest")
_d2 = crawler.crawl_fires("2026-09-22T09:00:00Z")
check("m_x" not in _d2["new"], "incident is not re-flagged as new on later crawls")

print("Data hygiene: retention, stages, stricter matching, news resilience")
from datetime import datetime as _dt, timedelta as _td, timezone as _tz
_NOW = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
_ago = lambda d: (_dt.now(_tz.utc) - _td(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")
_fut = (_dt.now(_tz.utc) + _td(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
check(crawler.normalize_tender_stage({"stage": "Open tender", "deadline": _ago(3)}, _NOW) == "Closed", "open tender past deadline -> Closed")
check(crawler.normalize_tender_stage({"stage": "active"}, _NOW) == "Open tender", "raw 'active' -> Open tender")
check(crawler.normalize_tender_stage({"stage": "complete"}, _NOW) == "Awarded", "raw 'complete' -> Awarded")
check(crawler.normalize_tender_stage({"stage": ""}, _NOW) == "Other", "blank stage -> Other")
check(not crawler.is_tender_relevant({"matched": {"keywords": [], "cpv": ["70000000 Real estate services"]}}), "real-estate CPV alone is not accommodation")
check(crawler.is_tender_relevant({"matched": {"keywords": [], "cpv": ["55110000 Hotel accommodation services"]}}), "hotel CPV qualifies")

_mk = lambda i, **kw: {"id": i, "title": i, "stage": "Awarded", "published": _ago(5), "first_seen": _ago(5),
                       "matched": {"keywords": ["temporary accommodation"], "cpv": []}, **kw}
_mem.clear()
_mem["tenders"] = {"leads": [_mk("recent"), _mk("old", published=_ago(120), first_seen=_ago(120)),
                             _mk("old-open", stage="Open tender", deadline=_fut, published=_ago(120)),
                             _mk("old-tracked", published=_ago(200)),
                             _mk("noise", matched={"keywords": [], "cpv": ["70000000 Real estate services"]})]}
_mem["allocations"] = {"tenders::old-tracked": {"stage": "Contacted"}}
_orig_get = crawler._get
class _R:
    ok, status_code, text = True, 200, ""
    def json(self): return {"releases": [], "links": {}}
crawler._get = lambda *a, **k: _R()
_tout = crawler.crawl_tenders(_NOW)
check(sorted(l["id"] for l in _tout["tenders"]["leads"]) == ["old-open", "old-tracked", "recent"], "tenders: stale + CPV-only noise pruned, open/recent/tracked kept")

_idx = crawler.build_roster_index([{"account": "The London Clinic", "owner": "A"}, {"account": "First Port", "owner": "B"},
                                   {"account": "Turner and Townsend", "owner": "E"}, {"account": "Diversity Travel / DGI Travel", "owner": "G"},
                                   {"account": "Bristol City FC", "owner": "I"}, {"account": "Radis Community Care", "owner": "H"}])
check(crawler.match_roster(_idx, "London Autism Clinic Ltd") is None, "scattered-word match rejected")
check(crawler.match_roster(_idx, "FIRST PORT FOR SOCIAL ENTREPRENEURS LIMITED") is None, "charity sharing a name rejected")
check(crawler.match_roster(_idx, "City of Bristol College") is None, "word-order lookalike rejected")
check(crawler.match_roster(_idx, "TURNER & TOWNSEND PROJECT MANAGEMENT LIMITED")["rec"]["owner"] == "E", "account subsidiary still matches")
check(crawler.match_roster(_idx, "DGI Travel Ltd")["rec"]["owner"] == "G", "'A / B' account alias matched")
check(crawler.match_roster(_idx, "GP Homecare Limited t/a Radis Community Care")["rec"]["owner"] == "H", "trading-as name matched")

_mem.clear()
_mem["roster"] = {"accounts": [{"account": "The London Clinic", "owner": "A"}, {"account": "Turner and Townsend", "owner": "E"}]}
_mem["prospects"] = {"leads": [
    {"id": "p1", "account": "The London Clinic", "matched_supplier": "London Autism Clinic Ltd", "date": _ago(3)},
    {"id": "p2", "account": "Turner and Townsend", "matched_supplier": "Turner & Townsend Project Management Limited", "date": _ago(3),
     "contract_title": "A66 highway works", "category": "works"},
    {"id": "p3", "account": "Turner and Townsend", "matched_supplier": "Turner & Townsend Ltd", "date": _ago(100)}]}
_pout = crawler.crawl_tenders(_NOW)
check([l["id"] for l in _pout["prospects"]["leads"]] == ["p2"], "prospects: false match + stale dropped on re-check")
crawler._get = _orig_get

_m = crawler.merge_news([{"title": "A", "pubDate": _NOW[:10]}],
                        [{"title": "B", "pubDate": _ago(5)[:10]}, {"title": "C", "pubDate": _ago(40)[:10]}], _NOW, lambda n: n["title"])
check([n["title"] for n in _m] == ["A", "B"], "news kept for 21 days, older dropped")

_mem.clear()
_mem["hq"] = {"news": [{"title": "Acme opens London office", "link": "u", "pubDate": _ago(2)[:10]}],
              "projects": [{"id": "keep", "date": _ago(10)}, {"id": "stale", "date": _ago(100)}]}
crawler.CONFIG["GNEWS_API_KEY"] = "k"
crawler._fetch_news = lambda *a, **k: None          # simulate a failed GNews call
_h = crawler._crawl_moves("hq", _NOW, "q", False, [{"id": "today", "date": _NOW}])
check(_h["news_count"] == 1 and _h.get("news_error"), "GNews failure keeps earlier news + flags it")
check(str(_h["news"][0].get("id", "")).startswith("n_"), "corporate news gets a stable id (assignable)")
check(sorted(p["id"] for p in _h["projects"]) == ["keep", "today"], "projects carried over within window, stale dropped")
crawler.CONFIG["GNEWS_API_KEY"] = ""

print("New signal sources")
import signals as sig  # noqa: E402
crawler._TENDER_SLEEP = False


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status_code, self.ok = body, status, status < 400
        self.text = body if isinstance(body, str) else __import__("json").dumps(body)

    def json(self):
        return __import__("json").loads(self.text)


_lt = crawler.build_tender_lead({"id": "s1", "tag": ["tender"], "tender": {"title": "Provision of staff accommodation for NHS nurses"},
                                 "parties": [{"roles": ["buyer"], "name": "NHS Trust"}]}, None, _NOW)
check(_lt and "staff accommodation" in _lt["matched"]["keywords"], "new tender keyword (staff accommodation) matched")

_head = "Organisation Name,Town/City,County,Type & Rating,Route\n"
_csv1 = _head + "Old Co Ltd,Leeds,,Worker (A rating),Skilled Worker\n"
_csv2 = (_csv1 + "Globex Inc UK Ltd,London,,Worker (A rating),Global Business Mobility: Senior or Specialist Worker\n"
         + "Tiny Cafe Ltd,Bath,,Worker (A rating),Skilled Worker\n" + "Balfour Beatty Plc,London,,Worker (A rating),Skilled Worker\n")
_sp = {"csv": _csv1, "url": "https://assets.publishing.service.gov.uk/media/1/r1.csv"}
sig._get = lambda url, headers=None, timeout=30: _Resp('{"u":"%s"}' % _sp["url"]) if "api/content" in url else _Resp(_sp["csv"])
_mem.clear()
_ridx = crawler.build_roster_index([{"account": "Balfour Beatty", "owner": "Sharon Baker"}])
_s1 = sig.crawl_sponsors(_NOW, _ridx)
check(_s1["baseline"] and not _s1["items"], "sponsors: first run is a silent baseline")
_sp.update(csv=_csv2, url="https://assets.publishing.service.gov.uk/media/2/r2.csv")
_s2 = sig.crawl_sponsors(_NOW, _ridx)
check(sorted(i["org"] for i in _s2["items"]) == ["Balfour Beatty Plc", "Globex Inc UK Ltd"], "sponsors: relocation route + your account kept, plain new sponsor dropped")

_gla = {"html": '<a href="/media/111091/download">x</a>'}
sig._get = lambda url, headers=None, timeout=30: _Resp(_gla["html"])
_r1 = sig.crawl_regen(_NOW, crawler.build_roster_index([{"account": "Peabody", "owner": "Emily"}]))
check(len(_r1["items"]) == len(sig.GLA_REGEN_SEED["rows"]) and next(i for i in _r1["items"] if i["estate"] == "Lesnes")["buyer_owner"] == "Emily",
      "regeneration schemes loaded + landlord matched to owner")
_gla["html"] += '<a href="/media/999/download">new</a>'
check(sig.crawl_regen(_NOW)["list_changed"], "newer GLA list detected")

_ents = {"e": [{"entity": 1, "reference": "EN1", "name": "Big Solar", "infrastructure-project-decision": "Examination"},
               {"entity": 2, "reference": "TR2", "name": "Test case", "infrastructure-project-decision": "Decided"}]}
sig._get = lambda url, headers=None, timeout=30: _Resp({"entities": _ents["e"]})
_n1 = sig.crawl_nsip(_NOW)
check(len(_n1["items"]) == 1 and not _n1["new"], "NSIPs loaded, test entries dropped, nothing new first run")
_ents["e"] = [{**_ents["e"][0], "infrastructure-project-decision": "Decided"}]
check(sig.crawl_nsip(_NOW)["new"] == ["ns_EN1"], "NSIP stage change to Decided flagged")

_rss = ("<rss><item><title>Amber warning of wind affecting Wales</title><link>https://m/1</link><description>d</description></item>"
        "<item><title>Yellow warning of fog affecting London</title></item>"
        "<item><title>Red warning of rain affecting Scotland</title><description>homes</description></item></rss>")
sig._get = lambda url, headers=None, timeout=30: _Resp(_rss)
_w = sig.crawl_weather(_NOW)
check(len(_w["items"]) == 2 and _w["items"][0]["colour"] == "red", "weather: fog dropped, red first")

crawler.CONFIG["GNEWS_API_KEY"] = "k"
sig.CONFIG["GNEWS_API_KEY"] = "k"
sig._fetch_news = lambda q, ex, key: [{"title": "Netflix begins filming in Manchester", "link": "https://n/1", "pubDate": _NOW[:10]}]
check(sig.crawl_events(_NOW)["items"][0]["kind"] == "film", "film/TV production news captured")
_q, _used = sig.pack_account_queries(["Company Number %d" % i for i in range(40)], 3)
check(len(_q) == 3 and all(len(" OR ".join('"%s"' % n for n in q)) <= 195 for q in _q), "account names packed into short queries")
sig._fetch_news = lambda q, ex, key: [{"title": "Deloitte opens new Leeds office, creating 500 jobs", "link": "https://a/1", "pubDate": _NOW[:10]},
                                      {"title": "Capgemini share price falls", "link": "https://a/2", "pubDate": _NOW[:10]}]
_mem.pop("acctnews", None)
_an = sig.crawl_account_news(_NOW, [{"account": "Deloitte", "owner": "Maninder"}, {"account": "Capgemini", "owner": "Sabir"}])
check(len(_an["items"]) == 1 and _an["items"][0]["owner"] == "Maninder" and _an["items"][0]["move"], "account news: only articles naming the account and about moves/wins")
crawler.CONFIG["GNEWS_API_KEY"] = ""
sig.CONFIG["GNEWS_API_KEY"] = ""

sig.CONFIG["COMPANIES_HOUSE_API_KEY"] = "key"
_office = {"a": {"address_line_1": "1 Old Street", "postal_code": "EC1 1AA"}}
sig._get = lambda url, headers=None, timeout=30: (_Resp({"items": [{"title": "DELOITTE LLP", "company_number": "OC1", "company_status": "active", "address": _office["a"]}]})
                                                  if "/search/companies" in url else _Resp({"registered_office_address": _office["a"]}))
_mem.pop("chmoves", None); _mem.pop("ch_state", None)
check(sig.crawl_companies_house(_NOW, [{"account": "Deloitte", "owner": "M"}])["items"] == [], "Companies House: first check records the office")
_office["a"] = {"address_line_1": "2 New Square", "postal_code": "M1 1AA", "locality": "Manchester"}
_c2 = sig.crawl_companies_house(_NOW, [{"account": "Deloitte", "owner": "M"}])
check(len(_c2["items"]) == 1 and "Manchester" in _c2["items"][0]["new_address"], "registered-office change becomes a lead")
sig.CONFIG["COMPANIES_HOUSE_API_KEY"] = ""

_urls = []


def _fts_get(url, headers=None, timeout=30):
    _urls.append(url)
    return _Resp({"releases": [], "links": {"next": "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?cursor=2"} if len(_urls) == 1 else {}})
_mem.clear()
crawler._get = _fts_get
_save_max = crawler.TENDER_MAX_PAGES
crawler.TENDER_MAX_PAGES = 1
_tw = crawler.crawl_tenders(_NOW)
check("updatedFrom=" in _urls[0] and "updatedTo=" in _urls[0] and not _tw["tenders"]["window"]["complete"], "tenders: date window, incomplete when page cap hit")
crawler.TENDER_MAX_PAGES = 5
crawler.crawl_tenders(_NOW)
check("cursor=2" in _urls[1] and not (_mem.get("fts_state") or {}).get("resume_url"), "tenders: next crawl resumes the window, then closes it")
crawler.TENDER_MAX_PAGES = _save_max
crawler._get = _orig_get

import importlib.util as _ilu  # noqa: E402
_spec = _ilu.spec_from_file_location("emailer_real", __file__.replace("test_local.py", "emailer.py"))
_emr = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_emr)
_html = _emr.build_html({"case_count": 0}, {"newCases": [], "newSignals": [], "updated": []}, {},
                           {"tenders": {}, "infra": {}, "prospects": {}}, {}, {}, {"sponsors": _s2, "regen": {"list_changed": True}, "nsip": {}})
check("Globex" in _html and "newer estate regeneration list" in _html, "digest email lists new signal sources")

print("News noise, NSIP relevance, auto-assign")
check(sig.is_sports_noise("AFC Bournemouth player ratings in 2-1 win at Fulham") and not sig.is_sports_noise("UK to host first World Cup since 1966"),
      "match reports dropped, hosting news kept")
check(sig.acct_move("AbbVie opens new Oxford research centre") and not sig.acct_move("Qantas to cut 850 jobs and outsource work to India"),
      "office move needs UK growth, not cuts or moves abroad")
check(sig.nsip_relevant({"stage": "examination"}, "2026-12-02T00:00:00Z") and sig.nsip_relevant({"stage": "post-decision", "start_date": "2025-04-08"}, "2026-12-02T00:00:00Z")
      and not sig.nsip_relevant({"stage": "pre-application"}, "2026-12-02T00:00:00Z") and not sig.nsip_relevant({"stage": "post-decision", "start_date": "2014-01-01"}, "2026-12-02T00:00:00Z"),
      "NSIPs: in-process and recently consented shown, pre-application and long-built hidden")
_people = [{"name": "Maninder Sawhney", "email": "m@x"}, {"name": "Sharon A Baker", "email": "s@x"}, {"name": "veenam Churitter", "email": "v@x"}]
check(allocations.person_for("Sharon Baker", _people)["email"] == "s@x" and allocations.person_for("Veenam Churitter", _people)["email"] == "v@x"
      and allocations.person_for("Nobody", _people) is None, "owner names matched to salespeople")
_mem.clear()
_mem["salespersons"] = {"people": _people}
_mem["prospects"] = {"new": ["p1", "p2"], "leads": [
    {"id": "p1", "account": "Deloitte", "owner": "Maninder Sawhney", "contract_title": "Audit panel", "buyer": "HMRC", "value_amount": 2000000},
    {"id": "p2", "account": "Ghost", "owner": "Nobody Here", "contract_title": "x"},
    {"id": "p3", "account": "Capita", "owner": "Maninder Sawhney", "contract_title": "Old win"}]}
_mem["acctnews"] = {"new": ["a1"], "items": [{"id": "a1", "account": "Wates", "owner": "Sharon Baker", "title": "Wates hiring in Leeds"}]}
_mem["allocations"] = {"tenders::t9": {"board": "tenders", "lead_id": "t9", "auto": True, "stage": "Assigned", "followups": [],
                                       "allocated_at": "2026-01-01T00:00:00Z", "email": "m@x"}}
_sent_auto = []
_em.send_auto_assignment = lambda person, leads, backfill=False: (_sent_auto.append((person["email"], len(leads), backfill)), "sent")[1]
_aa = allocations.auto_assign("2026-12-02T07:20:00Z")
_al = allocations.get_allocations()
check(_aa["assigned"] == 2 and _al["accounts::deloitte"]["email"] == "m@x" and _al["accounts::wates"]["email"] == "s@x"
      and _al["accounts::deloitte"]["auto"] and _al["accounts::deloitte"]["title"] == "Deloitte" and "prospects::p1" not in _al,
      "new account activity assigned to the owner as one lead per account")
check("accounts::capita" not in _al and _aa["unmatched"] == [{"owner": "Nobody Here", "count": 1}], "old leads skipped, unknown owner reported")
check(sorted(_sent_auto) == [("m@x", 1, False), ("s@x", 1, False)], "one email per owner")
check("tenders::t9" not in _al and _aa["expired"] == 1, "untouched auto-assignments expire after 60 days")
check(crawler._worked({"auto": True, "stage": "Contacted"}) and not crawler._worked({"auto": True, "stage": "Assigned"}), "only touched leads count as worked")
_al.pop("accounts::wates"); _mem["allocations"] = _al
check(allocations.auto_assign("2026-12-02T07:40:00Z")["assigned"] == 0 and "accounts::wates" not in allocations.get_allocations(), "re-runs don't re-assign (unassigning sticks)")
check(allocations.auto_assign("2026-12-02T08:00:00Z", dry=True, backfill=True)["assigned"] == 1 and "accounts::capita" not in allocations.get_allocations(), "dry backfill previews only")
check(allocations.auto_assign("2026-12-02T08:00:00Z", backfill=True)["assigned"] == 1 and _sent_auto[-1] == ("m@x", 1, True)
      and allocations.get_allocations()["accounts::capita"]["email"] == "m@x", "backfill assigns existing account leads")
# a second action on an owned account notifies its owner; an older per-action record is folded into the account
_mem["prospects"]["new"] = ["p5"]
_mem["prospects"]["leads"].append({"id": "p5", "account": "Deloitte", "owner": "Maninder Sawhney", "contract_title": "Rail works"})
_mem["acctnews"] = {"new": [], "items": [{"id": "a7", "account": "Burges Salmon LLP", "owner": "Sabir Potts", "title": "Burges Salmon opens Leeds office"}]}
_al = allocations.get_allocations()
_al["acctnews::a7"] = {"board": "acctnews", "lead_id": "a7", "name": "Emily Marsh", "email": "e@x", "stage": "Contacted", "followups": [{"id": "f", "text": "call"}]}
_mem["allocations"] = _al
_upd = allocations.auto_assign("2026-12-03T07:20:00Z")
_al = allocations.get_allocations()
check(_upd["updates"] == 1 and _upd["assigned"] == 0 and _sent_auto[-1] == ("m@x", 1, False), "new activity on an owned account goes to its owner, no reassignment")
check(_upd["folded"] == 1 and "acctnews::a7" not in _al and _al["accounts::burges salmon llp"]["email"] == "e@x"
      and _al["accounts::burges salmon llp"]["stage"] == "Contacted" and _al["accounts::burges salmon llp"]["followups"], "an earlier per-action assignment is folded into the account lead")
_emr.CONFIG["DASHBOARD_URL"] = "https://sales-iq.example"
_ah = _emr.auto_assign_html({"name": "Maninder Sawhney"}, [{"board": "prospects", "id": "p1", "title": "Deloitte won Audit panel", "detail": "buyer HMRC",
                                                             "partial": True, "account": "Deloitte", "lead": "accounts::deloitte"}])
check("Hi Maninder" in _ah and "Deloitte won Audit panel" in _ah and "same company" in _ah and "Your account Deloitte" in _ah
      and "#lead=accounts%3A%3Adeloitte" in _ah, "assignment email lists the lead under its account and links to it")
_emr.CONFIG["DASHBOARD_URL"] = ""
check("didn't go out" in _emr.auto_assign_digest({"people": [{"name": "Sharon A Baker", "count": 1, "email_status": "failed HTTP 403: x"}], "unmatched": []}),
      "failed assignment emails show up in the digest")

print("Displacement: scale, building safety, foreign stories")
_collective = {"title": "Co-living residents given 30 days' notice to leave The Collective in North Acton",
               "description": "Around 290 residents of the 546-room building must leave by 9 December so work identified under the Building Safety Act can be carried out.",
               "link": "https://www.ealing.news/news/co-living-residents-given-30-days-notice-to-leave-the-collective-in-north-acton/",
               "publisher": "EALING.NEWS", "pubDate": _NOW}
_denmark = {"title": "Denmark's top court to rule after people evicted", "link": "https://x/dk", "publisher": "Guardian", "pubDate": _NOW}
_mem.clear()
_orig_fetch_news = crawler._fetch_news
crawler._fetch_news = lambda q, ex, key: [_collective, _denmark]
_fz = crawler.crawl_fires(_NOW)
crawler._fetch_news = _orig_fetch_news
_col = next((i for i in _fz["items"] if "Collective" in i["title"]), None)
check(_col and _col["scale"]["n"] == 290 and _col["scale"]["unit"] == "residents" and _col.get("building_safety"),
      "The Collective: 290 residents and building safety picked up from the article")
check(not any("Denmark" in i["title"] for i in _fz["items"]), "foreign eviction stories dropped")
check(crawler.displacement_scale("546-room co-living block")["n"] == 546 and crawler.displacement_scale("In 2026 homes flooded") is None,
      "scale falls back to rooms; years aren't counts")

print("Crawl jobs (Cloud Scheduler runs tenders, signals, main)")
_calls = []
_saved = {n: getattr(crawler, n) for n in ("crawl_roster", "crawl_tenders", "crawl_main", "_auto_assign")}
crawler.crawl_roster = lambda ts: (_calls.append("roster"), {"count": 3})[1]
crawler.crawl_tenders = lambda ts: (_calls.append("tenders"), {"tenders": {"count": 1, "new": ["t"]}, "infra": {}, "prospects": {"new": []},
                                                              "london": [{"id": "L1"}], "uk": []})[1]
crawler.crawl_main = lambda ts, full=False, tenders=None, sig=None: (_calls.append(("main", tenders is None, sig is None)), {"email": "skipped"})[1]
crawler._auto_assign = lambda ts: (_calls.append("auto"), {"assigned": 0})[1]
sig.crawl_signals = (lambda _orig: (lambda ts: (_calls.append("signals"), {"regen": {"count": 2, "new": []}})[1]))(sig.crawl_signals)
_mem.clear()
_r = crawler.crawl(job="tenders")
check(_calls == ["roster", "tenders"] and _r["tenders_new"] == 1 and _mem["fts_projects"]["london"] == [{"id": "L1"}],
      "tenders job: roster + Find a Tender, saves projects for the main job")
_calls.clear()
_r = crawler.crawl(job="signals")
check(_calls == ["signals", "auto"] and _r["regen_count"] == 2, "signals job: new sources, then auto-assign")
_calls.clear()
crawler.crawl(job="main")
check(_calls == ["auto", ("main", True, True)], "main job: auto-assign catch-up, then reads the other jobs' output")
_calls.clear()
crawler.crawl(job="all")
check(_calls == ["roster", "tenders", "signals", "auto", ("main", False, False)], "job=all runs everything in one go")
try:
    crawler.crawl(job="bogus")
    check(False, "unknown job rejected")
except ValueError:
    check(True, "unknown job rejected")
for _n, _f in _saved.items():
    setattr(crawler, _n, _f)

print("Web service routes and auth (as deployed on Cloud Run)")
import main  # noqa: E402
main.CONFIG.update(CRAWL_TOKEN="tok-123", SCHEDULER_SA_EMAIL="sales-iq-scheduler@proj.iam.gserviceaccount.com",
                   OIDC_AUDIENCE="https://sales-iq.example.run.app", EMAIL_TO="digest@thesqua.re")
_crawl_calls = []
main.crawler.crawl = lambda full=False, job="all": (_crawl_calls.append(job), {"job": job, "tenders_count": 1})[1]


def _fake_oidc(token, audience):
    if token == "good" and audience == "https://sales-iq.example.run.app":
        return {"email": "sales-iq-scheduler@proj.iam.gserviceaccount.com", "email_verified": True}
    if token == "other-sa":
        return {"email": "someone@proj.iam.gserviceaccount.com", "email_verified": True}
    raise ValueError("bad token")


main._verify_google_oidc = _fake_oidc
_em.send_test = lambda to: "sent"
_cl = main.app.test_client()
_mem.clear()
_mem["cases"] = {"generated_at": _NOW, "cases": []}
check(_cl.get("/healthz").data == b"ok", "/healthz answers ok")
check(b"Sales IQ" in _cl.get("/").data, "dashboard served")
check(_cl.get("/api/cases.json").status_code == 200 and _cl.get("/api/nope.json").status_code == 404, "datasets served, unknown ones 404")
check(_cl.post("/tasks/crawl?job=main").status_code == 403, "crawl without a token refused")
check(_cl.post("/tasks/crawl?job=main", headers={"X-CloudScheduler": "true"}).status_code == 403, "faked Cloud Scheduler header refused")
check(_cl.post("/tasks/crawl?job=main", headers={"Authorization": "Bearer forged"}).status_code == 403, "invalid OIDC token refused")
check(_cl.post("/tasks/crawl?job=main", headers={"Authorization": "Bearer other-sa"}).status_code == 403, "OIDC token from another service account refused")
_rv = _cl.post("/tasks/crawl?job=signals", headers={"Authorization": "Bearer good"})
check(_rv.status_code == 200 and _crawl_calls[-1] == "signals", "Cloud Scheduler's OIDC token runs the requested job")
_rv = _cl.post("/tasks/crawl?job=tenders", headers={"X-Crawl-Token": "tok-123"})
check(_rv.status_code == 200 and _rv.get_json()["job"] == "tenders", "CRAWL_TOKEN runs a job (manual runs, smoke tests)")
check(_cl.post("/tasks/crawl?job=nope", headers={"X-Crawl-Token": "tok-123"}).status_code == 400, "unknown job name rejected")
check(_cl.post("/tasks/test-email?to=me@thesqua.re", headers={"X-Crawl-Token": "tok-123"}).get_json()["result"] == "sent"
      and _cl.post("/tasks/test-email").status_code == 403, "test email endpoint (token only)")
_mem["salespersons"] = {"people": [{"name": "Maninder Sawhney", "email": "m@x"}]}
_rv = _cl.post("/tasks/auto-assign?dry=1", headers={"X-Crawl-Token": "tok-123"})
check(_rv.status_code == 200 and _rv.get_json()["dry"] is True, "auto-assign dry run over HTTP")

print("Cloud Scheduler config (deploy/schedule.json)")
import json as _json  # noqa: E402
import os as _os  # noqa: E402
_here = _os.path.dirname(_os.path.abspath(__file__))
_sch = _json.load(open(_os.path.join(_here, "deploy", "schedule.json")))
_jobs = _sch["jobs"]
check([j["job"] for j in _jobs] == ["tenders", "signals", "main"] and all(j["job"] in crawler.JOBS for j in _jobs),
      "three jobs in order: tenders, signals, main")
check(len({j["name"] for j in _jobs}) == 3 and all(len(j["schedule"].split()) == 5 for j in _jobs), "unique names, valid cron lines")
_mins = [int(j["schedule"].split()[1]) * 60 + int(j["schedule"].split()[0]) for j in _jobs]
check(_mins == sorted(_mins) and min(b - a for a, b in zip(_mins, _mins[1:])) >= 15, "jobs at least 15 minutes apart")
check(_sch["time_zone"] == "Europe/London" and int(_sch["attempt_deadline"].rstrip("s")) <= 1800, "UK time, deadline within Cloud Scheduler's 30-minute limit")
_dep = open(_os.path.join(_here, "deploy", "deploy.sh")).read()
check("schedule.json" in _dep and "--oidc-service-account-email" in _dep and "--oidc-token-audience" in _dep, "deploy.sh creates OIDC-signed scheduler jobs from schedule.json")
_wf_path = _os.path.join(_here, ".github", "workflows", "deploy.yml")
_wf = open(_wf_path if _os.path.exists(_wf_path) else _os.path.join(_here, "deploy", "github-workflow.yml")).read()
check("secrets.SENDGRID_API_KEY" in _wf and "python test_local.py" in _wf, "GitHub workflow tests, then deploys with the SendGrid key from repository secrets")

print("Post-deploy smoke test, run against a local copy of the service")
import logging  # noqa: E402
import threading  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
logging.getLogger("werkzeug").setLevel(logging.ERROR)
sys.path.insert(0, _os.path.join(_here, "deploy"))
import smoke_test  # noqa: E402
_srv = make_server("127.0.0.1", 0, main.app, threaded=True)
threading.Thread(target=_srv.serve_forever, daemon=True).start()
_url = "http://127.0.0.1:%d" % _srv.server_port
_mem["tenders"] = {"generated_at": _NOW, "leads": []}
_rep = smoke_test.run(["--url", _url, "--token", "tok-123", "--email", "me@thesqua.re", "--run-job", "signals", "--quiet"])
check(not _rep.failed, "smoke test passes against a healthy service")
check(any(r[0] == "WARN" and "not crawled yet" in r[2] for r in _rep.rows), "smoke test warns (not fails) before the first crawl")
_rep2 = smoke_test.run(["--url", _url, "--token", "wrong", "--expect-data", "--quiet"])
check(any("accepts the CRAWL_TOKEN" in r[1] for r in _rep2.failed) and any("not crawled yet" in r[2] for r in _rep2.failed),
      "smoke test fails on a wrong token and, with --expect-data, on missing data")
import tempfile  # noqa: E402
_fake_gcloud = _os.path.join(tempfile.mkdtemp(), "gcloud")
_jobs_json = _json.dumps([{"name": "projects/p/locations/europe-west2/jobs/" + j["name"], "state": "ENABLED", "schedule": j["schedule"],
                           "timeZone": "Europe/London", "httpTarget": {"uri": "%s/tasks/crawl?job=%s" % (_url, j["job"]),
                           "oidcToken": {"serviceAccountEmail": "sales-iq-scheduler@p.iam.gserviceaccount.com"}},
                           **({"lastAttemptTime": _NOW, "status": {"code": 2, "message": "deadline exceeded"}} if j["job"] == "main" else {})}
                          for j in _jobs])
open(_fake_gcloud, "w").write("#!/bin/sh\ncat <<'EOF'\n%s\nEOF\n" % _jobs_json)
_os.chmod(_fake_gcloud, 0o755)
_rep3 = smoke_test.Report(quiet=True)
smoke_test.check_scheduler(_rep3, "p", "europe-west2", _url, gcloud=_fake_gcloud)
_os.remove(_fake_gcloud)
check(len([r for r in _rep3.rows if r[0] == "PASS"]) == 2 and "deadline exceeded" in _rep3.failed[0][2],
      "scheduler check passes healthy jobs and reports a failed last run")
_srv.shutdown()

print("One lead per procurement, account wins worth a call, account news with business in it")
_saved_get = crawler._get


def _rel(rid, ocid, title, tag, date):
    return {"id": rid, "ocid": ocid, "date": date, "tag": [tag],
            "tender": {"title": title, "status": "planned" if tag == "planning" else "active",
                       "description": "temporary accommodation for homeless households", "tenderPeriod": {"endDate": "2099-01-01T00:00:00Z"}},
            "parties": [{"roles": ["buyer"], "name": "Greater Manchester Combined Authority", "address": {"locality": "Manchester"}}]}


_rels = [_rel("095436-2026", "ocds-h6vhtk-078441", "GMCA 2201 NW Regional Children’s Services Contract", "planning", "2026-10-08T19:38:48+01:00"),
         _rel("095658-2026", "ocds-h6vhtk-078441", "GMCA 2201: NW Regional Children’s Services Contract", "planning", "2026-10-09T12:55:46+01:00"),
         _rel("096132-2026", "ocds-h6vhtk-078441", "GMCA 2201: NW Regional Children's Services Contract", "tender", "2026-10-12T14:29:31+01:00"),
         _rel("104197-2026", "ocds-h6vhtk-05a83e", "Temporary Accommodation Framework", "tender", "2026-11-03T12:39:24Z"),
         _rel("110001-2026", "ocds-h6vhtk-0999aa", "Temporary accommodation framework", "tender", "2026-11-20T09:00:00Z")]
crawler._get = lambda url, headers=None, timeout=30: _Resp({"releases": _rels, "links": {}})
_mem.clear()
_mem["allocations"] = {"tenders::104197-2026": {"board": "tenders", "lead_id": "104197-2026", "email": "s@x", "stage": "Contacted", "followups": []}}
_td = crawler.crawl_tenders(_NOW)["tenders"]
_gm = [l for l in _td["leads"] if "GMCA 2201" in l["title"]]
check(len(_gm) == 1 and _gm[0]["id"] == "096132-2026" and len(_gm[0]["notices"]) == 3, "three notices of one procurement shown once, latest wins, all linked")
_ta = [l for l in _td["leads"] if "framework" in l["title"].lower()]
check(len(_ta) == 1 and _ta[0]["id"] == "104197-2026" and "110001-2026" in _ta[0]["url"], "republished under a new OCID: merged under the worked id")
_rels.append(_rel("112000-2026", "ocds-h6vhtk-078441", "GMCA 2201: NW Regional Children's Services Contract", "tender", "2026-11-28T10:00:00Z"))
_mem.pop("fts_state", None)
_td2 = crawler.crawl_tenders(_NOW)["tenders"]
_gm2 = [l for l in _td2["leads"] if "GMCA 2201" in l["title"]]
check(len(_gm2) == 1 and not _gm2[0]["is_new"] and len(_gm2[0]["notices"]) == 4, "a new notice on a known procurement isn't a new lead")
crawler._get = _saved_get
check(crawler.dedupe_leads([{"id": "a", "title": ""}, {"id": "b", "title": ""}], "x", crawler._project_keys)[1] == 0, "untitled leads never merged")
check("Works contract" in crawler.account_win_opportunity({"category": "works", "contract_title": "A40 park and ride", "value_amount": 68660841})
      and "On-site" in crawler.account_win_opportunity({"category": "services", "contract_title": "Supply of Energy and Decarbonisation Services"}),
      "works and on-site account wins kept")
check(crawler.account_win_opportunity({"category": "goods", "contract_title": "Surgical Dressings", "value_amount": 1414603}) is None
      and crawler.account_win_opportunity({"category": "services", "contract_title": "Provision of Legal Support", "value_amount": 216000}) is None
      and crawler.account_win_opportunity({"category": "services", "contract_title": "SAP On Premise Maintenance Renewals 2027"}) is None,
      "supply, legal and software-renewal wins dropped")
crawler._fetch_news = lambda q, ex, key: [{"title": "Capgemini opens new Glasgow hub, hiring 400", "link": "https://a/1", "pubDate": _NOW},
                                         {"title": "Burges Salmon appoints new managing partner", "link": "https://a/2", "pubDate": _NOW}]
sig._fetch_news = crawler._fetch_news
sig.CONFIG["GNEWS_API_KEY"] = "k"
_mem.clear()
_an = sig.crawl_account_news(_NOW, [{"account": "Capgemini", "owner": "Sabir"}, {"account": "Burges Salmon LLP", "owner": "Maninder"}])
crawler._fetch_news = _orig_fetch_news
sig._fetch_news = _orig_fetch_news
check(len(_an["items"]) == 1 and "Glasgow" in _an["items"][0]["title"], "account news keeps office openings / hiring, skips general updates")

print("Switch-over: import the Cloudflare data")
import import_from_cloudflare as _imp  # noqa: E402
_cf = {
    "/api/prospects.json": {"generated_at": _NOW, "new": ["p1"], "leads": [{"id": "p1", "account": "Deloitte", "owner": "Maninder Sawhney", "contract_title": "Audit"}]},
    "/api/cases.json": {"generated_at": _NOW, "new_in_this_run": ["c1"], "cases": [{"slug": "c1", "title": "Case"}]},
    "/api/changelog.json": [{"run": _NOW}],
    "/api/pipeline.json": {"tracking": {
        "prospects::p1": {"board": "prospects", "lead_id": "p1", "title": "Deloitte won Audit", "name": "Maninder Sawhney", "email": "m@x",
                          "stage": "Contacted", "followups": [{"id": "f1", "text": "Call Tuesday", "done": False}], "auto": True},
        "bogus::1": {"board": "bogus", "lead_id": "1"}}, "stages": []},
    "/api/salespersons.json": {"people": [{"name": "Maninder Sawhney", "email": "m@x"}]},
}
_docs = _imp.build("https://worker", lambda base, path: _cf.get(path))
check(_docs["prospects"]["new"] == [] and _docs["cases"]["new_in_this_run"] == [] and _docs["changelog"] == [{"run": _NOW}],
      "imported datasets arrive with nothing marked new")
_a = _docs["allocations"]["prospects::p1"]
check(_a["email"] == "m@x" and _a["stage"] == "Contacted" and _a["followups"][0]["text"] == "Call Tuesday" and _a["signature"]
      and "bogus::1" not in _docs["allocations"], "assignments, stages and follow-ups carried over")
check(_docs["autoassign_seen"]["keys"] == ["prospects::p1"] and _docs["salespersons"]["people"], "auto-assign won't redo Cloudflare's work")
_mem.clear()
_mem.update(_docs)
_sent.clear()
check(allocations.notify_updates()["notified"] == 0 and not _sent, "first Google crawl doesn't email 'lead changed' for imported leads")

print(("\nALL PASSED" if not fails else "\n%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
