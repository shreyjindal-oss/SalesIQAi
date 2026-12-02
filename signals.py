"""
More accommodation-demand signal sources (mirrors the Cloudflare Worker build).

  New visa sponsors        Home Office register of licensed sponsors (daily CSV)
  Estate regeneration      GLA list of positive resident ballots (planned decants)
  National infrastructure  Planning Inspectorate NSIPs via planning.data.gov.uk
  Severe weather           Met Office warnings RSS (all UK nations)
  Productions & events     GNews: film/TV shoots and large events
  Account news             GNews: your Salesforce accounts, rotated daily
  Office moves             Companies House registered-office changes (optional key)

Every item keeps the verbatim source text and a link back to it.
"""
import base64
import csv
import hashlib
import html
import io
import re

import store
import crawler
from crawler import (_get, _fetch_news, _fire_id, _neg_str, _tracked_keys, build_roster_index, UK_PLACE_RE,
                     buyer_match, match_key, match_roster, merge_news, within_days, KEEP_DAYS)
from config import CONFIG

UA = {"User-Agent": "SalesIQ/1.0 (thesqua.re accommodation-demand monitoring)"}


def _h(s):
    return hashlib.sha1(str(s).lower().encode("utf-8")).hexdigest()


def _sig_id(prefix, s):
    return prefix + "_" + _h(s)[:12]


# ---- 1. New visa sponsors --------------------------------------------------
SPONSOR_PAGE = "https://www.gov.uk/api/content/government/publications/register-of-licensed-sponsors-workers"
SPONSOR_ROUTE_RE = re.compile(r"global business mobility|senior or specialist|uk expansion|secondment|"
                              r"service supplier|graduate trainee|scale-up|creative worker|sportsperson", re.I)
SPONSOR_KEEP_DAYS = 30


def parse_sponsor_csv(text):
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    head = [h.strip().lower() for h in rows[0]]

    def col(pat):
        for i, h in enumerate(head):
            if re.search(pat, h):
                return i
        return -1
    i_org, i_town, i_county = col(r"organisation|organization|name"), col(r"town|city"), col(r"county")
    i_type, i_route = col(r"type|rating"), col(r"route")
    if i_org < 0 or i_route < 0:
        raise ValueError("sponsor CSV columns not recognised: " + " | ".join(head))
    out = []
    for f in rows[1:]:
        if len(f) <= max(i_org, i_route) or not f[i_org].strip():
            continue
        g = lambda i: f[i].strip() if 0 <= i < len(f) else ""  # noqa: E731
        out.append({"org": g(i_org), "town": g(i_town), "county": g(i_county), "rating": g(i_type), "route": g(i_route)})
    return out


def crawl_sponsors(run_ts, roster_idx=None):
    prev = store.get_json("sponsors")
    snap = store.get_json("sponsors_snapshot")
    tracked = _tracked_keys()
    try:
        page = _get(SPONSOR_PAGE, headers=UA)
        if not page.ok:
            raise RuntimeError("GOV.UK content API HTTP %s" % page.status_code)
        m = re.search(r"https://assets\.publishing\.service\.gov\.uk/[^\"\s]+?\.csv", page.text)
        if not m:
            raise RuntimeError("register CSV link not found on GOV.UK")
        csv_url = m.group(0)
        if snap and snap.get("csv_url") == csv_url:
            return {**(prev or {"items": [], "new": []}), "generated_at": run_ts, "unchanged": True}
        res = _get(csv_url, headers=UA, timeout=120)
        if not res.ok:
            raise RuntimeError("register CSV HTTP %s" % res.status_code)
        rows = parse_sponsor_csv(res.text)
    except Exception as e:  # noqa: BLE001
        out = {**(prev or {"items": [], "new": []}), "generated_at": run_ts, "error": str(e)}
        store.put_json("sponsors", out)
        return out

    def key_of(r):
        return _h(r["org"] + "|" + r["town"] + "|" + r["route"])[:8]
    seen = set()
    blob = (snap or {}).get("keys") or ""
    for i in range(0, len(blob), 8):
        seen.add(blob[i:i + 8])
    baseline = not snap
    by_org = {}
    if not baseline:
        for r in rows:
            if key_of(r) in seen:
                continue
            match = match_roster(roster_idx, r["org"]) if roster_idx else None
            if not SPONSOR_ROUTE_RE.search(r["route"]) and not match:
                continue
            sid = _sig_id("sp", r["org"] + "|" + r["town"])
            it = by_org.setdefault(sid, {"id": sid, "org": r["org"], "town": r["town"], "county": r["county"],
                                         "rating": r["rating"], "routes": [], "first_seen": run_ts, "is_new": True,
                                         **({"account": match["rec"].get("account"), "owner": match["rec"].get("owner"),
                                             "match_type": match["match_type"]} if match else {})})
            if r["route"] not in it["routes"]:
                it["routes"].append(r["route"])
    store.put_json("sponsors_snapshot", {"csv_url": csv_url, "date": run_ts,
                                         "keys": "".join(sorted({key_of(r) for r in rows}))})
    items = list(by_org.values())
    ids = {i["id"] for i in items}
    for p in (prev or {}).get("items", []):
        if p["id"] in ids:
            continue
        if ("sponsors::" + p["id"]) in tracked or within_days(p.get("first_seen"), SPONSOR_KEEP_DAYS, run_ts):
            items.append({**p, "is_new": False})
    items.sort(key=lambda i: _neg_str(i.get("first_seen") or ""))
    out = {"generated_at": run_ts, "source": "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers",
           "register_url": csv_url, "register_rows": len(rows), "baseline": baseline, "count": len(items),
           "new": [i["id"] for i in items if i.get("is_new")], "items": items}
    store.put_json("sponsors", out)
    return out


