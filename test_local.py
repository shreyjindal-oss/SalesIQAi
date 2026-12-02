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

print(("\nALL PASSED" if not fails else "\n%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
