# Sales Intelligence IQ

Accommodation-demand intelligence for TheSqua.re — a daily crawl of official UK
open-data sources that surfaces where serviced-apartment / relocation / emergency
accommodation demand is about to appear, and a dashboard + email digest to act on it.

Every signal is filtered to an **accommodation angle** and badged by confidence
(**EXPLICIT** — the source text names accommodation; **MOBILISATION** — a contract
award means a team deploys; **HINT** — news suggests a move). Statuses derive only
from verbatim keyword matches in official text — nothing is inferred.

## Stack

- **Python 3.12 + Flask**, served by **gunicorn** on **Cloud Run**
- **Datastore (NDB)** — one JSON document per board (`google-cloud-ndb`)
- **Cloud Scheduler** → `POST /tasks/crawl` runs the daily crawl
- Frontend: a single self-contained **HTML/CSS/JS** page (`templates/dashboard.html`) that loads data from the JSON API
- Email digest via **SendGrid** (optional)

## Data sources (all free, open)

| Board | Source |
|-------|--------|
| Decant housing | GOV.UK Residential Property Tribunal decisions (Building Safety Act) + Content API; Upper Tribunal (Lands Chamber) via National Archives Find Case Law |
| Floods | Environment Agency flood-monitoring API |
| Govt housing tenders | Find a Tender Service (OCDS), filtered to accommodation keywords / CPV |
| UK infrastructure wins | Find a Tender awards ≥ £10m (construction / civil / rail) |
| London & UK ex-London moves | Find a Tender awards delivered in / outside London (≥ £1m) + GNews.io news-watch |
| Prospect triggers | Find a Tender award winners cross-matched to an account roster (Google Sheet CSV); only wins that put a team on the ground (works, on-site services, large delivery contracts) |
| New visa sponsors | Home Office register of licensed sponsors (daily CSV); new organisations since the last run, Global Business Mobility routes flagged |
| Estate regeneration | GLA list of estates where residents voted yes in a regeneration ballot (seeded; the GLA page is watched for a newer list) |
| National infrastructure | Planning Inspectorate NSIP data on planning.data.gov.uk; new projects and decision-stage changes |
| Severe weather | Met Office warnings RSS (all UK nations) + a flood news query, covering Scotland and Wales alongside the EA feed |
| Productions / events | GNews queries for film/TV shoots and major UK events |
| Account news | GNews queries for roster accounts (rotated, packed under the 200-char query limit); only office openings, moves, hiring and expansion in the UK |
| Office moves | Companies House registered-office changes for roster accounts (optional; needs a free API key) |

First runs of the new sources are silent baselines: they record what exists today
and only flag later additions as *New*.

## Layout

```
main.py          Flask app: dashboard, JSON API, /tasks/crawl, /tasks/auto-assign, /tasks/test-email, /healthz
crawler.py       full crawl pipeline (all sources) → Datastore
signals.py       sponsor register, GLA regeneration, NSIPs, Met Office, events, account news, Companies House
analyzer.py      verbatim decant-signal extraction + baseline priorities
emailer.py       SendGrid daily digest
store.py         NDB (Datastore) JSON-document store
config.py        env-var configuration
templates/dashboard.html   the frontend (static; fetches /api/*.json)
Dockerfile       Cloud Run container
test_local.py    offline checks: builders/parsers, crawl jobs, routes + auth, schedule, smoke test
deploy/setup_gcp.sh     one-time Google Cloud setup
deploy/deploy.sh        build, deploy, schedule, smoke-test (used by GitHub Actions)
deploy/schedule.json    the three Cloud Scheduler jobs
deploy/smoke_test.py    post-deploy checks against the live service
deploy/import_from_cloudflare.py   one-off copy of the Worker's data at switch-over
deploy/github-workflow.yml   GitHub Actions: test on every push, deploy main (copy to .github/workflows/)
```

## Configuration (env vars)

See `.env.example`. On Cloud Run, set non-secret values as service env vars and
secrets (`GNEWS_API_KEY`, `SENDGRID_API_KEY`, `CRAWL_TOKEN`) via **Secret Manager**.

