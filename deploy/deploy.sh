#!/usr/bin/env bash
# Build, deploy and schedule Sales IQ on Cloud Run, then run the smoke tests.
# GitHub Actions runs this on every push to main; it also works by hand:
#
#   PROJECT=your-project ./deploy/deploy.sh
#
# Environment (all optional except PROJECT):
#   REGION, SERVICE, AR_REPO, TAG
#   SENDGRID_API_KEY, GNEWS_API_KEY, COMPANIES_HOUSE_API_KEY   copied into Secret Manager when set
#   EMAIL_FROM, EMAIL_TO, EMAIL_MODE, ROSTER_SHEET_URL, DATASTORE_DATABASE, DETAIL_CAP,
#   AUTO_ASSIGN, DASHBOARD_URL                                  set on the service when non-empty
#   BUILD_WITH=docker|cloudbuild   (default docker)
#   SKIP_SMOKE=1                   skip the smoke tests
#   SMOKE_EMAIL=you@thesqua.re     also send a SendGrid test email
#   SMOKE_RUN_JOB=tenders|signals|main   also run one crawl job now
set -euo pipefail

: "${PROJECT:?set PROJECT=<gcp project id>}"
REGION="${REGION:-europe-west2}"
SERVICE="${SERVICE:-sales-intelligence-iq}"
AR_REPO="${AR_REPO:-cloud-run}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
TAG="${TAG:-$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)}"
G="gcloud --project $PROJECT --quiet"
RUN_SA="sales-iq-run@$PROJECT.iam.gserviceaccount.com"
SCHED_SA="sales-iq-scheduler@$PROJECT.iam.gserviceaccount.com"
IMAGE="$REGION-docker.pkg.dev/$PROJECT/$AR_REPO/$SERVICE:$TAG"

step() { printf '\n== %s\n' "$*"; }

step "Secrets"
# Keys live in GitHub repository secrets; copy them into Secret Manager only when they change.
for name in SENDGRID_API_KEY GNEWS_API_KEY COMPANIES_HOUSE_API_KEY; do
  val="${!name:-}"
  [ -z "$val" ] && { echo "  $name not provided (kept as is)"; continue; }
  cur="$($G secrets versions access latest --secret="$name" 2>/dev/null || true)"
  if [ "$cur" != "$val" ]; then
    printf '%s' "$val" | $G secrets versions add "$name" --data-file=- >/dev/null
    echo "  $name updated"
  else
    echo "  $name unchanged"
  fi
done
SECRET_MAP="CRAWL_TOKEN=CRAWL_TOKEN:latest"
for name in SENDGRID_API_KEY GNEWS_API_KEY COMPANIES_HOUSE_API_KEY; do
  # Cloud Run refuses a secret with no value, so map only the ones that have one
  if $G secrets versions access latest --secret="$name" >/dev/null 2>&1; then SECRET_MAP="$SECRET_MAP,$name=$name:latest"; fi
done

step "Image $IMAGE"
if [ "${BUILD_WITH:-docker}" = "cloudbuild" ]; then
  $G builds submit "$ROOT" --tag "$IMAGE"
else
  gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet >/dev/null
  docker build -t "$IMAGE" "$ROOT"
  docker push "$IMAGE"
fi

step "Cloud Run service $SERVICE"
URL="$($G run services describe "$SERVICE" --region "$REGION" --format='value(status.url)' 2>/dev/null || true)"
ENV_VARS=(
  "SCHEDULER_SA_EMAIL=$SCHED_SA"
  "AUTO_ASSIGN=${AUTO_ASSIGN:-on}"
)
for name in EMAIL_FROM EMAIL_TO EMAIL_MODE ROSTER_SHEET_URL DATASTORE_DATABASE DETAIL_CAP; do
  [ -n "${!name:-}" ] && ENV_VARS+=("$name=${!name}")
done
if [ -n "$URL" ]; then ENV_VARS+=("OIDC_AUDIENCE=$URL" "DASHBOARD_URL=${DASHBOARD_URL:-$URL}"); fi
# "^|^" makes | the separator, so values may contain commas (e.g. several EMAIL_TO addresses)
ENV_ARG="^|^$(IFS='|'; echo "${ENV_VARS[*]}")"
$G run deploy "$SERVICE" --image "$IMAGE" --region "$REGION" --service-account "$RUN_SA" \
  --allow-unauthenticated --memory 1Gi --cpu 1 --timeout 1800 --concurrency 20 --max-instances 3 \
  --update-env-vars "$ENV_ARG" --set-secrets "$SECRET_MAP"
if [ -z "$URL" ]; then
  # first deploy: the URL exists only now
  URL="$($G run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
  $G run services update "$SERVICE" --region "$REGION" \
    --update-env-vars "OIDC_AUDIENCE=$URL,DASHBOARD_URL=${DASHBOARD_URL:-$URL}"
fi
# lets the scheduler call the service even if it is later made private
$G run services add-iam-policy-binding "$SERVICE" --region "$REGION" \
  --member="serviceAccount:$SCHED_SA" --role=roles/run.invoker >/dev/null
echo "  $URL"

step "Cloud Scheduler jobs"
TZONE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["time_zone"])' "$HERE/schedule.json")"
DEADLINE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["attempt_deadline"])' "$HERE/schedule.json")"
while IFS='|' read -r name schedule job description; do
  args=(--location "$REGION" --schedule "$schedule" --time-zone "$TZONE" --http-method POST
        --uri "$URL/tasks/crawl?job=$job" --oidc-service-account-email "$SCHED_SA" --oidc-token-audience "$URL"
        --attempt-deadline "$DEADLINE" --description "$description")
  if $G scheduler jobs describe "$name" --location "$REGION" >/dev/null 2>&1; then
    $G scheduler jobs update http "$name" "${args[@]}" >/dev/null
    echo "  updated $name ($schedule $TZONE -> job=$job)"
  else
    $G scheduler jobs create http "$name" "${args[@]}" >/dev/null
    echo "  created $name ($schedule $TZONE -> job=$job)"
  fi
done < <(python3 -c 'import json,sys
for j in json.load(open(sys.argv[1]))["jobs"]: print("|".join([j["name"], j["schedule"], j["job"], j["description"]]))' "$HERE/schedule.json")

if [ "${SKIP_SMOKE:-}" != "1" ]; then
  step "Smoke tests"
  TOKEN="$($G secrets versions access latest --secret=CRAWL_TOKEN)"
  extra=()
  [ -n "${SMOKE_EMAIL:-}" ] && extra+=(--email "$SMOKE_EMAIL")
  [ -n "${SMOKE_RUN_JOB:-}" ] && extra+=(--run-job "$SMOKE_RUN_JOB")
  python3 "$HERE/smoke_test.py" --url "$URL" --token "$TOKEN" --scheduler "$PROJECT" --region "$REGION" ${extra[@]+"${extra[@]}"}
fi