# ---- 2. Estate regeneration (planned decants) -------------------------------
GLA_REGEN_PAGE = "https://www.london.gov.uk/node/48963"   # "Estate regeneration data"
GLA_REGEN_PDF = "https://www.london.gov.uk/media/111091/download"
GLA_REGEN_SEED = {"list_updated": "2026-01-28", "covers_to": "2025-12-31", "source": GLA_REGEN_PDF, "rows": [
    ["Aberfeldy West", "London Borough of Tower Hamlets", "2020-10-16"], ["Achilles Street", "London Borough of Lewisham", "2019-11-11"],
    ["Alton Estate", "London Borough of Wandsworth", "2025-10-16"], ["Avenue Road", "London Borough of Waltham Forest", "2021-02-01"],
    ["Avondale Drive", "London Borough of Hillingdon", "2021-05-21"], ["Barnsbury", "Newlon", "2021-03-19"],
    ["Bellamy and Byng", "One Housing Group", "2019-12-04"], ["Brookhill Close", "Hyde", "2019-02-18"],
    ["Calverley Close", "Riverside", "2021-07-28"], ["Carpenters", "London Borough of Newham", "2021-12-14"],
    ["Charlton House", "London Borough of Hounslow", "2021-03-01"], ["Church Street", "Westminster City Council", "2022-12-21"],
    ["Convent Way", "London Borough of Hounslow", "2021-06-28"], ["Douglas Bader Park", "Home Group", "2019-05-23"],
    ["Ebury Bridge", "Westminster City Council", "2023-02-16"], ["Elm Grove", "London Borough of Sutton", "2022-03-03"],
    ["Farnham and Hilldene", "London Borough of Havering", "2024-11-25"], ["Geoffrey Close", "Riverside", "2018-12-03"],
    ["Golf Links", "London Borough of Ealing", "2022-03-11"], ["Harriott, Apsley and Pattison Houses", "London Borough of Tower Hamlets", "2020-04-09"],
    ["Hayes Town Centre", "London Borough of Hillingdon", "2021-05-21"], ["Heston Grange", "Metropolitan Thames Valley", "2024-12-06"],
    ["High Lane", "London Borough of Ealing", "2018-12-10"], ["High Road West", "London Borough of Haringey", "2021-09-09"],
    ["Joyce Avenue and Snells Park", "London Borough of Enfield", "2021-12-10"], ["Juniper Crescent", "One Housing Group", "2022-12-12"],
    ["Kingsbridge", "One Housing Group", "2022-12-02"], ["Lesnes", "Peabody", "2020-03-16"],
    ["Pike Close", "Riverside", "2019-04-15"], ["Regina Road", "London Borough of Croydon", "2023-05-22"],
    ["South Kilburn", "London Borough of Brent", "2019-10-14"], ["Stewart Street", "One Housing Group", "2022-03-24"],
    ["Teviot", "Poplar HARCA", "2019-05-03"], ["Tiller Road", "One Housing Group", "2021-05-21"],
    ["Tustin", "London Borough of Southwark", "2021-03-06"], ["Wendling", "London Borough of Camden", "2021-07-15"],
    ["West Kentish Town", "London Borough of Camden", "2020-03-17"], ["Westhorpe Gardens and Mills Grove Estate", "Metropolitan Thames Valley", "2018-11-05"],
]}