| Var | Purpose |
|-----|---------|
| `GOOGLE_CLOUD_PROJECT` | Datastore project (auto on GCP) |
| `CRAWL_TOKEN` | shared secret for manual crawl runs and the smoke tests |
| `SCHEDULER_SA_EMAIL`, `OIDC_AUDIENCE` | Cloud Scheduler's service account and the service URL; its OIDC token is verified (set by `deploy/deploy.sh`) |
| `DATASTORE_DATABASE` | a named Datastore-mode database, when the default one is Firestore Native (empty = default) |
| `ROSTER_SHEET_URL` | Google Sheet CSV export (Account Name, Account Owner, Website) |
| `GNEWS_API_KEY` | GNews.io key for the news-watch, account news and productions/events (empty without it) |
| `COMPANIES_HOUSE_API_KEY` | free Companies House key; turns on the office-move check (optional) |
| `CH_BATCH` | roster accounts checked against Companies House per crawl (default 50, rotates) |
| `AUTO_ASSIGN` | `on` (default) assigns new account leads to the account owner and emails them; `off` to stop |
| `AUTO_ASSIGN_EMAIL_MAX` | most assignment emails sent in one crawl (default 20) |
| `SENDGRID_API_KEY`, `EMAIL_FROM`, `EMAIL_TO`, `EMAIL_MODE` | daily digest email |
| `DETAIL_CAP` | max GOV.UK decision detail fetches per crawl (default 40) |
| `DASHBOARD_URL` | link included in the digest email |

## Local development

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python test_local.py                     # offline logic checks (no GCP needed)

# To run the app locally you need Datastore access — either real ADC:
export GOOGLE_CLOUD_PROJECT=your-project
gcloud auth application-default login
# ...or the Datastore emulator:
gcloud beta emulators datastore start &
$(gcloud beta emulators datastore env-init)

export CRAWL_TOKEN=dev-token
python main.py                           # http://localhost:8080
curl -X POST "localhost:8080/tasks/crawl?token=dev-token"   # first crawl (baseline)
```

## Deploy to Google Cloud

Everything runs in one Google Cloud project: Cloud Run (the dashboard and API),
Datastore (data), Secret Manager (keys) and Cloud Scheduler (the daily crawl).
GitHub Actions tests every push and deploys `main`. Keys such as the SendGrid key
live in GitHub repository secrets and are copied into Secret Manager on deploy.

**1. One-time setup** (someone with Owner on the project):

```bash
PROJECT=your-gcp-project ./deploy/setup_gcp.sh
```

It enables the APIs, creates the Datastore database (its own `sales-iq` database if
the project's default one is Firestore Native), an Artifact Registry repo, three
service accounts with only the roles they need (`sales-iq-run`, `sales-iq-scheduler`,
`sales-iq-deployer`), the secrets (`CRAWL_TOKEN` is generated) and keyless GitHub
sign-in. It finishes by printing the GitHub variables and secrets to add:

| GitHub | Name | Value |
|--------|------|-------|
| variable | `GCP_PROJECT`, `GCP_REGION` | project id, `europe-west2` |
| variable | `GCP_WIF_PROVIDER`, `GCP_DEPLOY_SA` | printed by the setup script |
| variable | `DATASTORE_DATABASE` | only if the script says so |
| variable | `EMAIL_FROM`, `EMAIL_TO`, `ROSTER_SHEET_URL`, `EMAIL_MODE` | sender (SendGrid-verified), digest recipients, roster CSV |
| secret | `SENDGRID_API_KEY`, `GNEWS_API_KEY` | the keys (`COMPANIES_HOUSE_API_KEY` optional) |

**2. Deploy:** copy `deploy/github-workflow.yml` to `.github/workflows/deploy.yml`
(once; GitHub only runs workflows from there), then push to `main`, or run the
*Test and deploy* workflow by hand (it can
also send a test email or run one crawl job after deploying). The workflow runs
`deploy/deploy.sh`, which builds the image, deploys Cloud Run, creates or updates the
Cloud Scheduler jobs from `deploy/schedule.json`, and runs the smoke tests. The script
also works from a laptop: `PROJECT=your-gcp-project ./deploy/deploy.sh`.

**The daily crawl** is three Cloud Scheduler jobs (UK time), so each stays well under
Cloud Scheduler's 30-minute limit:

| Job | Time | Calls | Does |
|-----|------|-------|------|
| `sales-iq-tenders` | 07:00 | `/tasks/crawl?job=tenders` | account roster, Find a Tender |
| `sales-iq-signals` | 07:20 | `/tasks/crawl?job=signals` | sponsors, regeneration, NSIPs, weather, events, account news, auto-assign |
| `sales-iq-main` | 07:40 | `/tasks/crawl?job=main` | tribunal cases, floods, displacement, moves, digest email |

Each call carries a Google-signed OIDC token for `sales-iq-scheduler`, which the app
verifies (`SCHEDULER_SA_EMAIL`, `OIDC_AUDIENCE`). Manual runs use the `CRAWL_TOKEN`.
`cloudbuild.yaml` is an alternative build pipeline; it doesn't manage the schedules.

**Switching over from the Cloudflare Worker:** after the first deploy and before the
first scheduled crawl, copy the Worker's data across so assignments, stages and
follow-ups carry over and nothing is re-announced as new:

```bash
GOOGLE_CLOUD_PROJECT=$PROJECT python3 deploy/import_from_cloudflare.py \
  --from https://uavl-bsa-tracker.mohit6683.workers.dev            # add --dry-run to preview