def crawl_regen(run_ts, roster_idx=None):
    prev = store.get_json("regen")
    seed = store.get_json("regen_seed") or GLA_REGEN_SEED
    links, changed, watch_error = (prev or {}).get("page_links"), bool((prev or {}).get("list_changed")), None
    try:
        res = _get(GLA_REGEN_PAGE, headers=UA)
        if not res.ok:
            raise RuntimeError("GLA page HTTP %s" % res.status_code)
        found = sorted(set(re.findall(r"/media/\d+/download", res.text)))
        if found:
            if links and links != found:
                changed = True
            links = found
    except Exception as e:  # noqa: BLE001
        watch_error = str(e)
    prev_map = {i["id"]: i for i in (prev or {}).get("items", [])}
    items = []
    for estate, landlord, ballot in seed["rows"]:
        rid = _sig_id("rg", estate)
        p = prev_map.get(rid)
        m = buyer_match(roster_idx, landlord) if roster_idx else None
        items.append({"id": rid, "estate": estate, "landlord": landlord, "ballot_closed": ballot,
                      "first_seen": (p or {}).get("first_seen") or run_ts, "is_new": bool(prev) and not p,
                      "source_url": seed.get("source") or GLA_REGEN_PDF, **(m or {})})
    items.sort(key=lambda i: _neg_str(i["ballot_closed"]))
    out = {"generated_at": run_ts, "source": GLA_REGEN_PAGE, "list_updated": seed.get("list_updated"),
           "covers_to": seed.get("covers_to"), "list_changed": changed, "page_links": links, "count": len(items),
           "new": [i["id"] for i in items if i["is_new"]], "items": items}
    if watch_error:
        out["watch_error"] = watch_error
    store.put_json("regen", out)
    return out


# ---- 3. Nationally significant infrastructure projects ----------------------
NSIP_API = "https://www.planning.data.gov.uk/entity.json?dataset=infrastructure-project&limit=500"
NSIP_BUILD_RE = re.compile(r"decided|post-decision|granted|consent", re.I)
NSIP_ACTIVE_RE = re.compile(r"^(acceptance|pre-examination|examination|recommendation|decision)$")
NSIP_RECENT_YEARS = 3


def nsip_relevant(it, now=None):
    """Projects in the consenting process, and consented ones whose application started in
    the last 3 years. Pre-application schemes are years from a workforce; older consents are built."""
    st = re.sub(r"\s+", "-", str(it.get("stage") or "").strip().lower())
    if NSIP_ACTIVE_RE.match(st):
        return True
    if NSIP_BUILD_RE.search(st):
        start = it.get("start_date") or ""
        if not start:
            return True
        return within_days(start, int(NSIP_RECENT_YEARS * 365.25), now or crawler._now_ts())
    return False


def build_nsip(e, prev, run_ts):
    stage = str(e.get("infrastructure-project-decision") or "").strip()
    ref = e.get("reference") or str(e.get("entity") or "")
    return {"id": "ns_" + ref, "reference": ref, "name": e.get("name") or ref, "stage": stage,
            "type": e.get("infrastructure-project-type") or "", "description": str(e.get("description") or "")[:400],
            "url": e.get("documentation-url") or ("https://www.planning.data.gov.uk/entity/%s" % e.get("entity")),
            "start_date": e.get("start-date") or "", "entry_date": e.get("entry-date") or "",
            "first_seen": (prev or {}).get("first_seen") or run_ts,
            "is_new": bool(prev) and (prev.get("stage") or "") != stage}


def crawl_nsip(run_ts):
    prev = store.get_json("nsip")
    prev_map = {i["id"]: i for i in (prev or {}).get("items", [])}
    try:
        res = _get(NSIP_API, headers={**UA, "Accept": "application/json"}, timeout=60)
        if not res.ok:
            raise RuntimeError("planning.data API HTTP %s" % res.status_code)
        j = res.json()
        ents = j if isinstance(j, list) else (j.get("entities") or [])
        items = []
        for e in ents:
            label = "%s %s" % (e.get("infrastructure-project-decision") or "", e.get("name") or "")
            if e.get("end-date") or re.search(r"withdrawn|test", label, re.I):
                continue
            it = build_nsip(e, prev_map.get("ns_" + str(e.get("reference") or e.get("entity"))), run_ts)
            if prev and it["id"] not in prev_map:
                it["is_new"] = True
            items.append(it)
        tracked = _tracked_keys()
        shown = [i for i in items if nsip_relevant(i, run_ts) or ("nsip::" + i["id"]) in tracked]
        shown.sort(key=lambda i: (0 if NSIP_BUILD_RE.search(i["stage"]) else 1, _neg_str(i["start_date"])))
        out = {"generated_at": run_ts, "source": "https://national-infrastructure-consenting.planninginspectorate.gov.uk/",
               "count": len(shown), "not_shown": len(items) - len(shown),
               "new": [i["id"] for i in shown if i["is_new"]] if prev else [], "items": shown}
    except Exception as e:  # noqa: BLE001
        out = {**(prev or {"items": [], "new": []}), "generated_at": run_ts, "error": str(e)}
    store.put_json("nsip", out)
    return out


# ---- 4. Severe weather (Met Office) -----------------------------------------
MET_RSS = "https://www.metoffice.gov.uk/public/data/PWSCache/WarningsRSS/Region/UK"
WEATHER_TYPES_RE = re.compile(r"rain|wind|snow|ice|thunderstorm|storm", re.I)


def parse_met_rss(xml):
    items = []
    for block in re.findall(r"<item>([\s\S]*?)</item>", xml or ""):
        def tag(t):
            m = re.search(r"<%s[^>]*>([\s\S]*?)</%s>" % (t, t), block)
            return html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1))).strip() if m else ""
        title = tag("title")
        if not title:
            continue
        cm = re.search(r"\b(red|amber|yellow)\b", title, re.I)
        items.append({"title": title, "colour": cm.group(1).lower() if cm else "",
                      "description": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", tag("description")))[:600],
                      "link": tag("link") or "https://www.metoffice.gov.uk/weather/warnings-and-advice/uk-warnings",
                      "pubDate": tag("pubDate")})
    return items


def crawl_weather(run_ts):
    prev = store.get_json("weather")
    prev_ids = {i["id"] for i in (prev or {}).get("items", [])}
    tracked = _tracked_keys()
    try:
        res = _get(MET_RSS, headers=UA)
        if not res.ok:
            raise RuntimeError("Met Office RSS HTTP %s" % res.status_code)
        items = []
        for w in parse_met_rss(res.text):
            if not (WEATHER_TYPES_RE.search(w["title"]) and w["colour"]):
                continue
            wid = _sig_id("wx", w["title"] + "|" + w["description"][:120])
            items.append({**w, "id": wid, "is_new": bool(prev) and wid not in prev_ids})
        ids = {i["id"] for i in items}
        for p in (prev or {}).get("items", []):
            if p["id"] not in ids and ("weather::" + p["id"]) in tracked:
                items.append({**p, "is_new": False, "expired": True})
        rank = {"red": 0, "amber": 1, "yellow": 2}
        items.sort(key=lambda i: rank.get(i.get("colour"), 3))
        out = {"generated_at": run_ts, "source": "https://www.metoffice.gov.uk/weather/warnings-and-advice/uk-warnings",
               "count": len(items), "new": [i["id"] for i in items if i["is_new"]], "items": items}
    except Exception as e:  # noqa: BLE001
        out = {**(prev or {"items": [], "new": []}), "generated_at": run_ts, "error": str(e)}
    store.put_json("weather", out)
    return out


# ---- 5. Productions & events --------------------------------------------------
GNEWS_FILM_QUERY = ('("begins filming" OR "started filming" OR "filming in" OR "film shoot" OR "new film studio" '
                    'OR "production base") (UK OR London OR Manchester OR Leeds OR Bristol OR Glasgow OR Cardiff)')
GNEWS_EVENT_QUERY = ('("will host" OR "to host" OR "set to host") (championship OR "world cup" OR conference OR '
                     'exhibition OR summit OR games) (London OR Manchester OR Birmingham OR Glasgow OR Leeds OR Liverpool)')