```

Then stop the Worker's cron (`crons = []` in its `wrangler.toml`, `npx wrangler deploy`)
so the digest isn't sent twice.

## Testing after a deploy

The deploy runs `deploy/smoke_test.py` automatically. Run it yourself any time:

```bash
URL=$(gcloud run services describe sales-intelligence-iq --region europe-west2 --format 'value(status.url)')
TOKEN=$(gcloud secrets versions access latest --secret CRAWL_TOKEN)

python3 deploy/smoke_test.py --url $URL --token $TOKEN --scheduler $PROJECT   # read-only checks
python3 deploy/smoke_test.py --url $URL --token $TOKEN --email you@thesqua.re  # + SendGrid test email
python3 deploy/smoke_test.py --url $URL --token $TOKEN --run-job signals       # + run one crawl job now
python3 deploy/smoke_test.py --url $URL --token $TOKEN --expect-data           # strict: data present and fresh
```

| Check | Passes when |
|-------|-------------|
| Service | `/healthz` answers, the dashboard page loads and stays small |
| Data | every `/api/*.json` returns valid JSON with its list; warns when empty (before the first crawl) or older than 26 h (scheduler not running) |
| Salesperson list | the enquiry app is reachable from Cloud Run (needed for auto-assign) |
| Security | `/tasks/crawl` refuses no token, a wrong token, a faked `X-CloudScheduler` header and a forged OIDC token, and accepts the `CRAWL_TOKEN` (checked without crawling) |
| Auto-assign | a dry run answers (`/tasks/auto-assign?dry=1`) |
| Email (`--email`) | SendGrid accepts the test email (`/tasks/test-email`) |
| Crawl (`--run-job`) | the job finishes and reports its counts and any source errors |
| Scheduler (`--scheduler`) | the three jobs exist, are enabled, call the right job with an OIDC token, and their last run succeeded |

To try the real schedule straight away: `gcloud scheduler jobs run sales-iq-signals
--location europe-west2`, then check the job's last run with `--scheduler` and the
logs in Cloud Run > Logs. The offline tests (`python test_local.py`) also cover the
job split, the scheduler auth, `schedule.json`, and run the smoke test against a local
copy of the service.

## Endpoints

| Route | Description |
|-------|-------------|
| `GET /` | dashboard |
| `GET /api/<board>.json` | `cases`, `floods`, `tenders`, `corp_infra`, `prospects`, `hq`, `ukmoves`, `sponsors`, `regen`, `nsip`, `weather`, `events`, `acctnews`, `chmoves`, `roster`, `changelog` |
| `GET /api/salespersons.json` | active salespersons for lead assignment (`?refresh=1` re-pulls from the enquiry app) |
| `GET /api/allocations.json` | current lead → assignee map |
| `GET /api/pipeline.json` | full workflow records (assignee, stage, follow-ups) + the stage list |
| `POST /api/allocate` | assign a lead (`{board, lead_id, title, name, email, by}`) |
| `POST /api/unallocate` | remove an assignment (`{board, lead_id}`) |
| `POST /api/stage` | move a lead to a stage (`{board, lead_id, title, stage, by}`) |
| `POST /api/followup` | add a follow-up line item (`{board, lead_id, title, text, due, by}`) |
| `POST /api/followup/toggle` | mark a follow-up open/done (`{board, lead_id, item_id, done, by}`) |
| `POST /tasks/crawl` | run the crawl (`?job=tenders\|signals\|main\|all`; Scheduler OIDC or `CRAWL_TOKEN`) |
| `POST /tasks/test-email` | send one SendGrid test email (`?to=`; `CRAWL_TOKEN`) |
| `POST /tasks/auto-assign` | assign account leads to their owners now (`?backfill=1` includes existing leads, `?dry=1` previews; token-secured) |
| `GET /healthz` | liveness |

## Lead allocation

Every lead card has an **Assign** control. Active salespersons come from the admin
enquiry app (`/admin/api_get_active_salespersons`, name → email), cached in Datastore
and refreshed on each crawl. When a lead is assigned, the crawl stores a content
signature for it; on any later crawl where that lead's data changes, the assignee
gets an **update email** (SendGrid). Assignments live in the `allocations` Datastore
document. The allocate/unallocate endpoints are unauthenticated by default — front
the service with IAP or add your own auth if the dashboard is publicly reachable.

## Dashboard

The dashboard (`templates/dashboard.html`, shared with the Cloudflare Worker build) is a
small static page. It renders first, then loads the datasets from `/api/*.json` and
shows them as **one lead list**, 25 per page (50/100 selectable):

- **Leads** — every accommodation signal across all sources, grouped into three
  streams: *Housing & emergency* (tribunal decants, floods, displacement incidents,
  public tenders), *Corporate & projects* (infrastructure wins, London/UK contract
  awards, company news) and *Account wins* (your Salesforce accounts winning public
  contracts). Filter by source, confidence (Explicit / Mobilisation / Hint), new
  only, unassigned only; sort by strength, date or value.
- **Pipeline** — leads someone is working (assigned, staged or with follow-ups),
  filterable by stage, owner ("assigned to me") and open follow-ups.
- Clicking any row opens a **detail panel** with the evidence, source links and the
  workflow controls: owner, stage (New → … → Won / Lost / On hold / Disqualified) and
  time-stamped follow-ups. Disqualified leads drop off the Leads list but stay in
  Pipeline.
- **Log incident** (top right) records a fire / structural / eviction / flood
  displacement the team hears about; it appears as a Mobilisation lead.
- Deep links: `#floods`, `#tenders`, `#prospects`, `#fires`, `#infra`, `#hq`,
  `#ukmoves`, `#pipeline`, and `#lead=<board>::<id>` to open one lead.

Because the dashboard has no login, a **"You are"** selector (remembered in the
browser) attributes assignments, stage changes and follow-ups to the acting
salesperson. All workflow state lives in the `allocations` Datastore document and
survives crawls.

## Auto-assign to account owners

"Your accounts" shows one lead per account, listing everything that happened to it
(contract wins, office / hiring news, a visa-sponsor licence, an office move), so an
owner has one conversation per account instead of a row per item. When new activity
arrives for an account, the crawl assigns the account lead to its Salesforce owner;
if someone already owns it, they get the update instead (nothing is reassigned).
Tenders from a council that's an account, and estates whose landlord is an account,
are assigned to that owner as their own leads. Each person gets one email per crawl. The owner name is matched to the
salesperson list (exact name, else a unique first + last name match); owners not in
that list are reported in the digest. Leads someone already assigned are left
alone, and each lead is auto-assigned once, so unassigning sticks. Auto-assigned
leads nobody has touched expire after 60 days and don't hold old leads on the board.
Run `/tasks/auto-assign?backfill=1` once to assign the account leads already on
the dashboard.

## One lead per procurement

Find a Tender publishes each notice of a procurement (market engagement, tender,
corrections, award) as a separate release under one OCID, and buyers sometimes
republish under a new OCID with the same title. The crawler merges leads that share
an OCID, or the same title and buyer: the lead shows the latest notice, keeps the id
someone is already working, counts as new only if none of its notices were seen
before, and lists every notice in the lead drawer. Awards, account wins and London /
UK projects are merged the same way.

## Data retention

Boards keep a rolling window instead of growing forever. A lead not seen in the
latest scan is carried forward only while it is **recent** (published in the last
60 days; news: 21 days), **still open** (tender deadline not passed), or **being
worked** (it has an owner, a stage or follow-ups). Open tenders whose deadline has
passed are shown as *Closed*. A failed GNews call keeps the previous headlines
rather than emptying the board; all news queries are spaced ≥ 1.6 s apart (GNews
free plan), with one retry on HTTP 429.

Find a Tender is read by date window (`updatedFrom`/`updatedTo`) with a 10 s gap
between pages to stay under its rate limit. If a busy day needs more pages than one
crawl allows, the next crawl resumes from the saved page link instead of skipping
the rest of the window.

Account matching (Prospect triggers) accepts an **exact** name match, or a supplier
whose name **starts with** the full account name ("Morgan Sindall Infrastructure Ltd"
→ Morgan Sindall) unless the rest of the name signals a different entity (charity,
foundation, school, "for …"). Accounts written as "A / B" match either name; "t/a"
trading names are checked too.