EVENT_QUERIES = [(GNEWS_FILM_QUERY, "film"), (GNEWS_EVENT_QUERY, "event")]
# Match reports and transfer gossip hit the account and event queries (football clubs
# are accounts too) but aren't accommodation leads. Hosting news is kept.
SPORTS_NOISE_RE = re.compile(
    r"(player ratings|\bboss\b|striker|midfielder|goalkeeper|transfer (window|target|news)|\bkick-?off\b|\binjury\b|"
    r"\bfixtures?\b|winning run|unbeaten run|top of (the )?table|\bderby\b|\b\d{1,2}-\d{1,2} (win|loss|defeat|draw|victory)\b|"
    r"\b(win|loss|defeat|draw|victory) (at|against|over)\b|premier league|\bfootball\b|\bsoccer\b|\brugby\b|\bcricket\b)", re.I)


def is_sports_noise(text):
    return bool(SPORTS_NOISE_RE.search(text or "")) and not re.search(r"\bhost(s|ing|ed)?\b", text or "", re.I)


def crawl_events(run_ts):
    prev = store.get_json("events")
    prev_ids = {i["id"] for i in (prev or {}).get("items", [])}
    fresh, failed = [], 0
    for q, kind in EVENT_QUERIES:
        raw = _fetch_news(q, False, CONFIG["GNEWS_API_KEY"])
        if raw is None:
            failed += 1
            continue
        for n in raw:
            if is_sports_noise(n["title"] + " " + (n.get("description") or "")):
                continue
            nid = _fire_id(n.get("link"), n.get("title"))
            fresh.append({"id": nid, "kind": kind, "title": n["title"], "description": n.get("description", ""),
                          "publisher": n.get("publisher", ""), "link": n.get("link", ""), "pubDate": n.get("pubDate", ""),
                          "is_new": bool(prev) and nid not in prev_ids})
    tracked = _tracked_keys()
    items = [i for i in merge_news(fresh, (prev or {}).get("items", []), run_ts, lambda n: n["id"], tracked, "events")
             if ("events::" + str(i.get("id"))) in tracked or not is_sports_noise(i["title"] + " " + (i.get("description") or ""))]
    out = {"generated_at": run_ts, "count": len(items), "new": [i["id"] for i in items if i.get("is_new")], "items": items}
    if failed:
        out["news_error"] = "%d news quer%s failed — kept earlier items" % (failed, "ies" if failed > 1 else "y")
    store.put_json("events", out)
    return out


# ---- 6. News about your accounts ------------------------------------------------
ACCT_NEWS_QUERIES = 8
ACCT_TOPIC_RE = re.compile(r"(office|headquarters|\bhq\b|relocat|expan|\bopens?\b|opening|hiring|hires|\bjobs\b|recruit|"
                           r"wins?\b|won\b|contract|awarded|appoint|acquir|merger|new site|campus|investment|invests|project)", re.I)
ACCT_MOVE_RE = re.compile(r"(relocat|new (office|hub|headquarters|site|campus|base|centre|center)|headquarters|\bhq\b|\bopens?\b|"
                          r"opening|\bhiring\b|\bhires\b|recruit|expan|creat\w* (up to )?[\d,]+ (new )?jobs|[\d,]+ new jobs)", re.I)
ACCT_CUT_RE = re.compile(r"(\bcuts?\b|\baxe[sd]?\b|redundanc|lay-?offs?|job losses|\bclos(e|es|ing|ure)\b|outsourc|offshor|\bshut)", re.I)


def acct_move(text):
    """A move must be about growth (office, hiring, expansion) in the UK, not job cuts or moves abroad."""
    return bool(ACCT_MOVE_RE.search(text) and not ACCT_CUT_RE.search(text) and UK_PLACE_RE.search(text))


def account_query_name(account):
    s = re.sub(r"\s+", " ", re.sub(r"[\"“”()]", " ", str(account or ""))).strip()
    s = re.sub(r"[.,;:]+$", "", s)
    return re.sub(r"\s+(ltd|limited|plc|llp|inc|uk)\.?$", "", s, flags=re.I).strip()


def pack_account_queries(names, max_queries, max_len=195):
    def ln(arr):
        return len(" OR ".join('"%s"' % n for n in arr))
    queries, cur, i = [], [], 0
    while i < len(names):
        n = names[i]
        if len('"%s"' % n) > max_len:
            i += 1
            continue
        if cur and ln(cur + [n]) > max_len:
            queries.append(cur)
            cur = []
            if len(queries) >= max_queries:
                break
        cur.append(n)
        i += 1
    if cur and len(queries) < max_queries:
        queries.append(cur)
    return queries, i


def crawl_account_news(run_ts, roster=None):
    prev = store.get_json("acctnews")
    prev_ids = {i["id"] for i in (prev or {}).get("items", [])}
    accounts = sorted(({**r, "q": account_query_name(r.get("account"))} for r in (roster or [])), key=lambda a: a["q"])
    accounts = [a for a in accounts if len(a["q"]) >= 4 and not (len(a["q"].split()) == 1 and len(a["q"]) < 5)]
    if not accounts or not CONFIG["GNEWS_API_KEY"]:
        out = {**(prev or {"items": [], "new": []}), "generated_at": run_ts,
               **({} if accounts else {"error": "no account roster loaded"})}
        store.put_json("acctnews", out)
        return out
    cursor = ((prev or {}).get("cursor") or 0) % len(accounts)
    rotated = accounts[cursor:] + accounts[:cursor]
    queries, used = pack_account_queries([a["q"] for a in rotated], ACCT_NEWS_QUERIES)
    by_q = {a["q"].lower(): a for a in accounts}
    fresh, failed = [], 0
    for names in queries:
        raw = _fetch_news(" OR ".join('"%s"' % n for n in names), False, CONFIG["GNEWS_API_KEY"])
        if raw is None:
            failed += 1
            continue
        for n in raw:
            text = n["title"] + " " + (n.get("description") or "")
            # only news with business in it: an office opening / move, hiring or expansion in the UK
            if not ACCT_TOPIC_RE.search(text) or is_sports_noise(text) or not acct_move(text):
                continue
            hit = next((nm for nm in names if re.search(r"\b%s\b" % re.escape(nm), text, re.I)), None)
            if not hit:
                continue
            a = by_q[hit.lower()]
            nid = _fire_id(n.get("link"), n.get("title"))
            fresh.append({"id": nid, "account": a.get("account"), "owner": a.get("owner"), "title": n["title"],
                          "description": n.get("description", ""), "publisher": n.get("publisher", ""),
                          "link": n.get("link", ""), "pubDate": n.get("pubDate", ""), "move": acct_move(text),
                          "is_new": bool(prev) and nid not in prev_ids})
    tracked = _tracked_keys()
    worked_accounts = {k[len("accounts::"):] for k in tracked if k.startswith("accounts::")}
    tracked |= {"acctnews::%s" % i.get("id") for i in (prev or {}).get("items", [])
                if crawler.title_key(i.get("account")) in worked_accounts}
    items = [i for i in ({**n, "move": acct_move(n["title"] + " " + (n.get("description") or ""))}
                         for n in merge_news(fresh, (prev or {}).get("items", []), run_ts, lambda n: n["id"], tracked, "acctnews"))
             if ("acctnews::" + str(i.get("id"))) in tracked
             or (i["move"] and not is_sports_noise(i["title"] + " " + (i.get("description") or "")))]
    out = {"generated_at": run_ts, "cursor": (cursor + used) % len(accounts), "accounts_checked": used,
           "roster_size": len(accounts), "count": len(items), "new": [i["id"] for i in items if i.get("is_new")], "items": items}
    if failed:
        out["news_error"] = "%d news quer%s failed — kept earlier items" % (failed, "ies" if failed > 1 else "y")
    store.put_json("acctnews", out)
    return out


# ---- 7. Office moves from Companies House ------------------------------------
CH_API = "https://api.company-information.service.gov.uk"


def _addr_key(a):
    a = a or {}
    return re.sub(r"\s+", "", "|".join(x for x in (a.get("address_line_1"), a.get("postal_code")) if x).lower())


def _addr_text(a):
    a = a or {}
    return ", ".join(x for x in (a.get("premises"), a.get("address_line_1"), a.get("address_line_2"),
                                 a.get("locality"), a.get("postal_code")) if x)


def crawl_companies_house(run_ts, roster=None):
    prev = store.get_json("chmoves")
    state = store.get_json("ch_state") or {"cursor": 0, "companies": {}}
    key = CONFIG.get("COMPANIES_HOUSE_API_KEY")
    accounts = sorted((r for r in (roster or []) if r.get("account")), key=lambda r: str(r["account"]))
    if not key or not accounts:
        out = {**(prev or {"items": [], "new": []}), "generated_at": run_ts, "disabled": not key,
               **({"error": "no account roster loaded"} if key else {})}
        store.put_json("chmoves", out)
        return out
    auth = {"Authorization": "Basic " + base64.b64encode((key + ":").encode()).decode(), "Accept": "application/json"}
    batch = max(1, min(CONFIG.get("CH_BATCH") or 50, 200))
    fresh, checked, errors = [], 0, 0
    cursor = state.get("cursor", 0) % len(accounts)
    for k in range(min(batch, len(accounts))):
        acc = accounts[(cursor + k) % len(accounts)]
        mk = match_key(acc["account"])
        known = state["companies"].get(mk)
        try:
            if not known:
                r = _get(CH_API + "/search/companies?items_per_page=5&q=" + requests_quote(acc["account"]), headers=auth)
                if not r.ok:
                    raise RuntimeError("HTTP %s" % r.status_code)
                hit = next((i for i in (r.json().get("items") or [])
                            if match_key(i.get("title")) == mk and i.get("company_status") == "active"), None)
                state["companies"][mk] = ({"number": hit["company_number"], "name": hit["title"], "addr": _addr_key(hit.get("address")),
                                           "address": _addr_text(hit.get("address")), "checked": run_ts}
                                          if hit else {"number": None, "checked": run_ts})
            elif known.get("number"):
                r = _get(CH_API + "/company/" + known["number"], headers=auth)
                if not r.ok:
                    raise RuntimeError("HTTP %s" % r.status_code)
                ro = r.json().get("registered_office_address") or {}
                nk = _addr_key(ro)
                if nk and known.get("addr") and nk != known["addr"]:
                    fresh.append({"id": _sig_id("ch", known["number"] + "|" + nk), "account": acc["account"],
                                  "owner": acc.get("owner"), "company_number": known["number"], "company_name": known.get("name"),
                                  "old_address": known.get("address"), "new_address": _addr_text(ro), "detected_at": run_ts,
                                  "is_new": True,
                                  "url": "https://find-and-update.company-information.service.gov.uk/company/%s/filing-history" % known["number"]})
                if nk:
                    known.update(addr=nk, address=_addr_text(ro))
                known["checked"] = run_ts
            checked += 1
        except Exception:  # noqa: BLE001
            errors += 1
    state["cursor"] = (cursor + min(batch, len(accounts))) % len(accounts)
    store.put_json("ch_state", state)
    tracked = _tracked_keys()
    ids = {i["id"] for i in fresh}
    items = fresh + [{**p, "is_new": False} for p in (prev or {}).get("items", [])
                     if p["id"] not in ids and (("chmoves::" + p["id"]) in tracked
                                                or within_days(p.get("detected_at"), KEEP_DAYS, run_ts))]
    out = {"generated_at": run_ts, "checked": checked, "errors": errors, "cursor": state["cursor"],
           "roster_size": len(accounts), "count": len(items), "new": [i["id"] for i in items if i.get("is_new")], "items": items}
    store.put_json("chmoves", out)
    return out


def requests_quote(s):
    import requests
    return requests.utils.quote(str(s))


# ---- orchestration ----------------------------------------------------------------
SIGNAL_DATASETS = ("sponsors", "regen", "nsip", "weather", "events", "acctnews", "chmoves")


def crawl_signals(run_ts):
    roster_doc = store.get_json("roster")
    roster = (roster_doc or {}).get("accounts") if isinstance(roster_doc, dict) else roster_doc
    roster_idx = build_roster_index(roster) if roster else None
    return {
        "regen": crawl_regen(run_ts, roster_idx),
        "weather": crawl_weather(run_ts),
        "events": crawl_events(run_ts),
        "acctnews": crawl_account_news(run_ts, roster),
        "chmoves": crawl_companies_house(run_ts, roster),
        "nsip": crawl_nsip(run_ts),
        "sponsors": crawl_sponsors(run_ts, roster_idx),
    }


__all__ = ["crawl_signals", "SIGNAL_DATASETS", "crawler"]
